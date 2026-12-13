# 项目交接说明

更新时间：2026-12-13（HEAD `bd8613a`，`main`，工作树干净；写于 Claude Opus 5.5 会话）

2026-12-13 **转写腿修复的导航：`status` 不再对丢了源 SRT 的 Job 报完成，`resume` / `continue` 能核验时补回 `media.json`。** 新增唯一只读谓词 `pipeline.common.transcription_repair_blocker`：源 cue 有效时判经 `resume_job` 修转写腿会不会失败（入口源核验，加上 `media_info` 失效且补不回——远程 Job、没有身份的旧 Job、身份 `path` 不是现存文件）。`resume_job` 在 T7 之后、rebind 之前按它拒绝，能核验时对身份 `path` 前后 `stat` 夹住探测补回；`continue_entry_check` 由三道变四道；`status` 在源身份包装之内加 `_with_transcription_leg_check`：complete 且 `source_srt` 失效改判 retryable + `continue`（原子 Job 为 `resume`），补不回时把按动词会进修复的推荐（含 `--acknowledge-*`、`apply … --continue`）改判 manual_fix 或从备选滤掉；E16 原样返回；只丢源选择记录仍 complete。批处理 `source_srt` 特例删除。cues 有效分支报错由 `ValueError` 改 `UserInputError`（退出码仍 2）。新增 40 例；`/check` 无高 / 中，变异全杀。残留见待办第 1、3 条。见 [方案](docs/STATUS_TRANSCRIPTION_LEG_PLAN.md)、[恢复契约](docs/RECOVERY.md#转写腿修复的导航与-media_info-补回)。

2026-12-13 **本地源媒体身份 PR2：CLI 命令入口门，原子命令换源后在执行之前拒绝（空窗关闭）。** 每条接收 Job 的命令在 `cli.py` 三张表之一表态：自守 3 条（`continue` / `resume` / `rebuild-source`）、受限 17 条、豁免 8 条（`status`、`verify`、`drop-*`、`relink-*`、`build-translation-context`、`prepare-source-review`），`test_cli_command_tables.py` 强制不相交、并集等于全集、受限 ⊆ 取锁表。门 `_enforce_local_source_identity` 在取锁之后、分派之前只判定不写盘，命中退出码 2、零 provider 调用，不看剩余工作；`burn` / `preview` 的 `--media` 经 `samefile` 确定是另一个文件才豁免（「同一文件」≠「同样内容」，出错照常判定）。受限命令正常返回、未带 `--check` 且自己改写过 `job.json` 才重新绑定（`rebind_local_source_identity` 已是最新时不写）。`continue` 入口三道拒绝收敛为 `workflow.continue_entry_check`，`continue --acknowledge-*` 在写确认记录之前预判，推翻 RECOVERY 原「确认记录先于 T7 写入」的有意例外；被预判拒绝时事件只有 `cli_failed`；原子 Job 跳过预判。新增 37 例；代码审查无高 / 中，变异 14 类 + 补充 8 项全杀。残留见待办第 3 条。见 [方案](docs/LOCAL_SOURCE_CLI_GATE_PLAN.md)、[恢复契约](docs/RECOVERY.md#cli-命令入口门)。

2026-12-12 **本地源媒体身份 PR1：本地 Job 的源文件被原位换成另一个文件后 fail closed（A 组残留①）。** 此前 Job 与源文件没有身份绑定，换源后 `continue` / `resume` 沿用旧 `media.json` 与派生 checkpoint，按旧时长、画幅跑完甚至报完成。现在 `run` 把 `{path, size, mtime_ns, ctime_ns, ino, sha256}` 登记进 `config.local_source_identity`；唯一只读判定 `pipeline.common.local_source_media_check`：size 不同即已变化，四项全同即未变化（约束 9 第二处例外，已获批），其余比对 SHA-256，读不了判未变化；旧 Job 只按 `media_info.size_bytes` 证伪。`status` 在外层包装：完成且无剩余工作（`workflow_has_pending_work`）的保持 complete 并加注，其余 `manual_fix`、不给命令；`continue` 有工作时在 E16 / T7 之前拒绝（退出码 2）；`resume` / `rebuild-source` 命中即拒绝（另核 `job.input`）；内容未变时 `rebind_local_source_identity` 在拒绝判定放行后改写元数据（`batch-continue` 分类前调用是例外，`status` 不调用）；`relink-source-media` 同步身份；转写腿修复条件收敛为 `transcription_leg_needs_repair`。代价：`run` 多整读一遍源（1 GB 热缓存约 0.33 s）；元数据变动后每次 `status` 都整读，直到重新绑定。新增 51 例；方案三轮、代码两轮独立审查，变异 35 项全杀。PR2 见 2026-12-13 条目。见 [方案](docs/LOCAL_SOURCE_IDENTITY_PLAN.md)、[恢复契约](docs/RECOVERY.md#本地源媒体身份)。

2026-12-12 **E16 A 组：无声源转写失败后，`status` 不再推荐必然失败的命令；`rebuild-source` 在改动 Job 之前拒绝无声源。** 新增唯一只读谓词 `pipeline.common.source_no_audio_failure`（`NORMALIZE_AUDIO` FAILED、上游 `INSPECT` / `ACQUIRE` / `IMPORT_SUBTITLES` 都不 FAILED、`media_info` checksum 有效且 `has_audio is False`、非合成远程元数据），按 Job 状态判定、不读 error 文本，旧版本留下的 Job 也命中。`status` 在 `source_cues is None` 块内 T7 之后、`source_rebuild_requested` 之前命中即归 `manual_fix`、不给命令，原因点名源路径并附 `silent_source_exit_hint`（按配置点名实际生效的选项，出口一律新建 Job；转写入口报错逐字共用）。修掉：远程无声下载被推荐 `continue`、带字幕的 `rebuild-source` 遇无声源被反复推荐自己、本地无声失败原因不点名、`--source-strategy asr` 两步才到出口；`batch-continue` 汇总随之带上根因。`rebuild-source` 无转写 checkpoint 且源无音轨时以退出码 2 拒绝、不写盘。`continue` / `resume` 不加提前拒绝。新增 25 个测试（`tests/test_silent_source_status.py` 20 个、`SilentRebuildSourceTest` 5 个）。残留见下一步待办第 2 条。见 [方案](docs/E16_STATUS_SILENT_SOURCE_PLAN.md)、[恢复契约](docs/RECOVERY.md#无声源失败后的-status-与-rebuild-sourcee16-a-组)。

2026-11-29 **T7：源侧修订在源 cue 重新生成前先拒绝，新命令 `xvt drop-source-revisions JOB`。** 源 cue 有登记却丢失，而源文修订或重分段仍有效时，重新生成必然回退修订并重译。唯一只读谓词 `pipeline.common.source_revisions_at_risk` 命中时，`continue` / `resume` 以退出码 2 拒绝（Job 不改），`status` 归 `manual_fix`（块首、先判 E16），出口是放回备份或放弃命令（只摘两项登记，不删文件）；`rebuild-source` 与 `batch-continue` 零改动。放回备份要在放弃之前。残留：修订文件与记录一并丢失、只有译文人工修订时仍静默重新生成。29 条新测试，变异全杀，`/check` 一轮无高/中问题。见 [方案](docs/SOURCE_REVISION_REGEN_GUARD_PLAN.md)。

2026-11-29 **E16 PR-b：需要转写的本地 Job 遇无声源，在转写入口给可读报错。** `transcription/local._reject_silent_source` 在 `_normalize_audio` 调 ffmpeg 之前判定：`media_info` 与 source 同源（`path == str(source)`、非合成的 `format_name="remote"`）且 `has_audio` 为假时，拒绝前**现场 `probe_media` 复核**（`resume` / `continue` 读旧 `media.json`，用户可能换了文件），仍无音轨才抛 `UserInputError`（退出码 2）；复核失败不拦、不刷新 `media.json`。出口按 `job.config["subtitles"]` 分两种：没给源字幕提示新建 Job 加 `--subtitles`；给了则提示去掉 `--align-subtitles` / `--source-strategy asr` / `rebuild-source --strategy asr`。失败记在 `NORMALIZE_AUDIO`，`error_category=invalid_input`，本地 Job 的 `status` 归 `unrecoverable`。`media_info` 是 `_normalize_audio` 的 keyword-only 无默认参数。两轮 `/check`（第一轮 MEDIUM-1 两种文案、MEDIUM-2 复核已修，第二轮无问题），变异 9 + 5 个全被杀，新增 11 个用例。**残留（待决策）**：远程 Job 无声而下载闸门没拦时 `status` 仍推荐 `continue`；带字幕的 `rebuild-source --strategy asr` 遇无声源时 `status` 仍推荐它；`status` 原因文案不点出「没有音轨」；`run --source-strategy asr` 无 `--subtitles` 时两步才到出口。见 [方案](docs/E16_SILENT_DOWNLOAD_PLAN.md)、[恢复契约](docs/RECOVERY.md#转写入口的无声源拒绝e16-pr-b)。

2026-11-29 **E16 PR-a：远程直接下载拿到无声视频时 fail closed，并指出根因。** 成因有两种机制（[调研报告](docs/reviews/e16-silent-video-download-2026-11-29.md)）：格式清单没标注编码，yt-dlp 把纯视频流当成「视频+音频」而不合并音频；合并时丢弃音轨。修复前「平台字幕或源字幕加 `--burn`」会静默跑完、交出无声成品，需要转写的 Job 会失败但只给 ffmpeg stderr。**修法**：无 Cookie / 非 YouTube 的直接下载完成后，ffprobe 无音轨且 yt-dlp 清单确有音频格式（`_has_audio_format` 四条判据，第一条是 yt-dlp 判 `ba` 的谓词，能识别 HLS 音频组）就删文件、抛 `SourceAudioMissingError`（退出码 3，文案以 `[source-audio-missing]` 开头）；远程视频本身无声或预检失败时不拦。唯一只读谓词 `pipeline.common.source_audio_missing_failure`（任意 stage FAILED 且 error 带标记，下载失败可能记在 ACQUIRE 或 RENDER）：`status` 归 `manual_fix` 且不给命令，`continue` 在下载之前以退出码 3 拒绝，`batch-continue` 不推进、条目标为 failed。出口：手动下载带音轨视频，用本地文件新建 `run`（有字幕加 `--subtitles`），升级 yt-dlp 后仍需新建 Job。两轮 `/check` 通过，10 个变异全被杀。**残留**：原子 `burn` 补下载遇到后再跑仍重下一遍；`status` 插入点之前的少数分支可能推荐 `continue`（会被拒绝兜底）。见 [方案](docs/E16_SILENT_DOWNLOAD_PLAN.md)、[发现 E16](docs/REVIEW_FINDINGS_2026_11_01.md)、[恢复契约](docs/RECOVERY.md#下载到无声视频e16source_audio_missing)。

> 2026-11-29 的锁文件与 CI 的 uv 对齐、CI 安装 yt-dlp、E12 第二期、E12 PR-a / PR-b 与 T2 六条、2026-11-28 及以前的日期条目、以及曾经逐字抄在这里的说明书五节，都已搬进 [HANDOFF 历史档案](docs/HANDOFF_ARCHIVE.md)。档案按日期倒序保留原文，**只供 `rg` / `grep` 考古，不要整份读入上下文**；与 [README](README.md) / [架构说明](docs/ARCHITECTURE.md) 不一致时以那两份为准。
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
| 自动化测试 | 1558 个测试、707 个子测试，全部通过（2026-12-13） |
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

1. **P1：丢了 `media.json` 而源 SRT 还在时，`status` 推荐必然失败的 `continue`，形成死循环**（[方案](docs/STATUS_TRANSCRIPTION_LEG_PLAN.md)「实施记录」残留 P1，[恢复契约](docs/RECOVERY.md#已知残留)）。现象（代码审查实测）：Job 删掉 `media.json`、`source.srt` 还在、还剩 `render` 步骤时，`status` 给 retryable + `continue`，`continue` 以退出码 2 失败（`translation QA requires checksum-valid media metadata`，`pipeline/common.py` 的 `translation_source_media`），失败后的恢复建议又是 `continue`。原子 `translate` / `import-translation` / `retranslate-cues` 同样失败（读码）；`source_suspect` 等待态的主出口 `apply-source-review-fixes` 补不回时很可能同类（推断）。根因：2026-12-13 的补回只在转写腿修复路径上，这类 Job 的转写腿不需要修。建议方向：渲染腿与原子命令读 `media_info` 时按 `transcription_repair_blocker` 的口径补回，或给出同一句出口；`status` 对补不回的这类 Job 不再推荐它们。
2. **E16 遗留待决策**（[方案](docs/E16_SILENT_DOWNLOAD_PLAN.md)，[A 组方案](docs/E16_STATUS_SILENT_SOURCE_PLAN.md)，[发现 E16](docs/REVIEW_FINDINGS_2026_11_01.md)）。PR-a、PR-b、A 组已完成；以下均不在已批准范围，需先决策：修法 (c)（探测到 E16 形状时只对这一次下载追加 `--audio-multistreams`）；原子 `burn` 补下载遇 E16 后再跑仍重下一遍；`status` 插入点之前的少数分支标记残留时可能推荐 `continue`（`continue` 拒绝兜底）；预检失败时不拦。A 组登记的残留（① 原位换源文件已由本地源媒体身份 PR1 处理）：② `recovery.py` 源字幕 QA 有 error 时推荐 `rebuild-source` 的分支（约 1030–1045 行）用的 `_source_can_be_rebuilt` 不看音轨，理论上可能对无声源推荐它（现在 `rebuild-source` 会不改 Job 直接拒绝，危害小；实测未找到触发路径）；③「合成 `media_info` + `resume`」窄路径不被识别（推断）；④ 远程 Job 无可复用媒体时 `rebuild-source` 仍会先改 Job 再在 normalize 失败（`status` 已给对出口）。
3. **本地源媒体身份遗留待决策**（[PR1 方案](docs/LOCAL_SOURCE_IDENTITY_PLAN.md)「不做的事」与「PR1 实施记录」，[PR2 方案](docs/LOCAL_SOURCE_CLI_GATE_PLAN.md)「实施记录」，[转写腿导航方案](docs/STATUS_TRANSCRIPTION_LEG_PLAN.md)「实施记录」）。PR1、PR2、转写腿导航已完成；以下均不在已批准范围，需先决策。PR1 登记：不可读源 fail open（N1）；旧 `--burn-media` Job 不再被 size 证伪（N2）；批处理遇同 size 换源时读两遍源；旧 Job 只能按 size 证伪；远程站点内容变化；`--burn-media` 媒体与外部 `--subtitles` 原位替换；`rebuild-source` 补登身份复用旧音频的边角；R3-L1 计划为空时两段工作不在判定里；R3-L4 relink 按 proof 建身份的边角。PR2 登记：`apply --continue` 遇 E16 / T7 时 apply 一半先写盘（等同分开跑两条命令）；重新绑定期间 Ctrl-C 多一个终态事件；既有：`{"schema_version": []}` 让 `load_job` 抛 `TypeError` 打 traceback；`save_job` 写 `output_root/jobs/<id>` 而非用户路径，Job 目录被搬走时不重新绑定。转写腿导航登记：E16 叠加等待态时 `status` 推荐 `continue` 而它以退出码 3 失败（既有）；只丢源选择记录且 `media.json` 补不回时 `status` 保持 complete 而 `continue` 退出码 2（既有，有意保持 complete）；远程 Job 不自愈 `media_info`；cues 失效时 `status` 偏悲观（报 unrecoverable，`continue` 能重导字幕）；PR1 之前的存量 Job 丢 `media.json` 与源 SRT 只能新建（带 v2 proof 的本可用 proof 核验补回，用户决定本次不做）；源不可读时仍可能推荐必败的 `continue`；`continue` 在 relink 到副本场景多整读一遍 `job.input`。
4. **2026-11-28 审查：T2、T7 已完成，剩下待用户决策与暂缓项**（[发现清单](docs/REVIEW_FINDINGS_2026_11_28.md)；H1、M1、M2、L2、O1–O3、T1、T7、N2、L1、L3、T3–T5 已修，T2 部分已修，「原子 burn 后 `continue` 仍重烧一次」属范围外残留）。待用户决策：N1（`burn=False` 的 Job 被原子 burn 改写交付 ASS 后与 QA 报告不自洽，现在只剩显式换字体一种触发）、T6（`status` 加 `source_cues_checksum` 交叉核对，发现已被弄坏的在途 Job）、暂缓：O4、O5（`cli.py` 拆分）；O6 已定为不做。
5. **三行布局的行距**（观感，**落点已被实测推翻，重写如下；建议等 E2 的重测重渲在真实使用中跑过一轮**）。原落点「两种 Style 共用 `marginv=16`，只调样式参数」是在错误的机制理解上写的：双语不是两个事件，而是 `render.py` 里 `f"{target}\\N{{\\rSource}}{source}"` 的**单事件内换行**，`marginv` 只管整块距底边多远、`Source` 样式的 `marginv` 根本不参与定位。2026-11-01 用验收 Job 实渲四组证实：`marginv` 16→40 只让字幕整体上移、三行相对间距**一模一样**；缩小 `source_size` 反而让那道缝更窄（方向相反）。**真正能动它的只有在 `\N` 处插覆盖标签**（`\N{\fs<gap>}\h\N{\rSource}` 插一个小字号空行）。实渲标定：gap≈0.2×`target_size` 缝≈译文行距、0.3× 分组清晰、0.5× 过头像独立字幕；**用户 2026-11-01 表态不在意分组效果，取 0.2×**（4K 下 target_size=20 即 4），按比例算而非硬编码，但需再渲一组 1080p 确认小画幅成立。**连带代价**：要同步验证测量侧（`measure_bilingual_line_widths` 走另一处事件构造 `render.py:252`，插空行应不改行宽但须实测而非推断），且会让所有布局 QA 报告**再**失效一次——E2 刚失效过一次，建议等它的重测重渲在真实使用中跑过一轮再做。候选帧见会话临时目录（已失效，需要时按上述参数重渲）。
6. **A2：翻译侧预算按阅读单位计并在 prompt 解释口径**（ROADMAP 近期已立项，**协议变更**）。`translate.py:458/540` 的 `max_target_characters` 改用 `textwidth.reading_units` 口径并去掉或重审 `character_limit=18` 封顶；`translation_provider.py` 翻译 prompt v5→v6、polish v3→v4 向模型说明「标点不计、CJK 下 Latin 半字」并加 BaoCut 的双向表述（`Length is part of correctness` + 预算不压过语义）；按 AGENTS 第 8 条重生成协议快照 golden；CHANGELOG 写明在途 API checkpoint 重置。**前置条件（2026-11-01 重写）**：原写「先拿到『模型因预算过紧砍掉术语』的真实样本」，但实测 21 个历史 Job **带术语表的是 0 个**——从没用过 `--glossary`，而没有术语表就不可能产生「砍掉术语」的样本。所以这条不是「等样本出现」，是**除非开始用 `--glossary` 跑真实任务，否则验证不了**。顺带排除一个伪信号：1636 条中译 cue 的「中译/源文字符比」中位数 0.31、<0.25 的 322 条，看着像过度压缩，但中英字符密度本就差约 3 倍，这个分布分不出「合理意译」与「被预算砍了」，**不可用作证据**。
7. **先测量再决定的两条**（不要直接实现）：① 翻译响应「id 对但内容漂到邻句」的实际漂移率——BaoCut 用 `|源首词..源末词|` 引用标记检测，XVT 靠 id 对账抓不到。**2026-11-01 重写**：缺的不是数据而是**检测手段**。历史 Job 有 17 份可解析的译文响应（2246 条源 cue，结构统一为 `{items:[{id,text}]}`），但响应里**只有 id 与译文、没有任何可对账的冗余信息**；id 由协议保证永远正确，漂移发生在 text 内容里，工具手上没有能发现它的东西。所以要么先改协议加引用标记（协议变更），要么用推断性办法（长度偏离、相邻 cue 语义相似度）——而推断性办法本身要先验证有效性，否则统计出来的是噪声。**不要照原描述「写个只读脚本跑历史 Job」动手，那条路数据到位也走不通。** ② `duration_ms` 对译文质量有无贡献——BaoCut 实测去掉时间信息省 14% 输入；A/B 实测后再决定是否从 `TranslationItem` 去掉。
8. **Q7b：术语候选的模型推断腿（待真实需求触发）**。前置判读已完成（n=2 真实英语素材）：规则 D 召回两份都满（6/6、6/6）、**精度 6/8**，唯一误收落在一句读不通的 ASR 转写上；漏项全是**语义性**的——`Fable 5.1`（版本号不以字母开头，token 正则够不着）与 `medium` / `low` effort 档位名（普通词构成的产品术语，确定性判据必然排除）。**缺口是精度与语义、不是召回**，那正是模型腿的主场。对照的「CJK 分词器」路线已评估并否掉，见 [CJK 分词器评估](docs/reviews/cjk-tokenizer-evaluation-2026-11-01.md)：换行只要词边界、专名要命名实体标签，是两种能力两个依赖——中文侧唯一轻量选项 jieba 实测把 `舒适性` 标成人名且 2020 年起停维护，日文侧可靠标签要背 44–250MB 词典；该文 §6.2/§6.3 另记了换行腿（budoux 只做日文）的触发条件与 `TARGET_WRAP_VERSION` 绑定坑。**本条触发条件**：出现真实 CJK 源 Job 且需要 glossary 候选。届时新等待步骤必须先登记进 `workflow.AWAIT_STEPS`，再在 `cli._STEP_ROUTES` 与 `_UNROUTABLE_AWAIT_STEPS` 之一表态（`AwaitStepsCoverageTest` 用 AST 强制）。Q7c（接进翻译 prompt）照旧排最后，属协议变更。
9. **E11：MLX 模型下载做成它自己的阶段并带自己的进度**（同清单 E11，`待决策`）。`Fetching 4 files: 100%|…` 混在 `[进行中]` 输出里；已确认走 stderr（tqdm 默认），**不违反 `--events-jsonl` 的 stdout 契约**，只是观感。**`HF_HUB_DISABLE_PROGRESS_BARS=1` 一行关掉不是修**：下载发生在 `mlx_whisper.transcribe` 内部，而 `transcribe.py` 的心跳在那个调用之前就起了，下载 1.5GB 期间它打的是「转写音频（mlx）」——关掉等于把一处格式不一致换成一个错误的阶段标签加零进度细节。诚实的修法是接 `huggingface_hub` 的进度回调、给下载自己的阶段与进度事件（协议面新增事件类型）。
10. **E6：CLI 中英文混用两处**（同清单 E6，`待决策`）。一是外层中文、内层英文（`--check` 对不支持的模板报 `--check only supports …`，同屏的「任务失败」「恢复建议」都是中文），纯文案、随手可改；二是模型产出的 issue 语言不定（同一份语义校对报告里两条英文一条中文），要在 prompt 里固定语言，属协议面，**与 A2 一并做**。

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
