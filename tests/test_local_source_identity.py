"""本地源媒体身份：源文件在 Job 创建后被原位换成内容不同的文件时 fail closed（PR1）。

方案 docs/LOCAL_SOURCE_IDENTITY_PLAN.md「测试」PR1 部分 1–12。本文件钉住：

- ``run`` 登记 ``config.local_source_identity``，与 ``media_info`` 同一次 ``save_job`` 落盘；
- 唯一只读谓词 ``pipeline.common.local_source_media_check`` 的
  三段判定、旧 Job 的 size 证伪与快路径的 ctime / ino；
- ``status`` 的外层包装（complete 只加注、其余改判 ``manual_fix`` 并按白名单清字段）；
- ``continue`` 的源变化门、``resume`` / ``rebuild-source`` 的入口拒绝、重新绑定的时机；
- ``relink-source-media`` 同步身份与批处理语义。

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
from xvt.cli import main
from xvt.errors import UserInputError
from xvt.job_store import create_job, get_job_file, load_job, save_job
from xvt.media import probe_media
from xvt.models import Artifact, Job, Transcript, Word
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
        self.assertEqual(build_recovery_plan(job_file).category, "complete")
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


if __name__ == "__main__":
    unittest.main()
