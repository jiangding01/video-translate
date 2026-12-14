"""E16 遗留 X / Y：E16 残留时与无声源上，``status`` 不再推荐必然失败的命令。

方案 ``docs/E16_STATUS_LEFTOVERS_PLAN.md``「测试」1–8：

- X：``build_recovery_plan`` 最外层的 E16 包装。E16 标记还在时，会撞上 E16 的命令
  （``continue``、``apply … --continue``、远程且没有可复用媒体时的 ``rebuild-source``）在
  primary 上就整体改判为 E16 的 manual_fix（保留 ``advance_steps``），只在前置 / 备选上就
  滤掉并加注；
- Y：``_source_can_be_rebuilt`` 看已登记的音轨（``registered_media_has_no_audio``），
  重建未完成分支先判无声，源字幕 QA 有 error 的分支给专用 manual_fix。

端到端用例照真实运行落盘：X 复用 ``test_source_audio_missing._StubbedRemote``（只桩 yt-dlp、
ffprobe、FFmpeg 与 libass，下载闸门真跑）；Y 只桩网络，ffprobe 真跑在 lavfi 现造的无声视频上。
构造场景（E4、E6–E8）在真实流程造出的 E16@RENDER Job 上再改 stage 或弄坏文件，与调研同法。

新符号经模块属性在用例内取用：模块级 import 会让整个文件在旧代码上 ImportError，端到端那几条
就跑不出 ``AssertionError``（红先）。
"""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ffmpeg_support import MEDIA_TOOLS_REQUIREMENT, make_lavfi_media, media_tools_available
from test_source_audio_missing import _run, _StubbedRemote

import xvt.pipeline.common
import xvt.recovery
from xvt.cli import main
from xvt.download import RemoteMediaInfo
from xvt.errors import SOURCE_AUDIO_MISSING_MARKER
from xvt.job_store import create_job, get_job_file, load_job, save_job
from xvt.media import probe_media
from xvt.models import Artifact, Job, StageName, StageStatus, Transcript, Word
from xvt.process import CommandResult
from xvt.recovery import RecoveryPlan, build_recovery_plan, file_checksum, valid_artifact_path
from xvt.workflow import plan_advance_steps
from xvt.workflow_config import get_workflow_config

_E16_REASON = "下载到的视频没有音轨，但该站点提供了音频格式"
_SILENT_UNIQUE = "当前 Job 无法生成源时间轴"
_Y_UNIQUE = "当前 Job 内也无法修复平台字幕的时间轴"
_CLEARED = (
    "primary_command",
    "prerequisite_commands",
    "alternative_commands",
    "input_paths",
    "report_paths",
)


def _cli(*argv: str) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(list(argv))
        except SystemExit as error:  # argparse
            code = int(error.code or 0)
    return code, out.getvalue() + err.getvalue()


def _base(job_file: Path) -> RecoveryPlan:
    """内部判定（不含任何外层包装）。"""

    with xvt.recovery.readonly_checksum_scope():
        return xvt.recovery._build_recovery_plan(load_job(job_file))


def _verb(command: str | None) -> str | None:
    return None if command is None else command.split()[1]


def _job_bytes(job_file: Path) -> dict[str, bytes]:
    """Job 目录字节快照（排除 ``.xvt.lock``）。"""

    return {
        str(path.relative_to(job_file.parent)): path.read_bytes()
        for path in sorted(job_file.parent.rglob("*"))
        if path.is_file() and path.name != ".xvt.lock"
    }


def _register(job_file: Path, kind: str, name: str, content: bytes) -> None:
    job = load_job(job_file)
    path = job_file.parent / "artifacts" / name
    path.write_bytes(content)
    job.artifacts = [item for item in job.artifacts if item.kind != kind]
    job.artifacts.append(Artifact(kind, str(path), file_checksum(path)))
    save_job(job)


def _register_words(job_file: Path) -> None:
    words = {
        "language": "en",
        "engine": "mlx",
        "words": [{"text": "Hello", "start_ms": 200, "end_ms": 900, "probability": 0.9}],
    }
    _register(job_file, "word_transcript", "words.json", json.dumps(words).encode())


class _E16Fixture(unittest.TestCase):
    """每个用例一个临时目录；``_e16_render`` 用真实流程造出 E16@RENDER 的远程烧录 Job。"""

    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name).resolve()
        self._stack = ExitStack()
        self.stub = self._stack.enter_context(_StubbedRemote())
        self._count = 0

    def tearDown(self) -> None:
        self._stack.close()
        self._directory.cleanup()

    def _fresh(self) -> tuple[Path, Path]:
        self._count += 1
        root = self.root / f"case-{self._count}"
        root.mkdir()
        self.stub.silent = False
        job_file = _run(root).job_file
        self.assertEqual(build_recovery_plan(job_file).category, "complete")
        return root, job_file

    def _e16_render(self) -> Path:
        """调研 E1 前半：跑通 → 改画幅上限 → 删 source_video → continue 补下载撞 E16@RENDER。"""

        _root, job_file = self._fresh()
        source = valid_artifact_path(load_job(job_file), "source_video")
        assert source is not None
        self.assertEqual(_cli("set-max-resolution", str(job_file), "720")[0], 0)
        source.unlink()
        self.stub.silent = True
        self.assertEqual(_cli("continue", str(job_file))[0], 3)
        job = load_job(job_file)
        self.assertIs(job.stages[StageName.RENDER].status, StageStatus.FAILED)
        self.assertIsNotNone(xvt.pipeline.common.source_audio_missing_failure(job))
        return job_file

    def _assert_e16_manual_fix(self, job_file: Path, base: RecoveryPlan) -> RecoveryPlan:
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix", plan.reason)
        self.assertIn(_E16_REASON, plan.reason)
        for field in _CLEARED:
            self.assertFalse(getattr(plan, field), field)
        # 与 _recovery_for_workflow 里的 E16 分支同形：保留 advance_steps。
        self.assertEqual(plan.advance_steps, base.advance_steps)
        self.assertEqual(plan.current_stage, base.current_stage)
        return plan


class SourceAudioMissingWrapperTest(_E16Fixture):
    """方案测试 1–3、5：最外层的 E16 包装。"""

    def test_agent_waiting_after_e16_routes_to_e16_manual_fix(self) -> None:
        """红先（测试 1，调研 E1 / P2）：真实流程可达，旧代码推荐 continue 而它必然退出码 3。"""

        job_file = self._e16_render()
        code, text = _cli(
            "translate", str(job_file), "--target-language", "zh-CN", "--provider", "agent"
        )
        self.assertEqual(code, 0, text)
        job = load_job(job_file)
        self.assertIsNotNone(xvt.pipeline.common.source_audio_missing_failure(job))

        base = _base(job_file)
        self.assertEqual(base.category, "awaiting_input")
        self.assertEqual(_verb(base.primary_command), "continue")
        self.assertEqual(base.advance_steps[0], "await_agent_translation")
        workflow = get_workflow_config(job)
        assert workflow is not None
        self.assertEqual(base.advance_steps, tuple(plan_advance_steps(job, workflow)))

        before = _job_bytes(job_file)
        plan = self._assert_e16_manual_fix(job_file, base)
        self.assertTrue(plan.advance_steps)
        self.assertEqual(_job_bytes(job_file), before)  # status 严格只读

        downloads = len(self.stub.downloads)
        code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 3, text)
        self.assertEqual(len(self.stub.downloads), downloads)
        self.assertIn(SOURCE_AUDIO_MISSING_MARKER, text)
        # 失败后打印的恢复建议不再是 continue。
        self.assertNotIn("xvt continue", text)
        self.assertIn(_E16_REASON, text)

        # --acknowledge-* 的 continue 与 apply … --continue 同样会撞上：照样不推荐。
        self.assertNotIn("--continue", " ".join(build_recovery_plan(job_file).alternative_commands))

    def test_constructed_branches_route_to_e16_manual_fix(self) -> None:
        """红先（测试 2）：E4、E6、E7、E8 四个排在 E16 判定之前的分支。"""

        def e4(job_file: Path) -> None:
            # resumable：登记 normalized_audio，再弄坏 source-cues。
            _register(job_file, "normalized_audio", "audio.wav", b"fake wav")
            cues = valid_artifact_path(load_job(job_file), "source_cues")
            assert cues is not None
            cues.write_text("[]", encoding="utf-8")

        def e6(job_file: Path) -> None:
            # qa_blocked + needs_review → continue --acknowledge-subtitle-review。
            job = load_job(job_file)
            report = valid_artifact_path(job, "translated_subtitle_qa")
            assert report is not None
            data = json.loads(report.read_text(encoding="utf-8"))
            data["status"] = "needs_review"
            data["issues"] = [{"code": "x", "severity": "review", "cue_id": 1, "message": "m"}]
            _register(job_file, "translated_subtitle_qa", report.name, json.dumps(data).encode())
            job = load_job(job_file)
            job.stages[StageName.SUBTITLE_QA].status = StageStatus.AWAITING_INPUT
            save_job(job)

        def e7(job_file: Path) -> None:
            # qa_blocked + 译文 QA 报告失效 → retryable + continue。
            job = load_job(job_file)
            report = valid_artifact_path(job, "translated_subtitle_qa")
            assert report is not None
            report.write_text("{}", encoding="utf-8")
            job.stages[StageName.SUBTITLE_QA].status = StageStatus.FAILED
            save_job(job)

        def e8(job_file: Path) -> None:
            # qa_blocked + 源 QA 报告与 source_srt 都失效 → retryable + continue。
            job = load_job(job_file)
            for kind in ("subtitle_qa", "source_srt"):
                path = valid_artifact_path(job, kind)
                assert path is not None
                path.write_text("x", encoding="utf-8")
            job.stages[StageName.SUBTITLE_QA].status = StageStatus.FAILED
            save_job(job)

        expected = {
            "e4": ("retryable", "存在 checksum 有效的转写 checkpoint"),
            "e6": ("manual_fix", ""),
            "e7": ("retryable", "译文字幕 QA 报告缺失"),
            "e8": ("retryable", "源字幕 QA 或渲染在落盘前中断"),
        }
        for name, construct in (("e4", e4), ("e6", e6), ("e7", e7), ("e8", e8)):
            with self.subTest(case=name):
                job_file = self._e16_render()
                construct(job_file)
                base = _base(job_file)
                category, reason = expected[name]
                self.assertEqual(base.category, category, base.reason)
                self.assertIn(reason, base.reason)
                self.assertEqual(_verb(base.primary_command), "continue", base.primary_command)
                self._assert_e16_manual_fix(job_file, base)

    def test_relink_keeps_primary_and_filters_continue(self) -> None:
        """红先（测试 3，调研 E5）：primary 是真出口，只滤掉备选里的 continue 并加注。"""

        root, job_file = self._fresh()
        job = load_job(job_file)
        source = valid_artifact_path(job, "source_video")
        burned = valid_artifact_path(job, "burned_video")
        assert source is not None and burned is not None
        kept_source, kept_burned = root / "kept-source.mp4", root / "kept-burned.mp4"
        shutil.copy2(source, kept_source)
        shutil.move(burned, kept_burned)
        source.unlink()
        self.stub.silent = True
        self.assertEqual(_cli("continue", str(job_file))[0], 3)
        shutil.copy2(kept_source, source)

        base = _base(job_file)
        self.assertEqual(_verb(base.primary_command), "relink-burned-output")
        self.assertEqual([_verb(item) for item in base.alternative_commands], ["continue"])

        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, base.category)
        self.assertEqual(plan.primary_command, base.primary_command)
        self.assertEqual(plan.alternative_commands, ())
        self.assertEqual(plan.prerequisite_commands, base.prerequisite_commands)
        self.assertEqual(plan.advance_steps, base.advance_steps)
        self.assertTrue(plan.reason.startswith(base.reason))
        self.assertIn("没有音轨", plan.reason.removeprefix(base.reason))

        # primary 真能走通。
        code, text = _cli("relink-burned-output", str(job_file), str(kept_burned))
        self.assertEqual(code, 0, text)

    def test_rebuild_source_after_e16_is_dropped_unless_media_is_reusable(self) -> None:
        """红先（测试 4，调研 L）：远程 rebuild-source 撞 E16 之后不再推荐它；

        把有音轨的下载文件放回登记路径后照旧推荐，照做一路走通（钉住审查 H1：不挡可行出口）。
        """

        root, job_file = self._fresh()
        job = load_job(job_file)
        kept = root / "kept.mp4"
        registered = [
            valid_artifact_path(job, kind) for kind in ("source_video", "downloaded_media")
        ]
        for path in registered:
            assert path is not None
            if path.exists():
                shutil.copy2(path, kept)
                path.unlink()
        self.stub.silent = True
        downloads = len(self.stub.downloads)
        self.assertEqual(_cli("rebuild-source", str(job_file), "--strategy", "asr")[0], 3)
        self.assertEqual(len(self.stub.downloads), downloads + 1)
        job = load_job(job_file)
        self.assertIs(job.stages[StageName.ACQUIRE].status, StageStatus.FAILED)
        self.assertIs(job.config.get("source_rebuild_requested"), True)

        base = _base(job_file)
        self.assertEqual(_verb(base.primary_command), "rebuild-source")
        self._assert_e16_manual_fix(job_file, base)

        # 放回有音轨的原下载：rebuild-source 不下载，是可行出口，必须照旧推荐。
        for path in registered:
            assert path is not None
            shutil.copy2(kept, path)
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertEqual(_verb(plan.primary_command), "rebuild-source", plan.reason)
        self.assertEqual(plan, _base(job_file))

        def run_ffmpeg(args, **_kwargs):
            Path(args[-1]).write_bytes(b"audio")
            return CommandResult(tuple(args), 0, "", "")

        transcript = Transcript("en", "mlx", (Word("Hello world.", 200, 1500, 0.9),))
        downloads = len(self.stub.downloads)
        with (
            patch("xvt.pipeline.transcription.local.run_command", side_effect=run_ffmpeg),
            patch("xvt.pipeline.transcription.local.transcribe_audio", return_value=transcript),
        ):
            code, text = _cli("rebuild-source", str(job_file), "--strategy", "asr")
        self.assertEqual(code, 0, text)
        self.assertEqual(len(self.stub.downloads), downloads)
        self.assertIsNone(xvt.pipeline.common.source_audio_missing_failure(load_job(job_file)))
        self.assertEqual(_cli("continue", str(job_file))[0], 0)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")

    def test_without_e16_or_without_hitting_commands_base_is_kept(self) -> None:
        """测试 5：没有 E16 的 Job 原样返回；E16 下 base 没有会撞上的命令也原样返回。"""

        _root, job_file = self._fresh()
        with xvt.recovery.readonly_checksum_scope():
            job = load_job(job_file)
            base = xvt.recovery._build_recovery_plan(job)
            wrapped = xvt.recovery._with_source_audio_missing_check(job, base)
        self.assertIs(wrapped, base)

        # 无 E16、base 推荐 continue（改了画幅上限，要重烧）：不动。
        self.assertEqual(_cli("set-max-resolution", str(job_file), "720")[0], 0)
        base = _base(job_file)
        self.assertEqual(_verb(base.primary_command), "continue")
        self.assertEqual(build_recovery_plan(job_file), base)

        # 本地 Job：E16 只出自远程下载；即便 stage 上挂着标记，base 的命令都不撞上时也不动。
        media = self.root / "local.mp4"
        media.write_bytes(b"yt-dlp audio")
        local = create_job(str(media), self.root / "local-work", {"engine": "mlx"})
        local.stages[StageName.ACQUIRE].status = StageStatus.FAILED
        local.stages[StageName.ACQUIRE].error = f"{SOURCE_AUDIO_MISSING_MARKER} 手工写上的标记"
        save_job(local)
        local_file = get_job_file(local)
        self.assertIsNotNone(xvt.pipeline.common.source_audio_missing_failure(load_job(local_file)))
        with xvt.recovery.readonly_checksum_scope():
            base = xvt.recovery._build_recovery_plan(load_job(local_file))
            self.assertIs(
                xvt.recovery._with_source_audio_missing_check(load_job(local_file), base), base
            )

        # E16 + 局部重译等待（调研 E2）：primary 为空、前置是 apply-cue-retranslation，不动。
        job_file = self._e16_render()
        code, text = _cli(
            "retranslate-cues",
            str(job_file),
            "--cue",
            "1",
            "--target-language",
            "zh-CN",
            "--provider",
            "agent",
        )
        self.assertEqual(code, 0, text)
        self.assertIsNotNone(xvt.pipeline.common.source_audio_missing_failure(load_job(job_file)))
        base = _base(job_file)
        self.assertIsNone(base.primary_command)
        self.assertEqual(build_recovery_plan(job_file), base)


class CommandHitsSourceAudioMissingTest(unittest.TestCase):
    """动词判定：会撞上 E16 的命令集合。"""

    def test_verbs(self) -> None:
        hits = xvt.recovery._command_hits_source_audio_missing
        job = "/tmp/a\\ b/job.json"
        cases = {
            f"xvt continue {job}": True,
            f"xvt continue {job} --acknowledge-subtitle-review": True,
            f"xvt continue {job} --acknowledge-translation-review": True,
            f"xvt apply {job} RESPONSE --continue": True,
            f"xvt apply {job} RESPONSE": False,
            f"xvt apply-translation {job} RESPONSE --target-language zh-CN": False,
            f"xvt resume {job}": False,
            f"xvt relink-burned-output {job} EXISTING_VIDEO": False,
            f"xvt verify {job}": False,
            "xvt": False,
            "": False,
            None: False,
        }
        for command, expected in cases.items():
            for redownloads in (True, False):
                with self.subTest(command=command, redownloads=redownloads):
                    self.assertIs(hits(command, rebuild_redownloads=redownloads), expected)
        rebuild = f"xvt rebuild-source {job} --strategy asr"
        self.assertIs(hits(rebuild, rebuild_redownloads=True), True)
        self.assertIs(hits(rebuild, rebuild_redownloads=False), False)

    def test_rebuild_source_hits_only_for_burn_targets(self) -> None:
        """没有烧录目标的远程 Job 重建只下载音频，E16 闸门不在那条路上，rebuild-source 不滤。"""

        from dataclasses import replace

        from xvt.workflow_config import WorkflowConfig, set_workflow_config

        with tempfile.TemporaryDirectory() as directory:
            job = create_job(
                "https://media.example.com/watch/b", Path(directory) / "work", {"engine": "mlx"}
            )
            job.stages[StageName.ACQUIRE].status = StageStatus.FAILED
            job.stages[
                StageName.ACQUIRE
            ].error = f"{SOURCE_AUDIO_MISSING_MARKER} 下载到的视频没有音轨"
            set_workflow_config(job, WorkflowConfig(target_language="zh-CN", burn=False))
            save_job(job)
            job_file = get_job_file(job)
            rebuild = f"xvt rebuild-source {job_file} --strategy asr"
            with xvt.recovery.readonly_checksum_scope():
                base = replace(
                    xvt.recovery._build_recovery_plan(load_job(job_file)),
                    category="manual_fix",
                    primary_command=rebuild,
                )
                self.assertIs(
                    xvt.recovery._with_source_audio_missing_check(load_job(job_file), base), base
                )
            burned = load_job(job_file)
            set_workflow_config(burned, WorkflowConfig(target_language="zh-CN", burn=True))
            save_job(burned)
            with xvt.recovery.readonly_checksum_scope():
                rewritten = xvt.recovery._with_source_audio_missing_check(load_job(job_file), base)
            self.assertIsNone(rewritten.primary_command)


def _media_info_job(root: Path, payload: Any, *, raw: str | None = None) -> Job:
    job = create_job("https://media.example.com/watch/h", root / "work", {"engine": "mlx"})
    path = get_job_file(job).parent / "artifacts" / "media.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(raw if raw is not None else json.dumps(payload), encoding="utf-8")
    job.artifacts.append(Artifact("media_info", str(path), file_checksum(path)))
    save_job(job)
    return load_job(get_job_file(job))


class RegisteredMediaHasNoAudioTest(unittest.TestCase):
    """方案测试 7：helper 的各分支；``source_no_audio_failure`` 的既有用例另在原文件。"""

    def test_branches(self) -> None:
        helper = xvt.pipeline.common.registered_media_has_no_audio
        silent = {"path": "/m/silent.mp4", "has_audio": False, "format_name": "mov,mp4"}
        cases: dict[str, tuple[Any, str | None, str | None]] = {
            "silent": (silent, None, "/m/silent.mp4"),
            "audible": ({**silent, "has_audio": True}, None, None),
            "has_audio missing": ({"path": "/m/x.mp4", "format_name": "mp4"}, None, None),
            "has_audio not bool": ({**silent, "has_audio": 0}, None, None),
            "synthetic remote": ({**silent, "format_name": "remote"}, None, None),
            "path not str": ({**silent, "path": None}, None, None),
            "not a dict": ([silent], None, None),
            "broken json": (None, "{", None),
        }
        for name, (payload, raw, expected) in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                job = _media_info_job(Path(directory), payload, raw=raw)
                self.assertEqual(helper(job), expected)

        with tempfile.TemporaryDirectory() as directory:
            job = _media_info_job(Path(directory), silent)
            self.assertEqual(helper(job), "/m/silent.mp4")
            # checksum 失效：不下结论。
            media = valid_artifact_path(job, "media_info")
            assert media is not None
            media.write_text(json.dumps({**silent, "path": "/m/other.mp4"}), encoding="utf-8")
            self.assertIsNone(helper(job))
            # 没有登记。
            job.artifacts = [item for item in job.artifacts if item.kind != "media_info"]
            self.assertIsNone(helper(job))

    def test_source_can_be_rebuilt_checks_the_registered_audio(self) -> None:
        """``_source_can_be_rebuilt``：无声且没有转写 checkpoint 时为假，有 checkpoint 为真。"""

        silent = {"path": "/m/silent.mp4", "has_audio": False, "format_name": "mov,mp4"}
        with tempfile.TemporaryDirectory() as directory:
            for payload, expected in (
                (silent, False),
                ({**silent, "has_audio": True}, True),
                ({**silent, "format_name": "remote"}, True),
            ):
                with self.subTest(payload=payload):
                    job = _media_info_job(
                        Path(directory) / str(len(payload)) / str(expected), payload
                    )
                    valid = {"media_info": valid_artifact_path(job, "media_info")}
                    self.assertIs(xvt.recovery._source_can_be_rebuilt(job, valid), expected)
                    words = get_job_file(job).parent / "artifacts" / "words.json"
                    words.write_text("{}", encoding="utf-8")
                    valid["word_transcript"] = words
                    self.assertIs(xvt.recovery._source_can_be_rebuilt(job, valid), True)


# 第 2 条与第 1 条重叠：源字幕 QA 的 overlap 是 error 级。
_BAD_SRT = (
    "1\n00:00:00,200 --> 00:00:01,200\nHello world.\n\n"
    "2\n00:00:01,000 --> 00:00:01,800\nSecond line.\n"
)
_Y_URL = "https://media.example.com/watch/silent-y"


class _PlatformSubtitleNetwork:
    """只替掉网络：平台字幕与媒体「下载」都复制本地文件；ASR 被调用即失败。"""

    def __init__(self, media: Path) -> None:
        self.media = media
        self.downloads: list[dict[str, Any]] = []

    @staticmethod
    def inspect(url: str, **_kwargs: Any) -> RemoteMediaInfo:
        return RemoteMediaInfo("vidy", "y", 2000, url, ("en",), ())

    def download(self, url: str, output_directory: Path, **kwargs: Any) -> Path:
        self.downloads.append(kwargs)
        directory = Path(output_directory)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / "vidy.mp4"
        shutil.copy2(self.media, target)
        return target.resolve()

    @staticmethod
    def subtitles(url: str, output_directory: Path, **_kwargs: Any) -> Path:
        directory = Path(output_directory)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "vidy.en.srt"
        path.write_text(_BAD_SRT, encoding="utf-8")
        return path.resolve()

    def __enter__(self) -> _PlatformSubtitleNetwork:
        self._stack = ExitStack()
        module = "xvt.pipeline.transcription.remote."
        self._stack.enter_context(patch(module + "inspect_remote", side_effect=self.inspect))
        self._stack.enter_context(
            patch(module + "download_remote_media", side_effect=self.download)
        )
        self._stack.enter_context(
            patch("xvt.pipeline.burnin.download_remote_media", side_effect=self.download)
        )
        self._stack.enter_context(
            patch(module + "download_remote_subtitles", side_effect=self.subtitles)
        )
        self._stack.enter_context(
            patch(
                "xvt.pipeline.transcription.local.transcribe_audio",
                side_effect=AssertionError("ASR must not run on a silent source"),
            )
        )
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stack.close()


@unittest.skipUnless(media_tools_available(), MEDIA_TOOLS_REQUIREMENT)
class SilentSourceRebuildTest(unittest.TestCase):
    """方案测试 4b、6：远程 Job 用平台字幕、源视频无音轨、平台字幕时间轴重叠（调研 Y1）。"""

    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name).resolve()
        self.silent = make_lavfi_media(self.root / "silent.mp4", audio=False)
        self._count = 0

    def tearDown(self) -> None:
        self._directory.cleanup()

    def _y1(self, network: _PlatformSubtitleNetwork, *, burn: bool = True) -> Path:
        self._count += 1
        output = self.root / f"out-{self._count}"
        code, text = _cli(
            "run",
            _Y_URL,
            "--output",
            str(output),
            "--youtube-subtitles",
            "--subtitle-language",
            "en",
            "--source-strategy",
            "subtitles",
            "--target-language",
            "zh-CN",
            "--provider",
            "agent",
            *(("--burn",) if burn else ()),
        )
        self.assertEqual(code, 4, text)
        (job_file,) = (output / "jobs").glob("*/job.json")
        job = load_job(job_file)
        self.assertIs(job.stages[StageName.SUBTITLE_QA].status, StageStatus.FAILED)
        self.assertIs(job.stages[StageName.NORMALIZE_AUDIO].status, StageStatus.SKIPPED)
        return job_file

    def test_y1_routes_to_new_job_instead_of_rebuild_source(self) -> None:
        """红先（测试 6）：旧代码推荐 rebuild-source，照做退出码 2，恢复建议又是它。"""

        with _PlatformSubtitleNetwork(self.silent) as network:
            job_file = self._y1(network)
            media = json.loads(
                valid_artifact_path(load_job(job_file), "media_info").read_text(encoding="utf-8")
            )
            self.assertIs(media["has_audio"], False)
            self.assertNotEqual(media["format_name"], "remote")

            plan = build_recovery_plan(job_file)
            self.assertEqual(plan.category, "manual_fix", plan.reason)
            self.assertIn(_Y_UNIQUE, plan.reason)
            self.assertIn(media["path"], plan.reason)
            self.assertIn("--subtitles 新建 Job", plan.reason)
            self.assertIsNone(plan.primary_command)
            self.assertEqual(plan.prerequisite_commands, ())
            self.assertEqual(plan.alternative_commands, ())
            qa_report = valid_artifact_path(load_job(job_file), "subtitle_qa")
            self.assertEqual(plan.report_paths, (str(qa_report),))

            # 不落到通用的 subtitle_qa_failure_guidance（「修复字幕后再继续」做不到）。
            guidance = xvt.recovery.subtitle_qa_failure_guidance(load_job(job_file), job_file)
            assert guidance is not None
            self.assertNotEqual(plan.reason, guidance.reason)

            # rebuild-source 照旧在改动 Job 之前拒绝；恢复建议不再指回它。
            before = _job_bytes(job_file)
            code, text = _cli("rebuild-source", str(job_file), "--strategy", "asr")
            self.assertEqual(code, 2, text)
            self.assertEqual(_job_bytes(job_file), before)
            self.assertNotIn("xvt rebuild-source", text)

    def test_checkpoint_or_synthetic_metadata_keeps_rebuild_source(self) -> None:
        """测试 6 的对照：有转写 checkpoint 时 rebuild-source 不拒；合成的远程元数据（Y2）照旧。"""

        with _PlatformSubtitleNetwork(self.silent) as network:
            job_file = self._y1(network)
            _register_words(job_file)
            plan = build_recovery_plan(job_file)
            self.assertEqual(plan.category, "manual_fix")
            self.assertEqual(_verb(plan.primary_command), "rebuild-source", plan.reason)

            job_file = self._y1(network, burn=False)
            media = json.loads(
                valid_artifact_path(load_job(job_file), "media_info").read_text(encoding="utf-8")
            )
            self.assertEqual(media["format_name"], "remote")
            plan = build_recovery_plan(job_file)
            self.assertEqual(_verb(plan.primary_command), "rebuild-source", plan.reason)

    def test_interrupted_rebuild_on_silent_source_routes_to_silent_manual_fix(self) -> None:
        """红先（测试 4b，审查 M1）：重建在 normalize 之前中断、源无声、没有 checkpoint。

        旧代码推荐重试 rebuild-source（必然拒绝）；只让 ``_source_can_be_rebuilt`` 返回假则落到
        retryable + continue（实跑退出码 2）。两条都不行，改给无声分支那份 manual_fix。
        """

        with _PlatformSubtitleNetwork(self.silent) as network:
            job_file = self._y1(network)
            job = load_job(job_file)
            for kind in ("source_video", "downloaded_media"):
                path = valid_artifact_path(job, kind)
                if path is not None and path.exists():
                    path.unlink()
            # 没有可复用媒体：rebuild-source 先改 Job、重新下载，在 normalize 处以无声失败。
            code, text = _cli("rebuild-source", str(job_file), "--strategy", "asr")
            self.assertEqual(code, 2, text)
            job = load_job(job_file)
            self.assertIs(job.config.get("source_rebuild_requested"), True)
            # 模拟重建在 normalize 之前就被打断（崩溃 / Ctrl-C）。
            job.stages[StageName.NORMALIZE_AUDIO].status = StageStatus.RUNNING
            job.stages[StageName.NORMALIZE_AUDIO].error = None
            save_job(job)
            job = load_job(job_file)
            self.assertIsNone(xvt.pipeline.common.source_no_audio_failure(job))

            plan = build_recovery_plan(job_file)
            self.assertEqual(plan.category, "manual_fix", plan.reason)
            self.assertIn(_SILENT_UNIQUE, plan.reason)
            self.assertTrue(plan.reason.endswith(xvt.pipeline.common.silent_source_exit_hint(job)))
            for field in _CLEARED:
                self.assertFalse(getattr(plan, field), field)
            # 登记的 media_info 是对重下文件的真实探测，确实无声。
            silent_path = xvt.pipeline.common.registered_media_has_no_audio(job)
            assert silent_path is not None
            self.assertIn(silent_path, plan.reason)
            self.assertIs(probe_media(Path(silent_path)).has_audio, False)

            # 有转写 checkpoint 时 rebuild-source 不拒：照旧推荐重试。
            _register_words(job_file)
            plan = build_recovery_plan(job_file)
            self.assertEqual(_verb(plan.primary_command), "rebuild-source", plan.reason)


if __name__ == "__main__":
    unittest.main()
