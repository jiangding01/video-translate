"""E12 PR-b：持久化的成品画幅上限、烧录指纹与 `set-max-resolution`。

本文件的 Job 一律照真实运行落盘（AGENTS「完成标准」）：`run_workflow` /
`continue_workflow` / CLI `main` 真跑，产物真的写盘、artifact 真的登记、stage 真的推进、
v2 proof 真的由工作流签发。打桩只替掉 ffprobe（`probe_media`）、FFmpeg
（`burn_subtitles`）与 libass 行宽测量（`measure_bilingual_line_widths`）。

新符号（`set_max_resolution`、`translation_source_media`）一律在用例内 import：指纹兼容
那组用例要能在**旧代码**上跑出 `AssertionError`（红先），模块级 import 新符号会让整个
文件在旧代码上 ImportError，什么都验不到。
"""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import pysubs2

from xvt.cli import main
from xvt.download import download_remote_media, inspect_remote
from xvt.errors import UserInputError
from xvt.job_store import create_job, load_job, save_job
from xvt.media import MediaInfo
from xvt.models import Artifact, Cue, StageName, StageStatus
from xvt.pipeline.common import load_cues, write_json
from xvt.process import CommandResult
from xvt.qa import check_subtitles
from xvt.recovery import build_recovery_plan, file_checksum, valid_artifact_path
from xvt.render import AssStyleOptions, default_target_size
from xvt.workflow import (
    WorkflowOptions,
    _burn_fingerprint,
    continue_workflow,
    plan_advance_steps,
    run_workflow,
)
from xvt.workflow_config import WorkflowConfig, require_workflow_config, set_workflow_config

_SOURCE_SRT = "1\n00:00:00,200 --> 00:00:01,500\nHello world.\n"
_TRANSLATED_SRT = "1\n00:00:00,200 --> 00:00:01,500\n你好，世界。\n"


def _legacy_fingerprint(payload: dict) -> str:
    """PR-b 之前 `_burn_fingerprint_for_media_identity` 的写法，逐字照抄。"""

    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class BurnFingerprintCompatibilityTest(unittest.TestCase):
    """烧录指纹载荷的 `max_resolution` 键只在不为 None 时加入。"""

    def _job_and_payload(self, root: Path):
        media = root / "input.mp4"
        media.write_bytes(b"video")
        job = create_job(str(media), root)
        artifacts = root / "jobs" / job.id / "artifacts"
        artifacts.mkdir(parents=True)
        cues = artifacts / "translated-cues.json"
        cues.write_text(
            json.dumps([asdict(Cue(1, 0, 1000, "Hello", target_text="你好"))]),
            encoding="utf-8",
        )
        job.artifacts.append(Artifact("translated_cues", str(cues), file_checksum(cues)))
        stat = media.stat()
        legacy_payload = {
            "translated_cues_checksum": file_checksum(cues),
            "media": {
                "path": str(media.resolve()),
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
            },
            "hardware_encoding": True,
            "target_font": None,
            "source_font": None,
        }
        return job, legacy_payload

    def test_uncapped_job_keeps_the_legacy_fingerprint_byte_for_byte(self) -> None:
        """不设上限（含全部存量 Job）：指纹与旧载荷逐字节相同，不触发重烧，relink 照常。"""

        with tempfile.TemporaryDirectory() as directory:
            job, legacy_payload = self._job_and_payload(Path(directory))
            for raw in (
                {"target_language": "zh-CN", "burn": True},
                {"target_language": "zh-CN", "burn": True, "max_resolution": None},
            ):
                with self.subTest(raw=raw):
                    config = WorkflowConfig.from_dict(raw)
                    self.assertEqual(
                        _burn_fingerprint(job, config), _legacy_fingerprint(legacy_payload)
                    )

    def test_a_cap_changes_the_fingerprint_and_is_bound_into_the_payload(self) -> None:
        """设置或改变上限必须让指纹变化，否则 `continue` 不会按新目标重烧。

        配置经 `from_dict` 构造：旧代码不认识这个字段，会把它收进 extras，于是指纹
        不变、本条以 `AssertionError` 失败，而不是因为构造参数不存在而 `TypeError`。
        """

        with tempfile.TemporaryDirectory() as directory:
            job, legacy_payload = self._job_and_payload(Path(directory))
            fingerprints = {}
            for cap in (720, 1080):
                config = WorkflowConfig.from_dict(
                    {"target_language": "zh-CN", "burn": True, "max_resolution": cap}
                )
                fingerprints[cap] = _burn_fingerprint(job, config)
                with self.subTest(cap=cap):
                    self.assertNotEqual(fingerprints[cap], _legacy_fingerprint(legacy_payload))
                    self.assertEqual(
                        fingerprints[cap],
                        _legacy_fingerprint({**legacy_payload, "max_resolution": cap}),
                    )
            self.assertNotEqual(fingerprints[720], fingerprints[1080])


def _media_info(path: Path, width: int, height: int) -> MediaInfo:
    return MediaInfo(str(path), 2000, 5, "mp4", width, height, 30.0, "h264", "aac", True, True)


class _StubbedMedia:
    """只替掉 ffprobe、FFmpeg 与 libass 测量的共享桩；其余一律走真实实现。

    - ffprobe：源媒体返回给定画幅；烧录成品返回最近一次烧录收到的 `output_dimensions`
      （没缩放时等于源画幅），所以媒体 QA 真的在比对「期望画幅」。
    - FFmpeg：按真实约定写出成品文件，内容随输出画幅不同（checksum 随之不同）。
    - 测量：`review_heights` 里的画幅高度给出超宽的目标行（review 级），其余正常。
    """

    def __init__(self, source: Path, size: tuple[int, int], review_heights=()) -> None:
        self.source = source.resolve()
        self.size = size
        self.review_heights = set(review_heights)
        self.burns: list[dict] = []
        self.measured_sizes: list[tuple[int, int]] = []

    def probe(self, path, *_args, **_kwargs) -> MediaInfo:
        path = Path(path)
        if path.resolve() == self.source:
            return _media_info(path, *self.size)
        dimensions = self.burns[-1]["output_dimensions"] if self.burns else None
        return _media_info(path, *(dimensions or self.size))

    def burn(self, _media, subtitles, output, **kwargs) -> Path:
        self.burns.append(
            {
                "output_dimensions": kwargs.get("output_dimensions"),
                "video_bitrate": kwargs.get("video_bitrate"),
                "ass": Path(subtitles).read_text(encoding="utf-8"),
            }
        )
        Path(output).write_bytes(f"burned {kwargs.get('output_dimensions')}".encode())
        return Path(output)

    def measure(self, cues, *, video_width, video_height, options=None):
        self.measured_sizes.append((video_width, video_height))
        target = 600 if video_height in self.review_heights else 40
        widths = {}
        for cue in cues:
            widths[(cue.id, "target")] = (target, 492)
            widths[(cue.id, "source")] = (27, 492)
        return widths

    def __enter__(self) -> _StubbedMedia:
        self._stack = ExitStack()
        for target in (
            "xvt.pipeline.transcription.local.probe_media",
            "xvt.pipeline.common.probe_media",
            "xvt.pipeline.burnin.probe_media",
        ):
            self._stack.enter_context(patch(target, side_effect=self.probe))
        self._stack.enter_context(
            patch("xvt.pipeline.burnin.burn_subtitles", side_effect=self.burn)
        )
        self._stack.enter_context(
            patch("xvt.qa.measure_bilingual_line_widths", side_effect=self.measure)
        )
        return self

    def __exit__(self, *exc_info) -> None:
        self._stack.close()


def _inputs(root: Path) -> tuple[Path, Path, Path]:
    media = root / "input.mp4"
    media.write_bytes(b"video")
    source = root / "source.srt"
    source.write_text(_SOURCE_SRT, encoding="utf-8")
    translated = root / "translated.srt"
    translated.write_text(_TRANSLATED_SRT, encoding="utf-8")
    return media, source, translated


def _run(root: Path, *, max_resolution: int | None = None, burn: bool = True):
    media, source, translated = _inputs(root)
    return run_workflow(
        WorkflowOptions(
            input=str(media),
            output=root / "work",
            subtitles=source,
            translation_subtitles=translated,
            target_language="zh-CN",
            burn=burn,
            hardware_encoding=not burn,
            max_resolution=max_resolution,
        )
    )


def _artifact(job_file: Path, kind: str) -> Path:
    path = valid_artifact_path(load_job(job_file), kind)
    assert path is not None, kind
    return path


def _layout_size(job_file: Path) -> tuple[int, int]:
    report = json.loads(_artifact(job_file, "translated_subtitle_qa").read_text(encoding="utf-8"))
    return report["layout"]["video_width"], report["layout"]["video_height"]


def _cli(*argv: str) -> tuple[int, str]:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = main(list(argv))
    return code, buffer.getvalue()


class SetMaxResolutionWorkflowTest(unittest.TestCase):
    """`set-max-resolution` → `status` 排出 burn → `continue` 重烧重测 → review 确认后完成。"""

    def test_cap_then_continue_reburns_at_the_effective_size_through_review(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stub = _StubbedMedia(root / "input.mp4", (1920, 1080), review_heights={720})
            with stub:
                result = _run(root)
                self.assertEqual(result.status, "completed")
                job_file = result.job_file
                self.assertEqual(stub.burns[-1]["output_dimensions"], None)
                self.assertEqual(_layout_size(job_file), (1920, 1080))
                proof_before = file_checksum(_artifact(job_file, "burn_fingerprint"))

                # 成品画幅不变的两种上限：不写入，job.json 一个字节都不动，status 不排 burn。
                before = job_file.read_bytes()
                for value in ("1080", "1440"):
                    with self.subTest(noop=value):
                        code, output = _cli("set-max-resolution", str(job_file), value)
                        self.assertEqual(code, 0)
                        self.assertIn("成品画幅不变（1920×1080），未写入", output)
                        self.assertEqual(job_file.read_bytes(), before)
                        self.assertEqual(build_recovery_plan(job_file).category, "complete")

                # 真正改变成品画幅：只写 config.workflow.max_resolution，不碰 artifact 与 stage。
                job_before = load_job(job_file)
                code, output = _cli("set-max-resolution", str(job_file), "720")
                self.assertEqual(code, 0)
                self.assertIn("720", output)
                self.assertIn("1280×720", output)
                self.assertIn("xvt continue", output)
                job_after = load_job(job_file)
                self.assertEqual(require_workflow_config(job_after).max_resolution, 720)
                self.assertEqual(job_after.artifacts, job_before.artifacts)
                self.assertEqual(
                    {name: record.status for name, record in job_after.stages.items()},
                    {name: record.status for name, record in job_before.stages.items()},
                )
                plan = build_recovery_plan(job_file)
                self.assertIn("burn", plan.advance_steps)

                # continue：烧录腿按 1280x720 重测，出现 review 级问题，停在等待、不烧。
                burns_before = len(stub.burns)
                waiting = continue_workflow(job_file)
                self.assertEqual(waiting.status, "awaiting_input")
                self.assertEqual(len(stub.burns), burns_before)
                self.assertIn((1280, 720), stub.measured_sizes)
                self.assertEqual(_layout_size(job_file), (1280, 720))
                waiting_job = load_job(job_file)
                self.assertIs(
                    waiting_job.stages[StageName.SUBTITLE_QA].status, StageStatus.AWAITING_INPUT
                )
                # 导航给出的就是确认出口（既有口径：字幕 QA needs_review 归 manual_fix）。
                review_plan = build_recovery_plan(job_file)
                self.assertEqual(review_plan.category, "manual_fix")
                self.assertTrue(
                    (review_plan.primary_command or "").endswith("--acknowledge-subtitle-review")
                )

                # 确认出口：`continue --acknowledge-subtitle-review` 之后按成品画幅烧完。
                code, _output = _cli("continue", str(job_file), "--acknowledge-subtitle-review")
                self.assertEqual(code, 0)
                self.assertEqual(stub.burns[-1]["output_dimensions"], (1280, 720))
                self.assertEqual(stub.burns[-1]["video_bitrate"], "3M")
                ass = pysubs2.load(str(_artifact(job_file, "bilingual_ass")))
                self.assertEqual(ass.styles["Target"].fontsize, default_target_size(720))
                self.assertEqual(_layout_size(job_file), (1280, 720))
                done = load_job(job_file)
                self.assertEqual(plan_advance_steps(done, require_workflow_config(done)), ())
                self.assertEqual(build_recovery_plan(job_file).category, "complete")
                media_qa = json.loads(_artifact(job_file, "media_qa").read_text(encoding="utf-8"))
                self.assertEqual(media_qa["status"], "pass")
                self.assertNotEqual(
                    file_checksum(_artifact(job_file, "burn_fingerprint")), proof_before
                )

                # 清除上限：重新排出 burn，按源画幅重烧（1080 档测量正常，无需确认）。
                code, output = _cli("set-max-resolution", str(job_file), "none")
                self.assertEqual(code, 0)
                self.assertIn("1920×1080", output)
                self.assertIsNone(require_workflow_config(load_job(job_file)).max_resolution)
                self.assertNotIn("max_resolution", load_job(job_file).config["workflow"])
                self.assertIn("burn", build_recovery_plan(job_file).advance_steps)
                self.assertEqual(continue_workflow(job_file).status, "completed")
                self.assertIsNone(stub.burns[-1]["output_dimensions"])
                self.assertEqual(_layout_size(job_file), (1920, 1080))
                self.assertEqual(build_recovery_plan(job_file).category, "complete")

    def test_cap_that_does_not_shrink_the_source_is_a_no_op(self) -> None:
        """720p 源设 1080：成品画幅不变，不写入（否则指纹变化会触发白白的完整重烧）。"""

        from xvt.workflow import set_max_resolution

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with _StubbedMedia(root / "input.mp4", (1280, 720)):
                job_file = _run(root).job_file
                before = job_file.read_bytes()
                change = set_max_resolution(job_file, 1080)
                self.assertFalse(change.written)
                self.assertEqual(change.output_dimensions, (1280, 720))
                self.assertEqual(job_file.read_bytes(), before)
                job = load_job(job_file)
                self.assertEqual(plan_advance_steps(job, require_workflow_config(job)), ())

    def test_noop_clear_reports_the_cap_that_stays_persisted(self) -> None:
        """720p 源先 `run --max-resolution 1080`，再 `set-max-resolution none`：不写入，
        但提示必须说出仍持久化着的 1080，不能让用户以为上限已经清掉了。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with _StubbedMedia(root / "input.mp4", (1280, 720)):
                job_file = _run(root, max_resolution=1080).job_file
                self.assertEqual(require_workflow_config(load_job(job_file)).max_resolution, 1080)
                before = job_file.read_bytes()
                code, output = _cli("set-max-resolution", str(job_file), "none")
                self.assertEqual(code, 0)
                self.assertIn("当前持久化的上限 1080 对当前源不生效", output)
                self.assertIn("成品画幅不变（1280×720），未写入", output)
                self.assertEqual(job_file.read_bytes(), before)

    def test_noop_same_effective_cap_reports_the_cap_is_kept(self) -> None:
        """1080p 源上限已是 720，再设 720：不写入，提示上限保持不变（它对当前源生效）。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with _StubbedMedia(root / "input.mp4", (1920, 1080)):
                job_file = _run(root, max_resolution=720).job_file
                self.assertEqual(require_workflow_config(load_job(job_file)).max_resolution, 720)
                before = job_file.read_bytes()
                code, output = _cli("set-max-resolution", str(job_file), "720")
                self.assertEqual(code, 0)
                self.assertIn("当前持久化的上限 720 保持不变", output)
                self.assertIn("成品画幅不变（1280×720），未写入", output)
                self.assertEqual(job_file.read_bytes(), before)

    def test_jobs_without_a_burn_goal_are_rejected_with_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with _StubbedMedia(root / "input.mp4", (1920, 1080)):
                no_burn = _run(root, burn=False).job_file
                atomic = create_job(str(root / "input.mp4"), root / "atomic")
                atomic_file = save_job(atomic)
                for job_file in (no_burn, atomic_file):
                    with self.subTest(job_file=job_file.parent.name):
                        before = job_file.read_bytes()
                        with redirect_stdout(io.StringIO()):
                            code = main(["set-max-resolution", str(job_file), "720"])
                        self.assertEqual(code, 2)
                        self.assertEqual(job_file.read_bytes(), before)

    def test_value_must_be_an_even_integer_in_range_or_none(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = Path(directory) / "job.json"
            for value, reason in (
                ("721", "must be an even integer between 144 and 4320"),
                ("142", "must be an even integer between 144 and 4320"),
                ("4322", "must be an even integer between 144 and 4320"),
                ("abc", "invalid integer value"),
                ("none-ish", "invalid integer value"),
            ):
                with self.subTest(value=value):
                    errors = io.StringIO()
                    with self.assertRaises(SystemExit) as raised, redirect_stdout(io.StringIO()):
                        with patch("sys.stderr", errors):
                            main(["set-max-resolution", str(job_file), value])
                    self.assertEqual(raised.exception.code, 2)
                    # 断言拒绝来自取值校验，而不是「命令不存在」那种同为退出码 2 的拒绝。
                    self.assertIn(reason, errors.getvalue())
            # `none`（大小写不敏感）是合法取值：解析通过后才因 Job 不存在而以退出码 2 失败。
            for value in ("none", "None"):
                with self.subTest(accepted=value):
                    with (
                        patch(
                            "xvt.cli.set_max_resolution", side_effect=UserInputError("x")
                        ) as call,
                        redirect_stdout(io.StringIO()),
                        patch("sys.stderr", io.StringIO()),
                    ):
                        self.assertEqual(main(["set-max-resolution", str(job_file), value]), 2)
                    self.assertIsNone(call.call_args.args[1])


class RenderLegEffectiveDimensionsTest(unittest.TestCase):
    """渲染腿（`translation_qa_context`）按成品画幅写 `qa-translated.json` 与 `bilingual.ass`。"""

    def _old_contract_report(self, job_file: Path, root: Path) -> bytes:
        """旧版口径：渲染腿按**源**画幅测量，报告以 `write_json` 落盘。"""

        translated = load_cues(_artifact(job_file, "translated_cues"))
        report = check_subtitles(
            translated,
            require_translation=True,
            measure_layout=True,
            media_duration_ms=2000,
            video_width=1920,
            video_height=1080,
            render_options=AssStyleOptions(),
            required_terms=(),
        )
        path = root / "old-contract.json"
        write_json(path, asdict(report))
        return path.read_bytes()

    def test_uncapped_and_non_shrinking_caps_keep_the_report_byte_for_byte(self) -> None:
        reports: dict[object, bytes] = {}
        asses: dict[object, bytes] = {}
        old = b""
        for cap in (None, 1080, 2160):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with _StubbedMedia(root / "input.mp4", (1920, 1080)):
                    result = _run(root, max_resolution=cap)
                    self.assertEqual(result.status, "completed")
                    reports[cap] = _artifact(result.job_file, "translated_subtitle_qa").read_bytes()
                    asses[cap] = _artifact(result.job_file, "bilingual_ass").read_bytes()
                    if cap is None:
                        old = self._old_contract_report(result.job_file, root)
        self.assertEqual(reports[None], old)
        self.assertEqual(reports[1080], reports[None])
        self.assertEqual(reports[2160], reports[None])
        self.assertEqual(asses[1080], asses[None])
        self.assertEqual(asses[2160], asses[None])

    def test_capped_job_renders_at_the_effective_size_and_the_burn_leg_reuses_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with _StubbedMedia(root / "input.mp4", (3840, 2160)) as stub:
                result = _run(root, max_resolution=720)
                self.assertEqual(result.status, "completed")
                job_file = result.job_file
                self.assertEqual(_layout_size(job_file), (1280, 720))
                ass = pysubs2.load(str(_artifact(job_file, "bilingual_ass")))
                self.assertEqual(ass.styles["Target"].fontsize, default_target_size(720))
                self.assertEqual(stub.burns[-1]["output_dimensions"], (1280, 720))
                # 渲染腿与烧录腿同口径：渲染腿测过一次，烧录腿原样复用，不再测第二次。
                self.assertEqual(stub.measured_sizes, [(1280, 720)])
                self.assertEqual(load_job(job_file).config["workflow"]["max_resolution"], 720)


class PersistedMaxResolutionTest(unittest.TestCase):
    def test_workflow_options_require_burn_and_persist_the_cap(self) -> None:
        options = WorkflowOptions(
            input="/tmp/video.mp4", output="/tmp/out", target_language="zh-CN", max_resolution=720
        )
        with self.assertRaisesRegex(ValueError, "--max-resolution requires --burn"):
            options.validate()
        burning = WorkflowOptions(
            input="/tmp/video.mp4",
            output="/tmp/out",
            target_language="zh-CN",
            burn=True,
            max_resolution=720,
        )
        burning.validate()
        self.assertEqual(burning.persisted_config().max_resolution, 720)
        self.assertIsNone(
            WorkflowOptions(input="/tmp/v.mp4", output="/tmp/o").persisted_config().max_resolution
        )

    def test_config_round_trip_omits_the_key_when_unset(self) -> None:
        self.assertNotIn("max_resolution", WorkflowConfig(burn=True).to_dict())
        capped = WorkflowConfig(burn=True, max_resolution=720)
        self.assertEqual(capped.to_dict()["max_resolution"], 720)
        self.assertEqual(WorkflowConfig.from_dict(capped.to_dict()), capped)
        self.assertNotIn("max_resolution", WorkflowConfig.from_dict(capped.to_dict()).extras)
        for value in (144, 4320):
            self.assertEqual(
                WorkflowConfig.from_dict({"max_resolution": value}).max_resolution, value
            )

    def test_from_dict_rejects_bool_odd_out_of_range_and_non_int(self) -> None:
        for value in (True, False, 721, 142, 4322, 0, -720, "720", 720.0):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "max_resolution"):
                    WorkflowConfig.from_dict({"max_resolution": value})

    def test_batch_omits_the_key_when_unset_and_loads_legacy_files(self) -> None:
        from xvt.batch import _workflow_config

        unset = _workflow_config(WorkflowOptions(input="", output="/tmp/out"))
        self.assertNotIn("max_resolution", unset)
        # 旧版本代码按 `WorkflowOptions(**batch["workflow"])` 重建：旧格式（无此键）照常加载。
        self.assertIsNone(WorkflowOptions(input="x", output="/tmp/out", **unset).max_resolution)
        capped = _workflow_config(
            WorkflowOptions(
                input="", output="/tmp/out", target_language="zh-CN", burn=True, max_resolution=720
            )
        )
        self.assertEqual(capped["max_resolution"], 720)
        self.assertEqual(
            WorkflowOptions(input="x", output="/tmp/out", **capped).max_resolution, 720
        )

    def test_atomic_render_settings_fall_back_to_the_persisted_cap(self) -> None:
        from xvt.pipeline.burnin import _atomic_render_settings

        with tempfile.TemporaryDirectory() as directory:
            job = create_job("/tmp/video.mp4", directory)
            set_workflow_config(job, WorkflowConfig(burn=True, max_resolution=720))
            settings = {
                "hardware_encoding": None,
                "target_font": None,
                "source_font": None,
            }
            self.assertEqual(_atomic_render_settings(job, **settings, max_resolution=None)[-1], 720)
            self.assertEqual(
                _atomic_render_settings(job, **settings, max_resolution=1080)[-1], 1080
            )
            atomic = create_job("/tmp/video.mp4", Path(directory) / "atomic")
            self.assertIsNone(_atomic_render_settings(atomic, **settings, max_resolution=None)[-1])

    def test_run_and_batch_forward_the_cap_and_require_burn(self) -> None:
        from xvt.batch import BatchResult
        from xvt.workflow import WorkflowResult

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            completed = WorkflowResult("completed", root / "job.json")
            batch_done = BatchResult("completed", root / "batch.json", 0, 0, 0, 0)
            for command, target, result in (
                (["run", str(root / "in.mp4")], "xvt.cli.run_workflow", completed),
                (["batch", str(root)], "xvt.cli.run_batch", batch_done),
            ):
                base = [*command, "--output", str(root / "out"), "--target-language", "zh-CN"]
                for extra, expected in (([], None), (["--max-resolution", "720"], 720)):
                    with self.subTest(command=command[0], extra=extra):
                        with (
                            patch(target, return_value=result) as run,
                            redirect_stdout(io.StringIO()),
                        ):
                            self.assertEqual(main([*base, "--burn", *extra]), 0)
                        options = next(
                            item for item in run.call_args.args if isinstance(item, WorkflowOptions)
                        )
                        self.assertEqual(options.max_resolution, expected)
                for bad in ("721", "142", "4322"):
                    with self.subTest(command=command[0], rejected=bad):
                        with (
                            patch(target) as run,
                            patch("sys.stderr", io.StringIO()),
                            self.assertRaises(SystemExit) as raised,
                        ):
                            main([*base, "--burn", "--max-resolution", bad])
                        self.assertEqual(raised.exception.code, 2)
                        run.assert_not_called()
            # 不带 --burn：`WorkflowOptions.validate` 拒绝（退出码 2），不创建 Job。
            errors = io.StringIO()
            with redirect_stdout(io.StringIO()), patch("sys.stderr", errors):
                code = main(
                    [
                        "run",
                        str(root / "in.mp4"),
                        "--output",
                        str(root / "fresh"),
                        "--target-language",
                        "zh-CN",
                        "--max-resolution",
                        "720",
                    ]
                )
            self.assertEqual(code, 2)
            self.assertIn("--max-resolution requires --burn", errors.getvalue())
            self.assertFalse((root / "fresh").exists())


_REMOTE_URL = "https://www.youtube.com/watch?v=abcdefghijk"
# 远程源的格式阶梯（短边从高到低）：`-S lang,res:N` 取不超过 N 的最高档，没有就取最小的。
_REMOTE_LADDER = ((3840, 2160), (1920, 1080), (1280, 720))


def _remote_dimensions(sort: str, *, honor_cap: bool) -> tuple[int, int]:
    """假 yt-dlp 按 `-S` 选格式；`honor_cap=False` 模拟本期之前下载的原画源。"""

    if not honor_cap or ":" not in sort:
        return _REMOTE_LADDER[0]
    cap = int(sort.rsplit(":", 1)[1])
    within = [size for size in _REMOTE_LADDER if min(size) <= cap]
    return within[0] if within else _REMOTE_LADDER[-1]


class _StubbedRemote:
    """远程 Job 的共享桩：只替掉 yt-dlp 进程、ffprobe、FFmpeg 与 libass 测量。

    yt-dlp 桩挂在 **runner** 上：`inspect_remote` 与 `download_remote_media` 都是真实实现，
    命令行（`-f` / `-S`）照真实代码拼出，桩只负责按 `-S` 选画幅、把文件真的写到 `-o`
    指定的位置。ffprobe 桩读文件内容里记的画幅，所以源视频与成品的画幅都来自真实落盘。
    """

    def __init__(self, *, honor_cap: bool = True) -> None:
        self.honor_cap = honor_cap
        self.downloads: list[list[str]] = []
        self.burns: list[dict] = []

    def yt_dlp(self, args, **_kwargs):
        args = list(args)
        if "--dump-single-json" in args:
            if "-f" in args:  # 容量预检：不报大小，按「不知道」跳过预检
                return CommandResult(tuple(args), 0, "{}", "")
            info = {"id": "abcdefghijk", "title": "Example", "duration": 2, "webpage_url": args[-1]}
            return CommandResult(tuple(args), 0, json.dumps(info), "")
        self.downloads.append(args)
        width, height = _remote_dimensions(args[args.index("-S") + 1], honor_cap=self.honor_cap)
        template = args[args.index("-o") + 1]
        path = Path(template.replace("%(ext)s", "mp4").replace("%%", "%"))
        path.write_bytes(f"yt-dlp {width}x{height}".encode())
        return CommandResult(tuple(args), 0, f"{path}\n", "")

    @staticmethod
    def _dimensions(path) -> tuple[int, int]:
        size = Path(path).read_bytes().decode().rsplit(" ", 1)[1]
        width, height = size.split("x")
        return int(width), int(height)

    def probe(self, path, *_args, **_kwargs) -> MediaInfo:
        return _media_info(Path(path), *self._dimensions(path))

    def burn(self, media, _subtitles, output, **kwargs) -> Path:
        dimensions = kwargs.get("output_dimensions") or self._dimensions(media)
        self.burns.append(
            {"media": Path(media), "output_dimensions": kwargs.get("output_dimensions")}
        )
        Path(output).write_bytes(f"burned {dimensions[0]}x{dimensions[1]}".encode())
        return Path(output)

    @staticmethod
    def measure(cues, *, video_width, video_height, options=None):
        widths = {}
        for cue in cues:
            widths[(cue.id, "target")] = (40, 492)
            widths[(cue.id, "source")] = (27, 492)
        return widths

    def __enter__(self) -> _StubbedRemote:
        def download(*args, **kwargs):
            return download_remote_media(*args, runner=self.yt_dlp, **kwargs)

        self._stack = ExitStack()
        for target in (
            "xvt.pipeline.transcription.remote.download_remote_media",
            "xvt.pipeline.burnin.download_remote_media",
        ):
            self._stack.enter_context(patch(target, side_effect=download))
        self._stack.enter_context(
            patch(
                "xvt.pipeline.transcription.remote.inspect_remote",
                side_effect=lambda url, **kwargs: inspect_remote(url, self.yt_dlp, **kwargs),
            )
        )
        for target in (
            "xvt.pipeline.transcription.local.probe_media",
            "xvt.pipeline.transcription.remote.probe_media",
            "xvt.pipeline.transcription.resume.probe_media",
            "xvt.pipeline.common.probe_media",
            "xvt.pipeline.burnin.probe_media",
        ):
            self._stack.enter_context(patch(target, side_effect=self.probe))
        self._stack.enter_context(
            patch("xvt.pipeline.burnin.burn_subtitles", side_effect=self.burn)
        )
        self._stack.enter_context(
            patch("xvt.qa.measure_bilingual_line_widths", side_effect=self.measure)
        )
        return self

    def __exit__(self, *exc_info) -> None:
        self._stack.close()

    def sort_of(self, index: int) -> str:
        command = self.downloads[index]
        return command[command.index("-S") + 1]


def _run_remote(root: Path, *, max_resolution: int | None = None):
    _media, source, translated = _inputs(root)
    return run_workflow(
        WorkflowOptions(
            input=_REMOTE_URL,
            output=root / "work",
            subtitles=source,
            translation_subtitles=translated,
            target_language="zh-CN",
            burn=True,
            hardware_encoding=False,
            max_resolution=max_resolution,
        )
    )


class RemoteDownloadCapTest(unittest.TestCase):
    """E12 第二期：下载同样遵守持久化的上限；已有 Job 按上限重新下载的两条出口。"""

    def test_acquire_downloads_at_the_persisted_cap(self) -> None:
        for cap, sort, size in ((None, "lang,res", (3840, 2160)), (1080, "lang,res:1080", None)):
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with _StubbedRemote() as stub:
                    result = _run_remote(root, max_resolution=cap)
                    self.assertEqual(result.status, "completed")
                    (command,) = stub.downloads
                    self.assertEqual(command[command.index("-f") + 1], "bv+ba/b")
                    self.assertEqual(stub.sort_of(0), sort)
                    source = _artifact(result.job_file, "source_video")
                    self.assertEqual(stub._dimensions(source), size or (1920, 1080))
                    # 源短边不超过上限（无上限，或下载已按上限取到 1080p），烧录不缩放。
                    self.assertIsNone(stub.burns[-1]["output_dimensions"])

    def test_atomic_burn_redownloads_at_the_persisted_cap_not_the_explicit_one(self) -> None:
        """补下载登记成 Job 持久的 `source_video`，只认持久化的上限（审查 S2）。"""

        for cap, sort, source_size in (
            (None, "lang,res", (3840, 2160)),
            (1080, "lang,res:1080", (1920, 1080)),
        ):
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as directory:
                from xvt.pipeline.burnin import burn_translated_job

                root = Path(directory)
                with _StubbedRemote() as stub:
                    job_file = _run_remote(root, max_resolution=cap).job_file
                    _artifact(job_file, "source_video").unlink()
                    burn_translated_job(job_file, output=root / "atomic.mp4", max_resolution=720)
                    self.assertEqual(len(stub.downloads), 2)
                    self.assertEqual(stub.sort_of(1), sort)
                    source = _artifact(job_file, "source_video")
                    self.assertEqual(stub._dimensions(source), source_size)
                    # 这次原子烧录照旧按显式的 720 缩放。
                    self.assertEqual(stub.burns[-1]["output_dimensions"], (1280, 720))

    def test_three_step_redownload_set_cap_delete_source_continue(self) -> None:
        """出口一：`set-max-resolution` → 删掉 `input/` 里的源视频 → `continue`。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with _StubbedRemote() as stub:
                job_file = _run_remote(root).job_file
                source = _artifact(job_file, "source_video")
                self.assertEqual(source, _artifact(job_file, "downloaded_media"))
                self.assertEqual(source.parent.name, "input")
                self.assertEqual(stub._dimensions(source), (3840, 2160))

                code, _output = _cli("set-max-resolution", str(job_file), "1080")
                self.assertEqual(code, 0)
                self.assertIn("burn", build_recovery_plan(job_file).advance_steps)
                source.unlink()

                code, _output = _cli("continue", str(job_file))
                self.assertEqual(code, 0)
                self.assertEqual(len(stub.downloads), 2)
                self.assertEqual(stub.sort_of(1), "lang,res:1080")
                redownloaded = _artifact(job_file, "source_video")
                self.assertEqual(stub._dimensions(redownloaded), (1920, 1080))
                self.assertEqual(stub.burns[-1]["media"], redownloaded)
                self.assertIsNone(stub.burns[-1]["output_dimensions"])
                burned = _artifact(job_file, "burned_video")
                self.assertEqual(burned.read_bytes(), b"burned 1920x1080")
                self.assertEqual(build_recovery_plan(job_file).category, "complete")

    def test_cap_already_persisted_with_an_original_source_deletes_source_and_output(self) -> None:
        """出口二：上限已持久化、源是本期之前下的原画——同时删掉源视频与成品，再 `continue`。

        这时 `set-max-resolution 1080` 是 no-op（前后成品画幅相同，指纹不变），只删源文件
        也不改指纹；成品失效后 `_burn_satisfied` 为假，`source_video` 无效使 relink 不够格，
        `continue` 重烧并按持久化的上限补下载。
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with _StubbedRemote(honor_cap=False) as stub:
                job_file = _run_remote(root, max_resolution=1080).job_file
            source = _artifact(job_file, "source_video")
            burned = _artifact(job_file, "burned_video")
            self.assertEqual(stub._dimensions(source), (3840, 2160))
            self.assertEqual(stub.burns[-1]["output_dimensions"], (1920, 1080))

            with _StubbedRemote() as stub:
                before = job_file.read_bytes()
                code, output = _cli("set-max-resolution", str(job_file), "1080")
                self.assertEqual(code, 0)
                self.assertIn("未写入", output)
                self.assertEqual(job_file.read_bytes(), before)

                source.unlink()
                burned.unlink()
                plan = build_recovery_plan(job_file)
                self.assertEqual(plan.category, "retryable")
                self.assertIn("burn", plan.advance_steps)
                self.assertNotIn("relink", plan.primary_command or "")
                self.assertTrue((plan.primary_command or "").startswith("xvt continue"))

                code, _output = _cli("continue", str(job_file))
                self.assertEqual(code, 0)
                (command,) = stub.downloads
                self.assertEqual(stub.sort_of(0), "lang,res:1080")
                self.assertEqual(command[command.index("-f") + 1], "bv+ba/b")
                redownloaded = _artifact(job_file, "source_video")
                self.assertEqual(stub._dimensions(redownloaded), (1920, 1080))
                self.assertEqual(stub.burns[-1]["media"], redownloaded)
                self.assertIsNone(stub.burns[-1]["output_dimensions"])
                self.assertEqual(
                    _artifact(job_file, "burned_video").read_bytes(), b"burned 1920x1080"
                )
                done = load_job(job_file)
                self.assertEqual(plan_advance_steps(done, require_workflow_config(done)), ())
                self.assertEqual(build_recovery_plan(job_file).category, "complete")


if __name__ == "__main__":
    unittest.main()
