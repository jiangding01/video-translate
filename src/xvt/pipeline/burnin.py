"""短片段预览与正式烧录：复用同一 ASS 样式、码率与硬件回退逻辑。

`preview` 不进入持久化工作流目标，也不覆盖正式 artifact；`burn` 在媒体 QA
通过后登记 `burned_video` 与 `media_qa` artifact。
"""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from math import isfinite
from pathlib import Path
from urllib.parse import urlparse

from xvt.burn import burn_subtitles, recommended_video_bitrate
from xvt.config import DEFAULT_HARDWARE_ENCODING
from xvt.download import download_remote_media
from xvt.errors import UserInputError
from xvt.events import EventSink, EventType, create_event, job_event_fields
from xvt.job_store import get_job_directory, get_job_file, load_job
from xvt.media import MediaInfo, probe_media
from xvt.models import Cue, Job, StageName, StageStatus
from xvt.paths import assert_safe_output, protected_job_paths, resolve_absolute_output
from xvt.pipeline.common import (
    add_artifact,
    error_category,
    invalidate_preview_artifacts,
    load_cues,
    record_media_download_selection,
    required_glossary_terms,
    set_stage,
    write_json,
)
from xvt.pipeline.review import complete_qa_stage, review_gate_satisfied
from xvt.qa import check_subtitles
from xvt.recovery import atomic_translated_qa_rebuild_command, valid_artifact_path
from xvt.render import (
    AssStyleOptions,
    bilingual_ass_text,
    effective_dimensions,
    resolved_style_binding,
    save_bilingual_ass,
)
from xvt.segment import target_wrap_binding
from xvt.workflow_config import get_workflow_config

_WORKFLOW_QA_GATE_GUIDANCE = (
    "run `xvt status JOB` and `xvt continue JOB` to finish subtitle QA first; "
    "a needs_review report can be released with "
    "`xvt continue JOB --acknowledge-subtitle-review`"
)

# 原子 Job 没有持久化 workflow 目标，`xvt continue` 会直接以「job has no persisted
# workflow goal」失败，因此不能沿用 workflow 文案。原子链路上唯一能重算译文 QA 的
# 入口是重跑翻译；`--acknowledge-subtitle-review` 只挂在 `continue` 上，确认必须在
# 端到端 Job 上做。
_ATOMIC_QA_GATE_GUIDANCE = (
    "this job has no persisted workflow goal, so `xvt continue` does not apply; "
    "rerun `xvt translate JOB --target-language LANG` to regenerate the translation "
    "and its QA report, and fix the reported issues at the source; "
    "a needs_review report can only be acknowledged on an end-to-end job "
    "created by `xvt run`"
)


def _qa_gate_guidance(job: Job, *, rebuildable: bool = False) -> str:
    """按 Job 是否有持久化 workflow 目标给出实际可执行的恢复指引。

    ``rebuildable=True`` 只用于「报告缺失或 checksum 失效」这条产物缺口——此时 Job 内
    若还留着 checksum 有效的译文字幕，就能零 API 成本重建报告与渲染产物，门、`status`
    与 CLI 三处必须给同一条出口。报告存在且判定不放行（error / 未确认的 needs_review）
    时不适用：重建只会重新算出同一份阻断报告，真正的处置是修字幕或重跑翻译。
    """

    if get_workflow_config(job) is not None:
        return _WORKFLOW_QA_GATE_GUIDANCE
    rebuild = atomic_translated_qa_rebuild_command(job) if rebuildable else None
    if rebuild is None:
        return _ATOMIC_QA_GATE_GUIDANCE
    return (
        "this job has no persisted workflow goal, so `xvt continue` does not apply; "
        "the translated subtitles in this job are still checksum-valid, so "
        f"`{rebuild}` rebuilds the QA report and the rendered subtitles at zero "
        "translation-API cost (it registers those subtitles as an imported translation); "
        "rerun `xvt translate JOB --target-language LANG` instead when the translation "
        "itself needs to change; "
        "a needs_review report can only be acknowledged on an end-to-end job "
        "created by `xvt run`"
    )


def _assert_translated_qa_gate(job: Job, *, action: str) -> Path:
    """译文 QA 安全门：checksum 有效 + 报告放行判定通过，返回 translated_cues 路径。

    原子 `xvt burn` / `xvt preview` 直达 pipeline，不经 workflow 的
    `subtitle_qa_failure_guidance`，因此门必须落在这里。Fail-closed：没有逃生口，
    `needs_review` 的合法放行走既有 acknowledge 通道。
    """
    translated_path = valid_artifact_path(job, "translated_cues")
    qa_path = valid_artifact_path(job, "translated_subtitle_qa")
    if translated_path is None or qa_path is None:
        raise RuntimeError(
            f"{action} requires checksum-valid translated subtitles and QA report; "
            f"{_qa_gate_guidance(job, rebuildable=True)}"
        )
    try:
        qa_data = json.loads(qa_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise RuntimeError(f"translated subtitle QA report is not readable: {error}") from error
    if not review_gate_satisfied(job, qa_data):
        raise RuntimeError(
            f"translated subtitle QA must pass before {action} "
            f"(status={qa_data.get('status') if isinstance(qa_data, dict) else 'unknown'}); "
            f"{_qa_gate_guidance(job)}"
        )
    return translated_path


def _check_render_layout(
    job: Job,
    translated: list[Cue],
    media_info: MediaInfo,
    options: AssStyleOptions,
    event_sink: EventSink | None,
    *,
    persist: bool = True,
) -> None:
    report = check_subtitles(
        translated,
        require_translation=True,
        measure_layout=True,
        media_duration_ms=media_info.duration_ms,
        video_width=media_info.width,
        video_height=media_info.height,
        render_options=options,
        required_terms=required_glossary_terms(job),
    )
    if not persist:
        payload = asdict(report)
        payload["issues"] = list(payload["issues"])
        if not review_gate_satisfied(job, payload):
            raise UserInputError(
                "subtitle QA blocks rendering for the selected media/fonts; "
                "use the workflow media/fonts or fix the subtitles"
            )
        return
    path = get_job_directory(job) / "artifacts" / "qa-translated.json"
    write_json(path, asdict(report))
    add_artifact(job, "translated_subtitle_qa", path, event_sink)
    if not complete_qa_stage(job, report, event_sink):
        raise UserInputError(
            f"subtitle layout needs review for the current media/fonts; {_qa_gate_guidance(job)}"
        )


def _reusable_rendered_layout(
    job: Job,
    translated: list[Cue],
    render_info: MediaInfo,
    options: AssStyleOptions,
) -> Path | None:
    """工作流烧录腿能否原样复用渲染腿已产出的译文布局 QA 与双语 ASS。

    返回可复用的 `bilingual.ass` 路径；任一条件不成立返回 ``None``，烧录腿照旧
    重新测量并重新渲染（fail closed）。

    为什么可以复用：译文布局 QA 只由 cue 内容、画幅、ASS 样式、译文换行算法、媒体时长
    与术语表六项输入决定（`qa.check_subtitles`），同输入重算逐字相同（确定性报告，无
    时间戳）。复用要成立共有七项绑定，前六项对应这六项输入，第七项绑定 ASS 本身：

    - **cue 内容**：`translated` 来自 checksum 有效的 `translated_cues`，而
      `translated_subtitle_qa` / `bilingual_ass` 都在 `downstream_of(TRANSLATED_CUES)`
      的失效闭包里——译文一变，这两条登记当场被摘掉，这里就复用不到。
    - **画幅与 ASS 样式**：取自报告**自己**的 `layout` 块（`video_width` /
      `video_height` / `style_options` 自 Q4 起就落盘），因此是那份报告被测量时的
      真实输入，不是「现在的配置碰巧长这样」的推断。手改 `job.json` 字体也绕不过去。
      比对对象是**成品**画幅（`render_info`，源画幅经 `effective_dimensions` 折算），
      所以 `set-max-resolution` 改了上限之后，按旧画幅测出的报告当场复用不成立。
    - **实际字体与字号**：报告 `layout["resolved_style"]` 必须等于当前
      `render.resolved_style_binding()`。`style_options` 只记用户的显式覆盖，未指定时
      两台机器上它逐字节相同而真实字体一个是 Hiragino 一个是 Noto；这一项绑的是推导
      之后的输出，跨机换字体即拒绝复用。引入前的旧报告没有这个键，同样不复用。
    - **译文换行算法**：报告 `layout["wrap"]` 必须等于当前 `segment.target_wrap_binding()`。
      换行引入前的旧报告没有这个键，它量的是单行译文，而现在烧出去的是两行，一律不复用
      （fail closed），烧录腿照旧重测重渲。
    - **媒体时长**：报告没有记它，所以不推断**就地重判**——时长在整份报告里只影响
      `outside_media` 这一条（error 级），直接按本次烧录真正要用的 `render_info`
      重算一次，越界即拒绝复用；时长未知（0 / None）时同样拒绝，那时 `check_subtitles`
      的判定与报告里那次不可比。
    - **术语表**：两腿都调 `required_glossary_terms(job)`，同一个 Job 必然同值，
      且该判定与画幅、字体、媒体一概无关。
    - **磁盘上的 ASS**：前六项全部取自报告与当前配置，`bilingual_ass` 只经过
      `valid_artifact_path`，它只证明「文件与登记的 checksum 一致」。原子 `xvt burn`
      不走本判定，却会用本次实参的字体覆写 `artifacts/bilingual.ass` 并重新登记（H1），
      之后 checksum 恒有效、报告也没变，前六项全部成立而文件已不是渲染腿那一份。所以
      复用前把磁盘上的文本与 `render.bilingual_ass_text` 按当前 `translated`、画幅与
      `options` 重渲的结果逐字比较，不等、读不出或渲不出一律不复用。渲染代码升级而
      `wrap` 版本没升时，这一项同样拒绝复用。

    约束 4 不因复用而松动：`_assert_translated_qa_gate` 在本函数之前就已经对**同一份**
    报告跑过 `review_gate_satisfied`（与 `complete_qa_stage` 同口径），`failed` 或未确认
    的 `needs_review` 在那里就抛错了。复用只省掉一次**结论必然相同**的重算。

    刻意只复用 `pass` / `warning` 的报告，**已确认的 `needs_review` 不复用**（它照旧
    重测重渲）：那条路径上 `complete_qa_stage` 会按存档确认发 `subtitle_review_acknowledged`，
    复用会把这条留痕一起省掉——它是「这次放行依据哪条确认」的唯一事件证据，而布局确认
    恰恰是约束 4 点名要绑定的东西。省下的测量不值这笔。
    """

    if job.stages[StageName.SUBTITLE_QA].status is not StageStatus.SUCCEEDED:
        return None
    if job.stages[StageName.RENDER].status is not StageStatus.SUCCEEDED:
        return None
    qa_path = valid_artifact_path(job, "translated_subtitle_qa")
    ass_path = valid_artifact_path(job, "bilingual_ass")
    if qa_path is None or ass_path is None:
        return None
    try:
        report = json.loads(qa_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(report, dict) or report.get("status") not in {"pass", "warning"}:
        return None
    layout = report.get("layout")
    if not isinstance(layout, dict):
        return None
    # 测量失败回退过保守规则的报告不复用：那份结论是降级来的，重测有机会拿到真实行宽。
    if layout.get("measurement") != "measured":
        return None
    if (layout.get("video_width"), layout.get("video_height")) != (
        render_info.width,
        render_info.height,
    ):
        return None
    if layout.get("style_options") != asdict(options):
        return None
    if layout.get("wrap") != target_wrap_binding():
        return None
    # 实际生效的字体与字号：style_options 只记用户的显式覆盖，未指定时它在 macOS 与
    # Linux 上逐字节相同而真实字体是 Hiragino 与 Noto，行宽并不一样。旧报告没有这个键，
    # 取值 None 自然不等，于是一律重测重渲——fail closed，与 wrap 引入时同口径。
    if layout.get("resolved_style") != resolved_style_binding(
        translated, video_height=render_info.height, options=options
    ):
        return None
    if not render_info.duration_ms:
        return None
    if any(cue.start_ms < 0 or cue.end_ms > render_info.duration_ms for cue in translated):
        return None
    # 第七项：磁盘上的 ASS 必须就是当前配置现在会渲染出的那一份。前六项全部取自报告与
    # 当前配置，`valid_artifact_path` 只证明文件与登记的 checksum 一致——原子 `xvt burn`
    # 用别的字体覆写并重新登记 `bilingual.ass` 之后，这一条恒成立（H1）。
    try:
        on_disk = ass_path.read_text(encoding="utf-8")
        expected = bilingual_ass_text(
            translated,
            video_width=render_info.width,
            video_height=render_info.height,
            options=options,
        )
    except (OSError, UnicodeError, ValueError):
        return None
    if on_disk != expected:
        return None
    return ass_path


def _atomic_render_settings(
    job: Job,
    *,
    hardware_encoding: bool | None,
    target_font: str | None,
    source_font: str | None,
    max_resolution: int | None,
) -> tuple[bool, str | None, str | None, str | None, int | None]:
    """原子 preview / burn 共用的省略参数决议：显式参数优先，省略时沿用持久化目标。

    只沿用媒体、字体、编码与成品画幅上限四项；输出不沿用（原子命令不得覆写工作流的
    最终交付物）。上限省略时沿用持久化值，与工作流烧录腿同口径——否则在带上限的 Job
    上跑原子 `burn` / `preview` 会悄悄按原画出片。原子命令没有「显式清除上限」的写法，
    要按原画出片就用 `set-max-resolution JOB none` 改持久化目标。
    `burn_media` 只会是已解析的本地绝对路径或 None：写入点只有 `workflow.py` 的
    `persisted_config`（先 `expanduser().resolve()`）与 `relink-source-media`，
    所以这里不为 URL 形态另设分支。
    """
    workflow_config = get_workflow_config(job)
    if hardware_encoding is None:
        hardware_encoding = (
            workflow_config.hardware_encoding
            if workflow_config is not None
            else DEFAULT_HARDWARE_ENCODING
        )
    if target_font is None and workflow_config is not None:
        target_font = workflow_config.target_font
    if source_font is None and workflow_config is not None:
        source_font = workflow_config.source_font
    if max_resolution is None and workflow_config is not None:
        max_resolution = workflow_config.max_resolution
    configured_media = workflow_config.burn_media if workflow_config is not None else None
    return hardware_encoding, target_font, source_font, configured_media, max_resolution


def preview_translated_job(
    job_file: str | Path,
    *,
    cue_id: int | None = None,
    start_seconds: float | None = None,
    duration_seconds: float = 15,
    media: str | Path | None = None,
    output: str | Path | None = None,
    hardware_encoding: bool | None = None,
    target_font: str | None = None,
    source_font: str | None = None,
    max_resolution: int | None = None,
    event_sink: EventSink | None = None,
) -> Path:
    if cue_id is not None and start_seconds is not None:
        raise ValueError("--cue and --start cannot be used together")
    if cue_id is not None and cue_id < 1:
        raise ValueError("--cue must be a positive integer")
    if start_seconds is not None and (not isfinite(start_seconds) or start_seconds < 0):
        raise ValueError("--start must not be negative")
    if not isfinite(duration_seconds) or duration_seconds <= 0:
        raise ValueError("--duration must be positive")

    job = load_job(job_file)
    if job.config.get("input_kind") == "subtitle":
        raise ValueError("preview requires media input")
    translated_path = _assert_translated_qa_gate(job, action="preview")

    hardware_encoding, target_font, source_font, configured_media, max_resolution = (
        _atomic_render_settings(
            job,
            hardware_encoding=hardware_encoding,
            target_font=target_font,
            source_font=source_font,
            max_resolution=max_resolution,
        )
    )
    if media is not None:
        media_path = Path(media).expanduser()
    elif configured_media:
        media_path = Path(configured_media).expanduser()
    else:
        parsed = urlparse(job.input)
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            media_path = valid_artifact_path(job, "source_video")
            if media_path is None:
                raise ValueError(
                    "remote preview requires a checksum-valid source_video or explicit --media"
                )
        else:
            media_path = Path(job.input).expanduser()
    if not media_path.is_file():
        raise ValueError(f"video file does not exist: {media_path}")
    media_path = media_path.resolve()
    media_info = probe_media(media_path)
    if not media_info.has_video or not media_info.width or not media_info.height:
        raise ValueError("preview requires a video stream with known dimensions")
    # 成品画幅：布局 QA、ASS、码率与媒体 QA 都按它；源媒体只用于解码与时长。
    output_dimensions = effective_dimensions(media_info.width, media_info.height, max_resolution)
    scaled = output_dimensions != (media_info.width, media_info.height)
    output_width, output_height = output_dimensions
    render_info = replace(media_info, width=output_width, height=output_height)
    _check_render_layout(
        job,
        load_cues(translated_path),
        render_info,
        AssStyleOptions(target_font=target_font, source_font=source_font),
        event_sink,
        persist=False,
    )
    if media_info.duration_ms <= 0:
        raise ValueError("preview requires media with a known positive duration")

    translated = load_cues(translated_path)
    selected_cue = None
    if start_seconds is None:
        if cue_id is None:
            selected_cue = next((cue for cue in translated if cue.target_text), None)
            if selected_cue is None:
                raise ValueError("translated subtitles contain no previewable cues")
        else:
            selected_cue = next((cue for cue in translated if cue.id == cue_id), None)
            if selected_cue is None:
                raise ValueError(f"translated subtitles do not contain cue {cue_id}")

    requested_duration_ms = round(duration_seconds * 1000)
    if selected_cue is not None:
        preview_duration_ms = max(
            requested_duration_ms,
            selected_cue.end_ms - selected_cue.start_ms + 4000,
        )
        preview_duration_ms = min(preview_duration_ms, media_info.duration_ms)
        start_ms = max(selected_cue.start_ms - 2000, 0)
        end_ms = min(start_ms + preview_duration_ms, media_info.duration_ms)
        start_ms = max(end_ms - preview_duration_ms, 0)
    else:
        start_ms = round((start_seconds or 0) * 1000)
        if start_ms >= media_info.duration_ms:
            raise ValueError("--start must be before the end of the media")
        end_ms = min(start_ms + requested_duration_ms, media_info.duration_ms)

    preview_cues = [
        replace(
            cue,
            start_ms=max(cue.start_ms, start_ms) - start_ms,
            end_ms=min(cue.end_ms, end_ms) - start_ms,
        )
        for cue in translated
        if cue.start_ms < end_ms and cue.end_ms > start_ms and cue.target_text
    ]
    if not preview_cues:
        raise ValueError("preview range contains no translated subtitle cues")

    artifacts_directory = get_job_directory(job) / "artifacts"
    ass_path = artifacts_directory / "preview.ass"
    output_path = resolve_absolute_output(
        output if output is not None else artifacts_directory / "preview.mp4",
        label="preview output",
    )
    assert_safe_output(
        output_path,
        protected=protected_job_paths(
            job,
            media_path,
            writing_kind="preview_video",
            extra=(ass_path,),
        ),
        label="preview output",
    )
    invalidate_preview_artifacts(job)
    if event_sink:
        event_sink(
            create_event(
                EventType.PREVIEW_STARTED,
                **job_event_fields(job.id, get_job_file(job)),
                start_ms=start_ms,
                duration_ms=end_ms - start_ms,
            )
        )
    save_bilingual_ass(
        preview_cues,
        ass_path,
        video_width=output_width,
        video_height=output_height,
        options=AssStyleOptions(target_font=target_font, source_font=source_font),
    )
    add_artifact(job, "preview_ass", ass_path, event_sink)
    preview_path = burn_subtitles(
        media_path,
        ass_path,
        output_path,
        hardware_encoding=hardware_encoding,
        video_bitrate=recommended_video_bitrate(output_height),
        duration_ms=end_ms - start_ms,
        start_ms=start_ms,
        clip_duration_ms=end_ms - start_ms,
        output_dimensions=output_dimensions if scaled else None,
        progress_event_type=EventType.PREVIEW_PROGRESS,
        event_sink=event_sink,
    )
    preview_info = probe_media(preview_path)
    issues = []
    if not preview_info.has_video:
        issues.append("preview has no video stream")
    if media_info.has_audio and not preview_info.has_audio:
        issues.append("preview has no audio stream")
    elif preview_info.has_audio and preview_info.audio_codec != "aac":
        issues.append("preview audio codec is not AAC")
    if (preview_info.width, preview_info.height) != output_dimensions:
        issues.append(
            "preview dimensions differ from expected output dimensions"
            if scaled
            else "preview dimensions differ from source video"
        )
    if abs(preview_info.duration_ms - (end_ms - start_ms)) > 500:
        issues.append("preview duration differs by more than 500ms")
    if issues:
        raise RuntimeError(f"preview video failed media QA: {', '.join(issues)}")
    add_artifact(job, "preview_video", preview_path, event_sink)
    if event_sink:
        event_sink(
            create_event(
                EventType.PREVIEW_COMPLETED,
                **job_event_fields(job.id, get_job_file(job)),
                path=str(preview_path),
                start_ms=start_ms,
                duration_ms=end_ms - start_ms,
            )
        )
    return preview_path


def burn_translated_job(
    job_file: str | Path,
    *,
    media: str | Path | None = None,
    output: str | Path | None = None,
    hardware_encoding: bool | None = None,
    cookies_from_browser: str | None = None,
    proxy: str | None = None,
    target_font: str | None = None,
    source_font: str | None = None,
    persist_workflow_qa: bool = False,
    max_resolution: int | None = None,
    event_sink: EventSink | None = None,
) -> Path:
    job = load_job(job_file)
    if job.config.get("input_kind") == "subtitle":
        raise ValueError("burn-in requires media input")
    # QA 门必须先于远程媒体下载，避免为一个注定被拒的 Job 白下载整段视频。
    translated_cues_path = _assert_translated_qa_gate(job, action="burn-in")
    # 补下载只认**持久化**的上限，不认本次原子命令的显式值（审查 S2）：补下载得到的文件会被
    # 登记成 Job 持久的 `source_video`，`xvt burn JOB --max-resolution 720` 只是一次性覆盖；
    # 用显式值的话，之后 `continue` 按持久目标（例如不设上限）烧录时手里只剩 720p 的源，
    # 画质被悄悄降低。本次原子烧录照旧按显式值缩放；没有 workflow 的原子 Job 按原画补下载。
    persisted_workflow = get_workflow_config(job)
    persisted_max_resolution = (
        persisted_workflow.max_resolution if persisted_workflow is not None else None
    )
    hardware_encoding, target_font, source_font, configured_media, max_resolution = (
        _atomic_render_settings(
            job,
            hardware_encoding=hardware_encoding,
            target_font=target_font,
            source_font=source_font,
            max_resolution=max_resolution,
        )
    )
    current_stage = StageName.RENDER
    try:
        if media:
            media_path = Path(media).expanduser()
        elif configured_media:
            media_path = Path(configured_media).expanduser()
        else:
            parsed = urlparse(job.input)
            if parsed.scheme in {"http", "https"} and parsed.hostname:
                media_path = valid_artifact_path(job, "source_video")
                if media_path is None:
                    media_path = download_remote_media(
                        job.input,
                        get_job_directory(job) / "input" / "video",
                        cookies_from_browser=cookies_from_browser,
                        proxy=proxy,
                        event_sink=event_sink,
                        max_resolution=persisted_max_resolution,
                    )
                    add_artifact(job, "source_video", media_path, event_sink)
                    record_media_download_selection(job, media_path, event_sink)
            else:
                media_path = Path(job.input).expanduser()
        if not media_path.is_file():
            raise ValueError(f"video file does not exist: {media_path}")
        media_path = media_path.resolve()
        media_info = probe_media(media_path)
        if not media_info.has_video or not media_info.width or not media_info.height:
            raise ValueError("burn-in requires a video stream with known dimensions")
        # 成品画幅：布局 QA、ASS、复用判定、码率与媒体 QA 都按它；源媒体只用于解码与时长。
        # 工作流烧录腿传入持久化的上限，渲染腿经 `translation_qa_context` 按同一口径折算。
        output_dimensions = effective_dimensions(
            media_info.width, media_info.height, max_resolution
        )
        scaled = output_dimensions != (media_info.width, media_info.height)
        output_width, output_height = output_dimensions
        render_info = replace(media_info, width=output_width, height=output_height)

        translated = load_cues(translated_cues_path)
        style_options = AssStyleOptions(target_font=target_font, source_font=source_font)
        # 工作流烧录腿与译文渲染腿按同一份持久化目标跑同一份 cue：渲染腿刚测过的布局
        # QA 与刚写出的 ASS 可以原样复用，不必再做一次 libass 行宽测量。原子
        # `xvt burn` 不走这条（`persist_workflow_qa=False`）：它可以覆盖持久化目标之外
        # 的媒体与字体，必须按本次实参现场校验，而且它从不紧跟在渲染腿之后。
        reused_ass = (
            _reusable_rendered_layout(job, translated, render_info, style_options)
            if persist_workflow_qa
            else None
        )
        if reused_ass is None:
            _check_render_layout(
                job,
                translated,
                render_info,
                style_options,
                event_sink,
                persist=persist_workflow_qa,
            )
        # 路径校验放在 RENDER/BURN 记账之前，避免错误输出先留下半成品 stage 状态。
        artifacts_directory = get_job_directory(job) / "artifacts"
        ass_path = artifacts_directory / "bilingual.ass"
        output_path = resolve_absolute_output(
            output if output else artifacts_directory / "burned.mp4",
            label="burn output",
        )
        assert_safe_output(
            output_path,
            protected=protected_job_paths(
                job,
                media_path,
                writing_kind="burned_video",
                extra=(ass_path,),
            ),
            label="burn output",
        )

        if reused_ass is None:
            set_stage(job, current_stage, StageStatus.RUNNING, event_sink)
            ass_path = save_bilingual_ass(
                translated,
                ass_path,
                video_width=output_width,
                video_height=output_height,
                options=style_options,
            )
            add_artifact(job, "bilingual_ass", ass_path, event_sink)
            set_stage(job, current_stage, StageStatus.SUCCEEDED, event_sink)
        else:
            # 复用时 RENDER 已经是 SUCCEEDED，重新记账只会把同一个事实再说一遍。
            ass_path = reused_ass

        current_stage = StageName.BURN
        set_stage(job, current_stage, StageStatus.RUNNING, event_sink)
        burned_path = burn_subtitles(
            media_path,
            ass_path,
            output_path,
            hardware_encoding=hardware_encoding,
            video_bitrate=recommended_video_bitrate(output_height),
            duration_ms=media_info.duration_ms,
            output_dimensions=output_dimensions if scaled else None,
            event_sink=event_sink,
        )
        add_artifact(job, "burned_video", burned_path, event_sink)
        set_stage(job, current_stage, StageStatus.SUCCEEDED, event_sink)

        current_stage = StageName.MEDIA_QA
        set_stage(job, current_stage, StageStatus.RUNNING, event_sink)
        burned_info = probe_media(burned_path)
        duration_delta_ms = abs(burned_info.duration_ms - media_info.duration_ms)
        media_report = {
            "status": "pass",
            "video_codec": burned_info.video_codec,
            "audio_codec": burned_info.audio_codec,
            "duration_delta_ms": duration_delta_ms,
            "issues": [],
        }
        if not burned_info.has_video:
            media_report["issues"].append("output has no video stream")
        if media_info.has_audio and not burned_info.has_audio:
            media_report["issues"].append("output has no audio stream")
        elif burned_info.has_audio and burned_info.audio_codec != "aac":
            media_report["issues"].append("output audio codec is not AAC")
        if (burned_info.width, burned_info.height) != output_dimensions:
            media_report["issues"].append(
                "output dimensions differ from expected output dimensions"
                if scaled
                else "output dimensions differ from source video"
            )
        if duration_delta_ms > 500:
            media_report["issues"].append("output duration differs by more than 500ms")
        if media_report["issues"]:
            media_report["status"] = "failed"
        report_path = get_job_directory(job) / "artifacts" / "media-qa.json"
        write_json(report_path, media_report)
        add_artifact(job, "media_qa", report_path, event_sink)
        if media_report["status"] == "failed":
            raise RuntimeError("burned video failed media QA")
        set_stage(job, current_stage, StageStatus.SUCCEEDED, event_sink)
        return burned_path
    except UserInputError:
        # 输出路径冲突属于用户输入错误，不把当前 stage 记成 failed。
        raise
    except Exception as error:
        set_stage(
            job,
            current_stage,
            StageStatus.FAILED,
            event_sink,
            error=str(error),
            error_category=error_category(error),
        )
        raise
