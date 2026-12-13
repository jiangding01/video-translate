import json
import os
import shlex
import signal
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from xvt import cancellation
from xvt.batch import BatchResult
from xvt.cli import (
    _EN_RECOVERY_LABELS,
    _SOURCE_REVIEW_SRT_NAME,
    _STEP_ROUTES,
    _TASK_ROUTES,
    _TRANSLATION_REVIEW_SRT_NAME,
    _UNROUTABLE_AWAIT_STEPS,
    _ZH_RECOVERY_LABELS,
    _HumanEventSink,
    _print_batch_result,
    _print_workflow_result,
    _recovery_lines,
    _terminal_safe,
    main,
)
from xvt.errors import DependencyError, ExitCode, InternalError, UserInputError
from xvt.events import EventType, create_event
from xvt.job_store import create_job, get_job_file, load_job, save_job
from xvt.models import Artifact, Job, StageName, StageStatus
from xvt.pipeline import (
    RebuildSourceResult,
    ResegmentationResult,
    SourceRevisionResult,
    TranslationRunResult,
    apply_agent_semantic_review,
    apply_agent_translation,
    apply_agent_translation_polish,
    apply_cue_retranslation,
    prepare_agent_semantic_review,
    prepare_agent_translation,
    retranslate_cues,
    run_subtitle_transcription,
    run_translation_polish,
)
from xvt.pipeline.revision import (
    SOURCE_REVIEW_TASK,
    TRANSLATION_REVIEW_TASK,
    source_review_stem,
    translation_review_stem,
)
from xvt.process import CommandCancelled
from xvt.recovery import build_recovery_plan, file_checksum, valid_artifact_path, verify_job
from xvt.workflow import (
    AWAIT_STEPS,
    WorkflowResult,
    _record_burn_fingerprint,
    plan_advance_steps,
)
from xvt.workflow_config import WorkflowConfig, set_workflow_config


class _TtyStringIO(StringIO):
    """假装自己是终端的缓冲区：用来触发「同一块终端才去重」的那条分支。"""

    def isatty(self) -> bool:
        return True


def _source_revision_result(
    paths: tuple[Path, ...],
    *,
    changed_ids: tuple[int, ...] = (1,),
    invalidated_kinds: tuple[str, ...] = (),
    qa_status: str = "pass",
    retranslation_required: bool = False,
) -> SourceRevisionResult:
    """`apply_source_review_fixes` 的桩返回值。

    影响面默认为空，这样既有那几条只关心「响应被转发了、导航被打印了」的用例不必关心
    摘要内容；要验摘要的用例自己传。
    """

    return SourceRevisionResult(
        paths=paths,
        changed_ids=changed_ids,
        invalidated_kinds=invalidated_kinds,
        qa_status=qa_status,
        retranslation_required=retranslation_required,
    )


class CliTest(unittest.TestCase):
    def _missing_relinkable_burned_job(self, root: Path) -> Path:
        media = root / "video.mp4"
        media.write_bytes(b"media")
        burned = root / "burned.mp4"
        burned.write_bytes(b"burned-output")
        cues = root / "translated-cues.json"
        cues.write_text("[]", encoding="utf-8")
        source_cues = root / "source-cues.json"
        source_cues.write_text("[]", encoding="utf-8")
        # 已烧录的真实 Job 必有 checksum 有效的 source_srt；缺了它转写腿要修，而这个合成 Job
        # 没有 media_info，status 会（如实）把必败的备选 continue 滤掉。
        source_srt = root / "source.srt"
        source_srt.write_text("", encoding="utf-8")
        translated_srt = root / "translated.srt"
        translated_srt.write_text("", encoding="utf-8")
        bilingual_srt = root / "bilingual.srt"
        bilingual_srt.write_text("", encoding="utf-8")
        translated_qa = root / "qa-translated.json"
        translated_qa.write_text('{"status":"pass","issues":[]}\n', encoding="utf-8")
        media_qa = root / "media-qa.json"
        media_qa.write_text('{"status":"pass","issues":[]}\n', encoding="utf-8")
        job = create_job(
            str(media),
            root,
            {"workflow": {"target_language": "zh-CN", "burn": True}},
        )
        job.artifacts.extend(
            [
                Artifact("source_cues", str(source_cues), file_checksum(source_cues)),
                Artifact("source_srt", str(source_srt), file_checksum(source_srt)),
                Artifact("translated_cues", str(cues), file_checksum(cues)),
                Artifact("translated_srt", str(translated_srt), file_checksum(translated_srt)),
                Artifact("bilingual_srt", str(bilingual_srt), file_checksum(bilingual_srt)),
                Artifact(
                    "translated_subtitle_qa",
                    str(translated_qa),
                    file_checksum(translated_qa),
                ),
                Artifact("burned_video", str(burned), file_checksum(burned)),
                Artifact("media_qa", str(media_qa), file_checksum(media_qa)),
            ]
        )
        job.stages[StageName.MEDIA_QA].status = StageStatus.SUCCEEDED
        job_file = save_job(job)
        _record_burn_fingerprint(job_file)
        burned.unlink()
        return job_file

    def test_batch_forwards_shared_workflow_options(self) -> None:
        output = StringIO()
        result = BatchResult("completed", Path("/tmp/batch.json"), 2, 2, 0, 0)
        with (
            patch("xvt.cli.run_batch", return_value=result) as run,
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "batch",
                    "/tmp/inputs",
                    "--output",
                    "/tmp/output",
                    "--recursive",
                    "--target-language",
                    "zh-CN",
                    "--provider",
                    "agent",
                    "--translation-quality",
                    "polished",
                    "--segmentation-preset",
                    "compact",
                    "--source-strategy",
                    "asr",
                    "--burn",
                    "--software",
                ]
            )

        options = run.call_args.args[1]
        self.assertEqual(return_code, 0)
        self.assertTrue(run.call_args.kwargs["recursive"])
        self.assertEqual(options.target_language, "zh-CN")
        self.assertEqual(options.provider, "agent")
        self.assertEqual(options.translation_quality, "polished")
        self.assertEqual(options.segmentation_preset, "compact")
        self.assertEqual(options.source_strategy, "asr")
        self.assertTrue(options.burn)
        self.assertFalse(options.hardware_encoding)
        self.assertIn("/tmp/batch.json", output.getvalue())

    def test_batch_partial_failure_returns_nonzero_without_cli_completed(self) -> None:
        output = StringIO()
        error_output = StringIO()
        result = BatchResult("partial_failure", Path("/tmp/batch.json"), 2, 1, 0, 1)

        def run_with_failure(_directory, _options, *, recursive, event_sink):
            self.assertFalse(recursive)
            event_sink(
                create_event(
                    EventType.BATCH_FINISHED,
                    batch_file="/tmp/batch.json",
                    status="partial_failure",
                    total=2,
                    completed=1,
                    awaiting_input=0,
                    failed=1,
                )
            )
            return result

        with (
            patch("xvt.cli.run_batch", side_effect=run_with_failure),
            redirect_stdout(output),
            redirect_stderr(error_output),
        ):
            return_code = main(
                [
                    "batch",
                    "/tmp/inputs",
                    "--output",
                    "/tmp/output",
                    "--events-jsonl",
                ]
            )

        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(return_code, 6)
        self.assertEqual(events[-1]["type"], "batch_finished")
        self.assertNotIn("cli_completed", {event["type"] for event in events})
        self.assertEqual(error_output.getvalue(), "")

    def test_batch_human_failure_shows_report_and_recovery_command(self) -> None:
        output = StringIO()
        error_output = StringIO()
        result = BatchResult("partial_failure", Path("/tmp/batch.json"), 1, 0, 0, 1)

        def run_with_failure(_directory, _options, *, recursive, event_sink):
            self.assertFalse(recursive)
            event_sink(create_event(EventType.BATCH_STARTED, batch_file="/tmp/batch.json", total=1))
            event_sink(
                create_event(
                    EventType.BATCH_ITEM_FAILED,
                    input="/tmp/source.srt",
                    message="subtitle QA failed",
                    recovery_plan={
                        "reason": "需要修复字幕",
                        "prerequisite_commands": [],
                        "primary_command": "xvt continue /tmp/job.json",
                    },
                )
            )
            event_sink(
                create_event(
                    EventType.BATCH_FINISHED,
                    status="partial_failure",
                    completed=0,
                    awaiting_input=0,
                    failed=1,
                    next_action="xvt batch-continue /tmp/batch.json",
                )
            )
            return result

        with (
            patch("xvt.cli.run_batch", side_effect=run_with_failure),
            redirect_stdout(output),
            redirect_stderr(error_output),
        ):
            return_code = main(["batch", "/tmp/inputs", "--output", "/tmp/output"])

        self.assertEqual(return_code, 6)
        self.assertIn("批处理文件: /tmp/batch.json", error_output.getvalue())
        self.assertIn("原因：subtitle QA failed", error_output.getvalue())
        self.assertIn("xvt continue /tmp/job.json", error_output.getvalue())
        self.assertIn("xvt batch-continue /tmp/batch.json", error_output.getvalue())
        self.assertIn("/tmp/batch.json", output.getvalue())

    def test_batch_completed_jsonl_has_terminal_cli_event(self) -> None:
        output = StringIO()
        result = BatchResult("completed", Path("/tmp/batch.json"), 1, 1, 0, 0)
        with (
            patch("xvt.cli.run_batch", return_value=result),
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "batch",
                    "/tmp/inputs",
                    "--output",
                    "/tmp/output",
                    "--events-jsonl",
                ]
            )

        event = json.loads(output.getvalue())
        self.assertEqual(return_code, 0)
        self.assertEqual(event["type"], "cli_completed")
        self.assertEqual(event["data"]["batch_file"], "/tmp/batch.json")

    def test_batch_awaiting_input_jsonl_does_not_claim_cli_completed(self) -> None:
        output = StringIO()
        result = BatchResult("awaiting_input", Path("/tmp/batch.json"), 1, 0, 1, 0)

        def run_waiting(_directory, _options, *, recursive, event_sink):
            self.assertFalse(recursive)
            event_sink(
                create_event(
                    EventType.BATCH_FINISHED,
                    batch_file="/tmp/batch.json",
                    status="awaiting_input",
                    total=1,
                    completed=0,
                    awaiting_input=1,
                    failed=0,
                )
            )
            return result

        with (
            patch("xvt.cli.run_batch", side_effect=run_waiting),
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "batch",
                    "/tmp/inputs",
                    "--output",
                    "/tmp/output",
                    "--events-jsonl",
                ]
            )

        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(return_code, 0)
        self.assertEqual(events[-1]["type"], "batch_finished")
        self.assertNotIn("cli_completed", {event["type"] for event in events})

    def test_batch_continue_forwards_manifest(self) -> None:
        output = StringIO()
        result = BatchResult("awaiting_input", Path("/tmp/batch.json"), 2, 1, 1, 0)
        with (
            patch("xvt.cli.continue_batch", return_value=result) as resume,
            redirect_stdout(output),
        ):
            return_code = main(["batch-continue", "/tmp/batch.json"])

        self.assertEqual(return_code, 0)
        resume.assert_called_once()
        self.assertEqual(resume.call_args.args[0], "/tmp/batch.json")
        self.assertIn("1 awaiting input", output.getvalue())
        self.assertIn("xvt batch-continue", output.getvalue())

    def test_batch_interrupt_before_job_creation_shows_batch_recovery(self) -> None:
        error_output = StringIO()

        def interrupt(_directory, _options, *, recursive, event_sink):
            self.assertFalse(recursive)
            event_sink(create_event(EventType.BATCH_STARTED, batch_file="/tmp/batch.json", total=1))
            raise KeyboardInterrupt

        with (
            patch("xvt.cli.run_batch", side_effect=interrupt),
            redirect_stderr(error_output),
        ):
            return_code = main(["batch", "/tmp/inputs", "--output", "/tmp/output"])

        self.assertEqual(return_code, 130)
        self.assertIn("批处理文件: /tmp/batch.json", error_output.getvalue())
        self.assertIn("xvt batch-continue /tmp/batch.json", error_output.getvalue())
        self.assertNotIn("任务尚未创建", error_output.getvalue())

    def test_batch_continue_early_failure_keeps_manifest_path(self) -> None:
        error_output = StringIO()
        with (
            patch("xvt.cli.continue_batch", side_effect=ValueError("invalid batch file")),
            redirect_stderr(error_output),
        ):
            return_code = main(["batch-continue", "/tmp/batch.json"])

        self.assertEqual(return_code, 2)
        self.assertIn(
            f"批处理文件: {Path('/tmp/batch.json').resolve()}",
            error_output.getvalue(),
        )
        self.assertIn("请修正批处理文件或路径", error_output.getvalue())
        self.assertNotIn("任务尚未创建", error_output.getvalue())

    def test_preview_forwards_clip_and_render_options(self) -> None:
        output = StringIO()
        with (
            patch(
                "xvt.cli.preview_translated_job", return_value=Path("/tmp/preview.mp4")
            ) as preview,
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "preview",
                    "/tmp/job.json",
                    "--cue",
                    "18",
                    "--duration",
                    "12.5",
                    "--media",
                    "/tmp/input.mp4",
                    "--output",
                    "/tmp/custom-preview.mp4",
                    "--software",
                    "--target-font",
                    "Target Font",
                    "--source-font",
                    "Source Font",
                ]
            )

        self.assertEqual(return_code, 0)
        self.assertEqual(preview.call_args.kwargs["cue_id"], 18)
        self.assertEqual(preview.call_args.kwargs["duration_seconds"], 12.5)
        self.assertEqual(preview.call_args.kwargs["media"], "/tmp/input.mp4")
        self.assertFalse(preview.call_args.kwargs["hardware_encoding"])
        self.assertEqual(preview.call_args.kwargs["target_font"], "Target Font")
        self.assertEqual(output.getvalue(), "/tmp/preview.mp4\n")

    def test_preview_interrupt_has_preview_specific_recovery_message(self) -> None:
        error_output = StringIO()
        with (
            patch("xvt.cli.preview_translated_job", side_effect=KeyboardInterrupt),
            redirect_stderr(error_output),
        ):
            return_code = main(["preview", "/tmp/job.json"])

        self.assertEqual(return_code, 130)
        failure = error_output.getvalue()
        self.assertIn("预览已中断", failure)
        self.assertIn("重新执行原 preview 命令", failure)
        self.assertNotIn("xvt verify", failure)

    def test_burn_maps_software_flag_to_a_tri_state(self) -> None:
        for argv, expected in (([], None), (["--software"], False)):
            with self.subTest(argv=argv):
                with patch(
                    "xvt.cli.burn_translated_job", return_value=Path("/tmp/burned.mp4")
                ) as burn:
                    return_code = main(["burn", "/tmp/job.json", *argv])

                self.assertEqual(return_code, 0)
                self.assertIs(burn.call_args.kwargs["hardware_encoding"], expected)

    def test_max_resolution_is_validated_and_forwarded_by_burn_and_preview(self) -> None:
        for command, target in (
            ("burn", "xvt.cli.burn_translated_job"),
            ("preview", "xvt.cli.preview_translated_job"),
        ):
            for argv, expected in (([], None), (["--max-resolution", "720"], 720)):
                with self.subTest(command=command, argv=argv):
                    with patch(target, return_value=Path("/tmp/out.mp4")) as run:
                        return_code = main([command, "/tmp/job.json", *argv])

                    self.assertEqual(return_code, 0)
                    self.assertEqual(run.call_args.kwargs["max_resolution"], expected)
            for bad in ("143", "721", "142", "4322", "4320000", "0", "-720", "abc", "720.5"):
                with self.subTest(command=command, rejected=bad):
                    error_output = StringIO()
                    with (
                        patch(target) as run,
                        redirect_stderr(error_output),
                        self.assertRaises(SystemExit) as raised,
                    ):
                        main([command, "/tmp/job.json", "--max-resolution", bad])

                    self.assertEqual(raised.exception.code, 2)
                    run.assert_not_called()
            for edge in ("144", "4320"):
                with self.subTest(command=command, accepted=edge):
                    with patch(target, return_value=Path("/tmp/out.mp4")) as run:
                        self.assertEqual(
                            main([command, "/tmp/job.json", "--max-resolution", edge]), 0
                        )
                    self.assertEqual(run.call_args.kwargs["max_resolution"], int(edge))

    def test_preview_leaves_encoding_unspecified_without_software_flag(self) -> None:
        with patch(
            "xvt.cli.preview_translated_job", return_value=Path("/tmp/preview.mp4")
        ) as preview:
            return_code = main(["preview", "/tmp/job.json"])

        self.assertEqual(return_code, 0)
        self.assertIsNone(preview.call_args.kwargs["hardware_encoding"])

    def test_jsonl_preview_interrupt_has_no_workflow_recovery_plan(self) -> None:
        output = StringIO()
        error_output = StringIO()
        with (
            patch("xvt.cli.preview_translated_job", side_effect=KeyboardInterrupt),
            redirect_stdout(output),
            redirect_stderr(error_output),
        ):
            return_code = main(["preview", "/tmp/job.json", "--events-jsonl"])

        event = json.loads(output.getvalue())
        self.assertEqual(return_code, 130)
        self.assertEqual(event["type"], "cli_failed")
        self.assertNotIn("recovery_plan", event["data"])
        self.assertEqual(event["data"]["next_action"], "rerun_preview")
        self.assertEqual(error_output.getvalue(), "error: interrupted by user\n")

    def test_preview_missing_artifacts_exits_with_workflow_error(self) -> None:
        """契约锁定：preview 缺产物是 Job 状态问题，不是用户输入错误。

        RuntimeError → category `workflow` → 退出码 4（此前为 ValueError → 2）。
        """
        output = StringIO()
        error_output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job = create_job(str(media), root)
            (root / "jobs" / job.id / "artifacts").mkdir(parents=True, exist_ok=True)
            job_file = save_job(job)
            with redirect_stdout(output), redirect_stderr(error_output):
                return_code = main(["preview", str(job_file), "--events-jsonl"])

        self.assertEqual(return_code, 4)
        streams = output.getvalue().splitlines() + error_output.getvalue().splitlines()
        events = [json.loads(line) for line in streams if line.startswith("{")]
        failure = next(event for event in events if event["type"] == "cli_failed")
        self.assertEqual(failure["data"]["error"]["category"], "workflow")
        self.assertIn(
            "requires checksum-valid translated subtitles",
            failure["data"]["error"]["message"],
        )

    def test_resegment_translation_shows_continue_command_for_workflow_jobs(self) -> None:
        output = StringIO()
        job = Job("job-1", "", "", "input", "/tmp", {"workflow": {}})
        result = ResegmentationResult(True, Path("/tmp/source-cues.json"), Path("/tmp/report.json"))

        with (
            patch("xvt.cli.resegment_translation", return_value=result),
            patch("xvt.cli.load_job", return_value=job),
            redirect_stdout(output),
        ):
            return_code = main(["resegment-translation", "/tmp/job.json"])

        self.assertEqual(return_code, 0)
        # 提示行改用 shlex.quote（与 rebuild-source / prepare-source-review 一致）：
        # 无需转义的路径原样输出，含空格或引号的路径才加引号。
        self.assertIn(f"xvt continue {shlex.quote('/tmp/job.json')}", output.getvalue())

    def test_rebuild_source_quotes_follow_up_command_arguments(self) -> None:
        output = StringIO()
        result = RebuildSourceResult(
            Path("/tmp/source-cues.json"),
            Path("/tmp/source.srt"),
            Path("/tmp/qa.json"),
            Path("/tmp/source-selection.json"),
        )
        unsafe_job_file = "/tmp/$(touch xvt-unsafe)/job.json"
        job = Job(
            "job-1",
            "",
            "",
            "input",
            "/tmp",
            {"target_language": "zh-CN; touch xvt-unsafe"},
        )
        with (
            patch("xvt.cli.hold_job_lock"),
            patch("xvt.cli.rebuild_source", return_value=result),
            patch("xvt.cli.load_job", return_value=job),
            redirect_stdout(output),
        ):
            return_code = main(["rebuild-source", unsafe_job_file, "--strategy", "asr"])

        command = next(
            line.removeprefix("继续翻译: ")
            for line in output.getvalue().splitlines()
            if line.startswith("继续翻译: ")
        )
        self.assertEqual(return_code, 0)
        self.assertEqual(
            shlex.split(command),
            [
                "xvt",
                "translate",
                str(Path(unsafe_job_file).resolve()),
                "--target-language",
                "zh-CN; touch xvt-unsafe",
            ],
        )

    def test_retranslate_cues_forwards_requested_ids(self) -> None:
        output = StringIO()
        result = TranslationRunResult("agent", (Path("/tmp/cue-retranslation-batches.json"),))
        with (
            patch("xvt.cli.retranslate_cues", return_value=result) as retranslate,
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "retranslate-cues",
                    "/tmp/job.json",
                    "--cue",
                    "3",
                    "--cue",
                    "7",
                    "--target-language",
                    "zh-CN",
                    "--provider",
                    "agent",
                ]
            )

        self.assertEqual(return_code, 0)
        self.assertEqual(retranslate.call_args.kwargs["cue_ids"], (3, 7))
        self.assertIn("mode: agent", output.getvalue())
        self.assertIn("apply-cue-retranslation", output.getvalue())

    def test_polish_translation_preserves_persisted_provider_defaults(self) -> None:
        output = StringIO()
        result = TranslationRunResult("agent", (Path("/tmp/polish-batches.json"),))
        with (
            patch("xvt.cli.run_translation_polish", return_value=result) as polish,
            redirect_stdout(output),
        ):
            return_code = main(["polish-translation", "/tmp/job.json"])

        self.assertEqual(return_code, 0)
        self.assertIsNone(polish.call_args.kwargs["provider"])
        self.assertIsNone(polish.call_args.kwargs["batch_size"])
        self.assertIn("mode: agent", output.getvalue())

    def _standard_agent_translated_job(self, root: Path) -> Path:
        """端到端 standard Job：源字幕 + 一轮 Agent 初译已回填，可补跑润色。"""

        source = root / "source.srt"
        source.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHello.\n",
            encoding="utf-8",
        )
        job = run_subtitle_transcription(source, root, language="en")
        job_file = get_job_file(job)
        set_workflow_config(
            job,
            WorkflowConfig(target_language="zh-CN", provider="agent", batch_size=1),
        )
        save_job(job)
        prepare_agent_translation(
            job_file,
            source_language="en",
            target_language="zh-CN",
            await_input=False,
        )
        apply_agent_translation(
            job_file,
            self._write_response(str(root), {"items": [{"id": 1, "text": "译文一"}]}),
            target_language="zh-CN",
        )
        return job_file

    def _agent_one_shot_polished_job(self, root: Path) -> Path:
        """端到端 polished + Agent Job：`translate_and_polish` 一次成型，结构上没有 draft。"""

        source = root / "source.srt"
        source.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHello.\n",
            encoding="utf-8",
        )
        job = run_subtitle_transcription(source, root, language="en")
        job_file = get_job_file(job)
        set_workflow_config(
            job,
            WorkflowConfig(
                target_language="zh-CN",
                provider="agent",
                batch_size=1,
                translation_quality="polished",
            ),
        )
        save_job(job)
        manifest_path = prepare_agent_translation(
            job_file,
            source_language="en",
            target_language="zh-CN",
            translation_quality="polished",
        )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["task"], "translate_and_polish")
        response = root / "polished-response.json"
        response.write_text(
            json.dumps(
                {
                    "fingerprint": manifest["fingerprint"],
                    "items": [{"id": 1, "text": "你好。"}],
                }
            ),
            encoding="utf-8",
        )
        apply_agent_translation(job_file, response, target_language="zh-CN")
        return job_file

    def _complete_agent_semantic_review(self, job_file: Path, root: Path) -> None:
        manifest_path = prepare_agent_semantic_review(job_file)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        response = root / "semantic-response.json"
        response.write_text(
            json.dumps(
                {
                    "fingerprint": manifest["fingerprint"],
                    "initial_results": [
                        {"batch": batch["id"], "issues": []} for batch in manifest["batches"]
                    ],
                    "repair_results": [],
                    "final_results": [],
                }
            ),
            encoding="utf-8",
        )
        apply_agent_semantic_review(job_file, response)

    def _apply_agent_polish(self, job_file: Path, root: Path, text: str) -> None:
        """回填一次 Agent 润色响应（fingerprint 取自当前 manifest，不在测试里复刻计算）。"""

        manifest_path = valid_artifact_path(load_job(job_file), "translation_polish_batches")
        self.assertIsNotNone(manifest_path)
        assert manifest_path is not None
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        response = root / f"polish-{manifest['fingerprint'][:12]}.json"
        response.write_text(
            json.dumps(
                {"fingerprint": manifest["fingerprint"], "items": [{"id": 1, "text": text}]}
            ),
            encoding="utf-8",
        )
        apply_agent_translation_polish(job_file, response)

    def _completed_agent_polished_job(self, root: Path) -> Path:
        """真实跑完的 polished + Agent Job：初译 → 润色 → 语义校对 → completed。

        与 `_agent_one_shot_polished_job` 的差别在于它**经过** `translation-draft-cues.json`，
        所以可以用来构造「草稿丢失但最终译文仍在」的恢复状态。全程零网络零模型：
        provider 是 agent，每一步都照真实路径落盘产物、登记 artifact、推进 stage。
        """

        job_file = self._standard_agent_translated_job(root)
        run_translation_polish(job_file, provider="agent")
        self._apply_agent_polish(job_file, root, "译文一（润色）")
        self._complete_agent_semantic_review(job_file, root)
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            self.assertEqual(main(["continue", str(job_file)]), 0)
        job = load_job(job_file)
        config = WorkflowConfig.from_dict(job.config["workflow"])
        self.assertEqual(plan_advance_steps(job, config), ())
        return job_file

    def test_missing_polish_draft_recovery_command_drives_job_to_completion(self) -> None:
        """`repair_polish_draft` 的 manual_fix 必须给出真能推进的出口。

        构造：跑完的 polished + Agent Job 删掉 `translation-draft-cues.json`
        （一个文件，不碰别的）。此时 `translated.srt` 仍 checksum 有效，
        `translation_progress` 在 Agent 模式下永远不可零成本重建，于是落到
        manual_fix。此前该分支 `primary_command=None` / `alternative_commands=[]`，
        人类可读输出只有一句「after repairs 再看 status」，对用户是纯死路。

        断言不止于命令字符串：照恢复计划**推荐的那条命令**原样执行，再按既有
        Agent 协议把 Job 驱动回 completed，并要求 verify 全绿。
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._completed_agent_polished_job(root)
            job = load_job(job_file)
            draft = valid_artifact_path(job, "translation_draft_cues")
            translated_srt = valid_artifact_path(job, "translated_srt")
            self.assertIsNotNone(draft)
            self.assertIsNotNone(translated_srt)
            assert draft is not None and translated_srt is not None
            draft.unlink()

            plan = build_recovery_plan(job_file)
            self.assertEqual(plan.advance_steps, ("repair_polish_draft",))
            self.assertEqual(plan.category, "manual_fix")
            primary = plan.primary_command or ""
            self.assertIn("import-translation", primary)
            # 必须是 Job 内那条 checksum 有效字幕的确切路径，不是「通常还在」的猜测。
            self.assertIn(shlex.quote(str(translated_srt)), primary)
            self.assertTrue(
                any("translate" in command for command in plan.alternative_commands),
                plan.alternative_commands,
            )
            self.assertNotIn("xvt continue", primary)
            self.assertFalse(
                any("xvt continue" in command for command in plan.alternative_commands),
                plan.alternative_commands,
            )

            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                self.assertEqual(main(shlex.split(primary)[1:]), 0)
                self.assertEqual(main(["continue", str(job_file)]), 0)
            self._apply_agent_polish(job_file, root, "译文一（重新润色）")
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                self.assertEqual(main(["continue", str(job_file)]), 0)
            self._complete_agent_semantic_review(job_file, root)
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                self.assertEqual(main(["continue", str(job_file)]), 0)

            job = load_job(job_file)
            config = WorkflowConfig.from_dict(job.config["workflow"])
            self.assertEqual(plan_advance_steps(job, config), ())
            self.assertEqual(build_recovery_plan(job_file).category, "complete")
            self.assertEqual(verify_job(job_file)["status"], "pass")

    def test_one_shot_translate_drops_dead_draft_record_so_verify_passes(self) -> None:
        """一次成型 `translate_and_polish` 收尾后不得留下指向不存在文件的 artifact 记录。

        另一条出口是整轮重译：它把 manifest 重写成 `translate_and_polish`，译文直接
        由单次响应产出，从不写 `translation-draft-cues.json`。此前那条已失效的
        `translation_draft_cues` 记录一直挂到 completed，于是 `status` 报 complete
        并推荐 `xvt verify`，而 `verify` 必然以 `artifact file is missing` 失败。
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._completed_agent_polished_job(root)
            draft = valid_artifact_path(load_job(job_file), "translation_draft_cues")
            self.assertIsNotNone(draft)
            assert draft is not None
            draft.unlink()

            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                self.assertEqual(
                    main(
                        [
                            "translate",
                            str(job_file),
                            "--target-language",
                            "zh-CN",
                            "--provider",
                            "agent",
                        ]
                    ),
                    0,
                )
            manifest_path = valid_artifact_path(load_job(job_file), "translation_batches")
            self.assertIsNotNone(manifest_path)
            assert manifest_path is not None
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["task"], "translate_and_polish")
            response = root / "one-shot-response.json"
            response.write_text(
                json.dumps(
                    {
                        "fingerprint": manifest["fingerprint"],
                        "items": [{"id": 1, "text": "译文一（一次成型）"}],
                    }
                ),
                encoding="utf-8",
            )
            apply_agent_translation(job_file, response, target_language="zh-CN")
            self.assertNotIn(
                "translation_draft_cues",
                {artifact.kind for artifact in load_job(job_file).artifacts},
            )
            self._complete_agent_semantic_review(job_file, root)
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                self.assertEqual(main(["continue", str(job_file)]), 0)

            plan = build_recovery_plan(job_file)
            self.assertEqual(plan.category, "complete")
            self.assertIn("verify", plan.primary_command or "")
            # status 推荐的那条 verify 必须真的通过，而不是必然 fail。
            self.assertEqual(verify_job(job_file)["status"], "pass")
            with redirect_stdout(StringIO()):
                self.assertEqual(main(shlex.split(plan.primary_command or "")[1:]), 0)

    def test_polish_translation_agent_wait_prints_next_command(self) -> None:
        """润色落到 Agent 等待时必须直接给出下一步命令。

        `run` / `continue` 的等待出口都把 `apply-*` 命令拼好了，这条命令此前只打印
        `mode: agent` 与 manifest 路径，用户得再跑一次 `xvt status` 才知道下一步。
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._standard_agent_translated_job(root)
            output = StringIO()

            with redirect_stdout(output):
                return_code = main(["polish-translation", str(job_file)])

            printed = output.getvalue()

        self.assertEqual(return_code, 0)
        self.assertIn("mode: agent", printed)
        self.assertIn(f"xvt apply-polish-translation {shlex.quote(str(job_file))}", printed)

    def test_polish_translation_keeps_non_waiting_output_unchanged(self) -> None:
        """非等待态（reused / API）不该被等待态导航污染。"""

        output = StringIO()
        result = TranslationRunResult("reused", (Path("/tmp/translated.srt"),))
        with (
            patch("xvt.cli.run_translation_polish", return_value=result),
            redirect_stdout(output),
        ):
            return_code = main(["polish-translation", "/tmp/job.json"])

        printed = output.getvalue()
        self.assertEqual(return_code, 0)
        self.assertEqual(printed, "mode: reused\n/tmp/translated.srt\n")

    def test_polish_translation_on_agent_one_shot_job_explains_unsupported(self) -> None:
        """Agent 一次成型的 polished Job 上补跑润色：报错要说清这类 Job 不适用。

        旧行为是「polished workflow has no valid translation draft checkpoint」+
        「恢复建议：当前目标已完成」两句拼在一起，读着互相打架，而真正的原因
        （`translate_and_polish` 从不写 `translation-draft-cues.json`）一句没说。
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._agent_one_shot_polished_job(root)
            self._complete_agent_semantic_review(job_file, root)
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                self.assertEqual(main(["continue", str(job_file)]), 0)
            errors = StringIO()

            with redirect_stdout(StringIO()), redirect_stderr(errors):
                return_code = main(["polish-translation", str(job_file)])

            printed = errors.getvalue()

        self.assertEqual(return_code, ExitCode.USER_ERROR)
        self.assertIn("translate_and_polish", printed)
        self.assertIn("translation-draft-cues.json", printed)
        self.assertNotIn("no valid translation draft checkpoint", printed)
        # 复现报告里的那一对：报错与「当前目标已完成」并排出现。修好报错之后这两句
        # 互相印证（这条路不适用 + 目标确实已完成），不再读着像自相矛盾。
        self.assertIn("当前目标已完成", printed)

    def test_apply_polish_translation_forwards_response(self) -> None:
        paths = (Path("/tmp/translated.srt"), Path("/tmp/bilingual.srt"))
        with patch("xvt.cli.apply_agent_translation_polish", return_value=paths) as apply:
            return_code = main(["apply-polish-translation", "/tmp/job.json", "/tmp/response.json"])

        self.assertEqual(return_code, 0)
        self.assertEqual(apply.call_args.args[:2], ("/tmp/job.json", "/tmp/response.json"))

    def test_apply_translation_review_fixes_forwards_response_and_prints_status(self) -> None:
        paths = (Path("/tmp/revision.json"), Path("/tmp/reviewed-cues.json"))
        output = StringIO()
        with (
            patch("xvt.cli.apply_translation_review_fixes", return_value=paths) as apply,
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "apply-translation-review-fixes",
                    "/tmp/job.json",
                    "/tmp/response.json",
                ]
            )

        self.assertEqual(return_code, 0)
        self.assertEqual(apply.call_args.args[:2], ("/tmp/job.json", "/tmp/response.json"))
        self.assertIn("xvt status /tmp/job.json", output.getvalue())

    def test_prepare_source_review_forwards_cues_and_prints_apply_command(self) -> None:
        path = Path("/tmp/source-review.json")
        output = StringIO()
        with (
            patch("xvt.cli.prepare_source_review", return_value=path) as prepare,
            redirect_stdout(output),
        ):
            return_code = main(
                ["prepare-source-review", "/tmp/job.json", "--cue", "3", "--cue", "5"]
            )

        self.assertEqual(return_code, 0)
        self.assertEqual(prepare.call_args.args[:2], ("/tmp/job.json", [3, 5]))
        self.assertIn("/tmp/source-review.srt", output.getvalue())
        self.assertIn("apply-source-review-fixes", output.getvalue())

    def test_apply_source_review_fixes_prints_the_impact_summary(self) -> None:
        """源文修订是不可逆的高成本操作，人读输出必须说清它把 Job 带到了哪里。

        此前只有四五行 artifact 路径加一行导航：用户看不到自己改了几条 cue、失效了多少
        下游、译文要不要重新付费翻译。
        """

        paths = (Path("/tmp/revision.json"), Path("/tmp/reviewed-cues.json"))
        output = StringIO()
        with (
            patch(
                "xvt.cli.apply_source_review_fixes",
                return_value=_source_revision_result(
                    paths,
                    changed_ids=(3, 4, 5, 9),
                    invalidated_kinds=("bilingual_ass", "translated_cues", "translated_srt"),
                    qa_status="needs_review",
                    retranslation_required=True,
                ),
            ),
            redirect_stdout(output),
        ):
            return_code = main(["apply-source-review-fixes", "/tmp/job.json", "/tmp/response.json"])

        self.assertEqual(return_code, 0)
        printed = output.getvalue()
        # 连号压成区间走的是既有的 _format_cue_ids，不另造一套展示规则。
        self.assertIn("revised 4 source cue(s): 3\u20135, 9", printed)
        self.assertIn("invalidated 3 downstream artifact(s): ", printed)
        self.assertIn("translated_cues", printed)
        self.assertIn("costs model calls", printed)
        self.assertIn("needs human review", printed)

    def test_apply_source_review_fixes_omits_the_cost_line_without_a_target_language(self) -> None:
        """纯源字幕 Job 没有译文产物，不该被告知要重新付费翻译。"""

        output = StringIO()
        with (
            patch(
                "xvt.cli.apply_source_review_fixes",
                return_value=_source_revision_result(
                    (Path("/tmp/revision.json"),),
                    changed_ids=(1,),
                    invalidated_kinds=("translation_context",),
                ),
            ),
            redirect_stdout(output),
        ):
            return_code = main(["apply-source-review-fixes", "/tmp/job.json", "/tmp/response.json"])

        self.assertEqual(return_code, 0)
        printed = output.getvalue()
        self.assertIn("revised 1 source cue(s): 1", printed)
        self.assertNotIn("costs model calls", printed)
        self.assertNotIn("needs human review", printed)

    def test_apply_source_review_fixes_puts_the_impact_on_the_jsonl_terminal_event(self) -> None:
        """机器消费方走同一组字段，不必去解析人读摘要。"""

        events = StringIO()
        with (
            patch(
                "xvt.cli.apply_source_review_fixes",
                return_value=_source_revision_result(
                    (Path("/tmp/revision.json"),),
                    changed_ids=(2, 7),
                    invalidated_kinds=("translated_cues",),
                    qa_status="warning",
                    retranslation_required=True,
                ),
            ),
            redirect_stdout(events),
        ):
            return_code = main(
                [
                    "apply-source-review-fixes",
                    "/tmp/job.json",
                    "/tmp/response.json",
                    "--events-jsonl",
                ]
            )

        self.assertEqual(return_code, 0)
        completed = [
            json.loads(line)
            for line in events.getvalue().splitlines()
            if line.strip() and json.loads(line)["type"] == "cli_completed"
        ]
        self.assertEqual(len(completed), 1)
        payload = completed[0]["data"]
        self.assertEqual(payload["changed_cue_count"], 2)
        self.assertEqual(payload["invalidated_kinds"], ["translated_cues"])
        self.assertEqual(payload["qa_status"], "warning")
        # 机器侧从 invalidated_kinds 推不出这一条，必须显式给。
        self.assertIs(payload["retranslation_required"], True)

    def test_apply_source_review_fixes_forwards_response_and_prints_status(self) -> None:
        paths = (Path("/tmp/revision.json"), Path("/tmp/reviewed-cues.json"))
        output = StringIO()
        with (
            patch(
                "xvt.cli.apply_source_review_fixes", return_value=_source_revision_result(paths)
            ) as apply,
            redirect_stdout(output),
        ):
            return_code = main(["apply-source-review-fixes", "/tmp/job.json", "/tmp/response.json"])

        self.assertEqual(return_code, 0)
        self.assertEqual(apply.call_args.args[:2], ("/tmp/job.json", "/tmp/response.json"))
        self.assertIn("xvt status /tmp/job.json", output.getvalue())

    def _write_response(self, directory: str, payload: dict[str, object]) -> str:
        path = Path(directory) / "response.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def test_apply_routes_source_review_fixes_by_task(self) -> None:
        paths = (Path("/tmp/revision.json"),)
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"task": "source_review_fixes"})
            with (
                patch(
                    "xvt.cli.apply_source_review_fixes", return_value=_source_revision_result(paths)
                ) as apply,
                redirect_stdout(StringIO()),
            ):
                return_code = main(["apply", "/tmp/job.json", response])

        self.assertEqual(return_code, 0)
        self.assertEqual(apply.call_args.args[:2], ("/tmp/job.json", response))

    def test_apply_routes_translation_review_fixes_by_task(self) -> None:
        paths = (Path("/tmp/revision.json"),)
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"task": "translation_review_fixes"})
            with (
                patch("xvt.cli.apply_translation_review_fixes", return_value=paths) as apply,
                redirect_stdout(StringIO()),
            ):
                return_code = main(["apply", "/tmp/job.json", response])

        self.assertEqual(return_code, 0)
        self.assertEqual(apply.call_args.args[:2], ("/tmp/job.json", response))

    def test_apply_routes_semantic_review_by_task(self) -> None:
        result = SimpleNamespace(status="completed", paths=(Path("/tmp/reviewed.json"),))
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"task": "semantic_review_and_repair"})
            with (
                patch("xvt.cli.apply_agent_semantic_review", return_value=result) as apply,
                redirect_stdout(StringIO()),
            ):
                return_code = main(["apply", "/tmp/job.json", response])

        self.assertEqual(return_code, 0)
        self.assertEqual(apply.call_args.args[:2], ("/tmp/job.json", response))

    def test_apply_continue_runs_workflow_after_agent_response(self) -> None:
        result = SimpleNamespace(status="completed", paths=(Path("/tmp/reviewed.json"),))
        workflow_result = WorkflowResult("completed", Path("/tmp/job.json"), (), None)
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"task": "semantic_review_only"})
            with (
                patch("xvt.cli.apply_agent_semantic_review", return_value=result),
                patch("xvt.cli.load_job", return_value=Job("job-1", "", "", "input", "/tmp", {})),
                patch("xvt.cli.get_workflow_config", return_value=SimpleNamespace()),
                patch(
                    "xvt.cli.continue_workflow", return_value=workflow_result
                ) as continue_workflow,
                redirect_stdout(StringIO()),
            ):
                return_code = main(["apply", "/tmp/job.json", response, "--continue"])

        self.assertEqual(return_code, 0)
        continue_workflow.assert_called_once()

    def test_apply_continue_suppresses_intermediate_recovery_summary(self) -> None:
        paths = (Path("/tmp/revision.json"), Path("/tmp/reviewed.json"))
        workflow_result = WorkflowResult("completed", Path("/tmp/job.json"), (), None)
        output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"task": "translation_review_fixes"})
            with (
                patch("xvt.cli.apply_translation_review_fixes", return_value=paths),
                patch("xvt.cli.load_job", return_value=Job("job-1", "", "", "input", "/tmp", {})),
                patch("xvt.cli.get_workflow_config", return_value=SimpleNamespace()),
                patch("xvt.cli.continue_workflow", return_value=workflow_result),
                patch("xvt.cli._print_recovery_navigation") as recovery,
                redirect_stdout(output),
            ):
                return_code = main(["apply", "/tmp/job.json", response, "--continue"])

        self.assertEqual(return_code, 0)
        self.assertEqual(output.getvalue(), "/tmp/job.json\n")
        recovery.assert_not_called()

    def test_apply_continue_jsonl_contains_only_json_events(self) -> None:
        result = SimpleNamespace(status="completed", paths=(Path("/tmp/reviewed.json"),))
        workflow_result = WorkflowResult("completed", Path("/tmp/job.json"), (), None)
        output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"task": "semantic_review_only"})
            with (
                patch("xvt.cli.apply_agent_semantic_review", return_value=result),
                patch("xvt.cli.load_job", return_value=Job("job-1", "", "", "input", "/tmp", {})),
                patch("xvt.cli.get_workflow_config", return_value=SimpleNamespace()),
                patch("xvt.cli.continue_workflow", return_value=workflow_result),
                redirect_stdout(output),
            ):
                return_code = main(
                    [
                        "apply",
                        "/tmp/job.json",
                        response,
                        "--continue",
                        "--events-jsonl",
                    ]
                )

        lines = [line for line in output.getvalue().splitlines() if line]
        events = [json.loads(line) for line in lines]
        self.assertEqual(return_code, 0)
        self.assertTrue(events)
        self.assertEqual(events[-1]["type"], "cli_completed")
        self.assertNotIn("/tmp/reviewed.json", lines)

    def test_apply_continue_rejects_source_review(self) -> None:
        errors = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"task": "source_review_fixes"})
            with redirect_stderr(errors):
                return_code = main(["apply", "/tmp/job.json", response, "--continue"])

        self.assertEqual(return_code, 2)
        self.assertIn("invalidate translation and downstream", errors.getvalue())

    def test_apply_routes_polished_translation_and_resolves_target_language(self) -> None:
        job = Job("job-1", "", "", "input", "/tmp", {})
        job.config["target_language"] = "zh"
        paths = (Path("/tmp/translated.json"),)
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"task": "translate_and_polish"})
            with (
                patch("xvt.cli.apply_agent_translation", return_value=paths) as apply,
                patch("xvt.cli.load_job", return_value=job),
                redirect_stdout(StringIO()),
            ):
                return_code = main(["apply", "/tmp/job.json", response])

        self.assertEqual(return_code, 0)
        self.assertEqual(apply.call_args.kwargs["target_language"], "zh")

    def test_apply_routes_by_advance_step_when_response_has_no_task(self) -> None:
        job = Job("job-1", "", "", "input", "/tmp", {})
        paths = (Path("/tmp/polished.json"),)
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"fingerprint": "abc", "items": []})
            with (
                patch("xvt.cli.apply_agent_translation_polish", return_value=paths) as apply,
                patch("xvt.cli.load_job", return_value=job),
                patch("xvt.cli.get_workflow_config", return_value=SimpleNamespace()),
                patch("xvt.cli.plan_advance_steps", return_value=("await_agent_polish",)),
                redirect_stdout(StringIO()),
            ):
                return_code = main(["apply", "/tmp/job.json", response])

        self.assertEqual(return_code, 0)
        self.assertEqual(apply.call_args.args[:2], ("/tmp/job.json", response))

    def test_apply_rejects_unknown_task(self) -> None:
        errors = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"task": "not_a_real_task"})
            with redirect_stderr(errors):
                return_code = main(["apply", "/tmp/job.json", response])

        self.assertNotEqual(return_code, 0)
        self.assertIn("not_a_real_task", errors.getvalue())

    def test_apply_points_retranslate_cues_responses_at_the_manual_command(self) -> None:
        """retranslate_cues 有真实响应但不可自动路由，报错必须给出可复制的手工命令。"""
        errors = StringIO()
        events = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(
                directory,
                {"task": "retranslate_cues", "fingerprint": "abc", "items": []},
            )
            with redirect_stderr(errors), redirect_stdout(events):
                return_code = main(["apply", "/tmp/job.json", response, "--events-jsonl"])

        message = errors.getvalue()
        event = json.loads(events.getvalue())
        self.assertEqual(return_code, 2)
        self.assertEqual(event["type"], "cli_failed")
        self.assertEqual(event["data"]["error"]["category"], "invalid_input")
        self.assertIn("xvt apply-cue-retranslation", message)
        self.assertIn("--cue", message)
        self.assertIn("--target-language", message)
        self.assertIn("cue-retranslation-batches.json", message)
        self.assertNotIn("unknown task", message)

    def test_apply_guides_task_less_cue_retranslation_responses(self) -> None:
        """协议一致的重译响应只有 fingerprint + items，没有 task：只能靠 Job 状态识别。

        此前它落到步骤路由回退，被报成「job is not awaiting Agent input」——而这个 Job 的
        TRANSLATE stage 明明是 awaiting_input，用户按提示去看 status 又被告知已完成，死环。
        """

        errors = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = create_job("/tmp/input.mp4", root)
            artifacts = root / "jobs" / job.id / "artifacts"
            artifacts.mkdir()
            source_path = artifacts / "source-cues.json"
            source_path.write_text(
                json.dumps(
                    [
                        {"id": 1, "start_ms": 0, "end_ms": 1000, "source_text": "First"},
                        {"id": 2, "start_ms": 1000, "end_ms": 2000, "source_text": "Second"},
                    ]
                ),
                encoding="utf-8",
            )
            translated_path = artifacts / "translated-cues.json"
            translated_path.write_text(
                json.dumps(
                    [
                        {
                            "id": 1,
                            "start_ms": 0,
                            "end_ms": 1000,
                            "source_text": "First",
                            "target_text": "旧译文一",
                            "target_language": "zh-CN",
                        },
                        {
                            "id": 2,
                            "start_ms": 1000,
                            "end_ms": 2000,
                            "source_text": "Second",
                            "target_text": "旧译文二",
                            "target_language": "zh-CN",
                        },
                    ]
                ),
                encoding="utf-8",
            )
            # 必须带 checksum：没有 checksum 的产物在 valid_artifact_path 里算不上有效，
            # 计划会退化成「重新翻译」，测不到本用例要盯的步骤路由回退。
            job.artifacts.extend(
                [
                    Artifact("source_cues", str(source_path), file_checksum(source_path)),
                    Artifact(
                        "translated_cues", str(translated_path), file_checksum(translated_path)
                    ),
                ]
            )
            # 端到端 Job（有 workflow 目标）才会走到步骤路由回退，正是报「not awaiting」的那条路。
            job.config["workflow"] = {"target_language": "zh-CN"}
            job_file = save_job(job)
            manifest = retranslate_cues(
                job_file,
                cue_ids=(1,),
                target_language="zh-CN",
                provider="agent",
            ).paths[0]
            fingerprint = json.loads(manifest.read_text(encoding="utf-8"))["fingerprint"]
            persisted = json.loads(Path(job_file).read_text(encoding="utf-8"))
            self.assertEqual(persisted["stages"]["translate"]["status"], "awaiting_input")

            response = self._write_response(
                directory,
                {"fingerprint": fingerprint, "items": [{"id": 1, "text": "新译文一"}]},
            )
            with redirect_stderr(errors):
                return_code = main(["apply", str(job_file), response])

        message = errors.getvalue()
        self.assertEqual(return_code, 2)
        self.assertIn("xvt apply-cue-retranslation", message)
        self.assertIn("--cue", message)
        self.assertIn("--target-language", message)
        self.assertNotIn("not awaiting Agent input", message)

    def test_apply_routes_polish_response_despite_a_stale_retranslation_manifest(self) -> None:
        """回归修复：重译回填后再进入润色等待，残留 manifest 不得顶掉合法的润色回填。

        ``cue_retranslation_batches`` 只派生自 ``source_cues``，译文被改写时不会失效，
        因此回填后它仍然 checksum 有效。此前 `xvt apply` 只看「stage 在等输入 + manifest
        有效」，会拒绝一条合法的润色响应并指向 apply-cue-retranslation，而同一时刻
        `status` 说「等待润色回填，用 xvt apply」——两者互相矛盾。
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.srt"
            source.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nHello.\n",
                encoding="utf-8",
            )
            job = run_subtitle_transcription(source, root, language="en")
            job_file = get_job_file(job)
            set_workflow_config(
                job,
                WorkflowConfig(target_language="zh-CN", provider="agent", batch_size=1),
            )
            save_job(job)
            prepare_agent_translation(
                job_file,
                source_language="en",
                target_language="zh-CN",
                await_input=False,
            )
            apply_agent_translation(
                job_file,
                self._write_response(directory, {"items": [{"id": 1, "text": "译文一"}]}),
                target_language="zh-CN",
            )
            manifest_path = retranslate_cues(
                job_file,
                cue_ids=(1,),
                target_language="zh-CN",
                provider="agent",
            ).paths[0]
            fingerprint = json.loads(manifest_path.read_text(encoding="utf-8"))["fingerprint"]
            cue_response = root / "cue-response.json"
            cue_response.write_text(
                json.dumps({"fingerprint": fingerprint, "items": [{"id": 1, "text": "重译一"}]}),
                encoding="utf-8",
            )
            apply_cue_retranslation(job_file, cue_response, cue_ids=(1,), target_language="zh-CN")
            polish_manifest = run_translation_polish(job_file).paths[0]
            polish_fingerprint = json.loads(polish_manifest.read_text(encoding="utf-8"))[
                "fingerprint"
            ]
            polish_response = root / "polish-response.json"
            polish_response.write_text(
                json.dumps(
                    {
                        "fingerprint": polish_fingerprint,
                        "items": [{"id": 1, "text": "润色一"}],
                    }
                ),
                encoding="utf-8",
            )
            # 前提：残留 manifest 仍然 checksum 有效，否则这条用例测不到 E5。
            self.assertIsNotNone(
                valid_artifact_path(load_job(job_file), "cue_retranslation_batches")
            )

            with redirect_stdout(StringIO()):
                return_code = main(["apply", str(job_file), str(polish_response)])

            self.assertEqual(return_code, 0)
            self.assertIn(
                "translation_polished_cues",
                {artifact.kind for artifact in load_job(job_file).artifacts},
            )

    def test_apply_routes_a_full_round_response_on_a_satisfied_job(self) -> None:
        """回归修复：译文目标已满足的 Job 上新开的整轮等待必须能被统一 apply 路由。

        旧行为里 ``plan_advance_steps`` 因 ``_translation_satisfied`` 为真返回空计划，
        统一入口只能报「response file has no task field, and the job is not awaiting
        Agent input」，而 ``status`` 同时宣布已完成——用户只剩下自己猜
        ``apply-translation`` 这一条路。
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.srt"
            source.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nHello.\n",
                encoding="utf-8",
            )
            job = run_subtitle_transcription(source, root, language="en")
            job_file = get_job_file(job)
            set_workflow_config(
                job,
                WorkflowConfig(target_language="zh-CN", provider="agent", batch_size=1),
            )
            save_job(job)
            prepare_agent_translation(
                job_file,
                source_language="en",
                target_language="zh-CN",
                await_input=False,
            )
            apply_agent_translation(
                job_file,
                self._write_response(directory, {"items": [{"id": 1, "text": "译文一"}]}),
                target_language="zh-CN",
            )
            # 用户按 status 的提示放弃重译、改跑一轮完整翻译。
            retranslate_cues(
                job_file,
                cue_ids=(1,),
                target_language="zh-CN",
                provider="agent",
            )
            prepare_agent_translation(
                job_file,
                source_language="en",
                target_language="zh-CN",
                await_input=True,
            )
            full_response = root / "full-response.json"
            full_response.write_text(
                json.dumps({"items": [{"id": 1, "text": "整轮新译文"}]}),
                encoding="utf-8",
            )

            with redirect_stdout(StringIO()):
                return_code = main(["apply", str(job_file), str(full_response)])

            self.assertEqual(return_code, 0)
            translated = valid_artifact_path(load_job(job_file), "translated_cues")
            self.assertIsNotNone(translated)
            assert translated is not None
            self.assertIn("整轮新译文", translated.read_text(encoding="utf-8"))

    def test_apply_reports_the_invoked_command_name_in_events(self) -> None:
        """成功与失败必须报同一个子命令名，且是用户实际执行的 `apply`。"""
        paths = (Path("/tmp/revision.json"),)
        completed = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"task": "source_review_fixes"})
            with (
                patch(
                    "xvt.cli.apply_source_review_fixes", return_value=_source_revision_result(paths)
                ),
                redirect_stdout(completed),
            ):
                main(["apply", "/tmp/job.json", response, "--events-jsonl"])

            failed = StringIO()
            with (
                patch(
                    "xvt.cli.apply_source_review_fixes",
                    side_effect=ValueError("bad revision"),
                ),
                redirect_stdout(failed),
                redirect_stderr(StringIO()),
            ):
                main(["apply", "/tmp/job.json", response, "--events-jsonl"])

        success_event = json.loads(completed.getvalue())
        failure_event = json.loads(failed.getvalue())
        self.assertEqual(success_event["type"], "cli_completed")
        self.assertEqual(failure_event["type"], "cli_failed")
        self.assertEqual(success_event["data"]["command"], "apply")
        self.assertEqual(failure_event["data"]["command"], "apply")

    def test_apply_rejects_atomic_job_without_workflow_goal(self) -> None:
        job = Job("job-1", "", "", "input", "/tmp", {})
        errors = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"items": []})
            with (
                patch("xvt.cli.load_job", return_value=job),
                patch("xvt.cli.get_workflow_config", return_value=None),
                redirect_stderr(errors),
            ):
                return_code = main(["apply", "/tmp/job.json", response])

        self.assertNotEqual(return_code, 0)
        self.assertIn("no persisted workflow goal", errors.getvalue())

    def test_apply_continue_rejects_atomic_review_before_mutation(self) -> None:
        job = Job("job-1", "", "", "input", "/tmp", {})
        errors = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"task": "translation_review_fixes"})
            with (
                patch("xvt.cli.load_job", return_value=job),
                patch("xvt.cli.get_workflow_config", return_value=None),
                patch("xvt.cli.apply_translation_review_fixes") as apply,
                redirect_stderr(errors),
            ):
                return_code = main(["apply", "/tmp/job.json", response, "--continue"])

        self.assertEqual(return_code, 2)
        self.assertIn("persisted end-to-end workflow goal", errors.getvalue())
        apply.assert_not_called()

    def test_apply_rejects_when_job_is_not_awaiting_input(self) -> None:
        job = Job("job-1", "", "", "input", "/tmp", {"workflow": {}})
        errors = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            response = self._write_response(directory, {"items": []})
            with (
                patch("xvt.cli.load_job", return_value=job),
                patch("xvt.cli.get_workflow_config", return_value=SimpleNamespace()),
                patch("xvt.cli.plan_advance_steps", return_value=("burn",)),
                redirect_stderr(errors),
            ):
                return_code = main(["apply", "/tmp/job.json", response])

        self.assertNotEqual(return_code, 0)
        self.assertIn("not awaiting Agent input", errors.getvalue())

    def test_apply_reports_unreadable_response_as_user_input_error(self) -> None:
        """缺文件 / 喂字幕都是用户输入错误，不能落到 dependency_or_process。"""
        errors = StringIO()
        with redirect_stderr(errors):
            missing_code = main(["apply", "/tmp/job.json", "/tmp/does-not-exist.json"])
        self.assertEqual(missing_code, 2)

        subtitle_errors = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            subtitle = Path(directory) / "translated.srt"
            subtitle.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\n你好。\n",
                encoding="utf-8",
            )
            with redirect_stderr(subtitle_errors):
                return_code = main(["apply", "/tmp/job.json", str(subtitle)])

        self.assertEqual(return_code, 2)
        self.assertIn("import-translation", subtitle_errors.getvalue())

    def test_apply_reports_non_utf8_response_with_encoding_guidance(self) -> None:
        """非 UTF-8 响应同样是用户输入错误（2），且要给出转码引导而不是裸 codec 报错。"""

        errors = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            response = Path(directory) / "response.json"
            # latin-1 的 0xe9 不是合法 UTF-8 续字节：read_text 抛 UnicodeDecodeError。
            response.write_bytes(b'{"task": "translate", "note": "caf\xe9"}')
            with redirect_stderr(errors):
                return_code = main(["apply", "/tmp/job.json", str(response)])

        self.assertEqual(return_code, 2)
        rendered = errors.getvalue()
        self.assertIn("cannot read response file", rendered)
        self.assertIn("iconv", rendered)

    def test_apply_routes_review_srt_by_its_generated_name(self) -> None:
        """人工修订 SRT 是修订通道的载体，必须按固定文件名路由而不是当译文字幕拒掉。"""
        paths = (Path("/tmp/revision.json"), Path("/tmp/reviewed.json"))
        with tempfile.TemporaryDirectory() as directory:
            stem = translation_review_stem("0123456789abcdef0123456789abcdef")
            review = Path(directory) / f"{stem}.srt"
            review.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\n#1\n你好，朋友。\n",
                encoding="utf-8",
            )
            with (
                patch("xvt.cli.apply_translation_review_fixes", return_value=paths) as apply,
                redirect_stdout(StringIO()),
            ):
                return_code = main(["apply", "/tmp/job.json", str(review)])

        self.assertEqual(return_code, 0)
        self.assertEqual(apply.call_args.args[:2], ("/tmp/job.json", str(review)))

    def test_apply_review_srt_continue_runs_workflow(self) -> None:
        paths = (Path("/tmp/revision.json"), Path("/tmp/reviewed.json"))
        workflow_result = WorkflowResult("completed", Path("/tmp/job.json"), (), None)
        with tempfile.TemporaryDirectory() as directory:
            stem = translation_review_stem("0123456789abcdef0123456789abcdef")
            review = Path(directory) / f"{stem}.srt"
            review.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\n#1\n你好，朋友。\n",
                encoding="utf-8",
            )
            with (
                patch("xvt.cli.apply_translation_review_fixes", return_value=paths),
                patch("xvt.cli.load_job", return_value=Job("job-1", "", "", "input", "/tmp", {})),
                patch("xvt.cli.get_workflow_config", return_value=SimpleNamespace()),
                patch("xvt.cli.continue_workflow", return_value=workflow_result) as continue_job,
                redirect_stdout(StringIO()),
            ):
                return_code = main(["apply", "/tmp/job.json", str(review), "--continue"])

        self.assertEqual(return_code, 0)
        continue_job.assert_called_once()

    def test_apply_routes_source_review_srt_by_its_generated_name(self) -> None:
        paths = (Path("/tmp/revision.json"), Path("/tmp/reviewed.json"))
        with tempfile.TemporaryDirectory() as directory:
            stem = source_review_stem("0123456789abcdef0123456789abcdef")
            review = Path(directory) / f"{stem}.srt"
            review.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\n#1\nHello.\n",
                encoding="utf-8",
            )
            with (
                patch(
                    "xvt.cli.apply_source_review_fixes", return_value=_source_revision_result(paths)
                ) as apply,
                redirect_stdout(StringIO()),
            ):
                return_code = main(["apply", "/tmp/job.json", str(review)])

        self.assertEqual(return_code, 0)
        self.assertEqual(apply.call_args.args[:2], ("/tmp/job.json", str(review)))

    def test_apply_routes_real_agent_translation_job_end_to_end(self) -> None:
        """不 mock 任何路由/实现，验证 _STEP_ROUTES 的 key 与真实 planner 对得上。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.srt"
            source.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nHello.\n"
                "\n2\n00:00:01,000 --> 00:00:02,000\nGoodbye.\n",
                encoding="utf-8",
            )
            job = run_subtitle_transcription(source, root, language="en")
            set_workflow_config(
                job,
                WorkflowConfig(target_language="zh-CN"),
            )
            save_job(job)
            job_file = str(get_job_file(job))
            manifest_path = prepare_agent_translation(
                job_file,
                source_language="en",
                target_language="zh-CN",
            )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            cue_ids = [item["id"] for batch in manifest["batches"] for item in batch["items"]]
            self.assertTrue(cue_ids)
            response = self._write_response(
                directory,
                {"items": [{"id": cue_id, "text": f"译文 {cue_id}"} for cue_id in cue_ids]},
            )

            with redirect_stdout(StringIO()):
                return_code = main(["apply", job_file, response])

            self.assertEqual(return_code, 0)
            applied = load_job(job_file)
            self.assertIn("translated_cues", {artifact.kind for artifact in applied.artifacts})

    def test_step_routes_keys_match_workflow_await_steps(self) -> None:
        """路由表的 key 必须与真实实现同源，避免改名后静默失配。

        不可自动路由的等待步骤必须显式登记在 ``_UNROUTABLE_AWAIT_STEPS`` 里
        （apply-cue-retranslation 需要 xvt apply 拿不到的 --cue / --target-language），
        新增等待步骤时必须在两张表之一里表态，否则这条断言会红。
        """
        self.assertEqual(set(_STEP_ROUTES), set(AWAIT_STEPS) - _UNROUTABLE_AWAIT_STEPS)
        self.assertLessEqual(_UNROUTABLE_AWAIT_STEPS, AWAIT_STEPS)
        self.assertFalse(_UNROUTABLE_AWAIT_STEPS & set(_STEP_ROUTES))
        self.assertIn(SOURCE_REVIEW_TASK, _TASK_ROUTES)
        self.assertIn(TRANSLATION_REVIEW_TASK, _TASK_ROUTES)

    def test_review_srt_pattern_matches_generated_stem(self) -> None:
        """统一入口的形状正则必须认得模板真实写出的文件名，改名不能静默失配。"""
        fingerprint = "0123456789abcdef0123456789abcdef"
        source_stem = source_review_stem(fingerprint)
        translation_stem = translation_review_stem(fingerprint)
        self.assertIsNotNone(_SOURCE_REVIEW_SRT_NAME.match(source_stem))
        self.assertIsNone(_SOURCE_REVIEW_SRT_NAME.match(f"{source_stem}-extra"))
        self.assertIsNotNone(_TRANSLATION_REVIEW_SRT_NAME.match(translation_stem))
        self.assertIsNone(_TRANSLATION_REVIEW_SRT_NAME.match(f"{translation_stem}-extra"))

    def test_inspect_prints_json(self) -> None:
        output = StringIO()
        with (
            patch("xvt.cli.inspect_input", return_value={"kind": "local", "duration_ms": 1000}),
            redirect_stdout(output),
        ):
            return_code = main(["inspect", "/tmp/video.mp4", "--json"])

        self.assertEqual(return_code, 0)
        self.assertEqual(json.loads(output.getvalue())["duration_ms"], 1000)

    def test_root_help_describes_default_path_and_advanced_commands(self) -> None:
        output = StringIO()
        error_output = StringIO()
        with redirect_stdout(output), redirect_stderr(error_output):
            with self.assertRaises(SystemExit) as raised:
                main(["--help"])

        self.assertEqual(raised.exception.code, 0)
        help_text = output.getvalue() + error_output.getvalue()
        self.assertIn("run → status → continue", help_text)
        self.assertIn("recommended path:", help_text)
        self.assertIn("--translation-quality standard|polished", help_text)
        self.assertIn("[advanced]", help_text)
        self.assertIn("resume ≠ continue", help_text)
        normalized_help = " ".join(help_text.split())
        self.assertIn("re-run source QA, then inspect status", normalized_help)

    def test_status_reads_job_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job = create_job("/tmp/input.mp4", directory)
            output = StringIO()
            with redirect_stdout(output):
                return_code = main(["status", str(get_job_file(job)), "--json"])

        self.assertEqual(return_code, 0)
        status = json.loads(output.getvalue())
        self.assertEqual(status["id"], job.id)
        self.assertEqual(status["recovery_plan"]["category"], "unrecoverable")
        self.assertIsNone(status["recovery_plan"]["primary_command"])

    def test_status_rejects_malformed_job_without_traceback(self) -> None:
        output = StringIO()
        error_output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            job_file = Path(directory) / "job.json"
            job_file.write_text('{"schema_version": 1}', encoding="utf-8")
            with redirect_stdout(output), redirect_stderr(error_output):
                return_code = main(["status", str(job_file), "--json"])

        self.assertEqual(return_code, 2)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("Invalid job file: missing fields", error_output.getvalue())
        self.assertNotIn("Traceback", error_output.getvalue())

    def test_status_uses_persisted_workflow_goal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job = create_job("/tmp/input.mp4", directory)
            job.config["workflow"] = {"target_language": "zh-CN", "burn": True}
            save_job(job)
            output = StringIO()
            with redirect_stdout(output):
                return_code = main(["status", str(get_job_file(job)), "--json"])

        self.assertEqual(return_code, 0)
        status = json.loads(output.getvalue())
        self.assertEqual(status["recovery_plan"]["category"], "unrecoverable")
        self.assertNotIn("xvt continue", status["next_action"])

    def test_status_exposes_relink_navigation_in_plain_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = self._missing_relinkable_burned_job(Path(directory))
            plain_output = StringIO()
            with redirect_stdout(plain_output):
                plain_code = main(["status", str(job_file)])
            json_output = StringIO()
            with redirect_stdout(json_output):
                json_code = main(["status", str(job_file), "--json"])

        self.assertEqual(plain_code, 0)
        self.assertIn("awaiting_input", plain_output.getvalue())
        self.assertIn("relink-burned-output", plain_output.getvalue())
        self.assertIn("EXISTING_VIDEO", plain_output.getvalue())
        self.assertIn("alternative: xvt continue", plain_output.getvalue())
        self.assertLess(
            plain_output.getvalue().index("next: xvt relink-burned-output"),
            plain_output.getvalue().index("alternative: xvt continue"),
        )
        self.assertEqual(json_code, 0)
        status = json.loads(json_output.getvalue())
        plan = status["recovery_plan"]
        self.assertEqual(plan["category"], "awaiting_input")
        self.assertIn("relink-burned-output", plan["primary_command"])
        self.assertEqual(plan["advance_steps"], ["burn"])
        self.assertEqual(status["next_action"], plan["primary_command"])

    def test_verify_json_returns_verify_failed_exit_code_for_invalid_artifact(self) -> None:
        output = StringIO()
        report = {"status": "fail", "artifacts": []}
        with (
            patch("xvt.cli.verify_job", return_value=report),
            redirect_stdout(output),
        ):
            return_code = main(["verify", "/tmp/job.json", "--json"])

        self.assertEqual(return_code, 5)
        self.assertEqual(json.loads(output.getvalue())["status"], "fail")

    def test_relink_burned_output_dispatches_and_prints_path(self) -> None:
        output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            job_file = Path(directory) / "job.json"
            job_file.write_text("{}", encoding="utf-8")
            candidate = Path(directory) / "saved.mp4"
            candidate.write_bytes(b"video")
            with (
                patch(
                    "xvt.cli.relink_burned_output",
                    return_value=candidate.resolve(),
                ) as relink,
                redirect_stdout(output),
            ):
                return_code = main(["relink-burned-output", str(job_file), str(candidate)])

        self.assertEqual(return_code, 0)
        self.assertEqual(relink.call_args.args, (str(job_file), str(candidate)))
        self.assertIn(str(candidate.resolve()), output.getvalue())

    def test_relink_burned_output_jsonl_reports_cli_completion(self) -> None:
        output = StringIO()

        def relink_with_events(_job_file, _candidate, *, event_sink):
            event_sink(
                create_event(
                    EventType.ARTIFACT_INVALIDATED,
                    job_id="job-1",
                    kind="burned_video",
                    path="/tmp/old.mp4",
                )
            )
            event_sink(
                create_event(
                    EventType.ARTIFACT_CREATED,
                    job_id="job-1",
                    kind="burned_video",
                    path=str(candidate.resolve()),
                )
            )
            return candidate.resolve()

        with tempfile.TemporaryDirectory() as directory:
            job_file = Path(directory) / "job.json"
            job_file.write_text("{}", encoding="utf-8")
            candidate = Path(directory) / "saved.mp4"
            candidate.write_bytes(b"video")
            with (
                patch(
                    "xvt.cli.relink_burned_output",
                    side_effect=relink_with_events,
                ),
                redirect_stdout(output),
            ):
                return_code = main(
                    [
                        "relink-burned-output",
                        str(job_file),
                        str(candidate),
                        "--events-jsonl",
                    ]
                )

        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(return_code, 0)
        self.assertEqual(
            [event["type"] for event in events],
            ["artifact_invalidated", "artifact_created", "cli_completed"],
        )
        self.assertEqual(events[-1]["data"]["command"], "relink-burned-output")
        self.assertEqual(events[-1]["data"]["artifacts"], [str(candidate.resolve())])

    def test_relink_source_media_dispatches_and_prints_path(self) -> None:
        output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            job_file = Path(directory) / "job.json"
            job_file.write_text("{}", encoding="utf-8")
            moved = Path(directory) / "newhome.mp4"
            moved.write_bytes(b"video")
            with (
                patch(
                    "xvt.cli.relink_source_media",
                    return_value=moved.resolve(),
                ) as relink,
                redirect_stdout(output),
            ):
                return_code = main(["relink-source-media", str(job_file), str(moved)])

        self.assertEqual(return_code, 0)
        self.assertEqual(relink.call_args.args, (str(job_file), str(moved)))
        self.assertIn(str(moved.resolve()), output.getvalue())

    def test_relink_source_media_jsonl_reports_cli_completion_only(self) -> None:
        """重指路径不改 artifact 登记，因此刻意**不发** artifact 事件，只有 CLI 终态。

        ``relink-burned-output`` 发 ``artifact_invalidated`` / ``artifact_created``
        是因为它真的改写了 ``burned_video`` 的登记路径；这条命令只改
        ``config.workflow.burn_media``，借用 artifact 事件会谎报产物变动。
        """

        output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            job_file = Path(directory) / "job.json"
            job_file.write_text("{}", encoding="utf-8")
            moved = Path(directory) / "newhome.mp4"
            moved.write_bytes(b"video")
            with (
                patch("xvt.cli.relink_source_media", return_value=moved.resolve()),
                redirect_stdout(output),
            ):
                return_code = main(
                    [
                        "relink-source-media",
                        str(job_file),
                        str(moved),
                        "--events-jsonl",
                    ]
                )

        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(return_code, 0)
        self.assertEqual([event["type"] for event in events], ["cli_completed"])
        self.assertEqual(events[-1]["data"]["command"], "relink-source-media")
        self.assertEqual(events[-1]["data"]["media"], str(moved.resolve()))

    def test_resume_prints_job_file(self) -> None:
        output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            job = create_job("/tmp/input.mp4", directory)
            with (
                patch("xvt.cli.resume_job", return_value=job) as resume,
                redirect_stdout(output),
            ):
                return_code = main(["resume", str(get_job_file(job))])

        self.assertEqual(return_code, 0)
        resume.assert_called_once()
        self.assertEqual(output.getvalue(), f"{get_job_file(job)}\n")

    def test_resume_jsonl_waiting_for_subtitle_review_has_no_cli_completed(self) -> None:
        output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            job = create_job("/tmp/input.mp4", directory)
            job.stages[StageName.SUBTITLE_QA].status = StageStatus.AWAITING_INPUT

            def resume_waiting(_job_file, *, event_sink):
                event_sink(
                    create_event(
                        EventType.STAGE_WAITING,
                        stage="subtitle_qa",
                        status="awaiting_input",
                    )
                )
                return job

            with (
                patch("xvt.cli.resume_job", side_effect=resume_waiting),
                redirect_stdout(output),
            ):
                return_code = main(["resume", str(get_job_file(job)), "--events-jsonl"])

        events = [json.loads(line) for line in output.getvalue().splitlines() if line]
        self.assertEqual(return_code, 0)
        self.assertEqual([event["type"] for event in events], ["stage_waiting"])
        self.assertNotIn("cli_completed", {event["type"] for event in events})

    def test_rebuild_source_dispatches_and_prints_next_workflow_command(self) -> None:
        output = StringIO()
        result = RebuildSourceResult(
            Path("/tmp/source-cues.json"),
            Path("/tmp/source.srt"),
            Path("/tmp/qa.json"),
            Path("/tmp/source-selection.json"),
        )
        job = Job("job-1", "", "", "input", "/tmp", {"workflow": {}})
        with (
            patch("xvt.cli.rebuild_source", return_value=result) as rebuild,
            patch("xvt.cli.load_job", return_value=job),
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "rebuild-source",
                    "/tmp/job.json",
                    "--strategy",
                    "asr",
                    "--cookies-from-browser",
                    "chrome",
                    "--proxy",
                    "http://127.0.0.1:7890",
                ]
            )

        self.assertEqual(return_code, 0)
        self.assertEqual(rebuild.call_args.kwargs["strategy"], "asr")
        self.assertEqual(rebuild.call_args.kwargs["cookies_from_browser"], "chrome")
        self.assertIn("已使用 ASR 重建源字幕", output.getvalue())
        self.assertIn(
            f"xvt continue {shlex.quote(str(Path('/tmp/job.json').resolve()))}",
            output.getvalue(),
        )

    def test_rebuild_source_jsonl_emits_terminal_artifacts(self) -> None:
        output = StringIO()
        result = RebuildSourceResult(
            Path("/tmp/source-cues.json"),
            Path("/tmp/source.srt"),
            Path("/tmp/qa.json"),
            Path("/tmp/source-selection.json"),
        )
        with (
            patch("xvt.cli.rebuild_source", return_value=result),
            redirect_stdout(output),
        ):
            return_code = main(
                ["rebuild-source", "/tmp/job.json", "--strategy", "asr", "--events-jsonl"]
            )

        event = json.loads(output.getvalue())
        self.assertEqual(return_code, 0)
        self.assertEqual(event["type"], "cli_completed")
        self.assertEqual(
            event["data"]["artifacts"],
            [
                "/tmp/source-cues.json",
                "/tmp/source.srt",
                "/tmp/qa.json",
                "/tmp/source-selection.json",
            ],
        )

    def test_rebuild_source_is_a_locked_mutating_command(self) -> None:
        from xvt.cli import _JOB_MUTATING_COMMANDS

        self.assertIn("rebuild-source", _JOB_MUTATING_COMMANDS)

    def test_continue_forwards_runtime_network_options(self) -> None:
        output = StringIO()
        result = WorkflowResult("completed", Path("/tmp/job.json"))
        with (
            patch("xvt.cli.continue_workflow", return_value=result) as continue_run,
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "continue",
                    "/tmp/job.json",
                    "--cookies-from-browser",
                    "chrome",
                    "--proxy",
                    "http://127.0.0.1:7890",
                ]
            )

        self.assertEqual(return_code, 0)
        self.assertEqual(continue_run.call_args.kwargs["cookies_from_browser"], "chrome")
        self.assertEqual(continue_run.call_args.kwargs["proxy"], "http://127.0.0.1:7890")
        self.assertEqual(output.getvalue(), "/tmp/job.json\n")

    def test_errors_are_reported_without_traceback(self) -> None:
        error_output = StringIO()
        with (
            patch("xvt.cli.inspect_input", side_effect=ValueError("bad input")),
            redirect_stderr(error_output),
        ):
            return_code = main(["inspect", str(Path("missing.mp4"))])

        self.assertEqual(return_code, 2)
        self.assertEqual(error_output.getvalue(), "error: bad input\n")

    def test_run_forwards_explicit_network_options(self) -> None:
        output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            result = WorkflowResult("completed", Path(directory) / "job.json")
            with (
                patch("xvt.cli.run_workflow", return_value=result) as run,
                redirect_stdout(output),
            ):
                return_code = main(
                    [
                        "run",
                        "https://youtu.be/abc",
                        "--output",
                        directory,
                        "--cookies-from-browser",
                        "chrome",
                        "--proxy",
                        "http://127.0.0.1:7890",
                        "--subtitles",
                        "/tmp/source.srt",
                        "--align-subtitles",
                        "--min-alignment-confidence",
                        "0.7",
                        "--allow-low-confidence-alignment",
                        "--source-strategy",
                        "subtitles",
                    ]
                )

        self.assertEqual(return_code, 0)
        options = run.call_args.args[0]
        self.assertEqual(options.cookies_from_browser, "chrome")
        self.assertEqual(options.proxy, "http://127.0.0.1:7890")
        self.assertEqual(options.subtitles, "/tmp/source.srt")
        self.assertTrue(options.align_subtitles)
        self.assertEqual(options.minimum_alignment_confidence, 0.7)
        self.assertTrue(options.allow_low_confidence_alignment)
        self.assertEqual(options.source_strategy, "subtitles")

    def test_run_shows_human_progress_on_stderr_and_keeps_paths_on_stdout(self) -> None:
        output = StringIO()
        error_output = StringIO()
        result = WorkflowResult("completed", Path("/tmp/job.json"))

        def run_with_progress(_options, *, event_sink):
            event_sink(create_event(EventType.WORKFLOW_STARTED))
            event_sink(
                create_event(
                    EventType.JOB_STARTED,
                    job_id="job-1",
                    job_file=str(result.job_file),
                    input="/tmp/input.mp4",
                )
            )
            event_sink(create_event(EventType.STAGE_STARTED, stage="acquire", status="running"))
            event_sink(
                create_event(
                    EventType.DOWNLOAD_PROGRESS,
                    percent=42.0,
                    speed=2 * 1024 * 1024,
                    eta_seconds=15,
                )
            )
            event_sink(
                create_event(
                    EventType.TRANSCRIPTION_PROGRESS,
                    engine="faster",
                    determinate=True,
                    processed_ms=210000,
                    total_ms=500000,
                    percent=42.0,
                    elapsed_seconds=30,
                    eta_seconds=41,
                )
            )
            event_sink(
                create_event(
                    EventType.TRANSLATION_BATCH_STARTED,
                    batch=2,
                    batch_total=5,
                )
            )
            event_sink(
                create_event(
                    EventType.TRANSLATION_BATCH_STARTED,
                    batch=38,
                    batch_index=1,
                    batch_total=1,
                )
            )
            event_sink(
                create_event(
                    EventType.SOURCE_SELECTED,
                    selected_kind="asr",
                    reason="automatic_subtitles_reference_only",
                )
            )
            event_sink(
                create_event(
                    EventType.TRANSLATION_BATCH_RETRYING,
                    batch=2,
                    batch_total=5,
                    attempt=2,
                    delay_seconds=1.0,
                    reason="provider temporarily unavailable",
                )
            )
            event_sink(
                create_event(
                    EventType.TRANSLATION_BATCH_STARTED,
                    batch=3,
                )
            )
            event_sink(
                create_event(
                    EventType.TRANSLATION_BATCH_RETRYING,
                    batch=3,
                    batch_total=5,
                    attempt=2,
                    delay_seconds=1.0,
                    reason="something unexpected",
                )
            )
            event_sink(create_event(EventType.STAGE_COMPLETED, stage="acquire", status="succeeded"))
            event_sink(create_event(EventType.WORKFLOW_COMPLETED, job_file=str(result.job_file)))
            return result

        with (
            patch("xvt.cli.run_workflow", side_effect=run_with_progress),
            redirect_stdout(output),
            redirect_stderr(error_output),
        ):
            return_code = main(["run", "/tmp/input.mp4", "--output", "/tmp/output"])

        self.assertEqual(return_code, 0)
        self.assertEqual(output.getvalue(), "/tmp/job.json\n")
        progress = error_output.getvalue()
        self.assertIn("XVT 开始处理任务", progress)
        self.assertIn("任务文件: /tmp/job.json", progress)
        self.assertIn("[进行中] 下载源视频  42%  2.0 MB/s  剩余 00:15", progress)
        self.assertIn("[进行中] 转写音频  42%  03:30/08:20  剩余 00:41", progress)
        self.assertIn("[进行中] 翻译字幕（批次 2/5）", progress)
        self.assertIn("[进行中] 翻译字幕（批次 1/1）", progress)
        self.assertIn(
            "[选择] 源字幕：采用 ASR 字幕（automatic_subtitles_reference_only）",
            progress,
        )
        # 已知重试原因在渲染层映射为中文，契约字符串本身保持英文。
        self.assertIn(
            "[重试] 翻译字幕（批次 2/5，第 2 次尝试，等待 1s，原因：翻译服务暂时不可用）",
            progress,
        )
        # 缺少 batch_total 的旧事件流回退为仅显示批次 ID。
        self.assertIn("[进行中] 翻译字幕（批次 3）", progress)
        # 未知重试原因回退显示契约原文。
        self.assertIn(
            "[重试] 翻译字幕（批次 3/5，第 2 次尝试，等待 1s，原因：something unexpected）",
            progress,
        )
        self.assertIn("任务处理完成", progress)

    def test_human_progress_coalesces_skips_and_dedupes_failures(self) -> None:
        output = StringIO()
        error_output = StringIO()
        result = WorkflowResult(
            "completed",
            Path("/tmp/job.json"),
            (Path("/tmp/source.srt"), Path("/tmp/burned.mp4")),
        )

        def run_with_skips(_options, *, event_sink):
            event_sink(create_event(EventType.WORKFLOW_STARTED))
            for stage in ("import_subtitles", "align", "translate", "burn", "media_qa"):
                event_sink(create_event(EventType.STAGE_COMPLETED, stage=stage, status="skipped"))
            event_sink(
                create_event(
                    EventType.STAGE_STARTED,
                    stage="normalize_audio",
                    status="running",
                )
            )
            event_sink(
                create_event(
                    EventType.STAGE_COMPLETED,
                    stage="normalize_audio",
                    status="succeeded",
                )
            )
            event_sink(
                create_event(
                    EventType.STAGE_STARTED,
                    stage="subtitle_qa",
                    status="running",
                    detail="source",
                )
            )
            event_sink(
                create_event(
                    EventType.STAGE_FAILED,
                    stage="subtitle_qa",
                    status="failed",
                    detail="source",
                    message="needs_review",
                )
            )
            event_sink(
                create_event(
                    EventType.STAGE_FAILED,
                    stage="subtitle_qa",
                    status="failed",
                    detail="source",
                    message="needs_review",
                )
            )
            return result

        with (
            patch("xvt.cli.run_workflow", side_effect=run_with_skips),
            redirect_stdout(output),
            redirect_stderr(error_output),
        ):
            return_code = main(["run", "/tmp/input.mp4", "--output", "/tmp/output"])

        self.assertEqual(return_code, 0)
        progress = error_output.getvalue()
        self.assertIn("[跳过] 导入源字幕、对齐字幕", progress)
        self.assertNotIn("[跳过] 翻译字幕", progress)
        self.assertNotIn("[跳过] 烧录视频", progress)
        self.assertEqual(progress.count("[失败] 检查源字幕"), 1)
        self.assertIn("视频:", output.getvalue())
        self.assertIn("字幕:", output.getvalue())
        self.assertIn("/tmp/burned.mp4", output.getvalue())
        self.assertIn("/tmp/source.srt", output.getvalue())

    def test_workflow_result_lists_non_media_artifacts_under_other(self) -> None:
        output = StringIO()
        error_output = StringIO()
        result = WorkflowResult(
            "awaiting_input",
            Path("/tmp/job.json"),
            (Path("/tmp/translation-batches.json"),),
            "translation requires Agent input",
        )

        def run_waiting(_options, *, event_sink):
            event_sink(create_event(EventType.WORKFLOW_STARTED))
            event_sink(create_event(EventType.WORKFLOW_WAITING, reason="needs agent"))
            return result

        with (
            patch("xvt.cli.run_workflow", side_effect=run_waiting),
            redirect_stdout(output),
            redirect_stderr(error_output),
        ):
            return_code = main(["run", "/tmp/input.mp4", "--output", "/tmp/output"])

        self.assertEqual(return_code, 0)
        text = output.getvalue()
        self.assertIn("其他:", text)
        self.assertIn("/tmp/translation-batches.json", text)
        self.assertIn("translation is awaiting input", text)

    def test_workflow_awaiting_result_prints_recovery_plan(self) -> None:
        output = StringIO()
        result = WorkflowResult("awaiting_input", Path("/tmp/job.json"), (), "needs agent")
        plan = SimpleNamespace(
            reason="等待 Agent 语义校对",
            report_paths=("/tmp/report.json",),
            input_paths=("/tmp/review.json",),
            prerequisite_commands=("xvt apply /tmp/job.json RESPONSE",),
            primary_command="xvt continue /tmp/job.json",
            alternative_commands=("xvt apply-semantic-review /tmp/job.json RESPONSE",),
        )

        with (
            patch("xvt.cli.run_workflow", return_value=result),
            patch("xvt.cli.build_recovery_plan", return_value=plan),
            redirect_stdout(output),
            redirect_stderr(StringIO()),
        ):
            return_code = main(["run", "/tmp/input.mp4", "--output", "/tmp/output"])

        self.assertEqual(return_code, 0)
        text = output.getvalue()
        self.assertIn("恢复建议：等待 Agent 语义校对", text)
        # 等待终态是 verbose=False：报告路径留给 status / 失败路径，这里不再平铺。
        self.assertNotIn("报告: /tmp/report.json", text)
        self.assertIn("待编辑: /tmp/review.json", text)
        self.assertIn("xvt continue /tmp/job.json", text)

    def _run_awaiting(
        self,
        plan: SimpleNamespace,
        *,
        waiting_reason: str | None = None,
        tty: bool = False,
    ) -> str:
        """`tty=True` 让 stdout / stderr 都假装是同一块终端，才会触发去重。"""

        output = _TtyStringIO() if tty else StringIO()
        error_output = _TtyStringIO() if tty else StringIO()
        result = WorkflowResult("awaiting_input", Path("/tmp/job.json"), (), "needs agent")

        def run_waiting(_options, *, event_sink):
            if waiting_reason is not None:
                event_sink(create_event(EventType.WORKFLOW_WAITING, reason=waiting_reason))
            return result

        with (
            patch("xvt.cli.run_workflow", side_effect=run_waiting),
            patch("xvt.cli.build_recovery_plan", return_value=plan),
            redirect_stdout(output),
            redirect_stderr(error_output),
        ):
            return_code = main(["run", "/tmp/input.mp4", "--output", "/tmp/output"])

        self.assertEqual(return_code, 0)
        self._stderr_of_last_run = error_output.getvalue()
        return output.getvalue()

    @staticmethod
    def _awaiting_plan(**overrides: object) -> SimpleNamespace:
        fields: dict[str, object] = {
            "reason": "等待 Agent 语义校对",
            "report_paths": (),
            "input_paths": (),
            "prerequisite_commands": (),
            "primary_command": "xvt continue /tmp/job.json",
            "alternative_commands": (),
        }
        fields.update(overrides)
        return SimpleNamespace(**fields)

    def test_awaiting_result_skips_reason_already_printed_by_waiting_event(self) -> None:
        text = self._run_awaiting(
            self._awaiting_plan(), waiting_reason="等待 Agent 语义校对", tty=True
        )

        self.assertIn("[等待] 翻译需要输入：等待 Agent 语义校对", self._stderr_of_last_run)
        self.assertNotIn("恢复建议：", text)
        self.assertIn("xvt continue /tmp/job.json", text)

    def test_awaiting_result_keeps_reason_when_stdout_is_redirected(self) -> None:
        """只重定向 stdout 时 `[等待]` 留在终端上，文件里必须仍有一句原因。"""

        text = self._run_awaiting(self._awaiting_plan(), waiting_reason="等待 Agent 语义校对")

        self.assertIn("[等待] 翻译需要输入：等待 Agent 语义校对", self._stderr_of_last_run)
        self.assertIn("恢复建议：等待 Agent 语义校对", text)

    def test_awaiting_result_prints_reason_when_it_differs_from_waiting_event(self) -> None:
        text = self._run_awaiting(self._awaiting_plan(), waiting_reason="另一个原因", tty=True)

        self.assertIn("恢复建议：等待 Agent 语义校对", text)

    def test_awaiting_result_prints_reason_without_any_waiting_event(self) -> None:
        text = self._run_awaiting(self._awaiting_plan(), tty=True)

        self.assertIn("恢复建议：等待 Agent 语义校对", text)

    def test_awaiting_input_paths_fold_same_stem_srt_into_the_json_line(self) -> None:
        text = self._run_awaiting(
            self._awaiting_plan(
                input_paths=("/tmp/review.json", "/tmp/review.srt"),
            )
        )

        self.assertIn("待编辑: /tmp/review.json（同名 .srt 亦可）", text)
        self.assertNotIn("待编辑: /tmp/review.srt", text)

    def test_awaiting_input_paths_omit_the_srt_note_when_no_srt_exists(self) -> None:
        text = self._run_awaiting(self._awaiting_plan(input_paths=("/tmp/review.json",)))

        self.assertIn("待编辑: /tmp/review.json\n", text)
        self.assertNotIn("同名 .srt 亦可", text)

    def test_awaiting_input_paths_keep_an_srt_without_a_same_stem_json(self) -> None:
        """孤立 srt 是它自己的修订入口，不能被 json/srt 折叠规则整行吞掉。"""

        cases = (
            (("/tmp/source.srt",), "待编辑: /tmp/source.srt"),
            (("/tmp/review.json", "/tmp/other.srt"), "待编辑: /tmp/other.srt"),
        )
        for input_paths, expected in cases:
            with self.subTest(input_paths=input_paths):
                text = self._run_awaiting(self._awaiting_plan(input_paths=input_paths))

                self.assertIn(f"{expected}\n", text)
                self.assertNotIn("同名 .srt 亦可", text)

    def test_recovery_lines_render_both_dialects_and_honour_verbose(self) -> None:
        plan = SimpleNamespace(
            reason="r",
            report_paths=("/tmp/report.json",),
            input_paths=("/tmp/review.json", "/tmp/review.srt"),
            prerequisite_commands=("xvt apply J R",),
            primary_command="xvt continue J",
            alternative_commands=("xvt apply-semantic-review J R",),
        )
        cases = (
            (
                _ZH_RECOVERY_LABELS,
                False,
                [
                    "待编辑: /tmp/review.json（同名 .srt 亦可）",
                    "  xvt apply J R",
                    "  xvt continue J",
                    "  或：xvt apply-semantic-review J R",
                ],
            ),
            (
                _ZH_RECOVERY_LABELS,
                True,
                [
                    "报告: /tmp/report.json",
                    "待编辑: /tmp/review.json（同名 .srt 亦可）",
                    "  xvt apply J R",
                    "  xvt continue J",
                    "  或：xvt apply-semantic-review J R",
                ],
            ),
            (
                _EN_RECOVERY_LABELS,
                False,
                [
                    "input: /tmp/review.json (same-name .srt also accepted)",
                    "before: xvt apply J R",
                    "next: xvt continue J",
                    "alternative: xvt apply-semantic-review J R",
                ],
            ),
            (
                _EN_RECOVERY_LABELS,
                True,
                [
                    "report: /tmp/report.json",
                    "input: /tmp/review.json (same-name .srt also accepted)",
                    "before: xvt apply J R",
                    "next: xvt continue J",
                    "alternative: xvt apply-semantic-review J R",
                ],
            ),
        )
        for labels, verbose, expected in cases:
            with self.subTest(dialect=labels["input"], verbose=verbose):
                self.assertEqual(_recovery_lines(plan, labels=labels, verbose=verbose), expected)

    def test_apply_star_with_continue_points_at_the_unified_entry(self) -> None:
        for command in (
            "apply-translation",
            "apply-polish-translation",
            "apply-semantic-review",
            "apply-translation-review-fixes",
        ):
            with self.subTest(command=command):
                error_output = StringIO()
                argv = [command, "/tmp/job.json", "/tmp/r.json", "--continue"]
                if command == "apply-translation":
                    argv += ["--target-language", "zh"]
                with redirect_stderr(error_output), self.assertRaises(SystemExit) as raised:
                    main(argv)

                self.assertEqual(raised.exception.code, 2)
                self.assertIn(
                    "--continue is only supported by the unified entry: "
                    "xvt apply JOB_FILE RESPONSE_FILE --continue",
                    error_output.getvalue(),
                )

    def test_apply_cue_retranslation_with_continue_keeps_the_native_message(self) -> None:
        """xvt apply 路由不了局部重译，指引会把用户送上一条走不通的路，只能留原生文案。"""

        error_output = StringIO()
        with redirect_stderr(error_output), self.assertRaises(SystemExit) as raised:
            main(
                [
                    "apply-cue-retranslation",
                    "/tmp/job.json",
                    "/tmp/r.json",
                    "--cue",
                    "1",
                    "--target-language",
                    "zh",
                    "--continue",
                ]
            )

        self.assertEqual(raised.exception.code, 2)
        rendered = error_output.getvalue()
        self.assertIn("unrecognized arguments: --continue", rendered)
        self.assertNotIn("only supported by the unified entry", rendered)

    def test_apply_source_review_fixes_with_continue_explains_the_invalidation(self) -> None:
        error_output = StringIO()
        with redirect_stderr(error_output), self.assertRaises(SystemExit) as raised:
            main(["apply-source-review-fixes", "/tmp/job.json", "/tmp/r.json", "--continue"])

        self.assertEqual(raised.exception.code, 2)
        # 与 _cmd_apply 的拒绝文案逐字相同：两条误用路径给出同一个下一步。
        self.assertIn(
            "--continue is not supported for source review fixes", error_output.getvalue()
        )
        self.assertIn("apply the source review first, then run status", error_output.getvalue())

    def test_failure_path_keeps_report_paths(self) -> None:
        error_output = StringIO()
        sink = _HumanEventSink("/tmp/job.json", stream=error_output)
        plan = self._awaiting_plan(report_paths=("/tmp/report.json",))

        sink.report_failure("boom", plan)

        rendered = error_output.getvalue()
        self.assertIn("报告: /tmp/report.json", rendered)
        self.assertIn('xvt status "/tmp/job.json"', rendered)

    def test_status_keeps_report_paths(self) -> None:
        output = StringIO()
        plan = SimpleNamespace(
            category="awaiting_input",
            reason="等待回填",
            advance_steps=("translate",),
            report_paths=("/tmp/report.json",),
            input_paths=("/tmp/review.json",),
            prerequisite_commands=(),
            primary_command="xvt continue /tmp/job.json",
            alternative_commands=(),
            to_dict=dict,
        )
        with tempfile.TemporaryDirectory() as directory:
            job = create_job("/tmp/input.mp4", directory)
            job_file = save_job(job)
            with (
                patch("xvt.cli.build_recovery_plan", return_value=plan),
                redirect_stdout(output),
            ):
                return_code = main(["status", str(job_file)])

        self.assertEqual(return_code, 0)
        rendered = output.getvalue()
        self.assertIn("report: /tmp/report.json", rendered)
        self.assertIn("input: /tmp/review.json", rendered)
        self.assertIn("next: xvt continue /tmp/job.json", rendered)

    def test_status_hint_shell_quotes_job_paths_with_special_characters(self) -> None:
        """手工回看提示里的路径必须 shlex.quote：带单引号的路径手拼双引号会复制出错。"""

        output = StringIO()
        plan = SimpleNamespace(
            category="manual_fix",
            reason="需要人工处理",
            advance_steps=(),
            report_paths=(),
            input_paths=(),
            prerequisite_commands=(),
            primary_command=None,
            alternative_commands=(),
            to_dict=dict,
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "Tom's $HOME videos"
            root.mkdir()
            job = create_job("/tmp/input.mp4", root)
            job_file = save_job(job)
            with (
                patch("xvt.cli.build_recovery_plan", return_value=plan),
                redirect_stdout(output),
            ):
                return_code = main(["status", str(job_file)])

        self.assertEqual(return_code, 0)
        rendered = output.getvalue()
        quoted = shlex.quote(str(job_file))
        self.assertIn(f"hint: re-check with xvt status {quoted} after repairs", rendered)
        # 旧的手拼双引号形态在同一条路径上是错的，不允许回潮。
        self.assertNotIn(f'xvt status "{job_file}"', rendered)
        hint = next(line for line in rendered.splitlines() if line.startswith("hint: "))
        self.assertEqual(
            shlex.split(hint.removeprefix("hint: re-check with ")),
            ["xvt", "status", str(job_file), "after", "repairs"],
        )

    def test_unrelated_unknown_arguments_keep_the_native_argparse_error(self) -> None:
        error_output = StringIO()
        with redirect_stderr(error_output), self.assertRaises(SystemExit) as raised:
            main(["status", "/tmp/job.json", "--bogus"])

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("unrecognized arguments: --bogus", error_output.getvalue())

    def test_status_displays_needs_review_instead_of_failed(self) -> None:
        output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = create_job("/tmp/input.mp4", root)
            job.config["workflow"] = {"target_language": "zh-CN", "burn": False}
            artifacts = root / "jobs" / job.id / "artifacts"
            artifacts.mkdir(parents=True)
            cues = artifacts / "source-cues.json"
            cues.write_text("[]", encoding="utf-8")
            qa = artifacts / "qa.json"
            qa.write_text(
                json.dumps(
                    {
                        "status": "needs_review",
                        "issues": [{"code": "line_too_wide", "severity": "review", "cue_id": 1}],
                    }
                ),
                encoding="utf-8",
            )
            from xvt.models import Artifact
            from xvt.recovery import file_checksum

            # 源 SRT 在源 QA 阻断时本就缺失，转写腿要修；真实 Job 此时有 checksum 有效的
            # media_info，continue 才能经 resume_job 修它。缺了它 status 会（如实）改判 manual_fix。
            media_info = artifacts / "media.json"
            media_info.write_text("{}", encoding="utf-8")
            job.artifacts.extend(
                [
                    Artifact("source_cues", str(cues), file_checksum(cues)),
                    Artifact("subtitle_qa", str(qa), file_checksum(qa)),
                    Artifact("media_info", str(media_info), file_checksum(media_info)),
                ]
            )
            job.stages[StageName.SUBTITLE_QA].status = StageStatus.FAILED
            job_file = save_job(job)
            with redirect_stdout(output):
                return_code = main(["status", str(job_file)])

        self.assertEqual(return_code, 0)
        text = output.getvalue()
        self.assertIn("subtitle_qa=needs_review", text)
        self.assertNotIn("subtitle_qa=failed", text)
        self.assertIn("--acknowledge-subtitle-review", text)

    def test_run_failure_shows_job_and_safe_status_command(self) -> None:
        output = StringIO()
        error_output = StringIO()

        def fail_after_job_created(_options, *, event_sink):
            event_sink(create_event(EventType.WORKFLOW_STARTED))
            event_sink(
                create_event(
                    EventType.JOB_STARTED,
                    job_id="job-1",
                    job_file="/tmp/job.json",
                    input="https://example.com/video",
                )
            )
            event_sink(create_event(EventType.STAGE_STARTED, stage="acquire", status="running"))
            raise RuntimeError("download unavailable")

        with (
            patch("xvt.cli.run_workflow", side_effect=fail_after_job_created),
            redirect_stdout(output),
            redirect_stderr(error_output),
        ):
            return_code = main(["run", "https://example.com/video", "--output", "/tmp/output"])

        self.assertEqual(return_code, 4)
        self.assertEqual(output.getvalue(), "")
        failure = error_output.getvalue()
        self.assertIn("任务失败：download unavailable", failure)
        self.assertIn("失败阶段：获取素材", failure)
        self.assertIn("任务文件: /tmp/job.json", failure)
        self.assertIn('xvt status "/tmp/job.json"', failure)

    def test_existing_job_failure_keeps_job_path(self) -> None:
        error_output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            job = create_job("/tmp/input.mp4", directory)
            job_file = get_job_file(job)
            with (
                patch("xvt.cli.run_translation", side_effect=ValueError("missing source cues")),
                redirect_stderr(error_output),
            ):
                return_code = main(["translate", str(job_file), "--target-language", "zh-CN"])

        self.assertEqual(return_code, 2)
        failure = error_output.getvalue()
        self.assertIn(f"任务文件: {job_file}", failure)
        self.assertIn(f'xvt status "{job_file}"', failure)
        self.assertNotIn("任务尚未创建", failure)

    def test_keyboard_interrupt_fails_running_stage_and_returns_130(self) -> None:
        error_output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            job = create_job("/tmp/input.mp4", directory)
            job.stages[StageName.ACQUIRE].status = StageStatus.RUNNING
            job_file = save_job(job)

            def interrupt_workflow(_options, *, event_sink):
                event_sink(
                    create_event(
                        EventType.JOB_STARTED,
                        job_id=job.id,
                        job_file=str(job_file),
                        input=job.input,
                    )
                )
                event_sink(create_event(EventType.STAGE_STARTED, stage="acquire", status="running"))
                raise KeyboardInterrupt

            with (
                patch("xvt.cli.run_workflow", side_effect=interrupt_workflow),
                redirect_stderr(error_output),
            ):
                return_code = main(["run", job.input, "--output", directory])

            interrupted = load_job(job_file)

        self.assertEqual(return_code, 130)
        self.assertEqual(interrupted.stages[StageName.ACQUIRE].status, StageStatus.FAILED)
        self.assertEqual(interrupted.stages[StageName.ACQUIRE].error, "interrupted by user")
        failure = error_output.getvalue()
        self.assertIn("任务已中断", failure)
        self.assertIn("失败阶段：获取素材", failure)
        self.assertIn(f'xvt status "{job_file}"', failure)

    def test_sigterm_returns_143_and_persists_interrupted_stage(self) -> None:
        error_output = StringIO()
        original_handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            with tempfile.TemporaryDirectory() as directory:
                job = create_job("/tmp/input.mp4", directory)
                job.stages[StageName.ACQUIRE].status = StageStatus.RUNNING
                job_file = save_job(job)

                def terminate_workflow(_options, *, event_sink):
                    event_sink(
                        create_event(
                            EventType.JOB_STARTED,
                            job_id=job.id,
                            job_file=str(job_file),
                            input=job.input,
                        )
                    )
                    event_sink(
                        create_event(EventType.STAGE_STARTED, stage="acquire", status="running")
                    )
                    os.kill(os.getpid(), signal.SIGTERM)
                    self.fail("signal handler should have raised before this line")

                with (
                    patch("xvt.cli.run_workflow", side_effect=terminate_workflow),
                    redirect_stderr(error_output),
                ):
                    return_code = main(["run", job.input, "--output", directory])

                interrupted = load_job(job_file)

            self.assertEqual(return_code, 143)
            self.assertEqual(interrupted.stages[StageName.ACQUIRE].status, StageStatus.FAILED)
            self.assertEqual(interrupted.stages[StageName.ACQUIRE].error, "interrupted by user")
        finally:
            cancellation.reset()
            for sig, handler in original_handlers.items():
                signal.signal(sig, handler)

    def test_signal_scope_second_signal_does_not_raise(self) -> None:
        # 双击 Ctrl-C：第一次抛 KeyboardInterrupt 进入清理，第二次只保持取消状态。
        with cancellation.signal_scope():
            with self.assertRaises(KeyboardInterrupt):
                os.kill(os.getpid(), signal.SIGINT)
            os.kill(os.getpid(), signal.SIGINT)
            self.assertTrue(cancellation.cancellation_requested())
        self.assertFalse(cancellation.cancellation_requested())

    def test_signal_scope_resets_stale_cancellation_state(self) -> None:
        # 上一次调用遗留的取消状态不得影响下一次 main()：进入作用域即复位。
        cancellation.cancel_event().set()
        error_output = StringIO()
        with (
            patch("xvt.cli.run_workflow", side_effect=ValueError("bad input")),
            redirect_stderr(error_output),
        ):
            return_code = main(["run", "/tmp/input.mp4", "--output", "/tmp/output"])

        self.assertEqual(return_code, 2)
        self.assertNotIn(return_code, (130, 143))

    def test_signal_scope_restores_previous_handlers(self) -> None:
        sentinel = signal.getsignal(signal.SIGTERM)
        with cancellation.signal_scope():
            self.assertNotEqual(signal.getsignal(signal.SIGTERM), sentinel)
        self.assertEqual(signal.getsignal(signal.SIGTERM), sentinel)

    def test_command_cancelled_is_reported_as_interruption(self) -> None:
        error_output = StringIO()
        try:
            with (
                patch("xvt.cli.run_workflow", side_effect=CommandCancelled("cancelled")),
                redirect_stderr(error_output),
            ):
                return_code = main(["run", "/tmp/input.mp4", "--output", "/tmp/output"])

            self.assertEqual(return_code, 130)
            self.assertIn("任务已中断", error_output.getvalue())
        finally:
            cancellation.reset()

    def test_jsonl_keyboard_interrupt_ends_with_structured_failure(self) -> None:
        output = StringIO()
        error_output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            job = create_job("/tmp/input.mp4", directory)
            job.stages[StageName.ACQUIRE].status = StageStatus.RUNNING
            job_file = save_job(job)

            def interrupt_workflow(_options, *, event_sink):
                event_sink(
                    create_event(
                        EventType.JOB_STARTED,
                        job_id=job.id,
                        job_file=str(job_file),
                        input=job.input,
                    )
                )
                event_sink(create_event(EventType.STAGE_STARTED, stage="acquire", status="running"))
                raise KeyboardInterrupt

            with (
                patch("xvt.cli.run_workflow", side_effect=interrupt_workflow),
                redirect_stdout(output),
                redirect_stderr(error_output),
            ):
                return_code = main(["run", job.input, "--output", directory, "--events-jsonl"])

        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(return_code, 130)
        self.assertEqual(events[-2]["type"], "stage_failed")
        self.assertEqual(events[-1]["type"], "cli_failed")
        self.assertEqual(events[-1]["data"]["error"]["category"], "interrupted")
        self.assertEqual(events[-1]["data"]["recovery_plan"]["category"], "unrecoverable")
        self.assertEqual(error_output.getvalue(), "error: interrupted by user\n")

    def test_interruption_reporting_failure_preserves_exit_code(self) -> None:
        class BrokenStream(StringIO):
            def write(self, _value):
                raise BrokenPipeError("closed pipe")

        def broken_sink(_event):
            raise BrokenPipeError("closed pipe")

        for events_jsonl in (False, True):
            with self.subTest(events_jsonl=events_jsonl):
                sink = broken_sink if events_jsonl else _HumanEventSink(stream=BrokenStream())
                arguments = (
                    ["run", "/tmp/input.mp4", "--output", "/tmp/output", "--events-jsonl"]
                    if events_jsonl
                    else ["doctor"]
                )
                with (
                    patch("xvt.cli._hold_execution_locks"),
                    patch("xvt.cli._run_command", side_effect=KeyboardInterrupt),
                    patch("xvt.cli._event_sink", return_value=sink),
                ):
                    return_code = main(arguments)

                self.assertEqual(return_code, ExitCode.INTERRUPTED)

    def test_run_forwards_youtube_subtitle_options(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = WorkflowResult("completed", Path(directory) / "job.json")
            with patch("xvt.cli.run_workflow", return_value=result) as run:
                return_code = main(
                    [
                        "run",
                        "https://youtu.be/abc",
                        "--output",
                        directory,
                        "--youtube-subtitles",
                        "--subtitle-language",
                        "en",
                        "--allow-auto-subtitles",
                    ]
                )

        self.assertEqual(return_code, 0)
        options = run.call_args.args[0]
        self.assertTrue(options.youtube_subtitles)
        self.assertEqual(options.subtitle_language, "en")
        self.assertTrue(options.allow_auto_subtitles)

    def test_run_can_apply_translation_and_burn_complete_inputs(self) -> None:
        output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            result = WorkflowResult(
                "completed",
                Path(directory) / "job.json",
                (Path("/tmp/bilingual.srt"), Path("/tmp/burned.mp4")),
            )
            with (
                patch("xvt.cli.run_workflow", return_value=result) as run,
                redirect_stdout(output),
            ):
                return_code = main(
                    [
                        "run",
                        "/tmp/video.mp4",
                        "--output",
                        directory,
                        "--subtitles",
                        "/tmp/source.srt",
                        "--translation-subtitles",
                        "/tmp/translated.srt",
                        "--target-language",
                        "zh-CN",
                        "--burn",
                        "--software",
                    ]
                )

        self.assertEqual(return_code, 0)
        options = run.call_args.args[0]
        self.assertEqual(options.translation_subtitles, "/tmp/translated.srt")
        self.assertEqual(options.target_language, "zh-CN")
        self.assertTrue(options.burn)
        self.assertFalse(options.hardware_encoding)
        self.assertIn("/tmp/burned.mp4", output.getvalue())

    def test_run_forwards_automatic_translation_options(self) -> None:
        result = WorkflowResult("completed", Path("/tmp/job.json"))
        with patch("xvt.cli.run_workflow", return_value=result) as run:
            return_code = main(
                [
                    "run",
                    "/tmp/video.mp4",
                    "--output",
                    "/tmp/output",
                    "--target-language",
                    "zh-CN",
                    "--provider",
                    "openai-compatible",
                    "--base-url",
                    "https://api.example.com/v1",
                    "--model",
                    "translate-model",
                    "--glossary",
                    "/tmp/glossary.json",
                    "--translation-style",
                    "concise",
                    "--segmentation-preset",
                    "compact",
                    "--burn",
                ]
            )

        self.assertEqual(return_code, 0)
        options = run.call_args.args[0]
        self.assertEqual(options.provider, "openai-compatible")
        self.assertEqual(options.base_url, "https://api.example.com/v1")
        self.assertEqual(options.model, "translate-model")
        self.assertEqual(options.glossary, "/tmp/glossary.json")
        self.assertEqual(options.translation_style, "concise")
        self.assertEqual(options.segmentation_preset, "compact")
        self.assertTrue(options.burn)

    def test_run_rejects_glossary_with_imported_translation_subtitles(self) -> None:
        """术语表 + 导入译文在 run 入口即被拒绝，退出码 2 且不落任何 Job。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.srt"
            source.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\nHello.\n",
                encoding="utf-8",
            )
            translated = root / "translated.srt"
            translated.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\n你好。\n",
                encoding="utf-8",
            )
            glossary = root / "glossary.json"
            glossary.write_text(
                json.dumps({"terms": [{"source": "Hello", "target": "你好"}]}),
                encoding="utf-8",
            )
            output = root / "output"
            error_output = StringIO()
            with redirect_stderr(error_output), redirect_stdout(StringIO()):
                return_code = main(
                    [
                        "run",
                        str(source),
                        "--output",
                        str(output),
                        "--target-language",
                        "zh-CN",
                        "--translation-subtitles",
                        str(translated),
                        "--glossary",
                        str(glossary),
                    ]
                )

            self.assertEqual(return_code, 2)
            self.assertIn(
                "--glossary cannot be combined with --translation-subtitles",
                error_output.getvalue(),
            )
            self.assertEqual(list((output / "jobs").glob("*/job.json")), [])

    def test_align_subtitles_requires_subtitle_file(self) -> None:
        error_output = StringIO()
        with redirect_stderr(error_output):
            return_code = main(["run", "/tmp/video.mp4", "--output", "/tmp", "--align-subtitles"])

        self.assertEqual(return_code, 2)
        self.assertIn("requires --subtitles", error_output.getvalue())

    def test_prepare_translation_forwards_languages(self) -> None:
        output = StringIO()
        with (
            patch(
                "xvt.cli.prepare_agent_translation", return_value=Path("/tmp/batches.json")
            ) as prepare,
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "prepare-translation",
                    "/tmp/job.json",
                    "--source-language",
                    "en",
                    "--target-language",
                    "zh-CN",
                    "--glossary",
                    "/tmp/glossary.json",
                    "--translation-style",
                    "natural",
                ]
            )

        self.assertEqual(return_code, 0)
        self.assertEqual(prepare.call_args.kwargs["source_language"], "en")
        self.assertEqual(prepare.call_args.kwargs["glossary"], "/tmp/glossary.json")
        self.assertEqual(prepare.call_args.kwargs["translation_style"], "natural")
        self.assertEqual(output.getvalue(), "/tmp/batches.json\n")

    def test_apply_translation_jsonl_semantic_review_waiting_has_no_cli_completed(self) -> None:
        output = StringIO()
        job = Job("job-1", "", "", "input", "/tmp", {"translation_quality": "standard"})

        def apply_waiting(_job_file, _response_file, *, target_language, event_sink):
            self.assertEqual(target_language, "zh-CN")
            event_sink(
                create_event(
                    EventType.STAGE_WAITING,
                    stage="translate",
                    status="awaiting_input",
                )
            )
            return (Path("/tmp/translated.json"),)

        with (
            patch("xvt.cli.apply_agent_translation", side_effect=apply_waiting),
            patch("xvt.cli.load_job", return_value=job),
            patch("xvt.cli.semantic_review_waiting", return_value=True),
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "apply-translation",
                    "/tmp/job.json",
                    "/tmp/response.json",
                    "--target-language",
                    "zh-CN",
                    "--events-jsonl",
                ]
            )

        events = [json.loads(line) for line in output.getvalue().splitlines() if line]
        self.assertEqual(return_code, 0)
        self.assertEqual([event["type"] for event in events], ["stage_waiting"])
        self.assertNotIn("cli_completed", {event["type"] for event in events})

    def test_translate_reports_agent_fallback(self) -> None:
        output = StringIO()
        result = TranslationRunResult(
            "agent",
            (Path("/tmp/translation-batches.json"),),
            "missing model",
        )
        with (
            patch("xvt.cli.run_translation", return_value=result) as translate,
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "translate",
                    "/tmp/job.json",
                    "--target-language",
                    "zh-CN",
                    "--glossary",
                    "/tmp/glossary.json",
                    "--translation-style",
                    "concise",
                ]
            )

        self.assertEqual(return_code, 0)
        self.assertEqual(translate.call_args.kwargs["provider"], "auto")
        self.assertEqual(translate.call_args.kwargs["glossary"], "/tmp/glossary.json")
        self.assertEqual(translate.call_args.kwargs["translation_style"], "concise")
        self.assertIn("using Agent mode", output.getvalue())
        self.assertIn("translation-batches.json", output.getvalue())

    def test_translate_jsonl_semantic_review_waiting_has_no_cli_completed(self) -> None:
        output = StringIO()
        job = Job("job-1", "", "", "input", "/tmp", {"translation_quality": "standard"})
        result = TranslationRunResult("agent", (Path("/tmp/translation-batches.json"),))

        def translate_waiting(_job_file, **options):
            options["event_sink"](
                create_event(
                    EventType.STAGE_WAITING,
                    stage="translate",
                    status="awaiting_input",
                )
            )
            return result

        with (
            patch("xvt.cli.run_translation", side_effect=translate_waiting),
            patch("xvt.cli.load_job", return_value=job),
            patch("xvt.cli.semantic_review_waiting", return_value=True),
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "translate",
                    "/tmp/job.json",
                    "--target-language",
                    "zh-CN",
                    "--events-jsonl",
                ]
            )

        events = [json.loads(line) for line in output.getvalue().splitlines() if line]
        self.assertEqual(return_code, 0)
        self.assertEqual([event["type"] for event in events], ["stage_waiting"])
        self.assertNotIn("cli_completed", {event["type"] for event in events})

    def test_translate_runs_atomic_polish_for_polished_api_result(self) -> None:
        output = StringIO()
        draft = TranslationRunResult("openai-compatible", (Path("/tmp/draft.json"),))
        polished = TranslationRunResult("reused", (Path("/tmp/translated.srt"),))
        semantic = TranslationRunResult("openai-compatible", (Path("/tmp/semantic.json"),))
        with (
            patch("xvt.cli.run_translation", return_value=draft) as translate,
            patch(
                "xvt.cli.load_job",
                return_value=SimpleNamespace(config={}, input="/nonexistent/input.mp4"),
            ),
            patch("xvt.cli.resolve_translation_quality", return_value="polished"),
            patch("xvt.cli.get_workflow_config", return_value=None),
            patch("xvt.cli.run_atomic_translation_polish", return_value=polished) as polish,
            patch("xvt.cli.run_translation_semantic_review", return_value=semantic) as review,
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "translate",
                    "/tmp/job.json",
                    "--target-language",
                    "zh-CN",
                    "--translation-quality",
                    "polished",
                    "--provider",
                    "openai-compatible",
                    "--base-url",
                    "https://example.com/v1",
                    "--model",
                    "model",
                ]
            )

        self.assertEqual(return_code, 0)
        self.assertEqual(translate.call_args.kwargs["translation_quality"], "polished")
        polish.assert_called_once()
        review.assert_called_once()
        self.assertIn("mode: openai-compatible", output.getvalue())

    def test_burn_can_force_software_encoding(self) -> None:
        output = StringIO()
        with (
            patch("xvt.cli.burn_translated_job", return_value=Path("/tmp/output.mp4")) as burn,
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "burn",
                    "/tmp/job.json",
                    "--software",
                    "--target-font",
                    "Noto Sans CJK SC",
                    "--source-font",
                    "DejaVu Sans",
                ]
            )

        self.assertEqual(return_code, 0)
        self.assertFalse(burn.call_args.kwargs["hardware_encoding"])
        self.assertEqual(burn.call_args.kwargs["target_font"], "Noto Sans CJK SC")
        self.assertEqual(burn.call_args.kwargs["source_font"], "DejaVu Sans")
        self.assertEqual(output.getvalue(), "/tmp/output.mp4\n")

    def test_import_translation_forwards_target_language(self) -> None:
        output = StringIO()
        paths = (Path("/tmp/translated.srt"), Path("/tmp/bilingual.srt"))
        job = Job("job-1", "", "", "input", "/tmp", {})
        with (
            patch("xvt.cli.apply_subtitle_translation", return_value=paths) as apply,
            patch("xvt.cli.load_job", return_value=job),
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "import-translation",
                    "/tmp/job.json",
                    "/tmp/zh.srt",
                    "--target-language",
                    "zh-CN",
                ]
            )

        self.assertEqual(return_code, 0)
        self.assertEqual(apply.call_args.kwargs["target_language"], "zh-CN")
        self.assertIn("/tmp/bilingual.srt", output.getvalue())

    def _job_with_source_cues(self, root: Path, cues: list) -> str:
        source = root / "source.srt"
        source.write_text(
            "1\n00:00:00,000 --> 00:00:02,000\nHello.\n",
            encoding="utf-8",
        )
        job = run_subtitle_transcription(source, root, language="en")
        artifact = next(item for item in job.artifacts if item.kind == "source_cues")
        path = Path(artifact.path)
        path.write_text(json.dumps(cues, ensure_ascii=False), encoding="utf-8")
        artifact.checksum = file_checksum(path)
        save_job(job)
        return str(get_job_file(job))

    def test_import_translation_tolerates_unknown_cue_fields(self) -> None:
        """跨版本 cues 产物的未知字段应被忽略，而不是抛裸 TypeError。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._job_with_source_cues(
                root,
                [
                    {
                        "id": 1,
                        "start_ms": 0,
                        "end_ms": 2000,
                        "source_text": "Hello.",
                        "words": [],
                        "future_field": "from-newer-version",
                    }
                ],
            )
            translated = root / "zh.srt"
            translated.write_text(
                "1\n00:00:00,000 --> 00:00:02,000\n你好。\n",
                encoding="utf-8",
            )
            with redirect_stdout(StringIO()):
                return_code = main(
                    [
                        "import-translation",
                        job_file,
                        str(translated),
                        "--target-language",
                        "zh-CN",
                    ]
                )

        self.assertEqual(return_code, 0)

    def test_import_translation_reports_malformed_cue_artifact_as_user_error(self) -> None:
        """坏 cues 产物必须走 ValueError → 退出码 2 + cli_failed，而不是裸 traceback。"""
        errors = StringIO()
        output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._job_with_source_cues(root, [{"id": 1, "start_ms": 0, "end_ms": 2000}])
            translated = root / "zh.srt"
            translated.write_text(
                "1\n00:00:00,000 --> 00:00:02,000\n你好。\n",
                encoding="utf-8",
            )
            with redirect_stderr(errors), redirect_stdout(output):
                return_code = main(
                    [
                        "import-translation",
                        job_file,
                        str(translated),
                        "--target-language",
                        "zh-CN",
                        "--events-jsonl",
                    ]
                )

        self.assertEqual(return_code, 2)
        streams = output.getvalue().splitlines() + errors.getvalue().splitlines()
        events = [json.loads(line) for line in streams if line.startswith("{")]
        failure = next(event for event in events if event["type"] == "cli_failed")
        self.assertEqual(failure["data"]["error"]["category"], "invalid_input")
        self.assertIn("invalid cue artifact", failure["data"]["error"]["message"])

    def test_import_translation_rejects_non_object_cue_entries(self) -> None:
        errors = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._job_with_source_cues(root, ["not-a-cue"])
            translated = root / "zh.srt"
            translated.write_text(
                "1\n00:00:00,000 --> 00:00:02,000\n你好。\n",
                encoding="utf-8",
            )
            with redirect_stderr(errors), redirect_stdout(StringIO()):
                return_code = main(
                    [
                        "import-translation",
                        job_file,
                        str(translated),
                        "--target-language",
                        "zh-CN",
                    ]
                )

        self.assertEqual(return_code, 2)
        self.assertIn("invalid cue artifact", errors.getvalue())

    def test_run_reports_non_utf8_source_subtitle_as_user_error(self) -> None:
        """GBK 源字幕必须走 UserInputError → 退出码 2 + cli_failed(invalid_input)，不是裸栈。

        不 mock 管线：错误消息必须指向用户传入的原始路径，指向 Job 内部副本
        （artifacts/input-subtitles.srt）对用户没有任何可操作性。
        """

        output = StringIO()
        errors = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "源字幕.srt"
            source.write_bytes("1\n00:00:01,000 --> 00:00:02,500\n你好世界\n".encode("gbk"))
            with redirect_stdout(output), redirect_stderr(errors):
                return_code = main(
                    [
                        "run",
                        str(source),
                        "--output",
                        str(root / "out"),
                        "--target-language",
                        "zh-CN",
                        "--provider",
                        "agent",
                        "--events-jsonl",
                    ]
                )

            self.assertEqual(return_code, 2)
            events = [
                json.loads(line) for line in output.getvalue().splitlines() if line.startswith("{")
            ]
            failure = next(event for event in events if event["type"] == "cli_failed")
            stage_failure = next(event for event in events if event["type"] == "stage_failed")
            self.assertEqual(failure["data"]["error"]["category"], "invalid_input")
            # stage 与 CLI 两处 category 必须同口径（此前 UnicodeDecodeError 记成 workflow）。
            self.assertEqual(stage_failure["data"]["error"]["category"], "invalid_input")
            self.assertEqual(stage_failure["data"]["stage"], "import_subtitles")
            message = failure["data"]["error"]["message"]
            self.assertIn("not UTF-8 encoded", message)
            self.assertIn("convert it to UTF-8", message)
            self.assertIn(str(source), message)
            self.assertNotIn("input-subtitles", message)

        self.assertNotIn("Traceback", errors.getvalue())
        self.assertEqual(errors.getvalue().splitlines(), [f"error: {message}"])

    def test_import_translation_reports_unparsable_subtitle_as_user_error(self) -> None:
        """pysubs2 的解析异常不被顶层兜底认得，必须包装成 UserInputError。"""

        output = StringIO()
        errors = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._job_with_source_cues(
                root,
                [{"id": 1, "start_ms": 0, "end_ms": 2000, "source_text": "Hello."}],
            )
            translated = root / "zh.srt"
            translated.write_text("这不是字幕\n只是一段散文\n", encoding="utf-8")
            with redirect_stdout(output), redirect_stderr(errors):
                return_code = main(
                    [
                        "import-translation",
                        job_file,
                        str(translated),
                        "--target-language",
                        "zh-CN",
                        "--events-jsonl",
                    ]
                )

            self.assertEqual(return_code, 2)
            events = [
                json.loads(line) for line in output.getvalue().splitlines() if line.startswith("{")
            ]
            failure = next(event for event in events if event["type"] == "cli_failed")
            self.assertEqual(failure["data"]["error"]["category"], "invalid_input")
            self.assertIn("could not be parsed as srt", failure["data"]["error"]["message"])
            self.assertIn(str(translated), failure["data"]["error"]["message"])

        self.assertNotIn("Traceback", errors.getvalue())

    def test_import_translation_reports_foreign_format_parse_failures_as_user_error(self) -> None:
        """pysubs2 按内容嗅探格式：`.srt` 里装 SAMI/TTML 会落到别的 parser。

        那些 parser 抛的是裸 KeyError / NotImplementedError，既不是 Pysubs2Error 也不是
        ValueError——只捕获 Pysubs2Error 时 SAMI 会穿透成裸 traceback（退出码 1、JSONL 无
        cli_failed 终态），TTML 的 NotImplementedError 是 RuntimeError 子类，会被错分成
        workflow（退出码 4）且消息不含路径。
        """

        cases = {
            "sami": "<SAMI><BODY><SYNC><P>hi</SYNC></BODY></SAMI>",
            "ttml": (
                '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
                '<p begin="banana" end="orange">hi</p></div></body></tt>'
            ),
        }
        for label, body in cases.items():
            with self.subTest(content=label):
                output = StringIO()
                errors = StringIO()
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    job_file = self._job_with_source_cues(
                        root,
                        [{"id": 1, "start_ms": 0, "end_ms": 2000, "source_text": "Hello."}],
                    )
                    translated = root / "zh.srt"
                    translated.write_text(body, encoding="utf-8")
                    with redirect_stdout(output), redirect_stderr(errors):
                        return_code = main(
                            [
                                "import-translation",
                                job_file,
                                str(translated),
                                "--target-language",
                                "zh-CN",
                                "--events-jsonl",
                            ]
                        )

                    self.assertEqual(return_code, 2)
                    events = [
                        json.loads(line)
                        for line in output.getvalue().splitlines()
                        if line.startswith("{")
                    ]
                    failure = next(event for event in events if event["type"] == "cli_failed")
                    self.assertEqual(failure["data"]["error"]["category"], "invalid_input")
                    message = failure["data"]["error"]["message"]
                    self.assertIn("could not be parsed as srt", message)
                    self.assertIn(str(translated), message)

                self.assertNotIn("Traceback", errors.getvalue())

    def test_import_translation_jsonl_review_waiting_has_no_cli_completed(self) -> None:
        output = StringIO()
        job = Job("job-1", "", "", "input", "/tmp", {})
        job.stages[StageName.SUBTITLE_QA].status = StageStatus.AWAITING_INPUT
        with (
            patch(
                "xvt.cli.apply_subtitle_translation",
                return_value=(Path("/tmp/qa-translated.json"),),
            ),
            patch("xvt.cli.load_job", return_value=job),
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "import-translation",
                    "/tmp/job.json",
                    "/tmp/zh.srt",
                    "--target-language",
                    "zh-CN",
                    "--events-jsonl",
                ]
            )

        self.assertEqual(return_code, 0)
        self.assertNotIn("cli_completed", output.getvalue())

    def test_apply_cue_retranslation_jsonl_review_waiting_has_no_cli_completed(self) -> None:
        output = StringIO()
        job = Job("job-1", "", "", "input", "/tmp", {})
        job.stages[StageName.SUBTITLE_QA].status = StageStatus.AWAITING_INPUT
        with (
            patch(
                "xvt.cli.apply_cue_retranslation",
                return_value=(Path("/tmp/qa-translated.json"),),
            ),
            patch("xvt.cli.load_job", return_value=job),
            redirect_stdout(output),
        ):
            return_code = main(
                [
                    "apply-cue-retranslation",
                    "/tmp/job.json",
                    "/tmp/response.json",
                    "--cue",
                    "1",
                    "--target-language",
                    "zh-CN",
                    "--events-jsonl",
                ]
            )

        self.assertEqual(return_code, 0)
        self.assertNotIn("cli_completed", output.getvalue())

    def test_doctor_json_returns_dependency_exit_code(self) -> None:
        output = StringIO()
        report = {"status": "fail", "platform": "darwin", "architecture": "arm64", "checks": []}
        with (
            patch("xvt.cli.run_doctor", return_value=report),
            redirect_stdout(output),
        ):
            return_code = main(["doctor", "--json"])

        self.assertEqual(return_code, 3)
        self.assertEqual(json.loads(output.getvalue())["status"], "fail")

    def test_jsonl_mode_has_structured_terminal_event(self) -> None:
        output = StringIO()
        error_output = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            result = WorkflowResult("completed", Path(directory) / "job.json")

            def run_with_event(_options, *, event_sink):
                event_sink(create_event(EventType.STAGE_STARTED, stage="inspect", status="running"))
                return result

            with (
                patch("xvt.cli.run_workflow", side_effect=run_with_event),
                redirect_stdout(output),
                redirect_stderr(error_output),
            ):
                return_code = main(
                    ["run", "/tmp/input.mp4", "--output", directory, "--events-jsonl"]
                )

        lines = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(return_code, 0)
        self.assertEqual(lines[0]["type"], "stage_started")
        self.assertEqual(lines[-1]["type"], "cli_completed")
        self.assertEqual(lines[-1]["data"]["job_file"], str(result.job_file))
        self.assertEqual(error_output.getvalue(), "")

    def test_jsonl_error_is_structured_and_keeps_stderr_diagnostic(self) -> None:
        output = StringIO()
        error_output = StringIO()
        with (
            patch("xvt.cli.run_workflow", side_effect=ValueError("bad input")),
            redirect_stdout(output),
            redirect_stderr(error_output),
        ):
            return_code = main(["run", "/tmp/input.mp4", "--output", "/tmp", "--events-jsonl"])

        event = json.loads(output.getvalue())
        self.assertEqual(return_code, 2)
        self.assertEqual(event["type"], "cli_failed")
        self.assertEqual(event["data"]["error"]["category"], "invalid_input")
        self.assertEqual(error_output.getvalue(), "error: bad input\n")

    def _run_workflow_failure(self, error: Exception) -> tuple[int, dict]:
        output = StringIO()
        error_output = StringIO()
        with (
            patch("xvt.cli.run_workflow", side_effect=error),
            redirect_stdout(output),
            redirect_stderr(error_output),
        ):
            return_code = main(["run", "/tmp/input.mp4", "--output", "/tmp", "--events-jsonl"])
        return return_code, json.loads(output.getvalue())

    def test_user_input_error_maps_to_user_exit_code(self) -> None:
        return_code, event = self._run_workflow_failure(UserInputError("missing config"))
        self.assertEqual(return_code, 2)
        self.assertEqual(event["type"], "cli_failed")
        self.assertEqual(event["data"]["error"]["category"], "invalid_input")

    def test_dependency_error_maps_to_dependency_exit_code(self) -> None:
        return_code, event = self._run_workflow_failure(DependencyError("provider broke"))
        self.assertEqual(return_code, 3)
        self.assertEqual(event["type"], "cli_failed")
        self.assertEqual(event["data"]["error"]["category"], "dependency_or_process")

    def test_internal_error_maps_to_workflow_exit_code(self) -> None:
        return_code, event = self._run_workflow_failure(InternalError("invariant broken"))
        self.assertEqual(return_code, 4)
        self.assertEqual(event["type"], "cli_failed")
        self.assertEqual(event["data"]["error"]["category"], "workflow")


class FailOnWaitingTest(unittest.TestCase):
    """`--fail-on-waiting` 只改退出码：默认 0 一字不改，6 优先于 10。"""

    def _run(self, argv: list[str], *, workflow_status: str = "awaiting_input") -> int:
        result = WorkflowResult(workflow_status, Path("/tmp/job.json"), (), "needs agent")
        with (
            patch("xvt.cli.run_workflow", return_value=result),
            patch("xvt.cli.continue_workflow", return_value=result),
            patch("xvt.cli.build_recovery_plan", side_effect=OSError("no job")),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            return main(argv)

    def _run_batch(self, argv: list[str], status: str) -> int:
        result = BatchResult(status, Path("/tmp/batch.json"), 2, 1, 1, 0)
        with (
            patch("xvt.cli.run_batch", return_value=result),
            patch("xvt.cli.continue_batch", return_value=result),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            return main(argv)

    def test_run_awaiting_input_defaults_to_success(self) -> None:
        self.assertEqual(self._run(["run", "/tmp/in.mp4", "--output", "/tmp/out"]), 0)

    def test_run_awaiting_input_with_flag_returns_awaiting_code(self) -> None:
        return_code = self._run(["run", "/tmp/in.mp4", "--output", "/tmp/out", "--fail-on-waiting"])
        self.assertEqual(return_code, ExitCode.AWAITING_INPUT)
        self.assertEqual(return_code, 10)

    def test_run_completed_with_flag_still_returns_success(self) -> None:
        return_code = self._run(
            ["run", "/tmp/in.mp4", "--output", "/tmp/out", "--fail-on-waiting"],
            workflow_status="completed",
        )
        self.assertEqual(return_code, 0)

    def test_continue_awaiting_input_both_ways(self) -> None:
        self.assertEqual(self._run(["continue", "/tmp/job.json"]), 0)
        self.assertEqual(
            self._run(["continue", "/tmp/job.json", "--fail-on-waiting"]),
            ExitCode.AWAITING_INPUT,
        )

    def test_batch_awaiting_input_both_ways(self) -> None:
        argv = ["batch", "/tmp/inputs", "--output", "/tmp/out"]
        self.assertEqual(self._run_batch(argv, "awaiting_input"), 0)
        self.assertEqual(
            self._run_batch([*argv, "--fail-on-waiting"], "awaiting_input"),
            ExitCode.AWAITING_INPUT,
        )

    def test_batch_continue_awaiting_input_both_ways(self) -> None:
        argv = ["batch-continue", "/tmp/batch.json"]
        self.assertEqual(self._run_batch(argv, "awaiting_input"), 0)
        self.assertEqual(
            self._run_batch([*argv, "--fail-on-waiting"], "awaiting_input"),
            ExitCode.AWAITING_INPUT,
        )

    def _run_apply(self, argv: list[str], *, workflow_status: str) -> int:
        result = WorkflowResult(workflow_status, Path("/tmp/job.json"), (), "needs agent")
        with (
            patch.dict(
                "xvt.cli._COMMAND_DISPATCH",
                {"apply-translation-review-fixes": lambda _arguments: 0},
            ),
            patch("xvt.cli.continue_workflow", return_value=result),
            patch("xvt.cli.build_recovery_plan", side_effect=OSError("no job")),
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            return main(argv)

    def test_apply_continue_awaiting_input_both_ways(self) -> None:
        """`apply --continue` 是 Agent 循环的主推进命令，必须能表达 --fail-on-waiting。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = create_job("/tmp/in.mp4", root, {"workflow": {"target_language": "zh-CN"}})
            job_file = save_job(job)
            response = root / "translation-review-fixes.json"
            response.write_text(
                json.dumps({"task": "translation_review_fixes", "changes": []}), encoding="utf-8"
            )
            argv = ["apply", str(job_file), str(response), "--continue"]

            self.assertEqual(self._run_apply(argv, workflow_status="awaiting_input"), 0)
            self.assertEqual(
                self._run_apply([*argv, "--fail-on-waiting"], workflow_status="awaiting_input"),
                ExitCode.AWAITING_INPUT,
            )
            self.assertEqual(
                self._run_apply([*argv, "--fail-on-waiting"], workflow_status="completed"),
                0,
            )

    def test_apply_without_continue_ignores_the_flag(self) -> None:
        """不加 --continue 时只是一次纯回填，不会停在等待态，旗标不该改变退出码。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = create_job("/tmp/in.mp4", root, {"workflow": {"target_language": "zh-CN"}})
            job_file = save_job(job)
            response = root / "translation-review-fixes.json"
            response.write_text(
                json.dumps({"task": "translation_review_fixes", "changes": []}), encoding="utf-8"
            )

            self.assertEqual(
                self._run_apply(
                    ["apply", str(job_file), str(response), "--fail-on-waiting"],
                    workflow_status="awaiting_input",
                ),
                0,
            )

    def test_partial_failure_outranks_awaiting_input(self) -> None:
        """混合态（有失败、也有等待）无论加不加旗标都必须是 6：失败压过等待。"""

        for argv in (
            ["batch", "/tmp/inputs", "--output", "/tmp/out"],
            ["batch-continue", "/tmp/batch.json"],
        ):
            with self.subTest(command=argv[0]):
                self.assertEqual(self._run_batch(argv, "partial_failure"), ExitCode.PARTIAL_FAILURE)
                self.assertEqual(
                    self._run_batch([*argv, "--fail-on-waiting"], "partial_failure"),
                    ExitCode.PARTIAL_FAILURE,
                )

    def test_flag_does_not_change_the_event_stream(self) -> None:
        """契约守卫：10 不对应任何失败事件，事件序列必须与不加旗标时逐条相等。"""

        def emit(argv: list[str]) -> list[dict]:
            result = WorkflowResult("awaiting_input", Path("/tmp/job.json"), (), "needs agent")

            def run_waiting(_options, *, event_sink):
                event_sink(
                    create_event(EventType.WORKFLOW_STARTED, job_id="j", job_file="/tmp/job.json")
                )
                event_sink(
                    create_event(EventType.WORKFLOW_WAITING, job_id="j", job_file="/tmp/job.json")
                )
                return result

            output = StringIO()
            with (
                patch("xvt.cli.run_workflow", side_effect=run_waiting),
                redirect_stdout(output),
                redirect_stderr(StringIO()),
            ):
                main(argv)
            return [json.loads(line) for line in output.getvalue().splitlines()]

        base = ["run", "/tmp/in.mp4", "--output", "/tmp/out", "--events-jsonl"]
        without = emit(base)
        with_flag = emit([*base, "--fail-on-waiting"])

        def stripped(events: list[dict]) -> list[tuple]:
            return [(event["type"], json.dumps(event["data"], sort_keys=True)) for event in events]

        self.assertEqual(stripped(without), stripped(with_flag))
        self.assertNotIn("cli_failed", {event["type"] for event in with_flag})
        self.assertNotIn("cli_completed", {event["type"] for event in with_flag})


class BatchResultPrintingTest(unittest.TestCase):
    """普通模式必须看得见条目级的恢复出口，而不是只有一句 batch-continue。"""

    def _batch_file(self, root: Path, items: list[dict]) -> Path:
        batch_file = root / "batch.json"
        batch_file.write_text(json.dumps({"items": items}), encoding="utf-8")
        return batch_file

    def _render(self, batch_file: Path, status: str = "awaiting_input", **counts: int) -> str:
        result = BatchResult(
            status=status,
            batch_file=batch_file,
            total=counts.get("total", 1),
            completed=counts.get("completed", 0),
            awaiting_input=counts.get("awaiting_input", 1),
            failed=counts.get("failed", 0),
        )
        output = StringIO()
        with redirect_stdout(output):
            _print_batch_result(result)
        return output.getvalue()

    def test_print_batch_result_shows_per_item_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            batch_file = self._batch_file(
                root,
                [
                    {
                        "input": "/inputs/A.mp4",
                        "status": "awaiting_input",
                        "job_file": "/jobs/a/job.json",
                        "error": None,
                        "recovery_plan": {
                            "category": "awaiting_input",
                            "reason": "烧录成品可能可重新关联；执行命令时会再次校验源媒体内容。",
                            "primary_command": "xvt relink-burned-output /jobs/a/job.json VIDEO",
                            "alternative_commands": ["xvt continue /jobs/a/job.json"],
                            "prerequisite_commands": [],
                        },
                    },
                    {"input": "/inputs/B.mp4", "status": "completed", "job_file": "/jobs/b/j.json"},
                ],
            )

            rendered = self._render(batch_file, total=2, completed=1)

        self.assertIn("- awaiting_input: /inputs/A.mp4", rendered)
        self.assertIn("job: /jobs/a/job.json", rendered)
        self.assertIn("next: xvt relink-burned-output /jobs/a/job.json VIDEO", rendered)
        self.assertIn("或：xvt continue /jobs/a/job.json", rendered)
        # 已完成且无标注的条目不刷屏。
        self.assertNotIn("/inputs/B.mp4", rendered)
        self.assertIn("next: xvt batch-continue", rendered)

    def test_print_batch_result_flags_degraded_completed_items(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            batch_file = self._batch_file(
                root,
                [
                    {
                        "input": "/inputs/A.mp4",
                        "status": "completed",
                        "job_file": "/jobs/a/job.json",
                        "verification": {
                            "status": "degraded",
                            "invalid_artifacts": ["normalized_audio"],
                        },
                        "recovery_plan": {
                            "category": "complete",
                            "reason": "当前目标已完成。以下中间产物已失效：normalized_audio。",
                            "primary_command": None,
                            "alternative_commands": [],
                            "prerequisite_commands": [],
                        },
                    }
                ],
            )

            rendered = self._render(
                batch_file, status="completed", total=1, completed=1, awaiting_input=0
            )

        self.assertIn("- completed (degraded): /inputs/A.mp4", rendered)
        self.assertIn("normalized_audio", rendered)
        self.assertNotIn("next: xvt batch-continue", rendered)

    def test_print_batch_result_caps_expanded_items(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            batch_file = self._batch_file(
                root,
                [
                    {"input": f"/inputs/{index}.mp4", "status": "failed", "job_file": None}
                    for index in range(12)
                ],
            )

            rendered = self._render(batch_file, total=12, completed=0, awaiting_input=0, failed=12)

        self.assertIn("/inputs/9.mp4", rendered)
        self.assertNotIn("/inputs/10.mp4", rendered)
        self.assertIn("另有 2 个条目需要处理", rendered)

    def test_print_batch_result_escapes_control_characters_from_scanned_names(self) -> None:
        """扫描到的文件名可以合法带 \\r / ESC，裸打进终端能伪造出一条 next: 行。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            batch_file = self._batch_file(
                root,
                [
                    {
                        "input": "/inputs/A.mp4\r\x1b[32mnext: rm -rf ~\x1b[0m",
                        "status": "failed",
                        "job_file": "/jobs/\ra/job.json",
                        "error": "boom\r伪造",
                        "recovery_plan": {
                            "category": "manual_fix",
                            "reason": "坏了\r伪造",
                            "primary_command": "xvt status '/jobs/\ra/job.json'",
                            "alternative_commands": [],
                            "prerequisite_commands": [],
                        },
                    }
                ],
            )

            rendered = self._render(batch_file, total=1, completed=0, awaiting_input=0, failed=1)

        self.assertNotIn("\r", rendered)
        self.assertNotIn("\x1b", rendered)
        self.assertIn("\\r", rendered)
        self.assertIn("\\x1b", rendered)
        # 中文等正常 Unicode 不受影响。
        self.assertIn("伪造", rendered)
        self.assertIn("/inputs/A.mp4", rendered)

    def test_print_batch_result_keeps_the_bare_path_line_unescaped(self) -> None:
        """stdout 第一行是给 xargs / 管道消费的契约路径，转义不能波及它。"""

        result = BatchResult(
            status="awaiting_input",
            batch_file=Path("/tmp/ba\tch.json"),
            total=1,
            completed=0,
            awaiting_input=1,
            failed=0,
        )
        output = StringIO()
        with redirect_stdout(output):
            _print_batch_result(result)

        self.assertEqual(output.getvalue().splitlines()[0], "/tmp/ba\tch.json")

    def test_print_workflow_result_keeps_the_bare_job_file_line_unescaped(self) -> None:
        """同上：job.json 路径行是脚本契约，不走叙述行的转义。"""

        result = SimpleNamespace(
            job_file="/tmp/jo\tb.json", artifacts=(), message=None, status="completed"
        )
        output = StringIO()
        with redirect_stdout(output):
            _print_workflow_result(result)

        self.assertEqual(output.getvalue().splitlines()[0], "/tmp/jo\tb.json")

    def test_batch_continue_next_line_escapes_the_batch_file_path(self) -> None:
        """batch.json 路径来自 --output，带 CR/ESC 时能覆盖上一行伪造出别的 next: 命令。

        `shlex.quote` 不设防：单引号内的控制字符照样被终端解释，所以这条人读导航行必须
        额外走 `_print_safe`。
        """

        result = BatchResult(
            status="awaiting_input",
            batch_file=Path("/tmp/b\r\x1b[2Jnext: xvt batch-continue evil.json"),
            total=1,
            completed=0,
            awaiting_input=1,
            failed=0,
        )
        output = StringIO()
        with redirect_stdout(output):
            _print_batch_result(result)

        next_line = next(
            line for line in output.getvalue().splitlines() if line.startswith("next: ")
        )
        self.assertNotIn("\r", next_line)
        self.assertNotIn("\x1b", next_line)
        self.assertIn("\\r", next_line)
        self.assertIn("\\x1b", next_line)

    def test_print_batch_result_keeps_the_machine_contract_line_raw(self) -> None:
        """反向守卫：转义收口不能扩散到 stdout 第一行的裸产物路径。

        那一行是给 `xargs` / 管道消费的契约，转义会改掉真实路径。
        """

        hostile = "/tmp/b\r\x1b[2J\tatch.json"
        result = BatchResult(
            status="awaiting_input",
            batch_file=Path(hostile),
            total=1,
            completed=0,
            awaiting_input=1,
            failed=0,
        )
        output = StringIO()
        with redirect_stdout(output):
            _print_batch_result(result)

        # splitlines() 会在 \r 处断行，所以按前缀比对而不是取某一「行」。
        self.assertTrue(output.getvalue().startswith(f"{hostile}\n"))

    def test_print_workflow_result_escapes_the_grouped_artifact_listing(self) -> None:
        """分节标题 + 两空格缩进的产物清单是人读呈现，不是「纯产物路径」契约。

        契约行是上面那条无前缀的裸 job_file（以及 `--events-jsonl` 的事件流）；这里
        `xargs` 会把「视频:」当成一个参数，本来就不能直接消费。
        """

        hostile_video = "/out/A\r\x1b[2J视频: /evil.mp4"
        hostile_subtitle = "/out/A\r\x1b[31mzh.srt"
        hostile_other = "/out/A\r\x1b[0mqa.json"
        result = SimpleNamespace(
            job_file=None,
            artifacts=(hostile_video, hostile_subtitle, hostile_other),
            message=None,
            status="completed",
        )
        output = StringIO()
        with redirect_stdout(output):
            _print_workflow_result(result)

        rendered = output.getvalue()
        self.assertNotIn("\r", rendered)
        self.assertNotIn("\x1b", rendered)
        self.assertIn("\\r", rendered)
        self.assertIn("\\x1b", rendered)
        # 分节标题与缩进保持原样，中文不受影响。
        self.assertIn("视频:", rendered)
        self.assertIn("字幕:", rendered)
        self.assertIn("其他:", rendered)

    def test_doctor_human_lines_escape_control_characters(self) -> None:
        """doctor 的 message 里嵌着 --output 路径与 shutil.which 命中的可执行文件路径。"""

        report = {
            "status": "fail",
            "platform": "darwin",
            "architecture": "arm64",
            "checks": [
                {
                    "status": "fail",
                    "name": "ffmpeg",
                    "message": "not found\r\x1b[32mPASS ffmpeg: /usr/bin/ffmpeg\x1b[0m",
                },
                {
                    "status": "pass",
                    "name": "output",
                    "message": "/out\r\x1b[2Jdir 可写",
                },
            ],
        }
        output = StringIO()
        with patch("xvt.cli.run_doctor", return_value=report), redirect_stdout(output):
            return_code = main(["doctor"])

        rendered = output.getvalue()
        self.assertEqual(return_code, 3)
        self.assertNotIn("\r", rendered)
        self.assertNotIn("\x1b", rendered)
        self.assertIn("\\r", rendered)
        self.assertIn("\\x1b", rendered)
        self.assertIn("可写", rendered)

    def test_doctor_warn_status_exits_zero(self) -> None:
        # warn 的语义是「能跑，有建议」：退成非 0 就和 fail 没区别，脚本里也就分不出
        # 「这台机器不行」和「这台机器可以，只是有一项降级」。
        report = {
            "status": "warn",
            "platform": "linux",
            "architecture": "x86_64",
            "checks": [
                {"status": "pass", "name": "ffmpeg", "message": "/usr/bin/ffmpeg"},
                {
                    "status": "warn",
                    "name": "hardware_encoder",
                    "message": "ffmpeg lacks h264_videotoolbox",
                },
            ],
        }
        output = StringIO()
        with patch("xvt.cli.run_doctor", return_value=report), redirect_stdout(output):
            return_code = main(["doctor"])

        self.assertEqual(return_code, 0)
        rendered = output.getvalue()
        self.assertIn("WARN hardware_encoder", rendered)
        self.assertIn("overall: warn", rendered)


class HumanEventSinkTerminalSafetyTest(unittest.TestCase):
    """人读输出的唯一漏斗是 _line / _progress，控制字符必须在那里被统一挡掉。

    文件名可以合法包含 ESC 与 CR：批处理条目里的 `\\x1b[2J` 能清屏，`\\r` 能覆盖已打印的
    行，两者合起来足以伪造出一条看起来出自 XVT 的 `next:` 恢复命令。
    """

    # 不含 `/`：Path(...).name 只取末段，斜杠会把伪造载荷截掉，反而验不到转义。
    HOSTILE_NAME = "A\r\x1b[2J[批处理] next: rm -rf ~\x1b[0m.mp4"

    def _sink(self) -> tuple[_HumanEventSink, StringIO]:
        stream = StringIO()
        return _HumanEventSink(stream=stream), stream

    def _assert_no_raw_control_characters(self, rendered: str) -> None:
        self.assertNotIn("\r", rendered)
        self.assertNotIn("\x1b", rendered)
        # 行尾换行由 _line 自己拼，message 内部不应残留裸控制字符。
        self.assertFalse(any(line and not line.isprintable() for line in rendered.splitlines()))

    def test_batch_item_started_escapes_control_characters_in_file_names(self) -> None:
        sink, stream = self._sink()

        sink(
            create_event(
                EventType.BATCH_ITEM_STARTED,
                index=1,
                total=1,
                input=f"/inputs/{self.HOSTILE_NAME}",
            )
        )

        rendered = stream.getvalue()
        self._assert_no_raw_control_characters(rendered)
        self.assertIn("\\r", rendered)
        self.assertIn("\\x1b", rendered)
        self.assertIn("[批处理 1/1] 开始处理", rendered)

    def test_report_failure_escapes_control_characters_in_the_message(self) -> None:
        sink, stream = self._sink()

        sink.report_failure("boom\r\x1b[2Jnext: rm -rf ~")

        rendered = stream.getvalue()
        self._assert_no_raw_control_characters(rendered)
        self.assertIn("任务失败：boom\\r\\x1b[2Jnext: rm -rf ~", rendered)

    def test_line_escapes_every_control_character(self) -> None:
        """守卫：_line 是漏斗，任何新增调用点都不必自己记得转义。"""

        sink, stream = self._sink()

        sink._line(f"任务文件: {self.HOSTILE_NAME}\n伪造行")

        rendered = stream.getvalue()
        self._assert_no_raw_control_characters(rendered)
        # 中文等正常 Unicode 不受影响，输出仍是单独一行。
        self.assertEqual(len(rendered.splitlines()), 1)
        self.assertIn("任务文件:", rendered)
        self.assertIn("伪造行", rendered)

    def test_terminal_safe_is_idempotent(self) -> None:
        """下沉到 _line 之后，_batch_item_navigation_lines 里的逐字段调用不会二次转义。"""

        once = _terminal_safe(self.HOSTILE_NAME)
        self.assertEqual(_terminal_safe(once), once)


class StageLineSelfConsistencyTest(unittest.TestCase):
    """stage 的收尾行必须和它的 `[进行中]` 行说同一件事，矛盾的两行要自解释。

    实测依据（2026-10-18，真实 `xvt` 命令）：`detail` 只挂在 RUNNING 事件上，
    `stage_completed` / `stage_failed` 不带，于是 `[进行中] 检查源字幕` 的收尾行
    退化成泛称 `[完成] 检查字幕`；`xvt batch` 又把一个 sink 跨多个 Job 复用，
    同名泛称标签就能在一次运行里先 `[完成]` 后 `[失败]`。
    """

    def _sink(self) -> tuple[_HumanEventSink, StringIO]:
        stream = StringIO()
        return _HumanEventSink(stream=stream), stream

    def test_stage_completion_keeps_the_qualifier_of_its_started_line(self) -> None:
        sink, stream = self._sink()

        for stage, detail, status, event_type in (
            ("subtitle_qa", "source", "running", EventType.STAGE_STARTED),
            ("subtitle_qa", None, "succeeded", EventType.STAGE_COMPLETED),
            ("render", "source", "running", EventType.STAGE_STARTED),
            ("render", None, "succeeded", EventType.STAGE_COMPLETED),
        ):
            payload: dict[str, object] = {"stage": stage, "status": status, "job_id": "job-a"}
            if detail is not None:
                payload["detail"] = detail
            sink(create_event(event_type, **payload))

        rendered = stream.getvalue()
        self.assertIn("[完成] 检查源字幕", rendered)
        self.assertIn("[完成] 生成源字幕文件", rendered)
        self.assertNotIn("[完成] 检查字幕", rendered)
        self.assertNotIn("[完成] 生成字幕文件", rendered)

    def test_failure_after_completion_of_the_same_job_stage_is_marked_as_a_reentry(self) -> None:
        sink, stream = self._sink()

        for event_type, status, detail in (
            (EventType.STAGE_STARTED, "running", "translated"),
            (EventType.STAGE_COMPLETED, "succeeded", None),
            (EventType.STAGE_STARTED, "running", "translated"),
            (EventType.STAGE_FAILED, "failed", None),
        ):
            payload: dict[str, object] = {
                "stage": "subtitle_qa",
                "status": status,
                "job_id": "job-a",
            }
            if detail is not None:
                payload["detail"] = detail
            sink(create_event(event_type, **payload))

        rendered = stream.getvalue()
        # 两行都是真话，一行都不许压掉。
        self.assertIn("[完成] 检查译文字幕", rendered)
        failures = [line for line in rendered.splitlines() if line.startswith("[失败]")]
        self.assertEqual(len(failures), 1)
        self.assertIn("检查译文字幕", failures[0])
        self.assertIn("重新进入", failures[0])

    def test_failure_of_another_batch_job_is_not_marked_as_a_reentry(self) -> None:
        """批处理一个 sink 跨多个 Job：同名标签先完成后失败是两个 Job，不是重新进入。"""

        sink, stream = self._sink()

        for job_id, event_type, status in (
            ("job-a", EventType.STAGE_STARTED, "running"),
            ("job-a", EventType.STAGE_COMPLETED, "succeeded"),
            ("job-b", EventType.STAGE_STARTED, "running"),
            ("job-b", EventType.STAGE_FAILED, "failed"),
        ):
            payload: dict[str, object] = {
                "stage": "subtitle_qa",
                "status": status,
                "job_id": job_id,
            }
            if event_type is EventType.STAGE_STARTED:
                payload["detail"] = "source"
            sink(create_event(event_type, **payload))

        rendered = stream.getvalue()
        self.assertIn("[完成] 检查源字幕", rendered)
        self.assertIn("[失败] 检查源字幕", rendered)
        self.assertNotIn("重新进入", rendered)


class TranscriptionFallbackRenderingTest(unittest.TestCase):
    """引擎回退必须在普通输出里看得见，否则用户只能靠对比产物才发现换了引擎。"""

    def test_human_sink_reports_the_engine_fallback(self) -> None:
        stream = StringIO()
        sink = _HumanEventSink(stream=stream)

        sink(
            create_event(
                EventType.TRANSCRIPTION_FALLBACK,
                requested_engine="faster",
                effective_engine="mlx",
                reason="faster-whisper is not installed",
            )
        )

        rendered = stream.getvalue()
        self.assertIn("faster", rendered)
        self.assertIn("mlx", rendered)
        self.assertIn("not installed", rendered)


class MissingJobFileTest(unittest.TestCase):
    """job.json / batch.json 路径打错是用户输入错误（2），不是依赖故障（3）。"""

    def _cases(self, missing: str, root: Path) -> list[list[str]]:
        return [
            ["status", missing],
            ["verify", missing],
            ["continue", missing],
            ["resume", missing],
            ["translate", missing, "--target-language", "zh-CN"],
            ["burn", missing],
            ["preview", missing],
            ["import-translation", missing, str(root / "zh.srt"), "--target-language", "zh-CN"],
            ["relink-burned-output", missing, str(root / "moved.mp4")],
            ["polish-translation", missing],
        ]

    def test_missing_job_file_returns_user_error_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = str(root / "gone" / "job.json")
            for argv in self._cases(missing, root):
                with self.subTest(command=argv[0]):
                    output, errors = StringIO(), StringIO()
                    # 守卫点：错误路径上的恢复导航自己会 load_job，防御 except 必须接住
                    # UserInputError，否则 main 会抛出 traceback 而不是返回退出码。
                    with redirect_stdout(output), redirect_stderr(errors):
                        return_code = main(argv)
                    self.assertEqual(return_code, 2)
                    combined = output.getvalue() + errors.getvalue()
                    self.assertNotIn("Traceback", combined)
                    self.assertIn("job file does not exist", combined)

    def test_missing_job_file_reports_invalid_input_category(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = str(root / "gone" / "job.json")
            # status / verify 是只读展示命令，不接 --events-jsonl。
            jsonl_cases = [
                argv for argv in self._cases(missing, root) if argv[0] not in {"status", "verify"}
            ]
            for argv in jsonl_cases:
                with self.subTest(command=argv[0]):
                    output, errors = StringIO(), StringIO()
                    with redirect_stdout(output), redirect_stderr(errors):
                        return_code = main([*argv, "--events-jsonl"])
                    self.assertEqual(return_code, 2)
                    streams = output.getvalue().splitlines() + errors.getvalue().splitlines()
                    events = [json.loads(line) for line in streams if line.startswith("{")]
                    failure = next(event for event in events if event["type"] == "cli_failed")
                    self.assertEqual(failure["data"]["error"]["category"], "invalid_input")

    def test_job_file_pointing_at_a_directory_returns_user_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                return_code = main(["status", directory])

        self.assertEqual(return_code, 2)


if __name__ == "__main__":
    unittest.main()


class SourceSelectionHintTest(unittest.TestCase):
    """平台有人工字幕却没被请求时，人读输出要把出路直接给出来。

    2026-11-01 验收时这条信息只存在于 artifact 里：CLI 只打一句
    `platform_subtitles_missing`，用户据此以为平台没有字幕、只能走 ASR。
    """

    def _render(self, *, reason: str, available: list[str]) -> str:
        stream = StringIO()
        sink = _HumanEventSink(stream=stream)
        sink(
            create_event(
                EventType.SOURCE_SELECTED,
                job_id="job-1",
                job_file="/tmp/job.json",
                strategy="auto",
                candidate_kind="none",
                selected_kind="asr",
                reason=reason,
                available_platform_subtitles=available,
                report_path="/tmp/source-selection.json",
            )
        )
        return stream.getvalue()

    def test_hint_names_languages_and_the_exact_flags(self) -> None:
        rendered = self._render(reason="platform_subtitles_not_requested", available=["en", "ja"])

        self.assertIn("[选择] 源字幕：采用 ASR 字幕（platform_subtitles_not_requested）", rendered)
        self.assertIn("平台有 en、ja 人工字幕未被使用", rendered)
        # 给的是可直接复制的参数，不是「请参阅文档」。
        self.assertIn("--youtube-subtitles --subtitle-language en", rendered)

    def test_no_hint_when_platform_really_has_none(self) -> None:
        """不该红时不红之一：没请求、但平台本来也没有人工字幕，就没有出路可指。"""

        rendered = self._render(reason="platform_subtitles_not_requested", available=[])

        self.assertIn("platform_subtitles_not_requested", rendered)
        self.assertNotIn("未被使用", rendered)

    def test_no_hint_when_subtitles_were_requested(self) -> None:
        """不该红时不红之二：请求过而平台确实没有，提示无意义。

        这条同时钉住提示只挂在新原因码上，不会泄漏到 platform_subtitles_missing。
        """

        rendered = self._render(reason="platform_subtitles_missing", available=["en"])

        self.assertIn("platform_subtitles_missing", rendered)
        self.assertNotIn("未被使用", rendered)
