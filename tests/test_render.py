import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import pysubs2

import xvt.qa
import xvt.render
from xvt.job_store import create_job
from xvt.models import Cue
from xvt.pipeline.common import load_cues
from xvt.pipeline.translation import _render_translated_outputs
from xvt.process import CommandResult
from xvt.qa import display_width_limit
from xvt.render import (
    AssStyleOptions,
    _styled_subtitles,
    default_target_size,
    effective_dimensions,
    font_for_language,
    measure_bilingual_line_widths,
    resolved_style_binding,
    save_bilingual_ass,
)
from xvt.segment import SegmentationConfig
from xvt.workflow_config import WorkflowConfig, set_workflow_config


class ResolvedStyleBindingTest(unittest.TestCase):
    """`resolved_style_binding` 是 qa 报告与 ASS 渲染**共用**的样式推导。

    E2（2026-11-01 验收发现清单）：`layout` 此前只记 `AssStyleOptions` 里用户的显式
    覆盖，实际字体由 `font_for_language` 按语言与平台推导却从未落盘，于是同一个 Job
    在 macOS 与 Linux 上 `style_options` 逐字节相同、真实字体却不同，烧录腿的复用判定
    把两种环境混同了。
    """

    @staticmethod
    def _cues() -> list[Cue]:
        return [
            Cue(
                1,
                0,
                1000,
                "Hello",
                target_text="你好",
                source_language="en",
                target_language="zh-CN",
            )
        ]

    def test_platform_changes_the_resolved_fonts(self) -> None:
        """E2 要防的就是这个：同一份输入，换平台就该换字体。"""

        darwin = resolved_style_binding(self._cues(), video_height=1080, platform_name="darwin")
        linux = resolved_style_binding(self._cues(), video_height=1080, platform_name="linux")
        self.assertEqual(darwin["target_font"], "Hiragino Sans GB")
        self.assertEqual(linux["target_font"], "Noto Sans CJK SC")
        self.assertNotEqual(darwin, linux)

    def test_explicit_options_win_over_platform_defaults(self) -> None:
        """用户显式指定时不走 font_for_language，两个平台结果相同。"""

        options = AssStyleOptions(target_font="My Sans", source_font="My Serif", target_size=30)
        darwin = resolved_style_binding(
            self._cues(), video_height=1080, options=options, platform_name="darwin"
        )
        linux = resolved_style_binding(
            self._cues(), video_height=1080, options=options, platform_name="linux"
        )
        self.assertEqual(darwin, linux)
        self.assertEqual(darwin["target_font"], "My Sans")
        self.assertEqual(darwin["source_font"], "My Serif")
        self.assertEqual(darwin["target_size"], 30)

    def test_missing_languages_degrade_deterministically(self) -> None:
        """cue 没有语言字段时取值仍确定（走 font_for_language 的兜底分支）。"""

        bare = [Cue(1, 0, 1000, "Hello", target_text="你好")]
        first = resolved_style_binding(bare, video_height=1080, platform_name="linux")
        second = resolved_style_binding(bare, video_height=1080, platform_name="linux")
        self.assertEqual(first, second)
        self.assertEqual(first["target_font"], "DejaVu Sans")

    def test_sizes_follow_the_derivation_not_just_the_frame(self) -> None:
        """字号记的是推导**输出**：画幅相同也要跟着 default_target_size 的结果走。"""

        binding = resolved_style_binding(self._cues(), video_height=1080, platform_name="linux")
        self.assertEqual(binding["target_size"], default_target_size(1080))
        self.assertEqual(binding["source_size"], max(8, round(binding["target_size"] / 1.7)))

    def test_styled_subtitles_really_uses_the_shared_binding(self) -> None:
        """行为级同源钉子：ASS 样式里的字体字号必须等于 binding 的输出。

        光靠「qa 与 render import 同一个函数」钉不住 `_styled_subtitles` 内部是否真的
        走了它——内部完全可以自己再推一遍。这条比对真实产出的 SSAFile，漂移即红。
        """

        cues = self._cues()
        binding = resolved_style_binding(cues, video_height=1080)
        subtitles = _styled_subtitles(cues, video_width=1920, video_height=1080)
        self.assertEqual(subtitles.styles["Target"].fontname, binding["target_font"])
        self.assertEqual(subtitles.styles["Source"].fontname, binding["source_font"])
        self.assertEqual(subtitles.styles["Target"].fontsize, binding["target_size"])
        self.assertEqual(subtitles.styles["Source"].fontsize, binding["source_size"])

    def test_qa_and_render_share_one_implementation(self) -> None:
        """对象身份钉子：qa 侧不得自己复制一份推导。"""

        self.assertIs(xvt.qa.resolved_style_binding, xvt.render.resolved_style_binding)


class RenderTest(unittest.TestCase):
    def test_selects_fonts_for_supported_scripts(self) -> None:
        self.assertEqual(font_for_language("zh-CN", "darwin"), "Hiragino Sans GB")
        self.assertEqual(font_for_language("ja", "darwin"), "Hiragino Sans")
        self.assertEqual(font_for_language("ar", "darwin"), "Geeza Pro")
        self.assertEqual(font_for_language("zh-CN", "linux"), "Noto Sans CJK SC")
        self.assertEqual(font_for_language("en", "linux"), "DejaVu Sans")
        self.assertEqual(font_for_language("zh-CN", "win32"), "Microsoft YaHei")

    def test_balanced_segmentation_defaults(self) -> None:
        self.assertEqual(display_width_limit("en"), 64)
        self.assertEqual(display_width_limit("zh-CN"), 36)
        self.assertEqual(SegmentationConfig().pause_ms, 650)

    def test_saves_bilingual_ass_with_explicit_styles_and_playres(self) -> None:
        cue = Cue(
            id=1,
            start_ms=1000,
            end_ms=2500,
            source_text="Hello\nworld",
            target_text="你 好",
            source_language="en",
            target_language="zh-CN",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = save_bilingual_ass(
                [cue],
                Path(directory) / "bilingual.ass",
                video_width=1920,
                video_height=1080,
                options=AssStyleOptions(target_size=24),
            )
            subtitles = pysubs2.load(str(path))

        self.assertEqual(subtitles.info["PlayResY"], "288")
        self.assertEqual(subtitles.info["PlayResX"], "512")
        self.assertEqual(subtitles.styles["Target"].fontsize, 24)
        self.assertEqual(subtitles.styles["Source"].fontsize, 14)
        self.assertEqual(subtitles.events[0].style, "Target")
        self.assertIn(r"\N{\rSource}", subtitles.events[0].text)
        self.assertNotIn("Hello\\Nworld", subtitles.events[0].text)

    def test_escapes_literal_braces_in_cue_text(self) -> None:
        cue = Cue(
            id=1,
            start_ms=0,
            end_ms=1000,
            source_text="set {\\an8} here",
            target_text="变量 {x} 的值",
            source_language="en",
            target_language="zh-CN",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = save_bilingual_ass(
                [cue],
                Path(directory) / "bilingual.ass",
                video_width=1280,
                video_height=720,
            )
            content = path.read_text(encoding="utf-8")

        dialogue = next(line for line in content.splitlines() if line.startswith("Dialogue:"))
        self.assertIn(r"变量 \{x\} 的值", dialogue)
        self.assertIn(r"set \{\an8\} here", dialogue)
        # 刻意拼接的换行与样式切换结构必须保持原样。
        self.assertIn(r"\N{\rSource}", dialogue)
        self.assertNotIn(r"\N\{\rSource\}", dialogue)

    def _over_wide_cue(self) -> Cue:
        return Cue(
            id=1,
            start_ms=0,
            end_ms=4000,
            source_text="A short {source}",
            target_text="第一部分的译文内容{x}比较长，第二部分的译文内容{y}同样很长",
            source_language="en",
            target_language="zh-CN",
        )

    def test_over_wide_target_is_wrapped_into_two_escaped_lines(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = save_bilingual_ass(
                [self._over_wide_cue()],
                Path(directory) / "bilingual.ass",
                video_width=1920,
                video_height=1080,
            )
            content = path.read_text(encoding="utf-8")

        dialogue = next(line for line in content.splitlines() if line.startswith("Dialogue:"))
        # 译文行间一个 `\N`、译文与 `{\rSource}` 之间一个 `\N`，源文不换行。
        self.assertEqual(dialogue.count(r"\N"), 2)
        self.assertIn(
            r"第一部分的译文内容\{x\}比较长，\N第二部分的译文内容\{y\}同样很长\N{\rSource}",
            dialogue,
        )
        self.assertIn(r"A short \{source\}", dialogue)

    def test_target_within_limit_is_not_wrapped(self) -> None:
        cue = Cue(1, 0, 1000, "Hi", target_text="你好", target_language="zh-CN")
        with tempfile.TemporaryDirectory() as directory:
            path = save_bilingual_ass(
                [cue], Path(directory) / "bilingual.ass", video_width=1280, video_height=720
            )
            content = path.read_text(encoding="utf-8")

        dialogue = next(line for line in content.splitlines() if line.startswith("Dialogue:"))
        self.assertEqual(dialogue.count(r"\N"), 1)
        self.assertTrue(dialogue.endswith(r"你好\N{\rSource}Hi"))

    def test_measurement_uses_the_wrapped_target_text(self) -> None:
        captured: list[str] = []

        def run(_command, *, cwd, timeout):
            captured.append((Path(cwd) / "measure.ass").read_text(encoding="utf-8"))
            stderr = (
                "n:0 pts:0 x1:32 x2:331 y1:1 y2:40 w:300 h:40\n"
                "n:1 pts:1 x1:32 x2:131 y1:1 y2:20 w:100 h:20"
            )
            return CommandResult((), 0, "", stderr)

        with patch("xvt.render.run_command", side_effect=run):
            widths = measure_bilingual_line_widths(
                [self._over_wide_cue()], video_width=1920, video_height=1080
            )

        # 返回值形状不变：{(cue_id, role): (width, limit)}。
        self.assertEqual(set(widths), {(1, "target"), (1, "source")})
        self.assertEqual(widths[(1, "target")][0], 300)
        (content,) = captured
        events = [line for line in content.splitlines() if line.startswith("Dialogue:")]
        self.assertEqual(len(events), 2)
        self.assertIn(
            r"第一部分的译文内容\{x\}比较长，\N第二部分的译文内容\{y\}同样很长", events[0]
        )
        self.assertNotIn(r"\N", events[1])

    def test_rejects_missing_translation(self) -> None:
        cue = Cue(id=1, start_ms=0, end_ms=1000, source_text="Hello")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "no translated text"):
                save_bilingual_ass(
                    [cue],
                    Path(directory) / "bilingual.ass",
                    video_width=1280,
                    video_height=720,
                )


class BilingualAssTextSharesTheRenderLegTest(unittest.TestCase):
    """烧录腿第七项复用绑定（H1）的前提：渲染腿落盘的 ASS 与按同一输入重渲的文本逐字相同。

    走真实的渲染腿 `_render_translated_outputs`（内存里的 `translated`、workflow 固化的
    字体），烧录腿那一侧照真实路径从 `translated-cues.json` 经 `load_cues` 读回再调
    `bilingual_ass_text`，与 `_reusable_rendered_layout` 同样用 `read_text` 读盘比对。
    这个前提一破，复用会静默失效（每次工作流烧录多一次 libass 测量），这里先红。
    """

    def test_render_leg_ass_equals_the_text_the_burn_leg_regenerates(self) -> None:
        # 新符号只在用例内 import：旧代码上本文件其余用例照常可跑，红的只有这一条。
        from xvt.render import bilingual_ass_text

        cues = [
            Cue(
                1,
                0,
                1800,
                "set {\\an8} here",
                target_text="变量 {x} 的值",
                source_language="en",
                target_language="zh-CN",
            ),
            Cue(
                2,
                2000,
                5000,
                "A short {source}",
                target_text="第一部分的译文内容{x}比较长，第二部分的译文内容{y}同样很长",
                source_language="en",
                target_language="zh-CN",
            ),
            Cue(
                3,
                5200,
                7000,
                "Line one\nline two",
                target_text="第一行\n第二行",
                source_language="en",
                target_language="zh-CN",
            ),
        ]
        options = AssStyleOptions(target_font="Target Font", source_font="Source Font")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "input.mp4"
            media.write_bytes(b"video")
            job = create_job(str(media), root)
            set_workflow_config(
                job,
                WorkflowConfig(
                    target_language="zh-CN",
                    target_font=options.target_font,
                    source_font=options.source_font,
                ),
            )
            artifacts = root / "jobs" / job.id / "artifacts"
            artifacts.mkdir(parents=True)
            translated_path = artifacts / "translated-cues.json"
            translated_path.write_text(
                json.dumps([asdict(cue) for cue in cues], ensure_ascii=False), encoding="utf-8"
            )

            paths = _render_translated_outputs(
                job, cues, {"width": 1920, "height": 1080}, event_sink=None
            )
            ass_path = next(path for path in paths if path.suffix == ".ass")
            on_disk = ass_path.read_text(encoding="utf-8")
            regenerated = bilingual_ass_text(
                load_cues(translated_path),
                video_width=1920,
                video_height=1080,
                options=options,
            )

        # 输入确实覆盖了转义、超宽换行与 CJK，比较才有分量。
        self.assertIn(r"\{x\}", on_disk)
        self.assertIn(r"比较长，\N第二部分", on_disk)
        self.assertIn("Target Font", on_disk)
        self.assertEqual(on_disk, regenerated)


class EffectiveDimensionsTest(unittest.TestCase):
    def test_none_and_short_side_within_limit_return_source_unchanged(self) -> None:
        self.assertEqual(effective_dimensions(3840, 2160, None), (3840, 2160))
        self.assertEqual(effective_dimensions(1920, 1080, 1080), (1920, 1080))
        self.assertEqual(effective_dimensions(1280, 720, 1080), (1280, 720))
        # 竖屏按短边：1080x1920 的短边是 1080，不是 1920。
        self.assertEqual(effective_dimensions(1080, 1920, 1080), (1080, 1920))
        # 只缩小不放大。
        self.assertEqual(effective_dimensions(640, 360, 2160), (640, 360))

    def test_landscape_scales_short_side_to_the_limit(self) -> None:
        self.assertEqual(effective_dimensions(3840, 2160, 1080), (1920, 1080))
        self.assertEqual(effective_dimensions(3840, 2160, 720), (1280, 720))

    def test_portrait_scales_by_short_side_not_height(self) -> None:
        self.assertEqual(effective_dimensions(2160, 3840, 1080), (1080, 1920))
        self.assertEqual(effective_dimensions(1080, 1920, 720), (720, 1280))

    def test_long_side_rounds_to_the_nearest_even_number(self) -> None:
        # 1366x768 -> 短边 720，长边 1280.625 -> 最近偶数 1280。
        self.assertEqual(effective_dimensions(1366, 768, 720), (1280, 720))
        # 1000x720 在 N=480 时长边 666.67 -> 最近偶数 666（而不是向上取到 668）。
        self.assertEqual(effective_dimensions(1000, 720, 480), (666, 480))
        # 向上取整的方向：1001x720 -> 667.33 最近偶数 668。
        self.assertEqual(effective_dimensions(1001, 720, 480), (668, 480))

    def test_short_side_is_exactly_the_limit_and_result_is_even(self) -> None:
        for width, height in ((1920, 1080), (1366, 768), (1001, 721), (721, 1001), (1080, 1080)):
            with self.subTest(width=width, height=height):
                scaled = effective_dimensions(width, height, 480)
                self.assertEqual(min(scaled), 480)
                self.assertEqual(scaled[0] % 2, 0)
                self.assertEqual(scaled[1] % 2, 0)


if __name__ == "__main__":
    unittest.main()
