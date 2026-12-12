# 项目交接说明

更新时间：2026-12-12（HEAD `abce62e`，`main`，工作树干净；写于 Claude Opus 5.5 会话）

2026-12-12 **E16 A 组：无声源转写失败后，`status` 不再推荐必然失败的命令；`rebuild-source` 在改动 Job 之前拒绝无声源。** 新增唯一只读谓词 `pipeline.common.source_no_audio_failure`（`NORMALIZE_AUDIO` FAILED、上游 `INSPECT` / `ACQUIRE` / `IMPORT_SUBTITLES` 都不 FAILED、`media_info` checksum 有效且 `has_audio is False`、非合成远程元数据），按 Job 状态判定、不读 error 文本，旧版本留下的 Job 也命中。`status` 在 `source_cues is None` 块内 T7 之后、`source_rebuild_requested` 之前命中即归 `manual_fix`、不给命令，原因点名源路径并附 `silent_source_exit_hint`（按配置点名实际生效的选项，出口一律新建 Job；转写入口报错逐字共用）。修掉：远程无声下载被推荐 `continue`、带字幕的 `rebuild-source` 遇无声源被反复推荐自己、本地无声失败原因不点名、`--source-strategy asr` 两步才到出口；`batch-continue` 汇总随之带上根因。`rebuild-source` 无转写 checkpoint 且源无音轨时以退出码 2 拒绝、不写盘。`continue` / `resume` 不加提前拒绝。新增 25 个测试（`tests/test_silent_source_status.py` 20 个、`SilentRebuildSourceTest` 5 个）。残留见下一步待办第 1 条。见 [方案](docs/E16_STATUS_SILENT_SOURCE_PLAN.md)、[恢复契约](docs/RECOVERY.md#无声源失败后的-status-与-rebuild-sourcee16-a-组)。

2026-11-29 **T7：源侧修订在源 cue 重新生成前先拒绝，新命令 `xvt drop-source-revisions JOB`。** 源 cue 有登记却丢失，而源文修订或重分段仍有效时，重新生成必然回退修订并重译。唯一只读谓词 `pipeline.common.source_revisions_at_risk` 命中时，`continue` / `resume` 以退出码 2 拒绝（Job 不改），`status` 归 `manual_fix`（块首、先判 E16），出口是放回备份或放弃命令（只摘两项登记，不删文件）；`rebuild-source` 与 `batch-continue` 零改动。放回备份要在放弃之前。残留：修订文件与记录一并丢失、只有译文人工修订时仍静默重新生成。29 条新测试，变异全杀，`/check` 一轮无高/中问题。见 [方案](docs/SOURCE_REVISION_REGEN_GUARD_PLAN.md)。

2026-11-29 **E16 PR-b：需要转写的本地 Job 遇无声源，在转写入口给可读报错。** `transcription/local._reject_silent_source` 在 `_normalize_audio` 调 ffmpeg 之前判定：`media_info` 与 source 同源（`path == str(source)`、非合成的 `format_name="remote"`）且 `has_audio` 为假时，拒绝前**现场 `probe_media` 复核**（`resume` / `continue` 读旧 `media.json`，用户可能换了文件），仍无音轨才抛 `UserInputError`（退出码 2）；复核失败不拦、不刷新 `media.json`。出口按 `job.config["subtitles"]` 分两种：没给源字幕提示新建 Job 加 `--subtitles`；给了则提示去掉 `--align-subtitles` / `--source-strategy asr` / `rebuild-source --strategy asr`。失败记在 `NORMALIZE_AUDIO`，`error_category=invalid_input`，本地 Job 的 `status` 归 `unrecoverable`。`media_info` 是 `_normalize_audio` 的 keyword-only 无默认参数。两轮 `/check`（第一轮 MEDIUM-1 两种文案、MEDIUM-2 复核已修，第二轮无问题），变异 9 + 5 个全被杀，新增 11 个用例。**残留（待决策）**：远程 Job 无声而下载闸门没拦时 `status` 仍推荐 `continue`；带字幕的 `rebuild-source --strategy asr` 遇无声源时 `status` 仍推荐它；`status` 原因文案不点出「没有音轨」；`run --source-strategy asr` 无 `--subtitles` 时两步才到出口。见 [方案](docs/E16_SILENT_DOWNLOAD_PLAN.md)、[恢复契约](docs/RECOVERY.md#转写入口的无声源拒绝e16-pr-b)。

2026-11-29 **E16 PR-a：远程直接下载拿到无声视频时 fail closed，并指出根因。** 成因有两种机制（[调研报告](docs/reviews/e16-silent-video-download-2026-11-29.md)）：格式清单没标注编码，yt-dlp 把纯视频流当成「视频+音频」而不合并音频；合并时丢弃音轨。修复前「平台字幕或源字幕加 `--burn`」会静默跑完、交出无声成品，需要转写的 Job 会失败但只给 ffmpeg stderr。**修法**：无 Cookie / 非 YouTube 的直接下载完成后，ffprobe 无音轨且 yt-dlp 清单确有音频格式（`_has_audio_format` 四条判据，第一条是 yt-dlp 判 `ba` 的谓词，能识别 HLS 音频组）就删文件、抛 `SourceAudioMissingError`（退出码 3，文案以 `[source-audio-missing]` 开头）；远程视频本身无声或预检失败时不拦。唯一只读谓词 `pipeline.common.source_audio_missing_failure`（任意 stage FAILED 且 error 带标记，下载失败可能记在 ACQUIRE 或 RENDER）：`status` 归 `manual_fix` 且不给命令，`continue` 在下载之前以退出码 3 拒绝，`batch-continue` 不推进、条目标为 failed。出口：手动下载带音轨视频，用本地文件新建 `run`（有字幕加 `--subtitles`），升级 yt-dlp 后仍需新建 Job。两轮 `/check` 通过，10 个变异全被杀。**残留**：原子 `burn` 补下载遇到后再跑仍重下一遍；`status` 插入点之前的少数分支可能推荐 `continue`（会被拒绝兜底）。见 [方案](docs/E16_SILENT_DOWNLOAD_PLAN.md)、[发现 E16](docs/REVIEW_FINDINGS_2026_11_01.md)、[恢复契约](docs/RECOVERY.md#下载到无声视频e16source_audio_missing)。

2026-11-29 **锁文件与 CI 的 uv 对齐：查出 0.2.0 发版漏跑 `uv lock`。** 原计划只把 CI 的 uv 从 0.12.1 升到本机 0.13.5，核实时 `uv lock --check` 报锁文件过期；`uv lock --dry-run` 显示唯一的解析变化是项目自身 `v0.1.1 -> v0.2.0`——发 0.2.0 时升了版本号没重新加锁，而 CI 不带 `--locked` 的 `uv sync` 每次在 runner 上悄悄补齐，CI 测的从来不是提交的那份锁。现在：用户本机 0.13.5 重新 `uv lock`（另有 `revision` 2→5、`upload_time`→`upload-time` 字段改名、`numpy` 与 7 个 `nvidia-*` 的冗余 marker 简化，`cuda-toolkit` 经 `uv export` 确认仅 Linux，故严格等价，无任何包版本 / hash / url 变化）、CI 的 uv 升到 0.13.5、`Sync dependencies` 改为 `uv sync --locked --extra dev`；AGENTS 发版流程补上 `uv lock`。本地开发者的 `uv sync` 刻意不加 `--locked`。方案见 [锁文件与 CI 的 uv 对齐方案](docs/CI_LOCK_UV_ALIGN_PLAN.md)。

2026-11-29 **CI 安装固定版本的 yt-dlp，离线格式选择测试在 CI 上真正运行。** E12 第二期的 `tests/test_format_selection_offline.py`（含 YouTube 多音轨只下到 360p 的回归守卫）此前在 CI 上恒为跳过，守卫只在本地生效。现在 `ci.yml` 在 `Install uv` 之后用 `uv tool install "yt-dlp==2026.11.23"` 安装并把 `uv tool dir --bin` 追加进 `GITHUB_PATH`，紧跟一步 `yt-dlp --version`；pytest 步骤设 `XVT_REQUIRE_YT_DLP=1`，找不到 yt-dlp 时这组测试失败而不是跳过，与 ass 滤镜、行宽测量两道能力断言同口径。yt-dlp 不进 `pyproject.toml` / `uv.lock`（它是运行时调用的外部 CLI）。本地两种分支（强制时失败、不强制时跳过）已验证；CI 侧只能由真实运行证实，验收标准是日志里这组测试为 PASSED 而非 SKIPPED。方案见 [CI 安装 yt-dlp 方案](docs/CI_YT_DLP_PLAN.md)。

2026-11-29 **E12 第二期：`--max-resolution` 同时限制下载，顺带修掉 YouTube 多音轨视频只下到 360p。** 探测、容量预检、直接下载三处的排序参数只由 `_format_sort_args` 生成（`-S lang,res[:N]`，按短边、不超过 N 优先、没有则选最小），预检原来不带 `-S`，现已对齐。选择器由 `_video_format_selector(url)` 给出：YouTube 用 `bv+ba/b`（`lang` 只用于挑音轨），其他站点保留 `bv*+ba/b`；YouTube 判定只走公有 `is_youtube_url`。Cookie 双路径比较改为比较 `_quality_rank`，不设上限时与原来等价。转写 ACQUIRE 传入持久化上限，烧录补下载只用持久化上限（否则低清源会被登记成持久 `source_video`）。**已有 Job 的源不自动重下**：`set-max-resolution N` → 删 `input/` 下源视频 → `continue`（顺序不能换）；上限已持久化而源是原画时，删源视频加烧录成品再 `continue`；两条都已实测。`source.download.json` 字段不变，`reason` 在两侧都超上限时含义变为「更符合画质目标」。**CI 注意**：`tests/test_format_selection_offline.py` 用本机真实 yt-dlp，CI 未装会跳过，本地必跑。新增待决策 E16（纯视频流 `acodec` 缺省且另有分离音频时只下到无声视频）。两轮 `/check` 通过，15 个变异全部被杀。见 [方案](docs/MAX_RESOLUTION_DOWNLOAD_PLAN.md)、[验收发现 E12 / E15 / E16](docs/REVIEW_FINDINGS_2026_11_01.md)。

2026-11-29 **E12 PR-b：成品画幅上限可持久化，新命令 `xvt set-max-resolution JOB N|none`。** `run` / `batch` 新增 `--max-resolution N`（必须带 `--burn`），写入 `WorkflowConfig.max_resolution`，None 时 `job.json` 与 batch 文件都省略该键。烧录指纹只在上限非 None 时带 `max_resolution` 键，旧 Job 指纹逐字节不变（审查者用 main 与分支代码分别实算）；设置或改变上限会触发重烧。渲染腿、烧录腿与 H1 复用判定一律按成品有效画幅；`translation_source_media` 是源画幅的唯一取法，已 re-export 并由 `WorkflowReusesPipelineHelpersTest` 按对象身份钉住，PR-a 的互斥检查已删除。原子 `burn` / `preview` 省略时沿用持久化值，没有「单次清除」，只能 `set-max-resolution JOB none`。`set-max-resolution` 只写一个字段、只适用 `burn=True` 的 workflow Job，成品画幅不变不写入并如实提示，取不到源画幅退出码 2；写入后 `continue` 重测重烧，遇 review 停下（`status` 报 `manual_fix`），用 `continue --acknowledge-subtitle-review` 确认。**回滚注意**：设过上限的 batch 文件旧代码加载会 `TypeError`，需手工删 `workflow.max_resolution` 键。已知：码率按高度选、竖屏偏高（既有行为）；下载侧上限是第二期。`/check` 两轮通过；14 个变异杀 12、2 个等价；e2e 的 `qa-translated.json` 与成品都是 1280×720。见 [方案](docs/MAX_RESOLUTION_PLAN.md)、[恢复契约](docs/RECOVERY.md#成品画幅上限max-resolution与-set-max-resolution)。

2026-11-29 **E12 PR-a：原子 `burn` / `preview` 新增 `--max-resolution N`（成品短边上限）。** N 为 144–4320 的偶数，否则退出码 2；只缩小、等比、只限成品，下载仍按原画。`render.effective_dimensions` 是有效画幅的唯一口径，布局 QA、ASS、码率、媒体 QA 都按它算，滤镜链先 `scale=W:H` 再 `ass`；缩放时媒体 QA 文案为 `output dimensions differ from expected output dimensions`。工作流烧录腿零变化，`persist_workflow_qa` 与 `max_resolution` 在入口互斥 fail closed。**已知限制**：缩放后画幅上的 review 级布局问题直接拒绝、无确认入口（确认绑定画幅，已确认的 Job 缩放必被拒）；端到端 Job 上得到的是导出副本，`burned_video` 改指、Job 回 `retryable`，`continue` 重烧原画；省略 `--output` 会覆写全尺寸 `burned.mp4`（README 提示，不进共享 help）。不改 schema，协议快照零 diff。两轮 `/check` 通过；红先只能得到 `TypeError`，改用 12 个定点变异（审查者另做 8 个）全部 `AssertionError` 变红；e2e 3840×2160 加上限 720 得 1280×720、字号 22。见 [方案](docs/MAX_RESOLUTION_PLAN.md)、[验收发现 E12](docs/REVIEW_FINDINGS_2026_11_01.md)。

2026-11-29 **T2：原子 `xvt burn` 省略参数时沿用 Job 持久化的媒体、字体与编码，与 `preview` 同口径。** 此前 `run --burn --target-font X` 之后再跑 `xvt burn JOB` 会把字体改回默认；`relink-source-media` 之后不带 `--media` 的 burn 一定找不到源媒体；持久化了 `burn_media` 的纯音频 Job 仍必须传 `--media`。现在两条命令共用 `_atomic_render_settings`：省略的媒体、字体、编码沿用持久化目标，显式参数覆盖；**输出不沿用**，省略 `--output` 仍写 `artifacts/burned.mp4`；原子 burn 仍不签发 v2 proof。`--help` 里 preview 与 burn 的四个参数补了回退说明，`--software` 共享文案改成对所有命令都成立的写法。**范围外残留**：原子 burn 之后再跑 `continue` 仍会重烧一次（没有 proof）。N1 现在只剩「显式换字体」一种触发。不改 schema 与事件，协议快照零 diff。两轮 `/check` 通过。见 [发现清单](docs/REVIEW_FINDINGS_2026_11_28.md)、[方案](docs/ATOMIC_BURN_SETTINGS_FALLBACK_PLAN.md)、[恢复契约](docs/RECOVERY.md)。

> 2026-11-02 及以前的日期条目、以及曾经逐字抄在这里的说明书五节，都已搬进 [HANDOFF 历史档案](docs/HANDOFF_ARCHIVE.md)。档案按日期倒序保留原文，**只供 `rg` / `grep` 考古，不要整份读入上下文**；与 [README](README.md) / [架构说明](docs/ARCHITECTURE.md) 不一致时以那两份为准。
>
> **体量约定**：本文件 ≤ 200 行且 ≤ 32KB，单条日期条目 ≤ 2KB，超出就把最旧的条目滚进档案。实证过程、否决记录、复现数据写进 `docs/REVIEW_FINDINGS_*.md` 或对应专项方案，这里只留结论、影响和链接。由 `tests/test_handoff_budget.py` 强制。

## 当前快照

| 项目 | 状态 |
| --- | --- |
| 包名 | `xvt-video-translate` |
| CLI | `xvt` |
| 版本 | `0.2.0`（2026-10-17 发布） |
| Python | 3.11 及以上 |
| 当前主线 | 先完成字幕质量与自适应源字幕闭环，再评估 App |
| Job schema | v1（端到端目标为可选 `config.workflow` / `WorkflowConfig`） |
| 自动化测试 | 1428 个测试、582 个子测试，全部通过（2026-12-12） |
| 静态检查 | Ruff lint 和 formatter 通过 |
| 打包 | wheel 和 source distribution 已验证 |
| CI | GitHub Actions（ubuntu + macos × Python 3.11/3.13 矩阵）跑 ruff、pytest、CLI 冒烟与 `uv build` |
| Git | 功能修改使用 `feat/` 开发分支（早期为 `codex/`），Review 通过后以 PR 合并 `main` |
| 默认 CLI 路径 | `run` → `status` → `continue`（批处理 `batch` / `batch-continue`） |

当前代码可以完成本地视频或 YouTube 视频的转写、翻译、双语字幕生成和可选烧录。端到端流程收敛到 `xvt run`；中断后先 `xvt status` 查看 `recovery_plan` / `advance_steps`，再 `xvt continue` 按持久化目标补齐。翻译与烧录推进与 status 共用 `plan_advance_steps`。由 `run` / `continue` 按持久化目标完成的烧录写入 checksum 保护的 `version=2` burn proof，绑定烧录 fingerprint、`burned_video` checksum 和实际源媒体内容 checksum；高级原子 `xvt burn` 不签发 workflow proof。仅有效 v2 proof 可让 `relink-burned-output` 重新关联已移动成品。若其余静态条件满足但已登记成品缺失或 checksum 失效，`status` 返回 `awaiting_input`，首选重新关联占位命令、备选显式 `continue` 重烧；这只表示成品可能可重新关联，执行时仍会校验实际源媒体内容。`batch-continue` 停在该状态，不自动重烧。旧/legacy fingerprint、媒体 QA/proof/fingerprint 无效仍为 `retryable`，只推荐重烧。

## 项目背景

这个项目要解决的是视频字幕翻译链路中最容易失控的三件事：时间轴、翻译上下文和最终显示质量。用户可以只提供视频，也可以同时提供源字幕、机翻字幕或译文字幕。系统需要识别哪些步骤可以跳过，并且始终以源 cue 的时间轴为准。

方案选择了 Python CLI 作为核心，原因是 FFmpeg、yt-dlp、Whisper 和字幕生态在 Python 中接入成本较低。Skill 只负责调用 CLI 或完成 Agent 翻译，不拥有时间轴和媒体处理逻辑。App 暂缓，未来只消费 `job.json` 和 JSONL 事件，不复制业务逻辑。

## 关键设计决定

1. CLI 是唯一业务内核。Skill 和未来 App 都只做调用与展示。
2. Python 继续作为当前实现语言。暂时没有迁移到 TypeScript 的收益，App 层可以使用 React 和 TypeScript。
3. 时间轴优先于翻译文本。任何翻译优化都必须保持 cue ID 和时间不变。
4. 单目标语言对应单 Job。多语言需求创建多个 Job，避免现在就改 schema 和 artifact 命名。
5. `resume` 和 `continue` 保持独立。一个处理转写 checkpoint，一个处理用户目标。
6. 平台字幕和用户字幕属于可跳过 ASR 的输入，不是 ASR 结果的附属品。
7. Agent 降级是明确的等待状态。缺少 API 配置时不能假装端到端任务已经完成。
8. 硬件编码回退只识别编码器错误。字幕文件、路径或滤镜错误必须原样失败。
9. 批处理只做串行编排；每个输入仍由独立 Job 和原有恢复计划负责状态与产物正确性。

## 已知限制

- 译文超硬显示阈值时，能按禁则切成最多 2 行的已由确定性换行自动放行（记 `target_wrapped` warning）；切不开或切完仍超的仍由 QA 阻断——`_KATAKANA_RUN` 落地后「片假名连续段整体放不下」也是切不开的一种（硬形态，刻意不退回按字切；真撞上频繁 review 时的退路写在 `segment.py` 该常量的注释里）。libass 像素驱动的二分换行与重译缩短未实现（方案见 [docs/TARGET_LINE_WRAP_PLAN.md](docs/TARGET_LINE_WRAP_PLAN.md)）。
- 新 Job 默认生成单遍语义组译文，也可显式选择 `--translation-quality polished`；Agent 主链真实 E2E 已通过，但默认切换仍需多样本质量与成本对照。
- `build-translation-context` 的确定性判据只对「句中普通名词小写」的拉丁语言成立：CJK 没有大小写形态、德语所有名词大写、源语言为 `auto` 时一律降级，只剩形态类候选（型号、产品名、缩写、代码标识符）。CJK 专名抽取要词法边界（分词器），与译文切分的词法边界是同一个卡点，归 Q7b 的模型腿。另外 `H.264` 这类「字母+点+数字」型号名抓不到（点后首字符是数字，不符合任何形态规则）。
- `rebuild-source` 只适用于有媒体的 Job；纯字幕 Job 的源字幕问题仍需人工修复。
- 高级命令 `retranslate-cues` 已与主翻译共用传输/结构重试和 retry 事件语义，但仍只在全部选定 cue 翻译完成后写最终响应；中途失败会重复请求该次命令中已成功的批次，因此不会提前发送意味着已持久化的 `translation_batch_completed`。端到端主翻译的逐批 checkpoint 不受影响。
- 回填失败后的等待保持已修复（契约见 [架构说明](docs/ARCHITECTURE.md) 的「Job 与 Artifact」：用户模式的 `apply-cue-retranslation` / `apply-translation` / `import-translation` 校验失败不改写 stage，`cue_retranslation_waiting` 另外接受 `failed` 以兜住 API 模式重译失败与历史 Job）。仍存在的限制：stage 语义不区分「重译失败」与「等待被放弃」，放弃一次已请求的重译没有专门命令，靠重跑 `retranslate-cues` 重建 manifest，或直接开一轮整轮翻译取代它（`prepare_agent_translation` 会移走重译 manifest，且在途整轮请求优先）。用户模式的回填错误也不在 Job 上留痕（只有命令行报错，stage 不记 `error`），排查要看命令输出而不是 `job.json`。等待期间 `TRANSLATE` stage 停在 `awaiting_input` / `failed` 是表象，不影响判定。
- 目录批处理当前串行执行，不支持后台队列、目录监控或每项不同参数；请求烧录时目录只能包含视频，音频和纯字幕输入必须拆成不烧录的独立批次。
- 不支持远程执行或多租户 Web 服务。
- 没有可视化校对界面和桌面 App。
- `continue` 只适用于带 `job.config.workflow` 的端到端 Job。旧 Job 继续使用原子命令。
- 字面花括号在渲染、导出和导入三侧已闭环（导入端按实际格式分叉，SRT/VTT 保留、ASS/SSA 剥除）。仍存在的边界：SRT/VTT 正文里 `{\…}` 形态的字面文本（`{\an8}`、`{\alpha}` 一类）与真覆盖标签无法区分，仍会被剥除，`{` 与 `\` 之间有空白也一样；SRT 文本里的字面 `\N` 仍被当作换行标签转换。

## 后续任务规划

### Q1-Q6.1：字幕质量与自适应源字幕

完整方案见 [字幕质量与自适应源字幕技术方案](docs/SUBTITLE_QUALITY_PLAN.md)。Q1–Q6.1 已按顺序全部完成：翻译传输可靠性 → 新 Job 自适应源字幕 → 已有 Job 源字幕重建 → 语义组翻译 → 可恢复字幕润色 → 语义校对与一次修复 → 人工修订与提示词加固；逐条完成记录见 [HANDOFF 历史档案](docs/HANDOFF_ARCHIVE.md)。polished Agent 主链真实 E2E 已通过，默认保持 `standard + faithful`。Q6.2 剩余的模型收敛实测需单独授权，已移出近期计划（见 [路线图](ROADMAP.md) 的「暂不规划」）。

关键兼容性决定：不新增 `StageName`，Job schema 继续为 v1；润色和语义校对通过 artifact、事件和现有 stage 的细分状态表达。旧 Job 缺少新配置时保持当前平台字幕/单遍翻译行为。GUI 延后到本方案完成真实 E2E 验收之后。

### R 系列：架构改进与工程加固

2026-08-02 的全量审查（基线 `ab28aff`）产出 [架构改进与工程加固技术方案](docs/ARCH_IMPROVEMENT_PLAN.md)，含 F1–F15 审查发现与 R1/R2/R3 分阶段任务。R1、R2 已全部完成，逐条记录见 [HANDOFF 历史档案](docs/HANDOFF_ARCHIVE.md)。

- **R3 进度**：R3.1 已收尾（Phase 1/2/4a/4b/4c 完成，四条链路共用 `run_provider_batches`；Phase 5 已关闭），R3.2 已取消，R3.3 保持待评估。结论、理由与重新立项的触发条件以 [路线图](ROADMAP.md) 和 [架构改进与工程加固技术方案](docs/ARCH_IMPROVEMENT_PLAN.md) 为准。

## 下一步待办（按建议顺序，每条可独立成 PR）

接手约定：按 AGENTS「迭代开发流程」八步走（`/think` 出方案存 `docs/` → 对抗审查 → 批准后开发 → `/check` 循环 → 更新文档 → 问过再提交 → 用户手动合并 → 拉取收尾）；每条一个 `feat/` 分支、串行开 PR；行为变化补测试且至少一条「不该红时不红」；改完同步 README / ARCHITECTURE / RECOVERY / CHANGELOG / 本文件，并全仓 `rg` 核旧口径残留。本文件受 `tests/test_handoff_budget.py` 守卫，新条目 ≤ 2KB、总量 ≤ 200 行 / 32KB。**头部「更新时间」那行一律写 `（HEAD <父提交>，main，工作树干净；写于 … 会话）`，即便改动要走 `feat/` 分支与 PR，也不要写「本条改动在 `feat/xxx` 上待合并」**：那是一个会变的未来状态，分支合并并删除后它当场过时，而没人会回头改——2026-10-23 至 24 这样连留了四条，每条都要事后补一次提交。父提交 hash 描述的是「这份文件所讲的代码基线」，是提交那一刻的事实，不会过时。

1. **E16 遗留待决策**（[方案](docs/E16_SILENT_DOWNLOAD_PLAN.md)，[A 组方案](docs/E16_STATUS_SILENT_SOURCE_PLAN.md)，[发现 E16](docs/REVIEW_FINDINGS_2026_11_01.md)）。PR-a、PR-b、A 组已完成；以下均不在已批准范围，需先决策：修法 (c)（探测到 E16 形状时只对这一次下载追加 `--audio-multistreams`）；原子 `burn` 补下载遇 E16 后再跑仍重下一遍；`status` 插入点之前的少数分支标记残留时可能推荐 `continue`（`continue` 拒绝兜底）；预检失败时不拦。A 组登记的残留：① 本地 Job 原位换源文件后 `continue` / `resume` 不刷新 `media.json`，会带着旧时长与画幅跑完（第二轮方案审查实验 o5 发现，既有问题，触及约束 1 / 4，需另行立项）；② `recovery.py` 源字幕 QA 有 error 时推荐 `rebuild-source` 的分支（约 1030–1045 行）用的 `_source_can_be_rebuilt` 不看音轨，理论上可能对无声源推荐它（现在 `rebuild-source` 会不改 Job 直接拒绝，危害小；实测未找到触发路径）；③「合成 `media_info` + `resume`」窄路径不被识别（推断）；④ 远程 Job 无可复用媒体时 `rebuild-source` 仍会先改 Job 再在 normalize 失败（`status` 已给对出口）。
2. **2026-11-28 审查：T2、T7 已完成，剩下待用户决策与暂缓项**（[发现清单](docs/REVIEW_FINDINGS_2026_11_28.md)；H1、M1、M2、L2、O1–O3、T1、T7、N2、L1、L3、T3–T5 已修，T2 部分已修，「原子 burn 后 `continue` 仍重烧一次」属范围外残留）。待用户决策：N1（`burn=False` 的 Job 被原子 burn 改写交付 ASS 后与 QA 报告不自洽，现在只剩显式换字体一种触发）、T6（`status` 加 `source_cues_checksum` 交叉核对，发现已被弄坏的在途 Job）、暂缓：O4、O5（`cli.py` 拆分）；O6 已定为不做。
3. **三行布局的行距**（观感，**落点已被实测推翻，重写如下；建议等 E2 的重测重渲在真实使用中跑过一轮**）。原落点「两种 Style 共用 `marginv=16`，只调样式参数」是在错误的机制理解上写的：双语不是两个事件，而是 `render.py` 里 `f"{target}\\N{{\\rSource}}{source}"` 的**单事件内换行**，`marginv` 只管整块距底边多远、`Source` 样式的 `marginv` 根本不参与定位。2026-11-01 用验收 Job 实渲四组证实：`marginv` 16→40 只让字幕整体上移、三行相对间距**一模一样**；缩小 `source_size` 反而让那道缝更窄（方向相反）。**真正能动它的只有在 `\N` 处插覆盖标签**（`\N{\fs<gap>}\h\N{\rSource}` 插一个小字号空行）。实渲标定：gap≈0.2×`target_size` 缝≈译文行距、0.3× 分组清晰、0.5× 过头像独立字幕；**用户 2026-11-01 表态不在意分组效果，取 0.2×**（4K 下 target_size=20 即 4），按比例算而非硬编码，但需再渲一组 1080p 确认小画幅成立。**连带代价**：要同步验证测量侧（`measure_bilingual_line_widths` 走另一处事件构造 `render.py:252`，插空行应不改行宽但须实测而非推断），且会让所有布局 QA 报告**再**失效一次——E2 刚失效过一次，建议等它的重测重渲在真实使用中跑过一轮再做。候选帧见会话临时目录（已失效，需要时按上述参数重渲）。
4. **A2：翻译侧预算按阅读单位计并在 prompt 解释口径**（ROADMAP 近期已立项，**协议变更**）。`translate.py:458/540` 的 `max_target_characters` 改用 `textwidth.reading_units` 口径并去掉或重审 `character_limit=18` 封顶；`translation_provider.py` 翻译 prompt v5→v6、polish v3→v4 向模型说明「标点不计、CJK 下 Latin 半字」并加 BaoCut 的双向表述（`Length is part of correctness` + 预算不压过语义）；按 AGENTS 第 8 条重生成协议快照 golden；CHANGELOG 写明在途 API checkpoint 重置。**前置条件（2026-11-01 重写）**：原写「先拿到『模型因预算过紧砍掉术语』的真实样本」，但实测 21 个历史 Job **带术语表的是 0 个**——从没用过 `--glossary`，而没有术语表就不可能产生「砍掉术语」的样本。所以这条不是「等样本出现」，是**除非开始用 `--glossary` 跑真实任务，否则验证不了**。顺带排除一个伪信号：1636 条中译 cue 的「中译/源文字符比」中位数 0.31、<0.25 的 322 条，看着像过度压缩，但中英字符密度本就差约 3 倍，这个分布分不出「合理意译」与「被预算砍了」，**不可用作证据**。
5. **先测量再决定的两条**（不要直接实现）：① 翻译响应「id 对但内容漂到邻句」的实际漂移率——BaoCut 用 `|源首词..源末词|` 引用标记检测，XVT 靠 id 对账抓不到。**2026-11-01 重写**：缺的不是数据而是**检测手段**。历史 Job 有 17 份可解析的译文响应（2246 条源 cue，结构统一为 `{items:[{id,text}]}`），但响应里**只有 id 与译文、没有任何可对账的冗余信息**；id 由协议保证永远正确，漂移发生在 text 内容里，工具手上没有能发现它的东西。所以要么先改协议加引用标记（协议变更），要么用推断性办法（长度偏离、相邻 cue 语义相似度）——而推断性办法本身要先验证有效性，否则统计出来的是噪声。**不要照原描述「写个只读脚本跑历史 Job」动手，那条路数据到位也走不通。** ② `duration_ms` 对译文质量有无贡献——BaoCut 实测去掉时间信息省 14% 输入；A/B 实测后再决定是否从 `TranslationItem` 去掉。
6. **Q7b：术语候选的模型推断腿（待真实需求触发）**。前置判读已完成（n=2 真实英语素材）：规则 D 召回两份都满（6/6、6/6）、**精度 6/8**，唯一误收落在一句读不通的 ASR 转写上；漏项全是**语义性**的——`Fable 5.1`（版本号不以字母开头，token 正则够不着）与 `medium` / `low` effort 档位名（普通词构成的产品术语，确定性判据必然排除）。**缺口是精度与语义、不是召回**，那正是模型腿的主场。对照的「CJK 分词器」路线已评估并否掉，见 [CJK 分词器评估](docs/reviews/cjk-tokenizer-evaluation-2026-11-01.md)：换行只要词边界、专名要命名实体标签，是两种能力两个依赖——中文侧唯一轻量选项 jieba 实测把 `舒适性` 标成人名且 2020 年起停维护，日文侧可靠标签要背 44–250MB 词典；该文 §6.2/§6.3 另记了换行腿（budoux 只做日文）的触发条件与 `TARGET_WRAP_VERSION` 绑定坑。**本条触发条件**：出现真实 CJK 源 Job 且需要 glossary 候选。届时新等待步骤必须先登记进 `workflow.AWAIT_STEPS`，再在 `cli._STEP_ROUTES` 与 `_UNROUTABLE_AWAIT_STEPS` 之一表态（`AwaitStepsCoverageTest` 用 AST 强制）。Q7c（接进翻译 prompt）照旧排最后，属协议变更。
7. **E11：MLX 模型下载做成它自己的阶段并带自己的进度**（同清单 E11，`待决策`）。`Fetching 4 files: 100%|…` 混在 `[进行中]` 输出里；已确认走 stderr（tqdm 默认），**不违反 `--events-jsonl` 的 stdout 契约**，只是观感。**`HF_HUB_DISABLE_PROGRESS_BARS=1` 一行关掉不是修**：下载发生在 `mlx_whisper.transcribe` 内部，而 `transcribe.py` 的心跳在那个调用之前就起了，下载 1.5GB 期间它打的是「转写音频（mlx）」——关掉等于把一处格式不一致换成一个错误的阶段标签加零进度细节。诚实的修法是接 `huggingface_hub` 的进度回调、给下载自己的阶段与进度事件（协议面新增事件类型）。
8. **E6：CLI 中英文混用两处**（同清单 E6，`待决策`）。一是外层中文、内层英文（`--check` 对不支持的模板报 `--check only supports …`，同屏的「任务失败」「恢复建议」都是中文），纯文案、随手可改；二是模型产出的 issue 语言不定（同一份语义校对报告里两条英文一条中文），要在 prompt 里固定语言，属协议面，**与 A2 一并做**。

## 接手步骤

> 待办首选入口是上一节；查「某条历史问题为什么没做」看 [2026-10-17 review 发现清单](docs/REVIEW_FINDINGS_2026_10_17.md)。

1. 阅读 [AGENTS.md](AGENTS.md)、[README.md](README.md)、[架构说明](docs/ARCHITECTURE.md)、[恢复与回填契约](docs/RECOVERY.md)、[路线图](ROADMAP.md) 和 [贡献指南](CONTRIBUTING.md)。
2. 运行 `uv run --no-sync xvt --help`，确认命令面与本文一致。
3. 运行 Ruff 和全量测试，确认基线没有漂移。
4. 运行 `git status --short --branch -uall`，确认当前分支和 `origin/main` 的同步状态。
5. 从后续任务规划中选择一个小阶段，先提交方案和验收标准，再开始编码。
6. 修改完成后同步相关文档，并更新本文件的测试数量、当前限制和下一步。

基线验证命令：

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

真实 YouTube、API 和烧录验收不应默认执行。需要运行时，先确认公开测试素材、输出目录、网络权限和用户凭据，完成后只记录结论，不记录密钥、Cookie、代理凭据或个人文件路径。
