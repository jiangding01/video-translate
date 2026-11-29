import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from xvt import download as download_module
from xvt.download import (
    VIDEO_FORMAT_SELECTOR,
    download_remote_media,
    download_remote_subtitles,
    inspect_remote,
    select_subtitle_language,
)
from xvt.errors import DependencyError
from xvt.process import CommandError, CommandResult


class DownloadTest(unittest.TestCase):
    def test_anonymous_inspection_ignores_config_and_cookie_but_keeps_proxy(self) -> None:
        def runner(args):
            self.assertIn("--ignore-config", args)
            self.assertNotIn("--cookies-from-browser", args)
            self.assertIn("--proxy", args)
            return CommandResult(tuple(args), 0, '{"id":"abc"}', "")

        inspect_remote(
            "https://youtu.be/abc",
            cookies_from_browser="chrome",
            proxy="http://127.0.0.1:7890",
            anonymous=True,
            runner=runner,
        )

    def test_anonymous_subtitle_download_ignores_config_and_cookie_but_keeps_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def runner(args):
                self.assertIn("--ignore-config", args)
                self.assertNotIn("--cookies-from-browser", args)
                self.assertIn("--proxy", args)
                self.assertIn("--write-subs", args)
                (root / "source.en.srt").write_text("subtitle", encoding="utf-8")
                return CommandResult(tuple(args), 0, "", "")

            download_remote_subtitles(
                "https://youtu.be/abc",
                root,
                language="en",
                cookies_from_browser="chrome",
                proxy="http://127.0.0.1:7890",
                anonymous=True,
                runner=runner,
            )

    def test_remote_inspection_forwards_explicit_access_options(self) -> None:
        def runner(args):
            self.assertIn("--cookies-from-browser", args)
            self.assertIn("chrome", args)
            self.assertIn("--proxy", args)
            return CommandResult(
                tuple(args),
                0,
                '{"id":"abc","title":"Example","duration":5}',
                "",
            )

        info = inspect_remote(
            "https://youtu.be/abc",
            cookies_from_browser="chrome",
            proxy="http://127.0.0.1:7890",
            runner=runner,
        )

        self.assertEqual(info.id, "abc")

    def test_selects_exact_or_regional_subtitle_language(self) -> None:
        self.assertEqual(select_subtitle_language("en", ("fr", "en-US")), "en-US")
        self.assertEqual(select_subtitle_language("zh-CN", ("zh-CN", "zh-TW")), "zh-CN")
        self.assertIsNone(select_subtitle_language("ja", ("en", "zh-CN")))

    def test_output_template_escapes_literal_percent_in_the_job_directory(self) -> None:
        """yt-dlp 会展开 `-o` 值里**目录部分**的模板字段，字面量 `%` 必须写成 `%%`。

        实测（yt-dlp 2026.08.19，离线 `--load-info-json ... --print filename`）：
        `-o '/Users/x/My %(title)s videos/source.%(ext)s'` 打印
        `/Users/x/My PWNED TITLE videos/source.mp4`——文件落到 Job 目录之外；
        `'/Users/x/100%% done/source.%(ext)s'` 打印 `/Users/x/100% done/source.mp4`，
        转义后回到用户真正的目录名。
        """

        for name, download in (
            (
                "download_remote_subtitles",
                lambda root, runner: download_remote_subtitles(
                    "https://youtu.be/abc", root, language="en", runner=runner
                ),
            ),
            (
                "download_remote_media",
                lambda root, runner: download_remote_media(
                    "https://youtu.be/abc", root, audio_only=True, runner=runner
                ),
            ),
        ):
            with self.subTest(download=name):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory) / "My %(title)s videos"
                    root.mkdir()
                    captured: list[tuple[str, ...]] = []

                    def runner(args, root=root, captured=captured):
                        captured.append(tuple(args))
                        (root / "source.en.srt").write_text("subtitle", encoding="utf-8")
                        (root / "source.m4a").write_bytes(b"audio")
                        return CommandResult(tuple(args), 0, str(root / "source.m4a"), "")

                    download(root, runner)

                template = captured[0][captured[0].index("-o") + 1]
                self.assertEqual(template, f"{root}".replace("%", "%%") + "/source.%(ext)s")
                self.assertIn("%%(title)s", template)
                self.assertTrue(template.endswith("/source.%(ext)s"))

    def test_downloads_remote_subtitles_without_media(self) -> None:
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def runner(args):
                calls.append(args)
                (root / "source.en.srt").write_text("subtitle", encoding="utf-8")
                return CommandResult(tuple(args), 0, "", "")

            result = download_remote_subtitles(
                "https://youtu.be/abc",
                root,
                language="en",
                runner=runner,
            )

        self.assertEqual(result.name, "source.en.srt")
        self.assertIn("--skip-download", calls[0])
        self.assertIn("--write-subs", calls[0])
        self.assertNotIn("--write-auto-subs", calls[0])

    def test_picks_requested_language_when_several_subtitle_files_exist(self) -> None:
        cases = (
            # (写出的文件, 请求语言, 期望文件)
            (("source.de.srt", "source.en.srt", "source.zh-Hans.srt"), "en", "source.en.srt"),
            (
                ("source.de.srt", "source.en.srt", "source.zh-Hans.srt"),
                "zh-Hans",
                "source.zh-Hans.srt",
            ),
            (("source.de.srt", "source.zh-Hans.srt"), "zh", "source.zh-Hans.srt"),
            # yt-dlp 的 -orig 变体没有精确命中，仍应按语言前缀选中。
            (("source.de.srt", "source.en-orig.srt"), "en", "source.en-orig.srt"),
            # 大小写不敏感。
            (("source.de.srt", "source.EN.srt"), "en", "source.EN.srt"),
            # 无命中时退回既有 sorted glob 行为。
            (("source.de.srt", "source.fr.srt"), "en", "source.de.srt"),
        )
        for written, language, expected in cases:
            with self.subTest(language=language, written=written):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)

                    def runner(args, files=written):
                        for name in files:
                            (root / name).write_text("subtitle", encoding="utf-8")
                        return CommandResult(tuple(args), 0, "", "")

                    result = download_remote_subtitles(
                        "https://youtu.be/abc",
                        root,
                        language=language,
                        runner=runner,
                    )

                self.assertEqual(result.name, expected)

    def test_downloads_audio_without_using_browser_cookies_by_default(self) -> None:
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloaded = root / "source.m4a"

            def runner(args):
                calls.append(args)
                downloaded.write_bytes(b"audio")
                return CommandResult(tuple(args), 0, f"{downloaded}\n", "")

            result = download_remote_media(
                "https://www.youtube.com/watch?v=abc",
                root,
                audio_only=True,
                runner=runner,
            )

        self.assertEqual(result, downloaded.resolve())
        self.assertIn("bestaudio/best", calls[0])
        self.assertNotIn("--cookies-from-browser", calls[0])

    def _direct_download_calls(self, url, **kwargs):
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloaded = root / "source.mp4"

            def runner(args, **kwargs):
                calls.append(args)
                downloaded.write_bytes(b"video")
                return CommandResult(tuple(args), 0, f"{downloaded}\n", "")

            download_remote_media(url, root, runner=runner, **kwargs)
        # calls[0] 是容量预检的探测（也带 `-f`，用同一个 selector），下载是 calls[1]。
        probe, download = calls
        self.assertIn("--dump-single-json", probe)
        self.assertNotIn("--dump-single-json", download)
        return probe, download

    def test_video_download_uses_format_fallback_chain(self) -> None:
        self.assertEqual(VIDEO_FORMAT_SELECTOR, "bv*+ba/b")
        self.assertEqual(download_module.YOUTUBE_VIDEO_FORMAT_SELECTOR, "bv+ba/b")
        # YouTube 只选纯视频流（多音轨视频里带原音标记的渐进流 18 不得压过纯视频流）；
        # 其他站点保留 `bv*`（合并流可能比纯视频流清晰）。
        for url, expected in (
            ("https://youtu.be/abc", download_module.YOUTUBE_VIDEO_FORMAT_SELECTOR),
            ("https://example.com/video", VIDEO_FORMAT_SELECTOR),
        ):
            with self.subTest(url=url):
                probe, download = self._direct_download_calls(url)
                self.assertEqual(probe[probe.index("-f") + 1], expected)
                self.assertEqual(download[download.index("-f") + 1], expected)
                self.assertIn("--merge-output-format", download)
                self.assertIn("mp4", download)

    def test_format_selector_by_host(self) -> None:
        for url in (
            "https://youtu.be/abc",
            "https://www.youtube.com/watch?v=abc",
            "https://m.youtube.com/watch?v=abc",
            "https://youtube.com/shorts/abc",
            "https://WWW.YOUTUBE.COM/watch?v=abc",
        ):
            with self.subTest(url=url):
                self.assertEqual(
                    download_module._video_format_selector(url),
                    download_module.YOUTUBE_VIDEO_FORMAT_SELECTOR,
                )
        for url in (
            "https://vimeo.com/123",
            "https://example.com/watch?v=abc",
            "https://notyoutube.com/watch?v=abc",
            "https://youtube.com.example.com/watch?v=abc",
        ):
            with self.subTest(url=url):
                self.assertEqual(download_module._video_format_selector(url), VIDEO_FORMAT_SELECTOR)

    def test_youtube_host_check_has_a_single_implementation(self) -> None:
        """「是否 YouTube」只在 `download.is_youtube_url` 判定，远程转写腿不得另抄一份主机集合。"""

        from xvt.pipeline.transcription import remote

        self.assertIs(remote.is_youtube_url, download_module.is_youtube_url)
        remote_source = Path(remote.__file__).read_text(encoding="utf-8")
        for host in ("youtu.be", "m.youtube.com", "www.youtube.com"):
            self.assertNotIn(f'"{host}"', remote_source, host)
        self.assertTrue(download_module.is_youtube_url("https://youtu.be/abc"))
        self.assertFalse(download_module.is_youtube_url("https://youtube.com.example.com/x"))

    def test_format_sort_args(self) -> None:
        # None 时与本期之前硬编码的那组参数逐字节相同。
        self.assertEqual(
            download_module._format_sort_args(None), ["--format-sort-force", "-S", "lang,res"]
        )
        self.assertEqual(
            download_module._format_sort_args(1080), ["--format-sort-force", "-S", "lang,res:1080"]
        )
        self.assertEqual(
            download_module._format_sort_args(720), ["--format-sort-force", "-S", "lang,res:720"]
        )

    def test_probe_and_download_carry_the_same_sort_args(self) -> None:
        for url in ("https://youtu.be/abc", "https://example.com/video"):
            for cap, sort in ((None, "lang,res"), (1080, "lang,res:1080")):
                with self.subTest(url=url, cap=cap):
                    probe, download = self._direct_download_calls(url, max_resolution=cap)
                    for command in (probe, download):
                        self.assertIn("--format-sort-force", command)
                        self.assertEqual(command[command.index("-S") + 1], sort)

    def test_audio_only_download_has_no_sort_args(self) -> None:
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloaded = root / "source.m4a"

            def runner(args, **kwargs):
                calls.append(args)
                downloaded.write_bytes(b"audio")
                return CommandResult(tuple(args), 0, f"{downloaded}\n", "")

            download_remote_media(
                "https://youtu.be/abc", root, audio_only=True, max_resolution=1080, runner=runner
            )
        (command,) = calls
        self.assertEqual(command[command.index("-f") + 1], "bestaudio/best")
        self.assertNotIn("-S", command)

    def test_http_403_guides_continue_and_cookies(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def runner(args, **kwargs):
                raise CommandError(
                    CommandResult(
                        tuple(args),
                        1,
                        "",
                        "ERROR: unable to download video data: HTTP Error 403: Forbidden",
                    )
                )

            with self.assertRaisesRegex(DependencyError, "HTTP 403") as raised:
                download_remote_media("https://youtu.be/abc", root, runner=runner)

        message = str(raised.exception)
        self.assertIn("continue", message)
        self.assertIn("--cookies-from-browser", message)
        self.assertIn("yt-dlp", message)

    def test_non_403_command_errors_are_not_rewritten(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def runner(args, **kwargs):
                raise CommandError(
                    CommandResult(
                        tuple(args),
                        1,
                        "",
                        "ERROR: Unsupported URL: https://example.invalid",
                    )
                )

            with self.assertRaises(CommandError) as raised:
                download_remote_media("https://youtu.be/abc", root, runner=runner)

        self.assertIn("Unsupported URL", str(raised.exception))
        self.assertNotIsInstance(raised.exception, DependencyError)

    def test_cookies_and_proxy_require_explicit_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloaded = root / "source.webm"

            def runner(args):
                downloaded.write_bytes(b"video")
                self.assertIn("--cookies-from-browser", args)
                self.assertIn("chrome", args)
                self.assertIn("--proxy", args)
                return CommandResult(tuple(args), 0, f"{downloaded}\n", "")

            download_remote_media(
                "https://youtu.be/abc",
                root,
                audio_only=True,
                cookies_from_browser="chrome",
                proxy="http://127.0.0.1:7890",
                runner=runner,
            )

    def test_download_emits_structured_progress(self) -> None:
        events = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloaded = root / "source.mp4"

            def runner(args, **kwargs):
                if "--dump-single-json" in args:
                    # 容量预检的探测：本用例只验进度事件，返回空元数据让预检跳过。
                    return CommandResult(tuple(args), 0, "{}", "")
                downloaded.write_bytes(b"video")
                kwargs["line_callback"](
                    "stderr",
                    'XVT_PROGRESS:{"downloaded_bytes":50,"total_bytes":100,"eta":2}',
                )
                return CommandResult(tuple(args), 0, f"{downloaded}\n", "")

            download_remote_media(
                "https://youtu.be/abc",
                root,
                event_sink=events.append,
                runner=runner,
            )

        self.assertEqual(events[0].type, "download_progress")
        self.assertEqual(events[0].data["percent"], 50.0)

    def _download_with_progress(self, payloads):
        events = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloaded = root / "source.mp4"

            def runner(args, **kwargs):
                if "--dump-single-json" in args:
                    # 容量预检的探测：本用例只验进度事件，返回空元数据让预检跳过。
                    return CommandResult(tuple(args), 0, "{}", "")
                downloaded.write_bytes(b"video")
                for payload in payloads:
                    kwargs["line_callback"]("stderr", f"XVT_PROGRESS:{json.dumps(payload)}")
                return CommandResult(tuple(args), 0, f"{downloaded}\n", "")

            download_remote_media(
                "https://youtu.be/abc",
                root,
                event_sink=events.append,
                runner=runner,
            )
        return [event.data for event in events if event.type == "download_progress"]

    def test_download_withholds_speed_and_eta_until_the_stream_warms_up(self) -> None:
        """yt-dlp 的速度与 ETA 是**当前流**的累计平均，开头那几百毫秒没有意义。

        `downloader/common.py` 的 `calc_speed(start, now, bytes) = bytes / (now - start)` 以
        该流的 `start_time` 为起点，所以每条流刚开始时平均值是个极小的数——实测表现为速度
        读出 15 KB/s、ETA 报「剩余 18:52」而几秒后就结束了。证据不足时一个数都不报，比报
        一个错的好。
        """

        cold, warm = self._download_with_progress(
            [
                {
                    "downloaded_bytes": 20_000,
                    "total_bytes": 100_000_000,
                    "elapsed": 0.4,
                    "speed": 15_000.0,
                    "eta": 1132,
                    "filename": "source.f399.mp4",
                },
                {
                    "downloaded_bytes": 50_000_000,
                    "total_bytes": 100_000_000,
                    "elapsed": 27.0,
                    "speed": 1_850_000.0,
                    "eta": 27,
                    "filename": "source.f399.mp4",
                },
            ]
        )

        self.assertIsNone(cold["speed"], "预热期不得报速度")
        self.assertIsNone(cold["eta_seconds"], "预热期不得报 ETA")
        self.assertEqual(cold["percent"], 0.02, "百分比照旧报，它不依赖速率")
        self.assertEqual(warm["speed"], 1_850_000.0)
        self.assertEqual(warm["eta_seconds"], 27)

    def test_download_numbers_each_stream_so_the_reset_is_not_a_retry(self) -> None:
        """`bv*+ba` 是两条流，第二条从 0% 重新走一遍不是失败重试。

        不标出流序号的话，用户看到的就是「100% 之后从 1% 重来」。`filename` 在 HTTP 与
        分片两条下载腿都有，用它认流。
        """

        events = self._download_with_progress(
            [
                {"downloaded_bytes": 10, "total_bytes": 10, "filename": "source.f399.mp4"},
                {"downloaded_bytes": 1, "total_bytes": 10, "filename": "source.f251.webm"},
                {"downloaded_bytes": 10, "total_bytes": 10, "filename": "source.f251.webm"},
            ]
        )

        self.assertEqual([item["stream_index"] for item in events], [1, 2, 2])
        self.assertEqual([item["percent"] for item in events], [100.0, 10.0, 100.0])

    def test_download_does_not_claim_zero_percent_from_an_unparsable_byte_count(self) -> None:
        """字节数解析不出来是「不知道下了多少」，不是「下了 0 字节」。

        带着 0 去除 total 会报出 0%，和烧录侧刚修掉的那个「进度倒退回 0%」是同一类兜底：
        用最差的那个值填解析失败。`downloaded_bytes` 本身照既有契约仍报 0（协议里是
        非空 int），但不再拿它推百分比。
        """

        (event,) = self._download_with_progress(
            [{"downloaded_bytes": "NA", "total_bytes": 100_000, "elapsed": 9.0, "speed": 1000.0}]
        )

        self.assertIsNone(event["percent"], "解析失败不得报成 0%")
        self.assertIsNone(event["speed"], "字节数未知时速度也不可信")
        self.assertEqual(event["total_bytes"], 100_000)

    def test_download_reports_unknown_percent_for_null_or_missing_byte_count(self) -> None:
        """JSON null 与缺键同样是「不知道」，不得被 `or 0` 兜成 0%（进度倒退）。"""

        known, null_bytes, missing = self._download_with_progress(
            [
                {"downloaded_bytes": 50, "total_bytes": 100},
                {"downloaded_bytes": None, "total_bytes": 100},
                {"total_bytes": 100},
            ]
        )

        self.assertEqual(known["percent"], 50.0)
        self.assertIsNone(null_bytes["percent"])
        self.assertIsNone(missing["percent"])
        # 协议不变：字节数未知时事件里的 downloaded_bytes 照旧输出 0。
        self.assertEqual(null_bytes["downloaded_bytes"], 0)
        self.assertEqual(missing["downloaded_bytes"], 0)

    def test_download_keeps_a_literal_zero_byte_count_as_zero_percent(self) -> None:
        """负向控制：字面 0 是真值，仍报 0.0%。"""

        (event,) = self._download_with_progress([{"downloaded_bytes": 0, "total_bytes": 100}])

        self.assertEqual(event["percent"], 0.0)

    def test_download_ignores_unknown_progress_totals(self) -> None:
        events = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloaded = root / "source.mp4"

            def runner(args, **kwargs):
                if "--dump-single-json" in args:
                    # 容量预检的探测：本用例只验进度事件，返回空元数据让预检跳过。
                    return CommandResult(tuple(args), 0, "{}", "")
                downloaded.write_bytes(b"video")
                kwargs["line_callback"](
                    "stderr",
                    'XVT_PROGRESS:{"downloaded_bytes":"NA","total_bytes":"NA"}',
                )
                return CommandResult(tuple(args), 0, f"{downloaded}\n", "")

            download_remote_media(
                "https://youtu.be/abc",
                root,
                event_sink=events.append,
                runner=runner,
            )

        self.assertEqual(events[0].data["downloaded_bytes"], 0)
        self.assertIsNone(events[0].data["percent"])

    def test_rejects_reported_files_outside_job_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root.parent / "outside.mp4"
            outside.write_bytes(b"video")

            def runner(args, **kwargs):
                return CommandResult(tuple(args), 0, f"{outside}\n", "")

            with self.assertRaisesRegex(RuntimeError, "outside the job directory"):
                download_remote_media("https://youtu.be/abc", root, runner=runner)
            outside.unlink()


class DirectDownloadSpacePrecheckTest(unittest.TestCase):
    """无 Cookie / 非 YouTube 完整视频下载的容量预检。

    这条路径没有 ``VideoSelection``（那是 YouTube 画质比较的产物），所以自己探一次。
    探测与下载必须看到同一组格式，否则量的不是要下的；探测失败一律跳过预检，不让某个
    站点的元数据形状把整条下载弄挂。
    """

    GIB = 2**30

    def _run(self, *, free_bytes, probe_stdout=None, probe_error=None, audio_only=False):
        """返回 (命令列表, 事件列表, 抛出的异常或 None)。"""

        calls, events = [], []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloaded = root / "source.mp4"

            def runner(args, **kwargs):
                calls.append(args)
                if "--dump-single-json" in args:
                    if probe_error is not None:
                        raise probe_error
                    return CommandResult(tuple(args), 0, probe_stdout or "{}", "")
                downloaded.write_bytes(b"video")
                return CommandResult(tuple(args), 0, f"{downloaded}\n", "")

            raised = None
            with patch(
                "xvt.download.shutil.disk_usage",
                return_value=SimpleNamespace(free=free_bytes),
            ):
                try:
                    download_remote_media(
                        "https://example.com/video",
                        root,
                        audio_only=audio_only,
                        runner=runner,
                        event_sink=events.append,
                    )
                except Exception as error:  # noqa: BLE001 - 用例自己断言类型
                    raised = error
        return calls, events, raised

    @staticmethod
    def _split_probe(video_size, audio_size):
        return json.dumps(
            {
                "format_id": "137+140",
                "requested_formats": [
                    {"vcodec": "h264", "acodec": "none", "filesize": video_size},
                    {"vcodec": "none", "acodec": "aac", "filesize": audio_size},
                ],
            }
        )

    def test_insufficient_space_fails_before_downloading(self) -> None:
        calls, events, raised = self._run(
            free_bytes=self.GIB // 2,
            probe_stdout=self._split_probe(2 * self.GIB, self.GIB),
        )

        self.assertIsInstance(raised, DependencyError)
        self.assertIn("磁盘空间不足", str(raised))
        # 只起了探测，没起下载——一个字节都没下。
        self.assertEqual(len(calls), 1)
        self.assertIn("--dump-single-json", calls[0])
        (event,) = events
        self.assertEqual(event.type, "download_space_insufficient")
        self.assertEqual(event.data["required_bytes"], 6 * self.GIB)
        self.assertEqual(event.data["format_id"], "137+140")
        self.assertEqual(event.data["part_count"], 2)

    def test_sufficient_space_downloads(self) -> None:
        calls, events, raised = self._run(
            free_bytes=100 * self.GIB,
            probe_stdout=self._split_probe(2 * self.GIB, self.GIB),
        )

        self.assertIsNone(raised)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("--dump-single-json", calls[1])
        self.assertEqual(events, [])

    def test_probe_failure_skips_the_precheck(self) -> None:
        # 站点元数据拿不到不该让下载失活：探测失败就跳过预检，照常下载。
        calls, events, raised = self._run(
            free_bytes=1,
            probe_error=CommandError(CommandResult((), 1, "", "ERROR: Unsupported URL")),
        )

        self.assertIsNone(raised)
        self.assertEqual(len(calls), 2)
        self.assertEqual(events, [])

    def test_unparsable_probe_output_skips_the_precheck(self) -> None:
        calls, events, raised = self._run(free_bytes=1, probe_stdout="not json at all")

        self.assertIsNone(raised)
        self.assertEqual(len(calls), 2)
        self.assertEqual(events, [])

    def test_probe_without_sizes_skips_the_precheck(self) -> None:
        # 「不该红时不红」：元数据有效但没报大小，按未知处理而不是当成 0。
        calls, events, raised = self._run(
            free_bytes=1,
            probe_stdout=json.dumps({"format_id": "18", "vcodec": "h264", "acodec": "aac"}),
        )

        self.assertIsNone(raised)
        self.assertEqual(len(calls), 2)
        self.assertEqual(events, [])

    def test_audio_only_is_not_probed(self) -> None:
        # bestaudio/best 通常是几十 MB，不值一次网络往返。
        calls, events, raised = self._run(free_bytes=1, audio_only=True)

        self.assertIsNone(raised)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--dump-single-json", calls[0])
        self.assertEqual(events, [])

    def test_probe_uses_the_same_access_flags_as_the_download(self) -> None:
        # 探测与下载必须看到同一组格式，否则量的不是要下的。
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloaded = root / "source.mp4"

            def runner(args, **kwargs):
                calls.append(args)
                if "--dump-single-json" in args:
                    return CommandResult(tuple(args), 0, "{}", "")
                downloaded.write_bytes(b"video")
                return CommandResult(tuple(args), 0, f"{downloaded}\n", "")

            download_remote_media(
                "https://example.com/video",
                root,
                cookies_from_browser="chrome",
                proxy="http://127.0.0.1:7890",
                runner=runner,
            )

        probe, download = calls
        for flag in ("--cookies-from-browser", "chrome", "--proxy", "http://127.0.0.1:7890"):
            self.assertIn(flag, probe, flag)
            self.assertIn(flag, download, flag)
        self.assertEqual(probe[probe.index("-f") + 1], download[download.index("-f") + 1])
        # 排序参数同理：预检本期之前不带 `-S`，会按与下载不同的排序选格式（红先）。
        self.assertIn("-S", probe)
        self.assertEqual(probe[probe.index("-S") + 1], download[download.index("-S") + 1])
        self.assertEqual(
            probe[probe.index("-S") - 1 : probe.index("-S") + 2],
            download[download.index("-S") - 1 : download.index("-S") + 2],
        )

    def test_capped_probe_sorts_like_the_capped_download(self) -> None:
        """预检对齐（红先）：带上限时预检按 `res:N` 选格式，否则会按 4K 估算体积误拒。"""

        calls = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloaded = root / "source.mp4"

            def runner(args, **kwargs):
                calls.append(args)
                if "--dump-single-json" in args:
                    return CommandResult(tuple(args), 0, "{}", "")
                downloaded.write_bytes(b"video")
                return CommandResult(tuple(args), 0, f"{downloaded}\n", "")

            download_remote_media(
                "https://example.com/video", root, max_resolution=1080, runner=runner
            )

        probe, download = calls
        self.assertIn("-S", probe)
        self.assertEqual(probe[probe.index("-S") + 1], "lang,res:1080")
        self.assertEqual(download[download.index("-S") + 1], "lang,res:1080")


# E16 的格式形状。键缺省的写法照 yt-dlp ``--dump-single-json`` 的真实输出：值为 None 的键
# 会被 ``sanitize_info`` 去掉，所以「缺 acodec」就是这个 dict 里没有 ``acodec``。
_E16_VIDEO = {"format_id": "hls-1080", "ext": "mp4", "vcodec": "avc1.640028", "width": 1920}
# yt-dlp 为 HLS ``EXT-X-MEDIA TYPE=AUDIO`` 生成的格式：只有 ``vcodec: 'none'``，没有
# ``acodec`` / ``abr`` / ``asr``，``ext`` 取调用方传入的 ``mp4``（extractor/common.py）。
_HLS_AUDIO_GROUP = {"format_id": "hls-audio-en", "ext": "mp4", "vcodec": "none"}
_REAL_AUDIO = {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.2"}
# DASH Representation 两侧都缺 codecs：``parse_codecs('')`` 返回空 dict，两个键都没有。
_DASH_AUDIO_WITHOUT_CODECS = {"format_id": "dash-a1", "ext": "m4a", "abr": 128}
_STORYBOARD = {"format_id": "sb0", "ext": "mhtml", "vcodec": "none", "acodec": "none"}
_VIDEO_ONLY_MP4 = {"format_id": "137", "ext": "mp4", "vcodec": "avc1.640028", "acodec": "none"}
_PROGRESSIVE = {"format_id": "18", "ext": "mp4", "vcodec": "avc1.42001E", "acodec": "mp4a.40.2"}


def _ffprobe_stdout(*, has_audio: bool) -> str:
    streams = [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080}]
    if has_audio:
        streams.append({"codec_type": "audio", "codec_name": "aac"})
    return json.dumps(
        {"format": {"duration": "2", "size": "5", "format_name": "mp4"}, "streams": streams}
    )


class HasAudioFormatTest(unittest.TestCase):
    """``_has_audio_format`` 的四条判据：正例逐条命中，纯视频形状一律不误判。"""

    def test_shapes(self) -> None:
        has_audio_format = download_module._has_audio_format
        cases = {
            # 第一条判据（yt-dlp 的 ``ba`` 谓词）是 HLS 音频组唯一能命中的那条。
            "hls_audio_group": ([_HLS_AUDIO_GROUP], True),
            "real_audio": ([_REAL_AUDIO], True),
            "dash_audio_without_codecs": ([_DASH_AUDIO_WITHOUT_CODECS], True),
            "progressive_with_audio": ([_PROGRESSIVE], True),
            "audio_extension_only": ([{"format_id": "a", "ext": "opus"}], True),
            "asr_only": ([{"format_id": "a", "ext": "mp4", "vcodec": "h264", "asr": 44100}], True),
            "e16_video_only": ([_E16_VIDEO], False),
            "storyboard": ([_STORYBOARD], False),
            "video_only_mp4": ([_VIDEO_ONLY_MP4], False),
            "zero_or_bool_bitrate": ([{"ext": "mp4", "abr": 0, "asr": True}], False),
            "non_dict_entries": (["hls-audio", None, 3], False),
            "empty": ([], False),
            "e16_shape": ([_E16_VIDEO, _HLS_AUDIO_GROUP, _STORYBOARD], True),
        }
        for name, (formats, expected) in cases.items():
            with self.subTest(name=name):
                self.assertIs(has_audio_format(formats), expected)

    def test_probe_judges_the_full_format_list_not_the_requested_one(self) -> None:
        """E16 的要害：yt-dlp 选中的那组里没有音频，而全量清单里有。"""

        stdout = json.dumps(
            {
                "format_id": "hls-1080",
                "formats": [_STORYBOARD, _HLS_AUDIO_GROUP, _E16_VIDEO],
                "requested_formats": [_E16_VIDEO],
            }
        )

        def probe(stdout_text):
            return download_module._probe_download_size(
                "https://example.com/video",
                "bv*+ba/b",
                cookies=None,
                proxy=None,
                anonymous=False,
                runner=lambda args, **_kwargs: CommandResult(tuple(args), 0, stdout_text, ""),
            )

        self.assertIs(probe(stdout).audio_available, True)
        silent = json.dumps({"formats": [_E16_VIDEO, _STORYBOARD]})
        self.assertIs(probe(silent).audio_available, False)
        # 拿不到格式清单就是「不知道」，不是「没有」。
        for unknown in ("{}", "not json", json.dumps({"formats": "x"}), "[]"):
            with self.subTest(stdout=unknown):
                self.assertIsNone(probe(unknown).audio_available)


class SilentDirectDownloadGateTest(unittest.TestCase):
    """E16：直接下载路径下，格式清单有音频而下到的文件没有音轨时 fail closed。"""

    def _run(self, *, probe_stdout, has_audio, probe_error=None):
        """返回 (命令列表, 下载文件路径, 下载结果或异常)。"""

        calls = []
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        downloaded = root / "source.mp4"

        def runner(args, **kwargs):
            calls.append(list(args))
            if args[0] == "ffprobe":
                return CommandResult(tuple(args), 0, _ffprobe_stdout(has_audio=has_audio), "")
            if "--dump-single-json" in args:
                if probe_error is not None:
                    raise probe_error
                return CommandResult(tuple(args), 0, probe_stdout, "")
            downloaded.write_bytes(b"video")
            return CommandResult(tuple(args), 0, f"{downloaded}\n", "")

        try:
            outcome = download_remote_media("https://example.com/video", root, runner=runner)
        except Exception as error:  # noqa: BLE001 - 用例自己断言类型
            outcome = error
        return calls, downloaded, outcome

    _E16_PROBE = json.dumps(
        {"format_id": "hls-1080", "formats": [_HLS_AUDIO_GROUP, _E16_VIDEO, _STORYBOARD]}
    )

    def test_silent_download_with_audio_formats_is_rejected_and_deleted(self) -> None:
        """红先：旧代码直接返回无声文件的路径。"""

        calls, downloaded, outcome = self._run(probe_stdout=self._E16_PROBE, has_audio=False)

        self.assertIsInstance(outcome, DependencyError)
        self.assertEqual(outcome.exit_code, 3)
        self.assertEqual(outcome.category, "source_audio_missing")
        self.assertTrue(str(outcome).startswith("[source-audio-missing]"))
        self.assertIn("没有音轨", str(outcome))
        self.assertIn("丢弃了音轨", str(outcome))
        self.assertIn("--subtitles", str(outcome))
        self.assertFalse(downloaded.exists())
        # ffprobe 走的是同一个 runner（测试桩接得到）。
        self.assertEqual(calls[-1][0], "ffprobe")
        self.assertEqual(calls[-1][-1], str(downloaded.resolve()))

    def test_delete_failure_still_raises_and_names_the_leftover(self) -> None:
        with patch.object(Path, "unlink", side_effect=PermissionError("denied")):
            _calls, downloaded, outcome = self._run(probe_stdout=self._E16_PROBE, has_audio=False)

        self.assertIsInstance(outcome, DependencyError)
        self.assertEqual(outcome.category, "source_audio_missing")
        self.assertIn(str(downloaded.resolve()), str(outcome))
        self.assertTrue(downloaded.exists())

    def test_download_with_audio_passes(self) -> None:
        calls, downloaded, outcome = self._run(probe_stdout=self._E16_PROBE, has_audio=True)

        self.assertEqual(outcome, downloaded.resolve())
        self.assertTrue(downloaded.exists())
        self.assertEqual(calls[-1][0], "ffprobe")

    def test_site_without_audio_formats_is_not_gated(self) -> None:
        """负向控制：站点真的没有音频（无声片段 + 平台字幕 + 烧录是合法输入）。"""

        probe = json.dumps({"format_id": "137", "formats": [_VIDEO_ONLY_MP4, _STORYBOARD]})
        calls, downloaded, outcome = self._run(probe_stdout=probe, has_audio=False)

        self.assertEqual(outcome, downloaded.resolve())
        self.assertTrue(downloaded.exists())
        self.assertNotIn("ffprobe", [command[0] for command in calls])

    def test_unknown_audio_availability_is_not_gated(self) -> None:
        """负向控制：预检失败、输出无效或缺格式清单时无从判断，不拦、也不多探一次。"""

        for name, kwargs in (
            (
                "probe_failed",
                {
                    "probe_stdout": "",
                    "probe_error": CommandError(CommandResult((), 1, "", "ERROR: x")),
                },
            ),
            ("unparsable", {"probe_stdout": "not json"}),
            ("no_formats", {"probe_stdout": json.dumps({"format_id": "18"})}),
        ):
            with self.subTest(name=name):
                calls, downloaded, outcome = self._run(has_audio=False, **kwargs)
                self.assertEqual(outcome, downloaded.resolve())
                self.assertNotIn("ffprobe", [command[0] for command in calls])

    def test_audio_only_download_is_not_gated(self) -> None:
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloaded = root / "source.m4a"

            def runner(args, **kwargs):
                calls.append(list(args))
                downloaded.write_bytes(b"audio")
                return CommandResult(tuple(args), 0, f"{downloaded}\n", "")

            result = download_remote_media(
                "https://example.com/video", root, audio_only=True, runner=runner
            )
            self.assertEqual(result, downloaded.resolve())
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
