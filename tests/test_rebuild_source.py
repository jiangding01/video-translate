"""Tests for rebuilding an existing Job's source timeline with ASR."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from ffmpeg_support import MEDIA_TOOLS_REQUIREMENT, make_lavfi_media, media_tools_available

import xvt.job_store
import xvt.pipeline.common
from xvt.cli import main
from xvt.errors import UserInputError
from xvt.job_store import create_job, get_job_file, load_job, save_job
from xvt.media import MediaInfo
from xvt.models import Artifact, StageName, StageStatus, Transcript, Word
from xvt.pipeline import rebuild_source
from xvt.recovery import build_recovery_plan, file_checksum, valid_artifact_path
from xvt.segment import segment_transcript, segmentation_config_for_preset
from xvt.workflow import continue_workflow


class RebuildSourceTest(unittest.TestCase):
    def _media_info(self, media: Path) -> MediaInfo:
        return MediaInfo(
            str(media),
            5_000,
            media.stat().st_size,
            "mp4",
            1920,
            1080,
            30.0,
            "h264",
            "aac",
            True,
            True,
        )

    def _transcript(self) -> Transcript:
        return Transcript("en", "mlx", (Word("Hello.", 0, 900, 0.9),))

    def _add_artifact(self, job, artifacts: Path, kind: str, content: str = "{}") -> None:
        path = artifacts / f"{kind}.json"
        path.write_text(content, encoding="utf-8")
        job.artifacts.append(Artifact(kind, str(path), file_checksum(path)))

    def _job_with_checkpoints(self, root: Path, *, with_words: bool) -> tuple[Path, Path]:
        media = root / "input.mp4"
        media.write_bytes(b"video")
        job = create_job(
            str(media),
            root / "output",
            {
                "engine": "mlx",
                "source_language": "en",
                "segmentation_preset": "compact",
                "source_strategy": "auto",
            },
        )
        artifacts = get_job_file(job).parent / "artifacts"
        artifacts.mkdir()
        media_path = artifacts / "media.json"
        media_path.write_text(json.dumps(asdict(self._media_info(media))), encoding="utf-8")
        job.artifacts.append(Artifact("media_info", str(media_path), file_checksum(media_path)))
        if with_words:
            words = artifacts / "words.json"
            words.write_text(json.dumps(asdict(self._transcript())), encoding="utf-8")
            job.artifacts.append(Artifact("word_transcript", str(words), file_checksum(words)))
        else:
            audio = artifacts / "audio.wav"
            audio.write_bytes(b"audio")
            job.artifacts.append(Artifact("normalized_audio", str(audio), file_checksum(audio)))
        return save_job(job), artifacts

    def test_reuses_words_with_persisted_preset_and_invalidates_downstream(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file, artifacts = self._job_with_checkpoints(Path(directory), with_words=True)
            job = load_job(job_file)
            for kind in (
                "source_candidate_qa",
                "source_cues",
                "source_selection",
                "source_srt",
                "subtitle_qa",
                "translation_resegmentation",
                "translated_cues",
                "translated_srt",
                "bilingual_srt",
                "bilingual_ass",
                "preview_ass",
                "preview_video",
                "burned_video",
                "burn_fingerprint",
                "media_qa",
            ):
                self._add_artifact(job, artifacts, kind)
            self._add_artifact(job, artifacts, "input_translation_subtitles")
            save_job(job)

            with (
                patch("xvt.pipeline.transcription.local.transcribe_audio") as transcribe,
                patch(
                    "xvt.pipeline.transcription.local.segment_transcript", wraps=segment_transcript
                ) as segment,
            ):
                rebuild_source(job_file, strategy="asr")

            rebuilt = load_job(job_file)
            artifact_kinds = {artifact.kind for artifact in rebuilt.artifacts}
            transcribe.assert_not_called()
            self.assertEqual(segment.call_args.args[1], segmentation_config_for_preset("compact"))
            self.assertEqual(rebuilt.config["source_strategy"], "asr")
            selection = next(item for item in rebuilt.artifacts if item.kind == "source_selection")
            selection_data = json.loads(Path(selection.path).read_text(encoding="utf-8"))
            self.assertEqual(selection_data["reason"], "forced_asr")
            self.assertIn("input_translation_subtitles", artifact_kinds)
            self.assertFalse(
                {
                    "source_candidate_qa",
                    "translation_resegmentation",
                    "translated_cues",
                    "preview_video",
                    "burn_fingerprint",
                }
                & artifact_kinds
            )

    def test_falls_back_to_asr_from_normalized_audio(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file, _ = self._job_with_checkpoints(root, with_words=False)
            (root / "input.mp4").unlink()
            with patch(
                "xvt.pipeline.transcription.local.transcribe_audio", return_value=self._transcript()
            ) as transcribe:
                rebuild_source(job_file, strategy="asr")

        transcribe.assert_called_once()

    def test_reuses_words_when_original_local_media_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file, _ = self._job_with_checkpoints(root, with_words=True)
            (root / "input.mp4").unlink()

            with patch("xvt.pipeline.transcription.local.transcribe_audio") as transcribe:
                result = rebuild_source(job_file, strategy="asr")

            transcribe.assert_not_called()
            self.assertTrue(result.source_cues_path.is_file())
            self.assertTrue(result.selection_path.is_file())
            rebuilt = load_job(job_file)
            self.assertIs(rebuilt.stages[StageName.TRANSCRIBE].status, StageStatus.SUCCEEDED)
            self.assertIs(rebuilt.stages[StageName.NORMALIZE_AUDIO].status, StageStatus.SKIPPED)

    def test_remote_job_uses_remote_resume_when_no_local_checkpoint_exists(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job = create_job(
                "https://youtu.be/example", Path(directory), {"source_strategy": "auto"}
            )
            job_file = get_job_file(job)
            with patch("xvt.pipeline.transcription.resume.resume_remote_transcription") as remote:
                with self.assertRaisesRegex(RuntimeError, "required artifacts"):
                    rebuild_source(job_file, strategy="asr", cookies_from_browser="chrome")

        remote.assert_called_once_with(
            job_file,
            cookies_from_browser="chrome",
            proxy=None,
            event_sink=None,
        )

    def test_remote_job_reuses_downloaded_media_without_remote_inspection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = create_job(
                "https://youtu.be/example",
                root,
                {"engine": "mlx", "source_language": "en", "source_strategy": "auto"},
            )
            artifacts = get_job_file(job).parent / "artifacts"
            artifacts.mkdir()
            downloaded = artifacts / "downloaded.m4a"
            downloaded.write_bytes(b"audio")
            job.artifacts.append(
                Artifact("downloaded_media", str(downloaded), file_checksum(downloaded))
            )
            job.stages[StageName.INSPECT].status = StageStatus.FAILED
            job.stages[StageName.INSPECT].error = "old inspect failure"
            job.stages[StageName.ACQUIRE].status = StageStatus.FAILED
            job.stages[StageName.ACQUIRE].error = "old acquire failure"
            job_file = save_job(job)

            def create_audio(arguments, **_kwargs) -> None:
                Path(arguments[-1]).write_bytes(b"normalized")

            with (
                patch("xvt.pipeline.transcription.remote.inspect_remote") as inspect,
                patch("xvt.pipeline.transcription.remote.download_remote_media") as download,
                patch(
                    "xvt.pipeline.transcription.resume.probe_media",
                    return_value=self._media_info(downloaded),
                ),
                patch("xvt.pipeline.transcription.local.run_command", side_effect=create_audio),
                patch(
                    "xvt.pipeline.transcription.local.transcribe_audio",
                    return_value=self._transcript(),
                ),
            ):
                result = rebuild_source(job_file, strategy="asr")

            inspect.assert_not_called()
            download.assert_not_called()
            self.assertTrue(result.source_cues_path.is_file())
            rebuilt = load_job(job_file)
            self.assertIs(rebuilt.stages[StageName.INSPECT].status, StageStatus.SUCCEEDED)
            self.assertIs(rebuilt.stages[StageName.ACQUIRE].status, StageStatus.SUCCEEDED)
            self.assertIsNone(rebuilt.stages[StageName.ACQUIRE].error)

    def test_rejects_job_file_that_does_not_match_persisted_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file, _ = self._job_with_checkpoints(root, with_words=True)
            moved_job_file = root / "moved-job.json"
            moved_job_file.write_bytes(job_file.read_bytes())

            with self.assertRaisesRegex(ValueError, "persisted identity"):
                rebuild_source(moved_job_file, strategy="asr")

    def test_rejects_invalid_persisted_config_before_invalidating_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file, artifacts = self._job_with_checkpoints(root, with_words=True)
            job = load_job(job_file)
            job.config["segmentation_preset"] = "invalid"
            self._add_artifact(job, artifacts, "source_cues")
            self._add_artifact(job, artifacts, "translated_cues")
            save_job(job)

            with self.assertRaisesRegex(ValueError, "unknown segmentation preset"):
                rebuild_source(job_file, strategy="asr")

            artifact_kinds = {artifact.kind for artifact in load_job(job_file).artifacts}
            self.assertIn("source_cues", artifact_kinds)
            self.assertIn("translated_cues", artifact_kinds)

    def test_rejects_invalid_persisted_config_types_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file, artifacts = self._job_with_checkpoints(root, with_words=True)
            job = load_job(job_file)
            job.config["source_language"] = ["en"]
            self._add_artifact(job, artifacts, "source_cues")
            save_job(job)

            with self.assertRaisesRegex(ValueError, "source_language must be"):
                rebuild_source(job_file, strategy="asr")

            artifact_kinds = {artifact.kind for artifact in load_job(job_file).artifacts}
            self.assertIn("source_cues", artifact_kinds)

    def test_rejects_local_media_that_is_no_longer_available(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job = create_job(str(Path(directory) / "missing.mp4"), Path(directory), {})
            with self.assertRaisesRegex(ValueError, "available local media file"):
                rebuild_source(get_job_file(job), strategy="asr")

    def test_local_media_without_asr_checkpoint_is_reprobed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job = create_job(
                str(media),
                root / "output",
                {"engine": "mlx", "source_language": "en", "source_strategy": "auto"},
            )
            artifacts = get_job_file(job).parent / "artifacts"
            artifacts.mkdir()
            stale_media_info = artifacts / "media.json"
            stale_media_info.write_text(
                json.dumps(asdict(self._media_info(media))), encoding="utf-8"
            )
            job.artifacts.append(
                Artifact("media_info", str(stale_media_info), file_checksum(stale_media_info))
            )
            job_file = save_job(job)
            fresh_media_info = self._media_info(media)

            def create_audio(arguments, **_kwargs) -> None:
                Path(arguments[-1]).write_bytes(b"normalized")

            with (
                patch(
                    "xvt.pipeline.transcription.resume.probe_media",
                    return_value=fresh_media_info,
                ) as probe,
                patch("xvt.pipeline.transcription.local.run_command", side_effect=create_audio),
                patch(
                    "xvt.pipeline.transcription.local.transcribe_audio",
                    return_value=self._transcript(),
                ),
            ):
                rebuild_source(job_file, strategy="asr")

            probe.assert_called_once_with(media)

    def test_rejects_subtitle_only_job(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job = create_job("/tmp/source.srt", Path(directory), {"input_kind": "subtitle"})
            with self.assertRaisesRegex(ValueError, "subtitle-only jobs are unsupported"):
                rebuild_source(get_job_file(job), strategy="asr")

    def test_failure_does_not_leave_old_downstream_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            job_file, artifacts = self._job_with_checkpoints(Path(directory), with_words=True)
            job = load_job(job_file)
            for kind in ("translated_cues", "bilingual_ass", "preview_video", "burn_fingerprint"):
                self._add_artifact(job, artifacts, kind)
            save_job(job)

            with patch(
                "xvt.pipeline.transcription.shared.check_subtitles",
                side_effect=RuntimeError("qa failed"),
            ):
                with self.assertRaisesRegex(RuntimeError, "qa failed"):
                    rebuild_source(job_file, strategy="asr")

            artifact_kinds = {artifact.kind for artifact in load_job(job_file).artifacts}
            self.assertFalse(
                {"translated_cues", "bilingual_ass", "preview_video", "burn_fingerprint"}
                & artifact_kinds
            )

    def test_continue_remaps_retained_translation_without_workflow_source_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file, artifacts = self._job_with_checkpoints(root, with_words=True)
            original_translation = root / "original-translation.srt"
            original_translation.write_text(
                "1\n00:00:00,000 --> 00:00:00,900\n你好。\n",
                encoding="utf-8",
            )
            retained_translation = artifacts / "input-translation.srt"
            retained_translation.write_bytes(original_translation.read_bytes())

            job = load_job(job_file)
            job.config["workflow"] = {
                "target_language": "zh-CN",
                "burn": False,
            }
            job.artifacts.append(
                Artifact(
                    "input_translation_subtitles",
                    str(retained_translation),
                    file_checksum(retained_translation),
                )
            )
            save_job(job)
            original_translation.unlink()

            rebuild_source(job_file, strategy="asr")
            result = continue_workflow(job_file)

            rebuilt = load_job(job_file)
            artifact_kinds = {artifact.kind for artifact in rebuilt.artifacts}
            self.assertEqual(result.status, "completed")
            self.assertIn("translation_mapping", artifact_kinds)
            self.assertIn("translated_cues", artifact_kinds)

    def test_continue_refuses_retained_translation_that_misses_the_rebuilt_timeline(self) -> None:
        """重建后的源时间轴与已存译文对不上时，``continue`` 必须大声失败。

        cue 数恰好相等（这里 1v1）曾让按序硬配一路放行：译文**文本**错位不触碰
        时间轴、文本完整性、显示宽度任何一项确定性 QA，错译会进 ``bilingual.srt``
        并烧进成品。重建后的源 cue 没有任何人主张过与这份旧译文对应，等长在这里
        只是巧合。
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job_file, artifacts = self._job_with_checkpoints(root, with_words=True)
            # 已存副本停在 3.0–3.9s，而 words.json 只有 0–900ms 的一个词，
            # 重建出的源 cue 与它完全不相交。
            retained_translation = artifacts / "input-translation.srt"
            retained_translation.write_text(
                "1\n00:00:03,000 --> 00:00:03,900\n你好。\n",
                encoding="utf-8",
            )

            job = load_job(job_file)
            job.config["workflow"] = {"target_language": "zh-CN", "burn": False}
            job.artifacts.append(
                Artifact(
                    "input_translation_subtitles",
                    str(retained_translation),
                    file_checksum(retained_translation),
                )
            )
            save_job(job)

            rebuild_source(job_file, strategy="asr")

            with self.assertRaisesRegex(
                ValueError, "does not line up with the current source timeline"
            ):
                continue_workflow(job_file)

            rebuilt = load_job(job_file)
            artifact_kinds = {artifact.kind for artifact in rebuilt.artifacts}
            self.assertNotIn("translated_cues", artifact_kinds)
            self.assertNotIn("bilingual_srt", artifact_kinds)


_SILENT_REBUILD = "本次未改动 Job"
# status 无声失败分支独有的文本（E16 的文案也含「没有音轨」，不能拿它断言）。
_SILENT_STATUS = "当前 Job 无法生成源时间轴"


@unittest.skipUnless(media_tools_available(), MEDIA_TOOLS_REQUIREMENT)
class SilentRebuildSourceTest(unittest.TestCase):
    """``rebuild-source`` 在动 Job 之前拒绝无声源（方案 E16_STATUS_SILENT_SOURCE_PLAN 第 5 节）。

    媒体由 ffmpeg lavfi 现造，ffprobe 真跑；ASR 桩掉。「零写盘」替换的是 ``resume`` 模块里
    **调用点上的名字**（``wraps`` 真实实现）并断言调用次数为 0：替换定义处会让次数恒为 0、
    测试假绿，所以先由有音频的对照用例证明这三处替换真的生效。只比对 ``media.json`` 字节
    证伪不了「判断挪到 ``write_json`` 之后」：``probe_media`` 是确定性的，重写出的内容逐字相同。
    """

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.subtitles = self.root / "source.srt"
        self.subtitles.write_text("1\n00:00:00,200 --> 00:00:01,500\nHello.\n", encoding="utf-8")

    def _writes(self) -> tuple[ExitStack, dict[str, object]]:
        stack = ExitStack()
        mocks = {
            name: stack.enter_context(
                patch(f"xvt.pipeline.transcription.resume.{name}", wraps=real)
            )
            for name, real in (
                ("write_json", xvt.pipeline.common.write_json),
                ("save_job", xvt.job_store.save_job),
                ("add_artifact", xvt.pipeline.common.add_artifact),
            )
        }
        return stack, mocks

    def _subtitle_job(self, *, audio: bool) -> Path:
        media = make_lavfi_media(self.root / "input.mp4", audio=audio)
        output = self.root / "output"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = main(
                [
                    "run",
                    str(media),
                    "--subtitles",
                    str(self.subtitles),
                    "--language",
                    "en",
                    "--output",
                    str(output),
                ]
            )
        self.assertEqual(code, 0)
        (job_file,) = (output / "jobs").glob("*/job.json")
        return job_file

    def _transcribe(self):
        return patch(
            "xvt.pipeline.transcription.local.transcribe_audio",
            return_value=Transcript("en", "mlx", (Word("Hello.", 200, 1500, 0.9),)),
        )

    def test_control_with_audio_writes_through_the_patched_names(self) -> None:
        job_file = self._subtitle_job(audio=True)
        stack, mocks = self._writes()
        with stack, self._transcribe():
            rebuild_source(job_file, strategy="asr")

        for name, mock in mocks.items():
            with self.subTest(name=name):
                self.assertGreater(mock.call_count, 0)

    def test_local_silent_source_is_rejected_before_any_write(self) -> None:
        """红先：此前它摘登记、改 config、save_job 之后才在 normalize 被拒。"""

        job_file = self._subtitle_job(audio=False)
        job_bytes = job_file.read_bytes()
        stack, mocks = self._writes()
        with stack, self._transcribe() as transcribe:
            with self.assertRaises(UserInputError) as raised:
                rebuild_source(job_file, strategy="asr")

        self.assertIn(_SILENT_REBUILD, str(raised.exception))
        self.assertIn(str(self.root / "input.mp4"), str(raised.exception))
        transcribe.assert_not_called()
        for name, mock in mocks.items():
            with self.subTest(name=name):
                self.assertEqual(mock.call_count, 0)
        self.assertEqual(job_file.read_bytes(), job_bytes)
        job = load_job(job_file)
        self.assertIsNotNone(valid_artifact_path(job, "source_cues"))
        self.assertNotIn("source_rebuild_requested", job.config)

    def test_remote_reusable_silent_media_is_rejected_before_any_write(self) -> None:
        silent = make_lavfi_media(self.root / "silent.mp4", audio=False)
        job = create_job(
            "https://media.example.com/watch/silent",
            self.root,
            {"engine": "mlx", "source_language": "en", "source_strategy": "auto"},
        )
        (get_job_file(job).parent / "artifacts").mkdir()
        downloaded = get_job_file(job).parent / "input" / "vid1.mp4"
        downloaded.parent.mkdir(parents=True)
        downloaded.write_bytes(silent.read_bytes())
        job.artifacts.append(
            Artifact("downloaded_media", str(downloaded), file_checksum(downloaded))
        )
        job_file = save_job(job)
        job_bytes = job_file.read_bytes()
        stack, mocks = self._writes()
        with (
            stack,
            self._transcribe() as transcribe,
            patch("xvt.pipeline.transcription.remote.inspect_remote") as inspect,
            patch("xvt.pipeline.transcription.remote.download_remote_media") as download,
        ):
            with self.assertRaises(UserInputError) as raised:
                rebuild_source(job_file, strategy="asr")

        self.assertIn(_SILENT_REBUILD, str(raised.exception))
        self.assertIn(str(downloaded), str(raised.exception))
        for unexpected in (transcribe, inspect, download):
            unexpected.assert_not_called()
        for name, mock in mocks.items():
            with self.subTest(name=name):
                self.assertEqual(mock.call_count, 0)
        self.assertEqual(job_file.read_bytes(), job_bytes)

    def test_old_rebuild_failure_is_rejected_and_cli_stops_recommending_rebuild(self) -> None:
        """红先：旧版本留下的②再跑 rebuild-source，CLI 打印的恢复建议不再是它自己。

        旧流程真跑造出 Job：把提前拒绝换成空操作（``create=True``：旧代码上没有这个名字）。
        """

        job_file = self._subtitle_job(audio=False)
        with (
            patch("xvt.pipeline.transcription.resume._reject_silent_rebuild", create=True),
            self._transcribe(),
            self.assertRaises(UserInputError),
        ):
            rebuild_source(job_file, strategy="asr")
        job = load_job(job_file)
        self.assertIs(job.config.get("source_rebuild_requested"), True)
        self.assertIs(job.stages[StageName.NORMALIZE_AUDIO].status, StageStatus.FAILED)
        job_bytes = job_file.read_bytes()

        stack, mocks = self._writes()
        output = io.StringIO()
        with stack, self._transcribe(), redirect_stdout(output), redirect_stderr(output):
            code = main(["rebuild-source", str(job_file), "--strategy", "asr"])

        self.assertEqual(code, 2)
        printed = output.getvalue()
        self.assertIn(_SILENT_REBUILD, printed)
        self.assertIn(_SILENT_STATUS, printed)
        self.assertNotIn("xvt rebuild-source", printed)
        for name, mock in mocks.items():
            with self.subTest(name=name):
                self.assertEqual(mock.call_count, 0)
        self.assertEqual(job_file.read_bytes(), job_bytes)
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn(_SILENT_STATUS, plan.reason)
        self.assertIsNone(plan.primary_command)

    def test_valid_normalized_audio_checkpoint_is_not_rejected(self) -> None:
        """L2：``media_info`` 失效、``normalized_audio`` 有效、源已无声时沿用 checkpoint，不拦。

        判断条件若复用本地的 ``has_checkpoint``（它把 ``media_info`` 也算进去）就会误拒。
        """

        media = make_lavfi_media(self.root / "input.mp4", audio=False)
        job = create_job(
            str(media),
            self.root / "output",
            {"engine": "mlx", "source_language": "en", "source_strategy": "auto"},
        )
        artifacts = get_job_file(job).parent / "artifacts"
        artifacts.mkdir()
        media_json = artifacts / "media.json"
        media_json.write_text(json.dumps(asdict(self._audible_media_info(media))))
        job.artifacts.append(Artifact("media_info", str(media_json), file_checksum(media_json)))
        media_json.write_text("{}", encoding="utf-8")  # checksum 失效
        audio = artifacts / "audio.wav"
        audio.write_bytes(b"normalized")
        job.artifacts.append(Artifact("normalized_audio", str(audio), file_checksum(audio)))
        job_file = save_job(job)
        self.assertIsNone(valid_artifact_path(job, "media_info"))

        with self._transcribe() as transcribe:
            result = rebuild_source(job_file, strategy="asr")

        transcribe.assert_called_once()
        self.assertTrue(result.source_cues_path.is_file())

    @staticmethod
    def _audible_media_info(media: Path) -> MediaInfo:
        return MediaInfo(str(media), 2_000, 5, "mp4", 320, 240, 25.0, "mpeg4", "aac", True, True)
