import argparse
import json
import os
import re
import shlex
import signal
import sys
import textwrap
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from time import monotonic
from typing import TextIO

from xvt import __version__
from xvt.batch import BatchResult, continue_batch, run_batch
from xvt.cancellation import received_signal, signal_scope
from xvt.config import (
    DEFAULT_API_KEY_ENV,
    DEFAULT_BATCH_SIZE,
    DEFAULT_ENGINE,
    DEFAULT_MAX_RETRIES,
    DEFAULT_MIN_ALIGNMENT_CONFIDENCE,
    DEFAULT_PROVIDER,
    DEFAULT_SEGMENTATION_PRESET,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_TRANSLATION_STYLE,
    MAX_RESOLUTION_MAX,
    MAX_RESOLUTION_MIN,
)
from xvt.doctor import run_doctor
from xvt.errors import ExitCode, UserInputError, XvtError
from xvt.events import Event, EventSink, EventType, create_event, error_event_fields
from xvt.job_store import get_job_file, load_job
from xvt.locking import hold_batch_lock, hold_job_lock, lock_scope
from xvt.models import Job, StageName, StageStatus
from xvt.pipeline import (
    REVISION_FINGERPRINT_LENGTH,
    SOURCE_REVIEW_STEM_PREFIX,
    TRANSLATION_REVIEW_STEM_PREFIX,
    LocalSourceCheck,
    SourceRevisionResult,
    TranslationRunResult,
    acknowledge_subtitle_review,
    acknowledge_translation_review,
    apply_agent_semantic_review,
    apply_agent_translation,
    apply_agent_translation_polish,
    apply_cue_retranslation,
    apply_source_review_fixes,
    apply_subtitle_translation,
    apply_translation_review_fixes,
    build_translation_context,
    burn_translated_job,
    complete_acknowledged_semantic_review,
    cue_retranslation_waiting,
    drop_imported_translation,
    drop_source_revisions,
    inspect_input,
    interrupt_running_stage,
    local_source_media_check,
    pending_translation_import_blocker,
    preflight_source_review_fixes,
    preflight_translation_review_fixes,
    prepare_agent_translation,
    prepare_source_review,
    preview_translated_job,
    rebind_local_source_identity,
    rebuild_source,
    registered_local_source_identity,
    resegment_translation,
    resume_job,
    retranslate_cues,
    run_atomic_translation_polish,
    run_translation,
    run_translation_polish,
    run_translation_semantic_review,
    semantic_review_issue_summaries,
    semantic_review_waiting,
)
from xvt.process import CommandCancelled, CommandError
from xvt.recovery import (
    RecoveryPlan,
    build_recovery_plan,
    subtitle_qa_failure_guidance,
    valid_artifact_path,
    verify_job,
)
from xvt.segment import SEGMENTATION_PRESETS
from xvt.translate import translation_policy_from_dict
from xvt.workflow import (
    WorkflowOptions,
    continue_entry_check,
    continue_workflow,
    plan_advance_steps,
    relink_burned_output,
    relink_source_media,
    run_workflow,
    set_max_resolution,
)
from xvt.workflow_config import (
    WorkflowConfig,
    get_workflow_config,
    resolve_target_language,
    resolve_translation_quality,
)

_CLI_EPILOG = """\
recommended path:
  xvt run INPUT --output DIR [--target-language LANG]
    [--translation-quality standard|polished] [--burn]
  xvt status JOB.json
  xvt continue JOB.json

when status says awaiting Agent input:
  xvt apply JOB.json RESPONSE --continue  # auto-route, apply, and keep going
  # explicit alternatives: apply-translation / apply-polish-translation /
  # apply-semantic-review / apply-translation-review-fixes / apply-source-review-fixes

batch:
  xvt batch DIR --output DIR [--target-language LANG] [--translation-quality standard|polished]
  xvt batch-continue BATCH.json

Core commands: run, status, continue, batch, batch-continue, doctor, verify.
Commands marked [advanced] are atomic repair tools; prefer status → continue
for end-to-end jobs (resume ≠ continue).
"""


_ARG_HELP: dict[str, str] = {
    "input": "Local media file or a remote URL (YouTube and other yt-dlp sites)",
    "input_directory": "Directory whose media and subtitle files become one job each",
    "job_file": "Path to the job.json of an existing job",
    "batch_file": "Path to the batch.json written by `xvt batch`",
    "response_file": "Path to the response or revision file to apply",
    "subtitle_file": "Path to the existing translated subtitle file to import",
    "existing_video": "Path to the burned video to re-link to this job",
    "new_media": "New path of the source media after it was moved",
    "max_resolution": (
        "New cap on the short side of the burned video: an even integer between 144 and "
        "4320, or `none` to remove the cap"
    ),
    "--output": (
        "Output directory or output file; the exact meaning depends on the command. `run` "
        "and `batch` require it as the job output directory, `doctor` checks it for "
        "writability and free space, `preview` and `burn` take a media output path"
    ),
    "--json": "Print a single machine-readable JSON document instead of human-readable text",
    "--events-jsonl": (
        "Print only v1 JSONL events on stdout; human-readable progress is kept off stdout so "
        "the stream stays machine-readable"
    ),
    "--fail-on-waiting": (
        "Exit with code 10 when the command stops at awaiting_input (default: 0; not a failure)"
    ),
    "--recursive": "Also scan sub-directories; by default only the top level is scanned",
    "--engine": (
        "ASR engine; when the chosen backend is not installed XVT falls back to the other "
        "one, emits a transcription_fallback event and records the engine it actually used "
        "in the job config"
    ),
    "--language": (
        "Source language code such as `en`. ASR auto-detects it when omitted; imported "
        "subtitles should usually set it explicitly, otherwise it is stored as `auto`"
    ),
    "--source-language": "Source language code of the subtitles being imported, such as `en`",
    "--subtitles": (
        "Use this subtitle file as the source timeline; its cue IDs and timings are kept and "
        "ASR is skipped"
    ),
    "--source-strategy": (
        "How the source timeline is chosen: `auto` picks between a platform candidate and "
        "ASR, `subtitles` forces the candidate, `asr` forces speech recognition. Note that "
        "`subtitles` does NOT imply --youtube-subtitles; pass both for platform subtitles"
    ),
    "--align-subtitles": (
        "Additionally run ASR over the explicit --subtitles file and correct overall offset "
        "or drift. Requires --subtitles and cannot be combined with --source-strategy asr; "
        "error-level QA issues after alignment fail instead of silently falling back"
    ),
    "--min-alignment-confidence": "Minimum confidence an alignment result must reach",
    "--allow-low-confidence-alignment": (
        "Accept an alignment below the confidence threshold. This only waives the confidence "
        "bar, not error-level QA issues, and the result still has to pass subtitle QA"
    ),
    "--segmentation-preset": (
        "Cue segmentation preset for ASR output; it never changes the timeline of imported "
        "subtitles"
    ),
    "--strategy": "How to rebuild the source timeline; `asr` re-runs speech recognition",
    "--youtube-subtitles": (
        "Request platform subtitle candidates for a YouTube input. Without it XVT does not "
        "fetch them at all and the source selection records "
        "platform_subtitles_not_requested. Must be combined with --subtitle-language"
    ),
    "--subtitle-language": (
        "Platform subtitle language to download, such as `en`; used to pick among several "
        "languages or variants. Required together with --youtube-subtitles"
    ),
    "--allow-auto-subtitles": (
        "Allow downloading YouTube auto-generated subtitles as a candidate when no manual "
        "subtitles are available. Requires --youtube-subtitles"
    ),
    "--cookies-from-browser": (
        "Let yt-dlp read login cookies from this browser, such as `chrome`; only the browser "
        "name is recorded, never the cookie contents"
    ),
    "--proxy": (
        "Proxy for remote inspection and downloads; credentials are redacted in events and "
        "error messages"
    ),
    "--target-language": "Target language code such as `zh-CN`",
    "--translation-subtitles": (
        "Import an existing translated subtitle file instead of calling a translation "
        "provider, mapping it onto the source cue timeline. Cannot be combined with "
        "--glossary"
    ),
    "--translation-quality": (
        "Translation quality chain; `polished` adds a polish pass, semantic review and at "
        "most one targeted repair"
    ),
    "--provider": (
        "Translation provider: `auto` calls the compatible API when base URL, model and API "
        "key are all available and otherwise prepares Agent batches"
    ),
    "--base-url": (
        "Root address of the OpenAI-compatible API; XVT posts to "
        "<base-url>/chat/completions. Read from XVT_TRANSLATION_BASE_URL when omitted. A URL "
        "carrying credentials or a query string is rejected; put the key in the API key "
        "environment variable instead"
    ),
    "--model": (
        "Translation model name; read from XVT_TRANSLATION_MODEL when omitted. End-to-end "
        "jobs store the effective value after the first successful batch"
    ),
    "--api-key-env": (
        "Name of the environment variable holding the API key; the value is the variable "
        "name, never the key itself. The key is never written to disk"
    ),
    "--batch-size": (
        "Maximum number of cues per translation request; semantic groups are never split "
        "across batches"
    ),
    "--max-retries": (
        "Extra retries after a translation transport failure, on top of the first attempt. "
        "Structurally invalid responses have their own separate correction budget"
    ),
    "--timeout-seconds": "Timeout for a single translation API request",
    "--glossary": (
        "JSON glossary file; terms that appear in a source cue are sent with the request and "
        "checked by deterministic QA. Cannot be combined with --translation-subtitles, since "
        "the check assumes XVT produced the translation from this glossary"
    ),
    "--translation-style": "Translation style",
    "--export-glossary": (
        "Write a reviewable glossary skeleton (high-confidence single-word candidates only)"
    ),
    "--acknowledge-subtitle-review": (
        "Acknowledge the current needs_review subtitle QA report and continue; it cannot "
        "waive deterministic QA failures"
    ),
    "--acknowledge-translation-review": (
        "Acknowledge the current semantic translation review and continue; it cannot waive "
        "deterministic subtitle QA"
    ),
    "--check": "Read-only preflight for human translation review JSON/SRT",
    "--continue": "Apply the response and continue the same end-to-end workflow in one command",
    # 这条是可重复版（prepare-source-review / retranslate-cues / apply-cue-retranslation）。
    # preview 的 --cue 是单值版、文案另写，见那处注释。
    "--cue": "Cue ID to act on; repeat the flag to pass several",
    "--burn": (
        "Also render the bilingual ASS, burn the video and run media QA as part of the "
        "end-to-end workflow"
    ),
    "--burn-media": "Video to burn onto for a local audio-only job",
    "--burn-output": (
        "Final burned file for `run`; it must be a safe absolute output path and may not "
        "overwrite the source media, the job file or a registered artifact"
    ),
    "--media": "Video media to use for `preview` or the atomic `burn`",
    "--software": (
        "Force software encoding (hardware encoding otherwise falls back to software only "
        "on an explicit encoder failure)"
    ),
    "--target-font": "Font for the target-language subtitle line",
    "--source-font": "Font for the source-language subtitle line",
    "--max-resolution": (
        "Cap the short side of the output video at N pixels (even integer, 144-4320); "
        "only shrinks, never upscales, and limits the output only, not the downloaded media"
    ),
    "--start": "Preview start position in seconds; mutually exclusive with --cue",
    "--duration": "Preview duration in seconds",
}

# 「省略时回退 Job 固化值」按**命令**成立与否不同：带硬默认值的注册点省略时拿到的是那个
# 默认值，永远走不到回退分支。这句话此前写在 `_ARG_HELP` 的共享文案里，于是 28 个注册点
# 里有 18 个在说谎——`run` / `batch` 的 6 个翻译参数全错（它们创建新 Job，连「已存设置」
# 都不存在），`translate` / `retranslate-cues` 的 `--provider` / `--max-retries` /
# `--timeout-seconds` 也带着硬默认。所以它不进共享文案，由各注册点按自己有没有 default
# 显式拼上。`tests/test_cli_command_tables.py` 两头各钉一道：带了这句的不得有 default，
# 而同名参数的**基础**文案仍必须完全一致（受控后缀是唯一允许的差异，不是自由发挥的口子）。
_JOB_FALLBACK_SENTENCE = "Falls back to the job's stored setting when omitted"

# `--cue` 的顺序语义三处各不相同，一条共享文案说不准，所以也在注册点分别写明：
# `retranslate-cues` 按传入顺序分配批次编号并把它压进 manifest fingerprint；
# `apply-cue-retranslation` 要照那个顺序重算 manifest 再逐字节比对；
# `prepare-source-review` 两头都走 `sorted(cue_ids)`，顺序根本不影响结果。
_CUE_HELP_BUILDS_MANIFEST = (
    _ARG_HELP["--cue"] + ". Order matters: batch numbers follow the order you pass them and "
    "go into the manifest fingerprint"
)
_CUE_HELP_MUST_MATCH_MANIFEST = (
    _ARG_HELP["--cue"] + ". Order must match the one used for `xvt retranslate-cues`: the "
    "manifest is recomputed from it and compared byte for byte, so a different order is "
    "rejected as a manifest mismatch"
)


_MAX_RESOLUTION_RANGE = (MAX_RESOLUTION_MIN, MAX_RESOLUTION_MAX)


def _max_resolution_type(value: str) -> int:
    """`--max-resolution` 的取值：144 到 4320 之间的偶数（短边恰好等于 N，舍入不突破上限）。"""

    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer value: {value!r}") from None
    low, high = _MAX_RESOLUTION_RANGE
    if not low <= number <= high or number % 2:
        raise argparse.ArgumentTypeError(
            f"must be an even integer between {low} and {high}, got {number}"
        )
    return number


def _max_resolution_or_none_type(value: str) -> int | None:
    """`set-max-resolution` 的取值：与 `--max-resolution` 同一范围的偶数，或 `none`（清除）。"""

    if value.strip().lower() == "none":
        return None
    return _max_resolution_type(value)


def _help_with_job_fallback(key: str) -> str:
    """给省略时**真的**会回退 Job 固化值的注册点拼上那句说明。"""

    return f"{_ARG_HELP[key]}. {_JOB_FALLBACK_SENTENCE}"


# 「放回备份要在放弃之前」只能写在执行之前看得到的地方：放弃之后再说已经晚了。两种
# 记录的后果不同，分开写。
_DROP_SOURCE_REVISIONS_DESCRIPTION = "\n\n".join(
    textwrap.fill(paragraph, width=78, subsequent_indent=indent)
    for paragraph, indent in (
        (
            "Use when continue/resume refuses because the registered source cues are "
            "missing or invalid while they are the result of a source review revision or "
            "a resegmentation. This only unregisters source_review_revision and "
            "translation_resegmentation (files are kept); regenerating the source cues "
            "afterwards reverts those revisions and invalidates translations and every "
            "downstream artifact.",
            "",
        ),
        ("Restore a backup BEFORE running this if you have one; that loses nothing.", ""),
        (
            "  - source review revision: putting the revised source cue file back after "
            "dropping re-registers the source selection as asr/subtitles by provenance, so "
            "the revised text is recorded as non-human.",
            "    ",
        ),
        (
            "  - resegmentation: the source selection is already asr and still matches, so "
            "putting the file back after dropping only loses the resegmentation report "
            "record.",
            "    ",
        ),
        (
            "Regeneration afterwards (continue for workflow jobs, resume for atomic jobs) "
            "fails when its inputs (the job's subtitle copy, media.json, a transcription "
            "checkpoint or the original media) are incomplete; then only a backup can "
            "recover the source cues.",
            "",
        ),
    )
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xvt",
        description=(
            "Local-first video transcription and subtitle translation. "
            "Default path: run → status → continue."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_CLI_EPILOG,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    inspect_parser = subparsers.add_parser(
        "inspect",
        help="[advanced] Inspect local media or a remote URL",
    )
    inspect_parser.add_argument("input", help=_ARG_HELP["input"])
    inspect_parser.add_argument("--json", action="store_true", help=_ARG_HELP["--json"])

    doctor_parser = subparsers.add_parser("doctor", help="Check runtime dependencies")
    doctor_parser.add_argument("--output", help=_ARG_HELP["--output"])
    doctor_parser.add_argument("--json", action="store_true", help=_ARG_HELP["--json"])

    run_parser = subparsers.add_parser(
        "run",
        help="Create a job and run the end-to-end workflow (transcribe / translate / burn)",
    )
    run_parser.add_argument("input", help=_ARG_HELP["input"])
    run_parser.add_argument("--output", required=True, help=_ARG_HELP["--output"])
    run_parser.add_argument(
        "--engine",
        choices=["mlx", "faster"],
        default=DEFAULT_ENGINE,
        help=_ARG_HELP["--engine"],
    )
    run_parser.add_argument("--language", help=_ARG_HELP["--language"])
    run_parser.add_argument("--subtitles", help=_ARG_HELP["--subtitles"])
    run_parser.add_argument(
        "--source-strategy",
        choices=["auto", "subtitles", "asr"],
        default="auto",
        help=_ARG_HELP["--source-strategy"],
    )
    run_parser.add_argument(
        "--align-subtitles", action="store_true", help=_ARG_HELP["--align-subtitles"]
    )
    run_parser.add_argument(
        "--min-alignment-confidence",
        type=float,
        default=DEFAULT_MIN_ALIGNMENT_CONFIDENCE,
        help=_ARG_HELP["--min-alignment-confidence"],
    )
    run_parser.add_argument(
        "--allow-low-confidence-alignment",
        action="store_true",
        help=_ARG_HELP["--allow-low-confidence-alignment"],
    )
    run_parser.add_argument("--cookies-from-browser", help=_ARG_HELP["--cookies-from-browser"])
    run_parser.add_argument("--proxy", help=_ARG_HELP["--proxy"])
    run_parser.add_argument(
        "--youtube-subtitles", action="store_true", help=_ARG_HELP["--youtube-subtitles"]
    )
    run_parser.add_argument("--subtitle-language", help=_ARG_HELP["--subtitle-language"])
    run_parser.add_argument(
        "--allow-auto-subtitles", action="store_true", help=_ARG_HELP["--allow-auto-subtitles"]
    )
    run_parser.add_argument("--translation-subtitles", help=_ARG_HELP["--translation-subtitles"])
    run_parser.add_argument("--target-language", help=_ARG_HELP["--target-language"])
    run_parser.add_argument(
        "--translation-quality",
        choices=["standard", "polished"],
        default="standard",
        help=_ARG_HELP["--translation-quality"],
    )
    run_parser.add_argument(
        "--provider",
        choices=["auto", "openai-compatible", "agent"],
        default=DEFAULT_PROVIDER,
        help=_ARG_HELP["--provider"],
    )
    run_parser.add_argument("--base-url", help=_ARG_HELP["--base-url"])
    run_parser.add_argument("--model", help=_ARG_HELP["--model"])
    run_parser.add_argument(
        "--api-key-env", default=DEFAULT_API_KEY_ENV, help=_ARG_HELP["--api-key-env"]
    )
    run_parser.add_argument(
        "--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help=_ARG_HELP["--batch-size"]
    )
    run_parser.add_argument(
        "--max-retries", type=int, default=DEFAULT_MAX_RETRIES, help=_ARG_HELP["--max-retries"]
    )
    run_parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=_ARG_HELP["--timeout-seconds"],
    )
    run_parser.add_argument("--glossary", help=_ARG_HELP["--glossary"])
    run_parser.add_argument(
        "--translation-style",
        choices=["faithful", "natural", "concise"],
        default=DEFAULT_TRANSLATION_STYLE,
        help=_ARG_HELP["--translation-style"],
    )
    run_parser.add_argument(
        "--segmentation-preset",
        choices=sorted(SEGMENTATION_PRESETS),
        default=DEFAULT_SEGMENTATION_PRESET,
        help=_ARG_HELP["--segmentation-preset"],
    )
    run_parser.add_argument("--burn", action="store_true", help=_ARG_HELP["--burn"])
    run_parser.add_argument("--burn-media", help=_ARG_HELP["--burn-media"])
    run_parser.add_argument("--burn-output", help=_ARG_HELP["--burn-output"])
    run_parser.add_argument("--software", action="store_true", help=_ARG_HELP["--software"])
    run_parser.add_argument("--target-font", help=_ARG_HELP["--target-font"])
    run_parser.add_argument("--source-font", help=_ARG_HELP["--source-font"])
    run_parser.add_argument(
        "--max-resolution",
        type=_max_resolution_type,
        default=None,
        help=_ARG_HELP["--max-resolution"],
    )
    run_parser.add_argument("--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"])
    run_parser.add_argument(
        "--fail-on-waiting",
        action="store_true",
        help=(
            "Exit with code 10 when the command stops at awaiting_input (default: 0; not a failure)"
        ),
    )

    batch_parser = subparsers.add_parser(
        "batch", help="Process supported files in a directory as independent jobs"
    )
    batch_parser.add_argument("input_directory", help=_ARG_HELP["input_directory"])
    batch_parser.add_argument("--output", required=True, help=_ARG_HELP["--output"])
    batch_parser.add_argument("--recursive", action="store_true", help=_ARG_HELP["--recursive"])
    batch_parser.add_argument(
        "--engine",
        choices=["mlx", "faster"],
        default=DEFAULT_ENGINE,
        help=_ARG_HELP["--engine"],
    )
    batch_parser.add_argument("--language", help=_ARG_HELP["--language"])
    batch_parser.add_argument(
        "--source-strategy",
        choices=["auto", "subtitles", "asr"],
        default="auto",
        help=_ARG_HELP["--source-strategy"],
    )
    batch_parser.add_argument("--target-language", help=_ARG_HELP["--target-language"])
    batch_parser.add_argument(
        "--translation-quality",
        choices=["standard", "polished"],
        default="standard",
        help=_ARG_HELP["--translation-quality"],
    )
    batch_parser.add_argument(
        "--provider",
        choices=["auto", "openai-compatible", "agent"],
        default=DEFAULT_PROVIDER,
        help=_ARG_HELP["--provider"],
    )
    batch_parser.add_argument("--base-url", help=_ARG_HELP["--base-url"])
    batch_parser.add_argument("--model", help=_ARG_HELP["--model"])
    batch_parser.add_argument(
        "--api-key-env", default=DEFAULT_API_KEY_ENV, help=_ARG_HELP["--api-key-env"]
    )
    batch_parser.add_argument(
        "--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help=_ARG_HELP["--batch-size"]
    )
    batch_parser.add_argument(
        "--max-retries", type=int, default=DEFAULT_MAX_RETRIES, help=_ARG_HELP["--max-retries"]
    )
    batch_parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=_ARG_HELP["--timeout-seconds"],
    )
    batch_parser.add_argument("--glossary", help=_ARG_HELP["--glossary"])
    batch_parser.add_argument(
        "--translation-style",
        choices=["faithful", "natural", "concise"],
        default=DEFAULT_TRANSLATION_STYLE,
        help=_ARG_HELP["--translation-style"],
    )
    batch_parser.add_argument(
        "--segmentation-preset",
        choices=sorted(SEGMENTATION_PRESETS),
        default=DEFAULT_SEGMENTATION_PRESET,
        help=_ARG_HELP["--segmentation-preset"],
    )
    batch_parser.add_argument("--burn", action="store_true", help=_ARG_HELP["--burn"])
    batch_parser.add_argument("--software", action="store_true", help=_ARG_HELP["--software"])
    batch_parser.add_argument("--target-font", help=_ARG_HELP["--target-font"])
    batch_parser.add_argument("--source-font", help=_ARG_HELP["--source-font"])
    batch_parser.add_argument(
        "--max-resolution",
        type=_max_resolution_type,
        default=None,
        help=_ARG_HELP["--max-resolution"],
    )
    batch_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )
    batch_parser.add_argument(
        "--fail-on-waiting",
        action="store_true",
        help=(
            "Exit with code 10 when the command stops at awaiting_input (default: 0; not a failure)"
        ),
    )

    batch_continue_parser = subparsers.add_parser(
        "batch-continue", help="Continue incomplete jobs from a persisted batch"
    )
    batch_continue_parser.add_argument("batch_file", help=_ARG_HELP["batch_file"])
    batch_continue_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )
    batch_continue_parser.add_argument(
        "--fail-on-waiting",
        action="store_true",
        help=(
            "Exit with code 10 when the command stops at awaiting_input (default: 0; not a failure)"
        ),
    )

    status_parser = subparsers.add_parser(
        "status",
        help="Show job stages and the next recovery command (primary navigation)",
    )
    status_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    status_parser.add_argument("--json", action="store_true", help=_ARG_HELP["--json"])

    verify_parser = subparsers.add_parser(
        "verify",
        help="Recompute artifact checksums and report integrity",
    )
    verify_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    verify_parser.add_argument("--json", action="store_true", help=_ARG_HELP["--json"])

    relink_burned_parser = subparsers.add_parser(
        "relink-burned-output",
        help="Relink a moved burned video after verifying its original checksum",
    )
    relink_burned_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    relink_burned_parser.add_argument("existing_video", help=_ARG_HELP["existing_video"])
    relink_burned_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    relink_source_media_parser = subparsers.add_parser(
        "relink-source-media",
        help="[advanced] Repoint the persisted burn source media after verifying its checksum",
    )
    relink_source_media_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    relink_source_media_parser.add_argument("new_media", help=_ARG_HELP["new_media"])
    relink_source_media_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    set_max_resolution_parser = subparsers.add_parser(
        "set-max-resolution",
        help=(
            "[advanced] Change the persisted output short-side cap of a burn job; "
            "then run continue to reburn"
        ),
    )
    set_max_resolution_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    set_max_resolution_parser.add_argument(
        "max_resolution",
        metavar="N|none",
        type=_max_resolution_or_none_type,
        help=_ARG_HELP["max_resolution"],
    )

    resume_parser = subparsers.add_parser(
        "resume",
        help="[advanced] Resume transcription checkpoints only (not end-to-end goals)",
    )
    resume_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    resume_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    rebuild_source_parser = subparsers.add_parser(
        "rebuild-source",
        help="[advanced] Rebuild source cues with ASR and invalidate downstream outputs",
    )
    rebuild_source_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    rebuild_source_parser.add_argument(
        "--strategy", choices=["asr"], required=True, help=_ARG_HELP["--strategy"]
    )
    rebuild_source_parser.add_argument(
        "--cookies-from-browser", help=_ARG_HELP["--cookies-from-browser"]
    )
    rebuild_source_parser.add_argument("--proxy", help=_ARG_HELP["--proxy"])
    rebuild_source_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    continue_parser = subparsers.add_parser(
        "continue",
        help="Finish a persisted end-to-end goal (translation / burn); use after status",
    )
    continue_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    continue_parser.add_argument("--cookies-from-browser", help=_ARG_HELP["--cookies-from-browser"])
    continue_parser.add_argument("--proxy", help=_ARG_HELP["--proxy"])
    continue_parser.add_argument(
        "--acknowledge-subtitle-review",
        action="store_true",
        help=_ARG_HELP["--acknowledge-subtitle-review"],
    )
    continue_parser.add_argument(
        "--acknowledge-translation-review",
        action="store_true",
        help=_ARG_HELP["--acknowledge-translation-review"],
    )
    continue_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )
    continue_parser.add_argument(
        "--fail-on-waiting",
        action="store_true",
        help=(
            "Exit with code 10 when the command stops at awaiting_input (default: 0; not a failure)"
        ),
    )

    unified_apply_parser = subparsers.add_parser(
        "apply",
        help="Auto-route an Agent response to the correct apply command",
    )
    unified_apply_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    unified_apply_parser.add_argument("response_file", help=_ARG_HELP["response_file"])
    unified_apply_parser.add_argument(
        "--check",
        action="store_true",
        help="Read-only preflight for human translation review JSON/SRT; cannot use --continue",
    )
    unified_apply_parser.add_argument(
        "--continue",
        dest="continue_after_apply",
        action="store_true",
        help=_ARG_HELP["--continue"],
    )
    unified_apply_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )
    unified_apply_parser.add_argument(
        "--fail-on-waiting",
        action="store_true",
        help=(
            "With --continue, exit with code 10 when the continuation stops at "
            "awaiting_input (default: 0; not a failure). No effect without --continue"
        ),
    )

    prepare_parser = subparsers.add_parser(
        "prepare-translation",
        help="[advanced] Create deterministic translation batches for an agent",
    )
    prepare_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    prepare_parser.add_argument(
        "--source-language", required=True, help=_ARG_HELP["--source-language"]
    )
    prepare_parser.add_argument(
        "--target-language", required=True, help=_ARG_HELP["--target-language"]
    )
    prepare_parser.add_argument(
        "--translation-quality",
        choices=["standard", "polished"],
        help=_help_with_job_fallback("--translation-quality"),
    )
    # 与 polish-translation 同口径：不给默认值，让「未显式指定」可被识别并回退到
    # Job 固化的 workflow 策略与 batch_size（端到端 Job 上不回退会丢术语表）。
    prepare_parser.add_argument(
        "--batch-size", type=int, help=_help_with_job_fallback("--batch-size")
    )
    prepare_parser.add_argument("--glossary", help=_ARG_HELP["--glossary"])
    prepare_parser.add_argument(
        "--translation-style",
        choices=["faithful", "natural", "concise"],
        help=_help_with_job_fallback("--translation-style"),
    )
    prepare_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    apply_parser = subparsers.add_parser(
        "apply-translation",
        help="Apply Agent translation JSON, next step: xvt continue (needed after awaiting_input)",
    )
    apply_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    apply_parser.add_argument("response_file", help=_ARG_HELP["response_file"])
    apply_parser.add_argument(
        "--target-language", required=True, help=_ARG_HELP["--target-language"]
    )
    apply_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    import_translation_parser = subparsers.add_parser(
        "import-translation",
        help="[advanced] Merge an existing translated subtitle file onto source cue timing",
    )
    import_translation_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    import_translation_parser.add_argument("subtitle_file", help=_ARG_HELP["subtitle_file"])
    import_translation_parser.add_argument(
        "--target-language", required=True, help=_ARG_HELP["--target-language"]
    )
    import_translation_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    drop_imported_translation_parser = subparsers.add_parser(
        "drop-imported-translation",
        help="[advanced] Abandon the imported translation and return to provider translation",
    )
    drop_imported_translation_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    drop_imported_translation_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    drop_source_revisions_parser = subparsers.add_parser(
        "drop-source-revisions",
        help=("[advanced] Abandon source-side revisions so lost source cues can be regenerated"),
        description=_DROP_SOURCE_REVISIONS_DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    drop_source_revisions_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    drop_source_revisions_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    translate_parser = subparsers.add_parser(
        "translate",
        help="[advanced] Atomic translate entry (prefer run/continue for end-to-end jobs)",
    )
    translate_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    translate_parser.add_argument(
        "--target-language", required=True, help=_ARG_HELP["--target-language"]
    )
    translate_parser.add_argument(
        "--translation-quality",
        choices=["standard", "polished"],
        help=_help_with_job_fallback("--translation-quality"),
    )
    translate_parser.add_argument(
        "--provider",
        choices=["auto", "openai-compatible", "agent"],
        default=DEFAULT_PROVIDER,
        help=_ARG_HELP["--provider"],
    )
    translate_parser.add_argument("--base-url", help=_ARG_HELP["--base-url"])
    translate_parser.add_argument("--model", help=_ARG_HELP["--model"])
    translate_parser.add_argument(
        "--api-key-env", default=DEFAULT_API_KEY_ENV, help=_ARG_HELP["--api-key-env"]
    )
    # batch-size / translation-style 不给默认值：见 prepare-translation 上的同款说明。
    translate_parser.add_argument(
        "--batch-size", type=int, help=_help_with_job_fallback("--batch-size")
    )
    translate_parser.add_argument(
        "--max-retries", type=int, default=DEFAULT_MAX_RETRIES, help=_ARG_HELP["--max-retries"]
    )
    translate_parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=_ARG_HELP["--timeout-seconds"],
    )
    translate_parser.add_argument("--glossary", help=_ARG_HELP["--glossary"])
    translate_parser.add_argument(
        "--translation-style",
        choices=["faithful", "natural", "concise"],
        help=_help_with_job_fallback("--translation-style"),
    )
    translate_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    polish_parser = subparsers.add_parser(
        "polish-translation",
        help="[advanced] Polish valid translated cues with a recoverable checkpoint",
    )
    polish_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    polish_parser.add_argument(
        "--provider",
        choices=["auto", "openai-compatible", "agent"],
        help=_help_with_job_fallback("--provider"),
    )
    polish_parser.add_argument("--base-url", help=_ARG_HELP["--base-url"])
    polish_parser.add_argument("--model", help=_ARG_HELP["--model"])
    polish_parser.add_argument("--api-key-env", help=_ARG_HELP["--api-key-env"])
    polish_parser.add_argument(
        "--batch-size", type=int, help=_help_with_job_fallback("--batch-size")
    )
    polish_parser.add_argument(
        "--max-retries", type=int, help=_help_with_job_fallback("--max-retries")
    )
    polish_parser.add_argument(
        "--timeout-seconds", type=float, help=_help_with_job_fallback("--timeout-seconds")
    )
    polish_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    apply_polish_parser = subparsers.add_parser(
        "apply-polish-translation",
        help="Apply Agent polish JSON, next step: xvt continue",
    )
    apply_polish_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    apply_polish_parser.add_argument("response_file", help=_ARG_HELP["response_file"])
    apply_polish_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    apply_semantic_parser = subparsers.add_parser(
        "apply-semantic-review",
        help="Apply Agent semantic review and one-repair JSON, next step: xvt continue",
    )
    apply_semantic_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    apply_semantic_parser.add_argument("response_file", help=_ARG_HELP["response_file"])
    apply_semantic_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    apply_review_fixes_parser = subparsers.add_parser(
        "apply-translation-review-fixes",
        help="Apply human translation review edits, next step: xvt continue",
    )
    apply_review_fixes_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    apply_review_fixes_parser.add_argument("response_file", help=_ARG_HELP["response_file"])
    apply_review_fixes_parser.add_argument(
        "--check",
        action="store_true",
        help="Read-only preflight for human translation review JSON/SRT",
    )
    apply_review_fixes_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    prepare_source_review_parser = subparsers.add_parser(
        "prepare-source-review",
        help="Prepare an editable source cue review file",
    )
    prepare_source_review_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    prepare_source_review_parser.add_argument(
        "--cue", dest="cue_ids", type=int, action="append", required=True, help=_ARG_HELP["--cue"]
    )
    prepare_source_review_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    apply_source_review_parser = subparsers.add_parser(
        "apply-source-review-fixes",
        help="Apply human source cue edits, re-run source QA, then inspect status",
    )
    apply_source_review_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    apply_source_review_parser.add_argument("response_file", help=_ARG_HELP["response_file"])
    apply_source_review_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    acknowledge_translation_parser = subparsers.add_parser(
        "acknowledge-translation-review",
        help="[advanced] Acknowledge the current semantic translation review report",
    )
    acknowledge_translation_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    acknowledge_translation_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    translation_context_parser = subparsers.add_parser(
        "build-translation-context",
        help="[advanced] Extract deterministic terminology candidates from the source cues",
    )
    translation_context_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    translation_context_parser.add_argument(
        "--export-glossary",
        help=_ARG_HELP["--export-glossary"],
    )
    translation_context_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    resegment_parser = subparsers.add_parser(
        "resegment-translation",
        help="[advanced] Re-segment overflowing ASR cues and invalidate their translations",
    )
    resegment_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    resegment_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    retranslate_parser = subparsers.add_parser(
        "retranslate-cues",
        help="[advanced] Re-translate selected cues without changing their timing",
    )
    retranslate_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    retranslate_parser.add_argument(
        "--cue",
        dest="cue_ids",
        type=int,
        action="append",
        required=True,
        help=_CUE_HELP_BUILDS_MANIFEST,
    )
    retranslate_parser.add_argument(
        "--target-language", required=True, help=_ARG_HELP["--target-language"]
    )
    retranslate_parser.add_argument(
        "--provider",
        choices=["auto", "openai-compatible", "agent"],
        default=DEFAULT_PROVIDER,
        help=_ARG_HELP["--provider"],
    )
    retranslate_parser.add_argument("--base-url", help=_ARG_HELP["--base-url"])
    retranslate_parser.add_argument("--model", help=_ARG_HELP["--model"])
    retranslate_parser.add_argument(
        "--api-key-env", default=DEFAULT_API_KEY_ENV, help=_ARG_HELP["--api-key-env"]
    )
    retranslate_parser.add_argument(
        "--max-retries", type=int, default=DEFAULT_MAX_RETRIES, help=_ARG_HELP["--max-retries"]
    )
    retranslate_parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=_ARG_HELP["--timeout-seconds"],
    )
    retranslate_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    apply_retranslation_parser = subparsers.add_parser(
        "apply-cue-retranslation",
        help="[advanced] Apply selected cue translations and re-run subtitle QA",
    )
    apply_retranslation_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    apply_retranslation_parser.add_argument("response_file", help=_ARG_HELP["response_file"])
    apply_retranslation_parser.add_argument(
        "--cue",
        dest="cue_ids",
        type=int,
        action="append",
        required=True,
        help=_CUE_HELP_MUST_MATCH_MANIFEST,
    )
    apply_retranslation_parser.add_argument(
        "--target-language", required=True, help=_ARG_HELP["--target-language"]
    )
    apply_retranslation_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    preview_parser = subparsers.add_parser(
        "preview",
        help="[advanced] Render a short bilingual preview without changing the workflow goal",
    )
    preview_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    preview_position = preview_parser.add_mutually_exclusive_group()
    # 显式例外：另三处 --cue 是「要操作哪些 cue」的可重复入参，这里是「从哪条 cue 起预览」
    # 的单值入参，一条文案说不准两边，所以不走 _ARG_HELP。守卫测试的
    # HELP_DIVERGENCE_ALLOWED 登记了这个例外。
    preview_position.add_argument(
        "--cue", type=int, help="Cue ID to preview from; mutually exclusive with --start"
    )
    preview_position.add_argument("--start", type=float, help=_ARG_HELP["--start"])
    preview_parser.add_argument("--duration", type=float, default=15, help=_ARG_HELP["--duration"])
    preview_parser.add_argument("--media", help=_help_with_job_fallback("--media"))
    preview_parser.add_argument("--output", help=_ARG_HELP["--output"])
    preview_parser.add_argument(
        "--software",
        action="store_true",
        default=None,
        help=_help_with_job_fallback("--software"),
    )
    preview_parser.add_argument("--target-font", help=_help_with_job_fallback("--target-font"))
    preview_parser.add_argument("--source-font", help=_help_with_job_fallback("--source-font"))
    preview_parser.add_argument(
        "--max-resolution",
        type=_max_resolution_type,
        default=None,
        help=_help_with_job_fallback("--max-resolution"),
    )
    preview_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )

    burn_parser = subparsers.add_parser(
        "burn",
        help="[advanced] Atomic burn entry (prefer run/continue --burn for end-to-end jobs)",
    )
    burn_parser.add_argument("job_file", help=_ARG_HELP["job_file"])
    burn_parser.add_argument("--media", help=_help_with_job_fallback("--media"))
    burn_parser.add_argument("--output", help=_ARG_HELP["--output"])
    burn_parser.add_argument(
        "--software",
        action="store_true",
        default=None,
        help=_help_with_job_fallback("--software"),
    )
    burn_parser.add_argument("--cookies-from-browser", help=_ARG_HELP["--cookies-from-browser"])
    burn_parser.add_argument("--proxy", help=_ARG_HELP["--proxy"])
    burn_parser.add_argument("--target-font", help=_help_with_job_fallback("--target-font"))
    burn_parser.add_argument("--source-font", help=_help_with_job_fallback("--source-font"))
    burn_parser.add_argument(
        "--max-resolution",
        type=_max_resolution_type,
        default=None,
        help=_help_with_job_fallback("--max-resolution"),
    )
    burn_parser.add_argument(
        "--events-jsonl", action="store_true", help=_ARG_HELP["--events-jsonl"]
    )
    return parser


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


_STAGE_LABELS = {
    "inspect": "检查输入",
    "acquire": "获取素材",
    "normalize_audio": "提取音频",
    "import_subtitles": "导入源字幕",
    "transcribe": "转写音频",
    "align": "对齐字幕",
    "segment": "生成源字幕",
    "translate": "翻译字幕",
    "subtitle_qa": "检查字幕",
    "render": "生成字幕文件",
    "burn": "烧录视频",
    "media_qa": "检查输出视频",
}

# 转写入口会提前标记为 skipped、稍后由 workflow 再激活；人类进度不必逐条刷出。
_SILENT_PLAN_SKIPS = frozenset({"translate", "burn", "media_qa"})

_VIDEO_ARTIFACT_SUFFIXES = {".mp4", ".mkv", ".webm", ".mov"}
_SUBTITLE_ARTIFACT_SUFFIXES = {".srt", ".ass", ".vtt"}


def _stage_display_label(
    stage: str,
    *,
    detail: object = None,
    phase: object = None,
    translated_context: bool = False,
) -> str:
    if stage == "translate":
        return {
            "polish": "润色字幕",
            "semantic_review": "语义校对",
            "repair": "定向修复",
        }.get(str(phase), "翻译字幕")
    if stage == "acquire":
        if detail == "subtitles":
            return "下载平台字幕"
        if detail == "media":
            return "下载源视频"
        return "获取素材"
    if stage == "subtitle_qa":
        if detail == "translated" or (detail is None and translated_context):
            return "检查译文字幕"
        if detail == "source":
            return "检查源字幕"
        return "检查字幕"
    if stage == "render":
        if detail == "translated" or (detail is None and translated_context):
            return "生成译文字幕文件"
        if detail == "source":
            return "生成源字幕文件"
        return "生成字幕文件"
    return _STAGE_LABELS.get(stage, stage)


def _format_stage_status_for_display(job: Job, stage_name: str, status: StageStatus) -> str:
    if stage_name == StageName.SUBTITLE_QA.value and status is StageStatus.FAILED:
        guidance = subtitle_qa_failure_guidance(job)
        if guidance is not None and guidance.is_needs_review:
            return "needs_review"
    return status.value


def _format_duration(seconds: object) -> str | None:
    try:
        total = max(int(float(seconds)), 0)
    except (TypeError, ValueError):
        return None
    minutes, remaining = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{remaining:02d}"
    return f"{minutes:02d}:{remaining:02d}"


def _format_speed(value: object) -> str | None:
    try:
        speed = float(value)
    except (TypeError, ValueError):
        return None
    if speed <= 0:
        return None
    if speed >= 1024 * 1024:
        return f"{speed / (1024 * 1024):.1f} MB/s"
    return f"{speed / 1024:.1f} KB/s"


class _TrackedEventSink:
    def __init__(self, job_file: str | None = None) -> None:
        self.job_file = job_file
        self.batch_file: str | None = None
        self.current_stage: str | None = None

    def _track(self, event: Event) -> None:
        batch_file = event.data.get("batch_file")
        if isinstance(batch_file, str):
            self.batch_file = batch_file
        job_file = event.data.get("job_file")
        if isinstance(job_file, str):
            self.job_file = job_file
        stage = event.data.get("stage")
        if not isinstance(stage, str):
            return
        if event.type in {EventType.STAGE_STARTED, EventType.STAGE_FAILED, EventType.STAGE_WAITING}:
            self.current_stage = stage
        elif self.current_stage == stage:
            self.current_stage = None


class _JsonlEventSink(_TrackedEventSink):
    def __init__(self, job_file: str | None = None, stream: TextIO | None = None) -> None:
        super().__init__(job_file)
        self.stream = stream or sys.stdout

    def __call__(self, event: Event) -> None:
        self._track(event)
        self.stream.write(f"{event.to_json()}\n")
        self.stream.flush()


# 重试原因的契约字符串是英文（docs/EVENTS.md），仅在人类可读渲染层映射为中文；
# 未知原因回退显示契约原文。
_TRANSLATION_RETRY_REASON_LABELS = {
    "provider temporarily unavailable": "翻译服务暂时不可用",
    "invalid provider response": "翻译服务响应无效",
}

_SOURCE_SELECTION_LABELS = {
    "subtitles": "采用字幕候选",
    "aligned_subtitles": "采用已对齐字幕",
    "asr": "采用 ASR 字幕",
}


def _format_batch_position(data: dict[str, object]) -> str:
    batch = data.get("batch_index")
    if not isinstance(batch, int) or batch <= 0:
        batch = data.get("batch")
    batch_total = data.get("batch_total")
    if isinstance(batch_total, int) and batch_total > 0:
        return f"{batch}/{batch_total}"
    return f"{batch}"


def _terminal_safe(value: object) -> str:
    """把要打进终端的字符串里的控制字符转义掉，保留中文等正常 Unicode。

    叙述行里嵌着的文件名、远端标题、错误消息都可以合法地包含 `\\r` 与 ESC：裸 `\\r` 能把
    已经打印的行整行覆盖掉，ESC 序列能改颜色和光标位置，两者合起来足以清屏并伪造出一条
    看起来出自 XVT 的 `next:` 命令。`shlex.quote` 挡不住这个——单引号内的控制字符照样被
    终端解释。

    判定用 `str.isprintable()`：ASCII 空格返回 True，中日韩文字与常见符号也是 True，
    只有 Unicode 分类 Other / Separator（控制字符、零宽字符、行分隔符等）会被转义成
    `\\r`、`\\x1b` 这样的可见形式。制表符同样转义——文件名里的制表符只会打乱对齐。

    幂等：转义后的结果只含可打印 ASCII，再过一遍不会二次转义，因此下沉到 `_line` 之后，
    `_batch_item_navigation_lines` 里逐字段的调用（那条路径走裸 `print`）可以照旧保留。
    """

    return "".join(
        character if character.isprintable() else character.encode("unicode_escape").decode("ascii")
        for character in str(value)
    )


def _print_safe(message: str, *, file: TextIO | None = None) -> None:
    """打印带前缀的叙述行，控制字符统一转义。

    **stdout 上的纯产物路径清单不能走这里**：那些 `print(path)` 是给 xargs / 管道消费的
    契约，转义会改掉真实路径。只有带前缀的人读行（`next:`、`报告:`、`error:` 等）用它。
    """

    print(_terminal_safe(message), file=file)


# 恢复导航的两套方言前缀：中文（人读事件流、等待终态）与英文（原子命令 / status 导航）。
# 键固定为 report / input / srt_note / prerequisite / primary / alternative / issue /
# issue_more，值是纯前缀，与路径、命令直接拼接——不能用 str.format，路径里的 `{}`
# 会被当成占位符。
_ZH_RECOVERY_LABELS: dict[str, str] = {
    "report": "报告: ",
    "input": "待编辑: ",
    "srt_note": "（同名 .srt 亦可）",
    "prerequisite": "  ",
    "primary": "  ",
    "alternative": "  或：",
    "issue": "  ",
    "issue_more": "  还有 {count} 条，见报告",
}
_EN_RECOVERY_LABELS: dict[str, str] = {
    "report": "report: ",
    "input": "input: ",
    "srt_note": " (same-name .srt also accepted)",
    "prerequisite": "before: ",
    "primary": "next: ",
    "alternative": "alternative: ",
    "issue": "issue: ",
    "issue_more": "issue: and {count} more, see report",
}

# 人读摘要的两个上限。message 来自模型、长度不受控（实测单条 90–180 字符），整段铺开
# 会把下面的导航命令顶出屏幕；而报告路径本来就列在导航里，截断不丢信息。
_ISSUE_SUMMARY_LIMIT = 5
_ISSUE_MESSAGE_LIMIT = 120


def _format_cue_ids(cue_ids: tuple[int, ...]) -> str:
    """把 cue id 列表压成人读区间：连号合并成 `21–22`，断号各自列出。"""

    if not cue_ids:
        return ""
    runs: list[list[int]] = [[cue_ids[0]]]
    for cue_id in cue_ids[1:]:
        if cue_id == runs[-1][-1] + 1:
            runs[-1].append(cue_id)
        else:
            runs.append([cue_id])
    return ", ".join(str(run[0]) if len(run) == 1 else f"{run[0]}\u2013{run[-1]}" for run in runs)


def _semantic_issue_summary_lines(job_file: str | Path, *, labels: dict[str, str]) -> list[str]:
    """语义校对 issue 的人读摘要行；没有 issue（或报告读不出来）时返回空列表。

    为什么只进人读输出、不进 `RecoveryPlan`：`recovery_plan` 是 JSONL 事件协议的一部分
    （见 docs/EVENTS.md），而这里产出的是**截断过的展示文本**。机器消费方手里已经有
    `report_paths` 指向完整报告，读 JSON 比读摘要准确；把展示层的截断文本塞进数据层，
    下游反而会去解析它。EVENTS.md 对 `reason` 也写着「自由文本，消费方不应解析」。

    message 原样透出，不翻译不改写——模型产出的 issue 语言不固定（实测同一份报告里
    两英一中），那是 prompt 侧的问题，在这里动手只会让摘要与报告对不上。
    """

    try:
        summaries = semantic_review_issue_summaries(load_job(job_file))
    except (XvtError, OSError, RuntimeError, ValueError):
        # 摘要是锦上添花：读不出来就不打，绝不能让它挡住下面真正的导航命令。
        return []
    lines: list[str] = []
    for cue_ids, message in summaries[:_ISSUE_SUMMARY_LIMIT]:
        head = f"cue {_format_cue_ids(cue_ids)}" if cue_ids else "cue ?"
        # `_issue_set` 把缺失的 message 规范成空串；此时只打 cue 区间，仍比现状多给信息。
        if message:
            text = message
            if len(text) > _ISSUE_MESSAGE_LIMIT:
                text = text[:_ISSUE_MESSAGE_LIMIT].rstrip() + "…"
            lines.append(f"{labels['issue']}{head}: {text}")
        else:
            lines.append(f"{labels['issue']}{head}")
    if len(summaries) > _ISSUE_SUMMARY_LIMIT:
        lines.append(labels["issue_more"].format(count=len(summaries) - _ISSUE_SUMMARY_LIMIT))
    return lines


def _recovery_lines(
    plan: RecoveryPlan,
    *,
    labels: dict[str, str],
    verbose: bool,
) -> list[str]:
    """把 `RecoveryPlan` 渲染成人读导航行，顺序固定、方言由 `labels` 决定。

    顺序：`report_paths`（仅 `verbose`）→ `input_paths` → `prerequisite_commands`
    → `primary_command` → `alternative_commands`。分类原因（`恢复建议：` / `recovery:`）
    由各调用点自己打印：等待终态要去重，`status` 还要额外拼 `category`。

    `input_paths` 里 json 与同名 srt 是同一个修订通道的两副载体，全平铺只会让用户以为
    有两份要改。成对出现时只列 json 那一行、行尾补一句说明；没有同名 json 的孤立 srt
    是它自己的修订入口，照常单独列出，否则会被整行吞掉、用户看不到要改哪个文件。
    """

    lines: list[str] = []
    if verbose:
        lines.extend(f"{labels['report']}{path}" for path in plan.report_paths)
    listed = set(plan.input_paths)
    for path in plan.input_paths:
        suffix = Path(path).suffix.lower()
        if suffix == ".srt" and str(Path(path).with_suffix(".json")) in listed:
            continue
        line = f"{labels['input']}{path}"
        if suffix == ".json" and str(Path(path).with_suffix(".srt")) in listed:
            line += labels["srt_note"]
        lines.append(line)
    lines.extend(f"{labels['prerequisite']}{command}" for command in plan.prerequisite_commands)
    if plan.primary_command:
        lines.append(f"{labels['primary']}{plan.primary_command}")
    lines.extend(f"{labels['alternative']}{command}" for command in plan.alternative_commands)
    return lines


class _HumanEventSink(_TrackedEventSink):
    def __init__(self, job_file: str | None = None, stream: TextIO | None = None) -> None:
        super().__init__(job_file)
        self.stream = stream or sys.stderr
        self.is_tty = self.stream.isatty()
        self._progress_active = False
        self._last_progress_at: dict[str, float] = {}
        self._pending_skips: list[str] = []
        self._last_failed_stage: str | None = None
        # `detail` / `phase` 只挂在 RUNNING 事件上（实测 2026-10-18），收尾事件不带，
        # 于是 `[进行中] 检查源字幕` 会退化成 `[完成] 检查字幕`。这里按 (job_id, stage)
        # 记住 `[进行中]` 那行用过的限定词，收尾行自己不带时复用它——纯显示补偿，
        # 不碰事件载荷，`job.json` 与 JSONL 事件流一字不改。
        self._stage_qualifiers: dict[tuple[str | None, str], tuple[object, object]] = {}
        # 本次运行里已经打过 `[完成]` 的 (job_id, 标签)。同一个 Job 的同一条标签再打
        # `[失败]` 时两行都是真话，一行都不压，只给失败行加「重新进入」让它自解释。
        # 键带 job_id：`xvt batch` 一个 sink 跨多个 Job，跨 Job 的同名标签不是重新进入。
        self._completed_stage_labels: set[tuple[str | None, str]] = set()
        self._workflow_started_at: float | None = None
        self._seen_translation = False
        # 最近一次打印过的 `[等待]` 原因原文：等待终态的 `恢复建议：` 与它逐字相同时跳过，
        # 免得同一句话在相邻两行里说两遍。
        self.last_waiting_reason: str | None = None

    def _clear_progress(self) -> None:
        if self.is_tty and self._progress_active:
            self.stream.write("\r\033[2K")
        self._progress_active = False

    # _line / _progress 是人读输出的唯一漏斗，控制字符在这里统一转义：调用点里的文件名、
    # 远端标题、错误消息都可能带 ESC/CR。转义只作用于 message，_clear_progress 与下面拼的
    # "\r"、"\033[K" 是 xvt 自己的擦除序列，必须在转义之后再拼上去。
    def _line(self, message: str) -> None:
        self._clear_progress()
        self.stream.write(f"{_terminal_safe(message)}\n")
        self.stream.flush()

    def _progress(self, key: str, message: str, *, force: bool = False) -> None:
        now = monotonic()
        if not force and now - self._last_progress_at.get(key, float("-inf")) < 1:
            return
        self._last_progress_at[key] = now
        if self.is_tty:
            self.stream.write(f"\r{_terminal_safe(message)}\033[K")
            self.stream.flush()
            self._progress_active = True
        else:
            self._line(message)

    def _flush_pending_skips(self) -> None:
        if not self._pending_skips:
            return
        labels = list(dict.fromkeys(self._pending_skips))
        self._pending_skips.clear()
        self._line(f"[跳过] {'、'.join(labels)}")

    def __call__(self, event: Event) -> None:
        self._track(event)
        data = event.data
        if event.type == EventType.WORKFLOW_STARTED:
            self._workflow_started_at = monotonic()
            message = "XVT 正在继续任务" if data.get("continuation") else "XVT 开始处理任务"
            self._line(message)
        elif event.type in {EventType.JOB_STARTED, EventType.JOB_RESUMED}:
            job_file = data.get("job_file")
            if isinstance(job_file, str):
                self._line(f"任务文件: {job_file}")
        elif event.type.startswith("stage_"):
            self._render_stage(event)
        elif event.type == EventType.DOWNLOAD_PROGRESS:
            self._render_download(data)
        elif event.type == EventType.BURN_PROGRESS:
            self._render_burn(data)
        elif event.type == EventType.PREVIEW_PROGRESS:
            self._render_preview(data)
        elif event.type == EventType.TRANSCRIPTION_PROGRESS:
            self._render_transcription(data)
        elif event.type == EventType.TRANSCRIPTION_FALLBACK:
            self._flush_pending_skips()
            self._line(
                f"[回退] ASR 引擎：{data.get('requested_engine')} → "
                f"{data.get('effective_engine')}（{data.get('reason')}）"
            )
        elif event.type == EventType.SOURCE_SELECTED:
            self._flush_pending_skips()
            selected = _SOURCE_SELECTION_LABELS.get(
                str(data.get("selected_kind")), str(data.get("selected_kind"))
            )
            self._line(f"[选择] 源字幕：{selected}（{data.get('reason')}）")
            # 平台明明有人工字幕却没被请求时，把出路直接给出来。只在人读模式打这行，
            # _line 是人读输出的唯一漏斗，--events-jsonl 走的是另一条通道。
            available = data.get("available_platform_subtitles") or []
            if data.get("reason") == "platform_subtitles_not_requested" and available:
                languages = "、".join(str(item) for item in available)
                self._line(
                    f"       平台有 {languages} 人工字幕未被使用；加 --youtube-subtitles "
                    f"--subtitle-language {available[0]} 可改用，省去一次转写"
                )
        elif event.type == EventType.TRANSLATION_BATCH_STARTED:
            self._seen_translation = True
            self._flush_pending_skips()
            self._last_failed_stage = None
            action = {
                "polish": "润色字幕",
                "semantic_review": "语义校对",
                "repair": "定向修复",
            }.get(data.get("phase"), "翻译字幕")
            self._line(f"[进行中] {action}（批次 {_format_batch_position(data)}）")
        elif event.type == EventType.TRANSLATION_BATCH_RETRYING:
            self._seen_translation = True
            self._flush_pending_skips()
            reason = data.get("reason")
            reason_label = _TRANSLATION_RETRY_REASON_LABELS.get(str(reason), reason)
            parts = [f"批次 {_format_batch_position(data)}"]
            attempt = data.get("attempt")
            if isinstance(attempt, int) and attempt > 0:
                parts.append(f"第 {attempt} 次尝试")
            delay = data.get("delay_seconds")
            if isinstance(delay, int | float) and delay > 0:
                parts.append(f"等待 {delay:g}s")
            if reason_label:
                parts.append(f"原因：{reason_label}")
            action = {
                "polish": "润色字幕",
                "semantic_review": "语义校对",
                "repair": "定向修复",
            }.get(data.get("phase"), "翻译字幕")
            self._line(f"[重试] {action}（{'，'.join(parts)}）")
        elif event.type == EventType.WORKFLOW_WAITING:
            self._flush_pending_skips()
            reason = data.get("reason")
            self.last_waiting_reason = reason if isinstance(reason, str) else None
            self._line(f"[等待] 翻译需要输入：{reason}")
        elif event.type == EventType.WORKFLOW_COMPLETED:
            self._flush_pending_skips()
            elapsed = None
            if self._workflow_started_at is not None:
                elapsed = _format_duration(monotonic() - self._workflow_started_at)
            if elapsed:
                self._line(f"任务处理完成（耗时 {elapsed}）")
            else:
                self._line("任务处理完成")
        elif event.type == EventType.BATCH_STARTED:
            self._line(f"批处理开始：共 {data.get('total')} 个文件")
            if data.get("batch_file"):
                self._line(f"批处理文件: {data.get('batch_file')}")
        elif event.type == EventType.BATCH_ITEM_STARTED:
            path = Path(str(data.get("input")))
            self._line(f"[批处理 {data.get('index')}/{data.get('total')}] 开始处理 {path.name}")
        elif event.type == EventType.BATCH_ITEM_COMPLETED:
            self._line(f"[批处理完成] {Path(str(data.get('input'))).name}")
        elif event.type == EventType.BATCH_ITEM_WAITING:
            self._line(f"[批处理等待] {Path(str(data.get('input'))).name}")
            self._render_batch_recovery(data)
        elif event.type == EventType.BATCH_ITEM_FAILED:
            self._line(f"[批处理失败] {Path(str(data.get('input'))).name}")
            if data.get("message"):
                self._line(f"原因：{data.get('message')}")
            self._render_batch_recovery(data)
        elif event.type == EventType.BATCH_ITEM_INTERRUPTED:
            self._line(f"[批处理中断] {Path(str(data.get('input'))).name}")
            if data.get("next_action"):
                self._line(f"继续批处理：{data.get('next_action')}")
        elif event.type == EventType.BATCH_FINISHED:
            self._line(
                "批处理结束："
                f"{data.get('completed')} 完成，"
                f"{data.get('awaiting_input')} 等待，"
                f"{data.get('failed')} 失败"
            )
            if data.get("next_action"):
                self._line(f"继续批处理：{data.get('next_action')}")
        elif event.type == EventType.PREVIEW_STARTED:
            self._line("[进行中] 生成短片段预览")
        elif event.type == EventType.PREVIEW_COMPLETED:
            self._line("[完成] 生成短片段预览")

    def _render_stage(self, event: Event) -> None:
        stage = event.data.get("stage")
        if not isinstance(stage, str):
            return
        status = event.data.get("status")
        detail = event.data.get("detail")
        phase = event.data.get("phase")
        job_id = event.data.get("job_id")
        qualifier_key = (job_id if isinstance(job_id, str) else None, stage)
        if event.type == EventType.STAGE_STARTED:
            self._stage_qualifiers[qualifier_key] = (detail, phase)
        elif detail is None and phase is None:
            detail, phase = self._stage_qualifiers.get(qualifier_key, (None, None))
        if stage == "translate" and status in {"running", "succeeded", "awaiting_input"}:
            self._seen_translation = True
        label = _stage_display_label(
            stage,
            detail=detail,
            phase=phase,
            translated_context=self._seen_translation,
        )

        if status == "skipped":
            if stage in _SILENT_PLAN_SKIPS:
                return
            self._pending_skips.append(label)
            return

        self._flush_pending_skips()
        if event.type == EventType.STAGE_STARTED:
            self._last_failed_stage = None
            self._line(f"[进行中] {label}")
        elif event.type == EventType.STAGE_FAILED:
            if self._last_failed_stage == stage:
                return
            self._last_failed_stage = stage
            if (qualifier_key[0], label) in self._completed_stage_labels:
                self._line(f"[失败] {label}（重新进入后失败，前面那行 [完成] 仍然成立）")
            else:
                self._line(f"[失败] {label}")
        elif status == "awaiting_input":
            self._line(f"[等待] {label}")
        else:
            self._last_failed_stage = None
            self._completed_stage_labels.add((qualifier_key[0], label))
            self._line(f"[完成] {label}")

    def _render_batch_recovery(self, data: dict[str, object]) -> None:
        plan = data.get("recovery_plan")
        if not isinstance(plan, dict):
            return
        if plan.get("reason"):
            self._line(f"恢复建议：{plan.get('reason')}")
        for path in plan.get("input_paths", []):
            self._line(f"待编辑: {path}")
        for command in plan.get("prerequisite_commands", []):
            self._line(f"  {command}")
        if plan.get("primary_command"):
            self._line(f"  {plan.get('primary_command')}")
        for command in plan.get("alternative_commands", []):
            self._line(f"  或：{command}")

    def _render_download(self, data: dict[str, object]) -> None:
        parts = ["[进行中] 下载源视频"]
        # 只在第二条流起才标——第一条流的输出与改动前逐字相同，而 100% 之后冒出「流 2」
        # 正好解释了百分比为什么从头再走一遍（`bv*+ba` 是两条流，不是失败重试）。
        stream_index = data.get("stream_index")
        if isinstance(stream_index, int) and stream_index >= 2:
            parts.append(f"流 {stream_index}")
        percent = data.get("percent")
        if isinstance(percent, int | float):
            parts.append(f"{percent:.0f}%")
        if speed := _format_speed(data.get("speed")):
            parts.append(speed)
        if eta := _format_duration(data.get("eta_seconds")):
            parts.append(f"剩余 {eta}")
        self._progress("download", "  ".join(parts), force=percent == 100)

    def _render_burn(self, data: dict[str, object]) -> None:
        parts = ["[进行中] 烧录视频"]
        percent = data.get("percent")
        if isinstance(percent, int | float):
            parts.append(f"{percent:.0f}%")
        if speed := data.get("speed"):
            parts.append(str(speed))
        self._progress("burn", "  ".join(parts), force=percent == 100)

    def _render_preview(self, data: dict[str, object]) -> None:
        parts = ["[进行中] 生成短片段预览"]
        percent = data.get("percent")
        if isinstance(percent, int | float):
            parts.append(f"{percent:.0f}%")
        if speed := data.get("speed"):
            parts.append(str(speed))
        self._progress("preview", "  ".join(parts), force=percent == 100)

    def _render_transcription(self, data: dict[str, object]) -> None:
        engine = str(data.get("engine") or "Whisper")
        determinate = data.get("determinate") is True
        parts = ["[进行中] 转写音频"]
        if determinate:
            percent = data.get("percent")
            if isinstance(percent, int | float):
                parts.append(f"{percent:.0f}%")
            processed = _format_duration((data.get("processed_ms") or 0) / 1000)
            total = _format_duration((data.get("total_ms") or 0) / 1000)
            if processed and total:
                parts.append(f"{processed}/{total}")
            if eta := _format_duration(data.get("eta_seconds")):
                parts.append(f"剩余 {eta}")
        else:
            parts[0] = f"[进行中] 转写音频（{engine}）"
            if elapsed := _format_duration(data.get("elapsed_seconds")):
                parts.append(f"已运行 {elapsed}")
        percent = data.get("percent")
        self._progress("transcription", "  ".join(parts), force=percent == 100)

    def _render_recovery(self, plan: RecoveryPlan | None) -> None:
        if plan:
            self._line(f"恢复建议：{plan.reason}")
            for line in _recovery_lines(plan, labels=_ZH_RECOVERY_LABELS, verbose=True):
                self._line(line)
        # plan 为 None（job.json 读不出来）时也要给出口，所以这段不进 _recovery_lines。
        # 引号形态沿用现有手拼：shlex.quote 对普通路径不加引号，与既有断言不一致。
        if self.job_file:
            self._line("查看详情：")
            self._line(f'  xvt status "{self.job_file}"')

    def report_failure(self, message: str, plan: RecoveryPlan | None = None) -> None:
        self._clear_progress()
        self._flush_pending_skips()
        self._line(f"任务失败：{message}")
        if self.current_stage:
            self._line(f"失败阶段：{_stage_display_label(self.current_stage)}")
        if self.job_file:
            self._line(f"任务文件: {self.job_file}")
            self._render_recovery(plan)
        elif self.batch_file:
            self._line(f"批处理文件: {self.batch_file}")
            self._line("请修正批处理文件或路径后重新执行原命令。")
        else:
            self._line("任务尚未创建，请修正输入后重新执行原命令。")

    def report_interruption(self, plan: RecoveryPlan | None = None) -> None:
        self._clear_progress()
        self._flush_pending_skips()
        self._line("任务已中断")
        if self.current_stage:
            self._line(f"失败阶段：{_stage_display_label(self.current_stage)}")
        if self.job_file:
            self._line(f"任务文件: {self.job_file}")
            self._render_recovery(plan)
            if self.batch_file:
                self._line(f"批处理文件: {self.batch_file}")
                self._line(f"继续批处理：xvt batch-continue {shlex.quote(self.batch_file)}")
        elif self.batch_file:
            self._line(f"批处理文件: {self.batch_file}")
            self._line(f"继续批处理：xvt batch-continue {shlex.quote(self.batch_file)}")
        else:
            self._line("任务尚未创建，无可恢复状态。")

    def report_preview_interruption(self) -> None:
        self._clear_progress()
        self._line("预览已中断")
        self._line("正式任务和已有产物不受影响，请重新执行原 preview 命令。")


def _event_sink(arguments: argparse.Namespace) -> EventSink:
    cached = getattr(arguments, "_event_sink_instance", None)
    if cached is not None:
        return cached
    job_file = getattr(arguments, "job_file", None)
    initial_job_file = (
        str(Path(job_file).expanduser().resolve()) if isinstance(job_file, str) else None
    )
    batch_file = getattr(arguments, "batch_file", None)
    initial_batch_file = (
        str(Path(batch_file).expanduser().resolve()) if isinstance(batch_file, str) else None
    )
    if getattr(arguments, "events_jsonl", False):
        sink: EventSink = _JsonlEventSink(initial_job_file)
    else:
        sink = _HumanEventSink(initial_job_file)
    if isinstance(sink, _TrackedEventSink):
        sink.batch_file = initial_batch_file
    setattr(arguments, "_event_sink_instance", sink)
    return sink


def _recovery_plan_for_sink(sink: EventSink) -> RecoveryPlan | None:
    if not isinstance(sink, _TrackedEventSink) or not sink.job_file:
        return None
    try:
        return build_recovery_plan(sink.job_file)
    except (XvtError, OSError, RuntimeError, ValueError):
        # 含 XvtError：job.json 缺失时 load_job 抛 UserInputError，
        # 而这里是失败路径上的尽力而为导航，绝不能再抛出遮蔽原始错误。
        return None


def _complete(arguments: argparse.Namespace, **data: object) -> None:
    event_sink = _event_sink(arguments)
    event_sink(create_event(EventType.CLI_COMPLETED, command=arguments.command, **data))


def _human_review_waiting(job: Job) -> bool:
    stages = getattr(job, "stages", None)
    if not isinstance(stages, dict):
        return False
    qa = stages.get(StageName.SUBTITLE_QA)
    return bool(qa and qa.status is StageStatus.AWAITING_INPUT) or semantic_review_waiting(job)


def _print_recovery_navigation(
    job_file: str | Path,
    *,
    labels: dict[str, str] = _EN_RECOVERY_LABELS,
    reason_prefix: str = "recovery: ",
    fallback_reason: str | None = None,
) -> None:
    """打印恢复计划的原因与导航行。命令一律由 ``build_recovery_plan`` 单点拼装。

    ``labels`` / ``reason_prefix`` 只切方言：原子命令的输出是英文，``rebuild-source``
    这类中文输出的命令传 ``_ZH_RECOVERY_LABELS``。``fallback_reason`` 是计划算不出来
    时的兜底诊断——调用方手里已经有一句**确证**的诊断时传进来，免得只剩一条
    「再看 status」。
    """

    try:
        plan = build_recovery_plan(job_file)
    except (XvtError, OSError, RuntimeError, ValueError):
        if fallback_reason is not None:
            _print_safe(f"{reason_prefix}{fallback_reason}")
        _print_safe(f"next: xvt status {shlex.quote(str(job_file))}")
        return
    _print_safe(f"{reason_prefix}{plan.reason}")
    for line in _recovery_lines(plan, labels=labels, verbose=False):
        _print_safe(line)


# 普通模式下逐条展开的上限：条目多时刷屏没有意义，剩余的指向 --events-jsonl。
_BATCH_ITEM_NAVIGATION_LIMIT = 10


def _batch_item_navigation_lines(batch_file: str | Path) -> list[str]:
    """从已持久化的 batch.json 读出需要用户动手的条目导航。

    数据全部来自条目里已经算好的 `recovery_plan`，不重算恢复状态、不新增哈希。
    没有这一段时，普通模式只会打印 `next: xvt batch-continue`，而那条命令再跑一次
    仍然停在同一处——relink 之类真正的出口只存在于 JSONL 事件里，普通模式看不见。
    """

    try:
        data = json.loads(Path(batch_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []

    def _needs_attention(item: object) -> bool:
        if not isinstance(item, dict):
            return False
        return item.get("status") != "completed" or bool(item.get("verification"))

    flagged = [item for item in items if _needs_attention(item)]
    lines: list[str] = []
    for item in flagged[:_BATCH_ITEM_NAVIGATION_LIMIT]:
        verification = item.get("verification")
        status = item.get("status")
        label = f"{status} (degraded)" if status == "completed" and verification else status
        # 这一段里的每一个值都可能源自扫描到的文件名，一律经 _terminal_safe。
        lines.append(f"- {_terminal_safe(label)}: {_terminal_safe(item.get('input'))}")
        job_file = item.get("job_file")
        if isinstance(job_file, str):
            lines.append(f"  job: {_terminal_safe(job_file)}")
        error = item.get("error")
        if isinstance(error, str) and error:
            lines.append(f"  error: {_terminal_safe(error)}")
        plan = item.get("recovery_plan")
        if isinstance(plan, dict):
            reason = plan.get("reason")
            if isinstance(reason, str) and reason:
                lines.append(f"  恢复建议：{_terminal_safe(reason)}")
            for command in plan.get("prerequisite_commands") or []:
                lines.append(f"  before: {_terminal_safe(command)}")
            primary = plan.get("primary_command")
            if isinstance(primary, str) and primary:
                lines.append(f"  next: {_terminal_safe(primary)}")
            for command in plan.get("alternative_commands") or []:
                lines.append(f"  或：{_terminal_safe(command)}")
    remaining = len(flagged) - _BATCH_ITEM_NAVIGATION_LIMIT
    if remaining > 0:
        lines.append(f"... 另有 {remaining} 个条目需要处理，用 --events-jsonl 查看全量")
    return lines


def _waiting_exit_code(arguments: argparse.Namespace, status: str | None) -> ExitCode:
    """`awaiting_input` 的退出码：默认 0，显式 `--fail-on-waiting` 时 10。

    旗标唯一改变的是进程退出码：不发 `cli_failed`，不改 Job / batch 状态，
    不改事件流，不改 stdout 文本。`awaiting_input` 是 Agent 协议的正常成功路径
    （每一次 Agent 模式的 `run` 都会停在这里），所以默认必须保持 0。
    """

    if status == "awaiting_input" and getattr(arguments, "fail_on_waiting", False):
        return ExitCode.AWAITING_INPUT
    return ExitCode.OK


def _print_batch_result(result: BatchResult) -> None:
    print(result.batch_file)
    print(
        f"batch: {result.completed} completed, "
        f"{result.awaiting_input} awaiting input, {result.failed} failed"
    )
    for line in _batch_item_navigation_lines(result.batch_file):
        print(line)
    if result.status != "completed":
        # batch_file 来自 --output/CLI 参数，可带 CR/ESC；这条 next: 是人读导航行，必须转义。
        _print_safe(f"next: xvt batch-continue {shlex.quote(str(result.batch_file))}")


def _is_tty(stream: object) -> bool:
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return False
    try:
        return bool(isatty())
    except (OSError, ValueError):
        return False


def _deduplicable_waiting_reason(event_sink: object) -> str | None:
    """`[等待]` 走 sink 的流（stderr），`恢复建议：` 走 stdout：只有两条都落在同一块
    终端上时，重复才真的是重复。只重定向 stdout 的调用方（`xvt run > out.txt`）看不到
    stderr 那一行，此时再省掉 `恢复建议：`，文件里就一句原因都不剩。
    """

    reason = getattr(event_sink, "last_waiting_reason", None)
    if not isinstance(reason, str):
        return None
    if not (_is_tty(getattr(event_sink, "stream", None)) and _is_tty(sys.stdout)):
        return None
    return reason


def _print_workflow_result(result: object, *, printed_waiting_reason: str | None = None) -> None:
    """stdout 交付物摘要：Job → 视频 → 字幕 → 其他，避免扁平路径列表难读。

    `printed_waiting_reason` 是事件流里最近一条 `[等待]` 打过、且确认与本函数写向同一块
    终端的原因原文（见 `_deduplicable_waiting_reason`）；等待终态的 `恢复建议：` 与它
    逐字相同时跳过那一行，同一句话不在相邻两行里重复。
    """

    job_file = getattr(result, "job_file", None)
    artifacts = tuple(getattr(result, "artifacts", ()) or ())
    message = getattr(result, "message", None)
    status = getattr(result, "status", None)
    if job_file is not None:
        print(job_file)
        try:
            job = load_job(job_file)
            if resolve_target_language(job):
                _print_safe(f"翻译质量: {resolve_translation_quality(job)}")
        except (XvtError, OSError, ValueError):
            pass
    videos: list[Path] = []
    subtitles: list[Path] = []
    others: list[Path] = []
    for item in artifacts:
        path = Path(item)
        suffix = path.suffix.lower()
        name = path.name.lower()
        if "preview" in name:
            continue
        if suffix in _VIDEO_ARTIFACT_SUFFIXES:
            videos.append(path)
        elif suffix in _SUBTITLE_ARTIFACT_SUFFIXES:
            subtitles.append(path)
        else:
            others.append(path)
    # 这三段是带分节标题与两空格缩进的人读清单，不是「纯产物路径清单」那种机器契约
    # （README.md:213 的契约限定为无前缀、整行只有路径的 stdout 行；xargs 直接消费这里
    # 会把「视频:」当成一个参数）。机器消费者用 --events-jsonl 的 workflow_completed
    # 或上面第 1 行的裸 job_file。因此按人读行处理，统一转义控制字符。
    if videos:
        _print_safe("视频:")
        for path in videos:
            _print_safe(f"  {path}")
    if subtitles:
        _print_safe("字幕:")
        for path in subtitles:
            _print_safe(f"  {path}")
    if others:
        _print_safe("其他:")
        for path in others:
            _print_safe(f"  {path}")
    if status == "awaiting_input":
        try:
            plan = build_recovery_plan(job_file) if job_file is not None else None
        except (XvtError, OSError, RuntimeError, ValueError):
            plan = None
        if plan is not None:
            if plan.reason != printed_waiting_reason:
                _print_safe(f"恢复建议：{plan.reason}")
            # 先说「是什么问题」，再说「去改哪个文件」：reason 只给分类，具体是哪几句、
            # 错在哪此前只存在于报告 JSON 里，用户得自己打开才知道。
            for line in _semantic_issue_summary_lines(job_file, labels=_ZH_RECOVERY_LABELS):
                _print_safe(line)
            for line in _recovery_lines(plan, labels=_ZH_RECOVERY_LABELS, verbose=False):
                _print_safe(line)
        elif message:
            _print_safe(f"translation is awaiting input: {message}")


def _cmd_inspect(arguments: argparse.Namespace) -> int:
    result = inspect_input(arguments.input)
    if arguments.json:
        _print_json(result)
    else:
        # title 可能来自 yt-dlp 的远端元数据，控制字符由远端可控。
        _print_safe(f"{result['kind']}: {result.get('title') or result.get('path')}")
    return 0


def _cmd_doctor(arguments: argparse.Namespace) -> int:
    report = run_doctor(arguments.output)
    if arguments.json:
        _print_json(report)
    else:
        for check in report["checks"]:
            # message 里嵌着 --output 路径与 shutil.which 命中的可执行文件路径，外部可控。
            _print_safe(f"{check['status'].upper():4} {check['name']}: {check['message']}")
        print(f"overall: {report['status']}")
    # warn 的语义是「能跑，有建议」：退成非 0 就和 fail 没区别，脚本里也就没法区分
    # 「这台机器不行」和「这台机器可以，只是有一项降级」。
    return ExitCode.OK if report["status"] in {"pass", "warn"} else ExitCode.DEPENDENCY_ERROR


def _cmd_run(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    result = run_workflow(
        WorkflowOptions(
            input=arguments.input,
            output=arguments.output,
            engine=arguments.engine,
            language=arguments.language,
            subtitles=arguments.subtitles,
            source_strategy=arguments.source_strategy,
            align_subtitles=arguments.align_subtitles,
            minimum_alignment_confidence=arguments.min_alignment_confidence,
            allow_low_confidence_alignment=arguments.allow_low_confidence_alignment,
            cookies_from_browser=arguments.cookies_from_browser,
            proxy=arguments.proxy,
            youtube_subtitles=arguments.youtube_subtitles,
            subtitle_language=arguments.subtitle_language,
            allow_auto_subtitles=arguments.allow_auto_subtitles,
            translation_subtitles=arguments.translation_subtitles,
            target_language=arguments.target_language,
            translation_quality=arguments.translation_quality,
            provider=arguments.provider,
            base_url=arguments.base_url,
            model=arguments.model,
            api_key_env=arguments.api_key_env,
            batch_size=arguments.batch_size,
            max_retries=arguments.max_retries,
            timeout_seconds=arguments.timeout_seconds,
            glossary=arguments.glossary,
            translation_style=arguments.translation_style,
            segmentation_preset=arguments.segmentation_preset,
            burn=arguments.burn,
            burn_media=arguments.burn_media,
            burn_output=arguments.burn_output,
            hardware_encoding=not arguments.software,
            target_font=arguments.target_font,
            source_font=arguments.source_font,
            max_resolution=arguments.max_resolution,
        ),
        event_sink=event_sink,
    )
    if arguments.events_jsonl and result.status == "completed":
        _complete(
            arguments,
            job_file=str(result.job_file),
            artifacts=[str(path) for path in result.artifacts],
        )
    elif not arguments.events_jsonl:
        _print_workflow_result(
            result, printed_waiting_reason=_deduplicable_waiting_reason(event_sink)
        )
    return _waiting_exit_code(arguments, result.status)


def _cmd_batch(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    result = run_batch(
        arguments.input_directory,
        WorkflowOptions(
            input="",
            output=arguments.output,
            engine=arguments.engine,
            language=arguments.language,
            source_strategy=arguments.source_strategy,
            target_language=arguments.target_language,
            translation_quality=arguments.translation_quality,
            provider=arguments.provider,
            base_url=arguments.base_url,
            model=arguments.model,
            api_key_env=arguments.api_key_env,
            batch_size=arguments.batch_size,
            max_retries=arguments.max_retries,
            timeout_seconds=arguments.timeout_seconds,
            glossary=arguments.glossary,
            translation_style=arguments.translation_style,
            segmentation_preset=arguments.segmentation_preset,
            burn=arguments.burn,
            hardware_encoding=not arguments.software,
            target_font=arguments.target_font,
            source_font=arguments.source_font,
            max_resolution=arguments.max_resolution,
        ),
        recursive=arguments.recursive,
        event_sink=event_sink,
    )
    if arguments.events_jsonl:
        if result.status == "completed":
            _complete(arguments, batch_file=str(result.batch_file), status=result.status)
    else:
        _print_batch_result(result)
    # 6 优先于 10：有条目真的失败了是坏消息，压过「按设计停下等你」的中性消息。
    # _result_status 的分支顺序（failed/pending -> partial_failure）保证两者互斥。
    if result.status == "partial_failure":
        return ExitCode.PARTIAL_FAILURE
    return _waiting_exit_code(arguments, result.status)


def _cmd_batch_continue(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    result = continue_batch(arguments.batch_file, event_sink=event_sink)
    if arguments.events_jsonl:
        if result.status == "completed":
            _complete(arguments, batch_file=str(result.batch_file), status=result.status)
    else:
        _print_batch_result(result)
    # 6 优先于 10：有条目真的失败了是坏消息，压过「按设计停下等你」的中性消息。
    # _result_status 的分支顺序（failed/pending -> partial_failure）保证两者互斥。
    if result.status == "partial_failure":
        return ExitCode.PARTIAL_FAILURE
    return _waiting_exit_code(arguments, result.status)


def _cmd_status(arguments: argparse.Namespace) -> int:
    job = load_job(arguments.job_file)
    plan = build_recovery_plan(job)
    next_action = plan.primary_command or plan.reason
    if arguments.json:
        data = job.to_dict()
        data["next_action"] = next_action
        data["recovery_plan"] = plan.to_dict()
        _print_json(data)
    else:
        stages = ", ".join(
            f"{name}={_format_stage_status_for_display(job, name, record.status)}"
            for name, record in job.stages.items()
        )
        print(f"{job.id}: {stages}")
        _print_safe(f"recovery: {plan.category} - {plan.reason}")
        if plan.advance_steps:
            _print_safe(f"steps: {', '.join(plan.advance_steps)}")
        # 与等待终态同口径：status 是中断后的导航入口，没有理由比终态少给信息。
        for line in _semantic_issue_summary_lines(arguments.job_file, labels=_EN_RECOVERY_LABELS):
            _print_safe(line)
        for line in _recovery_lines(plan, labels=_EN_RECOVERY_LABELS, verbose=True):
            _print_safe(line)
        if not plan.primary_command and plan.category in {"manual_fix", "awaiting_input"}:
            # 仅在需要人工处理后回看导航时提示；complete/unrecoverable 不刷多余 hint。
            # 与恢复计划里的命令同口径用 shlex.quote：手拼双引号对带单引号、空格或
            # `$` 的路径会给出复制出来就不对的命令。
            quoted_job_file = shlex.quote(str(arguments.job_file))
            _print_safe(f"hint: re-check with xvt status {quoted_job_file} after repairs")
    return 0


def _cmd_verify(arguments: argparse.Namespace) -> int:
    report = verify_job(arguments.job_file)
    if arguments.json:
        _print_json(report)
    else:
        for artifact in report["artifacts"]:
            # message 会带上产物路径与校验失败原因，路径由 --output/CLI 参数决定。
            _print_safe(f"{artifact['status'].upper():4} {artifact['kind']}: {artifact['message']}")
        print(f"overall: {report['status']}")
    return ExitCode.OK if report["status"] == "pass" else ExitCode.VERIFY_FAILED


def _cmd_relink_burned_output(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    path = relink_burned_output(
        arguments.job_file,
        arguments.existing_video,
        event_sink=event_sink,
    )
    if arguments.events_jsonl:
        _complete(
            arguments,
            job_file=str(Path(arguments.job_file).expanduser().resolve()),
            artifacts=[str(path)],
        )
    else:
        _print_safe(f"已重新关联烧录成品: {path}")
    return 0


def _cmd_set_max_resolution(arguments: argparse.Namespace) -> int:
    change = set_max_resolution(arguments.job_file, arguments.max_resolution)
    width, height = change.output_dimensions
    if not change.written:
        # 未写入时持久化值原样保留；它不是 None 就必须说出来，否则 `none` 的 no-op 会被
        # 读成「已清除」。它对当前源是否生效按成品画幅是否小于源画幅判定。
        if change.max_resolution is None:
            print(f"成品画幅不变（{width}×{height}），未写入")
        elif change.output_dimensions == change.source_dimensions:
            print(
                f"当前持久化的上限 {change.max_resolution} 对当前源不生效，"
                f"成品画幅不变（{width}×{height}），未写入"
            )
        else:
            print(
                f"当前持久化的上限 {change.max_resolution} 保持不变，"
                f"成品画幅不变（{width}×{height}），未写入"
            )
        return 0
    if change.max_resolution is None:
        print(f"已清除成品画幅上限（成品画幅 {width}×{height}）")
    else:
        print(f"已设置成品短边上限: {change.max_resolution}（成品画幅 {width}×{height}）")
    quoted_job_file = shlex.quote(str(arguments.job_file))
    _print_safe(f"运行 xvt continue {quoted_job_file} 按新目标重烧")
    return 0


def _cmd_relink_source_media(arguments: argparse.Namespace) -> int:
    path = relink_source_media(arguments.job_file, arguments.new_media)
    if arguments.events_jsonl:
        # 只改 config.workflow.burn_media，没有 artifact 变动可报；新路径随 CLI 终态带出。
        _complete(
            arguments,
            job_file=str(Path(arguments.job_file).expanduser().resolve()),
            media=str(path),
        )
    else:
        _print_safe(f"已重新关联源媒体: {path}")
    return 0


def _cmd_resume(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    job = resume_job(arguments.job_file, event_sink=event_sink)
    waiting = _human_review_waiting(job)
    if arguments.events_jsonl:
        if not waiting:
            _complete(arguments, job_file=str(get_job_file(job)))
    else:
        print(get_job_file(job))
        if waiting:
            _print_recovery_navigation(get_job_file(job))
    return 0


def _cmd_rebuild_source(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    result = rebuild_source(
        arguments.job_file,
        strategy=arguments.strategy,
        cookies_from_browser=arguments.cookies_from_browser,
        proxy=arguments.proxy,
        event_sink=event_sink,
    )
    artifacts = [
        result.source_cues_path,
        result.source_srt_path,
        result.qa_path,
        result.selection_path,
    ]
    if arguments.events_jsonl:
        _complete(arguments, artifacts=[str(path) for path in artifacts])
    else:
        _print_safe(f"已使用 ASR 重建源字幕: {result.source_cues_path}")
        _print_safe(f"源字幕文件: {result.source_srt_path}")
        _print_safe(f"质量报告: {result.qa_path}")
        job = load_job(arguments.job_file)
        quoted_job_file = shlex.quote(str(Path(arguments.job_file).expanduser().resolve()))
        workflow_config = get_workflow_config(job)
        if workflow_config is not None:
            # 重建换掉了源时间轴，Job 里保留的已存译文可能已经套不回去——那时
            # `continue` 必然在映射处失败。当场给出恢复计划的真出口，别让用户先跑
            # 一次注定失败的命令才发现。谓词与 status / continue 是同一份实现。
            blocker = pending_translation_import_blocker(job, workflow_config)
            if blocker is None:
                _print_safe(f"继续任务: xvt continue {quoted_job_file}")
            else:
                _print_recovery_navigation(
                    arguments.job_file,
                    labels=_ZH_RECOVERY_LABELS,
                    reason_prefix="恢复建议：",
                    fallback_reason=blocker,
                )
        else:
            target_language = resolve_target_language(job)
            if target_language:
                _print_safe(
                    f"继续翻译: xvt translate {quoted_job_file} "
                    f"--target-language {shlex.quote(target_language)}"
                )
    return 0


def _cmd_continue(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    if arguments.acknowledge_subtitle_review or arguments.acknowledge_translation_review:
        # 确认记录（改 config、复位 stage）写在 continue_workflow 之前，而它入口的五道拒绝
        # （本地源身份、E16、T7、转写腿补不回、渲染腿 media_info 补不回）在确认记录之后才判：
        # 先用同一份判定预判，拒绝时确认记录不写。两种确认分别把字幕 QA
        # （--acknowledge-subtitle-review）与 TRANSLATE 阶段（--acknowledge-translation-review）
        # 从等待 / 失败复位为 PENDING，都不改变前四道判定的输入（源身份、剩余工作、E16 标记、
        # 源侧修订、源 cue / 源 SRT / 源选择 / media_info 的登记）。第五道还读推进计划，确认会
        # 改变计划，但结论不变：确认只把等待推进到 render（译文侧收尾），而 render 同样需要
        # media_info，确认前后计划都含 burn 以外的步骤，预判与随后的判定仍等价。
        # 没有 workflow 配置的原子 Job 跳过预判、保持现状：先写确认记录，再由
        # continue_workflow 报「没有 workflow」。
        job_path = Path(arguments.job_file).expanduser().resolve()
        job = load_job(job_path)
        workflow = get_workflow_config(job)
        if workflow is not None:
            continue_entry_check(job, workflow, job_path)
    if arguments.acknowledge_subtitle_review:
        report_path = acknowledge_subtitle_review(arguments.job_file, event_sink=event_sink)
        if not arguments.events_jsonl:
            _print_safe(f"已确认字幕 QA 复核报告: {report_path}", file=sys.stderr)
    if arguments.acknowledge_translation_review:
        report_path = acknowledge_translation_review(arguments.job_file, event_sink=event_sink)
        if not arguments.events_jsonl:
            _print_safe(f"已确认译文语义复核报告: {report_path}", file=sys.stderr)
    result = continue_workflow(
        arguments.job_file,
        cookies_from_browser=arguments.cookies_from_browser,
        proxy=arguments.proxy,
        event_sink=event_sink,
    )
    if arguments.events_jsonl and result.status == "completed":
        _complete(
            arguments,
            job_file=str(result.job_file),
            artifacts=[str(path) for path in result.artifacts],
        )
    elif not arguments.events_jsonl:
        _print_workflow_result(
            result, printed_waiting_reason=_deduplicable_waiting_reason(event_sink)
        )
    return _waiting_exit_code(arguments, result.status)


def _cmd_prepare_translation(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    path = prepare_agent_translation(
        arguments.job_file,
        source_language=arguments.source_language,
        target_language=arguments.target_language,
        batch_size=arguments.batch_size,
        glossary=arguments.glossary,
        translation_style=arguments.translation_style,
        translation_quality=arguments.translation_quality,
        event_sink=event_sink,
    )
    if arguments.events_jsonl:
        _complete(arguments, artifacts=[str(path)])
    else:
        print(path)
    return 0


def _cmd_apply_translation(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    paths = apply_agent_translation(
        arguments.job_file,
        arguments.response_file,
        target_language=arguments.target_language,
        event_sink=event_sink,
    )
    job = load_job(arguments.job_file)
    if get_workflow_config(job) is None and resolve_translation_quality(job) == "polished":
        semantic = run_translation_semantic_review(
            arguments.job_file,
            event_sink=event_sink,
        )
        paths = semantic.paths
        job = load_job(arguments.job_file)
    waiting = _human_review_waiting(job)
    defer = bool(getattr(arguments, "_defer_cli_complete", False))
    if arguments.events_jsonl:
        if not waiting and not defer:
            _complete(arguments, artifacts=[str(path) for path in paths])
    elif not defer:
        for path in paths:
            print(path)
        if waiting:
            _print_recovery_navigation(arguments.job_file)
    return 0


def _cmd_import_translation(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    paths = apply_subtitle_translation(
        arguments.job_file,
        arguments.subtitle_file,
        target_language=arguments.target_language,
        event_sink=event_sink,
    )
    waiting = _human_review_waiting(load_job(arguments.job_file))
    if arguments.events_jsonl:
        if not waiting:
            _complete(arguments, artifacts=[str(path) for path in paths])
    else:
        for path in paths:
            print(path)
        if waiting:
            _print_recovery_navigation(arguments.job_file)
    return 0


def _cmd_drop_imported_translation(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    result = drop_imported_translation(arguments.job_file, event_sink=event_sink)
    if arguments.events_jsonl:
        # 本命令只移除登记与持久化目标，不产出任何文件；被放弃的来源与失效清单都
        # 已经由 artifact_invalidated / translation_import_dropped 带出。
        _complete(
            arguments,
            job_file=str(Path(arguments.job_file).expanduser().resolve()),
            artifacts=[],
        )
        return 0
    if result.retained_path is not None:
        _print_safe(f"已放弃 Job 内的导入译文副本: {result.retained_path}（文件保留在原处）")
    if result.translation_subtitles:
        _print_safe(f"已清除持久化目标中的译文字幕: {result.translation_subtitles}")
    # 计数说「移出登记」而不是「失效产物」：这一项里也含被放弃的导入译文本身，
    # 而且文件一个字节都没删，说成「失效 N 项产物」既重复了上面那行又讲重了。
    _print_safe(
        f"已移出 {len(result.invalidated_kinds)} 项 artifact 登记"
        "（含被放弃的导入译文本身）。Job 尚未完成：译文需要重新产出。"
    )
    # 「放弃」不等于「完成」：下一步是重新翻译，`--provider auto` 缺 API 配置时会停在
    # Agent 等待。导航一律由 build_recovery_plan 单点拼装，不在这里自己拼命令。
    _print_recovery_navigation(
        arguments.job_file,
        labels=_ZH_RECOVERY_LABELS,
        reason_prefix="下一步：",
    )
    return 0


def _cmd_drop_source_revisions(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    result = drop_source_revisions(arguments.job_file, event_sink=event_sink)
    if arguments.events_jsonl:
        # 只摘登记、不产出文件；被摘掉的 kind 与路径已由 artifact_invalidated 带出。
        _complete(
            arguments,
            job_file=str(Path(arguments.job_file).expanduser().resolve()),
            artifacts=[],
        )
        return 0
    for kind, path in result.dropped:
        _print_safe(f"已移出登记: {kind} {path}（文件保留在原处）")
    quoted_job_file = shlex.quote(str(Path(arguments.job_file).expanduser().resolve()))
    command = "continue" if result.workflow else "resume"
    # 不走 _print_recovery_navigation：放弃之后 status 对部分 Job 会回到既有的「可续跑」
    # 近似判断（可能报 unrecoverable，而 continue / resume 其实能走通），也不承诺一定能走通。
    _print_safe(
        f"下一步：xvt {command} {quoted_job_file} 重新生成源字幕，"
        "源侧修订会被回退，译文与全部下游随之失效；重新生成需要的输入（Job 内字幕副本、"
        "media.json、转写 checkpoint 或原始媒体）不全时会失败，此时只能从备份恢复。"
    )
    return 0


def _cmd_translate(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    result = run_translation(
        arguments.job_file,
        target_language=arguments.target_language,
        provider=arguments.provider,
        base_url=arguments.base_url,
        model=arguments.model,
        api_key_env=arguments.api_key_env,
        batch_size=arguments.batch_size,
        max_retries=arguments.max_retries,
        timeout_seconds=arguments.timeout_seconds,
        glossary=arguments.glossary,
        translation_style=arguments.translation_style,
        translation_quality=arguments.translation_quality,
        event_sink=event_sink,
    )
    if (
        result.mode != "agent"
        and resolve_translation_quality(load_job(arguments.job_file)) == "polished"
    ):
        job = load_job(arguments.job_file)
        if get_workflow_config(job) is not None:
            result = run_translation_polish(arguments.job_file, event_sink=event_sink)
        else:
            result = run_atomic_translation_polish(
                arguments.job_file,
                target_language=arguments.target_language,
                provider=arguments.provider,
                base_url=arguments.base_url,
                model=arguments.model,
                api_key_env=arguments.api_key_env,
                batch_size=arguments.batch_size,
                max_retries=arguments.max_retries,
                timeout_seconds=arguments.timeout_seconds,
                event_sink=event_sink,
            )
        if result.mode != "agent":
            job = load_job(arguments.job_file)
            workflow = get_workflow_config(job)
            semantic_config = workflow or WorkflowConfig(
                target_language=arguments.target_language,
                provider=arguments.provider,
                base_url=arguments.base_url,
                model=arguments.model,
                api_key_env=arguments.api_key_env,
                batch_size=arguments.batch_size,
                max_retries=arguments.max_retries,
                timeout_seconds=arguments.timeout_seconds,
                translation_policy=translation_policy_from_dict(
                    job.config.get("translation_policy")
                ),
                translation_quality="polished",
            )
            semantic = run_translation_semantic_review(
                arguments.job_file,
                config=semantic_config,
                event_sink=event_sink,
            )
            result = TranslationRunResult(
                semantic.mode,
                semantic.paths,
                semantic.fallback_reason,
            )
    try:
        job = load_job(arguments.job_file)
    except (XvtError, OSError):
        waiting = False
    else:
        waiting = _human_review_waiting(job)
    if arguments.events_jsonl:
        if not waiting:
            _complete(
                arguments,
                mode=result.mode,
                artifacts=[str(path) for path in result.paths],
            )
    else:
        if result.fallback_reason:
            _print_safe(
                f"translation provider unavailable ({result.fallback_reason}); using Agent mode"
            )
        print(f"mode: {result.mode}")
        for path in result.paths:
            print(path)
        if waiting:
            _print_recovery_navigation(arguments.job_file)
    return 0


def _cmd_polish_translation(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    result = run_translation_polish(
        arguments.job_file,
        provider=arguments.provider,
        base_url=arguments.base_url,
        model=arguments.model,
        api_key_env=arguments.api_key_env,
        batch_size=arguments.batch_size,
        max_retries=arguments.max_retries,
        timeout_seconds=arguments.timeout_seconds,
        event_sink=event_sink,
    )
    if arguments.events_jsonl:
        _complete(
            arguments,
            mode=result.mode,
            artifacts=[str(path) for path in result.paths],
        )
    else:
        if result.fallback_reason:
            _print_safe(
                f"translation provider unavailable ({result.fallback_reason}); using Agent mode"
            )
        print(f"mode: {result.mode}")
        for path in result.paths:
            print(path)
        if result.mode == "agent":
            # 润色落到 Agent 等待时也要给出下一步命令（`apply-polish-translation` →
            # `continue`），与 run / continue 的等待出口同一套恢复导航，不另造文案。
            _print_recovery_navigation(arguments.job_file)
    return 0


def _cmd_apply_polish_translation(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    paths = apply_agent_translation_polish(
        arguments.job_file,
        arguments.response_file,
        event_sink=event_sink,
    )
    defer = bool(getattr(arguments, "_defer_cli_complete", False))
    if arguments.events_jsonl:
        if not defer:
            _complete(arguments, artifacts=[str(path) for path in paths])
    elif not defer:
        for path in paths:
            print(path)
    return 0


def _cmd_apply_semantic_review(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    result = apply_agent_semantic_review(
        arguments.job_file,
        arguments.response_file,
        event_sink=event_sink,
    )
    defer = bool(getattr(arguments, "_defer_cli_complete", False))
    if arguments.events_jsonl:
        if not defer:
            _complete(
                arguments,
                status=result.status,
                artifacts=[str(path) for path in result.paths],
            )
    elif not defer:
        print(f"status: {result.status}")
        for path in result.paths:
            print(path)
    return 0


def _cmd_apply_translation_review_fixes(arguments: argparse.Namespace) -> int:
    if getattr(arguments, "check", False):
        result = preflight_translation_review_fixes(arguments.job_file, arguments.response_file)
        if not arguments.events_jsonl:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result["valid"]:
            details = "; ".join(
                f"cue {item['cue_id']}: {item['message']}" for item in result["blockers"]
            )
            raise UserInputError(
                f"translation review preflight failed; no changes saved; {details}"
            )
        if arguments.events_jsonl:
            _complete(arguments, preflight=result)
        return 0
    event_sink = _event_sink(arguments)
    paths = apply_translation_review_fixes(
        arguments.job_file,
        arguments.response_file,
        event_sink=event_sink,
    )
    defer = bool(getattr(arguments, "_defer_cli_complete", False))
    if arguments.events_jsonl:
        if not defer:
            _complete(arguments, artifacts=[str(path) for path in paths])
    elif not defer:
        for path in paths:
            print(path)
        _print_recovery_navigation(arguments.job_file)
    return 0


def _cmd_prepare_source_review(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    path = prepare_source_review(
        arguments.job_file,
        arguments.cue_ids,
        event_sink=event_sink,
    )
    paths = (path, path.with_suffix(".srt"))
    if arguments.events_jsonl:
        _complete(arguments, artifacts=[str(item) for item in paths])
    else:
        for item in paths:
            print(item)
        _print_safe(
            "next: xvt apply-source-review-fixes "
            f"{shlex.quote(str(arguments.job_file))} {shlex.quote(str(path))}"
        )
    return 0


def _print_source_revision_impact(result: SourceRevisionResult) -> None:
    """源文修订写盘之后的影响面摘要。

    这条命令不可逆：它失效译文、润色与全部下游，要重新付费翻译。此前人读输出只有四五行
    artifact 路径加一行导航，用户看不到自己刚改了几条 cue、失效了多少产物——代价最高的
    操作反而是说得最少的那个。

    措辞保持英文：本命令既有的人读输出（artifact 路径 + `recovery:` 导航）全是英文，
    往里插一段中文就是在一条命令的输出里现造一处中英混用。CLI 整体的语言统一是 E6 的
    范围，不在这里顺手半做。
    """

    shown = _format_cue_ids(result.changed_ids)
    _print_safe(f"revised {len(result.changed_ids)} source cue(s): {shown}")
    if result.invalidated_kinds:
        # 计数只含真的要重新产出的下游：就地替换掉的那几项不算损失（见
        # `SourceRevisionResult` 的 docstring）。
        kinds = ", ".join(result.invalidated_kinds)
        _print_safe(f"invalidated {len(result.invalidated_kinds)} downstream artifact(s): {kinds}")
    if result.retranslation_required:
        # 这句按 Job 有没有目标语言推导，不写死：纯源字幕 Job 本来没有译文产物，不该被
        # 告知要重新付费（判定理由见 `SourceRevisionResult` 的 docstring）。
        _print_safe("the translation is no longer valid; producing it again costs model calls")
    if result.qa_status == "needs_review":
        _print_safe("source subtitle QA needs human review; no source SRT was produced")


def _cmd_apply_source_review_fixes(arguments: argparse.Namespace) -> int:
    if getattr(arguments, "check", False):
        result = preflight_source_review_fixes(arguments.job_file, arguments.response_file)
        if not arguments.events_jsonl:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result["valid"]:
            details = "; ".join(
                f"cue {item['cue_id']}: {item['message']}" for item in result["blockers"]
            )
            # 与译文侧不同，这里**不能**说 "no changes saved"：源文修订真跑起来会照旧
            # 写盘、失效全部下游，最后才以 QA 失败告终。预检的意义正是在动手前说清这点。
            raise UserInputError(
                "source review preflight failed; applying it would still rewrite the job "
                f"and invalidate every downstream artifact; {details}"
            )
        if arguments.events_jsonl:
            _complete(arguments, preflight=result)
        return 0
    event_sink = _event_sink(arguments)
    result = apply_source_review_fixes(
        arguments.job_file,
        arguments.response_file,
        event_sink=event_sink,
    )
    if arguments.events_jsonl:
        if not getattr(arguments, "_defer_cli_complete", False):
            _complete(
                arguments,
                artifacts=[str(path) for path in result.paths],
                changed_cue_count=len(result.changed_ids),
                invalidated_kinds=list(result.invalidated_kinds),
                qa_status=result.qa_status,
                # 人读那四句与这里必须是同一组信号。`retranslation_required` 尤其不能只给
                # 人看：机器侧从 `invalidated_kinds` 推不出来——翻译还没开跑的目标语言 Job
                # 里一个译文 kind 都没有，但它照样要付一次翻译的钱。
                retranslation_required=result.retranslation_required,
            )
    else:
        for path in result.paths:
            print(path)
        _print_source_revision_impact(result)
        _print_recovery_navigation(arguments.job_file)
    return 0


def _cmd_acknowledge_translation_review(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    report_path = acknowledge_translation_review(
        arguments.job_file,
        event_sink=event_sink,
    )
    paths = (report_path,)
    if get_workflow_config(load_job(arguments.job_file)) is None:
        paths = (
            report_path,
            *complete_acknowledged_semantic_review(
                arguments.job_file,
                event_sink=event_sink,
            ),
        )
    if arguments.events_jsonl:
        _complete(arguments, artifacts=[str(path) for path in paths])
    else:
        for path in paths:
            print(path)
    return 0


def _cmd_build_translation_context(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    result = build_translation_context(
        arguments.job_file,
        export_glossary=arguments.export_glossary,
        event_sink=event_sink,
    )
    artifacts = [str(result.report_path)]
    if result.glossary_path is not None:
        artifacts.append(str(result.glossary_path))
    if arguments.events_jsonl:
        _complete(
            arguments,
            artifacts=artifacts,
            candidate_count=result.candidate_count,
            degraded_reason=result.degraded_reason,
            glossary_term_count=result.glossary_term_count,
        )
        return 0
    _print_safe(f"候选包: {result.report_path}")
    _print_safe(f"候选数: {result.candidate_count}")
    if result.degraded_reason is not None:
        # 降级不是失败：抽取器照既定契约放弃了专名候选并说明原因，退出码仍为 0。
        _print_safe(f"已降级: {result.degraded_reason}（未产出专名候选，仅形态类候选）")
    if result.glossary_path is not None:
        _print_safe(f"术语表骨架: {result.glossary_path}（{result.glossary_term_count} 条）")
        _print_safe("请逐条审核后再用 --glossary 传回；不需要在译文里保持原文的条目请删除。")
        if result.covered_skeleton_terms:
            # 这些条目是多词专名拆出来的部分。工具不替用户判断该留哪个（形态上
            # `Remote` 与 `Claude` 没有可检测的差别），但要把关系摆到眼前，否则它
            # 只存在于骨架 JSON 的 _covered_by 里等人翻。
            examples = "、".join(
                f"{source} ⊂ {phrase}" for source, phrase in result.covered_skeleton_terms[:2]
            )
            _print_safe(
                f"其中 {len(result.covered_skeleton_terms)} 条是多词专名的组成部分"
                f"（如 {examples}）；见 _covered_by，按需删除或改成整词条目。"
            )
    return 0


def _cmd_resegment_translation(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    result = resegment_translation(arguments.job_file, event_sink=event_sink)
    if arguments.events_jsonl:
        _complete(
            arguments,
            changed=result.changed,
            artifacts=[
                str(path)
                for path in (result.source_cues_path, result.report_path)
                if path is not None
            ],
        )
    elif not result.changed:
        print("没有译文 cue 超过硬显示阈值，任务未改动。")
    else:
        _print_safe(f"已重切源字幕: {result.source_cues_path}")
        _print_safe(f"审计报告: {result.report_path}")
        job = load_job(arguments.job_file)
        quoted_job_file = shlex.quote(str(arguments.job_file))
        if get_workflow_config(job) is not None:
            _print_safe(f"继续重翻译: xvt continue {quoted_job_file}")
        else:
            target_language = resolve_target_language(job)
            if target_language:
                _print_safe(
                    f"重新翻译: xvt translate {quoted_job_file} "
                    f"--target-language {shlex.quote(target_language)}"
                )
    return 0


def _cmd_retranslate_cues(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    result = retranslate_cues(
        arguments.job_file,
        cue_ids=tuple(arguments.cue_ids),
        target_language=arguments.target_language,
        provider=arguments.provider,
        base_url=arguments.base_url,
        model=arguments.model,
        api_key_env=arguments.api_key_env,
        max_retries=arguments.max_retries,
        timeout_seconds=arguments.timeout_seconds,
        event_sink=event_sink,
    )
    if arguments.events_jsonl:
        _complete(
            arguments,
            mode=result.mode,
            artifacts=[str(path) for path in result.paths],
        )
    else:
        print(f"mode: {result.mode}")
        for path in result.paths:
            print(path)
        if result.mode == "agent":
            cues = " ".join(f"--cue {cue_id}" for cue_id in arguments.cue_ids)
            print("完成 Agent 翻译后执行：")
            _print_safe(
                "xvt apply-cue-retranslation "
                f"{shlex.quote(str(arguments.job_file))} RESPONSE {cues} "
                f"--target-language {shlex.quote(arguments.target_language)}"
            )
        else:
            job = load_job(arguments.job_file)
            workflow = get_workflow_config(job)
            if workflow is not None and workflow.burn:
                _print_safe(f"继续烧录: xvt continue {shlex.quote(str(arguments.job_file))}")
    return 0


def _cmd_apply_cue_retranslation(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    paths = apply_cue_retranslation(
        arguments.job_file,
        arguments.response_file,
        cue_ids=tuple(arguments.cue_ids),
        target_language=arguments.target_language,
        event_sink=event_sink,
    )
    job = load_job(arguments.job_file)
    waiting = _human_review_waiting(job)
    if arguments.events_jsonl:
        if not waiting:
            _complete(arguments, artifacts=[str(path) for path in paths])
    else:
        for path in paths:
            print(path)
        if waiting:
            _print_recovery_navigation(arguments.job_file)
        elif (workflow := get_workflow_config(job)) is not None and workflow.burn:
            _print_safe(f"继续烧录: xvt continue {shlex.quote(str(arguments.job_file))}")
    return 0


def _cmd_preview(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    path = preview_translated_job(
        arguments.job_file,
        cue_id=arguments.cue,
        start_seconds=arguments.start,
        duration_seconds=arguments.duration,
        media=arguments.media,
        output=arguments.output,
        hardware_encoding=(None if arguments.software is None else False),
        target_font=arguments.target_font,
        source_font=arguments.source_font,
        max_resolution=arguments.max_resolution,
        event_sink=event_sink,
    )
    if arguments.events_jsonl:
        _complete(arguments, artifacts=[str(path)])
    else:
        print(path)
    return 0


# response JSON 的 task 字段路由表。两类 key 的真实来源不同：
# - source_review_fixes / translation_review_fixes：CLI 生成修订模板时写入 task，用户编辑后
#   原样提交，因此这两个 key 会真实命中（模板写入点见 xvt.pipeline.revision）。
# - semantic_review_only / semantic_review_and_repair / translate_and_polish：当前只出现在
#   CLI 生成的 manifest 里；Agent 回填响应契约
#   （skills/video-translate/references/translation-protocol.md）只要求 fingerprint + items，
#   不含 task 字段，所以协议一致的真实 Agent 响应走下面的 _STEP_ROUTES 步骤回退。保留这三个
#   key 只为前向兼容（用户手抄 manifest 的 task 字段时仍能命中）。
# 还有一类 task 有真实响应但无法自动路由（目标子命令需要 xvt apply 拿不到的参数），它们登记
# 在 _MANUAL_TASK_GUIDANCE 里换成可复制的手工命令提示，而不是落到「unknown task」。同一份
# 指引在步骤回退分支里也要能给出：retranslate_cues 的协议一致响应没有 task 字段，只能靠 Job
# 状态识别（见 _cmd_apply 的 cue-retranslation 分支）。
# 不变量：_MANUAL_TASK_GUIDANCE 与 _TASK_ROUTES 不得出现同名 key——同一个 task 既给手工指引
# 又自动路由是自相矛盾的，见 _assert_disjoint_task_tables()。
_TASK_ROUTES: dict[str, str] = {
    "source_review_fixes": "apply-source-review-fixes",
    "translation_review_fixes": "apply-translation-review-fixes",
    "semantic_review_only": "apply-semantic-review",
    "semantic_review_and_repair": "apply-semantic-review",
    "translate_and_polish": "apply-translation",
}

# 手工命令指引的共用正文：apply-cue-retranslation 必须显式收 --cue 与 --target-language，
# 而 xvt apply 的命令行里没有这两个参数，也不能从响应里安全地推出来。
# 事实口径：只有人类可读模式的 xvt retranslate-cues 会打印现成命令，--events-jsonl 模式不打
# 印，所以指引只能承诺 manifest 里有拼命令所需的字段，不能承诺「上一条命令已经打印过」。
# 源文修订后下游产物全部失效，没有可续跑的下一步：唯一的下一步是回头看 status。
# `_cmd_apply`（apply --continue）与 `main`（apply-source-review-fixes --continue）
# 共用这一句，两条误用路径不会给出互相矛盾的下一步。
_SOURCE_REVIEW_CONTINUE_HINT = (
    "--continue is not supported for source review fixes: source edits invalidate "
    "translation and downstream artifacts; apply the source review first, then run status"
)

_RETRANSLATE_CUES_MANUAL_COMMAND = (
    "applying one needs the cue ids and the target language as explicit arguments; run "
    "xvt apply-cue-retranslation JOB RESPONSE --cue ID [--cue ID ...] --target-language LANG "
    "instead — cue-retranslation-batches.json carries everything that command needs: "
    "batches[].items[].id are the cue ids and target_language is the language"
)

# 有响应但不可自动路由的 task。
_MANUAL_TASK_GUIDANCE: dict[str, str] = {
    "retranslate_cues": (
        f"xvt apply cannot route retranslate_cues responses: {_RETRANSLATE_CUES_MANUAL_COMMAND}"
    ),
}


def _assert_disjoint_task_tables() -> None:
    """同一个 task 不能既登记手工指引又登记自动路由：先命中的那张表会静默吃掉另一张。"""

    overlap = _MANUAL_TASK_GUIDANCE.keys() & _TASK_ROUTES.keys()
    if overlap:
        raise AssertionError(f"task appears in both routing tables: {sorted(overlap)}")


_assert_disjoint_task_tables()

# 步骤回退表。Agent 回填响应按协议不带 task 字段，绝大多数情况靠这里的下一步识别。
_STEP_ROUTES: dict[str, str] = {
    "await_agent_translation": "apply-translation",
    "await_agent_polish": "apply-polish-translation",
    "await_agent_semantic_review": "apply-semantic-review",
    "await_translation_review": "apply-translation-review-fixes",
}

# 刻意不进 _STEP_ROUTES 的等待步骤，以及不进的理由。原子重译现在是
# plan_advance_steps 的一个正式等待步骤（见 workflow.AWAIT_STEPS），但目标子命令
# apply-cue-retranslation 必须显式收 --cue 与 --target-language，而 xvt apply 的命令行
# 里没有这两个参数、也不能从响应里安全地推出来（理由见 docs/RECOVERY.md）。
# 这张表存在的意义是让「新增等待步骤」必须表态：要么进路由表，要么在这里写明理由，
# 否则守卫测试会红。
_UNROUTABLE_AWAIT_STEPS: frozenset[str] = frozenset({"await_cue_retranslation"})

# 人工修订 SRT 的固定命名形状。命名规则的唯一来源在 xvt.pipeline.revision（模板写入点与
# 回填校验点共用），这里只按同样的前缀与 fingerprint 长度派生形状正则，不再独立硬编码。
_SOURCE_REVIEW_SRT_NAME = re.compile(
    rf"^{re.escape(SOURCE_REVIEW_STEM_PREFIX)}[0-9a-f]{{{REVISION_FINGERPRINT_LENGTH}}}$"
)
_TRANSLATION_REVIEW_SRT_NAME = re.compile(
    rf"^{re.escape(TRANSLATION_REVIEW_STEM_PREFIX)}[0-9a-f]{{{REVISION_FINGERPRINT_LENGTH}}}$"
)


def _cmd_apply(arguments: argparse.Namespace) -> int:
    # 先在原 Namespace 上建 sink，路由副本才能继承它，让失败路径仍能取到恢复计划。
    _event_sink(arguments)
    response_path = Path(arguments.response_file)
    route = None
    job = None
    if response_path.suffix.lower() == ".srt":
        if _SOURCE_REVIEW_SRT_NAME.match(response_path.stem):
            route = "apply-source-review-fixes"
        elif _TRANSLATION_REVIEW_SRT_NAME.match(response_path.stem):
            route = "apply-translation-review-fixes"
    if route is None:
        # 读不出/解析不了都是用户输入错误（含把普通 SRT 当 response 喂进来），不能逃逸成
        # OSError/JSONDecodeError 被顶层归到 dependency_or_process。
        try:
            response_data = json.loads(response_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            # UnicodeDecodeError 是 ValueError 子类但不是 JSONDecodeError 子类：漏掉它，
            # 非 UTF-8 响应会逃逸成裸 codec 报错，分类也和 stage_failed 对不上。
            hint = (
                "convert it to UTF-8 first (for example "
                "iconv -f gb18030 -t utf-8 old.json > new.json); "
                if isinstance(error, UnicodeError)
                else ""
            )
            raise UserInputError(
                f"cannot read response file: {error}; {hint}"
                "xvt apply only accepts a JSON response file — "
                "for subtitle files (SRT etc.) use xvt import-translation"
            ) from error
        if not isinstance(response_data, dict):
            raise UserInputError("response file must contain a JSON object")

        task = response_data.get("task")
        if isinstance(task, str):
            guidance = _MANUAL_TASK_GUIDANCE.get(task)
            if guidance is not None:
                raise UserInputError(guidance)
            route = _TASK_ROUTES.get(task)
            if route is None:
                raise ValueError(f"unknown task in response file: {task}")
        else:
            job = load_job(arguments.job_file)
            if cue_retranslation_waiting(job):
                # 协议一致的重译响应不带 task，而 apply-cue-retranslation 不可自动路由，
                # 两条识别路径同时落空：此前这里报「no persisted workflow goal」或「job is
                # not awaiting Agent input」，与 TRANSLATE stage 明明在 awaiting_input 的
                # 事实直接冲突，用户无路可走。谓词与 planner / status 共用同一份严格实现，
                # 因此过期的残留 manifest 不会再把合法的润色回填顶掉。
                raise UserInputError(
                    "this job is awaiting a cue retranslation response, and per the Agent "
                    "protocol that response carries no task field: "
                    f"{_RETRANSLATE_CUES_MANUAL_COMMAND}"
                )
            workflow = get_workflow_config(job)
            if workflow is None:
                raise ValueError(
                    "response file has no task field, and this job has no persisted workflow goal; "
                    "run xvt status to see the explicit apply-* command for it"
                )
            steps = plan_advance_steps(job, workflow)
            route = _STEP_ROUTES.get(steps[0]) if steps else None
            if route is None:
                if valid_artifact_path(job, "cue_retranslation_batches") is not None:
                    # 宽松兜底：manifest 还在、checksum 也有效，但已经对不上当前译文
                    # （多半是回填后的残留，或升级后需要重建）。严格谓词在上面已经判假，
                    # 这里只能给出「重新生成 manifest」这条真正可执行的路径。
                    raise UserInputError(
                        "a cue retranslation manifest exists but no longer matches the current "
                        "translation (it was most likely already applied, or needs regenerating "
                        "after an upgrade); rerun xvt retranslate-cues to regenerate it, or "
                        f"{_RETRANSLATE_CUES_MANUAL_COMMAND}"
                    )
                raise ValueError(
                    "response file has no task field, and the job is not awaiting Agent input; "
                    "run xvt status to see the current next step"
                )

    # 不改写 command：cli_completed 与 cli_failed 都必须报用户实际执行的子命令名
    # （EVENTS.md 契约），否则同一次调用在成功与失败两条路径上报出两个身份。
    routed = argparse.Namespace(**vars(arguments))
    if route == "apply-translation":
        target_language = resolve_target_language(job or load_job(arguments.job_file))
        if target_language is None:
            raise ValueError("job has no target language configured")
        routed.target_language = target_language
    continue_after_apply = bool(getattr(arguments, "continue_after_apply", False))
    if getattr(arguments, "check", False):
        if route not in {"apply-translation-review-fixes", "apply-source-review-fixes"}:
            raise UserInputError(
                "--check only supports human review JSON/SRT (translation or source)"
            )
        if continue_after_apply:
            raise UserInputError("--check is read-only and cannot be combined with --continue")
    if continue_after_apply and route == "apply-source-review-fixes":
        raise UserInputError(_SOURCE_REVIEW_CONTINUE_HINT)
    if continue_after_apply:
        continuation_job = job or load_job(arguments.job_file)
        if get_workflow_config(continuation_job) is None:
            raise UserInputError(
                "--continue requires a persisted end-to-end workflow goal; "
                "apply the response without --continue, then run status"
            )
    if not continue_after_apply:
        return _COMMAND_DISPATCH[route](routed)
    routed._defer_cli_complete = True
    _COMMAND_DISPATCH[route](routed)
    # continuation 复制 apply 的 Namespace，因此 --fail-on-waiting 原样透传给
    # _cmd_continue 的 _waiting_exit_code：`apply --continue` 是 Agent 循环的主推进
    # 命令，没有这个旗标就没法在无人值守流水线里区分「跑完了」和「停在下一个等待」。
    continuation = argparse.Namespace(**vars(arguments))
    continuation.command = "apply"
    continuation.cookies_from_browser = None
    continuation.proxy = None
    continuation.acknowledge_subtitle_review = False
    continuation.acknowledge_translation_review = False
    return _cmd_continue(continuation)


def _cmd_burn(arguments: argparse.Namespace) -> int:
    event_sink = _event_sink(arguments)
    path = burn_translated_job(
        arguments.job_file,
        media=arguments.media,
        output=arguments.output,
        hardware_encoding=(None if arguments.software is None else False),
        cookies_from_browser=arguments.cookies_from_browser,
        proxy=arguments.proxy,
        target_font=arguments.target_font,
        source_font=arguments.source_font,
        max_resolution=arguments.max_resolution,
        event_sink=event_sink,
    )
    if arguments.events_jsonl:
        _complete(arguments, artifacts=[str(path)])
    else:
        print(path)
    return 0


_COMMAND_DISPATCH: dict[str, Callable[[argparse.Namespace], int]] = {
    "inspect": _cmd_inspect,
    "doctor": _cmd_doctor,
    "run": _cmd_run,
    "batch": _cmd_batch,
    "batch-continue": _cmd_batch_continue,
    "status": _cmd_status,
    "verify": _cmd_verify,
    "relink-burned-output": _cmd_relink_burned_output,
    "relink-source-media": _cmd_relink_source_media,
    "set-max-resolution": _cmd_set_max_resolution,
    "resume": _cmd_resume,
    "rebuild-source": _cmd_rebuild_source,
    "continue": _cmd_continue,
    "prepare-translation": _cmd_prepare_translation,
    "apply-translation": _cmd_apply_translation,
    "import-translation": _cmd_import_translation,
    "drop-imported-translation": _cmd_drop_imported_translation,
    "drop-source-revisions": _cmd_drop_source_revisions,
    "translate": _cmd_translate,
    "polish-translation": _cmd_polish_translation,
    "apply-polish-translation": _cmd_apply_polish_translation,
    "apply-semantic-review": _cmd_apply_semantic_review,
    "apply-translation-review-fixes": _cmd_apply_translation_review_fixes,
    "prepare-source-review": _cmd_prepare_source_review,
    "apply-source-review-fixes": _cmd_apply_source_review_fixes,
    "acknowledge-translation-review": _cmd_acknowledge_translation_review,
    "build-translation-context": _cmd_build_translation_context,
    "resegment-translation": _cmd_resegment_translation,
    "retranslate-cues": _cmd_retranslate_cues,
    "apply-cue-retranslation": _cmd_apply_cue_retranslation,
    "apply": _cmd_apply,
    "preview": _cmd_preview,
    "burn": _cmd_burn,
}


def _run_command(arguments: argparse.Namespace) -> int:
    handler = _COMMAND_DISPATCH.get(arguments.command)
    if handler is not None:
        return handler(arguments)
    return 0


# 会写入既有 Job 的子命令：在 CLI 入口取 Job 目录锁，保证独占执行。
# `run` 与 `batch` 每次创建全新 Job/batch 目录，创建路径无竞争；在途 `run` 与并发
# `continue` 的窗口将在 run 统一为 continue 特例后由同一锁点收口。
_JOB_MUTATING_COMMANDS = frozenset(
    {
        "apply",
        "continue",
        "relink-burned-output",
        "relink-source-media",
        "set-max-resolution",
        "resume",
        "rebuild-source",
        "translate",
        "polish-translation",
        "apply-polish-translation",
        "apply-semantic-review",
        "apply-translation-review-fixes",
        "prepare-source-review",
        "apply-source-review-fixes",
        "acknowledge-translation-review",
        "prepare-translation",
        "apply-translation",
        "import-translation",
        "drop-imported-translation",
        "drop-source-revisions",
        "retranslate-cues",
        "apply-cue-retranslation",
        "resegment-translation",
        "build-translation-context",
        "preview",
        "burn",
    }
)


# 本地源媒体身份（docs/LOCAL_SOURCE_CLI_GATE_PLAN.md）：每条接收 Job 的命令必须在下面三张表
# 之一表态，三表互不相交、并集等于全集（tests/test_cli_command_tables.py 强制）。
#
# 自守：命令自己在正确的位置判定（continue 只在有剩余工作时拒绝；resume / rebuild-source
# 额外核对 job.input；重新绑定排在 E16 / T7 之后），门不重复判定，也复刻不了这些语义。
_SOURCE_IDENTITY_SELF_GUARDED_COMMANDS = frozenset({"continue", "resume", "rebuild-source"})
# 受限：消费源媒体或派生状态，源已变化时由 _enforce_local_source_identity 在分派之前拒绝。
_SOURCE_IDENTITY_GATED_COMMANDS = frozenset(
    {
        "apply",
        "apply-translation",
        "import-translation",
        "prepare-translation",
        "translate",
        "polish-translation",
        "apply-polish-translation",
        "apply-semantic-review",
        "retranslate-cues",
        "apply-cue-retranslation",
        "apply-translation-review-fixes",
        "apply-source-review-fixes",
        "resegment-translation",
        "set-max-resolution",
        "acknowledge-translation-review",
        "burn",
        "preview",
    }
)
# 豁免：只读（status、verify）；只摘登记（drop-*）；自身按内容 checksum 校验（relink-*）；
# 只产出不进任何指纹与 QA 的候选或待编辑模板（build-translation-context、
# prepare-source-review，随后真正写盘的 apply-source-review-fixes 仍受限）。
_SOURCE_IDENTITY_EXEMPT_COMMANDS = frozenset(
    {
        "status",
        "verify",
        "drop-imported-translation",
        "drop-source-revisions",
        "relink-burned-output",
        "relink-source-media",
        "build-translation-context",
        "prepare-source-review",
    }
)


def _hold_execution_locks(parsed: argparse.Namespace) -> None:
    if getattr(parsed, "check", False):
        return
    if parsed.command in _JOB_MUTATING_COMMANDS:
        hold_job_lock(parsed.job_file)
    elif parsed.command == "batch-continue":
        hold_batch_lock(parsed.batch_file)
    # `run` 与 `batch` 的锁在资源首次持久化点获取（pipeline.create_job 后 /
    # run_batch 写出 batch.json 前），同样挂在本命令的锁作用域上直至终态。


def _explicit_media_is_another_file(parsed: argparse.Namespace, job: Job) -> bool:
    """``burn`` / ``preview`` 显式传了 ``--media``、且**确定**不是源身份那个文件。

    按真值判断（与 ``burnin`` 的 ``if media:`` 同口径，``--media ""`` 视为没给）。用
    ``samefile`` 比较，大小写不同的路径、硬链接、符号链接、``~`` 都认作同一个文件；它判的是
    「同一个文件」，不是「同样的内容」。``samefile`` 出错（例如 ``--media`` 指向的文件不存在）
    时不豁免、照常判定（fail closed）。没有身份的旧 Job 与 ``job.input`` 比较。
    """

    media = getattr(parsed, "media", None)
    if parsed.command not in {"burn", "preview"} or not media:
        return False
    identity = registered_local_source_identity(job)
    target = identity["path"] if identity is not None else job.input
    try:
        return not os.path.samefile(Path(media).expanduser(), Path(target).expanduser())
    except (OSError, ValueError):
        return False


def _enforce_local_source_identity(
    parsed: argparse.Namespace,
) -> tuple[LocalSourceCheck, bytes] | None:
    """受限命令的本地源身份门：源已变化时在分派之前以 ``UserInputError`` 拒绝。

    在 ``_hold_execution_locks`` 之后、``_run_command`` 之前调用；严格只读，只做 ``stat`` 与
    哈希，不写盘（门里重新绑定会违反「拒绝时 Job 一个字节都不改」：门看不到命令内部还有
    哪些拒绝）。``job.json`` 读不出来时不出声，交给命令自己报原本的错。

    放行且命令返回后可能需要重新绑定时（未带 ``--check``、第 3 段判定内容相同），返回这次
    判定与此刻 ``job.json`` 的字节，交给 ``_rebind_after_command``；否则返回 ``None``。
    """

    if parsed.command not in _SOURCE_IDENTITY_GATED_COMMANDS:
        return None
    job_path = Path(parsed.job_file).expanduser()
    try:
        job = load_job(job_path)
    except (XvtError, OSError, ValueError):
        return None
    if _explicit_media_is_another_file(parsed, job):
        return None
    check = local_source_media_check(job)
    if check.reason is not None:
        # 先建 sink：失败输出与 continue 被拒时一致（人读模式有任务文件与恢复建议，
        # JSONL 的 cli_failed 带 recovery_plan）。
        _event_sink(parsed)
        raise UserInputError(check.reason)
    if getattr(parsed, "check", False) or check.rebind is None:
        return None
    try:
        return check, job_path.read_bytes()
    except OSError:
        return None


def _rebind_after_command(parsed: argparse.Namespace, gate: tuple[LocalSourceCheck, bytes]) -> None:
    """受限命令正常返回之后重新绑定本地源身份；只搭命令自己那次 ``job.json`` 写入的车。

    命令正常返回即没有拒绝（受限命令的拒绝都以异常出口），所以这里不违反「拒绝时 Job 一个
    字节都不改」。命令没写过 ``job.json`` 时不重新绑定：no-op 命令「未写入」的承诺照旧成立。
    必须重新 ``load_job``：命令可能已经改写了 Job，不能用门里那个旧对象覆盖。

    命令已经成功（JSONL 的 ``cli_completed`` 也已发出），重新绑定只是省掉下一次哈希，失败时
    静默放弃，不把成功的命令改报失败。``suppress`` 有意连 ``save_job`` 的写失败（磁盘满、没有
    权限）一起吞掉：原子替换写不成时 Job 本身不坏，最多残留一个 ``.job.json.tmp``，代价只是
    下一条命令再整读一遍源文件；改报失败反而会让一次调用出现两个终态。

    已知边界：重新绑定期间按 Ctrl-C，``KeyboardInterrupt`` 会落进 ``_execute`` 的中断分支，
    在 ``cli_completed`` 之后再发一条 interrupted 的 ``cli_failed``、退出码 130，成功的命令被
    报成中断。窗口很窄（不哈希，只有 ``stat``、两次读 ``job.json`` 与一次原子写），不处理。
    """

    check, before = gate
    job_path = Path(parsed.job_file).expanduser()
    with suppress(XvtError, OSError, ValueError):
        if job_path.read_bytes() == before:
            return
        rebind_local_source_identity(load_job(job_path), check)


# `--continue` 只有统一入口 xvt apply 支持；直接挂到 apply-* 上时 argparse 原生只会说
# 「unrecognized arguments」，用户看不出该往哪走。这里把这一种误用换成具体指引，
# 其余未知参数保持 argparse 的原文与退出码 2。
#
# 指引只能给 `xvt apply` 真的能路由过去的子命令：显式列出而不是按 `apply-` 前缀匹配，
# 否则 apply-cue-retranslation 这种 `_TASK_ROUTES` / `_STEP_ROUTES` 里根本没有、
# `_cmd_apply` 会当场拒绝的命令，也会被指到一条走不通的路上。
_APPLY_CONTINUE_ROUTABLE_COMMANDS = frozenset(
    {
        "apply-translation",
        "apply-polish-translation",
        "apply-semantic-review",
        "apply-translation-review-fixes",
    }
)
_APPLY_CONTINUE_HINT = (
    "--continue is only supported by the unified entry: xvt apply JOB_FILE RESPONSE_FILE --continue"
)


def _report_unrecognized_arguments(
    parser: argparse.ArgumentParser,
    parsed: argparse.Namespace,
    extras: Sequence[str],
) -> None:
    command = getattr(parsed, "command", None)
    if isinstance(command, str) and "--continue" in extras:
        if command == "apply-source-review-fixes":
            parser.error(_SOURCE_REVIEW_CONTINUE_HINT)
        if command in _APPLY_CONTINUE_ROUTABLE_COMMANDS:
            parser.error(_APPLY_CONTINUE_HINT)
    parser.error(f"unrecognized arguments: {' '.join(extras)}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments:
        parser.print_help()
        return 0

    parsed, extras = parser.parse_known_args(arguments)
    if extras:
        _report_unrecognized_arguments(parser, parsed, extras)
    with signal_scope(), lock_scope():
        return _execute(parsed)


def _execute(parsed: argparse.Namespace) -> int:
    try:
        _hold_execution_locks(parsed)
        source_gate = _enforce_local_source_identity(parsed)
        return_code = _run_command(parsed)
        if source_gate is not None:
            _rebind_after_command(parsed, source_gate)
        return return_code
    except (KeyboardInterrupt, CommandCancelled):
        sink = _event_sink(parsed)
        tracked_sink = sink if isinstance(sink, _TrackedEventSink) else None
        if tracked_sink and tracked_sink.job_file and tracked_sink.current_stage:
            interrupt_running_stage(
                tracked_sink.job_file,
                tracked_sink.current_stage,
                event_sink=sink,
            )
        recovery_plan = None if parsed.command == "preview" else _recovery_plan_for_sink(sink)
        batch_file = tracked_sink.batch_file if tracked_sink else None
        interruption_event = create_event(
            EventType.CLI_FAILED,
            command=parsed.command,
            **error_event_fields("interrupted", "interrupted by user"),
            **({"next_action": "rerun_preview"} if parsed.command == "preview" else {}),
            **(
                {
                    "batch_file": batch_file,
                    "next_action": f"xvt batch-continue {shlex.quote(batch_file)}",
                }
                if parsed.command in {"batch", "batch-continue"} and batch_file
                else {}
            ),
            **({"recovery_plan": recovery_plan.to_dict()} if recovery_plan else {}),
        )
        # Job / batch 中断状态已经尽力落盘；终端或 JSONL 管道关闭不能用新的 I/O
        # 异常覆盖原取消语义。只抑制普通 Exception，不吞二次 Ctrl-C 等控制流。
        with suppress(Exception):
            if getattr(parsed, "events_jsonl", False):
                sink(interruption_event)
                print("error: interrupted by user", file=sys.stderr)
            elif isinstance(sink, _HumanEventSink):
                if parsed.command == "preview":
                    sink.report_preview_interruption()
                else:
                    sink.report_interruption(recovery_plan)
        return ExitCode.TERMINATED if received_signal() == signal.SIGTERM else ExitCode.INTERRUPTED
    except (XvtError, OSError, RuntimeError, ValueError) as error:
        if isinstance(error, XvtError):
            category, return_code = error.category, error.exit_code
        elif isinstance(error, ValueError):
            category, return_code = "invalid_input", ExitCode.USER_ERROR
        elif isinstance(error, (CommandError, OSError)):
            category, return_code = "dependency_or_process", ExitCode.DEPENDENCY_ERROR
        else:
            category, return_code = "workflow", ExitCode.WORKFLOW_ERROR
        sink = getattr(parsed, "_event_sink_instance", None)
        recovery_plan = None
        if parsed.command != "preview" and sink:
            recovery_plan = _recovery_plan_for_sink(sink)
        failure_event = create_event(
            EventType.CLI_FAILED,
            command=parsed.command,
            **error_event_fields(category, str(error)),
            **(
                {"batch_file": sink.batch_file}
                if isinstance(sink, _TrackedEventSink) and sink.batch_file
                else {}
            ),
            **({"recovery_plan": recovery_plan.to_dict()} if recovery_plan else {}),
        )
        safe_message = str(failure_event.data["error"]["message"])
        if getattr(parsed, "events_jsonl", False):
            _event_sink(parsed)(failure_event)
            _print_safe(f"error: {safe_message}", file=sys.stderr)
        else:
            if isinstance(sink, _HumanEventSink):
                sink.report_failure(safe_message, recovery_plan)
            else:
                _print_safe(f"error: {safe_message}", file=sys.stderr)
        return return_code


if __name__ == "__main__":
    raise SystemExit(main())
