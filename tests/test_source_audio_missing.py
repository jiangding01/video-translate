"""E16：远程直接下载拿到无声视频、而站点明明有音频格式时 fail closed，且不再推荐重试。

端到端用例照真实运行落盘（AGENTS「完成标准」）：``run_workflow`` / CLI ``main`` 真跑，
产物真的写盘、artifact 真的登记、stage 真的推进。打桩只替掉 yt-dlp 进程、ffprobe、FFmpeg
与 libass 行宽测量。

**注入方式**（方案第一轮审查 S3）：``remote.py`` / ``burnin.py`` 调用 ``download_remote_media``
时不传 ``runner``，默认值 ``run_command`` 在函数定义时就已绑定，patch ``run_command`` 不生效；
把整个 ``download_remote_media`` 换成假函数又会绕过新闸门、测试永远是绿的。所以这里用
``functools.partial(真实的 download_remote_media, runner=桩)`` 替换两处引用，闸门真的被执行。

新符号一律经模块属性在用例内取用：模块级 import 会让整个文件在旧代码上 ImportError，
端到端那几条就跑不出 ``AssertionError``（红先）。
"""

from __future__ import annotations

import functools
import io
import json
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import xvt.errors
import xvt.pipeline.common
from xvt.cli import main
from xvt.download import download_remote_media, inspect_remote
from xvt.errors import DependencyError
from xvt.events import redact_text
from xvt.job_store import create_job, load_job
from xvt.media import MediaInfo
from xvt.models import StageName, StageStatus
from xvt.process import CommandResult
from xvt.recovery import build_recovery_plan, valid_artifact_path
from xvt.workflow import WorkflowOptions, run_workflow

_URL = "https://media.example.com/watch/e16"
_SOURCE_SRT = "1\n00:00:00,200 --> 00:00:01,500\nHello world.\n"
_TRANSLATED_SRT = "1\n00:00:00,200 --> 00:00:01,500\n你好，世界。\n"
# E16 形状的全量格式清单：HLS 音频组只有 ``vcodec: 'none'``，视频流缺 ``acodec``。
_E16_FORMATS = [
    {"format_id": "hls-audio-en", "ext": "mp4", "vcodec": "none"},
    {"format_id": "hls-1080", "ext": "mp4", "vcodec": "avc1.640028", "width": 1920},
]
_MARKER = "[source-audio-missing]"


def _marker() -> str:
    return xvt.errors.SOURCE_AUDIO_MISSING_MARKER


def _predicate(job):
    return xvt.pipeline.common.source_audio_missing_failure(job)


class SourceAudioMissingPredicateTest(unittest.TestCase):
    """``pipeline.common.source_audio_missing_failure``（方案测试 4b）。"""

    def _job(self, root: Path):
        return create_job(_URL, root)

    def test_marker_is_the_fixed_literal_and_survives_redaction(self) -> None:
        self.assertEqual(_marker(), _MARKER)
        message = f"{_marker()} 下载到的视频没有音轨。残留：/tmp/x/source.mp4"
        redacted = redact_text(message)
        self.assertTrue(redacted.startswith(_marker()))
        self.assertEqual(redact_text(_marker()), _marker())

    def test_failed_stage_with_marker_hits_at_acquire_and_render(self) -> None:
        for stage in (StageName.ACQUIRE, StageName.RENDER):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                job = self._job(Path(directory))
                message = f"{_marker()} 下载到的视频没有音轨。"
                # 经 set_stage 写盘（它先 redact_text 再落 record.error），再从磁盘读回。
                xvt.pipeline.common.set_stage(
                    job,
                    stage,
                    StageStatus.FAILED,
                    None,
                    error=message,
                    error_category="source_audio_missing",
                )
                reloaded = load_job(xvt.pipeline.common.get_job_file(job))
                self.assertEqual(_predicate(reloaded), message)

    def test_other_errors_and_non_failed_stages_do_not_hit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job = self._job(Path(directory))
            self.assertIsNone(_predicate(job))
            job.stages[StageName.ACQUIRE].status = StageStatus.FAILED
            job.stages[StageName.ACQUIRE].error = "yt-dlp 下载失败（HTTP 403）"
            self.assertIsNone(_predicate(job))
            # 标记不在开头不算：只认这次失败自己写下的文案。
            job.stages[StageName.ACQUIRE].error = f"wrapped: {_marker()} x"
            self.assertIsNone(_predicate(job))
            # 带标记但 stage 已经不是 FAILED（之后又跑过）不算。
            for status in (StageStatus.SUCCEEDED, StageStatus.RUNNING, StageStatus.PENDING):
                with self.subTest(status=status):
                    job.stages[StageName.ACQUIRE].status = status
                    job.stages[StageName.ACQUIRE].error = f"{_marker()} x"
                    self.assertIsNone(_predicate(job))


def _media_info(path: Path, *, has_audio: bool, size: tuple[int, int]) -> MediaInfo:
    audio_codec = "aac" if has_audio else None
    width, height = size
    return MediaInfo(
        str(path), 2000, 5, "mp4", width, height, 30.0, "h264", audio_codec, True, has_audio
    )


class _StubbedRemote:
    """只替掉 yt-dlp、ffprobe、FFmpeg 与 libass 测量；下载闸门本身走真实实现。

    yt-dlp 桩把文件真的写到 ``-o`` 指定的位置，内容记下有没有音轨；ffprobe（下载模块里
    经 ``runner`` 调用的那次，与 pipeline 侧打桩的 ``probe_media``）都读文件内容判定。
    容量预检的 ``--dump-single-json`` 一律返回 E16 形状的全量格式清单。
    """

    def __init__(self) -> None:
        self.silent = True
        self.downloads: list[list[str]] = []

    def yt_dlp(self, args, **_kwargs):
        args = list(args)
        if args[0] == "ffprobe":
            has_audio = self._has_audio(Path(args[-1]))
            streams = [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080}]
            if has_audio:
                streams.append({"codec_type": "audio", "codec_name": "aac"})
            stdout = json.dumps({"format": {"duration": "2", "size": "5"}, "streams": streams})
            return CommandResult(tuple(args), 0, stdout, "")
        if "--dump-single-json" in args:
            if "-f" in args:
                info = {"format_id": "hls-1080", "formats": _E16_FORMATS}
            else:
                info = {"id": "e16", "title": "E16", "duration": 2, "webpage_url": args[-1]}
            return CommandResult(tuple(args), 0, json.dumps(info), "")
        self.downloads.append(args)
        template = args[args.index("-o") + 1]
        path = Path(template.replace("%(ext)s", "mp4").replace("%%", "%"))
        path.write_bytes(b"yt-dlp silent" if self.silent else b"yt-dlp audio")
        return CommandResult(tuple(args), 0, f"{path}\n", "")

    @staticmethod
    def _has_audio(path: Path) -> bool:
        return path.read_bytes() != b"yt-dlp silent"

    def probe(self, path, *_args, **_kwargs) -> MediaInfo:
        content = Path(path).read_bytes()
        size = (1920, 1080)
        if content.startswith(b"burned "):
            width, height = content.removeprefix(b"burned ").decode().split("x")
            size = (int(width), int(height))
        return _media_info(Path(path), has_audio=self._has_audio(Path(path)), size=size)

    @staticmethod
    def burn(_media, _subtitles, output, **kwargs) -> Path:
        # 成品画幅照真实约定：有缩放时是 `output_dimensions`，否则与源相同；媒体 QA 会比对它。
        width, height = kwargs.get("output_dimensions") or (1920, 1080)
        Path(output).write_bytes(f"burned {width}x{height}".encode())
        return Path(output)

    @staticmethod
    def measure(cues, *, video_width, video_height, options=None):
        widths = {}
        for cue in cues:
            widths[(cue.id, "target")] = (40, 492)
            widths[(cue.id, "source")] = (27, 492)
        return widths

    def __enter__(self) -> _StubbedRemote:
        self._stack = ExitStack()
        download = functools.partial(download_remote_media, runner=self.yt_dlp)
        for target in (
            "xvt.pipeline.transcription.remote.download_remote_media",
            "xvt.pipeline.burnin.download_remote_media",
        ):
            self._stack.enter_context(patch(target, new=download))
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


def _run(root: Path):
    source = root / "source.srt"
    source.write_text(_SOURCE_SRT, encoding="utf-8")
    translated = root / "translated.srt"
    translated.write_text(_TRANSLATED_SRT, encoding="utf-8")
    return run_workflow(
        WorkflowOptions(
            input=_URL,
            output=root / "work",
            subtitles=source,
            translation_subtitles=translated,
            target_language="zh-CN",
            burn=True,
            hardware_encoding=False,
        )
    )


def _only_job_file(root: Path) -> Path:
    (job_file,) = (root / "work" / "jobs").glob("*/job.json")
    return job_file


def _cli(*argv: str) -> int:
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        return main(list(argv))


class SilentRemoteDownloadWorkflowTest(unittest.TestCase):
    """方案测试 4 与 4c：两个下载入口都 fail closed，status 不推荐重试，continue 不重下。"""

    def _assert_no_retry(self, stub: _StubbedRemote, job_file: Path, *, stage: StageName) -> None:
        job = load_job(job_file)
        self.assertIs(job.stages[stage].status, StageStatus.FAILED)
        self.assertTrue((job.stages[stage].error or "").startswith(_MARKER))

        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIsNone(plan.primary_command)
        self.assertIn("丢弃了音轨", plan.reason)
        self.assertIn("本地文件", plan.reason)

        downloads_before = len(stub.downloads)
        stub.silent = False  # 即便这次 yt-dlp 能下到有声文件，continue 也必须在下载之前拒绝
        self.assertEqual(_cli("continue", str(job_file)), 3)
        self.assertEqual(len(stub.downloads), downloads_before)
        self.assertEqual(build_recovery_plan(job_file).category, "manual_fix")

    def test_run_with_subtitles_and_burn_fails_closed_at_acquire(self) -> None:
        """红先：旧代码一路静默跑完，交出无声的烧录成品。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with _StubbedRemote() as stub:
                with self.assertRaises(DependencyError) as raised:
                    _run(root)
                self.assertEqual(raised.exception.category, "source_audio_missing")
                self.assertEqual(len(stub.downloads), 1)

                job_file = _only_job_file(root)
                job = load_job(job_file)
                self.assertIsNone(valid_artifact_path(job, "burned_video"))
                self.assertIsNone(valid_artifact_path(job, "source_video"))
                self.assertFalse((job_file.parent / "artifacts" / "burned.mp4").exists())
                self.assertFalse((job_file.parent / "input" / "source.mp4").exists())
                self._assert_no_retry(stub, job_file, stage=StageName.ACQUIRE)

    def test_burn_leg_redownload_fails_closed_at_render(self) -> None:
        """红先（4c）：E12「三步重新下载」那条入口，补下载记到 RENDER FAILED。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with _StubbedRemote() as stub:
                stub.silent = False
                job_file = _run(root).job_file
                self.assertEqual(build_recovery_plan(job_file).category, "complete")
                source = valid_artifact_path(load_job(job_file), "source_video")
                assert source is not None
                self.assertEqual(_cli("set-max-resolution", str(job_file), "720"), 0)
                source.unlink()
                self.assertEqual(build_recovery_plan(job_file).category, "retryable")

                stub.silent = True
                self.assertEqual(_cli("continue", str(job_file)), 3)
                self.assertEqual(len(stub.downloads), 2)
                job = load_job(job_file)
                self.assertIsNotNone(valid_artifact_path(job, "source_cues"))
                self.assertIsNone(valid_artifact_path(job, "source_video"))
                self.assertFalse((job_file.parent / "input" / "video" / "source.mp4").exists())
                self._assert_no_retry(stub, job_file, stage=StageName.RENDER)

    def test_marker_with_translation_steps_still_routes_to_manual_fix(self) -> None:
        """`continue` 只要谓词命中就拒绝，所以计划里多出翻译步骤时 status 也不能推荐它。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with _StubbedRemote() as stub:
                stub.silent = False
                job_file = _run(root).job_file
                source = valid_artifact_path(load_job(job_file), "source_video")
                assert source is not None
                self.assertEqual(_cli("set-max-resolution", str(job_file), "720"), 0)
                source.unlink()
                stub.silent = True
                self.assertEqual(_cli("continue", str(job_file)), 3)

            translated_cues = valid_artifact_path(load_job(job_file), "translated_cues")
            assert translated_cues is not None
            translated_cues.write_text("[]", encoding="utf-8")  # checksum 失效
            job = load_job(job_file)
            self.assertIs(job.stages[StageName.RENDER].status, StageStatus.FAILED)
            plan = build_recovery_plan(job_file)
            self.assertTrue({"translate", "import_translation"} & set(plan.advance_steps))
            self.assertEqual(plan.category, "manual_fix")
            self.assertIsNone(plan.primary_command)


if __name__ == "__main__":
    unittest.main()
