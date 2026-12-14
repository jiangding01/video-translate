"""渲染腿丢了 ``media.json``：能补就补，补不回就在推进之前说清楚（MEDIA_INFO_RENDER_LEG_PLAN）。

方案 docs/MEDIA_INFO_RENDER_LEG_PLAN.md「测试」1–8。本文件钉住：

- 下移到 ``pipeline.common`` 的补回谓词与实现：``media_info_needed``、``media_info_restorable``、
  ``media_info_restore_blocker``、``restore_media_info``；``workflow.media_info_render_blocker``；
- ``continue`` 在转写腿之后、推进之前补回（先重新 load、看源身份、cues 失效照旧报原错）；
- ``continue_entry_check`` 的第五道（含等待态、只剩 burn 不拒、远程下载中断不拒、
  ``--acknowledge-*`` 写前预判）；
- 渲染腿先取 QA 上下文：取不到时不把 SUBTITLE_QA 记成 FAILED；
- ``translation_source_media`` 报错给出 ``resume`` → ``status`` 的出口；
- ``status`` 的 media_info 外层包装与批处理条目终态。

**媒体探测真跑**：媒体由 ``make_lavfi_media`` 现造，ffprobe 不打桩（只在「必须不探测」的断言上
把调用点换成即失败的桩）。翻译提供方一被调用即失败：Job 带导入译文，或用 Agent 模式回填。
"""

from __future__ import annotations

import json
import shlex
import shutil
import tempfile
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

from test_local_source_identity import (
    _CLEARED_FIELDS,
    LOCAL_SOURCE_IDENTITY_KEY,
    _cli,
    _job_files,
    _job_snapshot,
    _touch,
)
from test_transcription_leg_navigation import (
    _LEGACY,
    _MISSING,
    _OLD_MEDIA_ERROR,
    _PROBE_FORBIDDEN,
    _REMOTE,
    _LegFixtures,
)

import xvt.pipeline.common as common
import xvt.recovery
from xvt.batch import continue_batch, run_batch
from xvt.errors import SOURCE_AUDIO_MISSING_MARKER, UserInputError
from xvt.job_store import create_job, get_job_file, load_job, save_job
from xvt.models import StageName, StageStatus, Transcript, Word
from xvt.pipeline import complete_translated_outputs, translation_review_input_path
from xvt.pipeline.common import (
    LocalSourceCheck,
    media_info_needed,
    media_info_restorable,
    media_info_restore_blocker,
    translation_source_media,
)
from xvt.recovery import RecoveryPlan, build_recovery_plan, valid_artifact_path
from xvt.workflow import WorkflowOptions, continue_workflow, media_info_render_blocker
from xvt.workflow_config import get_workflow_config, set_workflow_config

_OLD_QA_ERROR = "translation QA requires checksum-valid media metadata"
_RESTORE_NOTE = "media.json 已失效，先运行 resume 补回"
_UNRESTORABLE_NOTE = "media.json 已失效且无法补回"
_SIZE_PREFIX = "cannot determine the burn source media dimensions: "
_ISSUE = {
    "category": "meaning_error",
    "cue_ids": [1],
    "severity": "review",
    "message": "wrong meaning",
    "suggested_items": [{"id": 1, "text": "您好。"}],
}


class _Fixtures(_LegFixtures):
    def setUp(self) -> None:
        super().setUp()
        environment = patch.dict(
            "os.environ",
            {
                "XVT_TRANSLATION_BASE_URL": "",
                "XVT_TRANSLATION_MODEL": "",
                "XVT_TRANSLATION_API_KEY": "",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        provider = patch(
            "xvt.pipeline.translation.run_provider_batches",
            side_effect=AssertionError("translation provider must not be called"),
        )
        provider.start()
        self.addCleanup(provider.stop)
        self._responses = 0

    # ---- Job 形态 ----

    def _agent_wait(self, *extra: str) -> Path:
        """B：Agent 整轮翻译等待。"""

        return self._run("--target-language", "zh-CN", "--provider", "agent", *extra)

    def _manifest(self, job_file: Path, kind: str) -> dict[str, Any]:
        path = valid_artifact_path(load_job(job_file), kind)
        assert path is not None, kind
        return json.loads(path.read_text(encoding="utf-8"))

    def _write(self, name: str, payload: dict[str, Any]) -> Path:
        self._responses += 1
        path = self.root / f"{self._responses}-{name}"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def _translation_response(self, job_file: Path) -> Path:
        batches = self._manifest(job_file, "translation_batches")
        return self._write(
            "translation.json",
            {
                "items": [
                    {"id": item["id"], "text": f"译文第{item['id']}句。"}
                    for batch in batches["batches"]
                    for item in batch["items"]
                ],
                **{
                    key: batches[key]
                    for key in ("job_id", "task", "task_version", "fingerprint")
                    if key in batches
                },
            },
        )

    def _polished_translation_wait(self) -> Path:
        """E1 之前：polished + Agent，等整轮翻译与润色的回填。"""

        return self._agent_wait("--translation-quality", "polished")

    def _semantic_wait_job(self) -> Path:
        """E2：语义校对修过一轮仍有 review 问题，停在等待人工译文修订。"""

        job_file = self._polished_translation_wait()
        code, text = _cli(
            "apply", str(job_file), str(self._translation_response(job_file)), "--continue"
        )
        self.assertEqual(code, 0, text)
        review = self._manifest(job_file, "translation_semantic_qa")
        batch_id = review["batches"][0]["id"]
        payload = {
            "fingerprint": review["fingerprint"],
            "initial_results": [{"batch": batch_id, "issues": [_ISSUE]}],
            "repair_results": [{"batch": 1, "items": [{"id": 1, "text": "您好，"}]}],
            "final_results": [{"batch": batch_id, "issues": [dict(_ISSUE, message="still")]}],
        }
        code, text = _cli("apply", str(job_file), str(self._write("semantic.json", payload)))
        self.assertEqual(code, 0, text)
        code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 0, text)
        self.assertEqual(build_recovery_plan(job_file).advance_steps, ("await_translation_review",))
        return job_file

    # ---- 断言 ----

    def _job_command(self, verb: str, job_file: Path) -> str:
        return f"xvt {verb} {shlex.quote(str(job_file.resolve()))}"

    def _run_command(self, command: str, **replacements: str) -> tuple[int, str]:
        argv = shlex.split(command)[1:]
        argv = [replacements.get(token, token) for token in argv]
        return _cli(*argv)

    def _assert_rejected(self, job_file: Path, expected: str) -> None:
        """``status`` 改判 manual_fix、不给命令；``continue`` 以同一句原因退出码 2，零写盘。"""

        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix", plan.reason)
        self.assertIn(expected, plan.reason)
        with xvt.recovery.readonly_checksum_scope():
            job = load_job(job_file)
            self.assertEqual(plan.reason, media_info_render_blocker(job, get_workflow_config(job)))
        for field in _CLEARED_FIELDS:
            self.assertFalse(getattr(plan, field), field)
        before = _job_snapshot(job_file)
        code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 2, text)
        self.assertIn(f"任务失败：{plan.reason}", text)
        self.assertEqual(_job_snapshot(job_file), before)


class PredicateTest(_Fixtures):
    """方案测试 1：下移后的谓词。"""

    def test_restore_has_a_single_implementation(self) -> None:
        """下移后 workflow 与 ``resume`` 用的是 ``pipeline.common`` 那一份（对象身份）。"""

        import xvt.pipeline.transcription.resume as resume
        import xvt.workflow

        for name in (
            "media_info_needed",
            "media_info_restorable",
            "media_info_restore_blocker",
            "restore_media_info",
        ):
            with self.subTest(name):
                self.assertIs(getattr(xvt.workflow, name), getattr(common, name))
                self.assertIs(getattr(xvt.pipeline, name), getattr(common, name))
        self.assertIs(resume.restore_media_info, common.restore_media_info)
        self.assertFalse(hasattr(resume, "_restore_media_info"))

    def test_media_info_needed(self) -> None:
        job_file = self._translated()
        job = load_job(job_file)
        config = get_workflow_config(job)
        assert config is not None
        self.assertTrue(media_info_needed(job, config))
        self.assertTrue(media_info_needed(job, None))
        self.assertFalse(media_info_needed(job, replace(config, burn_media=str(self.media))))

        output = self.root / "out-subtitle"
        code, text = _cli("run", str(self.subtitles), "--language", "en", "--output", str(output))
        self.assertEqual(code, 0, text)
        (subtitle_job,) = _job_files(output)
        subtitle = load_job(subtitle_job)
        self.assertFalse(media_info_needed(subtitle, get_workflow_config(subtitle)))

    def test_restorable_branches(self) -> None:
        def restorable(job_file: Path) -> bool:
            with xvt.recovery.readonly_checksum_scope():
                return media_info_restorable(load_job(job_file))

        job_file = self._translated()
        self.assertFalse(restorable(job_file), "media_info 有效时无需补回")
        self._drop(job_file, "media_info")
        self.assertTrue(restorable(job_file))

        with self.subTest("burn_media"):
            job = load_job(job_file)
            config = get_workflow_config(job)
            assert config is not None
            set_workflow_config(job, replace(config, burn_media=str(self.media)))
            save_job(job)
            self.assertFalse(restorable(job_file))

        with self.subTest("source_cues invalid"):
            job_file = self._translated()
            self._drop(job_file, "media_info", "source_cues")
            self.assertFalse(restorable(job_file))

        with self.subTest("legacy"):
            job_file = self._translated()
            self._make_legacy(job_file)
            self._drop(job_file, "media_info")
            self.assertFalse(restorable(job_file))

        with self.subTest("source missing"):
            job_file = self._translated()
            self._drop(job_file, "media_info")
            moved = self._move_source_away()
            self.assertFalse(restorable(job_file))
            moved.rename(self.media)

        with self.subTest("source swapped (H2)"):
            job_file = self._translated()
            self._drop(job_file, "media_info")
            self._swap_longer()
            self.assertFalse(restorable(job_file))
            # 补不回的表不看换源：status 的新包装因此不出声，交给外层的源身份包装。
            self.assertIsNone(media_info_restore_blocker(load_job(job_file)))

    def test_passed_source_check_is_used_as_is(self) -> None:
        job_file = self._translated()
        self._drop(job_file, "media_info")
        job = load_job(job_file)
        with patch(
            "xvt.pipeline.common.local_source_media_check",
            side_effect=AssertionError("must reuse the caller's check"),
        ):
            self.assertFalse(media_info_restorable(job, LocalSourceCheck("given reason")))
            self.assertTrue(media_info_restorable(job, LocalSourceCheck(None)))

    def test_render_blocker_conditions(self) -> None:
        job_file = self._translated()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info", "bilingual_ass")

        def blocker(job_file: Path, config: Any = "persisted") -> str | None:
            with xvt.recovery.readonly_checksum_scope():
                job = load_job(job_file)
                return media_info_render_blocker(
                    job, get_workflow_config(job) if config == "persisted" else config
                )

        hit = blocker(job_file)
        self.assertIn(_LEGACY, hit or "")
        self.assertEqual(hit, media_info_restore_blocker(load_job(job_file)))
        self.assertIsNone(blocker(job_file, None), "没有 workflow 配置")
        config = get_workflow_config(load_job(job_file))
        assert config is not None
        self.assertIsNone(blocker(job_file, replace(config, burn_media=str(self.media))))

        with self.subTest("转写腿要修（B1）"):
            self._drop(job_file, "source_srt")
            self.assertIsNone(blocker(job_file))

        with self.subTest("可补回"):
            job_file = self._translated()
            self._drop(job_file, "media_info", "bilingual_ass")
            self.assertIsNone(blocker(job_file))

        with self.subTest("计划为空（完成态）"):
            job_file = self._translated()
            self._make_legacy(job_file)
            self._drop(job_file, "media_info")
            self.assertIsNone(blocker(job_file))


class ContinueRestoreTest(_Fixtures):
    """方案测试 2：``continue`` 在转写腿之后、推进之前补回。"""

    def _assert_restored_and_complete(self, job_file: Path) -> None:
        job = load_job(job_file)
        self.assertIsNotNone(valid_artifact_path(job, "media_info"))
        self.assertIsNot(job.stages[StageName.SUBTITLE_QA].status, StageStatus.FAILED)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")

    def test_render_leg_jobs_complete(self) -> None:
        """A / A2 / A3 / C2：照 status 推荐的 continue 一条命令就能完成。"""

        for name, kinds, burned in (
            ("A", ("media_info", "bilingual_ass"), False),
            ("A2", ("media_info", "translated_srt"), False),
            ("A3", ("media_info", "translated_subtitle_qa"), False),
            ("C2", ("media_info", "bilingual_ass"), True),
        ):
            with self.subTest(name):
                job_file = self._run_burned() if burned else self._translated()
                self._drop(job_file, *kinds)
                plan = build_recovery_plan(job_file)
                self.assertEqual(plan.primary_command, self._job_command("continue", job_file))
                self.assertEqual(plan.prerequisite_commands, ())
                code, text = _cli("continue", str(job_file))
                self.assertEqual(code, 0, text)
                self._assert_restored_and_complete(job_file)

    def test_completed_job_is_restored_byte_identical(self) -> None:
        """A5：完成态只丢 media.json，continue 补回后仍是 complete，verify 通过。"""

        job_file = self._translated()
        media_json = valid_artifact_path(load_job(job_file), "media_info")
        assert media_json is not None
        original = media_json.read_bytes()
        self._drop(job_file, "media_info")
        events: list[Any] = []
        result = continue_workflow(job_file, event_sink=events.append)
        self.assertEqual(result.status, "completed")
        self.assertEqual(media_json.read_bytes(), original)
        self.assertEqual(
            [event.data.get("kind") for event in events if event.type == "artifact_created"],
            ["media_info"],
        )
        self._assert_restored_and_complete(job_file)
        code, text = _cli("verify", str(job_file))
        self.assertEqual(code, 0, text)

    def test_touched_source_is_rebound_before_restore(self) -> None:
        job_file = self._translated()
        self._drop(job_file, "media_info", "bilingual_ass")
        _touch(self.media)
        code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 0, text)
        identity = load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY]
        self.assertEqual(identity["mtime_ns"], self.media.stat().st_mtime_ns)
        self._assert_restored_and_complete(job_file)

    def test_swapped_completed_job_is_not_restored(self) -> None:
        """H2：完成态换源后再丢 media.json：放行、不补回、不报「被修改或移走」。"""

        job_file = self._translated()
        self._drop(job_file, "media_info")
        self._swap_longer()
        with patch(
            "xvt.pipeline.common.probe_media", side_effect=AssertionError("must not restore")
        ):
            code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 0, text)
        self.assertNotIn("补回期间被修改或移走", text)
        self.assertIsNone(valid_artifact_path(load_job(job_file), "media_info"))

    def test_invalid_cues_keep_the_old_error(self) -> None:
        """H1：cues 失效的本地 Job 照旧报原错，不补回、不重跑 ASR。"""

        job_file = self._translated()
        self._drop(job_file, "source_cues", "media_info")
        # 两处探测都打桩：补回的唯一实现在 common，resume 在 cues 失效分支上还有一处探测。
        with ExitStack() as stack:
            for target in _PROBE_FORBIDDEN:
                stack.enter_context(
                    patch(
                        target,
                        side_effect=AssertionError("must not probe on the invalid-cues branch"),
                    )
                )
            stack.enter_context(
                patch(
                    "xvt.pipeline.transcription.local.transcribe_audio",
                    side_effect=AssertionError("ASR must not run"),
                )
            )
            code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 2, text)
        self.assertIn(f"任务失败：{_OLD_MEDIA_ERROR}", text)
        self.assertIsNone(valid_artifact_path(load_job(job_file), "media_info"))

    def test_restore_after_transcription_repair_uses_a_fresh_job(self) -> None:
        """第二轮 M-1：转写腿修过之后先重新 load，不用过期对象覆盖 ``resume_job`` 的写入。

        构造 checksum 漂移：登记的 media.json 与补回结果不同（例如 ffprobe 升级）。过期对象
        看到的登记仍失效，会再探测一次并 ``save_job``，把 ``resume_job`` 刚写的 stage 记录冲掉。
        """

        import xvt.workflow

        job_file = self._translated()
        job = load_job(job_file)
        media_json = valid_artifact_path(job, "media_info")
        assert media_json is not None
        drifted = json.loads(media_json.read_text(encoding="utf-8"))
        drifted["format_name"] = f"{drifted['format_name']}-older-ffprobe"
        media_json.write_text(json.dumps(drifted), encoding="utf-8")
        for artifact in job.artifacts:
            if artifact.kind == "media_info":
                artifact.checksum = xvt.recovery.file_checksum(media_json)
        save_job(job)
        self._drop(job_file, "media_info", "source_srt")

        real_probe = common.probe_media
        real_resume = xvt.workflow.resume_job
        after_resume: dict[str, Any] = {}

        def resume_and_capture(*args: Any, **kwargs: Any) -> Any:
            result = real_resume(*args, **kwargs)
            after_resume.update(json.loads(job_file.read_text(encoding="utf-8")))
            return result

        with (
            patch("xvt.pipeline.common.probe_media", side_effect=real_probe) as probe,
            patch("xvt.workflow.resume_job", side_effect=resume_and_capture),
        ):
            code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 0, text)
        probe.assert_called_once()
        final = json.loads(job_file.read_text(encoding="utf-8"))
        self.assertEqual(final["stages"]["subtitle_qa"], after_resume["stages"]["subtitle_qa"])
        self._assert_restored_and_complete(job_file)

    def test_polished_apply_continue_restores(self) -> None:
        """E1：等整轮翻译与润色时丢了 media.json，``apply … --continue`` 能推进到语义校对。"""

        job_file = self._polished_translation_wait()
        self._drop(job_file, "media_info")
        code, text = _cli(
            "apply", str(job_file), str(self._translation_response(job_file)), "--continue"
        )
        self.assertEqual(code, 0, text)
        self.assertIsNotNone(valid_artifact_path(load_job(job_file), "media_info"))
        self.assertEqual(
            build_recovery_plan(job_file).advance_steps, ("await_agent_semantic_review",)
        )

    def test_semantic_review_acknowledgment_completes(self) -> None:
        """E2：语义校对等人工修订时丢了 media.json，照备选确认能完成。"""

        job_file = self._semantic_wait_job()
        self._drop(job_file, "media_info")
        code, text = _cli("continue", str(job_file), "--acknowledge-translation-review")
        self.assertEqual(code, 0, text)
        self._assert_restored_and_complete(job_file)


class FifthGateTest(_Fixtures):
    """方案测试 3：``continue_entry_check`` 的第五道。"""

    def test_unrestorable_render_leg_is_rejected(self) -> None:
        for case, expected in (("legacy", _LEGACY), ("missing", _MISSING), ("remote", _REMOTE)):
            with self.subTest(case):
                if case == "remote":
                    job_file = self._remote(
                        "--translation-subtitles",
                        str(self.translated),
                        "--target-language",
                        "zh-CN",
                    )
                else:
                    job_file = self._translated()
                if case == "legacy":
                    self._make_legacy(job_file)
                self._drop(job_file, "media_info", "translated_subtitle_qa")
                moved = self._move_source_away() if case == "missing" else None
                self._assert_rejected(job_file, expected)
                if moved is not None:
                    moved.rename(self.media)

    def test_unrestorable_waiting_job_is_rejected(self) -> None:
        """等待态补不回：回填必然在译文 QA 处失败，status 改判 manual_fix，continue 拒绝。"""

        job_file = self._agent_wait()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info")
        self.assertEqual(
            build_recovery_plan(job_file).current_stage, StageName.TRANSLATE.value, "前提"
        )
        self._assert_rejected(job_file, _LEGACY)

    def test_only_burn_left_is_not_rejected(self) -> None:
        """只剩 burn：烧录腿直接探测媒体，不需要 media_info。"""

        job_file = self._run_burned()
        self._make_legacy(job_file)
        burned = valid_artifact_path(load_job(job_file), "burned_video")
        assert burned is not None
        burned.unlink()
        self._drop(job_file, "media_info")
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.advance_steps, ("burn",))
        self.assertNotEqual(plan.category, "manual_fix")
        self.assertIsNone(media_info_render_blocker(load_job(job_file), None))
        code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 0, text)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")

    def test_interrupted_remote_download_is_not_rejected(self) -> None:
        """B1：远程 Job 下载中断（cues 无效、media_info 未登记），continue 仍去重新获取。"""

        with tempfile.TemporaryDirectory() as directory:
            job = create_job(
                "https://youtu.be/abc",
                directory,
                {"workflow": {"target_language": "zh-CN", "burn": False, "provider": "agent"}},
            )
            job.stages[StageName.INSPECT].status = StageStatus.FAILED
            save_job(job)
            job_file = get_job_file(job)
            plan = build_recovery_plan(job_file)
            self.assertEqual(plan.category, "retryable")
            self.assertEqual(plan.primary_command, self._job_command("continue", job_file))

            with patch(
                "xvt.workflow.resume_remote_transcription",
                side_effect=UserInputError("stop after the remote leg"),
            ) as remote:
                with self.assertRaisesRegex(UserInputError, "stop after the remote leg"):
                    continue_workflow(job_file)
            remote.assert_called_once()

    def test_acknowledge_is_rejected_before_the_record_is_written(self) -> None:
        job_file = self._semantic_wait_job()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info")
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn(_LEGACY, plan.reason)
        before = _job_snapshot(job_file)
        code, text = _cli("continue", str(job_file), "--acknowledge-translation-review")
        self.assertEqual(code, 2, text)
        self.assertIn(plan.reason, text)
        self.assertEqual(_job_snapshot(job_file), before)


class RenderLegTest(_Fixtures):
    """方案测试 4：渲染腿先取上下文。"""

    def test_context_failure_does_not_record_a_qa_failure(self) -> None:
        job_file = self._translated()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info", "bilingual_ass")
        before = _job_snapshot(job_file)
        with self.assertRaises(UserInputError) as raised:
            complete_translated_outputs(job_file)
        self.assertIn(_LEGACY, str(raised.exception))
        self.assertIs(
            load_job(job_file).stages[StageName.SUBTITLE_QA].status, StageStatus.SUCCEEDED
        )
        self.assertEqual(_job_snapshot(job_file), before)

    def test_putting_media_info_back_lets_continue_complete(self) -> None:
        """A'：原子命令失败后放回 media.json，``continue`` 能完成（原来退出码 4）。"""

        job_file = self._translated()
        self._make_legacy(job_file)
        media_json = valid_artifact_path(load_job(job_file), "media_info")
        assert media_json is not None
        original = media_json.read_bytes()
        self._drop(job_file, "media_info")
        code, text = _cli(
            "import-translation", str(job_file), str(self.translated), "--target-language", "zh-CN"
        )
        self.assertEqual(code, 2, text)
        self.assertIn(_LEGACY, text)
        self.assertIsNot(
            load_job(job_file).stages[StageName.SUBTITLE_QA].status, StageStatus.FAILED
        )
        media_json.write_bytes(original)
        code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 0, text)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")


class SourceMediaErrorTest(_Fixtures):
    """方案测试 5：``translation_source_media`` 的报错与出口。"""

    def _error(self, job_file: Path) -> str:
        job = load_job(job_file)
        with self.assertRaises(UserInputError) as raised:
            translation_source_media(job, get_workflow_config(job))
        return str(raised.exception)

    def test_message_variants(self) -> None:
        job_file = self._translated()
        self._drop(job_file, "media_info")
        message = self._error(job_file)
        quoted = shlex.quote(str(get_job_file(load_job(job_file))))
        self.assertIn(f"xvt resume {quoted}", message)
        self.assertIn(f"xvt status {quoted}", message)
        self.assertNotIn("重试", message)

        self._make_legacy(job_file)
        self.assertEqual(self._error(job_file), media_info_restore_blocker(load_job(job_file)))

        job_file = self._translated()
        self._drop(job_file, "media_info", "source_cues")
        self.assertEqual(self._error(job_file), _OLD_QA_ERROR)

    def test_failed_apply_then_resume_and_status_reach_complete(self) -> None:
        """第二轮 H-1：B 态 ``apply`` 失败（已先写盘），照报错跑 resume、再照 status 走到完成。"""

        job_file = self._agent_wait()
        response = self._translation_response(job_file)
        self._drop(job_file, "media_info")
        code, text = _cli("apply", str(job_file), str(response))
        self.assertEqual(code, 2, text)
        self.assertIn("先运行 xvt resume", text)
        self.assertIsNot(
            load_job(job_file).stages[StageName.SUBTITLE_QA].status, StageStatus.FAILED
        )
        code, text = _cli("resume", str(job_file))
        self.assertEqual(code, 0, text)
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.prerequisite_commands, ())
        self.assertEqual(plan.primary_command, self._job_command("continue", job_file))
        code, text = self._run_command(plan.primary_command or "")
        self.assertEqual(code, 0, text)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")

    def test_following_status_from_the_start_reaches_complete(self) -> None:
        """H3：B 态可补回时前置首位是 resume，apply 排在它后面；照做能走到完成。"""

        job_file = self._agent_wait()
        waiting = build_recovery_plan(job_file)
        response = self._translation_response(job_file)
        self._drop(job_file, "media_info")
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "awaiting_input")
        self.assertEqual(
            plan.prerequisite_commands,
            (self._job_command("resume", job_file), *waiting.prerequisite_commands),
        )
        self.assertIn(_RESTORE_NOTE, plan.reason)
        for command in plan.prerequisite_commands:
            code, text = self._run_command(command, RESPONSE=str(response))
            self.assertEqual(code, 0, text)
        code, text = self._run_command(plan.primary_command or "")
        self.assertEqual(code, 0, text)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")

    def test_zero_write_commands_succeed_after_resume(self) -> None:
        with self.subTest("apply --check"):
            job_file = self._semantic_wait_job()
            review = translation_review_input_path(load_job(job_file))
            assert review is not None
            payload = json.loads(review.read_text(encoding="utf-8"))
            payload["items"][0]["text"] = "您好。"
            edited = self._write("translation-review.json", payload)
            self._drop(job_file, "media_info")
            before = _job_snapshot(job_file)
            code, text = _cli("apply", str(job_file), str(edited), "--check")
            self.assertEqual(code, 2, text)
            self.assertIn("先运行 xvt resume", text)
            self.assertEqual(_job_snapshot(job_file), before)
            code, text = _cli("resume", str(job_file))
            self.assertEqual(code, 0, text)
            code, text = _cli("apply", str(job_file), str(edited), "--check")
            self.assertEqual(code, 0, text)

        with self.subTest("set-max-resolution"):
            job_file = self._run_burned()
            self._drop(job_file, "media_info")
            before = _job_snapshot(job_file)
            code, text = _cli("set-max-resolution", str(job_file), "144")
            self.assertEqual(code, 2, text)
            self.assertIn(_SIZE_PREFIX, text)
            self.assertIn("先运行 xvt resume", text)
            self.assertEqual(_job_snapshot(job_file), before)
            code, text = _cli("resume", str(job_file))
            self.assertEqual(code, 0, text)
            code, text = _cli("set-max-resolution", str(job_file), "144")
            self.assertEqual(code, 0, text)

    def test_resegment_names_resume_when_restorable(self) -> None:
        """审查 L6：直读 media_info 的 ``resegment-translation`` 用同一份文案，零写盘。"""

        job_file = self._agent_wait()
        code, text = _cli(
            "apply", str(job_file), str(self._translation_response(job_file)), "--continue"
        )
        self.assertEqual(code, 0, text)
        self._drop(job_file, "media_info")
        before = _job_snapshot(job_file)
        code, text = _cli("resegment-translation", str(job_file))
        self.assertEqual(code, 2, text)
        quoted = shlex.quote(str(get_job_file(load_job(job_file))))
        self.assertIn(f"先运行 xvt resume {quoted}", text)
        self.assertIn(f"xvt status {quoted}", text)
        self.assertEqual(_job_snapshot(job_file), before)

        self._make_legacy(job_file)
        before = _job_snapshot(job_file)
        code, text = _cli("resegment-translation", str(job_file))
        self.assertEqual(code, 2, text)
        self.assertIn(f"任务失败：{media_info_restore_blocker(load_job(job_file))}", text)
        self.assertEqual(_job_snapshot(job_file), before)

    def test_set_max_resolution_keeps_the_prefix_when_unrestorable(self) -> None:
        job_file = self._run_burned()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info")
        code, text = _cli("set-max-resolution", str(job_file), "144")
        self.assertEqual(code, 2, text)
        self.assertIn(f"{_SIZE_PREFIX}{media_info_restore_blocker(load_job(job_file))}", text)


class StatusWrapperTest(_Fixtures):
    """方案测试 6：``status`` 的 media_info 外层包装。"""

    def _with_base(self, job_file: Path, base: RecoveryPlan) -> RecoveryPlan:
        with patch("xvt.recovery._build_recovery_plan", return_value=base):
            return build_recovery_plan(job_file)

    def _manual_fix_base(self, job_file: Path) -> RecoveryPlan:
        resolved = job_file.resolve()
        return RecoveryPlan(
            category="manual_fix",
            reason="导入套不回。",
            job_file=str(resolved),
            current_stage=None,
            completed_stages=(),
            reusable_artifacts=(),
            primary_command=f"xvt import-translation {resolved} /tmp/t.srt --target-language zh",
            prerequisite_commands=(f"xvt translate {resolved} --target-language zh",),
            alternative_commands=(
                f"xvt drop-imported-translation {resolved}",
                f"xvt translate {resolved} --target-language zh",
            ),
            input_paths=("/tmp/t.srt",),
            advance_steps=("import_translation",),
        )

    def test_manual_fix_base_keeps_its_category(self) -> None:
        """第二轮 M-2：补不回时追加 blocker、滤掉会读的命令；可补回时前置首位插 resume。"""

        job_file = self._translated()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info")
        base = self._manual_fix_base(job_file)
        plan = self._with_base(job_file, base)
        blocker = media_info_restore_blocker(load_job(job_file))
        self.assertEqual(plan.category, "manual_fix")
        self.assertEqual(plan.reason, f"{base.reason}{blocker}")
        self.assertIsNone(plan.primary_command)
        self.assertEqual(plan.prerequisite_commands, ())
        self.assertEqual(plan.alternative_commands, (base.alternative_commands[0],))
        self.assertEqual(plan.input_paths, base.input_paths)
        self.assertEqual(plan.advance_steps, base.advance_steps)

        job_file = self._translated()
        self._drop(job_file, "media_info")
        base = self._manual_fix_base(job_file)
        plan = self._with_base(job_file, base)
        self.assertEqual(plan.category, "manual_fix")
        self.assertEqual(plan.primary_command, base.primary_command)
        self.assertEqual(
            plan.prerequisite_commands,
            (self._job_command("resume", job_file), *base.prerequisite_commands),
        )
        self.assertEqual(plan.alternative_commands, base.alternative_commands)

    def test_resume_is_inserted_only_for_non_continue_readers(self) -> None:
        """L-2 / H3：只有 continue 时不插；备选里有会读的命令也算（不只看 primary）。"""

        job_file = self._translated()
        self._drop(job_file, "media_info")
        resolved = job_file.resolve()
        for alternatives, inserted in (
            ((f"xvt continue {resolved} --acknowledge-translation-review",), False),
            ((f"xvt relink-burned-output {resolved} EXISTING_VIDEO",), False),
            ((f"xvt apply-translation {resolved} RESPONSE --target-language zh",), True),
            ((f"xvt apply {resolved} review.json --continue",), True),
        ):
            with self.subTest(alternatives=alternatives):
                base = RecoveryPlan(
                    category="awaiting_input",
                    reason="base。",
                    job_file=str(resolved),
                    current_stage=None,
                    completed_stages=(),
                    reusable_artifacts=(),
                    primary_command=f"xvt continue {resolved}",
                    alternative_commands=alternatives,
                )
                plan = self._with_base(job_file, base)
                if inserted:
                    self.assertEqual(
                        plan.prerequisite_commands, (self._job_command("resume", job_file),)
                    )
                    self.assertEqual(plan.alternative_commands, base.alternative_commands)
                    self.assertEqual(plan.primary_command, base.primary_command)
                else:
                    self.assertEqual(plan, base)
                # 规则只改写 retryable / awaiting_input / complete / manual_fix 四类 base。
                unrecoverable = replace(base, category="unrecoverable")
                self.assertEqual(self._with_base(job_file, unrecoverable), unrecoverable)

    def test_completed_job(self) -> None:
        job_file = self._translated()
        self._drop(job_file, "media_info")
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "complete")
        self.assertEqual(plan.primary_command, self._job_command("resume", job_file))
        self.assertIn(_RESTORE_NOTE, plan.reason)
        code, text = self._run_command(plan.primary_command or "")
        self.assertEqual(code, 0, text)
        self.assertEqual(
            build_recovery_plan(job_file).primary_command, self._job_command("verify", job_file)
        )

        job_file = self._translated()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info")
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "complete")
        self.assertEqual(plan.primary_command, self._job_command("verify", job_file))
        self.assertIn(_UNRESTORABLE_NOTE, plan.reason)

    def test_atomic_job(self) -> None:
        """M3：原子 Job 补不回而 primary 会读时改判 manual_fix；可补回时插 resume。"""

        job_file = self._translated()
        job = load_job(job_file)
        del job.config["workflow"]
        save_job(job)
        self._drop(job_file, "translated_subtitle_qa", "media_info")
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "retryable")
        self.assertIn("import-translation", plan.primary_command or "")
        self.assertEqual(plan.prerequisite_commands, (self._job_command("resume", job_file),))

        self._make_legacy(job_file)
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertEqual(plan.reason, media_info_restore_blocker(load_job(job_file)))
        for field in _CLEARED_FIELDS:
            self.assertFalse(getattr(plan, field), field)

    def _base(self, job_file: Path) -> RecoveryPlan:
        with xvt.recovery.readonly_checksum_scope():
            return xvt.recovery._build_recovery_plan(load_job(job_file))

    def test_e16_base_is_kept_and_continue_reports_e16_first(self) -> None:
        """审查 L1：远程 Job、RENDER 带 E16 标记、cues 有效、media_info 失效。

        新包装在 E16 命中时原样返回，``continue`` 先报 E16（退出码 3），不改报 media.json。
        等待态的 base 推荐 ``continue``，由最外层的 E16 包装整体改判为 E16 的 manual_fix
        （``docs/E16_STATUS_LEFTOVERS_PLAN.md`` 第 1 节）；本包装让路的意图不变。
        """

        job_file = self._remote("--target-language", "zh-CN", "--provider", "agent")
        job = load_job(job_file)
        job.stages[StageName.RENDER].status = StageStatus.FAILED
        job.stages[StageName.RENDER].error = f"{SOURCE_AUDIO_MISSING_MARKER} 测试用的 E16 诊断"
        save_job(job)
        self._drop(job_file, "media_info")
        self.assertIsNotNone(valid_artifact_path(load_job(job_file), "source_cues"))
        self.assertIn(_REMOTE, media_info_restore_blocker(load_job(job_file)) or "")

        for case in ("waiting", "e16 manual_fix"):
            with self.subTest(case=case):
                if case == "e16 manual_fix":
                    # 批次 manifest 失效，计划落到 translate：base 本身就是 E16 的 manual_fix。
                    self._drop(job_file, "translation_batches")
                base = self._base(job_file)
                with xvt.recovery.readonly_checksum_scope():
                    job = load_job(job_file)
                    self.assertEqual(xvt.recovery._with_media_info_check(job, base), base)
                plan = build_recovery_plan(job_file)
                if case == "e16 manual_fix":
                    self.assertEqual(base.category, "manual_fix")
                    self.assertIn("没有音轨", base.reason)
                    self.assertEqual(plan, base)
                else:
                    self.assertEqual(base.primary_command, self._job_command("continue", job_file))
                    self.assertEqual(plan.category, "manual_fix")
                    self.assertIn("没有音轨", plan.reason)
                    self.assertNotIn(_REMOTE, plan.reason)
                    self.assertIsNone(plan.primary_command)
                    self.assertEqual(plan.prerequisite_commands, ())
                    self.assertEqual(plan.alternative_commands, ())
                    self.assertEqual(plan.advance_steps, base.advance_steps)
                before = _job_snapshot(job_file)
                code, text = _cli("continue", str(job_file))
                self.assertEqual(code, 3, text)
                self.assertIn(SOURCE_AUDIO_MISSING_MARKER, text)
                self.assertNotIn(_REMOTE, text)
                self.assertEqual(_job_snapshot(job_file), before)

    def test_burn_media_legacy_job_is_not_rewritten(self) -> None:
        """审查 L2：设了 burn_media 的旧 Job 译文侧不需要 media_info，status 原样返回。"""

        job_file = self._run_burned("--burn-media", str(self.longer))
        self._make_legacy(job_file)
        self._drop(job_file, "media_info")
        base = self._base(job_file)
        self.assertEqual(base.category, "complete")
        self.assertEqual(build_recovery_plan(job_file), base)

        self._drop(job_file, "bilingual_ass")
        base = self._base(job_file)
        self.assertEqual(base.category, "retryable")
        self.assertEqual(base.primary_command, self._job_command("continue", job_file))
        self.assertEqual(build_recovery_plan(job_file), base)
        code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 0, text)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")

    def test_status_is_read_only(self) -> None:
        for case in ("restorable", "legacy", "waiting"):
            with self.subTest(case=case):
                job_file = self._agent_wait() if case == "waiting" else self._translated()
                if case != "restorable":
                    self._make_legacy(job_file)
                self._drop(job_file, "media_info")
                before = _job_snapshot(job_file)
                with patch(
                    "xvt.pipeline.common.probe_media",
                    side_effect=AssertionError("status must not probe"),
                ):
                    build_recovery_plan(job_file)
                    code, text = _cli("status", str(job_file))
                self.assertEqual(code, 0, text)
                self.assertEqual(_job_snapshot(job_file), before)


class BatchTest(_Fixtures):
    """方案测试 7：批处理条目终态。"""

    _TRANSCRIPT = Transcript("en", "mlx", (Word("Hello.", 200, 1500, 0.9),))

    def _batch(self) -> tuple[Path, Path]:
        self._outputs += 1
        inputs = self.root / f"inputs{self._outputs}"
        inputs.mkdir()
        shutil.copy2(self.media, inputs / "clip.mp4")
        output = self.root / f"batch-out{self._outputs}"
        with patch(
            "xvt.pipeline.transcription.local.transcribe_audio", return_value=self._TRANSCRIPT
        ):
            result = run_batch(
                inputs,
                WorkflowOptions(
                    input="",
                    output=output,
                    language="en",
                    target_language="zh-CN",
                    provider="agent",
                ),
            )
        item = self._item(result.batch_file)
        self.assertEqual(item["status"], "awaiting_input")
        return result.batch_file, Path(item["job_file"])

    def _completed_batch(self) -> tuple[Path, Path]:
        batch_file, job_file = self._batch()
        code, text = _cli(
            "apply", str(job_file), str(self._translation_response(job_file)), "--continue"
        )
        self.assertEqual(code, 0, text)
        self._continue(batch_file)
        self.assertEqual(self._item(batch_file)["status"], "completed")
        return batch_file, job_file

    def _item(self, batch_file: Path) -> dict[str, Any]:
        (item,) = json.loads(batch_file.read_text(encoding="utf-8"))["items"]
        return item

    def _continue(self, batch_file: Path) -> None:
        with patch(
            "xvt.pipeline.transcription.local.transcribe_audio",
            side_effect=AssertionError("ASR must not run"),
        ):
            continue_batch(batch_file)

    def test_completed_item_that_only_lost_media_info_is_reused(self) -> None:
        batch_file, job_file = self._completed_batch()
        self._drop(job_file, "media_info")
        with patch("xvt.batch.continue_workflow", side_effect=AssertionError("must reuse")):
            self._continue(batch_file)
        item = self._item(batch_file)
        self.assertEqual(item["status"], "completed")
        self.assertEqual(item["verification"]["invalid_artifacts"], ["media_info"])
        self.assertIn(_RESTORE_NOTE, item["recovery_plan"]["reason"])

    def test_restorable_render_item_is_completed(self) -> None:
        batch_file, job_file = self._completed_batch()
        batch = json.loads(batch_file.read_text(encoding="utf-8"))
        batch["items"][0]["status"] = "pending"
        batch_file.write_text(json.dumps(batch), encoding="utf-8")
        self._drop(job_file, "media_info", "bilingual_ass")
        self._continue(batch_file)
        item = self._item(batch_file)
        self.assertEqual(item["status"], "completed")
        self.assertIsNotNone(valid_artifact_path(load_job(job_file), "media_info"))

    def test_unrestorable_items_fail_with_a_consistent_plan(self) -> None:
        for case in ("render", "waiting"):
            with self.subTest(case=case):
                if case == "render":
                    batch_file, job_file = self._completed_batch()
                    batch = json.loads(batch_file.read_text(encoding="utf-8"))
                    batch["items"][0]["status"] = "pending"
                    batch_file.write_text(json.dumps(batch), encoding="utf-8")
                    self._drop(job_file, "bilingual_ass")
                else:
                    batch_file, job_file = self._batch()
                self._make_legacy(job_file)
                self._drop(job_file, "media_info")
                with patch(
                    "xvt.batch.continue_workflow", side_effect=AssertionError("must not continue")
                ):
                    self._continue(batch_file)
                item = self._item(batch_file)
                self.assertEqual(item["status"], "failed")
                self.assertEqual(item["recovery_plan"]["category"], "manual_fix")
                self.assertIn(_LEGACY, item["recovery_plan"]["reason"])
                self.assertIsNone(item["recovery_plan"]["primary_command"])
