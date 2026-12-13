"""本地源媒体身份：源文件在 Job 创建后被原位换成内容不同的文件时 fail closed（PR1）。

方案 docs/LOCAL_SOURCE_IDENTITY_PLAN.md「测试」PR1 部分 1–12。本文件钉住：

- ``run`` 登记 ``config.local_source_identity``，与 ``media_info`` 同一次 ``save_job`` 落盘；
- 唯一只读谓词 ``pipeline.common.local_source_media_check`` 的
  三段判定、旧 Job 的 size 证伪与快路径的 ctime / ino；
- ``status`` 的外层包装（complete 只加注、其余改判 ``manual_fix`` 并按白名单清字段）；
- ``continue`` 的源变化门、``resume`` / ``rebuild-source`` 的入口拒绝、重新绑定的时机；
- ``relink-source-media`` 同步身份与批处理语义。

PR2（docs/LOCAL_SOURCE_CLI_GATE_PLAN.md「测试」2–10）：CLI 命令入口门（受限命令换源后在分派
之前以退出码 2 拒绝、零写盘）、``burn`` / ``preview`` 的 ``--media`` 豁免、正常返回后的重新
绑定、``continue --acknowledge-*`` 写确认记录之前的预判。命令表守卫（测试 1）在
``tests/test_cli_command_tables.py``。

**媒体探测真跑**：媒体由 ``make_lavfi_media`` 现造，ffprobe、ffmpeg 不打桩。ASR 与翻译一律
绕开：Job 带用户字幕（``--subtitles``）或用 Agent 模式停在等待；批处理用例只把
``transcribe_audio``（模型调用）桩成固定结果，规范化音频照常由 ffmpeg 真跑落盘。
"""

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import time
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ffmpeg_support import (
    FFMPEG_REQUIREMENT,
    MEDIA_TOOLS_REQUIREMENT,
    ffmpeg_can_render_ass,
    make_lavfi_media,
    media_tools_available,
)

import xvt.pipeline.common as common
import xvt.recovery
from xvt.batch import continue_batch, run_batch
from xvt.checksums import file_checksum as content_checksum
from xvt.cli import (
    _SOURCE_IDENTITY_EXEMPT_COMMANDS,
    _SOURCE_IDENTITY_GATED_COMMANDS,
    _SOURCE_IDENTITY_SELF_GUARDED_COMMANDS,
    main,
)
from xvt.errors import SOURCE_AUDIO_MISSING_MARKER, ExitCode, UserInputError
from xvt.job_store import create_job, get_job_file, load_job, save_job
from xvt.locking import job_lock
from xvt.media import probe_media
from xvt.models import Artifact, Job, StageName, StageStatus, Transcript, Word
from xvt.pipeline import rebuild_source, resume_job
from xvt.recovery import build_recovery_plan, valid_artifact_path
from xvt.workflow import WorkflowOptions, continue_workflow, relink_source_media
from xvt.workflow_config import WorkflowConfig, set_workflow_config

_SRT = "1\n00:00:00,200 --> 00:00:01,500\nHello world.\n"
_TRANSLATED_SRT = "1\n00:00:00,200 --> 00:00:01,500\n你好，世界。\n"
# 键名照字面写：钉住 job.json 里的协议面，而不是引用实现里的常量。
LOCAL_SOURCE_IDENTITY_KEY = "local_source_identity"
_CHANGED = "被换成了内容不同的文件"
_NOTE = "注意：本地源媒体在 Job 创建后被换成了内容不同的文件"
_IDENTITY_KEYS = {"path", "size", "mtime_ns", "ctime_ns", "ino", "sha256"}
# 改判 manual_fix 时必须清空的白名单字段（第三轮 R3-M2）。
_CLEARED_FIELDS = (
    "primary_command",
    "prerequisite_commands",
    "alternative_commands",
    "input_paths",
    "report_paths",
    "advance_steps",
)


def _cli(*argv: str) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(list(argv))
        except SystemExit as error:  # argparse
            code = int(error.code or 0)
    return code, out.getvalue() + err.getvalue()


def _job_files(output: Path) -> list[Path]:
    return sorted((output / "jobs").glob("*/job.json"))


def _snapshot(directory: Path) -> dict[str, bytes]:
    """目录下全部文件的字节（零写盘断言用）。"""

    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def _job_snapshot(job_file: Path) -> dict[str, bytes]:
    """Job 目录的字节快照，排除 ``.xvt.lock``（取锁会写 pid，既有行为，方案 L3）。"""

    return {
        name: data
        for name, data in _snapshot(job_file.parent).items()
        if Path(name).name != ".xvt.lock"
    }


def _same_size_swap(path: Path) -> None:
    """原位改写一个字节：大小不变、内容不同（落到谓词第 3 段的哈希）。"""

    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 0xFF
    path.write_bytes(bytes(data))


def _touch(path: Path) -> None:
    """只改 mtime（ctime 随之变化），内容不变。"""

    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns - 10_000_000_000))


class _SourceHashCounter:
    """数某个源文件被真正整读（哈希）的次数。

    包住 ``recovery._hash_file``：谓词与烧录指纹回退都经 ``recovery.file_checksum``，后者在
    只读作用域里命中记忆化时不再调它，所以这里数到的是实际读盘次数，不是调用次数。
    """

    def __init__(self, source: Path) -> None:
        self.source = source.resolve()
        self.calls = 0
        self._original = xvt.recovery._hash_file

    def _wrapped(self, path: Path) -> str:
        if Path(path).resolve() == self.source:
            self.calls += 1
        return self._original(path)

    def __enter__(self) -> _SourceHashCounter:
        self._patch = patch("xvt.recovery._hash_file", side_effect=self._wrapped)
        self._patch.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._patch.stop()


@unittest.skipUnless(media_tools_available(), MEDIA_TOOLS_REQUIREMENT)
class _Fixtures(unittest.TestCase):
    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name).resolve()
        self.media = make_lavfi_media(self.root / "input.mp4", audio=True)
        # 另一份内容与大小都不同的源（更长）。
        self.longer = make_lavfi_media(self.root / "longer.mp4", audio=True, seconds=3)
        self.subtitles = self.root / "source.srt"
        self.subtitles.write_text(_SRT, encoding="utf-8")
        self.translated = self.root / "translated.srt"
        self.translated.write_text(_TRANSLATED_SRT, encoding="utf-8")
        self._outputs = 0

    def tearDown(self) -> None:
        self._directory.cleanup()

    def _run(self, *extra: str, media: Path | None = None, expect: int = 0) -> Path:
        """真实 CLI ``run``，带用户字幕绕开 ASR；返回 job.json。"""

        self._outputs += 1
        output = self.root / f"out{self._outputs}"
        code, text = _cli(
            "run",
            str(media or self.media),
            "--subtitles",
            str(self.subtitles),
            "--language",
            "en",
            "--output",
            str(output),
            *extra,
        )
        self.assertEqual(code, expect, text)
        (job_file,) = _job_files(output)
        return job_file

    def _run_burned(self, *extra: str, media: Path | None = None) -> Path:
        return self._run(
            "--translation-subtitles",
            str(self.translated),
            "--target-language",
            "zh-CN",
            "--burn",
            "--software",
            *extra,
            media=media,
        )

    def _swap_longer(self) -> None:
        shutil.copyfile(self.longer, self.media)


class RegistrationTest(_Fixtures):
    """方案测试 1。"""

    def test_local_run_registers_identity_in_the_media_info_save(self) -> None:
        saves: list[tuple[bool, bool]] = []
        original_save = common.save_job

        def record(job: Job) -> None:
            saves.append(
                (
                    LOCAL_SOURCE_IDENTITY_KEY in job.config,
                    any(item.kind == "media_info" for item in job.artifacts),
                )
            )
            original_save(job)

        with patch("xvt.pipeline.common.save_job", side_effect=record):
            job_file = self._run()

        identity = load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY]
        self.assertEqual(set(identity), _IDENTITY_KEYS)
        stat = self.media.stat()
        self.assertEqual(identity["path"], str(self.media.resolve()))
        self.assertEqual(identity["size"], stat.st_size)
        self.assertEqual(identity["mtime_ns"], stat.st_mtime_ns)
        self.assertEqual(identity["ctime_ns"], stat.st_ctime_ns)
        self.assertEqual(identity["ino"], stat.st_ino)
        self.assertEqual(identity["sha256"], content_checksum(self.media))
        # 与 media_info 同一次 save_job：身份第一次出现在磁盘上时 media_info 已经登记。
        self.assertIn((True, True), saves)
        self.assertNotIn((True, False), saves)

    def test_subtitle_only_job_has_no_identity(self) -> None:
        output = self.root / "out-subtitle"
        code, text = _cli("run", str(self.subtitles), "--language", "en", "--output", str(output))
        self.assertEqual(code, 0, text)
        (job_file,) = _job_files(output)
        self.assertNotIn(LOCAL_SOURCE_IDENTITY_KEY, load_job(job_file).config)

    def test_remote_job_has_no_identity(self) -> None:
        from test_silent_source_status import _URL, _RemoteNetwork

        silent = make_lavfi_media(self.root / "silent.mp4", audio=False)
        output = self.root / "out-remote"
        with _RemoteNetwork(silent):
            code, _ = _cli("run", _URL, "--language", "en", "--output", str(output))
        self.assertEqual(code, 2)
        (job_file,) = _job_files(output)
        job = load_job(job_file)
        self.assertIsNotNone(valid_artifact_path(job, "media_info"))
        self.assertNotIn(LOCAL_SOURCE_IDENTITY_KEY, job.config)

    def test_source_modified_while_hashing_is_rejected(self) -> None:
        original = common.checksum

        def rewrite_while_hashing(path: Path) -> str:
            if Path(path).resolve() == self.media.resolve():
                digest = original(path)
                with self.media.open("ab") as handle:
                    handle.write(b"x")
                return digest
            return original(path)

        output = self.root / "out-toctou"
        with patch("xvt.pipeline.common.checksum", side_effect=rewrite_while_hashing):
            code, text = _cli(
                "run",
                str(self.media),
                "--subtitles",
                str(self.subtitles),
                "--language",
                "en",
                "--output",
                str(output),
            )
        self.assertEqual(code, 2, text)
        self.assertIn("源文件在登记期间被修改", text)
        (job_file,) = _job_files(output)
        job = load_job(job_file)
        self.assertNotIn(LOCAL_SOURCE_IDENTITY_KEY, job.config)
        self.assertIsNone(valid_artifact_path(job, "media_info"))

    def test_identity_record_rejects_a_concurrent_write(self) -> None:
        original = common.checksum

        def rewrite(path: Path) -> str:
            digest = original(path)
            with Path(path).open("ab") as handle:
                handle.write(b"x")
            return digest

        with patch("xvt.pipeline.common.checksum", side_effect=rewrite):
            with self.assertRaises(UserInputError):
                common.local_source_identity_record(self.media)


class RegistrationProbeWindowTest(_Fixtures):
    """审查 L2：探测也要落在登记的两次 ``stat`` 之间。"""

    def test_source_replaced_between_probe_and_hash_is_rejected(self) -> None:
        import xvt.pipeline.transcription.local as local

        real_probe = local.probe_media

        def probe_then_replace(path: Path) -> Any:
            info = real_probe(path)
            shutil.copyfile(self.longer, self.media)  # 探测之后、哈希之前被换掉
            return info

        output = self.root / "out-probe-window"
        with patch("xvt.pipeline.transcription.local.probe_media", side_effect=probe_then_replace):
            code, text = _cli(
                "run",
                str(self.media),
                "--subtitles",
                str(self.subtitles),
                "--language",
                "en",
                "--output",
                str(output),
            )
        self.assertEqual(code, 2, text)
        self.assertIn("源文件在登记期间被修改", text)
        (job_file,) = _job_files(output)
        job = load_job(job_file)
        self.assertNotIn(LOCAL_SOURCE_IDENTITY_KEY, job.config)
        self.assertIsNone(valid_artifact_path(job, "media_info"))


class PredicateTest(_Fixtures):
    """方案测试 2、9、10：谓词单测，直接构造 Job。"""

    def _job(self, *, identity: bool = True, media_info: dict[str, Any] | None = None) -> Job:
        job = create_job(str(self.media), self.root / "work", {"engine": "mlx"})
        if identity:
            job.config[LOCAL_SOURCE_IDENTITY_KEY] = common.local_source_identity_record(self.media)
        if media_info is not None:
            artifacts = get_job_file(job).parent / "artifacts"
            artifacts.mkdir(exist_ok=True)
            path = artifacts / "media.json"
            path.write_text(json.dumps(media_info), encoding="utf-8")
            job.artifacts.append(Artifact("media_info", str(path), content_checksum(path)))
        save_job(job)
        return job

    def _check(self, job: Job, *, hashes: int | None = None) -> str | None:
        with _SourceHashCounter(self.media) as counter:
            reason = common.local_source_media_check(job).reason
        if hashes is not None:
            self.assertEqual(counter.calls, hashes)
        return reason

    def test_unchanged_source_takes_the_fast_path(self) -> None:
        self.assertIsNone(self._check(self._job(), hashes=0))

    def test_different_size_is_changed_without_hashing(self) -> None:
        job = self._job()
        self._swap_longer()
        reason = self._check(job, hashes=0)
        self.assertIsNotNone(reason)
        assert reason is not None
        self.assertIn(_CHANGED, reason)
        self.assertIn(str(self.media.resolve()), reason)

    def test_same_size_different_content_is_changed(self) -> None:
        job = self._job()
        _same_size_swap(self.media)
        self.assertIsNotNone(self._check(job, hashes=1))

    def test_touch_only_is_unchanged_and_offers_a_rebind(self) -> None:
        job = self._job()
        _touch(self.media)
        self.assertIsNone(self._check(job, hashes=1))
        check = common.local_source_media_check(job)
        self.assertIsNotNone(check.rebind)

    def test_copy_back_same_content_is_unchanged(self) -> None:
        job = self._job()
        before_ino = self.media.stat().st_ino
        copy = self.root / "copy.tmp"
        shutil.copyfile(self.media, copy)
        os.replace(copy, self.media)
        self.assertNotEqual(self.media.stat().st_ino, before_ino)
        self.assertIsNone(self._check(job, hashes=1))

    def test_missing_source_is_left_to_existing_logic(self) -> None:
        job = self._job()
        self.media.unlink()
        self.assertIsNone(self._check(job))

    def test_remote_and_subtitle_jobs_are_not_applicable(self) -> None:
        remote = create_job("https://media.example.com/watch/x", self.root / "work", {})
        remote.config[LOCAL_SOURCE_IDENTITY_KEY] = common.local_source_identity_record(self.media)
        self._swap_longer()
        self.assertIsNone(common.local_source_media_check(remote).reason)

        subtitle = create_job(str(self.media), self.root / "work", {"input_kind": "subtitle"})
        subtitle.config[LOCAL_SOURCE_IDENTITY_KEY] = remote.config[LOCAL_SOURCE_IDENTITY_KEY]
        self.assertIsNone(common.local_source_media_check(subtitle).reason)

    def _legacy_media_info(self, **overrides: Any) -> dict[str, Any]:
        data = asdict(probe_media(self.media))
        data.update(overrides)
        return data

    def test_legacy_job_size_falsification(self) -> None:
        job = self._job(identity=False, media_info=self._legacy_media_info())
        self.assertEqual(json.loads(Path(job.artifacts[0].path).read_text())["path"], job.input)
        self.assertIsNone(self._check(job, hashes=0))
        self._swap_longer()
        self.assertIsNotNone(self._check(job, hashes=0))

    def test_legacy_job_same_size_is_a_residual(self) -> None:
        job = self._job(identity=False, media_info=self._legacy_media_info())
        _same_size_swap(self.media)
        self.assertIsNone(self._check(job, hashes=0))

    def test_legacy_job_media_info_for_another_path_is_ignored(self) -> None:
        job = self._job(
            identity=False, media_info=self._legacy_media_info(path=str(self.root / "other.mp4"))
        )
        self._swap_longer()
        self.assertIsNone(self._check(job))

    def test_legacy_job_relinked_before_this_change_is_not_falsified(self) -> None:
        """审查 L3：本改动之前就 relink 过的旧 Job，``job.input`` 上的文件已不是它在用的源。"""

        job = self._job(identity=False, media_info=self._legacy_media_info())
        moved = self.root / "moved.mp4"
        shutil.copy2(self.media, moved)
        set_workflow_config(job, WorkflowConfig(burn=True, burn_media=str(moved)))
        save_job(job)
        self._swap_longer()
        self.assertIsNone(self._check(job, hashes=0))

        # 对照：burn_media 就是 job.input 时照旧证伪。
        set_workflow_config(job, WorkflowConfig(burn=True, burn_media=job.input))
        save_job(job)
        self.assertIsNotNone(self._check(job, hashes=0))

    def test_legacy_job_bool_size_is_ignored(self) -> None:
        job = self._job(identity=False, media_info=self._legacy_media_info(size_bytes=True))
        self._swap_longer()
        self.assertIsNone(self._check(job))

    def test_malformed_identity_falls_back_to_the_legacy_rule(self) -> None:
        for broken in (
            {"path": str(self.media)},  # 缺键
            {**common.local_source_identity_record(self.media), "ino": True},  # bool 不算 int
            {**common.local_source_identity_record(self.media), "size": "1"},
            "not a dict",
        ):
            with self.subTest(broken=broken):
                job = self._job(identity=False, media_info=self._legacy_media_info())
                job.config[LOCAL_SOURCE_IDENTITY_KEY] = broken
                shutil.copyfile(self.root / "input.mp4", self.root / "keep.mp4")
                self.assertIsNone(self._check(job, hashes=0))
                self._swap_longer()
                # 按旧 Job：media_info 的 size 证伪生效，且不哈希。
                self.assertIsNotNone(self._check(job, hashes=0))
                shutil.copyfile(self.root / "keep.mp4", self.media)

    def test_ctime_moves_when_mtime_is_forged(self) -> None:
        """方案测试 9（先验仪器）：``touch -m -d`` 伪造得了 mtime，伪造不了 ctime。

        钉的是平台假设（快路径的强度建立在它上面），不是代码；CI 的 Linux 与 macOS 各跑一次。
        """

        before = self.media.stat()
        time.sleep(0.05)
        os.utime(self.media, ns=(before.st_atime_ns, before.st_mtime_ns - 10_000_000_000))
        after = self.media.stat()
        self.assertNotEqual(after.st_mtime_ns, before.st_mtime_ns)
        self.assertNotEqual(after.st_ctime_ns, before.st_ctime_ns)

    def _forged_stat(self, *, ctime_delta: int = 0, ino_delta: int = 0) -> Any:
        real_stat = Path.stat
        source = self.media.resolve()

        def stat(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
            result = real_stat(path, *args, **kwargs)
            # 只比字符串、不 resolve：resolve 自己也调 stat，会递归进本替身。
            if str(path) != str(source):
                return result
            fields = list(result[:10])
            fields[1] += ino_delta  # st_ino
            return os.stat_result(
                (
                    *fields,
                    result.st_atime,
                    result.st_mtime,
                    result.st_ctime,
                    result.st_atime_ns,
                    result.st_mtime_ns,
                    result.st_ctime_ns + ctime_delta,
                )
            )

        return patch.object(Path, "stat", autospec=True, side_effect=stat)

    def test_fast_path_requires_the_same_ctime(self) -> None:
        """方案测试 10：只改 ctime（size、mtime、ino 不变）必须落到哈希。

        真实文件操作杀不死这个变异：在 APFS 上 ino 变时 ctime 必然一起变。
        """

        job = self._job()
        with self._forged_stat(ctime_delta=1):
            self.assertIsNone(self._check(job, hashes=1))

    def test_fast_path_requires_the_same_inode(self) -> None:
        job = self._job()
        with self._forged_stat(ino_delta=1):
            self.assertIsNone(self._check(job, hashes=1))


class StatusAndContinueTest(_Fixtures):
    """方案测试 3、4、11：``status`` 外层包装、``continue`` 的源变化门与重新绑定。"""

    def test_touch_then_continue_rebinds_and_status_stays_read_only(self) -> None:
        job_file = self._run()
        identity = dict(load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY])
        _touch(self.media)

        before = job_file.read_bytes()
        code, _ = _cli("status", str(job_file))
        self.assertEqual(code, 0)
        self.assertEqual(job_file.read_bytes(), before)  # status 不重新绑定

        with _SourceHashCounter(self.media) as counter:
            self.assertEqual(_cli("continue", str(job_file))[0], 0)
        # 判定那一次哈希交给重新绑定复用，不读第二遍（审查 L5 / 方案 R3-L3）。
        self.assertEqual(counter.calls, 1)
        rebound = load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY]
        stat = self.media.stat()
        self.assertEqual(rebound["sha256"], identity["sha256"])
        self.assertEqual(rebound["path"], identity["path"])
        self.assertEqual(rebound["mtime_ns"], stat.st_mtime_ns)
        self.assertEqual(rebound["ctime_ns"], stat.st_ctime_ns)
        self.assertNotEqual(rebound["mtime_ns"], identity["mtime_ns"])

        with _SourceHashCounter(self.media) as counter:
            self.assertEqual(_cli("continue", str(job_file))[0], 0)
        self.assertEqual(counter.calls, 0)

    def test_completed_job_with_a_swapped_source_stays_complete_with_a_note(self) -> None:
        """(c)：没有剩余工作，``status`` complete 加注，``continue`` 零写盘照旧 complete。

        用带翻译目标（导入译文）的已完成 Job：这样「零 provider 调用」才有东西可钉。
        provider 的调用点、整条翻译入口与转写腿一律替换成「被调用即失败」。
        """

        job_file = self._run(
            "--translation-subtitles", str(self.translated), "--target-language", "zh-CN"
        )
        self.assertEqual(build_recovery_plan(job_file).category, "complete")
        self._swap_longer()

        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "complete")
        self.assertIn(_NOTE, plan.reason)
        self.assertIn(str(self.media.resolve()), plan.reason)
        self.assertEqual(plan.primary_command, f"xvt verify {job_file.resolve()}")

        before = _snapshot(job_file.parent)
        forbidden = {
            "xvt.workflow.resume_job": "must not repair",
            "xvt.workflow.run_translation": "must not translate",
            "xvt.pipeline.translation.resolve_provider": "provider must not be resolved",
            "xvt.pipeline.translation.translate_batch": "provider must not be called",
            "xvt.translation_provider.urlopen": "no network",
            "xvt.pipeline.transcription.local.transcribe_audio": "ASR must not run",
        }
        with ExitStack() as stack:
            for target, message in forbidden.items():
                stack.enter_context(patch(target, side_effect=AssertionError(message)))
            code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 0, text)
        self.assertEqual(_snapshot(job_file.parent), before)

    def test_completed_job_missing_source_srt_is_rejected(self) -> None:
        """(c′)：底层 complete，但转写腿要修，``status`` 改判、``continue`` 拒绝。"""

        job_file = self._run()
        source_srt = valid_artifact_path(load_job(job_file), "source_srt")
        assert source_srt is not None
        source_srt.unlink()
        # 源没换时转写腿外层包装把它改判 retryable + continue（STATUS_TRANSCRIPTION_LEG_PLAN
        # 规则 1），不再是「complete + verify」；下面换源之后，源身份外层再改判 manual_fix。
        unchanged = build_recovery_plan(job_file)
        self.assertEqual(unchanged.category, "retryable")
        self.assertEqual(unchanged.primary_command, f"xvt continue {job_file.resolve()}")
        self._swap_longer()

        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn(_CHANGED, plan.reason)
        for field in _CLEARED_FIELDS:
            self.assertFalse(getattr(plan, field), field)

        before = job_file.read_bytes()
        with patch("xvt.workflow.resume_job", side_effect=AssertionError("must not repair")):
            code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 2, text)
        self.assertIn(_CHANGED, text)
        self.assertEqual(job_file.read_bytes(), before)

    def test_awaiting_input_plan_keeps_state_and_drops_commands(self) -> None:
        job_file = self._run("--target-language", "zh-CN", "--provider", "agent")
        waiting = build_recovery_plan(job_file)
        self.assertEqual(waiting.category, "awaiting_input")
        # 改判前带着 apply 命令与推进步骤：改判之后它们不能残留。
        self.assertTrue(waiting.primary_command)
        self.assertTrue(waiting.prerequisite_commands)
        self.assertTrue(waiting.alternative_commands)
        self.assertTrue(waiting.advance_steps)
        self._swap_longer()

        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn(_CHANGED, plan.reason)
        for field in _CLEARED_FIELDS:
            self.assertFalse(getattr(plan, field), field)
        self.assertEqual(plan.current_stage, waiting.current_stage)
        self.assertEqual(plan.completed_stages, waiting.completed_stages)
        self.assertEqual(plan.reusable_artifacts, waiting.reusable_artifacts)
        self.assertEqual(plan.job_file, waiting.job_file)

        before = job_file.read_bytes()
        code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 2, text)
        self.assertEqual(job_file.read_bytes(), before)

    def test_legacy_job_without_source_strategy_stays_complete(self) -> None:
        """缺 ``source_strategy`` 的旧完成态 Job：转写腿判定的守卫不能丢（R3-H1）。"""

        job_file = self._run()
        job = load_job(job_file)
        del job.config["source_strategy"]
        job.artifacts = [item for item in job.artifacts if item.kind != "source_selection"]
        save_job(job)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")
        self._swap_longer()

        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "complete", plan.reason)
        self.assertIn(_NOTE, plan.reason)

    def test_continue_with_translation_left_does_not_enter_the_transcription_leg(self) -> None:
        """源没换、还有翻译步骤：``continue`` 不进 ``resume_job``（R3-H1 的复用范围）。"""

        job_file = self._run("--target-language", "zh-CN", "--provider", "agent")
        with patch("xvt.workflow.resume_job", side_effect=AssertionError("must not repair")):
            code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 0, text)
        self.assertEqual(build_recovery_plan(job_file).category, "awaiting_input")

    def test_continue_rejected_by_t7_does_not_rebind(self) -> None:
        """方案测试 11：拒绝时 Job 一个字节都不改，元数据漂移也不重新绑定。"""

        job_file = self._run()
        job = load_job(job_file)
        revision = job_file.parent / "artifacts" / "source-review-revision.json"
        source_cues_checksum = next(
            item.checksum for item in job.artifacts if item.kind == "source_cues"
        )
        revision.write_text(
            json.dumps({"reviewed_source_cues_checksum": source_cues_checksum}),
            encoding="utf-8",
        )
        job.artifacts.append(
            Artifact("source_review_revision", str(revision), content_checksum(revision))
        )
        save_job(job)
        source_cues = valid_artifact_path(job, "source_cues")
        assert source_cues is not None
        source_cues.unlink()
        _touch(self.media)
        self.assertIsNotNone(common.local_source_media_check(load_job(job_file)).rebind)

        before = job_file.read_bytes()
        code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 2, text)
        self.assertIn("drop-source-revisions", text)
        self.assertEqual(job_file.read_bytes(), before)

    def test_rebind_helper_is_silent_when_the_source_vanished(self) -> None:
        """审查 L1：重新绑定遇到 OSError 静默返回 False，不让 batch-continue 改判条目失败。"""

        job_file = self._run()
        _touch(self.media)
        job = load_job(job_file)
        check = common.local_source_media_check(job)
        self.assertIsNotNone(check.rebind)
        self.media.unlink()  # 判定之后源文件没了
        before = job_file.read_bytes()
        self.assertFalse(common.rebind_local_source_identity(job, check))
        self.assertEqual(job_file.read_bytes(), before)

    def test_rebind_helper_skips_when_metadata_moved_again(self) -> None:
        job_file = self._run()
        _touch(self.media)
        job = load_job(job_file)
        check = common.local_source_media_check(job)
        self.assertIsNotNone(check.rebind)
        _touch(self.media)  # 判定之后又动了一次：放弃改写
        before = job_file.read_bytes()
        self.assertFalse(common.rebind_local_source_identity(job, check))
        self.assertEqual(job_file.read_bytes(), before)


@unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads mode-000 files")
class UnreadableSourceTest(_Fixtures):
    """审查 L1：源文件读不了时无法核验，按未变化处理，``status`` 不崩、批处理照旧复用。

    HEAD 上 ``status`` 根本不读源文件，这两条在旧代码上是绿的；在未修复的新代码上，
    ``chmod`` 改了 ctime，快路径不命中，第 3 段哈希抛 ``PermissionError``，于是变红。
    """

    def setUp(self) -> None:
        super().setUp()
        self._unreadable: list[Path] = []

    def tearDown(self) -> None:
        for path in self._unreadable:
            path.chmod(0o644)
        super().tearDown()

    def _make_unreadable(self, path: Path) -> None:
        path.chmod(0)
        self._unreadable.append(path)

    def test_status_does_not_crash_on_an_unreadable_source(self) -> None:
        job_file = self._run()
        self._make_unreadable(self.media)
        code, text = _cli("status", str(job_file))
        self.assertEqual(code, 0, text)
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "complete")
        self.assertNotIn(_NOTE, plan.reason)

    def test_unreadable_job_input_beside_a_relinked_identity_is_not_judged(self) -> None:
        """第二轮审查 N3：身份 path 指向副本时，``job.input`` 读不了也按无法核验处理、不抛错。"""

        job_file = self._run()
        copy = self.root / "copy" / "input.mp4"
        copy.parent.mkdir()
        shutil.copy2(self.media, copy)
        job = load_job(job_file)
        job.config[LOCAL_SOURCE_IDENTITY_KEY] = {
            **job.config[LOCAL_SOURCE_IDENTITY_KEY],
            "path": str(copy.resolve()),
            **common.local_source_stat(copy.resolve()),
        }
        save_job(job)
        self._make_unreadable(self.media)

        self.assertIsNone(common.transcription_source_media_check(load_job(job_file)).reason)

    def test_batch_reuses_a_completed_item_with_an_unreadable_source(self) -> None:
        inputs = self.root / "inputs-unreadable"
        inputs.mkdir()
        media = inputs / "clip.mp4"
        shutil.copy2(self.media, media)
        transcript = Transcript("en", "mlx", (Word("Hello.", 200, 1500, 0.9),))
        with patch("xvt.pipeline.transcription.local.transcribe_audio", return_value=transcript):
            first = run_batch(
                inputs, WorkflowOptions(input="", output=self.root / "batch-out", language="en")
            )
        self.assertEqual(first.completed, 1)
        self._make_unreadable(media)

        with patch("xvt.batch.continue_workflow", side_effect=AssertionError("must reuse")):
            second = continue_batch(first.batch_file)
        self.assertEqual(second.failed, 0)
        (item,) = json.loads(first.batch_file.read_text(encoding="utf-8"))["items"]
        self.assertEqual(item["status"], "completed")


class ResumeAndRebuildTest(_Fixtures):
    """方案测试 5：``resume`` / ``rebuild-source`` 换源后拒绝、零写盘（替换调用点名字 + 对照）。"""

    def _resume_guards(self) -> Any:
        stack = ExitStack()
        for name in ("_finish_resumed_source", "_process_adaptive_media"):
            stack.enter_context(
                patch(
                    f"xvt.pipeline.transcription.resume.{name}",
                    side_effect=AssertionError(f"{name} must not run"),
                )
            )
        return stack

    def test_resume_rejects_a_swapped_source(self) -> None:
        job_file = self._run()
        self._swap_longer()
        before = _snapshot(job_file.parent)
        with self._resume_guards():
            with self.assertRaises(UserInputError) as raised:
                resume_job(job_file)
        self.assertIn(_CHANGED, str(raised.exception))
        self.assertEqual(_snapshot(job_file.parent), before)

    def test_resume_guard_control_reaches_the_patched_writer(self) -> None:
        """对照：源没换时同一组替身确实会被调用（证明替换的名字在调用点上生效）。"""

        job_file = self._run()
        with self._resume_guards():
            with self.assertRaisesRegex(AssertionError, "_finish_resumed_source must not run"):
                resume_job(job_file)

    def _rebuild_guards(self) -> Any:
        stack = ExitStack()
        for name in ("write_json", "add_artifact", "save_job"):
            stack.enter_context(
                patch(
                    f"xvt.pipeline.transcription.resume.{name}",
                    side_effect=AssertionError(f"{name} must not run"),
                )
            )
        return stack

    def test_rebuild_source_rejects_a_swapped_source_before_writing(self) -> None:
        job_file = self._run()
        self._swap_longer()
        before = _snapshot(job_file.parent)
        with self._rebuild_guards():
            with self.assertRaises(UserInputError) as raised:
                rebuild_source(job_file, strategy="asr")
        self.assertIn(_CHANGED, str(raised.exception))
        self.assertEqual(_snapshot(job_file.parent), before)

    def test_rebuild_source_guard_control_reaches_the_patched_writer(self) -> None:
        job_file = self._run()
        with self._rebuild_guards():
            with self.assertRaisesRegex(AssertionError, "write_json must not run"):
                rebuild_source(job_file, strategy="asr")

    def test_rebuild_source_registers_identity_on_a_legacy_job(self) -> None:
        """审查 M1：没有身份、没有转写 checkpoint 的旧 Job，``rebuild-source`` 重新探测时补登身份，
        且与 ``media_info`` 在同一次 ``save_job`` 里落盘。ASR 只打桩模型调用。"""

        job_file = self._run()
        job = load_job(job_file)
        del job.config[LOCAL_SOURCE_IDENTITY_KEY]
        save_job(job)
        self.assertIsNone(valid_artifact_path(job, "normalized_audio"))
        self.assertIsNone(valid_artifact_path(job, "word_transcript"))

        saves: list[tuple[bool, bool]] = []
        adding_media_info = [False]
        original_save = common.save_job
        original_add = common.add_artifact

        def record_save(saved: Job) -> None:
            saves.append((LOCAL_SOURCE_IDENTITY_KEY in saved.config, adding_media_info[0]))
            original_save(saved)

        def add_artifact(saved: Job, kind: str, *args: Any, **kwargs: Any) -> None:
            adding_media_info[0] = kind == "media_info"
            try:
                original_add(saved, kind, *args, **kwargs)
            finally:
                adding_media_info[0] = False

        transcript = Transcript("en", "mlx", (Word("Hello.", 200, 1500, 0.9),))
        with (
            patch("xvt.pipeline.transcription.local.transcribe_audio", return_value=transcript),
            patch("xvt.pipeline.common.save_job", side_effect=record_save),
            patch("xvt.pipeline.transcription.resume.add_artifact", side_effect=add_artifact),
        ):
            rebuild_source(job_file, strategy="asr")

        identity = load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY]
        stat = self.media.stat()
        self.assertEqual(
            identity,
            {
                "path": str(self.media.resolve()),
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "ctime_ns": stat.st_ctime_ns,
                "ino": stat.st_ino,
                "sha256": content_checksum(self.media),
            },
        )
        first_with_identity = next(entry for entry in saves if entry[0])
        self.assertTrue(first_with_identity[1], saves)

    def test_rebuild_source_registration_brackets_the_probe(self) -> None:
        """审查 L2（rebuild 侧）：给旧 Job 补登身份时，探测也落在两次 ``stat`` 之间。"""

        job_file = self._run()
        job = load_job(job_file)
        del job.config[LOCAL_SOURCE_IDENTITY_KEY]
        save_job(job)
        import xvt.pipeline.transcription.resume as resume

        real_probe = resume.probe_media

        def probe_then_touch(path: Path) -> Any:
            info = real_probe(path)
            _touch(self.media)  # 探测之后、哈希之前元数据被动过
            return info

        before = _snapshot(job_file.parent)
        with patch("xvt.pipeline.transcription.resume.probe_media", side_effect=probe_then_touch):
            with self.assertRaises(UserInputError) as raised:
                rebuild_source(job_file, strategy="asr")
        self.assertIn("源文件在登记期间被修改", str(raised.exception))
        self.assertEqual(_snapshot(job_file.parent), before)

    def test_rebuild_source_rejects_a_swap_before_the_silent_rejection(self) -> None:
        """拒绝位置在 E16 A 组的无声拒绝之前：换成另一份无声文件，报的是源已变化。"""

        silent = make_lavfi_media(self.root / "silent.mp4", audio=False)
        other_silent = make_lavfi_media(self.root / "silent3.mp4", audio=False, seconds=3)
        job_file = self._run(media=silent)
        with self.assertRaises(UserInputError) as control:
            rebuild_source(job_file, strategy="asr")
        self.assertIn("没有音轨", str(control.exception))

        shutil.copyfile(other_silent, silent)
        with self.assertRaises(UserInputError) as raised:
            rebuild_source(job_file, strategy="asr")
        self.assertIn(_CHANGED, str(raised.exception))
        self.assertNotIn("没有音轨", str(raised.exception))


@unittest.skipUnless(ffmpeg_can_render_ass(), FFMPEG_REQUIREMENT)
class BurnedJobTest(_Fixtures):
    """方案测试 4 (d)、6、12：烧录 Job 与 ``relink-source-media`` 同步身份。"""

    def test_burned_job_with_a_longer_source_is_rejected_not_reburned(self) -> None:
        job_file = self._run_burned()
        self.assertEqual(build_recovery_plan(job_file).category, "complete")
        keep = self.root / "keep.mp4"
        shutil.copy2(self.media, keep)
        self._swap_longer()

        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn(_CHANGED, plan.reason)
        self.assertIsNone(plan.primary_command)

        before = _snapshot(job_file.parent)
        with patch(
            "xvt.workflow.burn_translated_job", side_effect=AssertionError("must not reburn")
        ):
            code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 2, text)
        self.assertEqual(_snapshot(job_file.parent), before)

        # 放回原文件：回到原来的计划（copy2 保留 mtime，烧录指纹快路径成立）。
        shutil.copy2(keep, self.media)
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "complete")
        self.assertNotIn(_NOTE, plan.reason)

    def test_continue_reads_a_same_size_swapped_source_once(self) -> None:
        """审查 L5：源变化门与「还有没有工作」共用一份只读记忆化。

        同 size 换内容时谓词落到第 3 段哈希；烧录指纹的快路径也不命中，回退会再哈希一次
        源文件。两者在同一个作用域里，只整读一遍。
        """

        job_file = self._run_burned()
        _same_size_swap(self.media)
        # 直接调 continue_workflow：CLI 失败后打印的恢复建议是另一次只读判定，不算在内。
        with _SourceHashCounter(self.media) as counter:
            with self.assertRaises(UserInputError) as raised:
                continue_workflow(job_file)
        self.assertIn(_CHANGED, str(raised.exception))
        self.assertEqual(counter.calls, 1)

    def _move_and_relink(self, job_file: Path) -> Path:
        moved = self.root / "newhome" / "input.mp4"
        moved.parent.mkdir()
        self.media.rename(moved)
        self.assertEqual(relink_source_media(job_file, moved), moved.resolve())
        return moved

    def test_relink_moves_the_identity_with_the_source(self) -> None:
        job_file = self._run_burned()
        identity = dict(load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY])
        moved = self._move_and_relink(job_file)

        synced = load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY]
        self.assertEqual(synced["path"], str(moved.resolve()))
        self.assertEqual(synced["sha256"], identity["sha256"])
        self.assertEqual(synced["ino"], moved.stat().st_ino)
        self.assertEqual(synced["ctime_ns"], moved.stat().st_ctime_ns)

        # 旧路径出现一个无关文件：不误判。
        shutil.copyfile(self.longer, self.media)
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "complete", plan.reason)
        self.assertNotIn(_NOTE, plan.reason)

        # 新路径的文件被换掉才命中。
        shutil.copyfile(self.longer, moved)
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn(str(moved.resolve()), plan.reason)

    def test_relink_rejects_a_source_modified_while_hashing(self) -> None:
        """审查 L4：relink 同步身份前的后置 ``stat`` 复核。哈希期间文件元数据被动过
        （内容不变，checksum 仍与 proof 相等）时拒绝，Job 一个字节都不改。"""

        job_file = self._run_burned()
        moved = self.root / "newhome" / "input.mp4"
        moved.parent.mkdir()
        shutil.copy2(self.media, moved)

        import xvt.workflow as workflow

        original = workflow.file_checksum

        def touch_while_hashing(path: Path) -> str:
            digest = original(path)
            if Path(path).resolve() == moved.resolve():
                _touch(moved)
            return digest

        before = job_file.read_bytes()
        with patch("xvt.workflow.file_checksum", side_effect=touch_while_hashing):
            with self.assertRaises(UserInputError) as raised:
                relink_source_media(job_file, moved)
        self.assertIn("源文件在登记期间被修改", str(raised.exception))
        self.assertEqual(job_file.read_bytes(), before)

    def test_relink_of_a_separate_burn_media_leaves_the_identity_alone(self) -> None:
        burn_media = make_lavfi_media(self.root / "burn.mp4", audio=True, size="320x180")
        job_file = self._run_burned("--burn-media", str(burn_media))
        identity = dict(load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY])

        moved = self.root / "newhome" / "burn.mp4"
        moved.parent.mkdir()
        burn_media.rename(moved)
        self.assertEqual(relink_source_media(job_file, moved), moved.resolve())

        self.assertEqual(load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY], identity)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")

    def test_relink_of_a_legacy_job_creates_the_identity_from_the_proof(self) -> None:
        job_file = self._run_burned()
        job = load_job(job_file)
        del job.config[LOCAL_SOURCE_IDENTITY_KEY]
        save_job(job)
        proof_path = valid_artifact_path(job, "burn_fingerprint")
        assert proof_path is not None
        proof = json.loads(proof_path.read_text(encoding="utf-8"))

        moved = self._move_and_relink(job_file)
        created = load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY]
        stat = moved.stat()
        self.assertEqual(
            created,
            {
                "path": str(moved.resolve()),
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "ctime_ns": stat.st_ctime_ns,
                "ino": stat.st_ino,
                "sha256": proof["source_media_checksum"],
            },
        )
        # 旧路径出现一个大小不同的无关文件：不再按旧 Job 的 size 证伪误报。
        shutil.copyfile(self.longer, self.media)
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "complete", plan.reason)
        self.assertNotIn(_NOTE, plan.reason)

    def test_resume_checks_job_input_after_a_relink_to_a_copy(self) -> None:
        """R3-M1：relink 到副本后原位替换原文件（``job.input``），``resume`` 仍被拒。"""

        job_file = self._run_burned()
        copy = self.root / "copy" / "input.mp4"
        copy.parent.mkdir()
        shutil.copy2(self.media, copy)
        self.assertEqual(relink_source_media(job_file, copy), copy.resolve())
        self.assertEqual(
            load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY]["path"], str(copy.resolve())
        )

        _same_size_swap(self.media)
        # status / continue 的门只看身份 path：完成态不误判。
        self.assertEqual(build_recovery_plan(job_file).category, "complete")
        before = _snapshot(job_file.parent)
        with self.assertRaises(UserInputError) as raised:
            resume_job(job_file)
        self.assertIn(_CHANGED, str(raised.exception))
        self.assertIn(str(self.media.resolve()), str(raised.exception))
        self.assertEqual(_snapshot(job_file.parent), before)


class BatchTest(_Fixtures):
    """方案测试 7、11：批处理语义与 ``batch-continue`` 的重新绑定。"""

    _TRANSCRIPT = Transcript("en", "mlx", (Word("Hello.", 200, 1500, 0.9),))

    def _batch(self, **options: Any) -> tuple[Path, Path]:
        self._outputs += 1
        inputs = self.root / f"inputs{self._outputs}"
        inputs.mkdir()
        media = inputs / "clip.mp4"
        shutil.copy2(self.media, media)
        output = self.root / f"batch-out{self._outputs}"
        with patch(
            "xvt.pipeline.transcription.local.transcribe_audio", return_value=self._TRANSCRIPT
        ):
            result = run_batch(
                inputs, WorkflowOptions(input="", output=output, language="en", **options)
            )
        return result.batch_file, media

    def _item(self, batch_file: Path) -> dict[str, Any]:
        (item,) = json.loads(batch_file.read_text(encoding="utf-8"))["items"]
        return item

    def test_completed_item_is_reused_with_a_note(self) -> None:
        batch_file, media = self._batch()
        self.assertEqual(self._item(batch_file)["status"], "completed")
        shutil.copyfile(self.longer, media)

        with patch("xvt.batch.continue_workflow", side_effect=AssertionError("must reuse")):
            continue_batch(batch_file)
        item = self._item(batch_file)
        self.assertEqual(item["status"], "completed")
        self.assertIn(_NOTE, item["recovery_plan"]["reason"])

    def test_unfinished_item_fails_with_the_root_cause(self) -> None:
        batch_file, media = self._batch(target_language="zh-CN", provider="agent")
        self.assertEqual(self._item(batch_file)["status"], "awaiting_input")
        shutil.copyfile(self.longer, media)

        continue_batch(batch_file)
        item = self._item(batch_file)
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["recovery_plan"]["category"], "manual_fix")
        self.assertIn(_CHANGED, item["recovery_plan"]["reason"])

    def test_batch_continue_rebinds_completed_items(self) -> None:
        batch_file, media = self._batch()
        job_file = Path(self._item(batch_file)["job_file"])
        identity = dict(load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY])
        _touch(media)

        continue_batch(batch_file)
        rebound = load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY]
        self.assertEqual(self._item(batch_file)["status"], "completed")
        self.assertEqual(rebound["sha256"], identity["sha256"])
        self.assertEqual(rebound["mtime_ns"], media.stat().st_mtime_ns)
        self.assertNotIn(_NOTE, self._item(batch_file)["recovery_plan"]["reason"])


# ---------------------------------------------------------------------------
# PR2：CLI 命令入口门（docs/LOCAL_SOURCE_CLI_GATE_PLAN.md「测试」2–10）
# ---------------------------------------------------------------------------

_LONG_TRANSLATED_SRT = (
    "1\n00:00:00,200 --> 00:00:01,500\n"
    "你好这一行译文被故意写得非常非常长用来触发显示宽度复核从而让译文 QA 停在人工确认上"
    "而且还要更长更长更长\n"
)
# 换源之后受限命令一律不得调用翻译提供方或 ASR（「被调用即失败」，打桩点在调用点上）。
_PROVIDER_FORBIDDEN = {
    "xvt.pipeline.translation.resolve_provider": "provider must not be resolved",
    "xvt.pipeline.translation.translate_batch": "provider must not be called",
    "xvt.translation_provider.urlopen": "no network",
    "xvt.pipeline.transcription.local.transcribe_audio": "ASR must not run",
}
# 受限命令的最小参数：只需 argparse 接受，门在分派之前判定。键是**手写**的 17 条，不从
# cli 的表里取：命令被从受限表删掉或挪进豁免表时，这里照旧期望它被拒绝而变红。
_GATED_ARGV: dict[str, tuple[str, ...]] = {
    "apply": ("{job}", "{response}"),
    "apply-translation": ("{job}", "{response}", "--target-language", "zh-CN"),
    "import-translation": ("{job}", "{translated}", "--target-language", "zh-CN"),
    "prepare-translation": ("{job}", "--source-language", "en", "--target-language", "zh-CN"),
    "translate": ("{job}", "--target-language", "zh-CN", "--provider", "agent"),
    "polish-translation": ("{job}",),
    "apply-polish-translation": ("{job}", "{response}"),
    "apply-semantic-review": ("{job}", "{response}"),
    "retranslate-cues": ("{job}", "--cue", "1", "--target-language", "zh-CN"),
    "apply-cue-retranslation": (
        "{job}",
        "{response}",
        "--cue",
        "1",
        "--target-language",
        "zh-CN",
    ),
    "apply-translation-review-fixes": ("{job}", "{response}"),
    "apply-source-review-fixes": ("{job}", "{response}"),
    "resegment-translation": ("{job}",),
    "set-max-resolution": ("{job}", "144"),
    "acknowledge-translation-review": ("{job}",),
    "burn": ("{job}",),
    "preview": ("{job}",),
}
# 同一命令的其它入口形态：不取锁的只读预检，以及 apply 之后接着 continue。
_GATED_VARIANTS: tuple[tuple[str, ...], ...] = (
    ("apply", "{job}", "{response}", "--check"),
    ("apply", "{job}", "{response}", "--continue"),
    ("apply-translation-review-fixes", "{job}", "{response}", "--check"),
)
# 豁免与自守命令（同样手写 11 条）：换源后门不拦，照常分派。
_UNGATED_ARGV: dict[str, tuple[str, ...]] = {
    "status": ("{job}",),
    "verify": ("{job}",),
    "relink-burned-output": ("{job}", "{media}"),
    "relink-source-media": ("{job}", "{media}"),
    "drop-imported-translation": ("{job}",),
    "drop-source-revisions": ("{job}",),
    "build-translation-context": ("{job}",),
    "prepare-source-review": ("{job}", "--cue", "1"),
    "continue": ("{job}",),
    "resume": ("{job}",),
    "rebuild-source": ("{job}", "--strategy", "asr"),
}


def _translation_response(job_file: Path, path: Path) -> Path:
    """按当前 Agent 翻译 manifest 生成一份合法回填响应。"""

    manifest_path = valid_artifact_path(load_job(job_file), "translation_batches")
    assert manifest_path is not None
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    items = [
        {"id": item["id"], "text": f"译文第{item['id']}句。"}
        for batch in manifest["batches"]
        for item in batch["items"]
    ]
    path.write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
    return path


def _jsonl_events(*argv: str) -> tuple[int, list[dict[str, Any]]]:
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        code = main(list(argv))
    return code, [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


class _GateFixtures(_Fixtures):
    def setUp(self) -> None:
        super().setUp()
        self.response = self.root / "response.json"
        self.response.write_text("{}", encoding="utf-8")

    def _argv(self, template: tuple[str, ...], job_file: Path) -> list[str]:
        values = {
            "job": str(job_file),
            "response": str(self.response),
            "translated": str(self.translated),
            "media": str(self.media),
        }
        return [part.format(**values) for part in template]

    def _agent_job(self, *extra: str) -> Path:
        return self._run("--target-language", "zh-CN", "--provider", "agent", *extra)

    def _imported_job(self) -> Path:
        return self._run(
            "--translation-subtitles", str(self.translated), "--target-language", "zh-CN"
        )

    def _dispatch(self, *argv: str) -> tuple[int, str, int]:
        """替换 ``_run_command`` 跑一条命令：返回退出码、输出与分派次数。"""

        with patch("xvt.cli._run_command", return_value=0) as dispatch:
            code, text = _cli(*argv)
        return code, text, dispatch.call_count

    def _assert_refused(self, job_file: Path, *argv: str, forbidden: dict[str, str]) -> str:
        """真实 CLI：退出码 2、报源已变化、Job 目录字节不变，被禁的调用点一次都没碰。"""

        before = _job_snapshot(job_file)
        with ExitStack() as stack:
            for target, message in {**_PROVIDER_FORBIDDEN, **forbidden}.items():
                stack.enter_context(patch(target, side_effect=AssertionError(message)))
            code, text = _cli(*argv)
        self.assertEqual(code, 2, text)
        self.assertIn(_CHANGED, text)
        self.assertEqual(_job_snapshot(job_file), before)
        return text


class CliGateRefusalTest(_GateFixtures):
    """方案测试 2、3：受限命令换源后在分派之前拒绝，零写盘、零 provider 调用。"""

    def test_gated_argv_table_matches_the_cli_table(self) -> None:
        self.assertEqual(set(_GATED_ARGV), set(_SOURCE_IDENTITY_GATED_COMMANDS))
        self.assertEqual(
            set(_UNGATED_ARGV),
            set(_SOURCE_IDENTITY_EXEMPT_COMMANDS | _SOURCE_IDENTITY_SELF_GUARDED_COMMANDS),
        )

    def test_every_gated_command_is_refused_before_dispatch(self) -> None:
        job_file = self._run()
        self._swap_longer()
        before = _job_snapshot(job_file)
        templates = [(command, *argv) for command, argv in sorted(_GATED_ARGV.items())]
        for template in [*templates, *_GATED_VARIANTS]:
            with self.subTest(argv=template):
                with patch(
                    "xvt.cli._run_command", side_effect=AssertionError("dispatched")
                ) as dispatch:
                    code, text = _cli(*self._argv(template, job_file))
                self.assertEqual(code, 2, text)
                self.assertIn(_CHANGED, text)
                self.assertEqual(dispatch.call_count, 0)
                self.assertEqual(_job_snapshot(job_file), before)

    def test_control_gated_commands_reach_dispatch_when_the_source_is_unchanged(self) -> None:
        """对照：源没换时同一组参数都分派到命令（证明替换的 ``_run_command`` 生效）。"""

        job_file = self._run()
        templates = [(command, *argv) for command, argv in sorted(_GATED_ARGV.items())]
        for template in [*templates, *_GATED_VARIANTS]:
            with self.subTest(argv=template):
                code, text, calls = self._dispatch(*self._argv(template, job_file))
                self.assertEqual(code, 0, text)
                self.assertEqual(calls, 1)

    def test_ungated_commands_reach_dispatch_after_a_swap(self) -> None:
        """豁免与自守命令换源后门不拦（``continue`` 挪进受限表时这里变红）。"""

        job_file = self._run()
        self._swap_longer()
        for command, argv in sorted(_UNGATED_ARGV.items()):
            with self.subTest(command=command):
                code, text, calls = self._dispatch(command, *self._argv(argv, job_file))
                self.assertEqual(code, 0, text)
                self.assertEqual(calls, 1)

    def test_real_commands_on_an_agent_job_are_refused(self) -> None:
        """调研实测的空窗：``translate --provider agent``、``prepare-translation``、
        ``import-translation``、``apply``（含 ``--continue``）在旧代码上换源后照常改写 Job。"""

        job_file = self._agent_job()
        response = _translation_response(job_file, self.root / "agent-response.json")
        self._swap_longer()
        forbidden = {
            "xvt.cli.prepare_agent_translation": "prepare must not run",
            "xvt.cli.run_translation": "translate must not run",
            "xvt.cli.apply_subtitle_translation": "import must not run",
            "xvt.cli.apply_agent_translation": "apply must not run",
            "xvt.cli.continue_workflow": "continue must not run",
            "xvt.cli.resegment_translation": "resegment must not run",
        }
        job = str(job_file)
        for argv in (
            ("translate", job, "--target-language", "zh-CN", "--provider", "agent"),
            ("prepare-translation", job, "--source-language", "en", "--target-language", "zh-CN"),
            ("import-translation", job, str(self.translated), "--target-language", "zh-CN"),
            ("apply", job, str(response)),
            ("apply", job, str(response), "--continue"),
            ("resegment-translation", job),
        ):
            with self.subTest(argv=argv[0:1] + argv[2:]):
                self._assert_refused(job_file, *argv, forbidden=forbidden)

    def test_control_agent_job_commands_write_when_the_source_is_unchanged(self) -> None:
        """对照：源没换时同样的命令确实改写 Job（零写盘断言不是因为命令本来就不写）。"""

        job = str(self._agent_job())
        for argv in (
            ("translate", job, "--target-language", "zh-CN", "--provider", "agent"),
            ("prepare-translation", job, "--source-language", "en", "--target-language", "zh-CN"),
            ("import-translation", job, str(self.translated), "--target-language", "zh-CN"),
        ):
            with self.subTest(command=argv[0]):
                before = _job_snapshot(Path(job))
                code, text = _cli(*argv)
                self.assertEqual(code, 0, text)
                self.assertNotEqual(_job_snapshot(Path(job)), before)

    def test_set_max_resolution_is_refused(self) -> None:
        control_source = self.root / "control.mp4"
        shutil.copy2(self.media, control_source)
        job_file = self._agent_job("--burn")
        control = self._run(
            "--target-language", "zh-CN", "--provider", "agent", "--burn", media=control_source
        )
        self._swap_longer()
        self._assert_refused(job_file, "set-max-resolution", str(job_file), "144", forbidden={})

        # 对照：源没换的 Job 上同一条命令照常写入。
        before = control.read_bytes()
        code, text = _cli("set-max-resolution", str(control), "144")
        self.assertEqual(code, 0, text)
        self.assertNotEqual(control.read_bytes(), before)

    def test_translated_job_commands_are_refused(self) -> None:
        job_file = self._imported_job()
        self._swap_longer()
        forbidden = {
            "xvt.cli.burn_translated_job": "must not burn",
            "xvt.cli.preview_translated_job": "must not preview",
            "xvt.cli.acknowledge_translation_review": "must not acknowledge",
        }
        for argv in (
            ("acknowledge-translation-review", str(job_file)),
            ("burn", str(job_file)),
            ("preview", str(job_file)),
        ):
            with self.subTest(command=argv[0]):
                self._assert_refused(job_file, *argv, forbidden=forbidden)

    def test_control_burn_and_preview_patches_are_reached(self) -> None:
        """对照：源没换时 ``burn`` / ``preview`` 走到被替换的调用点。"""

        job_file = self._imported_job()
        for command, target in (
            ("burn", "xvt.cli.burn_translated_job"),
            ("preview", "xvt.cli.preview_translated_job"),
        ):
            with self.subTest(command=command):
                with patch(target, side_effect=AssertionError(f"{command} reached")):
                    with self.assertRaisesRegex(AssertionError, f"{command} reached"):
                        _cli(command, str(job_file))

    def test_gate_runs_after_the_job_lock(self) -> None:
        """门在取锁之后：别的进程持有 Job 锁时报锁冲突（7），不是源已变化（2）。"""

        job_file = self._run()
        self._swap_longer()
        with job_lock(job_file):
            code, text = _cli("translate", str(job_file), "--target-language", "zh-CN")
        self.assertEqual(code, ExitCode.LOCKED, text)
        self.assertNotIn(_CHANGED, text)

    def test_refusal_output_carries_the_recovery_plan(self) -> None:
        """方案测试 5：失败输出与 ``continue`` 被拒时一致。"""

        job_file = self._agent_job()
        self._swap_longer()
        argv = ("translate", str(job_file), "--target-language", "zh-CN", "--provider", "agent")
        code, text = _cli(*argv)
        self.assertEqual(code, 2, text)
        self.assertIn("任务失败：", text)
        self.assertIn(_CHANGED, text)
        self.assertIn(f"任务文件: {job_file.resolve()}", text)
        self.assertIn("恢复建议：", text)

        code, events = _jsonl_events(*argv, "--events-jsonl")
        self.assertEqual(code, 2)
        failed = events[-1]
        self.assertEqual(failed["type"], "cli_failed")
        self.assertIn(_CHANGED, failed["data"]["error"]["message"])
        self.assertEqual(failed["data"]["recovery_plan"]["category"], "manual_fix")

        # set-max-resolution 没有 --events-jsonl：同样是人读的失败格式。
        burn_source = make_lavfi_media(self.root / "burn-source.mp4", audio=True)
        burn_job = self._run(
            "--target-language", "zh-CN", "--provider", "agent", "--burn", media=burn_source
        )
        shutil.copyfile(self.longer, burn_source)
        code, text = _cli("set-max-resolution", str(burn_job), "144")
        self.assertEqual(code, 2, text)
        self.assertIn("任务失败：", text)
        self.assertIn(f"任务文件: {burn_job.resolve()}", text)


class CliGateBoundaryTest(_GateFixtures):
    """方案测试 4：``--media`` 豁免、豁免命令真跑、``job.json`` 读不出、远程与纯字幕 Job。"""

    def test_media_naming_another_file_is_exempt(self) -> None:
        job_file = self._imported_job()
        self._swap_longer()
        other = self.root / "other.mp4"
        shutil.copyfile(self.longer, other)
        for command in ("burn", "preview"):
            with self.subTest(command=command):
                code, text, calls = self._dispatch(command, str(job_file), "--media", str(other))
                self.assertEqual(code, 0, text)
                self.assertEqual(calls, 1)

    def test_media_naming_the_source_under_any_spelling_is_still_judged(self) -> None:
        job_file = self._imported_job()
        self._swap_longer()
        hardlink = self.root / "hardlink.mp4"
        os.link(self.media, hardlink)
        symlink = self.root / "symlink.mp4"
        symlink.symlink_to(self.media)
        spellings = {
            "original": str(self.media),
            "hardlink": str(hardlink),
            "symlink": str(symlink),
            "home": "~/input.mp4",
            "empty": "",
            # samefile 出错（文件不存在）：不豁免、照常判定（第二轮 N1）。
            "missing": str(self.root / "missing.mp4"),
        }
        upper = self.media.with_name(self.media.name.upper())
        if upper.exists():  # 大小写不敏感的文件系统（macOS 默认 APFS）
            spellings["case"] = str(upper)
        with patch.dict(os.environ, {"HOME": str(self.root)}):
            for name, media in spellings.items():
                for command in ("burn", "preview"):
                    with self.subTest(spelling=name, command=command):
                        code, text, calls = self._dispatch(command, str(job_file), "--media", media)
                        self.assertEqual(code, 2, text)
                        self.assertIn(_CHANGED, text)
                        self.assertEqual(calls, 0)

    def test_legacy_job_compares_media_with_the_job_input(self) -> None:
        job_file = self._imported_job()
        job = load_job(job_file)
        del job.config[LOCAL_SOURCE_IDENTITY_KEY]
        save_job(job)
        self._swap_longer()  # 旧 Job：media_info 记的 size 证伪
        other = self.root / "other.mp4"
        shutil.copyfile(self.longer, other)
        code, text, calls = self._dispatch("burn", str(job_file), "--media", str(other))
        self.assertEqual((code, calls), (0, 1), text)
        code, text, calls = self._dispatch("burn", str(job_file), "--media", job.input)
        self.assertEqual((code, calls), (2, 0), text)
        self.assertIn(_CHANGED, text)

    def test_exempt_commands_really_run_after_a_swap(self) -> None:
        job_file = self._run()
        self._swap_longer()
        for argv in (
            ("verify", str(job_file)),
            ("build-translation-context", str(job_file)),
            ("prepare-source-review", str(job_file), "--cue", "1"),
        ):
            with self.subTest(command=argv[0]):
                code, text = _cli(*argv)
                self.assertEqual(code, 0, text)
        self.assertIsNotNone(valid_artifact_path(load_job(job_file), "translation_context"))

    def test_unreadable_job_file_reports_the_commands_own_error(self) -> None:
        """``job.json`` 读不出时门不出声：``apply`` 先读响应文件，报的仍是它自己的错。"""

        broken = self.root / "broken"
        broken.mkdir()
        job_file = broken / "job.json"
        missing_response = self.root / "missing-response.json"
        for content in ("{", "[]", "{}"):
            with self.subTest(content=content):
                job_file.write_text(content, encoding="utf-8")
                code, text = _cli("apply", str(job_file), str(missing_response))
                self.assertEqual(code, 2, text)
                self.assertIn("cannot read response file", text)

    def test_remote_and_subtitle_jobs_pass_the_gate(self) -> None:
        identity = common.local_source_identity_record(self.media)
        remote = create_job("https://media.example.com/watch/x", self.root / "work", {})
        remote.config[LOCAL_SOURCE_IDENTITY_KEY] = identity
        save_job(remote)
        output = self.root / "out-subtitle"
        code, text = _cli("run", str(self.subtitles), "--language", "en", "--output", str(output))
        self.assertEqual(code, 0, text)
        (subtitle_file,) = _job_files(output)
        subtitle = load_job(subtitle_file)
        subtitle.config[LOCAL_SOURCE_IDENTITY_KEY] = identity
        save_job(subtitle)
        self._swap_longer()
        for job_file in (get_job_file(remote), subtitle_file):
            with self.subTest(job=job_file.parent.name):
                code, text, calls = self._dispatch(
                    "translate", str(job_file), "--target-language", "zh-CN"
                )
                self.assertEqual((code, calls), (0, 1), text)


class CliGateRebindTest(_GateFixtures):
    """方案测试 6、7、8：``--check``、正常返回后的重新绑定、命令内部拒绝时不重新绑定。"""

    def _identity(self, job_file: Path) -> dict[str, Any]:
        return dict(load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY])

    def _assert_rebound(self, job_file: Path, original: dict[str, Any]) -> None:
        rebound = self._identity(job_file)
        stat = self.media.stat()
        self.assertEqual(rebound["sha256"], original["sha256"])
        self.assertEqual(rebound["path"], original["path"])
        self.assertEqual(rebound["mtime_ns"], stat.st_mtime_ns)
        self.assertEqual(rebound["ctime_ns"], stat.st_ctime_ns)
        self.assertNotEqual(rebound["mtime_ns"], original["mtime_ns"])

    def test_apply_check_passes_a_touched_source_without_writing(self) -> None:
        job_file = self._run()
        code, text = _cli("prepare-source-review", str(job_file), "--cue", "1")
        self.assertEqual(code, 0, text)
        (template,) = (job_file.parent / "review").glob("source-review-*.json")
        revision = json.loads(template.read_text(encoding="utf-8"))
        revision["items"][0]["text"] = "Hello, world."
        template.write_text(json.dumps(revision), encoding="utf-8")
        _touch(self.media)
        self.assertIsNotNone(common.local_source_media_check(load_job(job_file)).rebind)

        before = _job_snapshot(job_file)
        code, text = _cli("apply", str(job_file), str(template), "--check")
        self.assertEqual(code, 0, text)
        self.assertEqual(_job_snapshot(job_file), before)

        self._swap_longer()
        code, text = _cli("apply", str(job_file), str(template), "--check")
        self.assertEqual(code, 2, text)
        self.assertIn(_CHANGED, text)
        self.assertEqual(_job_snapshot(job_file), before)

    def test_check_never_rebinds_even_when_the_command_writes(self) -> None:
        """``--check`` 不重新绑定：替身命令改写了 ``job.json`` 也不行。

        对照：不带 ``--check`` 时同一个替身会触发重新绑定。
        """

        job_file = self._run()
        original = self._identity(job_file)
        _touch(self.media)

        def write_job(parsed: Any) -> int:
            job = load_job(parsed.job_file)
            job.config["written_by_command"] = parsed.check
            save_job(job)
            return 0

        argv = ("apply", str(job_file), str(self.response))
        with patch("xvt.cli._run_command", side_effect=write_job):
            self.assertEqual(_cli(*argv, "--check")[0], 0)
        self.assertEqual(self._identity(job_file), original)
        self.assertTrue(load_job(job_file).config["written_by_command"])

        with patch("xvt.cli._run_command", side_effect=write_job):
            self.assertEqual(_cli(*argv)[0], 0)
        self._assert_rebound(job_file, original)
        self.assertFalse(load_job(job_file).config["written_by_command"])

    def test_writing_command_rebinds_and_keeps_its_own_write(self) -> None:
        job_file = self._agent_job("--burn")
        original = self._identity(job_file)
        _touch(self.media)
        argv = ("set-max-resolution", str(job_file), "144")

        with _SourceHashCounter(self.media) as counter:
            code, text = _cli(*argv)
        self.assertEqual(code, 0, text)
        # 门那一次哈希交给重新绑定复用，不读第二遍。
        self.assertEqual(counter.calls, 1)
        self._assert_rebound(job_file, original)
        # 重新 load_job 之后才改写：命令自己写下的上限仍在。
        self.assertEqual(load_job(job_file).config["workflow"]["max_resolution"], 144)

        # 第二次同样的命令（no-op）：快路径命中，源文件一次都不整读。
        with _SourceHashCounter(self.media) as counter:
            code, text = _cli(*argv)
        self.assertEqual(code, 0, text)
        self.assertEqual(counter.calls, 0)

    def test_agent_command_rebinds_after_writing(self) -> None:
        """不调 provider 的翻译侧受限命令同样在写入之后重新绑定。"""

        job_file = self._agent_job()
        original = self._identity(job_file)
        _touch(self.media)
        code, text = _cli(
            "prepare-translation",
            str(job_file),
            "--source-language",
            "en",
            "--target-language",
            "zh-CN",
        )
        self.assertEqual(code, 0, text)
        self._assert_rebound(job_file, original)
        self.assertIsNotNone(valid_artifact_path(load_job(job_file), "translation_batches"))

    def test_command_refused_inside_does_not_rebind(self) -> None:
        """方案测试 7、8（假设二）：命令内部拒绝（以异常出口）时不重新绑定。"""

        job_file = self._agent_job()
        invalid = self.root / "invalid.json"
        invalid.write_text(json.dumps({"items": [{"id": 99, "text": "x"}]}), encoding="utf-8")
        _touch(self.media)
        self.assertIsNotNone(common.local_source_media_check(load_job(job_file)).rebind)

        before = job_file.read_bytes()
        code, text = _cli("apply", str(job_file), str(invalid))
        self.assertEqual(code, 2, text)
        self.assertIn("cover the requested cue ids", text)
        self.assertEqual(job_file.read_bytes(), before)

    def test_command_that_raises_after_writing_does_not_rebind(self) -> None:
        job_file = self._run()
        original = self._identity(job_file)
        _touch(self.media)

        def write_then_fail(parsed: Any) -> int:
            job = load_job(parsed.job_file)
            job.config["written_by_command"] = True
            save_job(job)
            raise UserInputError("refused inside the command")

        with patch("xvt.cli._run_command", side_effect=write_then_fail):
            code, text = _cli("apply", str(job_file), str(self.response))
        self.assertEqual(code, 2, text)
        self.assertTrue(load_job(job_file).config["written_by_command"])
        self.assertEqual(self._identity(job_file), original)

    def test_noop_command_does_not_rebind(self) -> None:
        """第一轮 M5：``set-max-resolution`` 设成当前值时「未写入」的承诺仍成立。"""

        job_file = self._agent_job("--burn")
        _touch(self.media)
        self.assertIsNotNone(common.local_source_media_check(load_job(job_file)).rebind)
        before = job_file.read_bytes()
        code, text = _cli("set-max-resolution", str(job_file), "none")
        self.assertEqual(code, 0, text)
        self.assertIn("未写入", text)
        self.assertEqual(job_file.read_bytes(), before)

    def test_apply_continue_rebinds_once(self) -> None:
        """``apply --continue``：continue_workflow 内部已重新绑定，外层那次判定为已是最新。"""

        job_file = self._agent_job()
        original = self._identity(job_file)
        response = _translation_response(job_file, self.root / "agent-response.json")
        _touch(self.media)
        rebinds: list[bool] = []
        real = common.rebind_local_source_identity

        def record(*args: Any, **kwargs: Any) -> bool:
            rebinds.append(real(*args, **kwargs))
            return rebinds[-1]

        with (
            patch("xvt.cli.rebind_local_source_identity", side_effect=record),
            patch("xvt.workflow.rebind_local_source_identity", side_effect=record),
        ):
            code, text = _cli("apply", str(job_file), str(response), "--continue")
        self.assertEqual(code, 0, text)
        self.assertEqual(rebinds, [True, False])
        self._assert_rebound(job_file, original)

    def test_rebind_helper_does_not_write_when_already_current(self) -> None:
        """方案 L4：身份元数据已是当前值时不写盘。"""

        job_file = self._run()
        _touch(self.media)
        check = common.local_source_media_check(load_job(job_file))
        self.assertTrue(common.rebind_local_source_identity(load_job(job_file), check))
        before = job_file.read_bytes()
        self.assertFalse(common.rebind_local_source_identity(load_job(job_file), check))
        self.assertEqual(job_file.read_bytes(), before)


class ContinueAcknowledgmentTest(_GateFixtures):
    """方案测试 9：``continue --acknowledge-*`` 在写确认记录之前过入口三道拒绝。"""

    def _review_job(self) -> Path:
        long_translation = self.root / "long.srt"
        long_translation.write_text(_LONG_TRANSLATED_SRT, encoding="utf-8")
        job_file = self._run(
            "--translation-subtitles", str(long_translation), "--target-language", "zh-CN"
        )
        plan = build_recovery_plan(job_file)
        self.assertIn("--acknowledge-subtitle-review", plan.primary_command or "")
        return job_file

    def _acknowledge(self, job_file: Path) -> tuple[int, str]:
        return _cli("continue", str(job_file), "--acknowledge-subtitle-review")

    def _assert_not_acknowledged(self, job_file: Path, before: dict[str, bytes]) -> None:
        self.assertEqual(_job_snapshot(job_file), before)
        self.assertNotIn("subtitle_review_acknowledgment", load_job(job_file).config)

    def test_swapped_source_is_refused_before_the_acknowledgment(self) -> None:
        job_file = self._review_job()
        self._swap_longer()
        before = _job_snapshot(job_file)
        code, text = self._acknowledge(job_file)
        self.assertEqual(code, 2, text)
        self.assertIn(_CHANGED, text)
        self._assert_not_acknowledged(job_file, before)

    def test_t7_is_refused_before_the_acknowledgment(self) -> None:
        job_file = self._review_job()
        job = load_job(job_file)
        revision = job_file.parent / "artifacts" / "source-review-revision.json"
        source_cues_checksum = next(
            item.checksum for item in job.artifacts if item.kind == "source_cues"
        )
        revision.write_text(
            json.dumps({"reviewed_source_cues_checksum": source_cues_checksum}),
            encoding="utf-8",
        )
        job.artifacts.append(
            Artifact("source_review_revision", str(revision), content_checksum(revision))
        )
        save_job(job)
        source_cues = valid_artifact_path(job, "source_cues")
        assert source_cues is not None
        source_cues.unlink()

        before = _job_snapshot(job_file)
        code, text = self._acknowledge(job_file)
        self.assertEqual(code, 2, text)
        self.assertIn(f"drop-source-revisions {job_file.resolve()}", text)
        self._assert_not_acknowledged(job_file, before)

    def test_e16_is_refused_before_the_acknowledgment(self) -> None:
        job_file = self._review_job()
        job = load_job(job_file)
        common.set_stage(
            job,
            StageName.RENDER,
            StageStatus.FAILED,
            None,
            error=f"{SOURCE_AUDIO_MISSING_MARKER} 下载到的视频没有音轨。",
            error_category="source_audio_missing",
        )
        before = _job_snapshot(job_file)
        code, text = self._acknowledge(job_file)
        self.assertEqual(code, ExitCode.DEPENDENCY_ERROR, text)
        self.assertIn(SOURCE_AUDIO_MISSING_MARKER, text)
        self._assert_not_acknowledged(job_file, before)

    def test_completed_job_with_a_swapped_source_still_acknowledges(self) -> None:
        job_file = self._review_job()
        code, text = self._acknowledge(job_file)
        self.assertEqual(code, 0, text)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")
        self._swap_longer()
        code, text = self._acknowledge(job_file)
        self.assertEqual(code, 0, text)

    def test_atomic_job_keeps_writing_the_acknowledgment_first(self) -> None:
        """第二轮 N2：没有 workflow 配置的原子 Job 跳过预判、保持现状。"""

        job_file = self._review_job()
        job = load_job(job_file)
        workflow = job.config.pop("workflow")
        job.config["target_language"] = workflow["target_language"]
        save_job(job)
        self._swap_longer()
        code, text = self._acknowledge(job_file)
        self.assertEqual(code, 2, text)
        self.assertIn("subtitle_review_acknowledgment", load_job(job_file).config)

    def test_translation_review_acknowledgment_is_prechecked_too(self) -> None:
        """审查 L1（M21）：预判对 ``--acknowledge-translation-review`` 同样生效。

        确认本体在调用点上替换成「被调用即失败」：预判在它之前拒绝，所以它一次都不被调用。
        """

        job_file = self._agent_job()
        self._swap_longer()
        before = _job_snapshot(job_file)
        with patch(
            "xvt.cli.acknowledge_translation_review",
            side_effect=AssertionError("acknowledgment must not be written"),
        ):
            code, text = _cli("continue", str(job_file), "--acknowledge-translation-review")
        self.assertEqual(code, 2, text)
        self.assertIn(_CHANGED, text)
        self.assertEqual(_job_snapshot(job_file), before)
        self.assertNotIn("translation_review_acknowledgment", load_job(job_file).config)

    def test_precheck_names_the_same_job_path_as_continue_workflow(self) -> None:
        """审查 L1（M23）：经软链传入 ``job_file`` 时，预判的 T7 文案与 ``continue_workflow``
        自己拒绝时逐字相同（都点名 resolve 之后的路径）。"""

        job_file = self._review_job()
        job = load_job(job_file)
        revision = job_file.parent / "artifacts" / "source-review-revision.json"
        source_cues_checksum = next(
            item.checksum for item in job.artifacts if item.kind == "source_cues"
        )
        revision.write_text(
            json.dumps({"reviewed_source_cues_checksum": source_cues_checksum}),
            encoding="utf-8",
        )
        job.artifacts.append(
            Artifact("source_review_revision", str(revision), content_checksum(revision))
        )
        save_job(job)
        source_cues = valid_artifact_path(job, "source_cues")
        assert source_cues is not None
        source_cues.unlink()
        link = self.root / "job-link"
        link.symlink_to(job_file.parent, target_is_directory=True)
        via_link = link / job_file.name

        def failure_line(text: str) -> str:
            (line,) = [item for item in text.splitlines() if item.startswith("任务失败：")]
            return line

        before = _job_snapshot(job_file)
        code, acknowledged = _cli("continue", str(via_link), "--acknowledge-subtitle-review")
        self.assertEqual(code, 2, acknowledged)
        code, plain = _cli("continue", str(via_link))
        self.assertEqual(code, 2, plain)
        self.assertEqual(failure_line(acknowledged), failure_line(plain))
        self.assertIn(f"drop-source-revisions {job_file.resolve()}，", failure_line(plain))
        self._assert_not_acknowledged(job_file, before)

    def test_both_entries_call_continue_entry_check(self) -> None:
        """``_cmd_continue`` 的预判与 ``continue_workflow`` 都经 ``continue_entry_check``（打桩，
        不比对象身份）；不带确认参数时 ``_cmd_continue`` 不预判。"""

        job_file = self._review_job()
        before = _job_snapshot(job_file)
        with patch("xvt.cli.continue_entry_check", side_effect=UserInputError("cli-entry")):
            code, text = self._acknowledge(job_file)
        self.assertEqual(code, 2, text)
        self.assertIn("cli-entry", text)
        self._assert_not_acknowledged(job_file, before)

        with patch("xvt.workflow.continue_entry_check", side_effect=UserInputError("wf-entry")):
            code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 2, text)
        self.assertIn("wf-entry", text)

        with patch("xvt.cli.continue_entry_check", side_effect=AssertionError("no precheck")):
            code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 0, text)


@unittest.skipUnless(ffmpeg_can_render_ass(), FFMPEG_REQUIREMENT)
class CliGateRelinkedMediaTest(_GateFixtures):
    """审查 L1（M22）：``relink-source-media`` 之后身份 path 与 ``job.input`` 分叉，
    ``--media`` 必须与身份 path 比较。"""

    def test_media_is_compared_with_the_relinked_identity_path(self) -> None:
        job_file = self._run_burned()
        moved = self.root / "newhome" / "input.mp4"
        moved.parent.mkdir()
        self.media.rename(moved)
        self.assertEqual(relink_source_media(job_file, moved), moved.resolve())
        job = load_job(job_file)
        self.assertEqual(job.config[LOCAL_SOURCE_IDENTITY_KEY]["path"], str(moved.resolve()))
        self.assertEqual(job.input, str(self.media))
        # 原位置出现一个内容不同的无关文件；新位置（身份 path）上的源被换掉。
        shutil.copyfile(self.longer, self.media)
        shutil.copyfile(self.longer, moved)

        for command in ("burn", "preview"):
            with self.subTest(command=command, media="identity path"):
                code, text, calls = self._dispatch(command, str(job_file), "--media", str(moved))
                self.assertEqual((code, calls), (2, 0), text)
                self.assertIn(str(moved.resolve()), text)
            with self.subTest(command=command, media="job.input"):
                code, text, calls = self._dispatch(command, str(job_file), "--media", job.input)
                self.assertEqual((code, calls), (0, 1), text)


if __name__ == "__main__":
    unittest.main()
