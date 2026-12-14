"""转写腿修复的导航：``status`` 不再对丢了源 SRT 的 Job 报完成（STATUS_TRANSCRIPTION_LEG_PLAN）。

方案 docs/STATUS_TRANSCRIPTION_LEG_PLAN.md「测试」1–7。本文件钉住：

- 唯一只读谓词 ``pipeline.common.transcription_repair_blocker``（经 ``resume_job`` 的 cues 有效
  分支修转写腿会不会失败）的每一行；
- ``resume_job`` 在 cues 有效分支补回 ``media.json``（前后 ``stat``、只对能核验源文件的 Job），
  补不回时在 rebind 之前拒绝；cues 失效分支的报错逐字不变；
- ``continue_entry_check`` 的第四道（含 ``--acknowledge-*`` 的写前预判）；
- ``status`` 的转写腿外层包装（规则 1、规则 2、E16 例外、按命令动词判定）；
- 同口径：``status`` 推荐的命令不会以退出码 2 失败，拒绝时三处文案逐字相同；
- 批处理的条目终态。

**媒体探测真跑**：媒体由 ``make_lavfi_media`` 现造，ffprobe 不打桩。ASR 与翻译一律绕开：Job
带用户字幕（``--subtitles``）与导入译文，或用 Agent 模式停在等待；远程 Job 只替掉网络
（``test_silent_source_status._RemoteNetwork``）；批处理用例只把 ``transcribe_audio`` 桩成固定
结果。
"""

from __future__ import annotations

import json
import shlex
import shutil
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import patch

from test_local_source_identity import (
    _CHANGED,
    _CLEARED_FIELDS,
    LOCAL_SOURCE_IDENTITY_KEY,
    _cli,
    _Fixtures,
    _job_files,
    _job_snapshot,
    _SourceHashCounter,
    _touch,
)

import xvt.recovery
from xvt.batch import continue_batch, run_batch
from xvt.errors import SOURCE_AUDIO_MISSING_MARKER
from xvt.job_store import load_job, save_job
from xvt.models import Artifact, StageName, StageStatus, Transcript, Word
from xvt.pipeline import resume_job
from xvt.pipeline.common import LocalSourceCheck, transcription_repair_blocker
from xvt.recovery import RecoveryPlan, build_recovery_plan, file_checksum, valid_artifact_path
from xvt.workflow import WorkflowOptions

_LEGACY = "没有登记源文件身份"
_REMOTE = "远程 Job 的 media.json 已失效"
_MISSING = "不是现存的文件"
_RESTORE_RACE = "源文件在补回期间被修改或移走"
_OLD_MEDIA_ERROR = "job has no valid media_info checkpoint; run the job again"
_LONG_SOURCE_SRT = (
    "1\n00:00:00,200 --> 00:00:01,500\n"
    "This subtitle line is deliberately written to be extremely long so that the display "
    "width check flags it for human review today\n"
)
# 只读断言：status / 谓词一旦探测源文件就失败（打桩点在调用点上）。
_PROBE_FORBIDDEN = (
    "xvt.pipeline.transcription.resume.probe_media",
    "xvt.pipeline.common.probe_media",
)


class _LegFixtures(_Fixtures):
    def _translated(self, *extra: str) -> Path:
        """导入译文的已完成端到端 Job（不调翻译提供方、不跑 ASR）。"""

        return self._run(
            "--translation-subtitles", str(self.translated), "--target-language", "zh-CN", *extra
        )

    def _remote(self, *extra: str) -> Path:
        """真实 ``run`` 一个远程 Job（只替掉网络），带用户字幕绕开 ASR。"""

        from test_silent_source_status import _URL, _RemoteNetwork

        self._outputs += 1
        output = self.root / f"remote{self._outputs}"
        with _RemoteNetwork(self.media):
            code, text = _cli(
                "run",
                _URL,
                "--subtitles",
                str(self.subtitles),
                "--language",
                "en",
                "--output",
                str(output),
                *extra,
            )
        self.assertEqual(code, 0, text)
        (job_file,) = _job_files(output)
        return job_file

    def _drop(self, job_file: Path, *kinds: str) -> None:
        job = load_job(job_file)
        for kind in kinds:
            path = valid_artifact_path(job, kind)
            assert path is not None, kind
            path.unlink()

    def _make_legacy(self, job_file: Path) -> None:
        """去掉身份：PR1 之前创建的旧 Job。"""

        job = load_job(job_file)
        del job.config[LOCAL_SOURCE_IDENTITY_KEY]
        save_job(job)

    def _move_source_away(self) -> Path:
        moved = self.root / "elsewhere.mp4"
        self.media.rename(moved)
        return moved

    def _blocker(self, job_file: Path) -> str | None:
        with xvt.recovery.readonly_checksum_scope():
            return transcription_repair_blocker(load_job(job_file))

    def _relinked_burned(self) -> tuple[Path, Path]:
        """烧录 Job，源媒体经 ``relink-source-media`` 搬到副本，原文件仍留在 ``job.input``。"""

        job_file = self._run_burned()
        copy = self.root / "moved.mp4"
        shutil.copy2(self.media, copy)
        code, text = _cli("relink-source-media", str(job_file), str(copy))
        self.assertEqual(code, 0, text)
        identity = load_job(job_file).config[LOCAL_SOURCE_IDENTITY_KEY]
        self.assertEqual(identity["path"], str(copy.resolve()))
        self.assertEqual(load_job(job_file).input, str(self.media.resolve()))
        return job_file, copy

    def _assert_rejected_everywhere(self, job_file: Path, expected: str) -> None:
        """``status`` 改判 manual_fix、不给命令；``continue`` 与 ``resume`` 以同一句原因退出码 2，
        Job 目录一个字节都不改。"""

        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix", plan.reason)
        self.assertIn(expected, plan.reason)
        self.assertEqual(plan.reason, self._blocker(job_file))
        for field in _CLEARED_FIELDS:
            self.assertFalse(getattr(plan, field), field)
        before = _job_snapshot(job_file)
        for command in ("continue", "resume"):
            with self.subTest(command=command):
                code, text = _cli(command, str(job_file))
                self.assertEqual(code, 2, text)
                self.assertIn(f"任务失败：{plan.reason}", text)
                self.assertEqual(_job_snapshot(job_file), before)


class PredicateTest(_LegFixtures):
    """方案测试 1：谓词表的每一行，以及只读。"""

    def test_media_info_valid_is_not_blocked(self) -> None:
        job_file = self._translated()
        self._drop(job_file, "source_srt")
        self.assertIsNone(self._blocker(job_file))

    def test_verifiable_local_job_can_restore(self) -> None:
        job_file = self._translated()
        self._drop(job_file, "media_info", "source_srt")
        self.assertIsNone(self._blocker(job_file))

    def test_legacy_job_is_blocked(self) -> None:
        job_file = self._translated()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info", "source_srt")
        self.assertIn(_LEGACY, self._blocker(job_file) or "")

    def test_remote_job_is_blocked(self) -> None:
        job_file = self._remote()
        self._drop(job_file, "media_info", "source_srt")
        self.assertIn(_REMOTE, self._blocker(job_file) or "")

    def test_missing_source_is_blocked_with_the_identity_path(self) -> None:
        job_file = self._translated()
        self._drop(job_file, "media_info", "source_srt")
        self._move_source_away()
        blocker = self._blocker(job_file) or ""
        self.assertIn(_MISSING, blocker)
        self.assertIn(str(self.media.resolve()), blocker)

    def test_relinked_job_reports_the_identity_path_not_job_input(self) -> None:
        job_file, copy = self._relinked_burned()
        self._drop(job_file, "media_info", "source_srt")
        copy.unlink()
        blocker = self._blocker(job_file) or ""
        self.assertIn(_MISSING, blocker)
        self.assertIn(str(copy.resolve()), blocker)
        self.assertNotIn(str(self.media.resolve()), blocker)

    def test_subtitle_only_job_is_never_blocked(self) -> None:
        output = self.root / "out-subtitle"
        code, text = _cli("run", str(self.subtitles), "--language", "en", "--output", str(output))
        self.assertEqual(code, 0, text)
        (job_file,) = _job_files(output)
        self.assertIsNone(valid_artifact_path(load_job(job_file), "media_info"))
        self._drop(job_file, "source_srt")
        self.assertIsNone(self._blocker(job_file))

    def test_invalid_source_cues_is_out_of_scope(self) -> None:
        job_file = self._translated()
        self._make_legacy(job_file)
        self._drop(job_file, "source_cues", "media_info")
        self.assertIsNone(self._blocker(job_file))

    def test_job_input_replaced_after_relink_hits_step_one(self) -> None:
        """第一轮 M5：``status`` 的源身份外层只看身份 path，看不到 ``job.input`` 被换。"""

        job_file, _copy = self._relinked_burned()
        self._drop(job_file, "source_srt")
        self._swap_longer()  # job.input 上换成内容不同的文件；身份 path（副本）不变
        self.assertIsNone(xvt.pipeline.common.local_source_media_check(load_job(job_file)).reason)
        blocker = self._blocker(job_file) or ""
        self.assertIn(_CHANGED, blocker)
        self.assertIn(str(self.media.resolve()), blocker)
        # 只能由 status 的分类杀掉「谓词去掉第 1 步」：continue 侧 resume_job 入口仍会拒绝。
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertEqual(plan.reason, blocker)
        code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 2, text)
        self.assertIn(blocker, text)

    def test_passed_source_check_is_used_as_is(self) -> None:
        job_file = self._translated()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info", "source_srt")
        job = load_job(job_file)
        with patch(
            "xvt.pipeline.common.transcription_source_media_check",
            side_effect=AssertionError("must reuse the caller's check"),
        ):
            self.assertEqual(
                transcription_repair_blocker(job, LocalSourceCheck("given reason")),
                "given reason",
            )
            self.assertIn(_LEGACY, transcription_repair_blocker(job, LocalSourceCheck(None)) or "")

    def test_predicate_and_status_are_read_only(self) -> None:
        for case in ("verifiable", "legacy", "missing"):
            with self.subTest(case=case):
                job_file = self._translated()
                if case == "legacy":
                    self._make_legacy(job_file)
                self._drop(job_file, "media_info", "source_srt")
                moved = self._move_source_away() if case == "missing" else None
                before = _job_snapshot(job_file)
                with ExitStack() as stack:
                    for target in _PROBE_FORBIDDEN:
                        stack.enter_context(
                            patch(target, side_effect=AssertionError("must not probe"))
                        )
                    self._blocker(job_file)
                    build_recovery_plan(job_file)
                    code, text = _cli("status", str(job_file))
                self.assertEqual(code, 0, text)
                self.assertEqual(_job_snapshot(job_file), before)
                if moved is not None:
                    moved.rename(self.media)


class ResumeRestoreTest(_LegFixtures):
    """方案测试 2：``resume`` 在 cues 有效分支补回 ``media.json``。"""

    def test_resume_restores_media_info_byte_identical(self) -> None:
        job_file = self._translated()
        media_json = valid_artifact_path(load_job(job_file), "media_info")
        assert media_json is not None
        original = media_json.read_bytes()
        self._drop(job_file, "media_info", "source_srt")

        events: list[Any] = []
        resume_job(job_file, event_sink=events.append)

        job = load_job(job_file)
        restored = valid_artifact_path(job, "media_info")
        assert restored is not None
        self.assertEqual(restored.read_bytes(), original)
        self.assertIsNotNone(valid_artifact_path(job, "source_srt"))
        self.assertIn(
            "media_info",
            [event.data.get("kind") for event in events if event.type == "artifact_created"],
        )
        self.assertEqual(build_recovery_plan(job_file).category, "complete")

    def test_legacy_resume_is_rejected_without_writing(self) -> None:
        job_file = self._translated()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info", "source_srt")
        before = _job_snapshot(job_file)
        code, text = _cli("resume", str(job_file))
        self.assertEqual(code, 2, text)
        blocker = self._blocker(job_file)
        assert blocker is not None
        self.assertIn(_LEGACY, blocker)
        self.assertIn(f"任务失败：{blocker}", text)
        self.assertEqual(blocker, build_recovery_plan(job_file).reason)
        self.assertEqual(_job_snapshot(job_file), before)

    def test_source_modified_during_restore_is_rejected(self) -> None:
        # 补回的唯一实现 restore_media_info 在 pipeline.common：打桩点放在它的调用点上。
        import xvt.pipeline.common as common

        job_file = self._translated()
        self._drop(job_file, "media_info", "source_srt")
        real_probe = common.probe_media

        def probe_then_touch(path: Path) -> Any:
            info = real_probe(path)
            _touch(self.media)  # 探测之后、登记之前被动过
            return info

        with patch("xvt.pipeline.common.probe_media", side_effect=probe_then_touch) as probe:
            code, text = _cli("resume", str(job_file))
        self.assertEqual(code, 2, text)
        self.assertIn(_RESTORE_RACE, text)
        probe.assert_called_once()
        self.assertEqual(Path(probe.call_args.args[0]).resolve(), self.media.resolve())
        self.assertIsNone(valid_artifact_path(load_job(job_file), "media_info"))

    def test_source_modified_before_probe_is_rejected(self) -> None:
        """第一次 ``stat`` 与身份比对：「源核验 → 探测」区间被夹住（第二轮 L3）。"""

        import xvt.pipeline.transcription.resume as resume

        job_file = self._translated()
        self._drop(job_file, "media_info", "source_srt")
        real_rebind = resume.rebind_local_source_identity

        def rebind_then_touch(*args: Any, **kwargs: Any) -> bool:
            result = real_rebind(*args, **kwargs)
            _touch(self.media)  # 源核验与重新绑定之后、探测之前被动过
            return result

        with (
            patch(
                "xvt.pipeline.transcription.resume.rebind_local_source_identity",
                side_effect=rebind_then_touch,
            ),
            patch(
                "xvt.pipeline.common.probe_media",
                side_effect=AssertionError("must not probe a modified source"),
            ),
        ):
            code, text = _cli("resume", str(job_file))
        self.assertEqual(code, 2, text)
        self.assertIn(_RESTORE_RACE, text)
        self.assertIsNone(valid_artifact_path(load_job(job_file), "media_info"))

    def test_invalid_cues_branch_keeps_the_old_error(self) -> None:
        """补回只在 cues 有效的分支：cues 失效、``media_info`` 失效时报错逐字不变。"""

        job_file = self._translated()
        self._drop(job_file, "source_cues", "media_info")
        # 两处探测都打桩：补回的唯一实现在 common；resume 自己在 cues 失效分支上还有一处探测，
        # 这条分支既不补回、也不该探测源。
        with ExitStack() as stack:
            for target in _PROBE_FORBIDDEN:
                stack.enter_context(
                    patch(
                        target,
                        side_effect=AssertionError("must not probe on the invalid-cues branch"),
                    )
                )
            code, text = _cli("resume", str(job_file))
        self.assertEqual(code, 2, text)
        self.assertIn(f"任务失败：{_OLD_MEDIA_ERROR}", text)
        self.assertIsNone(valid_artifact_path(load_job(job_file), "media_info"))

    def test_resume_reads_job_input_once_after_relink(self) -> None:
        """谓词复用入口那次核验（第二轮 M2）：``resume`` 对 ``job.input`` 只整读一次。"""

        job_file, _copy = self._relinked_burned()
        self._drop(job_file, "media_info", "source_srt")
        with _SourceHashCounter(self.media) as counter:
            code, text = _cli("resume", str(job_file))
        self.assertEqual(code, 0, text)
        self.assertEqual(counter.calls, 1)

    def test_continue_reads_job_input_twice_after_relink(self) -> None:
        """``continue``：入口第四道一次、``resume_job`` 入口一次；谓词不再重算第三次。

        方案写的是「只整读一次」，在方案的设计下做不到：入口第四道（在 ``continue_entry_check``
        的只读作用域里）与 ``resume_job`` 入口的源核验之间不共享记忆化（``resume_job`` 会写盘，
        不能放进只读作用域），各读一遍。这里钉住实际的两次，谓词自己重算时会变成三次。
        """

        job_file, _copy = self._relinked_burned()
        self._drop(job_file, "media_info", "source_srt")
        with _SourceHashCounter(self.media) as counter:
            code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 0, text)
        self.assertEqual(counter.calls, 2)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")


class ContinueGateTest(_LegFixtures):
    """方案测试 3：``continue_entry_check`` 的第四道。"""

    def test_verifiable_job_is_restored_and_completes(self) -> None:
        job_file = self._translated()
        self._drop(job_file, "media_info", "source_srt")
        code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 0, text)
        job = load_job(job_file)
        self.assertIsNotNone(valid_artifact_path(job, "media_info"))
        self.assertIsNotNone(valid_artifact_path(job, "source_srt"))
        self.assertEqual(build_recovery_plan(job_file).category, "complete")

    def test_legacy_job_is_rejected_everywhere(self) -> None:
        job_file = self._translated()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info", "source_srt")
        self._assert_rejected_everywhere(job_file, _LEGACY)

    def test_missing_source_is_rejected_everywhere(self) -> None:
        job_file = self._translated()
        self._drop(job_file, "media_info", "source_srt")
        self._move_source_away()
        self._assert_rejected_everywhere(job_file, _MISSING)

    def test_remote_job_is_rejected_everywhere(self) -> None:
        job_file = self._remote(
            "--translation-subtitles", str(self.translated), "--target-language", "zh-CN"
        )
        self._drop(job_file, "media_info", "source_srt")
        self._assert_rejected_everywhere(job_file, _REMOTE)

    def _needs_review_job(self) -> Path:
        self.subtitles.write_text(_LONG_SOURCE_SRT, encoding="utf-8")
        job_file = self._run()
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn("--acknowledge-subtitle-review", plan.primary_command or "")
        self.assertIsNone(valid_artifact_path(load_job(job_file), "source_srt"))
        return job_file

    def test_acknowledge_is_rejected_before_the_record_is_written(self) -> None:
        """第一轮 M2 / 第二轮 M1：确认记录写在 ``continue_workflow`` 之前，靠入口预判挡住。"""

        job_file = self._needs_review_job()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info")
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn(_LEGACY, plan.reason)
        self.assertIsNone(plan.primary_command)

        before = _job_snapshot(job_file)
        code, text = _cli("continue", str(job_file), "--acknowledge-subtitle-review")
        self.assertEqual(code, 2, text)
        self.assertIn(plan.reason, text)
        self.assertEqual(_job_snapshot(job_file), before)
        self.assertNotIn("subtitle_review_acknowledgment", load_job(job_file).config)

    def test_acknowledge_on_a_verifiable_job_restores_and_proceeds(self) -> None:
        """对照：能核验时 ``status`` 保持确认引导，照做成功并补回 ``media.json``。"""

        job_file = self._needs_review_job()
        self._drop(job_file, "media_info")
        plan = build_recovery_plan(job_file)
        self.assertIn("--acknowledge-subtitle-review", plan.primary_command or "")
        code, text = _cli("continue", str(job_file), "--acknowledge-subtitle-review")
        self.assertEqual(code, 0, text)
        job = load_job(job_file)
        self.assertIn("subtitle_review_acknowledgment", job.config)
        self.assertIsNotNone(valid_artifact_path(job, "media_info"))
        self.assertIsNotNone(valid_artifact_path(job, "source_srt"))


class StatusWrapperTest(_LegFixtures):
    """方案测试 4、5：``status`` 的转写腿外层包装与同口径。"""

    def test_lost_source_srt_is_retryable_continue(self) -> None:
        job_file = self._translated()
        self._drop(job_file, "source_srt")
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "retryable")
        self.assertEqual(plan.primary_command, f"xvt continue {job_file.resolve()}")
        self.assertIn("源字幕 SRT", plan.reason)
        code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 0, text)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")

    def test_lost_source_srt_and_media_info_with_identity_is_retryable(self) -> None:
        job_file = self._translated()
        self._drop(job_file, "media_info", "source_srt")
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "retryable")
        self.assertEqual(plan.primary_command, f"xvt continue {job_file.resolve()}")

    def test_atomic_job_recommends_resume(self) -> None:
        job_file = self._run()
        job = load_job(job_file)
        del job.config["workflow"]
        save_job(job)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")
        self._drop(job_file, "source_srt")
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "retryable")
        self.assertEqual(plan.primary_command, f"xvt resume {job_file.resolve()}")
        code, text = _cli("resume", str(job_file))
        self.assertEqual(code, 0, text)
        self.assertEqual(build_recovery_plan(job_file).category, "complete")

    def test_awaiting_agent_job(self) -> None:
        """②′：Agent 等待态丢了 ``media.json`` 与源 SRT。"""

        for verifiable in (True, False):
            with self.subTest(verifiable=verifiable):
                job_file = self._run("--target-language", "zh-CN", "--provider", "agent")
                waiting = build_recovery_plan(job_file)
                self.assertEqual(waiting.category, "awaiting_input")
                self.assertEqual(waiting.primary_command, f"xvt continue {job_file.resolve()}")
                if not verifiable:
                    self._make_legacy(job_file)
                self._drop(job_file, "media_info", "source_srt")
                plan = build_recovery_plan(job_file)
                if verifiable:
                    self.assertEqual(plan.category, "awaiting_input")
                    self.assertEqual(plan.primary_command, waiting.primary_command)
                    code, text = _cli("continue", str(job_file))
                    self.assertEqual(code, 0, text)
                    self.assertEqual(build_recovery_plan(job_file).category, "awaiting_input")
                    job = load_job(job_file)
                    self.assertIsNotNone(valid_artifact_path(job, "media_info"))
                    self.assertIsNotNone(valid_artifact_path(job, "source_srt"))
                else:
                    self.assertEqual(plan.current_stage, waiting.current_stage)
                    self._assert_rejected_everywhere(job_file, _LEGACY)

    def test_lost_source_selection_keeps_complete(self) -> None:
        """第一轮 H3：交付物都在、只丢源选择记录时保持 complete，即使补不回 ``media.json``。"""

        job_file = self._translated()
        self._drop(job_file, "source_selection")
        self.assertEqual(build_recovery_plan(job_file).category, "complete")

        job_file = self._translated()
        self._drop(job_file, "source_selection", "media_info")
        moved = self._move_source_away()
        self.assertIsNotNone(self._blocker(job_file))
        self.assertEqual(build_recovery_plan(job_file).category, "complete")
        moved.rename(self.media)

    def test_e16_base_is_kept(self) -> None:
        """E16 命中时本包装原样返回：``continue`` 先报 E16，``status`` 不换上 media.json 的原因。

        base 推荐的 ``continue`` 在 E16 下必然失败，由最外层的 E16 包装整体改判为 E16 的
        manual_fix（``docs/E16_STATUS_LEFTOVERS_PLAN.md`` 第 1 节）；本包装让路的意图不变。
        """

        job_file = self._remote("--target-language", "zh-CN", "--provider", "agent")
        job = load_job(job_file)
        job.stages[StageName.RENDER].status = StageStatus.FAILED
        job.stages[StageName.RENDER].error = f"{SOURCE_AUDIO_MISSING_MARKER} 测试用的 E16 诊断"
        save_job(job)
        self._drop(job_file, "media_info", "source_srt")
        self.assertIn(_REMOTE, self._blocker(job_file) or "")

        # base 推荐 continue（等待态）：规则 2 若不让 E16 优先，就会换成 media.json 的原因。
        with xvt.recovery.readonly_checksum_scope():
            job = load_job(job_file)
            base = xvt.recovery._build_recovery_plan(job)
            self.assertEqual(xvt.recovery._with_transcription_leg_check(job, base), base)
        self.assertEqual(base.primary_command, f"xvt continue {job_file.resolve()}")
        # 整体结果：最外层的 E16 包装改判为 E16 的 manual_fix，保留 advance_steps。
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn("没有音轨", plan.reason)
        self.assertNotIn(_REMOTE, plan.reason)
        self.assertIsNone(plan.primary_command)
        self.assertEqual(plan.prerequisite_commands, ())
        self.assertEqual(plan.alternative_commands, ())
        self.assertEqual(plan.advance_steps, base.advance_steps)
        code, text = _cli("continue", str(job_file))
        self.assertEqual(code, 3, text)
        self.assertNotIn(_REMOTE, text.split("恢复建议")[0])

        # base 本身就是 E16 的 manual_fix（批次 manifest 失效，计划落到 translate）：保持。
        self._drop(job_file, "translation_batches")
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertNotIn(_REMOTE, plan.reason)
        self.assertIn("没有音轨", plan.reason)

    def test_rebuild_source_base_is_not_touched(self) -> None:
        """base 推荐的是真出口（``rebuild-source``）时不碰：远程、源 QA 报 error、media 失效。"""

        job_file = self._remote(
            "--translation-subtitles", str(self.translated), "--target-language", "zh-CN"
        )
        job = load_job(job_file)
        report = job_file.parent / "artifacts" / "qa-source-error.json"
        report.write_text('{"status":"failed","issues":[{"severity":"error"}]}', encoding="utf-8")
        job.artifacts = [item for item in job.artifacts if item.kind != "subtitle_qa"]
        job.artifacts.append(Artifact("subtitle_qa", str(report), file_checksum(report)))
        job.stages[StageName.SUBTITLE_QA].status = StageStatus.FAILED
        save_job(job)
        self._drop(job_file, "media_info", "source_srt")
        self.assertIn(_REMOTE, self._blocker(job_file) or "")

        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn("xvt rebuild-source", plan.primary_command or "")
        self.assertNotIn(_REMOTE, plan.reason)

    def test_apply_continue_base_is_rewritten(self) -> None:
        """第二轮 M1：``apply … --continue`` 会进 ``continue_workflow``，按动词算进规则 2。"""

        job_file = self._translated()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info", "source_srt")
        resolved = job_file.resolve()
        for command, rewritten in (
            (f"xvt apply {resolved} /tmp/translation-review.json --continue", True),
            (f"xvt continue {resolved} --acknowledge-translation-review", True),
            (f"xvt resume {resolved}", True),
            (f"xvt apply {resolved} /tmp/translation-review.json", False),
            (f"xvt drop-source-revisions {resolved}", False),
            (f"xvt relink-burned-output {resolved} EXISTING_VIDEO", False),
            (None, False),
        ):
            with self.subTest(command=command):
                base = RecoveryPlan(
                    category="awaiting_input",
                    reason="base",
                    job_file=str(resolved),
                    current_stage=None,
                    completed_stages=(),
                    reusable_artifacts=(),
                    primary_command=command,
                    alternative_commands=("xvt verify x",),
                    input_paths=("/tmp/translation-review.json",),
                )
                with patch("xvt.recovery._build_recovery_plan", return_value=base):
                    plan = build_recovery_plan(job_file)
                if rewritten:
                    self.assertEqual(plan.category, "manual_fix")
                    self.assertIn(_LEGACY, plan.reason)
                    for field in _CLEARED_FIELDS:
                        self.assertFalse(getattr(plan, field), field)
                else:
                    self.assertEqual(plan, base)

    def test_source_swap_on_top_of_lost_srt_stays_pr1_manual_fix(self) -> None:
        job_file = self._translated()
        self._drop(job_file, "source_srt")
        self._swap_longer()
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn(_CHANGED, plan.reason)


class RealSecondaryCommandStateTest(_LegFixtures):
    """审查 L4 / L5：真实等待态下 base 推荐的命令形态与规则 2 的耦合。

    语义校对等待态由真实 CLI 跑出：本地媒体 + 用户字幕 + polished + Agent 模式，依次回填
    整轮翻译与语义校对响应，零网络零 API（翻译提供方的环境变量清空，整条链路钉在 Agent）。
    """

    _ISSUE = {
        "category": "meaning_error",
        "cue_ids": [1],
        "severity": "review",
        "message": "wrong meaning",
        "suggested_items": [{"id": 1, "text": "您好。"}],
    }

    def setUp(self) -> None:
        super().setUp()
        patcher = patch.dict(
            "os.environ",
            {
                "XVT_TRANSLATION_BASE_URL": "",
                "XVT_TRANSLATION_MODEL": "",
                "XVT_TRANSLATION_API_KEY": "",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _manifest(self, job_file: Path, kind: str) -> dict[str, Any]:
        path = valid_artifact_path(load_job(job_file), kind)
        assert path is not None, kind
        return json.loads(path.read_text(encoding="utf-8"))

    def _apply(self, job_file: Path, name: str, payload: dict[str, Any]) -> None:
        response = self.root / name
        response.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        code, text = _cli("apply", str(job_file), str(response), "--continue")
        self.assertEqual(code, 0, text)

    def _semantic_wait_job(self, issue: dict[str, Any], *, repaired: bool) -> Path:
        job_file = self._run(
            "--target-language",
            "zh-CN",
            "--translation-quality",
            "polished",
            "--provider",
            "agent",
        )
        batches = self._manifest(job_file, "translation_batches")
        self._apply(
            job_file,
            "translation.json",
            {
                "items": [
                    {"id": item["id"], "text": f"译文第{item['id']}句。"}
                    for batch in batches["batches"]
                    for item in batch["items"]
                ],
                **{key: batches[key] for key in ("job_id", "task", "task_version", "fingerprint")},
            },
        )
        review = self._manifest(job_file, "translation_semantic_qa")
        batch_id = review["batches"][0]["id"]
        payload: dict[str, Any] = {
            "fingerprint": review["fingerprint"],
            "initial_results": [{"batch": batch_id, "issues": [issue]}],
        }
        if repaired:
            # 修过一轮仍有 review 问题：语义校对停在等待人工译文修订上。
            payload["repair_results"] = [{"batch": 1, "items": [{"id": 1, "text": "您好，"}]}]
            payload["final_results"] = [
                {"batch": batch_id, "issues": [dict(issue, message="still wrong")]}
            ]
        self._apply(job_file, "semantic.json", payload)
        return job_file

    def test_real_semantic_review_wait_recommending_apply_continue_is_rewritten(self) -> None:
        """L4：真实 base 推荐 ``xvt apply JOB FILE --continue``，补不回时改判 manual_fix。"""

        job_file = self._semantic_wait_job(self._ISSUE, repaired=True)
        waiting = build_recovery_plan(job_file)
        self.assertEqual(waiting.category, "awaiting_input")
        self.assertEqual(waiting.advance_steps, ("await_translation_review",))
        argv = shlex.split(waiting.primary_command or "")
        self.assertEqual(argv[:3], ["xvt", "apply", str(job_file.resolve())])
        self.assertEqual(argv[-1], "--continue")

        # 对照：能核验时导航不变（谓词为 None，规则 2 不改判）。
        self._drop(job_file, "source_srt")
        unchanged = build_recovery_plan(job_file)
        for field in ("category", "reason", "primary_command", "alternative_commands"):
            self.assertEqual(getattr(unchanged, field), getattr(waiting, field), field)

        self._make_legacy(job_file)
        self._drop(job_file, "media_info")
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, "manual_fix")
        self.assertIn(_LEGACY, plan.reason)
        for field in _CLEARED_FIELDS:
            self.assertFalse(getattr(plan, field), field)

        # 原来的备选 `continue --acknowledge-translation-review` 在写确认记录之前被拒。
        before = _job_snapshot(job_file)
        code, text = _cli("continue", str(job_file), "--acknowledge-translation-review")
        self.assertEqual(code, 2, text)
        self.assertIn(plan.reason, text)
        self.assertEqual(_job_snapshot(job_file), before)

    def test_source_suspect_alternatives_that_enter_the_repair_are_dropped(self) -> None:
        """L5：主出口 ``apply-source-review-fixes`` 不改判，备选里的 ``apply … --continue`` 与
        ``continue --acknowledge-translation-review`` 必然被第四道拒绝，滤掉。"""

        issue = dict(self._ISSUE, category="source_suspect", suggested_items=[])
        job_file = self._semantic_wait_job(issue, repaired=False)
        self._drop(job_file, "source_srt")
        waiting = build_recovery_plan(job_file)
        self.assertIn("apply-source-review-fixes", waiting.primary_command or "")
        self.assertTrue(any("--continue" in item for item in waiting.alternative_commands))
        self.assertTrue(
            any("--acknowledge-translation-review" in item for item in waiting.alternative_commands)
        )

        self._make_legacy(job_file)
        self._drop(job_file, "media_info")
        with xvt.recovery.readonly_checksum_scope():
            base = xvt.recovery._build_recovery_plan(load_job(job_file))
        self.assertEqual(base.alternative_commands, waiting.alternative_commands)
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, base.category)
        self.assertEqual(plan.reason, base.reason)
        self.assertEqual(plan.primary_command, base.primary_command)
        self.assertEqual(plan.input_paths, base.input_paths)
        self.assertEqual(plan.alternative_commands, ())
        for command in (*plan.prerequisite_commands, *plan.alternative_commands):
            argv = shlex.split(command)
            self.assertNotIn(argv[1], {"continue", "resume"})
            self.assertNotIn("--continue", argv)

    def test_relink_alternative_continue_is_dropped(self) -> None:
        """L5：成品可重新关联时主出口 ``relink-burned-output``，备选 ``continue`` 必败，滤掉。"""

        job_file = self._run_burned()
        burned = valid_artifact_path(load_job(job_file), "burned_video")
        assert burned is not None
        burned.rename(self.root / "moved-burned.mp4")
        waiting = build_recovery_plan(job_file)
        self.assertIn("relink-burned-output", waiting.primary_command or "")
        self.assertEqual(waiting.alternative_commands, (f"xvt continue {job_file.resolve()}",))

        self._make_legacy(job_file)
        self._drop(job_file, "media_info", "source_srt")
        plan = build_recovery_plan(job_file)
        self.assertEqual(plan.category, waiting.category)
        self.assertEqual(plan.primary_command, waiting.primary_command)
        self.assertEqual(plan.advance_steps, waiting.advance_steps)
        self.assertEqual(plan.alternative_commands, ())

        # 对照：能核验时备选 continue 保留。
        job_file = self._run_burned()
        burned = valid_artifact_path(load_job(job_file), "burned_video")
        assert burned is not None
        burned.rename(self.root / "moved-burned-2.mp4")
        self._drop(job_file, "media_info", "source_srt")
        self.assertEqual(
            build_recovery_plan(job_file).alternative_commands,
            (f"xvt continue {job_file.resolve()}",),
        )


class BatchTest(_LegFixtures):
    """方案测试 7：批处理条目终态。"""

    _TRANSCRIPT = Transcript("en", "mlx", (Word("Hello.", 200, 1500, 0.9),))

    def _batch(self) -> tuple[Path, Path]:
        self._outputs += 1
        inputs = self.root / f"inputs{self._outputs}"
        inputs.mkdir()
        shutil.copy2(self.media, inputs / "clip.mp4")
        output = self.root / f"batch-out{self._outputs}"
        with patch(
            "xvt.pipeline.transcription.local.transcribe_audio", return_value=self._TRANSCRIPT
        ):
            result = run_batch(inputs, WorkflowOptions(input="", output=output, language="en"))
        item = self._item(result.batch_file)
        self.assertEqual(item["status"], "completed")
        return result.batch_file, Path(item["job_file"])

    def _item(self, batch_file: Path) -> dict[str, Any]:
        (item,) = json.loads(batch_file.read_text(encoding="utf-8"))["items"]
        return item

    def test_lost_source_srt_item_is_repaired(self) -> None:
        batch_file, job_file = self._batch()
        self._drop(job_file, "source_srt")
        with patch(
            "xvt.pipeline.transcription.local.transcribe_audio",
            side_effect=AssertionError("ASR must not run"),
        ):
            continue_batch(batch_file)
        item = self._item(batch_file)
        self.assertEqual(item["status"], "completed")
        self.assertIsNone(item["verification"])
        self.assertIsNotNone(valid_artifact_path(load_job(job_file), "source_srt"))

    def test_unverifiable_item_fails_with_a_consistent_plan(self) -> None:
        batch_file, job_file = self._batch()
        self._make_legacy(job_file)
        self._drop(job_file, "media_info", "source_srt")
        with patch("xvt.batch.continue_workflow", side_effect=AssertionError("must not continue")):
            continue_batch(batch_file)
        item = self._item(batch_file)
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["recovery_plan"]["category"], "manual_fix")
        self.assertIn(_LEGACY, item["recovery_plan"]["reason"])
        self.assertIsNone(item["recovery_plan"]["primary_command"])

    def test_lost_source_selection_item_stays_completed_degraded(self) -> None:
        batch_file, job_file = self._batch()
        self._drop(job_file, "source_selection")
        with patch("xvt.batch.continue_workflow", side_effect=AssertionError("must reuse")):
            continue_batch(batch_file)
        item = self._item(batch_file)
        self.assertEqual(item["status"], "completed")
        self.assertEqual(item["verification"]["status"], "degraded")
        self.assertEqual(item["verification"]["invalid_artifacts"], ["source_selection"])
