"""预览与烧录（pipeline.burnin）的流程测试。"""

import json
import os
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import pysubs2

from xvt.errors import UserInputError
from xvt.job_store import create_job, load_job, save_job
from xvt.media import MediaInfo
from xvt.models import Artifact, Cue, StageName, StageStatus
from xvt.pipeline import burn_translated_job, preview_translated_job
from xvt.pipeline.burnin import _check_render_layout, _reusable_rendered_layout
from xvt.pipeline.common import add_artifact, load_cues
from xvt.qa import check_subtitles
from xvt.recovery import file_checksum
from xvt.render import (
    AssStyleOptions,
    FontGlyphError,
    default_target_size,
    effective_dimensions,
    resolved_style_binding,
    save_bilingual_ass,
)
from xvt.segment import target_wrap_binding

_QA_KIND = "translated_subtitle_qa"


def _register_translated_qa(
    job,
    artifacts: Path,
    status: str = "pass",
    issues: list[dict] | None = None,
) -> Path:
    """为烧录/预览 fixture 登记一份 checksum 有效的译文 QA 报告。"""
    qa_path = artifacts / "qa-translated.json"
    qa_path.write_text(
        json.dumps({"status": status, "cue_count": 1, "issues": issues or []}), encoding="utf-8"
    )
    job.artifacts = [artifact for artifact in job.artifacts if artifact.kind != _QA_KIND]
    job.artifacts.append(Artifact(_QA_KIND, str(qa_path), file_checksum(qa_path)))
    return qa_path


def _acknowledge_review_issues(job, artifacts: Path, issues: list[list]) -> None:
    """写入一条对当前 source_cues 与已登记译文 QA 报告都有效的人工确认记录。

    不改写 QA 报告 status；`report_checksum` 必须指向该 Job 实际登记的那份报告，
    否则（与真实确认通道一样）这条记录对当前报告无效。
    """
    source_cues = artifacts / "source-cues.json"
    source_cues.write_text(json.dumps([asdict(Cue(1, 0, 1000, "Hello"))]), encoding="utf-8")
    checksum = file_checksum(source_cues)
    job.artifacts.append(Artifact("source_cues", str(source_cues), checksum))
    report = next(artifact for artifact in job.artifacts if artifact.kind == _QA_KIND)
    job.config["subtitle_review_acknowledgment"] = {
        "report_kind": _QA_KIND,
        "report_checksum": report.checksum,
        "source_cues_checksum": checksum,
        "acknowledged_issues": issues,
        "acknowledged_at": "2026-01-01T00:00:00+00:00",
    }


def _current_resolved_style() -> dict:
    """烧录腿当前会用的实际字体与字号：`_burn_ready_job` 的 cue、1920x1080、默认选项。"""

    return resolved_style_binding(
        [
            Cue(
                1,
                0,
                1000,
                "Hello",
                target_text="你好",
                source_language="en",
                target_language="zh-CN",
            )
        ],
        video_height=1080,
        options=AssStyleOptions(),
    )


class BurnPreviewPipelineTest(unittest.TestCase):
    def test_burn_translated_job_generates_ass_and_validates_media(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job = create_job("https://youtu.be/abc", root)
            job.config["workflow"] = {"target_language": "zh-CN", "burn": True}
            artifacts = root / "jobs" / job.id / "artifacts"
            artifacts.mkdir()
            translated_path = artifacts / "translated-cues.json"
            translated_path.write_text(
                json.dumps(
                    [
                        asdict(
                            Cue(
                                1,
                                0,
                                1000,
                                "Hello",
                                target_text="你好",
                                source_language="en",
                                target_language="zh-CN",
                            )
                        )
                    ]
                ),
                encoding="utf-8",
            )
            job.artifacts.append(
                Artifact("translated_cues", str(translated_path), file_checksum(translated_path))
            )
            job.artifacts.append(Artifact("source_video", str(media), file_checksum(media)))
            _register_translated_qa(job, artifacts)
            save_job(job)
            input_info = MediaInfo(
                str(media), 2000, 5, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
            )
            output_info = MediaInfo(
                str(artifacts / "burned.mp4"),
                2000,
                10,
                "mp4",
                1920,
                1080,
                30.0,
                "h264",
                "aac",
                True,
                True,
            )

            burn_options = {}

            def burn(_media, _subtitles, output, **kwargs):
                burn_options.update(kwargs)
                Path(output).write_bytes(b"burned")
                return Path(output)

            with (
                patch("xvt.pipeline.burnin.probe_media", side_effect=[input_info, output_info]),
                patch("xvt.pipeline.burnin.burn_subtitles", side_effect=burn),
                patch("xvt.pipeline.burnin.download_remote_media") as download,
            ):
                result = burn_translated_job(root / "jobs" / job.id / "job.json")

            self.assertTrue(result.exists())
            persisted = json.loads((root / "jobs" / job.id / "job.json").read_text())
            self.assertEqual(persisted["stages"]["media_qa"]["status"], "succeeded")
            self.assertFalse(
                any(artifact["kind"] == "burn_fingerprint" for artifact in persisted["artifacts"])
            )
            self.assertTrue((artifacts / "bilingual.ass").exists())
            self.assertEqual(burn_options["video_bitrate"], "5M")
            download.assert_not_called()

    def test_preview_translated_job_renders_selected_cue_window(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            burn_media = root / "burn-input.mp4"
            burn_media.write_bytes(b"burn video")
            job = create_job(str(media), root)
            job.config["workflow"] = {
                "burn_media": str(burn_media),
                "hardware_encoding": False,
                "target_font": "Target Font",
                "source_font": "Source Font",
            }
            artifacts = root / "jobs" / job.id / "artifacts"
            artifacts.mkdir()
            translated_path = artifacts / "translated-cues.json"
            translated_path.write_text(
                json.dumps(
                    [
                        asdict(
                            Cue(
                                1,
                                1000,
                                2000,
                                "First",
                                target_text="第一条",
                                source_language="en",
                                target_language="zh-CN",
                            )
                        ),
                        asdict(
                            Cue(
                                2,
                                5000,
                                7000,
                                "Second",
                                target_text="第二条",
                                source_language="en",
                                target_language="zh-CN",
                            )
                        ),
                    ]
                ),
                encoding="utf-8",
            )
            qa_path = artifacts / "qa-translated.json"
            qa_path.write_text(json.dumps({"status": "pass"}), encoding="utf-8")
            burned_path = artifacts / "burned.mp4"
            burned_path.write_bytes(b"burned")
            job.artifacts.extend(
                [
                    Artifact(
                        "translated_cues", str(translated_path), file_checksum(translated_path)
                    ),
                    Artifact(
                        "translated_subtitle_qa",
                        str(qa_path),
                        file_checksum(qa_path),
                    ),
                    Artifact("burned_video", str(burned_path), file_checksum(burned_path)),
                ]
            )
            job_file = save_job(job)
            source_info = MediaInfo(
                str(media), 30000, 5, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
            )
            preview_info = MediaInfo(
                str(artifacts / "preview.mp4"),
                10000,
                10,
                "mp4",
                1920,
                1080,
                30.0,
                "h264",
                "aac",
                True,
                True,
            )
            burn_options = {}
            burned_media = None

            def burn(_media, _subtitles, output, **kwargs):
                nonlocal burned_media
                burned_media = Path(_media)
                burn_options.update(kwargs)
                Path(output).write_bytes(b"preview")
                return Path(output)

            # 字体名是虚构的，而这条测试此前让真实 libass 去量它：不同机器的回退链不同
            # （本机能回退到带 CJK 字形的字体，CI 的 macOS runner 回退不到），测量结果
            # 因此随环境漂移——缺字判定收紧后它在 macOS CI 上直接把预览拦了下来。本测试
            # 验的是预览的字体/参数/产物管线，不是测量本身，所以把测量定住；缺字的真实
            # 行为由 test_layout_qa.py 与下面那条「字体渲染不出就拒绝预览」覆盖。
            measured = {
                (cue_id, role): (120, 492) for cue_id in (1, 2) for role in ("source", "target")
            }

            with (
                patch("xvt.qa.measure_bilingual_line_widths", return_value=measured),
                patch("xvt.pipeline.burnin.probe_media", side_effect=[source_info, preview_info]),
                patch("xvt.pipeline.burnin.burn_subtitles", side_effect=burn),
            ):
                result = preview_translated_job(
                    job_file,
                    cue_id=2,
                    duration_seconds=10,
                )

            persisted = load_job(job_file)
            preview_ass_text = (artifacts / "preview.ass").read_text(encoding="utf-8")
            with (
                patch("xvt.qa.measure_bilingual_line_widths", return_value=measured),
                patch("xvt.pipeline.burnin.probe_media", return_value=source_info),
                self.assertRaisesRegex(UserInputError, "existing artifact"),
            ):
                preview_translated_job(job_file, output=burned_path)
            media_alias = root / "media-alias.mp4"
            os.link(burn_media, media_alias)
            with (
                patch("xvt.qa.measure_bilingual_line_widths", return_value=measured),
                patch("xvt.pipeline.burnin.probe_media", return_value=source_info),
                self.assertRaisesRegex(UserInputError, "source media"),
            ):
                preview_translated_job(job_file, output=media_alias)

        self.assertEqual(result.name, "preview.mp4")
        self.assertEqual(burned_media, burn_media.resolve())
        self.assertEqual(burn_options["start_ms"], 3000)
        self.assertEqual(burn_options["clip_duration_ms"], 10000)
        self.assertEqual(burn_options["duration_ms"], 10000)
        self.assertEqual(burn_options["progress_event_type"], "preview_progress")
        self.assertFalse(burn_options["hardware_encoding"])
        self.assertIn("Target Font", preview_ass_text)
        self.assertIn("Source Font", preview_ass_text)
        self.assertEqual(
            {artifact.kind for artifact in persisted.artifacts} & {"preview_ass", "preview_video"},
            {"preview_ass", "preview_video"},
        )

    def test_render_layout_check_rejects_fonts_that_cannot_render_the_text(self) -> None:
        """选了渲染不出字幕的字体时，原子预览/烧录必须拒绝，而不是出一屏豆腐块。

        这条行为是 PR #144 收紧缺字判定后才有的，而且是 CI 的 macOS runner 先撞上的：
        那台机器对虚构字体名回退不到 CJK 字形。之前这种情况只记一条 warning 就放行。
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = create_job("/tmp/input.mp4", root)
            translated = [
                Cue(
                    1,
                    0,
                    2000,
                    "First",
                    target_text="第一条",
                    source_language="en",
                    target_language="zh-CN",
                )
            ]
            media_info = MediaInfo(
                "/tmp/input.mp4", 30000, 5, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
            )
            with (
                patch(
                    "xvt.qa.measure_bilingual_line_widths",
                    side_effect=FontGlyphError((0x7B2C,), ("Target Font",)),
                ),
                self.assertRaisesRegex(UserInputError, "subtitle QA blocks rendering"),
            ):
                _check_render_layout(
                    job,
                    translated,
                    media_info,
                    AssStyleOptions(target_font="Target Font"),
                    None,
                    persist=False,
                )

            # 对照组：同一条路径上「测量不可用但不是缺字」（ffmpeg 缺失、bbox 解析不出）
            # 照旧只记 warning、照旧放行。两条一起才说明收紧的是缺字这一类，不是测量失败。
            with patch(
                "xvt.qa.measure_bilingual_line_widths",
                side_effect=ValueError("measurement is invalid"),
            ):
                _check_render_layout(
                    job,
                    translated,
                    media_info,
                    AssStyleOptions(target_font="Target Font"),
                    None,
                    persist=False,
                )

    def test_preview_rejects_failed_translated_subtitle_qa(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = create_job("/tmp/input.mp4", root)
            artifacts = root / "jobs" / job.id / "artifacts"
            artifacts.mkdir()
            translated_path = artifacts / "translated-cues.json"
            translated_path.write_text(
                json.dumps([asdict(Cue(1, 0, 1000, "Hello", "你好"))]),
                encoding="utf-8",
            )
            qa_path = artifacts / "qa-translated.json"
            qa_path.write_text(json.dumps({"status": "failed"}), encoding="utf-8")
            job.artifacts.extend(
                [
                    Artifact(
                        "translated_cues", str(translated_path), file_checksum(translated_path)
                    ),
                    Artifact(
                        "translated_subtitle_qa",
                        str(qa_path),
                        file_checksum(qa_path),
                    ),
                ]
            )
            job_file = save_job(job)

            with self.assertRaisesRegex(RuntimeError, "QA must pass"):
                preview_translated_job(job_file)

    def _run_burn(
        self,
        job_file: Path,
        artifacts: Path,
        media: Path,
        *,
        persist_workflow_qa: bool = False,
        event_sink=None,
    ):
        input_info = MediaInfo(
            str(media), 2000, 5, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
        )
        output_info = MediaInfo(
            str(artifacts / "burned.mp4"),
            2000,
            10,
            "mp4",
            1920,
            1080,
            30.0,
            "h264",
            "aac",
            True,
            True,
        )

        def burn(_media, _subtitles, output, **_kwargs):
            Path(output).write_bytes(b"burned")
            return Path(output)

        with (
            patch("xvt.pipeline.burnin.probe_media", side_effect=[input_info, output_info]),
            patch("xvt.pipeline.burnin.burn_subtitles", side_effect=burn),
        ):
            return burn_translated_job(
                job_file, persist_workflow_qa=persist_workflow_qa, event_sink=event_sink
            )

    def test_burn_rejects_failed_translated_subtitle_qa(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            _register_translated_qa(job, artifacts, status="failed")
            job_file = save_job(job)

            with (
                patch("xvt.pipeline.burnin.burn_subtitles") as burn,
                self.assertRaisesRegex(RuntimeError, "QA must pass before burn-in"),
            ):
                burn_translated_job(job_file)

            burn.assert_not_called()

    def test_atomic_burn_qa_gate_guidance_avoids_continue(self) -> None:
        # 原子 Job 没有持久化 workflow 目标，`xvt continue` 必然报错，
        # QA 门文案不得把用户导向这条死路。
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            self.assertNotIn("workflow", job.config)
            _register_translated_qa(job, artifacts, status="failed")
            job_file = save_job(job)

            with self.assertRaises(RuntimeError) as raised:
                burn_translated_job(job_file)

            message = str(raised.exception)
            # 不得推荐 `xvt continue JOB`（原子 Job 上必然报错），只能点明它不适用。
            self.assertNotIn("xvt continue JOB", message)
            self.assertIn("`xvt continue` does not apply", message)
            self.assertIn("xvt translate JOB --target-language LANG", message)
            self.assertIn("no persisted workflow goal", message)

    def test_workflow_burn_qa_gate_guidance_points_to_continue(self) -> None:
        # 端到端 Job 维持既有文案：`continue` 与 acknowledge 通道都可用。
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            job.config["workflow"] = {"target_language": "zh-CN", "burn": True}
            _register_translated_qa(job, artifacts, status="failed")
            job_file = save_job(job)

            with self.assertRaises(RuntimeError) as raised:
                burn_translated_job(job_file)

            message = str(raised.exception)
            self.assertIn("xvt continue JOB --acknowledge-subtitle-review", message)
            self.assertNotIn("xvt translate JOB", message)

    def test_atomic_preview_qa_gate_guidance_avoids_continue(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = create_job("/tmp/input.mp4", root)
            artifacts = root / "jobs" / job.id / "artifacts"
            artifacts.mkdir()
            job_file = save_job(job)

            with self.assertRaises(RuntimeError) as raised:
                preview_translated_job(job_file)

            message = str(raised.exception)
            self.assertIn("requires checksum-valid", message)
            self.assertNotIn("xvt continue JOB", message)
            self.assertIn("xvt translate JOB --target-language LANG", message)

    def test_atomic_missing_qa_report_offers_the_zero_cost_rebuild(self) -> None:
        """报告缺失但译文字幕仍有效时，门必须给出零 API 成本的重建出口。

        门、`status` 与 CLI 三处共用同一条命令；此前门无条件说「重跑 xvt translate」，
        而重跑翻译是真金白银的全量重译。
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            job.config["target_language"] = "zh-CN"
            translated_srt = artifacts / "translated.srt"
            translated_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n", encoding="utf-8")
            job.artifacts.append(
                Artifact("translated_srt", str(translated_srt), file_checksum(translated_srt))
            )
            job.artifacts = [artifact for artifact in job.artifacts if artifact.kind != _QA_KIND]
            job_file = save_job(job)

            with self.assertRaises(RuntimeError) as raised:
                burn_translated_job(job_file)

            message = str(raised.exception)
            self.assertIn("xvt import-translation", message)
            self.assertIn("translated.srt", message)
            self.assertIn("--target-language zh-CN", message)
            self.assertIn("zero", message)
            self.assertIn("imported translation", message)
            self.assertNotIn("xvt continue JOB", message)

    def test_atomic_failing_qa_report_keeps_the_translate_guidance(self) -> None:
        """报告存在且判定不放行时不能给重建出口：重建只会算出同一份阻断报告。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            job.config["target_language"] = "zh-CN"
            translated_srt = artifacts / "translated.srt"
            translated_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n", encoding="utf-8")
            job.artifacts.append(
                Artifact("translated_srt", str(translated_srt), file_checksum(translated_srt))
            )
            _register_translated_qa(job, artifacts, status="failed")
            job_file = save_job(job)

            with self.assertRaises(RuntimeError) as raised:
                burn_translated_job(job_file)

            message = str(raised.exception)
            self.assertNotIn("import-translation", message)
            self.assertIn("xvt translate JOB --target-language LANG", message)

    def test_burn_rejects_missing_translated_subtitle_qa(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, _artifacts = self._burn_ready_job(root, media)
            job.artifacts = [artifact for artifact in job.artifacts if artifact.kind != _QA_KIND]
            job_file = save_job(job)

            with (
                patch("xvt.pipeline.burnin.burn_subtitles") as burn,
                self.assertRaisesRegex(RuntimeError, "requires checksum-valid"),
            ):
                burn_translated_job(job_file)

            burn.assert_not_called()

    def test_burn_rejects_tampered_translated_cues(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            job_file = save_job(job)
            # 篡改译文文件而不更新 checksum：原子 burn 必须拒绝而不是照样烧录。
            (artifacts / "translated-cues.json").write_text(
                json.dumps([asdict(Cue(1, 0, 1000, "Hello", target_text="被篡改"))]),
                encoding="utf-8",
            )

            with (
                patch("xvt.pipeline.burnin.burn_subtitles") as burn,
                self.assertRaisesRegex(RuntimeError, "requires checksum-valid"),
            ):
                burn_translated_job(job_file)

            burn.assert_not_called()

    def test_burn_accepts_warning_translated_subtitle_qa(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            _register_translated_qa(job, artifacts, status="warning")
            job_file = save_job(job)

            result = self._run_burn(job_file, artifacts, media)

            self.assertTrue(result.exists())

    def test_burn_accepts_acknowledged_needs_review_qa(self) -> None:
        for measurement_available in (True, False):
            for persist_workflow_qa in (False, True):
                with self.subTest(
                    measurement_available=measurement_available,
                    persist_workflow_qa=persist_workflow_qa,
                ):
                    self._assert_burn_accepts_acknowledged_review(
                        measurement_available, persist_workflow_qa
                    )

    def _assert_burn_accepts_acknowledged_review(
        self, measurement_available: bool, persist_workflow_qa: bool
    ) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "xvt.qa.measure_bilingual_line_widths",
                return_value={(1, "target"): (40, 492), (1, "source"): (27, 492)},
                side_effect=(
                    None if measurement_available else ValueError("measurement unavailable")
                ),
            ) as measure,
        ):
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            _register_translated_qa(
                job,
                artifacts,
                status="needs_review",
                issues=[
                    {
                        "code": "bilingual_overflow_risk",
                        "severity": "review",
                        "cue_id": 1,
                        "message": "line may overflow",
                    }
                ],
            )
            # 用户此前确认的是源字幕 QA 的 line_too_wide：同族问题只需确认一次。
            _acknowledge_review_issues(job, artifacts, [["line_too_wide", 1]])
            job_file = save_job(job)

            qa_path = artifacts / "qa-translated.json"
            before_qa = qa_path.read_bytes()
            result = self._run_burn(
                job_file, artifacts, media, persist_workflow_qa=persist_workflow_qa
            )

            self.assertTrue(result.exists())
            measure.assert_called_once()
            if not persist_workflow_qa:
                self.assertEqual(qa_path.read_bytes(), before_qa)
                return
            qa_report = json.loads(qa_path.read_text(encoding="utf-8"))
            self.assertEqual(qa_report["status"], "pass" if measurement_available else "warning")
            self.assertEqual(
                [issue["code"] for issue in qa_report["issues"]],
                [] if measurement_available else ["layout_measurement_unavailable"],
            )
            self.assertEqual(load_job(job_file).stages["subtitle_qa"].status, StageStatus.SUCCEEDED)

    def test_burn_rejects_needs_review_qa_without_acknowledgment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            _register_translated_qa(
                job,
                artifacts,
                status="needs_review",
                issues=[
                    {
                        "code": "bilingual_overflow_risk",
                        "severity": "review",
                        "cue_id": 1,
                        "message": "line may overflow",
                    }
                ],
            )
            job_file = save_job(job)

            with (
                patch("xvt.pipeline.burnin.burn_subtitles") as burn,
                self.assertRaisesRegex(RuntimeError, "QA must pass before burn-in"),
            ):
                burn_translated_job(job_file)

            burn.assert_not_called()

    def test_burn_qa_gate_runs_before_remote_media_download(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = create_job("https://youtu.be/abc", root)
            artifacts = root / "jobs" / job.id / "artifacts"
            artifacts.mkdir()
            translated_path = artifacts / "translated-cues.json"
            translated_path.write_text(
                json.dumps([asdict(Cue(1, 0, 1000, "Hello", target_text="你好"))]),
                encoding="utf-8",
            )
            job.artifacts.append(
                Artifact("translated_cues", str(translated_path), file_checksum(translated_path))
            )
            _register_translated_qa(job, artifacts, status="failed")
            job_file = save_job(job)

            with (
                patch("xvt.pipeline.burnin.download_remote_media") as download,
                patch("xvt.pipeline.burnin.probe_media") as probe,
                self.assertRaisesRegex(RuntimeError, "QA must pass before burn-in"),
            ):
                burn_translated_job(job_file)

            download.assert_not_called()
            probe.assert_not_called()

    def test_preview_accepts_acknowledged_needs_review_qa(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            _register_translated_qa(
                job,
                artifacts,
                status="needs_review",
                issues=[
                    {
                        "code": "line_too_wide",
                        "severity": "review",
                        "cue_id": 1,
                        "message": "line may overflow",
                    }
                ],
            )
            _acknowledge_review_issues(job, artifacts, [["line_too_wide", 1]])
            job_file = save_job(job)
            source_info = MediaInfo(
                str(media), 5000, 5, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
            )

            def burn(_media, _subtitles, output, **_kwargs):
                Path(output).write_bytes(b"preview")
                return Path(output)

            with (
                patch("xvt.pipeline.burnin.probe_media", return_value=source_info),
                patch("xvt.pipeline.burnin.burn_subtitles", side_effect=burn),
            ):
                preview = preview_translated_job(job_file)

            self.assertTrue(preview.exists())

    def test_preview_rejects_non_finite_time_values_before_loading_job(self) -> None:
        with self.assertRaisesRegex(ValueError, "--start"):
            preview_translated_job("/tmp/missing-job.json", start_seconds=float("nan"))
        with self.assertRaisesRegex(ValueError, "--duration"):
            preview_translated_job("/tmp/missing-job.json", duration_seconds=float("inf"))

    def test_burn_media_qa_rejects_missing_audio_and_changed_dimensions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job = create_job(str(media), root)
            artifacts = root / "jobs" / job.id / "artifacts"
            artifacts.mkdir()
            translated_path = artifacts / "translated-cues.json"
            translated_path.write_text(
                json.dumps(
                    [
                        asdict(
                            Cue(
                                1,
                                0,
                                1000,
                                "Hello",
                                target_text="你好",
                                source_language="en",
                                target_language="zh-CN",
                            )
                        )
                    ]
                ),
                encoding="utf-8",
            )
            job.artifacts.append(
                Artifact("translated_cues", str(translated_path), file_checksum(translated_path))
            )
            _register_translated_qa(job, artifacts)
            save_job(job)
            input_info = MediaInfo(
                str(media), 2000, 5, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
            )
            output_info = MediaInfo(
                str(artifacts / "burned.mp4"),
                2000,
                10,
                "mp4",
                1280,
                720,
                30.0,
                "h264",
                None,
                True,
                False,
            )

            def burn(_media, _subtitles, output, **_kwargs):
                Path(output).write_bytes(b"burned")
                return Path(output)

            with (
                patch("xvt.pipeline.burnin.probe_media", side_effect=[input_info, output_info]),
                patch("xvt.pipeline.burnin.burn_subtitles", side_effect=burn),
                self.assertRaisesRegex(RuntimeError, "failed media QA"),
            ):
                burn_translated_job(root / "jobs" / job.id / "job.json")

            report = json.loads((artifacts / "media-qa.json").read_text(encoding="utf-8"))

        self.assertEqual(report["status"], "failed")
        self.assertIn("output has no audio stream", report["issues"])
        self.assertIn("output dimensions differ from source video", report["issues"])

    def _register_rendered_layout(
        self,
        job,
        artifacts: Path,
        *,
        video_width: int = 1920,
        video_height: int = 1080,
        measurement: str = "measured",
        options: AssStyleOptions | None = None,
        widths: list[list] | None = None,
        status: str = "pass",
        issues: list[dict] | None = None,
        wrap: dict | None | object = ...,
        resolved_style: dict | None | object = ...,
    ) -> tuple[Path, Path]:
        """补上「渲染腿已经跑完」的 Job 状态：带 layout 块的 QA 报告 + 已登记的 ASS。

        `layout` 的字段名与 `qa.check_subtitles` 实际落盘的一致，烧录腿的复用判定
        读的就是这一块。``wrap=None`` 模拟换行引入前、没有 ``wrap`` 键的旧报告，
        ``resolved_style=None`` 同理模拟字体绑定引入前的旧报告。

        ``resolved_style`` 默认由 ``render.resolved_style_binding`` 真算，用的是
        ``_burn_ready_job`` 那条 en → zh-CN 译文 cue：手写字体名会让这份 helper 在
        macOS 与 Linux 上各对一半（CI 两个平台都跑），真算才跟着本机平台走。

        ``bilingual.ass`` 按**当前**烧录腿会用的输入真渲：Job 里登记的
        ``translated_cues``、``_run_burn`` 的 1920x1080 画幅与默认 ``AssStyleOptions()``，
        而**不是**本 helper 的报告参数。复用判定的第七项比对磁盘 ASS 与当前配置的重渲
        结果；桩 ASS 会让它恒判不等，于是每条 ``refuses_*`` 用例都被第七项拦下、删掉
        自己那一项判定也照样绿。按当前输入真渲，第七项才不会替别的判定拦人。

        默认的 ``resolved_style`` 按**报告**参数推导（真实报告就是这么记的），所以报告
        画幅或 ``options`` 与当前不同时它也跟着不同，会先被 ``resolved_style`` 那一项拦下。
        专测画幅或 ``style_options`` 的拒绝用例因此显式传入 ``_current_resolved_style()``。
        这样每条拒绝用例都只被它自己那一项拦下（逐条变异验证过）。
        """

        resolved = options or AssStyleOptions()
        layout = {
            "version": 1,
            "video_width": video_width,
            "video_height": video_height,
            "target_font": resolved.target_font,
            "source_font": resolved.source_font,
            "style_options": asdict(resolved),
            "measurement": measurement,
        }
        if resolved_style is ...:
            layout["resolved_style"] = resolved_style_binding(
                [
                    Cue(
                        1,
                        0,
                        1000,
                        "Hello",
                        target_text="你好",
                        source_language="en",
                        target_language="zh-CN",
                    )
                ],
                video_height=video_height,
                options=resolved,
            )
        elif resolved_style is not None:
            layout["resolved_style"] = resolved_style
        if wrap is ...:
            layout["wrap"] = target_wrap_binding()
        elif wrap is not None:
            layout["wrap"] = wrap
        if widths is not None:
            layout["widths"] = widths
        qa_path = artifacts / "qa-translated.json"
        qa_path.write_text(
            json.dumps(
                {
                    "status": status,
                    "cue_count": 1,
                    "issues": issues or [],
                    "layout": layout,
                }
            ),
            encoding="utf-8",
        )
        translated_cues = next(
            artifact for artifact in job.artifacts if artifact.kind == "translated_cues"
        )
        ass_path = save_bilingual_ass(
            load_cues(Path(translated_cues.path)),
            artifacts / "bilingual.ass",
            video_width=1920,
            video_height=1080,
            options=AssStyleOptions(),
        )
        job.artifacts = [
            artifact
            for artifact in job.artifacts
            if artifact.kind not in {_QA_KIND, "bilingual_ass"}
        ]
        job.artifacts.append(Artifact(_QA_KIND, str(qa_path), file_checksum(qa_path)))
        job.artifacts.append(Artifact("bilingual_ass", str(ass_path), file_checksum(ass_path)))
        for stage in (StageName.SUBTITLE_QA, StageName.RENDER):
            job.stages[stage].status = StageStatus.SUCCEEDED
        return qa_path, ass_path

    def test_workflow_burn_reuses_the_rendered_layout_qa_and_ass(self) -> None:
        """渲染腿已按同一画幅与样式测过：烧录腿不得再做一次 libass 行宽测量。"""

        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "xvt.qa.measure_bilingual_line_widths",
                return_value={(1, "target"): (40, 492), (1, "source"): (27, 492)},
            ) as measure,
        ):
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            qa_path, ass_path = self._register_rendered_layout(job, artifacts)
            job_file = save_job(job)
            before_qa = qa_path.read_bytes()
            before_ass = ass_path.read_bytes()

            result = self._run_burn(job_file, artifacts, media, persist_workflow_qa=True)

            self.assertTrue(result.exists())
            measure.assert_not_called()
            self.assertEqual(qa_path.read_bytes(), before_qa)
            self.assertEqual(ass_path.read_bytes(), before_ass)
            persisted = load_job(job_file)
            self.assertIs(persisted.stages[StageName.BURN].status, StageStatus.SUCCEEDED)
            self.assertIs(persisted.stages[StageName.MEDIA_QA].status, StageStatus.SUCCEEDED)

    def test_workflow_burn_refuses_to_reuse_a_layout_measured_with_other_fonts(self) -> None:
        """E2：报告测量时用的是别的平台的字体，照旧现场重测（fail closed）。

        手工塞一份异平台的 `resolved_style` 而不是 mock `sys.platform`——要防的场景
        本就是「报告在另一台机器上产出」，直接构造那份报告比改本机全局状态更贴近真实，
        也不会在 CI 的 ubuntu / macos 两个矩阵上各对一半。
        """

        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "xvt.qa.measure_bilingual_line_widths",
                return_value={(1, "target"): (40, 492), (1, "source"): (27, 492)},
            ) as measure,
        ):
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            local = resolved_style_binding(
                [
                    Cue(
                        1,
                        0,
                        1000,
                        "Hello",
                        target_text="你好",
                        source_language="en",
                        target_language="zh-CN",
                    )
                ],
                video_height=1080,
            )
            foreign = dict(local)
            foreign["target_font"] = "Some Other Sans"
            self.assertNotEqual(foreign, local)
            self._register_rendered_layout(job, artifacts, resolved_style=foreign)
            job_file = save_job(job)

            result = self._run_burn(job_file, artifacts, media, persist_workflow_qa=True)

            self.assertTrue(result.exists())
            measure.assert_called_once()

    def test_workflow_burn_refuses_to_reuse_a_layout_without_resolved_style(self) -> None:
        """字体绑定引入前的旧报告没有这个键，一律重测重渲（与 wrap 引入时同口径）。"""

        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "xvt.qa.measure_bilingual_line_widths",
                return_value={(1, "target"): (40, 492), (1, "source"): (27, 492)},
            ) as measure,
        ):
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            self._register_rendered_layout(job, artifacts, resolved_style=None)
            job_file = save_job(job)

            result = self._run_burn(job_file, artifacts, media, persist_workflow_qa=True)

            self.assertTrue(result.exists())
            measure.assert_called_once()

    def test_workflow_burn_refuses_to_reuse_a_layout_from_another_frame_size(self) -> None:
        """复用必须绑定画幅：报告测的是别的画幅时照旧现场重测（fail closed）。"""

        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "xvt.qa.measure_bilingual_line_widths",
                return_value={(1, "target"): (40, 492), (1, "source"): (27, 492)},
            ) as measure,
        ):
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            # `resolved_style` 按**当前**画幅与选项推导：否则它随报告画幅变（字号不同），
            # 被 resolved_style 那一项先拦下，删掉画幅判定这条也照样绿。
            self._register_rendered_layout(
                job,
                artifacts,
                video_width=1280,
                video_height=720,
                resolved_style=_current_resolved_style(),
            )
            job_file = save_job(job)

            result = self._run_burn(job_file, artifacts, media, persist_workflow_qa=True)

            self.assertTrue(result.exists())
            measure.assert_called_once()
            layout = json.loads((artifacts / "qa-translated.json").read_text(encoding="utf-8"))[
                "layout"
            ]
            self.assertEqual((layout["video_width"], layout["video_height"]), (1920, 1080))

    def _workflow_burn_with_cap(
        self, *, report_size: tuple[int, int], max_resolution: int | None
    ) -> dict:
        """工作流烧录腿（`persist_workflow_qa=True`）带上限跑一次：源 1920x1080。

        渲染腿的报告与 ASS 按 ``report_size`` 落盘——`_register_rendered_layout` 的 ASS
        固定按 1920x1080 渲，这里按报告画幅重渲并重新登记，让复用判定的第七项（磁盘 ASS
        与当前配置重渲逐字相同）只随画幅成立或不成立，不替画幅那一项拦人。
        """

        output = effective_dimensions(1920, 1080, max_resolution)
        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "xvt.qa.measure_bilingual_line_widths",
                return_value={(1, "target"): (40, 492), (1, "source"): (27, 492)},
            ) as measure,
        ):
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            width, height = report_size
            qa_path, ass_path = self._register_rendered_layout(
                job, artifacts, video_width=width, video_height=height
            )
            save_bilingual_ass(
                load_cues(artifacts / "translated-cues.json"),
                ass_path,
                video_width=width,
                video_height=height,
                options=AssStyleOptions(),
            )
            job.artifacts = [item for item in job.artifacts if item.kind != "bilingual_ass"]
            job.artifacts.append(Artifact("bilingual_ass", str(ass_path), file_checksum(ass_path)))
            job_file = save_job(job)
            before_qa, before_ass = qa_path.read_bytes(), ass_path.read_bytes()
            captured: dict = {}

            def burn(_media, _subtitles, out, **kwargs):
                captured.update(kwargs)
                Path(out).write_bytes(b"burned")
                return Path(out)

            with (
                patch(
                    "xvt.pipeline.burnin.probe_media",
                    side_effect=[
                        _media_info(media, 1920, 1080, duration_ms=2000),
                        _media_info(artifacts / "burned.mp4", *output, duration_ms=2000),
                    ],
                ),
                patch("xvt.pipeline.burnin.burn_subtitles", side_effect=burn),
            ):
                burn_translated_job(
                    job_file, persist_workflow_qa=True, max_resolution=max_resolution
                )
            layout = json.loads(qa_path.read_text(encoding="utf-8"))["layout"]
            return {
                "measure_calls": measure.call_count,
                "measure_size": (
                    (
                        measure.call_args.kwargs["video_width"],
                        measure.call_args.kwargs["video_height"],
                    )
                    if measure.called
                    else None
                ),
                "qa_unchanged": qa_path.read_bytes() == before_qa,
                "ass_unchanged": ass_path.read_bytes() == before_ass,
                "layout_size": (layout["video_width"], layout["video_height"]),
                "fontsize": pysubs2.load(str(ass_path)).styles["Target"].fontsize,
                "output_dimensions": captured["output_dimensions"],
                "stages": load_job(job_file).stages,
            }

    def test_workflow_burn_with_a_cap_reuses_a_layout_measured_at_the_capped_size(self) -> None:
        """渲染腿已按成品画幅（上限折算后）测过：烧录腿按有效画幅比对，原样复用。

        PR-a 在这里 fail closed（工作流腿与上限互斥），因为复用判定当时按源画幅比对；
        PR-b 把比对改成 `render_info`，按成品画幅测的报告才复用得上。
        """

        result = self._workflow_burn_with_cap(report_size=(1280, 720), max_resolution=720)

        self.assertEqual(result["measure_calls"], 0)
        self.assertTrue(result["qa_unchanged"])
        self.assertTrue(result["ass_unchanged"])
        self.assertEqual(result["output_dimensions"], (1280, 720))
        self.assertIs(result["stages"][StageName.MEDIA_QA].status, StageStatus.SUCCEEDED)

    def test_workflow_burn_remeasures_a_source_size_layout_once_a_cap_applies(self) -> None:
        """`set-max-resolution` 之后的情形：报告按源画幅测，上限要求 1280x720。

        不得复用按源画幅测的报告与 ASS；现场按成品画幅重测、以 `persist=True` 写回报告，
        并按 720 档字号重渲 ASS。
        """

        result = self._workflow_burn_with_cap(report_size=(1920, 1080), max_resolution=720)

        self.assertEqual(result["measure_calls"], 1)
        self.assertEqual(result["measure_size"], (1280, 720))
        self.assertEqual(result["layout_size"], (1280, 720))
        self.assertFalse(result["ass_unchanged"])
        self.assertEqual(result["fontsize"], default_target_size(720))
        self.assertEqual(result["output_dimensions"], (1280, 720))
        self.assertIs(result["stages"][StageName.MEDIA_QA].status, StageStatus.SUCCEEDED)

    def test_workflow_burn_without_a_cap_refuses_a_layout_measured_at_a_capped_size(self) -> None:
        """负向控制：清除上限之后，按 1280x720 测的报告不得被源画幅的烧录复用。"""

        result = self._workflow_burn_with_cap(report_size=(1280, 720), max_resolution=None)

        self.assertEqual(result["measure_calls"], 1)
        self.assertEqual(result["measure_size"], (1920, 1080))
        self.assertEqual(result["layout_size"], (1920, 1080))
        self.assertIsNone(result["output_dimensions"])

    def test_workflow_burn_refuses_to_reuse_a_layout_from_other_fonts(self) -> None:
        """复用必须绑定 ASS 样式：报告按别的字体测过时照旧现场重测。"""

        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "xvt.qa.measure_bilingual_line_widths",
                return_value={(1, "target"): (40, 492), (1, "source"): (27, 492)},
            ) as measure,
        ):
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            self._register_rendered_layout(
                job,
                artifacts,
                options=AssStyleOptions(target_font="Other Font"),
                # 按当前选项推导，理由同画幅那条：只让 style_options 这一项拦下它。
                resolved_style=_current_resolved_style(),
            )
            job_file = save_job(job)

            result = self._run_burn(job_file, artifacts, media, persist_workflow_qa=True)

            self.assertTrue(result.exists())
            measure.assert_called_once()

    def test_workflow_burn_refuses_to_reuse_an_unmeasured_layout(self) -> None:
        """测量失败回退保守规则的报告不复用：重测有机会拿到真实行宽。"""

        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "xvt.qa.measure_bilingual_line_widths",
                return_value={(1, "target"): (40, 492), (1, "source"): (27, 492)},
            ) as measure,
        ):
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            self._register_rendered_layout(job, artifacts, measurement="unavailable")
            job_file = save_job(job)

            result = self._run_burn(job_file, artifacts, media, persist_workflow_qa=True)

            self.assertTrue(result.exists())
            measure.assert_called_once()

    def test_workflow_burn_refuses_to_reuse_a_layout_without_wrap_binding(self) -> None:
        """换行引入前的旧报告没有 ``layout["wrap"]``：它量的是单行译文，不复用（D4）。"""

        for wrap in (None, {"version": 0, "max_lines": 2}):
            with (
                self.subTest(wrap=wrap),
                tempfile.TemporaryDirectory() as directory,
                patch(
                    "xvt.qa.measure_bilingual_line_widths",
                    return_value={(1, "target"): (40, 492), (1, "source"): (27, 492)},
                ) as measure,
            ):
                root = Path(directory)
                media = root / "input.mp4"
                media.write_bytes(b"video")
                job, artifacts = self._burn_ready_job(root, media)
                self._register_rendered_layout(job, artifacts, wrap=wrap)
                job_file = save_job(job)

                result = self._run_burn(job_file, artifacts, media, persist_workflow_qa=True)

                self.assertTrue(result.exists())
                measure.assert_called_once()
                layout = json.loads((artifacts / "qa-translated.json").read_text(encoding="utf-8"))[
                    "layout"
                ]
                self.assertEqual(layout["wrap"], target_wrap_binding())

    def test_workflow_burn_refuses_to_reuse_when_cues_leave_the_burn_media(self) -> None:
        """媒体时长没有记进报告，所以就地重判：cue 越出本次烧录媒体时拒绝复用。

        `outside_media` 是 error 级，重测必然判 failed，烧录照旧被拦住。
        """

        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "xvt.qa.measure_bilingual_line_widths",
                return_value={(1, "target"): (40, 492), (1, "source"): (27, 492)},
            ) as measure,
        ):
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            translated_path = artifacts / "translated-cues.json"
            translated_path.write_text(
                json.dumps(
                    [
                        asdict(
                            Cue(
                                1,
                                0,
                                9000,
                                "Hello",
                                target_text="你好",
                                source_language="en",
                                target_language="zh-CN",
                            )
                        )
                    ]
                ),
                encoding="utf-8",
            )
            job.artifacts = [
                artifact for artifact in job.artifacts if artifact.kind != "translated_cues"
            ]
            job.artifacts.append(
                Artifact("translated_cues", str(translated_path), file_checksum(translated_path))
            )
            self._register_rendered_layout(job, artifacts)
            job_file = save_job(job)

            with (
                patch("xvt.pipeline.burnin.burn_subtitles") as burn,
                self.assertRaises(RuntimeError),
            ):
                self._run_burn(job_file, artifacts, media, persist_workflow_qa=True)

            measure.assert_called_once()
            burn.assert_not_called()
            self.assertIs(
                load_job(job_file).stages[StageName.SUBTITLE_QA].status, StageStatus.FAILED
            )

    def test_workflow_burn_refuses_to_reuse_an_acknowledged_needs_review_report(self) -> None:
        """只复用 `pass` / `warning`：已确认的 `needs_review` 照旧现场重测重渲。

        刻意保留的代价：那条路径的放行来自存档确认，`complete_qa_stage` 要为它发一条
        `subtitle_review_acknowledged`（「这次放行依据哪条确认」的唯一事件证据），而布局
        确认正是约束 4 点名要绑定的东西。省下的一次测量不值这笔。
        """

        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "xvt.qa.measure_bilingual_line_widths",
                return_value={(1, "target"): (40, 492), (1, "source"): (27, 492)},
            ) as measure,
        ):
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            qa_path, _ass_path = self._register_rendered_layout(
                job,
                artifacts,
                status="needs_review",
                issues=[
                    {
                        "code": "bilingual_overflow_risk",
                        "severity": "review",
                        "cue_id": 1,
                        "message": "line may overflow",
                    }
                ],
            )
            job.artifacts = [artifact for artifact in job.artifacts if artifact.kind != _QA_KIND]
            job.artifacts.append(Artifact(_QA_KIND, str(qa_path), file_checksum(qa_path)))
            _acknowledge_review_issues(job, artifacts, [["line_too_wide", 1]])
            # 真实确认通道绑定被确认那份报告的 layout；带 layout 块的报告必须一并记下，
            # 否则 `review_gate_satisfied` 以「布局不同」拒绝放行。
            job.config["subtitle_review_acknowledgment"]["layout"] = json.loads(
                qa_path.read_text(encoding="utf-8")
            )["layout"]
            job_file = save_job(job)

            result = self._run_burn(job_file, artifacts, media, persist_workflow_qa=True)

            self.assertTrue(result.exists())
            measure.assert_called_once()
            self.assertEqual(json.loads(qa_path.read_text(encoding="utf-8"))["status"], "pass")

    def test_atomic_burn_never_reuses_the_rendered_layout(self) -> None:
        """原子 `xvt burn` 可以覆盖持久化目标之外的媒体与字体，必须现场校验。"""

        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "xvt.qa.measure_bilingual_line_widths",
                return_value={(1, "target"): (40, 492), (1, "source"): (27, 492)},
            ) as measure,
        ):
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            self._register_rendered_layout(job, artifacts)
            job_file = save_job(job)

            result = self._run_burn(job_file, artifacts, media)

            self.assertTrue(result.exists())
            measure.assert_called_once()

    def _reusable_layout_after(self, *, overwrite_font: str | None) -> tuple[Path | None, Path]:
        """渲染腿跑完、报告 measured 且可复用；可选地模拟一次原子 burn 覆写 ASS。

        模拟原子 `xvt burn` 只用它真实走的两步：`save_bilingual_ass` 按本次实参的字体
        覆写 `bilingual.ass`，`add_artifact` 重新登记（checksum 随之更新、恒有效）。
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            _qa_path, ass_path = self._register_rendered_layout(job, artifacts)
            save_job(job)
            translated = load_cues(artifacts / "translated-cues.json")
            if overwrite_font is not None:
                save_bilingual_ass(
                    translated,
                    ass_path,
                    video_width=1920,
                    video_height=1080,
                    options=AssStyleOptions(target_font=overwrite_font),
                )
                add_artifact(job, "bilingual_ass", ass_path, None)
            media_info = MediaInfo(
                str(media), 2000, 5, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
            )
            return (
                _reusable_rendered_layout(job, translated, media_info, AssStyleOptions()),
                ass_path,
            )

    def test_workflow_burn_refuses_an_ass_overwritten_by_an_atomic_burn(self) -> None:
        """H1：原子 burn 用别的字体覆写并重新登记 `bilingual.ass` 之后不得复用。

        报告没变、登记的 checksum 也恒有效，前六项全部成立；只有「磁盘上的 ASS 就是
        当前配置现在会渲染出的那一份」这一项能拦住它，否则烧出去的是字体 B 的字幕，
        而放行依据的是按字体 A 测的那份布局 QA。
        """

        reused, _ass_path = self._reusable_layout_after(overwrite_font="Some Other Sans")

        self.assertIsNone(reused)

    def test_workflow_burn_still_reuses_an_untouched_rendered_ass(self) -> None:
        """负向控制：同样的状态不碰 ASS，复用照常成立。"""

        reused, ass_path = self._reusable_layout_after(overwrite_font=None)

        self.assertEqual(reused, ass_path)

    def _burn_ready_job(self, root: Path, media: Path):
        job = create_job(str(media), root)
        artifacts = root / "jobs" / job.id / "artifacts"
        artifacts.mkdir()
        translated_path = artifacts / "translated-cues.json"
        translated_path.write_text(
            json.dumps(
                [
                    asdict(
                        Cue(
                            1,
                            0,
                            1000,
                            "Hello",
                            target_text="你好",
                            source_language="en",
                            target_language="zh-CN",
                        )
                    )
                ]
            ),
            encoding="utf-8",
        )
        job.artifacts.append(
            Artifact("translated_cues", str(translated_path), file_checksum(translated_path))
        )
        _register_translated_qa(job, artifacts)
        save_job(job)
        return job, artifacts

    def _atomic_burn_capture(
        self,
        root: Path,
        workflow: dict | None,
        *,
        input_path: Path,
        **burn_kwargs,
    ) -> tuple[dict, Path]:
        """在 `workflow` 持久化目标的 Job 上跑原子 burn，只替换 ffprobe 与 FFmpeg。

        返回 (burn_subtitles 收到的媒体与编码, 写出的 bilingual.ass 路径)。
        """

        job, artifacts = self._burn_ready_job(root, input_path)
        if workflow is not None:
            job.config["workflow"] = workflow
        job_file = save_job(job)
        info = MediaInfo(
            str(input_path), 2000, 5, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
        )
        out_info = MediaInfo(
            str(artifacts / "burned.mp4"),
            2000,
            10,
            "mp4",
            1920,
            1080,
            30.0,
            "h264",
            "aac",
            True,
            True,
        )
        seen: dict = {}

        def burn(media_path, _subtitles, output, **kwargs):
            seen["media"] = Path(media_path)
            seen["hardware_encoding"] = kwargs["hardware_encoding"]
            Path(output).write_bytes(b"burned")
            return Path(output)

        with (
            patch("xvt.pipeline.burnin.probe_media", side_effect=[info, out_info]),
            patch("xvt.pipeline.burnin.burn_subtitles", side_effect=burn),
            patch(
                "xvt.qa.measure_bilingual_line_widths",
                return_value={(1, "target"): (40, 492), (1, "source"): (27, 492)},
            ),
        ):
            burn_translated_job(job_file, **burn_kwargs)
        return seen, artifacts / "bilingual.ass"

    def test_atomic_burn_keeps_the_persisted_fonts_when_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            _seen, ass_path = self._atomic_burn_capture(
                root,
                {"target_language": "zh-CN", "target_font": "Persisted Target Font"},
                input_path=media,
            )
            self.assertIn("Persisted Target Font", ass_path.read_text(encoding="utf-8"))

    def test_atomic_burn_explicit_font_overrides_the_persisted_one(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            _seen, ass_path = self._atomic_burn_capture(
                root,
                {"target_language": "zh-CN", "target_font": "Persisted Target Font"},
                input_path=media,
                target_font="Explicit Target Font",
            )
            text = ass_path.read_text(encoding="utf-8")
            self.assertIn("Explicit Target Font", text)
            self.assertNotIn("Persisted Target Font", text)

    def test_atomic_burn_uses_the_persisted_burn_media_after_a_move(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # job.input 指向的旧路径仍有一份陈旧副本：旧代码会静默烧它，失败落在断言上。
            old = root / "stale.mp4"
            old.write_bytes(b"stale")
            moved = root / "moved.mp4"
            moved.write_bytes(b"video")
            seen, _ass = self._atomic_burn_capture(
                root,
                {"target_language": "zh-CN", "burn_media": str(moved)},
                input_path=old,
            )
            self.assertEqual(seen["media"], moved.resolve())

    def test_atomic_burn_explicit_media_overrides_the_persisted_burn_media(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            moved = root / "moved.mp4"
            moved.write_bytes(b"video")
            explicit = root / "explicit.mp4"
            explicit.write_bytes(b"video")
            stale = root / "stale.mp4"
            stale.write_bytes(b"stale")
            seen, _ass = self._atomic_burn_capture(
                root,
                {"target_language": "zh-CN", "burn_media": str(moved)},
                input_path=stale,
                media=explicit,
            )
            self.assertEqual(seen["media"], explicit.resolve())

    def test_atomic_burn_keeps_the_persisted_software_encoding_when_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            seen, _ass = self._atomic_burn_capture(
                root,
                {"target_language": "zh-CN", "hardware_encoding": False},
                input_path=media,
            )
            self.assertIs(seen["hardware_encoding"], False)

    def test_atomic_burn_explicit_encoding_overrides_the_persisted_one(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            seen, _ass = self._atomic_burn_capture(
                root,
                {"target_language": "zh-CN", "hardware_encoding": True},
                input_path=media,
                hardware_encoding=False,
            )
            self.assertIs(seen["hardware_encoding"], False)

    def test_atomic_job_without_workflow_keeps_the_builtin_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            seen, ass_path = self._atomic_burn_capture(root, None, input_path=media)
            self.assertEqual(seen["media"], media.resolve())
            self.assertIs(seen["hardware_encoding"], True)
            self.assertNotIn("Persisted Target Font", ass_path.read_text(encoding="utf-8"))

    def test_burn_rejects_output_overwriting_source_media(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, _artifacts = self._burn_ready_job(root, media)
            input_info = MediaInfo(
                str(media), 2000, 5, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
            )
            with (
                patch("xvt.pipeline.burnin.probe_media", return_value=input_info),
                patch("xvt.pipeline.burnin.burn_subtitles") as burn,
                self.assertRaisesRegex(UserInputError, "source media"),
            ):
                burn_translated_job(root / "jobs" / job.id / "job.json", output=media)
            burn.assert_not_called()
            persisted = load_job(root / "jobs" / job.id / "job.json")
            self.assertEqual(persisted.stages["render"].status, StageStatus.PENDING)
            self.assertEqual(persisted.stages["burn"].status, StageStatus.PENDING)

    def test_burn_rejects_hardlink_output_to_source_media(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, _artifacts = self._burn_ready_job(root, media)
            media_alias = root / "media-alias.mp4"
            os.link(media, media_alias)
            input_info = MediaInfo(
                str(media), 2000, 5, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
            )
            with (
                patch("xvt.pipeline.burnin.probe_media", return_value=input_info),
                patch("xvt.pipeline.burnin.burn_subtitles") as burn,
                self.assertRaisesRegex(UserInputError, "source media"),
            ):
                burn_translated_job(root / "jobs" / job.id / "job.json", output=media_alias)
            burn.assert_not_called()

    def test_burn_rejects_output_overwriting_job_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, _artifacts = self._burn_ready_job(root, media)
            job_file = root / "jobs" / job.id / "job.json"
            input_info = MediaInfo(
                str(media), 2000, 5, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
            )
            with (
                patch("xvt.pipeline.burnin.probe_media", return_value=input_info),
                patch("xvt.pipeline.burnin.burn_subtitles") as burn,
                self.assertRaisesRegex(UserInputError, "job file"),
            ):
                burn_translated_job(job_file, output=job_file)
            burn.assert_not_called()

    def test_burn_rejects_output_overwriting_existing_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            source_srt = artifacts / "source.srt"
            source_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
            job.artifacts.append(Artifact("source_srt", str(source_srt), file_checksum(source_srt)))
            save_job(job)
            input_info = MediaInfo(
                str(media), 2000, 5, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
            )
            with (
                patch("xvt.pipeline.burnin.probe_media", return_value=input_info),
                patch("xvt.pipeline.burnin.burn_subtitles") as burn,
                self.assertRaisesRegex(UserInputError, "existing artifact"),
            ):
                burn_translated_job(root / "jobs" / job.id / "job.json", output=source_srt)
            burn.assert_not_called()

    def test_burn_allows_rewriting_same_burned_video_kind(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job, artifacts = self._burn_ready_job(root, media)
            burned = artifacts / "burned.mp4"
            burned.write_bytes(b"old")
            job.artifacts.append(Artifact("burned_video", str(burned), file_checksum(burned)))
            save_job(job)
            input_info = MediaInfo(
                str(media), 2000, 5, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
            )
            output_info = MediaInfo(
                str(burned), 2000, 10, "mp4", 1920, 1080, 30.0, "h264", "aac", True, True
            )

            def burn(_media, _subtitles, output, **_kwargs):
                Path(output).write_bytes(b"new")
                return Path(output)

            with (
                patch("xvt.pipeline.burnin.probe_media", side_effect=[input_info, output_info]),
                patch("xvt.pipeline.burnin.burn_subtitles", side_effect=burn),
            ):
                result = burn_translated_job(root / "jobs" / job.id / "job.json", output=burned)

            self.assertEqual(result.read_bytes(), b"new")
            persisted = load_job(root / "jobs" / job.id / "job.json")
            self.assertEqual(persisted.stages["media_qa"].status, StageStatus.SUCCEEDED)


def _media_info(path: Path, width: int, height: int, *, duration_ms: int = 30000) -> MediaInfo:
    return MediaInfo(
        str(path), duration_ms, 5, "mp4", width, height, 30.0, "h264", "aac", True, True
    )


class MaxResolutionPipelineTest(unittest.TestCase):
    """原子 burn / preview 的 `max_resolution`：布局 QA、ASS、码率与媒体 QA 都按成品画幅。"""

    # 只替换 libass 行宽测量、ffprobe 与 FFmpeg，与同文件里已有用例同一口径。
    _MEASURED = {(1, role): (120, 492) for role in ("source", "target")}

    def _job(self, root: Path, media: Path) -> tuple[Path, Path]:
        job = create_job(str(media), root)
        artifacts = root / "jobs" / job.id / "artifacts"
        artifacts.mkdir()
        translated_path = artifacts / "translated-cues.json"
        translated_path.write_text(
            json.dumps(
                [
                    asdict(
                        Cue(
                            1,
                            0,
                            1000,
                            "Hello",
                            target_text="你好",
                            source_language="en",
                            target_language="zh-CN",
                        )
                    )
                ]
            ),
            encoding="utf-8",
        )
        job.artifacts.append(
            Artifact("translated_cues", str(translated_path), file_checksum(translated_path))
        )
        _register_translated_qa(job, artifacts)
        return save_job(job), artifacts

    def _run_burn(self, root: Path, *, source: tuple[int, int], output: tuple[int, int], **kwargs):
        media = root / "input.mp4"
        media.write_bytes(b"video")
        job_file, artifacts = self._job(root, media)
        infos = [
            _media_info(media, *source, duration_ms=2000),
            _media_info(artifacts / "burned.mp4", *output, duration_ms=2000),
        ]
        captured: dict = {}

        def burn(_media, _subtitles, out, **burn_kwargs):
            captured.update(burn_kwargs)
            Path(out).write_bytes(b"burned")
            return Path(out)

        with (
            patch("xvt.qa.measure_bilingual_line_widths", return_value=self._MEASURED),
            patch("xvt.pipeline.burnin.probe_media", side_effect=infos),
            patch("xvt.pipeline.burnin.burn_subtitles", side_effect=burn),
            patch("xvt.pipeline.burnin.check_subtitles", wraps=check_subtitles) as check,
        ):
            try:
                burn_translated_job(job_file, hardware_encoding=False, **kwargs)
                error = None
            except RuntimeError as raised:
                error = raised
        report = json.loads((artifacts / "media-qa.json").read_text(encoding="utf-8"))
        return captured, check.call_args.kwargs, report, error, artifacts

    def test_burn_uses_output_dimensions_for_layout_ass_bitrate_and_media_qa(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            captured, check_kwargs, report, error, artifacts = self._run_burn(
                Path(directory), source=(3840, 2160), output=(1920, 1080), max_resolution=1080
            )
            ass = pysubs2.load(str(artifacts / "bilingual.ass"))

        self.assertIsNone(error)
        self.assertEqual(captured["output_dimensions"], (1920, 1080))
        # 码率按 1080 选（5M），不是按源 2160 选（16M）。
        self.assertEqual(captured["video_bitrate"], "5M")
        self.assertEqual((check_kwargs["video_width"], check_kwargs["video_height"]), (1920, 1080))
        # PlayRes 只随宽高比变化（固定 288 行高），画幅差异体现在字号档位上，见下一条。
        self.assertEqual(ass.styles["Target"].fontsize, default_target_size(1080))
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["issues"], [])

    def test_burn_scaled_to_720_uses_the_720_font_tier(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _, _, _, error, artifacts = self._run_burn(
                Path(directory), source=(3840, 2160), output=(1280, 720), max_resolution=720
            )
            scaled_size = pysubs2.load(str(artifacts / "bilingual.ass")).styles["Target"].fontsize
        with tempfile.TemporaryDirectory() as directory:
            _, _, _, _, artifacts = self._run_burn(
                Path(directory), source=(3840, 2160), output=(3840, 2160)
            )
            unscaled_size = pysubs2.load(str(artifacts / "bilingual.ass")).styles["Target"].fontsize

        self.assertIsNone(error)
        self.assertEqual(scaled_size, default_target_size(720))
        self.assertEqual(unscaled_size, default_target_size(2160))
        self.assertNotEqual(scaled_size, unscaled_size)

    def test_scaled_burn_media_qa_still_fails_on_wrong_dimensions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            # 负向控制：缩放了，但成品仍是源画幅（scale 没生效）。
            _, _, report, error, _ = self._run_burn(
                Path(directory), source=(3840, 2160), output=(3840, 2160), max_resolution=1080
            )

        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(report["status"], "failed")
        self.assertIn("output dimensions differ from expected output dimensions", report["issues"])
        self.assertNotIn("output dimensions differ from source video", report["issues"])

    def test_unscaled_burn_keeps_the_original_media_qa_message_and_filter(self) -> None:
        for max_resolution in (None, 2160, 4320):
            with self.subTest(max_resolution=max_resolution):
                with tempfile.TemporaryDirectory() as directory:
                    captured, _, report, error, _ = self._run_burn(
                        Path(directory),
                        source=(3840, 2160),
                        output=(1920, 1080),
                        max_resolution=max_resolution,
                    )

                self.assertIsInstance(error, RuntimeError)
                self.assertIn("output dimensions differ from source video", report["issues"])
                # 不缩放：不传输出画幅，滤镜串与旧版一致；码率按源画幅选。
                self.assertIsNone(captured["output_dimensions"])
                self.assertEqual(captured["video_bitrate"], "16M")

    def test_preview_uses_output_dimensions_for_layout_ass_bitrate_and_media_qa(self) -> None:
        for output_size, expect_error in (((1280, 720), False), ((3840, 2160), True)):
            with self.subTest(output_size=output_size):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    media = root / "input.mp4"
                    media.write_bytes(b"video")
                    job_file, artifacts = self._job(root, media)
                    infos = [
                        _media_info(media, 3840, 2160),
                        _media_info(artifacts / "preview.mp4", *output_size, duration_ms=1000),
                    ]
                    captured: dict = {}

                    def burn(_media, _subtitles, out, **kwargs):
                        captured.update(kwargs)
                        Path(out).write_bytes(b"preview")
                        return Path(out)

                    with (
                        patch("xvt.qa.measure_bilingual_line_widths", return_value=self._MEASURED),
                        patch("xvt.pipeline.burnin.probe_media", side_effect=infos),
                        patch("xvt.pipeline.burnin.burn_subtitles", side_effect=burn),
                        patch(
                            "xvt.pipeline.burnin.check_subtitles", wraps=check_subtitles
                        ) as check,
                    ):
                        if expect_error:
                            with self.assertRaisesRegex(RuntimeError, "expected output dimensions"):
                                preview_translated_job(
                                    job_file,
                                    start_seconds=0,
                                    duration_seconds=1,
                                    hardware_encoding=False,
                                    max_resolution=720,
                                )
                        else:
                            preview_translated_job(
                                job_file,
                                start_seconds=0,
                                duration_seconds=1,
                                hardware_encoding=False,
                                max_resolution=720,
                            )
                    ass = pysubs2.load(str(artifacts / "preview.ass"))

                self.assertEqual(captured["output_dimensions"], (1280, 720))
                self.assertEqual(captured["video_bitrate"], "3M")
                self.assertEqual(
                    (check.call_args.kwargs["video_width"], check.call_args.kwargs["video_height"]),
                    (1280, 720),
                )
                self.assertEqual(ass.styles["Target"].fontsize, default_target_size(720))


if __name__ == "__main__":
    unittest.main()
