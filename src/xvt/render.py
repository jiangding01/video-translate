from __future__ import annotations

import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pysubs2

from xvt.models import Cue
from xvt.process import run_command
from xvt.segment import wrap_overflowing_target
from xvt.subtitles import normalize_display_text

# libass 的 fontselect 告警，实测形如（macOS / ffmpeg 链接的 libass.9，默认 loglevel 下可见）
# ``fontselect: failed to find any fallback with glyph 0x1E900 for font:``
# ``(Hiragino Sans GB, 700, 0)``，并且**逐帧各报一次**，同一码位会重复出现。
# 码位是主载荷，``for font:`` 那段设为可选：触发判定仍用下面那条子串（它是既有的、
# 已经在用的条件），这条正则只负责**尽力**取出码位与字体名，取不到就退回原来的笼统降级。
_GLYPH_FALLBACK_MARKER = "failed to find any fallback with glyph"
_GLYPH_FALLBACK_RE = re.compile(
    rf"{_GLYPH_FALLBACK_MARKER} 0x([0-9A-Fa-f]+)(?: for font: \(([^,)]*))?"
)


class FontGlyphError(ValueError):
    """libass 明确说某个码位在任何回退字体里都找不到字形。

    刻意做成 ``ValueError`` 的子类：``qa.check_subtitles`` 既有的
    ``except (CommandError, ValueError, OSError)`` 原样兜底，缺字之外的测量失败
    （ffmpeg 缺失、超时、bbox 解析不出）行为一字不变，只有这一类才额外归属到
    具体 cue。它在 qa 内部就被吃掉，不出 CLI，因此不进 ``errors.py`` 的异常族
    （那里是退出码语义的单一事实来源）。
    """

    def __init__(self, codepoints: tuple[int, ...], fonts: tuple[str, ...]) -> None:
        self.codepoints = codepoints
        self.fonts = fonts
        super().__init__("subtitle font cannot render every glyph")


def _missing_glyphs(stderr: str) -> tuple[tuple[int, ...], tuple[str, ...]]:
    """取出缺字码位与报告缺字的字体名，各自去重保序。

    libass 逐帧各报一次，同一码位会重复出现（实测两帧两条），所以必须去重。
    """

    codepoints: dict[int, None] = {}
    fonts: dict[str, None] = {}
    for raw_codepoint, font in _GLYPH_FALLBACK_RE.findall(stderr):
        codepoint = int(raw_codepoint, 16)
        if codepoint > 0x10FFFF:
            # 越界码位 ``chr()`` 会抛，而这是在异常处理路径上，不能再炸一次。
            continue
        codepoints[codepoint] = None
        if font and font.strip():
            fonts[font.strip()] = None
    return tuple(codepoints), tuple(fonts)


@dataclass(frozen=True, slots=True)
class AssStyleOptions:
    target_font: str | None = None
    source_font: str | None = None
    target_size: int | None = None
    source_size: int | None = None
    margin_vertical: int = 16


def escape_ass_text(text: str) -> str:
    """转义 cue 文本里的花括号，避免被 libass 当成覆盖标签块吞掉。

    ASS 用 ``{...}`` 包裹覆盖标签，未转义时译文里的字面 ``{x}`` 会被静默丢弃，
    而 ``{\\an8}`` 之类会真的改变字幕位置。``\\{`` / ``\\}`` 是 libass 的扩展转义
    （VSFilter 不支持），本项目烧录固定走 ffmpeg/libass，可以接受。
    反斜杠刻意不处理：ASS 没有标准的反斜杠转义，而 libass 逐字符解析下未知的
    ``\\x`` 序列（含结尾悬挂的 ``\\``）会被原样输出，转义反而会引入可见杂字符。
    """

    return text.replace("{", "\\{").replace("}", "\\}")


def _target_ass_text(cue: Cue, *, video_width: int, video_height: int) -> str:
    """译文的 ASS 事件文本：归一化 → 超限才换行 → 逐行转义 → ``\\N`` 拼接。

    ASS 写出与 libass 测量共用这一份，和 ``qa._overflow_risk`` 一样只经
    ``segment.wrap_overflowing_target`` 决定切不切、怎么切，QA 量的就是烧出去的。
    整段不超限（或切不开）时与换行引入前逐字相同。
    """

    normalized = normalize_display_text(cue.target_text or "")
    lines = wrap_overflowing_target(
        normalized, cue.target_language, video_width=video_width, video_height=video_height
    )
    if lines is None:
        return escape_ass_text(normalized)
    # `\N` 是这里刻意拼接的换行结构，不参与转义。
    return "\\N".join(escape_ass_text(line) for line in lines)


def font_for_language(language: str | None, platform_name: str | None = None) -> str:
    normalized = (language or "").casefold()
    platform_key = platform_name or sys.platform
    if platform_key == "win32":
        if normalized.startswith("zh"):
            return "Microsoft YaHei"
        if normalized.startswith("ja"):
            return "Yu Gothic"
        if normalized.startswith("ko"):
            return "Malgun Gothic"
        return "Arial"
    if platform_key != "darwin":
        if normalized.startswith("zh"):
            return "Noto Sans CJK SC"
        if normalized.startswith("ja"):
            return "Noto Sans CJK JP"
        if normalized.startswith("ko"):
            return "Noto Sans CJK KR"
        if normalized.startswith(("ar", "fa", "ur")):
            return "Noto Sans Arabic"
        return "DejaVu Sans"
    if normalized.startswith("zh"):
        return "Hiragino Sans GB"
    if normalized.startswith("ja"):
        return "Hiragino Sans"
    if normalized.startswith("ko"):
        return "Apple SD Gothic Neo"
    if normalized.startswith(("ar", "fa", "ur")):
        return "Geeza Pro"
    return "Helvetica"


def effective_dimensions(width: int, height: int, max_resolution: int | None) -> tuple[int, int]:
    """成品画幅：短边不超过 ``max_resolution``，只缩小不放大。

    ``max_resolution`` 为 None 或短边已不超过上限时原样返回。否则短边恰好设为 N
    （N 为偶数，调用方保证），长边按比例换算后取最近的偶数——长边不受上限约束，
    所以向最近偶数取整不会违反语义。
    """

    if max_resolution is None:
        return width, height
    short_side = min(width, height)
    if short_side <= max_resolution:
        return width, height

    def scaled_even(value: int) -> int:
        return 2 * round(value * max_resolution / short_side / 2)

    if width <= height:
        return max_resolution, scaled_even(height)
    return scaled_even(width), max_resolution


def default_target_size(video_height: int) -> int:
    if video_height <= 480:
        return 22
    if video_height <= 720:
        return 22
    return 20


def resolved_style_binding(
    cues: list[Cue],
    *,
    video_height: int,
    options: AssStyleOptions = AssStyleOptions(),
    platform_name: str | None = None,
) -> dict[str, Any]:
    """实际生效的 ASS 样式：字体与字号**推导之后的输出**，不是「用户指定了什么」。

    ``AssStyleOptions`` 记的是用户的显式覆盖（没指定就是 ``None``），而真正拿去渲染与
    测量的字体由 ``font_for_language`` 按语言与平台推导、字号由 ``default_target_size``
    按画幅推导。只绑定前者挡不住跨机错配：同一个 Job 在 macOS 与 Linux 上
    ``style_options`` 逐字节相同、实际字体却是 Hiragino 与 Noto，布局 QA 的复用判定会把
    两种环境混同——而约束 4 要求「不跨画幅或字体复用」，画幅记了、字体一直没记。

    字号一并记，理由不是顺手：``default_target_size`` 或 ``/1.7`` 比例一改，
    ``style_options`` 加画幅的比较照样相等、复用照样放行，而旧报告的测量已经失真。
    绑定的是推导算法的**输出**，字体字号同理。

    ``qa.check_subtitles`` 与 ``_styled_subtitles`` **共用这一份**，不是各自实现一遍相同
    推导：两边一旦漂移，报告记下的就不是测量时真正用的样式，而它看起来像绑定了——那比
    不记更糟，因为复用判定会拿一个假值去比对。``tests/test_render.py`` 有对象身份与行为
    两层钉子守着这件事。

    ``platform_name`` 只为可测性存在（``font_for_language`` 本就收这个参数）：留空走
    ``sys.platform``，跨平台用例显式传值，免得测试去 mock 全局状态。
    """

    target_size = options.target_size or default_target_size(video_height)
    source_size = options.source_size or max(8, round(target_size / 1.7))
    target_language = next((cue.target_language for cue in cues if cue.target_language), None)
    source_language = next((cue.source_language for cue in cues if cue.source_language), None)
    return {
        "target_font": options.target_font or font_for_language(target_language, platform_name),
        "source_font": options.source_font or font_for_language(source_language, platform_name),
        "target_size": target_size,
        "source_size": source_size,
    }


def _styled_subtitles(
    cues: list[Cue],
    *,
    video_width: int,
    video_height: int,
    options: AssStyleOptions = AssStyleOptions(),
) -> pysubs2.SSAFile:
    if video_width <= 0 or video_height <= 0:
        raise ValueError("video dimensions must be positive")

    # 与 qa 报告 layout["resolved_style"] 共用同一份推导，不在这里重算（见该函数 docstring）。
    binding = resolved_style_binding(cues, video_height=video_height, options=options)

    subtitles = pysubs2.SSAFile()
    subtitles.info["PlayResY"] = "288"
    subtitles.info["PlayResX"] = str(round(288 * video_width / video_height))
    subtitles.info["WrapStyle"] = "2"
    subtitles.info["ScaledBorderAndShadow"] = "yes"
    subtitles.styles["Target"] = pysubs2.SSAStyle(
        fontname=binding["target_font"],
        fontsize=binding["target_size"],
        bold=True,
        alignment=pysubs2.Alignment.BOTTOM_CENTER,
        marginv=options.margin_vertical,
        outline=1.2,
        shadow=0,
    )
    subtitles.styles["Source"] = pysubs2.SSAStyle(
        fontname=binding["source_font"],
        fontsize=binding["source_size"],
        bold=False,
        alignment=pysubs2.Alignment.BOTTOM_CENTER,
        marginv=options.margin_vertical,
        outline=1.0,
        shadow=0,
    )
    return subtitles


def measure_bilingual_line_widths(
    cues: list[Cue],
    *,
    video_width: int,
    video_height: int,
    options: AssStyleOptions = AssStyleOptions(),
) -> dict[tuple[int, str], tuple[int, int]]:
    """用烧录样式与 libass 测量可见文字及描边，单位为 ASS 坐标像素。"""
    subtitles = _styled_subtitles(
        cues, video_width=video_width, video_height=video_height, options=options
    )
    available = int(subtitles.info["PlayResX"])
    # 扩大画布测自然宽度；碰到测量边界时仍判为超宽，不把裁切后的宽度当通过。
    canvas_width = max(4096, available * 2)
    subtitles.info["PlayResX"] = str(canvas_width)
    entries = []
    limits = []
    for role, name in (("target", "Target"), ("source", "Source")):
        style = subtitles.styles[name]
        limits.append(available - style.marginl - style.marginr)
        style.alignment = pysubs2.Alignment.MIDDLE_LEFT
        style.marginl = 32
        style.marginr = 0
        style.outlinecolor = style.primarycolor
        for cue in cues:
            text = cue.target_text if role == "target" else cue.source_text
            if not text or not text.strip():
                continue
            index = len(entries)
            entries.append((cue.id, role, limits[-1]))
            subtitles.events.append(
                pysubs2.SSAEvent(
                    start=index * 1000,
                    end=(index + 1) * 1000,
                    style=name,
                    text=(
                        _target_ass_text(cue, video_width=video_width, video_height=video_height)
                        if role == "target"
                        else escape_ass_text(normalize_display_text(text))
                    ),
                )
            )
    if not entries:
        return {}
    with tempfile.TemporaryDirectory(prefix="xvt-layout-") as directory:
        path = Path(directory) / "measure.ass"
        subtitles.save(str(path), encoding="utf-8")
        result = run_command(
            [
                "ffmpeg",
                "-hide_banner",
                "-nostdin",
                "-f",
                "lavfi",
                "-i",
                f"color=black@0:s={canvas_width}x288:r=1:d={len(entries)},format=rgba",
                "-vf",
                "ass=filename=measure.ass:alpha=1,extractplanes=a,bbox=min_val=0",
                "-frames:v",
                str(len(entries)),
                "-f",
                "null",
                "-",
            ],
            cwd=directory,
            timeout=60,
        )
    if _GLYPH_FALLBACK_MARKER in result.stderr:
        raise FontGlyphError(*_missing_glyphs(result.stderr))
    measured = {}
    seen_frames: set[int] = set()
    pattern = r"n:(\d+)\s+pts:.*?x1:(\d+) x2:(\d+).*?w:(\d+) h:(\d+)"
    for match in re.finditer(pattern, result.stderr):
        index, left, right, width, height = map(int, match.groups())
        if (
            index in seen_frames
            or index >= len(entries)
            or height <= 0
            or width <= 0
            or width != right - left + 1
        ):
            raise ValueError("invalid subtitle width measurement")
        seen_frames.add(index)
        cue_id, role, limit = entries[index]
        if left == 0 or right >= canvas_width - 1:
            width = max(width, limit + 1)
        measured[(cue_id, role)] = (width, limit)
    if len(measured) != len(entries):
        raise ValueError("incomplete subtitle width measurement")
    return measured


def _bilingual_ass_file(
    cues: list[Cue],
    *,
    video_width: int,
    video_height: int,
    options: AssStyleOptions,
) -> pysubs2.SSAFile:
    subtitles = _styled_subtitles(
        cues, video_width=video_width, video_height=video_height, options=options
    )

    for cue in cues:
        if not cue.target_text:
            raise ValueError(f"cue {cue.id} has no translated text")
        target_text = _target_ass_text(cue, video_width=video_width, video_height=video_height)
        source_text = escape_ass_text(normalize_display_text(cue.source_text))
        # `\N` 与 `{\rSource}` 是这里刻意拼接的换行与样式切换结构，不参与转义。
        text = f"{target_text}\\N{{\\rSource}}{source_text}"
        subtitles.events.append(
            pysubs2.SSAEvent(
                start=cue.start_ms,
                end=cue.end_ms,
                style="Target",
                text=text,
            )
        )
    return subtitles


def bilingual_ass_text(
    cues: list[Cue],
    *,
    video_width: int,
    video_height: int,
    options: AssStyleOptions = AssStyleOptions(),
) -> str:
    """按给定 cue、画幅与样式渲染出的双语 ASS 文本，与 `save_bilingual_ass` 落盘内容同源。

    两者共用 `_bilingual_ass_file`，pysubs2 的 `to_string` 与 `save` 走同一个 `to_file`，
    输出不带时间戳，因此同输入逐字相同。供烧录腿判定磁盘上的 ASS 是否仍是当前配置的产物。
    """

    return _bilingual_ass_file(
        cues, video_width=video_width, video_height=video_height, options=options
    ).to_string("ass")


def save_bilingual_ass(
    cues: list[Cue],
    path: str | Path,
    *,
    video_width: int,
    video_height: int,
    options: AssStyleOptions = AssStyleOptions(),
) -> Path:
    subtitles = _bilingual_ass_file(
        cues, video_width=video_width, video_height=video_height, options=options
    )
    output_path = Path(path).expanduser()
    if output_path.suffix.casefold() != ".ass":
        raise ValueError("bilingual subtitle output must use the .ass extension")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    subtitles.save(str(output_path), encoding="utf-8")
    return output_path
