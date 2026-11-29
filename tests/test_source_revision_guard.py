"""T7：源侧修订在源 cue 重新生成前的守卫。

源 cue 有登记、文件却丢失或 checksum 失效时，``continue`` / ``resume`` 会重新生成源 cue。
登记的若是源文修订（``source_review_revision``）或重分段（``translation_resegmentation``）
之后的版本，重新生成只能得到修订前的基线：修订被静默回退，再拿回退后的文本付费重译。

本文件钉住的行为（方案 docs/SOURCE_REVISION_REGEN_GUARD_PLAN.md「验证」1–7、9）：

- 唯一只读谓词 ``pipeline.common.source_revisions_at_risk`` 的判据与原因文案；
- ``continue`` / ``resume`` 在重新生成**之前**拒绝（退出码 2，Job 一个字节不改）；
- ``status`` 归 ``manual_fix`` 并推荐 ``drop-source-revisions``，与 E16、
  ``source_rebuild_requested`` 的先后顺序；
- ``batch-continue`` 不推进命中条目；
- 显式放弃命令 ``xvt drop-source-revisions`` 的前提、动作与之后五类 Job 的重新生成。

桩只替掉 ffprobe、ffmpeg、ASR、翻译 API 与 yt-dlp：转写、登记、stage 推进与翻译收尾全部
走真实路径。

**红先**：新命令一律经 ``xvt.cli.main`` 调用，并由 ``_cli`` 把 argparse 的 ``SystemExit``
折成返回码；谓词经 ``_at_risk`` 取 ``getattr``。旧代码上命令不存在 / 谓词不存在时，失败
落在 ``assertEqual`` / ``assertTrue`` 上（AssertionError），而不是 ImportError 或
argparse 退出。
"""

from __future__ import annotations

import json
import shlex
import tempfile
import unittest
from collections.abc import Callable
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import xvt.pipeline.common
from xvt.batch import continue_batch, run_batch
from xvt.cli import main
from xvt.download import RemoteMediaInfo
from xvt.errors import SOURCE_AUDIO_MISSING_MARKER, SourceAudioMissingError, UserInputError
from xvt.events import Event, EventType
from xvt.job_store import get_job_file, load_job, save_job
from xvt.media import MediaInfo
from xvt.models import Artifact, Job, StageName, StageStatus, Transcript, Word
from xvt.pipeline import (
    apply_source_review_fixes,
    prepare_source_review,
    rebuild_source,
    resegment_translation,
    resume_job,
    run_local_transcription,
    run_remote_transcription,
    run_subtitle_transcription,
)
from xvt.pipeline.common import artifact_checksum_for, load_cues
from xvt.process import CommandResult
from xvt.recovery import build_recovery_plan, file_checksum, valid_artifact_path
from xvt.workflow import WorkflowOptions, continue_workflow
from xvt.workflow_config import WorkflowConfig, set_workflow_config

_ORIGINAL = Transcript(language="en", engine="mlx", words=(Word("Hello.", 1000, 1800, 0.9),))
_REGENERATED = Transcript(language="en", engine="mlx", words=(Word("Goodbye.", 3000, 4350, 0.9),))
_API_ENV = {"XVT_TRANSLATION_API_KEY": "secret"}
_REMOTE_URL = "https://youtu.be/abc"
_NO_CALL = "must not be called before the guard refuses"


def _media_info(media: Path) -> MediaInfo:
    return MediaInfo(
        path=str(media),
        duration_ms=5000,
        size_bytes=5,
        format_name="mp4",
        width=1920,
        height=1080,
        frame_rate=30.0,
        video_codec="h264",
        audio_codec="aac",
        has_video=True,
        has_audio=True,
    )


def _run_ffmpeg(args, **_kwargs):
    Path(args[-1]).write_bytes(b"audio")
    return CommandResult(tuple(args), 0, "", "")


def _asr(media: Path, transcribe: Any) -> ExitStack:
    stack = ExitStack()
    stack.enter_context(
        patch("xvt.pipeline.transcription.local.probe_media", return_value=_media_info(media))
    )
    stack.enter_context(
        patch("xvt.pipeline.transcription.local.run_command", side_effect=_run_ffmpeg)
    )
    stack.enter_context(patch("xvt.pipeline.transcription.local.transcribe_audio", transcribe))
    return stack


def _no_asr(media: Path) -> ExitStack:
    return _asr(media, MagicMock(side_effect=AssertionError(f"ASR {_NO_CALL}")))


def _remote(*, fail: bool) -> ExitStack:
    """yt-dlp 三处入口的替身。``fail`` 时任何一次调用都以 AssertionError 让测试变红。"""

    def download_subtitles(_url, output_directory, **_kwargs):
        path = Path(output_directory) / "source.en.srt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello.\n", encoding="utf-8")
        return path

    stack = ExitStack()
    remote_info = RemoteMediaInfo("abc", "Example", 5_000, _REMOTE_URL, ("en",), ())
    tripwire = AssertionError(f"yt-dlp {_NO_CALL}")
    stack.enter_context(
        patch(
            "xvt.pipeline.transcription.remote.inspect_remote",
            **({"side_effect": tripwire} if fail else {"return_value": remote_info}),
        )
    )
    stack.enter_context(
        patch(
            "xvt.pipeline.transcription.remote.download_remote_subtitles",
            side_effect=tripwire if fail else download_subtitles,
        )
    )
    stack.enter_context(
        patch(
            "xvt.pipeline.transcription.remote.download_remote_media",
            side_effect=AssertionError("media download must not run on the subtitle fast path"),
        )
    )
    return stack


def _cli(argv: list[str]) -> tuple[int, str, str]:
    """经真实 CLI 入口执行；argparse 的 SystemExit 折成返回码，让旧代码上的失败落在断言上。"""

    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as error:
            code = error.code if isinstance(error.code, int) else 2
    return code, stdout.getvalue(), stderr.getvalue()


def _events(stdout: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stdout.splitlines() if line.strip()]


def _invalidated(events: list[Event]) -> list[str]:
    return [
        event.data["kind"] for event in events if event.type == EventType.ARTIFACT_INVALIDATED.value
    ]


def _registered(job: Job, kind: str) -> bool:
    return any(artifact.kind == kind for artifact in job.artifacts)


def _revise_source(job_file: Path, text: str) -> None:
    template = prepare_source_review(job_file, [1])
    payload = json.loads(template.read_text(encoding="utf-8"))
    payload["items"][0]["text"] = text
    template.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    apply_source_review_fixes(job_file, template)


def _unlink(job_file: Path, *kinds: str) -> Path:
    job = load_job(job_file)
    first: Path | None = None
    for kind in kinds:
        path = valid_artifact_path(job, kind)
        assert path is not None, kind
        path.unlink()
        first = first or path
    assert first is not None
    return first


def _register_fake(job_file: Path, kind: str, payload: dict[str, Any]) -> None:
    """登记一份 checksum 有效的记录（谓词只看它在不在、有没有效）。"""

    job = load_job(job_file)
    path = get_job_file(job).parent / "artifacts" / f"{kind}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    job.artifacts = [item for item in job.artifacts if item.kind != kind]
    job.artifacts.append(Artifact(kind, str(path), file_checksum(path)))
    save_job(job)


def _drop_command(job_file: Path) -> str:
    return f"xvt drop-source-revisions {shlex.quote(str(job_file.resolve()))}"


class _Fixtures(unittest.TestCase):
    def _at_risk(self, job_file: Path) -> str | None:
        predicate: Callable[[Job], str | None] | None = getattr(
            xvt.pipeline.common, "source_revisions_at_risk", None
        )
        self.assertTrue(callable(predicate), "pipeline.common.source_revisions_at_risk 缺失")
        assert predicate is not None
        return predicate(load_job(job_file))

    def _local_job(
        self,
        root: Path,
        *,
        workflow: WorkflowConfig | None = None,
        transcript: Transcript = _ORIGINAL,
    ) -> Path:
        media = root / "input.mp4"
        media.write_bytes(b"video")
        with _asr(media, MagicMock(return_value=transcript)):
            job = run_local_transcription(media, root)
        if workflow is not None:
            set_workflow_config(job, workflow)
            save_job(job)
        return get_job_file(job)

    def _agent_job(self, root: Path, *, burn: bool = False) -> Path:
        return self._local_job(
            root, workflow=WorkflowConfig(target_language="zh-CN", provider="agent", burn=burn)
        )

    def _subtitle_job(self, root: Path) -> Path:
        source = root / "source.srt"
        source.write_text("1\n00:00:00,000 --> 00:00:01,500\nHello world.\n", encoding="utf-8")
        job = run_subtitle_transcription(source, root / "output", language="en")
        set_workflow_config(job, WorkflowConfig(target_language="zh-CN", provider="agent"))
        save_job(job)
        return get_job_file(job)

    def _user_subtitle_job(self, root: Path) -> Path:
        media = root / "input.mp4"
        media.write_bytes(b"video")
        subtitles = root / "user.srt"
        subtitles.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello.\n", encoding="utf-8")
        with _no_asr(media):
            job = run_local_transcription(media, root, subtitles=subtitles)
        set_workflow_config(job, WorkflowConfig(target_language="zh-CN", provider="agent"))
        save_job(job)
        return get_job_file(job)

    def _remote_job(self, root: Path) -> Path:
        with _remote(fail=False), _no_asr(root / "missing.mp4"):
            job = run_remote_transcription(
                _REMOTE_URL, root, youtube_subtitles=True, subtitle_language="en"
            )
        set_workflow_config(job, WorkflowConfig(target_language="zh-CN", provider="agent"))
        save_job(job)
        return get_job_file(job)

    def _resegmented_job(self, root: Path) -> Path:
        """与 test_workflow 的重分段跨命令用例同一构造：每个切点都违反行首禁则。"""

        words = tuple(
            Word(("" if index == 0 else " ") + token, index * 500, index * 500 + 400, 0.9)
            for index, token in enumerate(("This", "subtitle", "needs", "splitting"))
        )
        job_file = self._local_job(
            root,
            transcript=Transcript(language="en", engine="mlx", words=words),
            workflow=WorkflowConfig(
                target_language="zh-CN",
                provider="api",
                base_url="https://provider.example.com/v1",
                model="model-a",
            ),
        )
        with (
            patch.dict("os.environ", _API_ENV),
            patch("xvt.pipeline.translation.translate_batch", return_value={1: "ー" * 19}),
        ):
            self.assertEqual(continue_workflow(job_file).status, "completed")
        self.assertTrue(resegment_translation(job_file).changed)
        self.assertIsNotNone(valid_artifact_path(load_job(job_file), "translation_resegmentation"))
        return job_file


class SourceRevisionsAtRiskPredicateTest(_Fixtures):
    """验证 1：判据与原因文案。"""

    def test_hits_after_source_revision_and_names_costs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = self._agent_job(Path(directory), burn=True)
            _revise_source(job_file, "Hello there.")
            self.assertIsNone(self._at_risk(job_file), "源 cue 仍有效时什么都不会丢")
            lost = _unlink(job_file, "source_cues")

            reason = self._at_risk(job_file)

        assert reason is not None
        self.assertIn("源文人工修订（source_review_revision）", reason)
        self.assertNotIn("translation_resegmentation", reason)
        self.assertIn(str(lost), reason)
        self.assertIn("全部译文需要重新翻译（API 模式付费，Agent 模式重新回填）", reason)
        self.assertIn("烧录成品需要重新烧录", reason)
        self.assertIn(f"首选把备份放回 {lost}", reason)
        self.assertNotIn("translation_review_revision", reason)
        self.assertNotIn("drop-source-revisions", reason, "谓词只给原因，不给导航命令")

    def test_job_without_target_language_or_burn_omits_those_costs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = self._local_job(Path(directory))  # 原子 Job：没有目标语言、没有烧录
            _revise_source(job_file, "Hello there.")
            _unlink(job_file, "source_cues")

            reason = self._at_risk(job_file)

        assert reason is not None
        self.assertIn("source_review_revision", reason)
        self.assertNotIn("重新翻译", reason)
        self.assertNotIn("重新烧录", reason)

    def test_workflow_without_burn_omits_reburn(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = self._agent_job(Path(directory))
            _revise_source(job_file, "Hello there.")
            _unlink(job_file, "source_cues")

            reason = self._at_risk(job_file)

        assert reason is not None
        self.assertIn("重新翻译", reason)
        self.assertNotIn("重新烧录", reason)

    def test_names_translation_review_revision_only_when_it_is_valid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = self._agent_job(Path(directory))
            _revise_source(job_file, "Hello there.")
            _register_fake(job_file, "translation_review_revision", {"scope": "translation"})
            _unlink(job_file, "source_cues")

            reason = self._at_risk(job_file)

        assert reason is not None
        self.assertIn("译文人工修订（translation_review_revision）也会随之失效", reason)

    def test_none_when_source_cues_lost_without_revision_records(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = self._agent_job(Path(directory))
            _unlink(job_file, "source_cues")

            self.assertIsNone(self._at_risk(job_file))

    def test_none_when_revision_targets_another_source_cues_checksum(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = self._agent_job(Path(directory))
            _revise_source(job_file, "Hello there.")
            job = load_job(job_file)
            record = valid_artifact_path(job, "source_review_revision")
            assert record is not None
            data = json.loads(record.read_text(encoding="utf-8"))
            data["reviewed_source_cues_checksum"] = "0" * 64
            _register_fake(job_file, "source_review_revision", data)
            _unlink(job_file, "source_cues")

            self.assertIsNone(self._at_risk(job_file))

    def test_hits_after_resegmentation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = self._resegmented_job(Path(directory))
            _unlink(job_file, "source_cues")

            reason = self._at_risk(job_file)

        assert reason is not None
        self.assertIn("重分段（translation_resegmentation）", reason)
        self.assertNotIn("source_review_revision", reason)

    def test_translation_review_revision_alone_does_not_trigger(self) -> None:
        """A2 回归：只有译文人工修订时不拦——words 有效时重新生成逐字节相同，它不会丢。"""

        with tempfile.TemporaryDirectory() as directory:
            job_file = self._agent_job(Path(directory))
            _register_fake(job_file, "translation_review_revision", {"scope": "translation"})
            _unlink(job_file, "source_cues")

            self.assertIsNone(self._at_risk(job_file))

    def test_rebuild_source_clears_the_registration_before_resume(self) -> None:
        """``rebuild-source`` 在调 ``resume_job`` 之前已摘掉登记：守卫不得拦住显式重建。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._local_job(root)
            _revise_source(job_file, "Hello there.")
            _unlink(job_file, "source_cues", "word_transcript")
            self.assertIsNotNone(self._at_risk(job_file))

            with _asr(root / "input.mp4", MagicMock(return_value=_REGENERATED)):
                rebuild_source(job_file, strategy="asr")

            self.assertIsNone(self._at_risk(job_file))
            job = load_job(job_file)
            self.assertIsNotNone(valid_artifact_path(job, "source_cues"))
            self.assertFalse(_registered(job, "source_review_revision"))


class ContinueAndResumeRefuseTest(_Fixtures):
    """验证 2、3：在重新生成之前拒绝，Job 一个字节不改。"""

    def _assert_continue_refused(self, job_file: Path, guards: ExitStack) -> None:
        reason = self._at_risk(job_file)
        assert reason is not None
        before = job_file.read_bytes()
        events: list[Event] = []
        with guards, self.assertRaises(UserInputError) as raised:
            continue_workflow(job_file, event_sink=events.append)

        self.assertEqual(raised.exception.exit_code, 2)
        message = str(raised.exception)
        self.assertTrue(message.startswith(reason), message)
        self.assertIn(_drop_command(job_file), message)
        self.assertEqual(job_file.read_bytes(), before)
        # 只有起止两条：没有 stage、artifact 或下载事件，即没有任何 set_stage 发生。
        self.assertEqual(
            [event.type for event in events],
            [EventType.WORKFLOW_STARTED.value, EventType.WORKFLOW_FAILED.value],
        )
        # 原因部分与 status 逐字相同。
        self.assertTrue(build_recovery_plan(job_file).reason.startswith(reason))

    def test_continue_refuses_local_asr_job(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._agent_job(root)
            _revise_source(job_file, "Hello there.")
            _unlink(job_file, "source_cues", "word_transcript")

            self._assert_continue_refused(job_file, _no_asr(root / "input.mp4"))

    def test_continue_refuses_remote_platform_subtitle_job(self) -> None:
        """远程 Job 缺转写 checkpoint 时 continue 直接调 resume_remote_transcription，
        不经 resume_job：只在 resume_job 加守卫的实现会让这条静默重新下载并重新生成。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._remote_job(root)
            self.assertEqual(continue_workflow(job_file).status, "awaiting_input")
            _revise_source(job_file, "Hello there.")
            job = load_job(job_file)
            self.assertIsNone(valid_artifact_path(job, "word_transcript"))
            self.assertIsNone(valid_artifact_path(job, "normalized_audio"))
            _unlink(job_file, "source_cues")

            self._assert_continue_refused(job_file, _remote(fail=True))

    def test_continue_cli_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._agent_job(root)
            _revise_source(job_file, "Hello there.")
            _unlink(job_file, "source_cues", "word_transcript")
            before = job_file.read_bytes()

            with _no_asr(root / "input.mp4"):
                code, _stdout, stderr = _cli(["continue", str(job_file)])

            self.assertEqual(code, 2)
            self.assertIn("drop-source-revisions", stderr)
            self.assertEqual(job_file.read_bytes(), before)

    def test_resume_refuses_atomic_job(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._local_job(root)
            _revise_source(job_file, "Hello there.")
            _unlink(job_file, "source_cues", "word_transcript")
            reason = self._at_risk(job_file)
            assert reason is not None
            before = job_file.read_bytes()
            events: list[Event] = []

            with _no_asr(root / "input.mp4"), self.assertRaises(UserInputError) as raised:
                resume_job(job_file, event_sink=events.append)

            self.assertTrue(str(raised.exception).startswith(reason))
            self.assertIn(_drop_command(job_file), str(raised.exception))
            self.assertEqual(job_file.read_bytes(), before)
            self.assertEqual(events, [])
            self.assertTrue(build_recovery_plan(job_file).reason.startswith(reason))

    def test_resume_refuses_subtitle_job_and_cli_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = self._subtitle_job(Path(directory))
            _revise_source(job_file, "Hello there.")
            _unlink(job_file, "source_cues")
            before = job_file.read_bytes()

            code, _stdout, stderr = _cli(["resume", str(job_file)])

            self.assertEqual(code, 2)
            self.assertIn("drop-source-revisions", stderr)
            self.assertEqual(job_file.read_bytes(), before)


class StatusNavigationTest(_Fixtures):
    """验证 4：status 与 continue / resume 逐条对得上。"""

    def _assert_t7_manual_fix(self, job_file: Path) -> None:
        reason = self._at_risk(job_file)
        assert reason is not None
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertEqual(plan.primary_command, _drop_command(job_file))
        self.assertTrue(plan.reason.startswith(reason))

    def test_hit_is_manual_fix_with_drop_command(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = self._agent_job(Path(directory))
            _revise_source(job_file, "Hello there.")
            _unlink(job_file, "source_cues", "word_transcript")

            self._assert_t7_manual_fix(job_file)

    def test_hit_outranks_source_rebuild_requested(self) -> None:
        """B1：做过 rebuild-source 的 Job 再修订、再丢源 cue，不得推荐 rebuild-source。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._local_job(root)
            with _asr(root / "input.mp4", MagicMock(return_value=_ORIGINAL)):
                rebuild_source(job_file, strategy="asr")
            self.assertIs(load_job(job_file).config.get("source_rebuild_requested"), True)
            _revise_source(job_file, "Hello there.")
            _unlink(job_file, "source_cues")

            self._assert_t7_manual_fix(job_file)

    def test_hit_speaks_for_user_subtitles_without_transcription_checkpoint(self) -> None:
        """A1：本地媒体加用户源字幕、没有转写 checkpoint 的 Job 也要出声。"""

        with tempfile.TemporaryDirectory() as directory:
            job_file = self._user_subtitle_job(Path(directory))
            job = load_job(job_file)
            self.assertIsNone(valid_artifact_path(job, "word_transcript"))
            self.assertIsNone(valid_artifact_path(job, "normalized_audio"))
            _revise_source(job_file, "Hello there.")
            _unlink(job_file, "source_cues")

            self._assert_t7_manual_fix(job_file)

    def test_source_audio_missing_wins_inside_the_branch(self) -> None:
        """A2：resumable 与 E16 同时成立时给 E16，与 continue 的判定顺序一致。"""

        with tempfile.TemporaryDirectory() as directory:
            job_file = self._agent_job(Path(directory))
            _revise_source(job_file, "Hello there.")
            _unlink(job_file, "source_cues")  # words 还在：resumable
            job = load_job(job_file)
            record = job.stages[StageName.ACQUIRE]
            record.status = StageStatus.FAILED
            record.error = f"{SOURCE_AUDIO_MISSING_MARKER} downloaded video has no audio"
            save_job(job)
            self.assertIsNotNone(self._at_risk(job_file))

            plan = build_recovery_plan(job_file)
            self.assertEqual(plan.category, "manual_fix")
            self.assertIsNone(plan.primary_command)
            self.assertIn("没有音轨", plan.reason)
            with self.assertRaises(SourceAudioMissingError):
                continue_workflow(job_file)


class BatchContinueTest(_Fixtures):
    """验证 5：命中的条目不推进、标为 failed。"""

    def test_hit_item_is_not_advanced(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inputs = root / "inputs"
            inputs.mkdir()
            (inputs / "source.srt").write_text(
                "1\n00:00:00,000 --> 00:00:01,500\nHello world.\n", encoding="utf-8"
            )
            waiting = run_batch(
                inputs,
                WorkflowOptions(
                    input="",
                    output=root / "output",
                    language="en",
                    target_language="zh-CN",
                    provider="agent",
                ),
            )
            report = json.loads(waiting.batch_file.read_text(encoding="utf-8"))
            job_file = Path(report["items"][0]["job_file"])
            _revise_source(job_file, "Hello there.")
            _unlink(job_file, "source_cues")
            before = job_file.read_bytes()

            with patch(
                "xvt.batch.continue_workflow", side_effect=AssertionError(f"continue {_NO_CALL}")
            ):
                result = continue_batch(waiting.batch_file)

            report = json.loads(waiting.batch_file.read_text(encoding="utf-8"))
            self.assertEqual(report["items"][0]["status"], "failed")
            self.assertEqual(report["items"][0]["recovery_plan"]["category"], "manual_fix")
            self.assertEqual(result.failed, 1)
            self.assertEqual(job_file.read_bytes(), before)


class DropSourceRevisionsCommandTest(_Fixtures):
    """验证 6、7：放弃命令的前提、动作，以及放弃后逐类重新生成。"""

    def _drop(self, job_file: Path) -> list[dict[str, Any]]:
        code, stdout, stderr = _cli(["drop-source-revisions", str(job_file), "--events-jsonl"])
        self.assertEqual(code, 0, stderr)
        self.assertIsNone(self._at_risk(job_file))
        return _events(stdout)

    def test_rejects_when_nothing_is_at_risk(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = self._agent_job(Path(directory))
            _revise_source(job_file, "Hello there.")
            before = job_file.read_bytes()

            code, _stdout, stderr = _cli(["drop-source-revisions", str(job_file)])
            self.assertEqual(code, 2)
            self.assertIn("source_cues is still checksum-valid", stderr)
            self.assertEqual(job_file.read_bytes(), before)

            _unlink(job_file, "source_cues")
            _register_fake(job_file, "source_review_revision", {"scope": "source"})
            code, _stdout, stderr = _cli(["drop-source-revisions", str(job_file)])
            self.assertEqual(code, 2)
            self.assertIn("no valid source-side revision record", stderr)

    def test_drops_only_the_two_records_in_one_write(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = self._resegmented_job(Path(directory))
            _revise_source(job_file, "Hello there.")
            # 源文修订会摘掉重分段记录；补登一份，让两种记录同时在场。
            _register_fake(job_file, "translation_resegmentation", {"changed": True})
            _unlink(job_file, "source_cues")
            job = load_job(job_file)
            records = {
                kind: Path(next(item.path for item in job.artifacts if item.kind == kind))
                for kind in ("source_review_revision", "translation_resegmentation")
            }
            kept = [
                (item.kind, item.path, item.checksum)
                for item in job.artifacts
                if item.kind not in records
            ]
            stages = {name: record.status for name, record in job.stages.items()}
            config = json.dumps(job.config, sort_keys=True)
            source_checksum = artifact_checksum_for(job, "source_cues")

            with patch("xvt.pipeline.revision.save_job", wraps=save_job) as saved:
                events = self._drop(job_file)

            self.assertEqual(saved.call_count, 1)
            job = load_job(job_file)
            self.assertEqual(
                [(item.kind, item.path, item.checksum) for item in job.artifacts], kept
            )
            self.assertEqual(artifact_checksum_for(job, "source_cues"), source_checksum)
            self.assertEqual({name: r.status for name, r in job.stages.items()}, stages)
            self.assertEqual(json.dumps(job.config, sort_keys=True), config)
            for path in records.values():
                self.assertTrue(path.is_file(), "放弃只摘登记，不删文件")
            invalidated = [
                (event["data"]["kind"], event["data"]["path"])
                for event in events
                if event["type"] == EventType.ARTIFACT_INVALIDATED.value
            ]
            self.assertEqual(
                sorted(invalidated), sorted((kind, str(path)) for kind, path in records.items())
            )
            self.assertEqual(
                {event["type"] for event in events},
                {EventType.ARTIFACT_INVALIDATED.value, EventType.CLI_COMPLETED.value},
            )
            plan = build_recovery_plan(job_file)
            self.assertNotEqual(plan.primary_command, _drop_command(job_file))
            self.assertNotIn("source_review_revision", plan.reason)

    def _continue_regenerates(self, job_file: Path, guards: ExitStack) -> list[Event]:
        events: list[Event] = []
        with guards:
            result = continue_workflow(job_file, event_sink=events.append)
        self.assertEqual(result.status, "awaiting_input")
        job = load_job(job_file)
        self.assertIsNotNone(valid_artifact_path(job, "source_cues"))
        self.assertFalse(_registered(job, "source_review_revision"))
        batches = valid_artifact_path(job, "translation_batches")
        assert batches is not None
        self.assertNotIn("Hello there.", batches.read_text(encoding="utf-8"))
        return events

    def test_local_asr_source_revision_regenerates_after_drop(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._agent_job(root)
            _revise_source(job_file, "Hello there.")
            self.assertEqual(continue_workflow(job_file).status, "awaiting_input")
            _unlink(job_file, "source_cues", "word_transcript")
            self._drop(job_file)

            events = self._continue_regenerates(
                job_file, _asr(root / "input.mp4", MagicMock(return_value=_REGENERATED))
            )

            self.assertIn("translation_batches", _invalidated(events))
            source = load_cues(valid_artifact_path(load_job(job_file), "source_cues"))
            self.assertEqual([cue.source_text for cue in source], ["Goodbye."])

    def test_local_asr_resegmentation_regenerates_after_drop(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._resegmented_job(root)
            words = tuple(
                Word(("" if index == 0 else " ") + token, index * 500, index * 500 + 400, 0.9)
                for index, token in enumerate(("This", "subtitle", "needs", "splitting"))
            )
            # 先把重分段后的两条 cue 翻完，让旧译文在场，才看得出重新生成时它被失效。
            with (
                patch.dict("os.environ", _API_ENV),
                patch("xvt.pipeline.translation.translate_batch", return_value={1: "短", 2: "句"}),
            ):
                self.assertEqual(continue_workflow(job_file).status, "completed")
            self.assertIsNotNone(valid_artifact_path(load_job(job_file), "translated_cues"))
            _unlink(job_file, "source_cues", "word_transcript")
            self._drop(job_file)

            events: list[Event] = []
            with (
                _asr(
                    root / "input.mp4",
                    MagicMock(return_value=Transcript(language="en", engine="mlx", words=words)),
                ),
                patch.dict("os.environ", _API_ENV),
                patch("xvt.pipeline.translation.translate_batch", return_value={1: "短句"}),
            ):
                result = continue_workflow(job_file, event_sink=events.append)

            job = load_job(job_file)
            self.assertEqual(result.status, "completed")
            self.assertFalse(_registered(job, "translation_resegmentation"))
            self.assertEqual(len(load_cues(valid_artifact_path(job, "source_cues"))), 1)
            self.assertIn("translated_cues", _invalidated(events))

    def test_subtitle_only_source_revision_regenerates_after_drop(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file = self._subtitle_job(Path(directory))
            _revise_source(job_file, "Hello there.")
            self.assertEqual(continue_workflow(job_file).status, "awaiting_input")
            _unlink(job_file, "source_cues")
            self._drop(job_file)

            events = self._continue_regenerates(job_file, ExitStack())

            self.assertIn("translation_batches", _invalidated(events))
            batches = valid_artifact_path(load_job(job_file), "translation_batches")
            assert batches is not None
            self.assertIn("Hello world.", batches.read_text(encoding="utf-8"))

    def test_user_subtitles_source_revision_regenerates_after_drop(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._user_subtitle_job(root)
            _revise_source(job_file, "Hello there.")
            self.assertEqual(continue_workflow(job_file).status, "awaiting_input")
            _unlink(job_file, "source_cues")
            self._drop(job_file)

            events = self._continue_regenerates(job_file, _no_asr(root / "input.mp4"))

            self.assertIn("translation_batches", _invalidated(events))
            source = load_cues(valid_artifact_path(load_job(job_file), "source_cues"))
            self.assertEqual([cue.source_text for cue in source], ["Hello."])

    def test_remote_platform_subtitles_source_revision_regenerates_after_drop(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._remote_job(root)
            _revise_source(job_file, "Hello there.")
            self.assertEqual(continue_workflow(job_file).status, "awaiting_input")
            _unlink(job_file, "source_cues")
            self._drop(job_file)

            events = self._continue_regenerates(job_file, _remote(fail=False))

            self.assertIn("translation_batches", _invalidated(events))
            source = load_cues(valid_artifact_path(load_job(job_file), "source_cues"))
            self.assertEqual([cue.source_text for cue in source], ["Hello."])

    def test_subtitle_only_without_input_copy_points_to_backup(self) -> None:
        """重新生成需要的输入不全时，放弃前的原因把放回备份列为出口，放弃后如实写明会失败。"""

        with tempfile.TemporaryDirectory() as directory:
            job_file = self._subtitle_job(Path(directory))
            _revise_source(job_file, "Hello there.")
            lost = _unlink(job_file, "source_cues", "input_subtitles")
            reason = self._at_risk(job_file)
            assert reason is not None
            self.assertIn(f"首选把备份放回 {lost}", reason)
            self.assertIn("唯一能走通的出口", reason)

            code, stdout, stderr = _cli(["drop-source-revisions", str(job_file)])

            self.assertEqual(code, 0, stderr)
            self.assertIn("source_review_revision", stdout)
            self.assertIn("文件保留在原处", stdout)
            self.assertIn(f"xvt continue {shlex.quote(str(job_file.resolve()))}", stdout)
            self.assertIn("此时只能从备份恢复", stdout)
            with self.assertRaises(ValueError):
                continue_workflow(job_file)

    def test_atomic_job_next_step_is_resume(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._local_job(root)
            _revise_source(job_file, "Hello there.")
            _unlink(job_file, "source_cues", "word_transcript")

            code, stdout, stderr = _cli(["drop-source-revisions", str(job_file)])

            self.assertEqual(code, 0, stderr)
            self.assertIn(f"xvt resume {shlex.quote(str(job_file.resolve()))}", stdout)
            with _asr(root / "input.mp4", MagicMock(return_value=_REGENERATED)):
                resume_job(job_file)
            source = load_cues(valid_artifact_path(load_job(job_file), "source_cues"))
            self.assertEqual([cue.source_text for cue in source], ["Goodbye."])


class UnchangedBehaviorTest(_Fixtures):
    """验证 9：没有源侧修订时，源 cue 丢失后 continue 照旧重新生成。"""

    def test_translation_review_revision_alone_still_regenerates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file = self._agent_job(root)
            self.assertEqual(continue_workflow(job_file).status, "awaiting_input")
            _register_fake(job_file, "translation_review_revision", {"scope": "translation"})
            _unlink(job_file, "source_cues")  # words 有效：逐字节相同地重切

            with _no_asr(root / "input.mp4"):
                result = continue_workflow(job_file)

            job = load_job(job_file)
            self.assertEqual(result.status, "awaiting_input")
            self.assertIsNotNone(valid_artifact_path(job, "source_cues"))
            self.assertIsNotNone(valid_artifact_path(job, "translation_review_revision"))


if __name__ == "__main__":
    unittest.main()
