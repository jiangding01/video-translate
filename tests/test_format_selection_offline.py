"""离线真实格式选择：用本机 yt-dlp 的 ``--load-info-json`` 跑 XVT 实际下发的 ``-f`` / ``-S``。

``-f`` 与 ``-S`` 一律从 ``download_remote_media`` **真实拼出的下载命令**里取，不在测试里
抄一份选择器：抄的话旧代码换了选择器，这里照旧全绿，证伪不了任何东西。

夹具形状照 yt-dlp YouTube 提取器（``yt_dlp/extractor/youtube/_video.py`` 的
``get_language_code_and_preference`` 与其后按 ``language_map`` 回写偏好的那段）构造：

* 纯视频流没有 ``audioTrack``，``language`` 为 None、``language_preference`` 一律 -1；
* 音频流与渐进流带 ``language``；多音轨视频里原音音轨的 ``language_preference`` 是 10，
  渐进流 18 的语言等于原音时同样被回写成 10——这正是「整段只下到 360p」那个缺陷的形状。

不联网：``--load-info-json`` 加 ``--skip-download`` 只做格式选择。本机没有 yt-dlp 时跳过。

**CI 安装了固定版本的 yt-dlp，并通过 ``XVT_REQUIRE_YT_DLP=1`` 强制运行；本地没有 yt-dlp
时跳过**（``pytest -rs`` 可见原因）。B1（多音轨视频只下到 360p）的真实选择语义只有这里
能验：改动 ``download.py`` 的选择器或排序参数之后，先确认本机 ``yt-dlp`` 在 PATH 上，再跑
本文件。
"""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from xvt.download import download_remote_media
from xvt.process import CommandResult, run_command

YOUTUBE_URL = "https://www.youtube.com/watch?v=abcdefghijk"
GENERIC_URL = "https://example.com/video"
CAP = 1080


def _video(format_id, width, height, tbr):
    return {
        "format_id": format_id,
        "url": f"https://media.example.invalid/{format_id}",
        "ext": "mp4",
        "protocol": "https",
        "vcodec": "avc1.640028",
        "acodec": "none",
        "width": width,
        "height": height,
        "fps": 30,
        "tbr": tbr,
        "filesize": tbr * 1000,
        "language": None,
        "language_preference": -1,
    }


def _audio(format_id, language, preference):
    return {
        "format_id": format_id,
        "url": f"https://media.example.invalid/{format_id}",
        "ext": "m4a",
        "protocol": "https",
        "vcodec": "none",
        "acodec": "mp4a.40.2",
        "abr": 128,
        "asr": 44100,
        "tbr": 128,
        "filesize": 128_000,
        "language": language,
        "language_preference": preference,
    }


def _progressive(format_id, width, height, tbr, language, preference):
    return {
        "format_id": format_id,
        "url": f"https://media.example.invalid/{format_id}",
        "ext": "mp4",
        "protocol": "https",
        "vcodec": "avc1.42001E",
        "acodec": "mp4a.40.2",
        "width": width,
        "height": height,
        "fps": 30,
        "tbr": tbr,
        "filesize": tbr * 1000,
        "language": language,
        "language_preference": preference,
    }


_LANDSCAPE_LADDER = [
    _video("160", 256, 144, 100),
    _video("134", 640, 360, 300),
    _video("136", 1280, 720, 1500),
    _video("137", 1920, 1080, 3000),
    _video("271", 2560, 1440, 6000),
    _video("313", 3840, 2160, 12000),
]
_PORTRAIT_LADDER = [
    _video("134", 360, 640, 300),
    _video("136", 720, 1280, 1500),
    _video("137", 1080, 1920, 3000),
    _video("313", 2160, 3840, 12000),
]
_MULTITRACK_AUDIO = [
    _audio("140-0", "en", 10),
    _audio("140-1", "bn", -1),
    _audio("140-2", "ja", -1),
]

# 名称 → (URL, formats, 上限 1080 时期望的 format_id, 无上限时期望的 format_id)
CASES = {
    "youtube_landscape_single_language": (
        YOUTUBE_URL,
        [*_LANDSCAPE_LADDER, _audio("140", "en", -1), _progressive("18", 640, 360, 500, "en", -1)],
        "137+140",
        "313+140",
    ),
    "youtube_portrait": (
        YOUTUBE_URL,
        [*_PORTRAIT_LADDER, _audio("140", "en", -1), _progressive("18", 360, 640, 500, "en", -1)],
        "137+140",
        "313+140",
    ),
    "youtube_only_2160": (
        YOUTUBE_URL,
        [_video("313", 3840, 2160, 12000), _audio("140", "en", -1)],
        "313+140",
        "313+140",
    ),
    "youtube_merged_only": (
        YOUTUBE_URL,
        [
            _progressive("hls-720", 1280, 720, 1500, "en", -1),
            _progressive("hls-1080", 1920, 1080, 3000, "en", -1),
            _progressive("hls-2160", 3840, 2160, 12000, "en", -1),
        ],
        "hls-1080",
        "hls-2160",
    ),
    "youtube_multitrack_without_progressive": (
        YOUTUBE_URL,
        [*_LANDSCAPE_LADDER, *_MULTITRACK_AUDIO],
        "137+140-0",
        "313+140-0",
    ),
    "youtube_multitrack_progressive_18_original_audio": (
        YOUTUBE_URL,
        [
            *_LANDSCAPE_LADDER,
            *_MULTITRACK_AUDIO,
            _progressive("18", 640, 360, 500, "en", 10),
        ],
        "137+140-0",
        "313+140-0",
    ),
    "generic_merged_1080_beats_video_only_720": (
        GENERIC_URL,
        [
            _video("dash-720", 1280, 720, 1500),
            _audio("dash-audio", None, -1),
            _progressive("mp4-1080", 1920, 1080, 3000, None, -1),
        ],
        "mp4-1080",
        "mp4-1080",
    ),
    # X1（E16 调研补的覆盖缺口）：渐进低清 + 纯视频高清 + 分离音频。两种选择器都必须
    # 选「纯视频高清 + 分离音频」，不得退到自带音频的 360p 渐进流——以后改选择器（例如
    # 调研里的 `b[acodec~=.]/...` 变体）会在这里现形。期望值来自本机 yt-dlp 离线实测。
    "youtube_x1_progressive_low_video_only_high_split_audio": (
        YOUTUBE_URL,
        [
            _progressive("mp4-360", 640, 360, 500, None, -1),
            _video("dash-1080", 1920, 1080, 3000),
            _video("dash-2160", 3840, 2160, 12000),
            _audio("dash-audio", None, -1),
        ],
        "dash-1080+dash-audio",
        "dash-2160+dash-audio",
    ),
    "generic_x1_progressive_low_video_only_high_split_audio": (
        GENERIC_URL,
        [
            _progressive("mp4-360", 640, 360, 500, None, -1),
            _video("dash-1080", 1920, 1080, 3000),
            _video("dash-2160", 3840, 2160, 12000),
            _audio("dash-audio", None, -1),
        ],
        "dash-1080+dash-audio",
        "dash-2160+dash-audio",
    ),
    "generic_merged_only_vimeo_hls": (
        GENERIC_URL,
        [
            _progressive("hls-540", 960, 540, 1000, None, -1),
            _progressive("hls-1080", 1920, 1080, 3000, None, -1),
            _progressive("hls-2160", 3840, 2160, 12000, None, -1),
        ],
        "hls-1080",
        "hls-2160",
    ),
}


def _production_format_args(url, **download_kwargs):
    """``download_remote_media`` 真实下载命令里的 ``-f`` 值与 ``--format-sort-force -S`` 段。"""

    calls = []
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        downloaded = root / "source.mp4"

        def runner(args, **kwargs):
            calls.append(list(args))
            if "--dump-single-json" in args:
                return CommandResult(tuple(args), 0, "{}", "")
            downloaded.write_bytes(b"video")
            return CommandResult(tuple(args), 0, f"{downloaded}\n", "")

        download_remote_media(url, root, runner=runner, **download_kwargs)
    download = calls[-1]
    assert "--dump-single-json" not in download
    selector = download[download.index("-f") + 1]
    sort_index = download.index("--format-sort-force")
    return selector, download[sort_index : sort_index + 3]


class OfflineFormatSelectionTest(unittest.TestCase):
    def setUp(self):
        if shutil.which("yt-dlp") is None:
            if os.environ.get("XVT_REQUIRE_YT_DLP") == "1":
                self.fail(
                    "找不到 yt-dlp：XVT_REQUIRE_YT_DLP=1 要求离线格式选择测试必须运行，不得静默跳过"
                )
            self.skipTest("本机没有 yt-dlp：离线格式选择测试需要真实的 yt-dlp 跑 --load-info-json")
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)

    def _select(self, name, url, formats, selector, sort_args):
        info_path = self.directory / f"{name}.info.json"
        info_path.write_text(
            json.dumps(
                {
                    "_type": "video",
                    "id": "abcdefghijk",
                    "title": name,
                    "duration": 60,
                    "extractor": "youtube" if url == YOUTUBE_URL else "generic",
                    "extractor_key": "Youtube" if url == YOUTUBE_URL else "Generic",
                    "webpage_url": url,
                    "original_url": url,
                    "formats": formats,
                }
            )
        )
        result = run_command(
            [
                "yt-dlp",
                "--ignore-config",
                "--no-warnings",
                "--load-info-json",
                str(info_path),
                "-f",
                selector,
                *sort_args,
                "--skip-download",
                "--print",
                "format_id",
            ],
            timeout=60,
        )
        return result.stdout.strip()

    def _assert_case(self, name, *, capped):
        url, formats, expected_capped, expected_uncapped = CASES[name]
        kwargs = {"max_resolution": CAP} if capped else {}
        selector, sort_args = _production_format_args(url, **kwargs)
        self.assertEqual(
            self._select(name, url, formats, selector, sort_args),
            expected_capped if capped else expected_uncapped,
            f"{name}: -f {selector} {' '.join(sort_args)}",
        )

    def test_uncapped_selection(self):
        for name in CASES:
            with self.subTest(name=name):
                self._assert_case(name, capped=False)

    def test_capped_selection(self):
        for name in CASES:
            with self.subTest(name=name):
                self._assert_case(name, capped=True)

    def test_youtube_multitrack_progressive_18_does_not_win(self):
        """B1：多音轨视频里带原音标记的渐进流 18 不得压过纯视频流（红先）。

        旧选择器 ``bv*+ba/b`` 在 ``-S lang,res`` 下把 18（640x360，自带原音）排到所有纯视频流
        之前，整段只下到 360p，带不带上限都一样。
        """

        self._assert_case("youtube_multitrack_progressive_18_original_audio", capped=False)


if __name__ == "__main__":
    unittest.main()
