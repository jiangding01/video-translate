"""源媒体没有音轨导致转写失败后，``status`` 不再推荐必然失败的命令（E16 A 组）。

本文件钉住的行为（方案 docs/E16_STATUS_SILENT_SOURCE_PLAN.md「测试」1、2、4、6、7、8）：

- 唯一只读谓词 ``pipeline.common.source_no_audio_failure``：按 Job 状态（``media_info`` 的
  真实探测 + stage 状态）判定，不读 ``error`` 文本，所以旧版本留下的 Job 也能命中；
- 出口文案 ``pipeline.common.silent_source_exit_hint``：按 Job 配置点名实际生效的选项；
- ``status`` 的新分支：``manual_fix``、不给命令，排在 T7 之后、``source_rebuild_requested``
  与远程 ``retryable`` 之前，分支内 E16 优先；
- 本地 ``run`` / ``continue`` / ``resume``、远程 ``run`` / ``continue``、``batch-continue`` 失败后
  都落到新分支。

**媒体探测真跑**：源媒体由 ffmpeg lavfi 现造（有音轨 / 无音轨），ffprobe 不打桩。远程用例只
替掉 ``inspect_remote`` / ``download_remote_media``（网络）；ASR 一律桩成「被调用即失败」。
测试 8 原本原位换上有声文件后转写，本地源身份之后改为断言 ``continue`` 以源已变化拒绝。

新分支的断言一律用它**独有**的文本 ``当前 Job 无法生成源时间轴``：E16 的文案也含「没有音轨」。
谓词与 hint 经模块属性取用：旧代码上只有这两组用例报 AttributeError，``status`` 端到端那几条
仍以 AssertionError 变红（红先）。
"""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ffmpeg_support import MEDIA_TOOLS_REQUIREMENT, make_lavfi_media, media_tools_available

import xvt.pipeline.common
from xvt.batch import continue_batch, run_batch
from xvt.cli import main
from xvt.download import RemoteMediaInfo
from xvt.errors import SOURCE_AUDIO_MISSING_MARKER, SourceAudioMissingError
from xvt.job_store import create_job, get_job_file, load_job, save_job
from xvt.media import probe_media
from xvt.models import Artifact, Job, StageName, StageStatus
from xvt.pipeline.common import artifact_checksum_for, media_info_from_remote_metadata
from xvt.recovery import build_recovery_plan, file_checksum, valid_artifact_path
from xvt.workflow import WorkflowOptions

_UNIQUE = "当前 Job 无法生成源时间轴"
_URL = "https://media.example.com/watch/silent"
_SRT = "1\n00:00:00,200 --> 00:00:01,500\nHello world.\n"
_FFMPEG_STDERR = (
    "Output file does not contain any stream\nError opening output files: Invalid argument"
)


def _predicate(job: Job) -> str | None:
    return xvt.pipeline.common.source_no_audio_failure(job)


def _hint(job: Job) -> str:
    return xvt.pipeline.common.silent_source_exit_hint(job)


def _cli(*argv: str) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(list(argv))
        except SystemExit as error:  # argparse
            code = int(error.code or 0)
    return code, out.getvalue() + err.getvalue()


def _no_asr() -> Any:
    """ASR 被调用即失败：本文件的无声用例全部应在转写之前被拒。"""

    return patch(
        "xvt.pipeline.transcription.local.transcribe_audio",
        side_effect=AssertionError("ASR must not run on a silent source"),
    )


def _job_files(output: Path) -> list[Path]:
    return sorted((output / "jobs").glob("*/job.json"))


def _register_media_info(job: Job, payload: Any, *, raw: str | None = None) -> Path:
    """登记一份 checksum 有效的 ``media.json``（内容由调用方给定）。"""

    artifacts = get_job_file(job).parent / "artifacts"
    artifacts.mkdir(exist_ok=True)
    path = artifacts / "media.json"
    path.write_text(raw if raw is not None else json.dumps(payload), encoding="utf-8")
    job.artifacts = [item for item in job.artifacts if item.kind != "media_info"]
    job.artifacts.append(Artifact("media_info", str(path), file_checksum(path)))
    return path


@unittest.skipUnless(media_tools_available(), MEDIA_TOOLS_REQUIREMENT)
class _MediaFixtures(unittest.TestCase):
    """每个用例一个临时目录，里面有现造的无声与有声小视频和一份源字幕。"""

    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name).resolve()
        self.silent = make_lavfi_media(self.root / "silent.mp4", audio=False)
        self.audible = make_lavfi_media(self.root / "audible.mp4", audio=True)
        self.subtitles = self.root / "source.srt"
        self.subtitles.write_text(_SRT, encoding="utf-8")

    def tearDown(self) -> None:
        self._directory.cleanup()

    def _failed_job(self, media: Path, *, error: str | None = "x") -> Job:
        """本地 Job：``media.json`` 是对 ``media`` 的真实探测，NORMALIZE_AUDIO 为 FAILED。"""

        job = create_job(str(media), self.root / "work", {"engine": "mlx"})
        _register_media_info(job, asdict(probe_media(media)))
        for stage in (StageName.INSPECT, StageName.ACQUIRE):
            job.stages[stage].status = StageStatus.SUCCEEDED
        job.stages[StageName.NORMALIZE_AUDIO].status = StageStatus.FAILED
        job.stages[StageName.NORMALIZE_AUDIO].error = error
        save_job(job)
        return job


class SourceNoAudioPredicateTest(_MediaFixtures):
    """方案测试 1：``source_no_audio_failure`` 的四条判据。"""

    def test_real_silent_probe_with_failed_normalize_hits(self) -> None:
        job = self._failed_job(self.silent)
        self.assertFalse(probe_media(self.silent).has_audio)
        self.assertEqual(_predicate(job), str(self.silent))
        reloaded = load_job(get_job_file(job))
        self.assertEqual(_predicate(reloaded), str(self.silent))

    def test_hits_regardless_of_the_error_text(self) -> None:
        """H2：PR-b 的无前缀文案、PR-b 之前的 ffmpeg stderr，乃至没有 error 都照样命中。"""

        for error in (
            f"源媒体没有音轨，无法转写：{self.silent}；"
            "如果已有字幕，请新建 Job 并提供源字幕（--subtitles）。",
            _FFMPEG_STDERR,
            None,
        ):
            with self.subTest(error=error):
                job = self._failed_job(self.silent, error=error)
                self.assertEqual(_predicate(job), str(self.silent))

    def test_any_failed_upstream_stage_means_the_normalize_failure_is_stale(self) -> None:
        """H3 / N2：上游失败更新时，下游的 FAILED 是上一轮的残留。逐个上游 stage 钉住。"""

        for stage in (StageName.INSPECT, StageName.ACQUIRE, StageName.IMPORT_SUBTITLES):
            with self.subTest(stage=stage):
                job = self._failed_job(self.silent)
                job.stages[stage].status = StageStatus.FAILED
                job.stages[stage].error = "stub network failure"
                self.assertIsNone(_predicate(job))

    def test_normalize_not_failed_does_not_hit(self) -> None:
        for status in (
            StageStatus.PENDING,
            StageStatus.RUNNING,
            StageStatus.SUCCEEDED,
            StageStatus.SKIPPED,
        ):
            with self.subTest(status=status):
                job = self._failed_job(self.silent)
                job.stages[StageName.NORMALIZE_AUDIO].status = status
                self.assertIsNone(_predicate(job))

    def test_media_with_audio_does_not_hit(self) -> None:
        job = self._failed_job(self.audible)
        self.assertTrue(probe_media(self.audible).has_audio)
        self.assertIsNone(_predicate(job))

    def test_synthetic_remote_media_info_does_not_hit(self) -> None:
        """合成的远程元数据 ``has_audio`` 恒为假，但没真下载过，不知道有没有音轨。"""

        job = self._failed_job(self.silent)
        synthetic = media_info_from_remote_metadata(_URL, 5000)
        self.assertFalse(synthetic.has_audio)
        _register_media_info(job, asdict(synthetic))
        self.assertIsNone(_predicate(job))

    def test_malformed_media_info_does_not_hit(self) -> None:
        """严格 ``has_audio is False``：缺键、类型不对、解析失败一律不命中。"""

        probed = asdict(probe_media(self.silent))
        missing = {key: value for key, value in probed.items() if key != "has_audio"}
        cases: dict[str, tuple[Any, str | None]] = {
            "missing has_audio": (missing, None),
            "has_audio null": ({**probed, "has_audio": None}, None),
            "has_audio zero": ({**probed, "has_audio": 0}, None),
            "has_audio string": ({**probed, "has_audio": "false"}, None),
            "not an object": ([probed], None),
            "invalid json": (None, "{not json"),
        }
        for name, (payload, raw) in cases.items():
            with self.subTest(case=name):
                job = self._failed_job(self.silent)
                _register_media_info(job, payload, raw=raw)
                self.assertIsNotNone(valid_artifact_path(job, "media_info"))
                self.assertIsNone(_predicate(job))

    def test_invalid_or_missing_media_info_does_not_hit(self) -> None:
        job = self._failed_job(self.silent)
        media_json = valid_artifact_path(job, "media_info")
        assert media_json is not None
        media_json.write_text(media_json.read_text(encoding="utf-8") + " ", encoding="utf-8")
        self.assertIsNone(valid_artifact_path(job, "media_info"))
        self.assertIsNone(_predicate(job))

        job.artifacts = [item for item in job.artifacts if item.kind != "media_info"]
        self.assertIsNone(_predicate(job))


class SilentSourceExitHintTest(unittest.TestCase):
    """方案测试 2：``silent_source_exit_hint`` 的五条规则与远程附加句。"""

    def _job(self, config: dict[str, Any], *, remote: bool = False) -> Job:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        source = _URL if remote else str(Path(directory.name) / "silent.mp4")
        return create_job(source, Path(directory.name), config)

    def test_rules_in_order(self) -> None:
        subs = {"subtitles": "/tmp/source.srt"}
        cases = [
            # rebuild 行：rebuild 自己写进去的 source_strategy=asr、align=False 不影响取行。
            (
                {
                    **subs,
                    "source_strategy": "asr",
                    "align_subtitles": False,
                    "source_rebuild_requested": True,
                },
                "rebuild-source --strategy asr 需要音频",
                "请新建 Job，提供同一份源字幕，不做 ASR 重建（保留源字幕原时间轴）。",
            ),
            (
                {"source_strategy": "asr", "source_rebuild_requested": True},
                "rebuild-source --strategy asr 需要音频",
                "请新建 Job 并提供源字幕（--subtitles）。",
            ),
            (
                {"source_strategy": "asr"},
                "--source-strategy asr 需要音频",
                "请新建 Job 并提供源字幕（--subtitles），--source-strategy 用 auto 或 subtitles。",
            ),
            (
                {**subs, "source_strategy": "asr"},
                "--source-strategy asr 需要音频",
                "--source-strategy 用 auto 或 subtitles。",
            ),
            (
                {**subs, "source_strategy": "auto", "align_subtitles": True},
                "--align-subtitles 需要音频",
                "请新建 Job，提供同一份源字幕，去掉 --align-subtitles（保留源字幕原时间轴）。",
            ),
            (
                {**subs, "source_strategy": "auto", "align_subtitles": False},
                "当前 Job 需要音频才能生成源时间轴",
                "请新建 Job，提供同一份源字幕，并加 --source-strategy subtitles。",
            ),
            (
                {"source_strategy": "auto", "align_subtitles": False},
                "转写需要音频",
                "请新建 Job 并提供源字幕（--subtitles）。",
            ),
        ]
        for config, why, exit_hint in cases:
            with self.subTest(config=config):
                hint = _hint(self._job(config))
                self.assertTrue(hint.startswith(why), hint)
                self.assertIn(exit_hint, hint)
                self.assertNotIn("--youtube-subtitles", hint)
                self.assertNotIn("手动下载", hint)

    def test_rebuild_rule_never_names_source_strategy_asr(self) -> None:
        """M3：``source_strategy=asr`` 是 rebuild 自己写的，用户没用过这个选项。"""

        for subtitles in (None, "/tmp/source.srt"):
            with self.subTest(subtitles=subtitles):
                hint = _hint(
                    self._job(
                        {
                            "subtitles": subtitles,
                            "source_strategy": "asr",
                            "source_rebuild_requested": True,
                        }
                    )
                )
                self.assertNotIn("--source-strategy asr", hint)
                self.assertNotIn("--align-subtitles", hint)

    def test_remote_job_appends_platform_subtitles_and_manual_download(self) -> None:
        hint = _hint(self._job({"source_strategy": "auto"}, remote=True))
        self.assertTrue(hint.startswith("转写需要音频"))
        self.assertIn("--subtitles 不能与 --youtube-subtitles 同用", hint)
        self.assertIn(
            "--youtube-subtitles --subtitle-language LANG --source-strategy subtitles", hint
        )
        self.assertIn("只有自动字幕时再加 --allow-auto-subtitles", hint)
        self.assertIn("手动下载带音轨的视频，改用本地文件运行", hint)


def _fake_inspect(url: str, **_kwargs: Any) -> RemoteMediaInfo:
    return RemoteMediaInfo(
        id="vid1",
        title="silent",
        duration_ms=2000,
        webpage_url=url,
        subtitle_languages=(),
        automatic_subtitle_languages=(),
    )


class _RemoteNetwork:
    """只替掉网络：``inspect_remote`` 返回固定元数据，``download_remote_media`` 复制本地文件。

    ``source`` 指向要「下载」的文件；``failure`` 非空时下载改为抛出它。
    """

    def __init__(self, source: Path) -> None:
        self.source = source
        self.failure: BaseException | None = None
        self.downloads: list[dict[str, Any]] = []

    def download(self, url: str, output_directory: Path, **kwargs: Any) -> Path:
        self.downloads.append(kwargs)
        if self.failure is not None:
            raise self.failure
        directory = Path(output_directory)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / "vid1.mp4"
        shutil.copy2(self.source, target)
        return target.resolve()

    def __enter__(self) -> _RemoteNetwork:
        self._stack = ExitStack()
        self._stack.enter_context(
            patch("xvt.pipeline.transcription.remote.inspect_remote", side_effect=_fake_inspect)
        )
        self._stack.enter_context(
            patch(
                "xvt.pipeline.transcription.remote.download_remote_media",
                side_effect=self.download,
            )
        )
        self._stack.enter_context(_no_asr())
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stack.close()


class SilentSourceStatusTest(_MediaFixtures):
    """方案测试 4、6：``status`` 的新分支与端到端入口。"""

    def _assert_silent_manual_fix(
        self, job_file: Path, *, why: str, error_from_this_version: bool = True
    ) -> None:
        job = load_job(job_file)
        self.assertIs(job.stages[StageName.NORMALIZE_AUDIO].status, StageStatus.FAILED)
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix", plan.reason)
        self.assertIn(_UNIQUE, plan.reason)
        self.assertIn(why, plan.reason)
        self.assertIsNone(plan.primary_command)
        self.assertEqual(plan.alternative_commands, ())
        # 报错与 status 共用同一份出口文案，逐字一致。
        hint = _hint(job)
        self.assertTrue(plan.reason.endswith(hint))
        if error_from_this_version:
            self.assertTrue((job.stages[StageName.NORMALIZE_AUDIO].error or "").endswith(hint))

    def test_local_runs_route_to_manual_fix_with_the_effective_option(self) -> None:
        """红先：(a)(c)(d)(e) 此前都是 unrecoverable + 通用原因。continue / resume 之后不变。"""

        subtitles = ("--subtitles", str(self.subtitles))
        cases = {
            "a": ((), "转写需要音频"),
            "c": ((*subtitles, "--align-subtitles"), "--align-subtitles 需要音频"),
            "d": (("--source-strategy", "asr"), "--source-strategy asr 需要音频"),
            "e": ((*subtitles, "--source-strategy", "asr"), "--source-strategy asr 需要音频"),
        }
        for name, (options, why) in cases.items():
            with self.subTest(case=name), _no_asr():
                output = self.root / f"out-{name}"
                code, _ = _cli(
                    "run", str(self.silent), *options, "--language", "en", "--output", str(output)
                )
                self.assertEqual(code, 2)
                (job_file,) = _job_files(output)
                self._assert_silent_manual_fix(job_file, why=why)
                for command in ("continue", "resume"):
                    self.assertEqual(_cli(command, str(job_file))[0], 2)
                    self._assert_silent_manual_fix(job_file, why=why)

    def test_old_rebuild_failure_routes_away_from_rebuild_source(self) -> None:
        """红先（②）：旧版本的 rebuild-source 改了 Job 才在 normalize 失败，status 推荐它自己。

        按旧流程真跑造出 Job：把 rebuild-source 的提前拒绝换成空操作（``create=True``，旧代码上
        没有这个名字也照样跑旧流程）。error 分别是本版本的文案与 PR-b 之前的 ffmpeg stderr。
        """

        for legacy_error in (None, _FFMPEG_STDERR):
            with self.subTest(legacy_error=legacy_error), _no_asr():
                output = self.root / f"out-b-{legacy_error is None}"
                code, _ = _cli(
                    "run",
                    str(self.silent),
                    "--subtitles",
                    str(self.subtitles),
                    "--language",
                    "en",
                    "--output",
                    str(output),
                )
                self.assertEqual(code, 0)
                (job_file,) = _job_files(output)
                with patch("xvt.pipeline.transcription.resume._reject_silent_rebuild", create=True):
                    code, _ = _cli("rebuild-source", str(job_file), "--strategy", "asr")
                self.assertEqual(code, 2)
                job = load_job(job_file)
                self.assertIs(job.config.get("source_rebuild_requested"), True)
                if legacy_error is not None:
                    job.stages[StageName.NORMALIZE_AUDIO].error = legacy_error
                    save_job(job)

                self._assert_silent_manual_fix(
                    job_file,
                    why="rebuild-source --strategy asr 需要音频",
                    error_from_this_version=legacy_error is None,
                )
                plan = build_recovery_plan(job_file)
                self.assertNotIn("--source-strategy asr", plan.reason)
                self.assertIn("不做 ASR 重建", plan.reason)

    def test_remote_silent_download_routes_to_manual_fix(self) -> None:
        """红先（①）：此前是 retryable + continue，而 continue 复用同一份无声文件必然再失败。

        两条下载路径都钉住：不带 ``--burn`` 的 ``audio_only`` 下载（不预检、不过 E16 闸门），
        与带 ``--burn`` 的视频下载（闸门没拦）。
        """

        cases = {
            "audio_only": (),
            "burn": ("--target-language", "zh-CN", "--burn", "--provider", "agent"),
        }
        for name, options in cases.items():
            with self.subTest(case=name), _RemoteNetwork(self.silent) as network:
                output = self.root / f"out-remote-{name}"
                code, _ = _cli("run", _URL, *options, "--output", str(output))
                self.assertEqual(code, 2)
                self.assertEqual(len(network.downloads), 1)
                self.assertEqual(network.downloads[0]["audio_only"], name == "audio_only")
                (job_file,) = _job_files(output)
                media = valid_artifact_path(load_job(job_file), "media_info")
                assert media is not None
                self.assertNotEqual(json.loads(media.read_text())["format_name"], "remote")

                self._assert_silent_manual_fix(job_file, why="转写需要音频")
                plan = build_recovery_plan(job_file)
                self.assertIn("手动下载带音轨的视频", plan.reason)
                self.assertIn("--youtube-subtitles", plan.reason)

                # continue 复用 downloaded_media，不重下，落回同一个分支。
                self.assertEqual(_cli("continue", str(job_file))[0], 2)
                self.assertEqual(len(network.downloads), 1)
                self._assert_silent_manual_fix(job_file, why="转写需要音频")

    def _remote_silent_failure(self, network: _RemoteNetwork) -> Path:
        output = self.root / "out-remote"
        code, _ = _cli(
            "run",
            _URL,
            "--target-language",
            "zh-CN",
            "--burn",
            "--provider",
            "agent",
            "--output",
            str(output),
        )
        self.assertEqual(code, 2)
        (job_file,) = _job_files(output)
        return job_file

    def _drop_downloads(self, job_file: Path) -> None:
        job = load_job(job_file)
        for kind in ("downloaded_media", "source_video"):
            path = valid_artifact_path(job, kind)
            if path is not None and path.exists():
                path.unlink()

    def test_newer_upstream_network_failure_keeps_the_retry(self) -> None:
        """H3（审查实验 o2）：先无声失败，再网络失败。网络失败更新，照旧 retryable + continue。"""

        with _RemoteNetwork(self.silent) as network:
            job_file = self._remote_silent_failure(network)
            self._drop_downloads(job_file)
            network.failure = RuntimeError("stub network failure")
            self.assertNotEqual(_cli("continue", str(job_file))[0], 0)

        job = load_job(job_file)
        self.assertIs(job.stages[StageName.ACQUIRE].status, StageStatus.FAILED)
        self.assertIs(job.stages[StageName.NORMALIZE_AUDIO].status, StageStatus.FAILED)
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "retryable")
        self.assertNotIn(_UNIQUE, plan.reason)
        self.assertEqual(plan.primary_command, f"xvt continue {job_file.resolve()}")

    def test_newer_e16_failure_at_acquire_wins(self) -> None:
        """H1（审查实验 o1）：先无声失败，删掉下载后 continue，闸门这次命中 E16。"""

        with _RemoteNetwork(self.silent) as network:
            job_file = self._remote_silent_failure(network)
            self._drop_downloads(job_file)
            network.failure = SourceAudioMissingError(
                f"{SOURCE_AUDIO_MISSING_MARKER} stub gate: downloaded video has no audio"
            )
            self.assertEqual(_cli("continue", str(job_file))[0], 3)

        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn("丢弃了音轨", plan.reason)
        self.assertNotIn(_UNIQUE, plan.reason)
        self.assertIsNone(plan.primary_command)

    def test_e16_recorded_on_render_wins_inside_the_branch(self) -> None:
        """H1 的防御性判定：E16 记在 RENDER 与无声失败共存（现有流程造不出，手工构造）。

        上游条件挡不住这一组合（RENDER 不是 normalize 的上游），只能靠分支内先判 E16。
        """

        with _RemoteNetwork(self.silent) as network:
            job_file = self._remote_silent_failure(network)
        job = load_job(job_file)
        job.stages[StageName.RENDER].status = StageStatus.FAILED
        job.stages[StageName.RENDER].error = f"{SOURCE_AUDIO_MISSING_MARKER} stub burn redownload"
        save_job(job)
        self.assertIsNotNone(_predicate(job))

        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn("丢弃了音轨", plan.reason)
        self.assertNotIn(_UNIQUE, plan.reason)

    def test_t7_guard_wins_over_the_silent_branch(self) -> None:
        """``continue`` 先过 T7 守卫再转写，``status`` 要与先失败的那一条对得上。"""

        output = self.root / "out-t7"
        code, _ = _cli(
            "run",
            str(self.silent),
            "--subtitles",
            str(self.subtitles),
            "--language",
            "en",
            "--output",
            str(output),
        )
        self.assertEqual(code, 0)
        (job_file,) = _job_files(output)
        job = load_job(job_file)
        revision = get_job_file(job).parent / "artifacts" / "source-review-revision.json"
        revision.write_text(
            json.dumps(
                {"reviewed_source_cues_checksum": artifact_checksum_for(job, "source_cues")}
            ),
            encoding="utf-8",
        )
        job.artifacts.append(
            Artifact("source_review_revision", str(revision), file_checksum(revision))
        )
        source_cues = valid_artifact_path(job, "source_cues")
        assert source_cues is not None
        source_cues.unlink()
        job.stages[StageName.NORMALIZE_AUDIO].status = StageStatus.FAILED
        job.stages[StageName.NORMALIZE_AUDIO].error = _FFMPEG_STDERR
        save_job(job)
        self.assertIsNotNone(_predicate(job))
        self.assertIsNotNone(xvt.pipeline.common.source_revisions_at_risk(job))

        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertNotIn(_UNIQUE, plan.reason)
        self.assertEqual(plan.primary_command, f"xvt drop-source-revisions {job_file.resolve()}")

    def test_successful_normalize_releases_the_predicate(self) -> None:
        """方案测试 8 在本地源身份之后的形态：原位换上有声文件不再是一条出口。

        无声失败的 Job 登记了本地源身份，同一路径换成内容不同的文件后，``continue`` 在任何
        写盘之前以源已变化拒绝（退出码 2），``status`` 归 ``manual_fix`` 且原因是源已变化、
        不再是无声分支。「谓词随 normalize 成功解除」由谓词单测覆盖。
        """

        media = self.root / "input.mp4"
        shutil.copy2(self.silent, media)
        output = self.root / "out-swap"
        with _no_asr():
            code, _ = _cli("run", str(media), "--language", "en", "--output", str(output))
        self.assertEqual(code, 2)
        (job_file,) = _job_files(output)
        self.assertIn(_UNIQUE, build_recovery_plan(job_file).reason)

        shutil.copy2(self.audible, media)
        before = job_file.read_bytes()
        with _no_asr():
            code, output_text = _cli("continue", str(job_file))
        self.assertEqual(code, 2)
        self.assertIn("被换成了内容不同的文件", output_text)
        self.assertEqual(job_file.read_bytes(), before)

        job = load_job(job_file)
        self.assertIs(job.stages[StageName.NORMALIZE_AUDIO].status, StageStatus.FAILED)
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn("被换成了内容不同的文件", plan.reason)
        self.assertNotIn(_UNIQUE, plan.reason)
        self.assertIsNone(plan.primary_command)


class SilentSourceBatchTest(_MediaFixtures):
    """方案测试 7：批处理汇总不再丢根因。"""

    def test_batch_continue_records_the_silent_reason(self) -> None:
        inputs = self.root / "inputs"
        inputs.mkdir()
        shutil.copy2(self.silent, inputs / "silent.mp4")
        with _no_asr():
            first = run_batch(
                inputs, WorkflowOptions(input="", output=self.root / "output", language="en")
            )
            self.assertEqual(first.failed, 1)
            second = continue_batch(first.batch_file)

        report = json.loads(second.batch_file.read_text(encoding="utf-8"))
        (item,) = report["items"]
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["recovery_plan"]["category"], "manual_fix")
        self.assertIn(_UNIQUE, item["recovery_plan"]["reason"])
        self.assertIsNone(item["recovery_plan"]["primary_command"])


if __name__ == "__main__":
    unittest.main()
