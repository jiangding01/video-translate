# AGENTS.md

本文件适用于项目根目录及全部子目录。先阅读本文件，再按受影响面选读：进行中的工作与下一步看 [HANDOFF.md](HANDOFF.md)；工作流、恢复或回填改动看 [架构说明](docs/ARCHITECTURE.md) 与 [恢复与回填契约](docs/RECOVERY.md)；用户可见行为看 [README.md](README.md) 与 `xvt --help`；范围与优先级看 [路线图](ROADMAP.md)。HANDOFF 的历史条目在 [HANDOFF 历史档案](docs/HANDOFF_ARCHIVE.md)，**那份只用 `rg` / `grep` 按需检索，不要整份读入上下文**。

## 项目定位

XVT 是一个本地优先的视频转写、字幕翻译和双语字幕烧录 CLI。它支持本地视频、音频、YouTube URL、已有源字幕和已有译文字幕，并输出 SRT、ASS 或烧录后的视频。

当前开发重点是 CLI，包含已有的目录批处理能力。桌面端和 Web 服务不在当前实现范围内，除非用户明确调整优先级。

## 不可破坏的约束

1. 时间轴只由 ASR 或用户提供的源字幕确定。翻译阶段不得修改 cue ID、起止时间、顺序或数量。
2. 用户提供源字幕时，默认保留原时间轴。只有用户明确要求，才运行 Whisper 对齐。
3. 翻译模型只负责文本。媒体获取、分段、时间轴、QA、渲染和烧录必须由确定性代码完成。
4. 字幕 QA 或媒体 QA 失败时，任务必须失败或等待人工处理，不能继续烧录或宣告完成。已知画幅的译文行宽以实际 ASS 字体、字号和描边测量为准；测量异常回退保守规则，确认绑定布局，不跨画幅或字体复用——**「字体」指推导之后实际生效的那个**（`layout["resolved_style"]`），不是 `style_options` 里用户的显式覆盖：后者在未指定字体时跨平台逐字节相同，单绑它挡不住「一台机器测量、另一台复用」。同一条 `run` / `continue` 里烧录腿复用渲染腿已测的那份布局 QA 时，必须绑定该报告 `layout` 块所记的画幅与 ASS 样式，**并确认磁盘上的 `bilingual.ass` 与按当前配置重渲的文本逐字相同**（原子 `xvt burn` 会换字体覆写并重新登记它，checksum 挡不住；见 [恢复与回填契约](docs/RECOVERY.md#烧录腿复用渲染腿的布局-qa-与-ass)），且放行判定仍排在复用判定之前——复用只省掉结论必然相同的重算，不得省掉任何一次判定。人工修订的 `apply --check` 必须只读（**译文与源文两种修订都支持**，2026-11-01 起），正式 apply 在写入前重复预检（**重算同一份结论，不等于会拒绝**：译文侧不 valid 就一个字节都不写，源文侧照旧写盘、失效下游、最后才抛错，这条既有契约没变）。源文修订的预检尤其不能省：它是不可逆的那个——失效译文、润色与全部下游，要重新付费翻译，而预检会把修订后的源字幕 QA 结果提前算出来，让用户在写盘之前就看到自己的改动会不会引入新问题。
5. API Key 只从环境变量读取。Cookie 内容、代理凭据、签名 URL、本地媒体和生成产物不得提交到仓库，也不得原样写入事件。翻译提供方的 Base URL 与模型可以固化进 Job，但只在首个批次成功后写回，且 `resolve_provider` 在确认一条 Base URL 真的会被用来发请求时拒绝带用户名密码或 query 串的地址（`InvalidURL` 消息不带 scheme，脱敏规则够不着它；配置不齐全时 `auto` 仍按契约降级，那条 Base URL 既不发请求也不落盘）；API Key 永不落盘。错误文本的脱敏在**边界**集中做，不靠调用方自觉：事件走 `create_event`，`job.json` 走 `pipeline.common.set_stage`（它在写 `record.error` 之前统一调用 `redact_text`，两条出口给出同一份文本）。新增持久化出口时要么接入既有边界，要么在新边界上补一道，不要在调用点逐处补 `redact_text`。
6. 外部命令必须以参数数组执行，不拼接 shell 字符串。`src/xvt/` 下只有 `process.py` 可以 import `subprocess`，全仓任何位置都不得出现 `shell=True`、`os.system` 或 `os.popen`。这条由 `tests/test_subprocess_boundary.py` 的 AST 守卫强制，不再只靠自觉。
7. Job、batch manifest 和 artifact 是恢复依据。新增阶段或产物时，要同步持久化状态、checksum 和 JSONL 事件。烧录成品重新关联只能由 checksum 有效的 v2 proof 授权，proof 必须绑定 fingerprint、成品 checksum 和实际源媒体内容 checksum；legacy fingerprint 不得绕过重烧。
8. 每个 Job 当前只支持一个目标语言。不要在现有 schema 上隐式加入多目标语言。
9. 产物有效性只认内容 checksum。size、mtime 等文件元数据只能用于**证伪**（与登记值不符即失效），不得用于**证实**有效；`cp -p`、`rsync -a` 和备份还原都会保留 mtime。已知例外只有两处，都如实记在 [恢复与回填契约](docs/RECOVERY.md#元数据只能证伪不得证实)：烧录派生指纹的 `{path, size, mtime_ns}`，以及本地源身份的快路径——`size`、`mtime_ns`、`ctime_ns`、`ino` **四项全同**才判源文件未变化（`touch` 伪造不了 ctime），任一项不同就落到内容 SHA-256。新增第三处须经用户批准。
10. **进度字段解析失败一律报「未知」，不得兜底成最差的那个值。** 外部进度源会给出字面量缺值（ffmpeg 的 `N/A`、yt-dlp 偶发的非数值），把它当成「已完成 0」会让进度条当场倒退，用户读作失败重跑——2026-11-01 的 E9 / E10 就是同一个兜底长在两处（`burn.py` 的 `out_time`、`download.py` 的 `downloaded_bytes`）。归一放在**事件边界**，不放渲染层：事件是协议，让它带着 `"N/A"` 出门，每个消费方都得自己认一遍这个字面量。JSON null 或缺键同样报未知。

## 代码结构

| 路径 | 职责 |
| --- | --- |
| `src/xvt/cli.py` | 参数定义、命令路由、普通输出和 JSONL 终态；本地源媒体身份的命令入口门 `_enforce_local_source_identity`（`_execute` 里取锁之后、分派之前，只判定不写盘）与正常返回后的重新绑定 `_rebind_after_command`，按三张表态表 `_SOURCE_IDENTITY_SELF_GUARDED_COMMANDS` / `_SOURCE_IDENTITY_GATED_COMMANDS` / `_SOURCE_IDENTITY_EXEMPT_COMMANDS` 分流（见 [恢复与回填契约](docs/RECOVERY.md#cli-命令入口门)） |
| `src/xvt/batch.py` | 目录输入快照、串行 Job 编排、`batch.json` 原子持久化和批量恢复；中断兜底与恢复分类见 [恢复与回填契约](docs/RECOVERY.md#批处理恢复分类与中断兜底) |
| `src/xvt/workflow.py` | 端到端目标编排（Goals → `plan_advance_steps` → 执行）、`continue`、Agent 等待和烧录派生指纹；译文满足度含 SRT 与译文 QA 报告，缺渲染或 QA 报告时走 `complete_translated_outputs`；`plan_advance_steps` 在函数体最前判定局部重译等待（`await_cue_retranslation`），紧接着判定整轮 Agent 翻译等待（`agent_full_translation_waiting` + 公有单点 `full_translation_request_is_newest`，只让 checksum 有效的取代 kind 参与登记次序比较，`recovery` 原子段的语义等待让路复用同一份组合），两者都必须排在 `_translation_satisfied` **之前**，因为它们会叠加在一个译文目标已满足的 Job 上；新增等待步骤必须就这道闸门表态（写一条闸门之前的早退，或登记进 `_SATISFIED_GATED_AWAIT_STEPS` 并说明理由；与早退重名的闸门内等待步骤改登记进 `_EARLY_COVERED_GATED_AWAIT_STEPS`，按**出现次数**表态；`AwaitStepsCoverageTest` 用 AST 强制）；完整判定顺序见 [恢复与回填契约](docs/RECOVERY.md#端到端推进计划的判定顺序)；`_advance_workflow` 在发 `workflow_completed` 前有 fail-closed 终检；媒体 QA 放行判定（`media_qa_failure` / `media_qa_passed`）、烧录派生指纹是否成立（`_burn_fingerprint_satisfied`，内含「快路径按 `{path, size, mtime_ns}` 比对、失配后再以 v2 proof 登记的源媒体身份与内容 checksum 回退」两段判定）与 v2 proof 指纹比对（`_burn_proof_fingerprint_matches`，指纹部分复用前者）各只有一份实现，烧录满足度、relink 资格、`relink_burned_output` 与 `recovery` 的原因文案一律复用，不得就地重造；`continue` 是否要先补齐转写腿的**唯一**判定 `transcription_leg_needs_repair`（`continue_workflow` 进入转写腿修复就调用它，`status` 的转写腿与 `media_info` 外层包装、`continue` 入口第四道与第五道也用它，含 `"source_strategy" in job.config` 守卫）与「还有没有工作」的 `workflow_has_pending_work`（推进计划非空或转写腿要修；**只**给 `status` 的本地源身份外层包装与 `continue` 的源变化门用，`continue_workflow` 的推进逻辑不用它）；`continue` 入口五道拒绝（本地源身份、E16、T7、转写腿补不回、渲染腿 `media_info` 补不回）的**唯一**实现 `continue_entry_check`（`continue_workflow` 与 `xvt continue --acknowledge-*` 写确认记录之前的预判共用，严格只读，返回 `LocalSourceCheck` 供随后的重新绑定复用，不得就地重造）；第五道与 `status` 的 `media_info` 外层包装共用的**唯一**判定 `media_info_render_blocker`（有 workflow、`source_cues` 有效且转写腿不需修、`media_info` 失效且译文侧需要、补不回、推进计划含 `burn` 以外的步骤（含 `await_*`）；依赖 `plan_advance_steps` 所以放在本模块）；`continue_workflow` 在转写腿处理之后、推进之前先重新 `load_job`，`media_info_restorable` 为真就 `restore_media_info`（自愈，完成态也补回；见 [恢复与回填契约](docs/RECOVERY.md#渲染腿的-media_info-补回与第五道拒绝)） |
| `src/xvt/workflow_config.py` | 持久化 `job.config["workflow"]` 的类型化模型与读写边界；`max_resolution` 字段（成品短边上限，None 时序列化省略） |
| `src/xvt/config.py` | Workflow 默认值常量的单一事实来源（纯常量、零 xvt 依赖，CLI 默认值与持久化 config 的手写兜底都引用这里） |
| `src/xvt/checksums.py` | 文件内容 SHA-256 的唯一实现（零依赖叶子，供 recovery / candidate_qa / pipeline.common 共用） |
| `src/xvt/recovery.py` | checksum 校验、`RecoveryPlan` / `advance_steps`、与 planner 对齐的 status 恢复建议；`build_recovery_plan` 在内部判定外套四层只读包装，顺序 base → `_with_transcription_leg_check`（转写腿要修时按 `transcription_repair_blocker` 改判或滤掉必败命令）→ `_with_media_info_check`（`media_info` 失效而译文侧需要时：可补回就在前置插 `resume`（完成态把 `verify` 换成 `resume`），补不回就按 `media_info_render_blocker` 改判 `manual_fix` 或追加原因并滤掉会读它的命令；按动词判定会不会读，不读的动词清单是 `_MEDIA_INFO_FREE_VERBS`）→ `_with_local_source_check`（本地源身份）→ `_with_source_audio_missing_check`（E16，最外层，与本地源身份互斥：标记还在时 primary 按动词会撞上 E16（`_command_hits_source_audio_missing`：`continue`、`apply … --continue`、仅在有烧录目标且没有可复用 `source_video` / `downloaded_media` 的远程 Job 上的 `rebuild-source`；`resume` 不算）就整体改判 E16 的 `manual_fix`，只有前置或备选撞上时只滤并加注），改判 `manual_fix` 共用 `_manual_fix_without_commands`，按动词切分命令共用 `_command_tokens`（见 [恢复与回填契约](docs/RECOVERY.md#转写腿修复的导航与-media_info-补回)、[渲染腿那一节](docs/RECOVERY.md#渲染腿的-media_info-补回与第五道拒绝) 与 [E16 那一节](docs/RECOVERY.md#e16-标记还在时-status-的最外层包装)） |
| `src/xvt/artifacts.py` | artifact kind 枚举、派生依赖图与失效闭包 |
| `src/xvt/pipeline/` | stage 推进与 artifact 登记的业务主链包：`context`（翻译上下文候选包的落盘与登记，只依赖 `common`；不改 stage、不新增事件类型、不接 `plan_advance_steps`）、`common`（共享记账，并承载源画幅的**唯一**取法 `translation_source_media`（渲染腿、烧录腿、`set-max-resolution` 都经它取源画幅，再由 `render.effective_dimensions` 折成成品画幅，不得就地重造），并承载翻译策略回退的**唯一**实现 `resolved_translation_policy`：快照优先、顶层 `translation_policy` 兜底，翻译侧与译文 QA 侧必须同口径，否则术语死锁；以及「Job 内已存译文还能不能套回当前 `source_cues`」的**唯一**只读谓词 `pending_translation_import_blocker`，由 `status` / `continue` / `rebuild-source` 收尾三处消费，重叠度量复用 `translate.map_subtitle_translations`，不得就地重造）、源侧修订守卫的**唯一**只读谓词 `source_revisions_at_risk`（源 cue 有登记但无效，且源文修订记录绑定该登记 checksum 或重分段记录有效时返回原因文案；`continue` / `resume` 在重新生成前据此拒绝，`status` 归 `manual_fix`，只给原因不给命令，不得就地重造）、E16 的**唯一**只读谓词 `source_audio_missing_failure`（任意 stage 为 FAILED 且 `error` 带 `[source-audio-missing]` 标记即命中，下载失败可能记在 `ACQUIRE` 或 `RENDER`；由 `status` 与 `continue` 消费，命中时 `status` 归 `manual_fix`、`continue` 在下载之前以退出码 3 拒绝，与 `pending_translation_import_blocker` 同一模式，不得就地重造）、无声源转写失败的**唯一**只读谓词 `source_no_audio_failure`（`NORMALIZE_AUDIO` 为 FAILED、上游 `INSPECT` / `ACQUIRE` / `IMPORT_SUBTITLES` 都不 FAILED、`media_info` checksum 有效且严格 `has_audio is False`、`format_name != "remote"` 时返回源路径；**不读 `error` 文本**，旧版本留下的 Job 也命中；由 `status` 消费，命中时归 `manual_fix`、不给命令，不得就地重造；后两条即「已登记的媒体元数据说没有音轨」的**唯一**只读 helper `registered_media_has_no_audio`（命中返回路径，`source_no_audio_failure` 与 `status` 的 `rebuild-source` 推荐守卫共用，不得就地重造））与出口文案的**唯一**实现 `silent_source_exit_hint`（按 Job 配置点名实际生效的选项，转写入口报错与 `status` 逐字共用）、本地源媒体身份（`config["local_source_identity"]`，常量 `LOCAL_SOURCE_IDENTITY_KEY`）的**唯一**只读判定 `local_source_media_check`（返回 `LocalSourceCheck`：size 不同即已变化不哈希、`size` / `mtime_ns` / `ctime_ns` / `ino` 四项全同即未变化、其余比对内容 SHA-256，读不了判未变化；旧 Job 只按 `media_info.size_bytes` 证伪；由 `status` 外层包装、`continue` 的源变化门、`batch-continue`、CLI 受限原子命令的入口门消费）及转写腿入口版 `transcription_source_media_check`（再核对 `job.input`，由 `resume` / `rebuild-source` 消费）、**唯一**的重新绑定 `rebind_local_source_identity`（内容未变时改写元数据四项，只在持有 Job 锁且全部拒绝判定放行之后调用，`status` 不调用）与登记 `local_source_identity_record`（探测与哈希都夹在两次 `stat` 之间），不得就地重造（见 [恢复与回填契约](docs/RECOVERY.md#本地源媒体身份)）、转写腿修复会不会失败的**唯一**只读谓词 `transcription_repair_blocker`（`source_cues` 有效时判经 `resume_job` 修转写腿会不会失败：先 `transcription_source_media_check`（调用方可传入复用），再判 `media_info` 失效且补不回——远程 Job、没有身份的旧 Job、身份 `path` 不是现存文件；`status` 的转写腿外层包装、`continue_entry_check` 第四道、`resume_job`（rebind 之前）三处共用同一句原因，不得就地重造，见 [恢复与回填契约](docs/RECOVERY.md#转写腿修复的导航与-media_info-补回)）、`media_info` 失效时的一组**唯一**实现（2026-12-13，转写腿与渲染腿共用，不得就地重造，见 [恢复与回填契约](docs/RECOVERY.md#渲染腿的-media_info-补回与第五道拒绝)）：补不回的判定表与文案 `media_info_restore_blocker`（即上一条谓词的第 2 步）、译文侧需不需要它的 `media_info_needed`（纯字幕或持久化了 `burn_media` 时不需要）、可补回的只读判定 `media_info_restorable`（`media_info` 失效、需要、`source_cues` 有效、补得回、源身份未命中，调用方可传入源身份判定）、补回实现 `restore_media_info`（由 `transcription/resume` 下移，探测前后各 `stat` 一次夹住）与命令自身报错的文案 `media_info_unavailable_message`（`translation_source_media` 与 `resegment` 共用；可补回时指向 `resume` → `status`，不说重试本命令）、`review`（QA 与人工确认）、`revision`（人工译文修订）、`transcription`（转写与恢复，2026-10-20 按长函数治理约定（F13）拆成子包，`__init__` 仅 re-export：`transcription/shared`（三簇共用的候选 QA 登记、源选择记账、源字幕 QA 与 SRT 渲染，零兄弟依赖的叶子，分段 preset 查询的唯一实现 `_segmentation_config` 也在这里；`register_source_cues` 是**重新生成**源 cue 的**唯一**登记入口，新旧 checksum 不同就失效完整下游与三项用户意图记录，`_finish_subtitle_job` / `_finish_resumed_source` 的 `regenerated` 参数由调用方显式传入、没有默认值）、`transcription/local`（本地输入腿：`_process_adaptive_media` 现代主路径、音频规范化与 Whisper 调用等 ASR 机制、纯字幕输入 Job；规范化入口 `_reject_silent_source` 按与 source 同源的探测结果拒绝无声源，拒绝前现场复核一次，不调用 ffmpeg，出口文案取 `silent_source_exit_hint`）、`transcription/remote`（远程获取腿：探测、字幕与媒体下载、获取后转写）、`transcription/resume`（`resume` 与 `rebuild-source`）、`transcription/dispatch`（`run_transcription` 的输入类型分派）；`remote` 的 `_process_acquired_media` 与 `resume` 的 `resume_job` 对齐分支是仅缺 `source_strategy` 旧 Job 可达的冻结 legacy 路径，不与现代路径同步）、`translation`（翻译与收尾，并承载 provider 批次循环与重试的唯一实现 `run_provider_batches` / `translate_batch_with_retries`，以及导入译文的放弃入口 `drop_imported_translation`；`_qa_and_render_translation` 在 `try` 之外、`SUBTITLE_QA` 置 RUNNING 之前取 QA 上下文，取不到一律不改 stage，不能被记成字幕 QA 失败）、`polish`（可恢复润色）、`semantic`（语义校对与一次修复；API 与 Agent 两条链路共用两个模块私有 helper，不得就地重造：终态收口的**唯一**实现 `_conclude_semantic_review`（仍有语义 issue 或阻塞性候选 QA issue 就停 `awaiting_input` 并补人工输入模板，否则收口候选译文，三处调用只差 `issues` 来源与 `mode`），以及 issue 按类别分拣的**唯一**实现 `_partition_issues`（可定向修复 / 必须保留的 `source_suspect`））、`semantic_state`（语义链路只读纯函数：`semantic_review_target` 及其批次重算与指纹、报告与 issue 的解析/校验/序列化、人工修订范围、repair checkpoint 读取；零副作用叶子，包内只依赖 `common`，供 review / revision / semantic 共用，不写盘不登记 artifact 不改 stage）、`retranslate`（局部重译）、`resegment`（重分段）、`burnin`（预览与烧录，并承载「工作流烧录腿能否复用渲染腿已产出的布局 QA 与 ASS」的**唯一**判定 `_reusable_rendered_layout`：绑定报告自己的 `layout` 块所记的画幅、ASS 样式与 `wrap` 换行规则版本、就地重判媒体时长、磁盘 ASS 文本与当前配置重渲结果逐字相同（第七项，挡住原子 `xvt burn` 换字体后重新登记的 ASS），任一不成立照旧现场重测重渲（画幅一律按成品的有效画幅比对）；原子 `xvt burn` / `xvt preview` 不走这条）；`__init__` 仅 re-export |
| `src/xvt/models.py` | Job、stage、artifact、cue 和 transcript 数据模型 |
| `src/xvt/stages.py` | Stage 计划表：给定输入组合声明转写阶段跳过哪些 stage（先计划、后执行的单一事实来源） |
| `src/xvt/job_store.py` | Job 创建、加载和原子写入 |
| `src/xvt/download.py` | yt-dlp 检查、字幕下载、音频或视频下载。**格式选择只有一处口径**：排序参数（`-S lang,res[:N]`，N 即 `--max-resolution`）只由 `_format_sort_args` 生成，探测、容量预检、直接下载三处共用，不得各拼各的；选择器由 `_video_format_selector(url)` 给出（YouTube 用 `bv+ba/b`，其他站点用 `bv*+ba/b`——非 YouTube 可能「合并流比纯视频流清晰」）；`_has_audio_format`（yt-dlp 格式清单里有没有音频格式，四条判据，第一条是 yt-dlp 判 `ba` 的谓词）配合直接下载完成后的 ffprobe 音轨核对：无音轨而清单有音频格式就删文件并抛 `SourceAudioMissingError`（E16）；YouTube 判定的**唯一**实现是公有的 `is_youtube_url`（平台字幕补查也复用它）；Cookie 双路径的画质比较只经 `_quality_rank`，与 `res:N` 同口径。进度事件的速率有**预热闸门**：yt-dlp 的 `speed` / `eta` 是按该流 `start_time` 算的累计平均，`bv*+ba` 的每条流各自重置起点，所以当前流不足 3 秒一律不报；流序号按进度载荷的 `filename` 变化识别（只认这个键，退到 `tmpfilename` 会把一条流数成两条） |
| `src/xvt/media.py` | ffprobe 媒体检查 |
| `src/xvt/transcribe.py` | MLX Whisper 和 faster-whisper 适配 |
| `src/xvt/segment.py` | 词级时间戳到字幕 cue 的分段；禁則処理（行首行尾禁则）的**唯一**谓词 `forbidden_break`——cue 边界有四个产出点（主循环的句末/停顿/超时切、`_soft_cut`、`_partition_words` 的宽度切，以及展示侧译文超宽换行 `wrap_target_lines`），四处都走它，新增切分出口必须接入 |
| `src/xvt/subtitles.py` | 字幕解析、规范化和 SRT 输出 |
| `src/xvt/align.py` | 源字幕与 ASR 的顺序模糊对齐 |
| `src/xvt/translate.py` | 翻译批次、响应校验和译文回填 |
| `src/xvt/translation_provider.py` | OpenAI-compatible Chat Completions 调用 |
| `src/xvt/translation_context.py` | 零依赖叶子：源 cue 的确定性翻译上下文候选抽取（专名、术语、主题线索）。主判据「只出现大写形态且至少一次非句首」（规则 D）在真实英文字幕上实测精度与召回各 6/6，基线由 `tests/test_translation_context.py` 逐词钉住；被实测否决的两条替代判据（频次门槛、只收形态可辨的）在模块 docstring 里写了代价，不要捡回来。只产出**候选**，永不自动成为强制术语——`--glossary` 的 `TranslationPolicy.terms` 仍是唯一进确定性 QA 的强约束 |
| `src/xvt/textwidth.py` | 零依赖叶子：显示宽度与显示单位上限等六个纯宽度函数，`qa.py` 原名 re-export |
| `src/xvt/qa.py` | 时间轴、文本完整性和显示宽度检查 |
| `src/xvt/candidate_qa.py` | 候选译文 QA 判定，以及 QA message 中行宽/上限的**唯一**解析实现（`overflow_limits`，零依赖叶子，供 recovery / pipeline.revision 共用）；其它模块一律复用它，不得就地重造这条正则 |
| `src/xvt/source_selection.py` | 源字幕候选的确定性 QA 与选择决策（`SourceStrategy` / `SourceCandidateKind` / `SourceSelectionAction`）。`plan_source_selection` 的 `platform_subtitles_requested` **只应在远程 Job 上传 `False`**——本地文件输入的 Job 永远没请求过平台字幕，照此传会把它误记成 `platform_subtitles_not_requested`，等于用一个谎话换另一个；调用方以「有没有 `remote_info` artifact」为准（`transcription.shared.platform_manual_subtitle_languages` 返回 `None` 即本地 Job） |
| `src/xvt/render.py` | 双语 ASS 样式和平台字体选择；`resolved_style_binding` 是「实际生效的字体与字号」的**唯一**推导（`font_for_language` / `default_target_size` 之后的输出），`_styled_subtitles` 与 `qa.check_subtitles` 的 `layout["resolved_style"]` **共用这一份**——两边各推一遍会让报告记的不是测量时真正用的样式，而它看着像绑定了，比不记更糟；对象身份与行为两层钉子在 `tests/test_render.py`；`bilingual_ass_text` 与 `save_bilingual_ass` 同源（共用私有的 `_bilingual_ass_file`），供复用判定逐字比对；`effective_dimensions` 是「成品有效画幅」（`--max-resolution` 缩放后）的**唯一**口径，布局 QA、ASS、码率与媒体 QA 都取它 |
| `src/xvt/burn.py` | FFmpeg 烧录、编码选择和进度解析。进度回调与它的状态**按每次 `runner` 调用新建**：硬件编码失败会回退软件编码再跑一次，共用一份状态会把上一次的进度沿用进重新编码；需要缩放时滤镜链先 `scale` 后 `ass`，并显式写出 `W:H` |
| `src/xvt/paths.py` | **用户可指定路径的写盘出口**共用的绝对路径解析与覆盖保护（源媒体、job 文件、Job 记着的用户原始输入、已登记 artifact）。烧录 `--output`、预览 `--output` 与 `build-translation-context --export-glossary` 都走这一道；**新增这类出口必须接入**，否则一条手滑的路径就能盖掉已登记 artifact 并让 Job 的 checksum 失效（`--glossary` 一类只读输入不在其内） |
| `src/xvt/events.py` | JSONL 事件和通用 URL 脱敏 |
| `src/xvt/process.py` | 无 shell 外部进程、流式输出和命令参数脱敏 |
| `src/xvt/errors.py` | `ExitCode` 枚举与 XVT 异常族（退出码语义的单一事实来源）；`SourceAudioMissingError`（`DependencyError` 子类，退出码 3）与固定标记 `SOURCE_AUDIO_MISSING_MARKER = "[source-audio-missing]"`——文案以标记开头，经 `set_stage` 写进 `job.json` 的 `error`，`status` / `continue` 只能靠它识别（`error_category` 不进 `job.json`） |
| `src/xvt/locking.py` | Job 目录与 batch 文件的 `flock` 独占执行锁（第二个进程立即以退出码 7 失败，锁序固定先 batch 后 job） |
| `src/xvt/cancellation.py` | 进程级协作式取消：把 SIGINT/SIGTERM 统一为全局取消事件，供 `process.run_command` 与长循环的迭代检查点使用 |
| `src/xvt/doctor.py` | `xvt doctor` 的本机运行时依赖探测（ffmpeg/ffprobe/yt-dlp、ffmpeg 滤镜与编码能力、ASR 后端、字幕字体、输出目录可写） |
| `tests/` | 与源码模块对应的单元和流程测试；另有三类跨文件守卫：`test_pipeline_imports.py`（包内依赖方向）、`test_cli_command_tables.py`（CLI 命令表硬关系——含本地源身份三张表态表两两不相交、并集等于全部接收 Job 的命令、受限表 ⊆ `_JOB_MUTATING_COMMANDS`，以及 help 文案与参数 `default` 的硬关系——按命令真假不同的说法不得写进共享 `_ARG_HELP`）、`test_subprocess_boundary.py`（不可破坏约束 6） |

`workflow.py` 只负责编排，不应复制 `pipeline` 包的媒体或字幕算法；跨模块复用的判定一律把 pipeline 侧的私有名公有化并经 `pipeline/__init__` re-export，由 `tests/test_workflow.py::WorkflowReusesPipelineHelpersTest` 以对象身份钉住（当前为 `source_selection_matches` / `artifact_checksum_for` / `error_category` / `translation_source_media` / `source_audio_missing_failure` / `source_revisions_at_risk` / `transcription_repair_blocker`（另按 `transcription.resume` 钉住），以及本地源身份的 `local_source_media_check` / `rebind_local_source_identity` / `registered_local_source_identity` / `local_source_stat`；本地源身份这一组还按 `batch`、`transcription.resume`、`transcription.local` 三个消费方逐名钉住）；`media_info` 这一组 `media_info_needed` / `media_info_restorable` / `media_info_restore_blocker` / `restore_media_info` 由 `tests/test_media_info_render_leg.py::PredicateTest` 按 `workflow` 与 `pipeline` 包根两处钉住，`restore_media_info` 另按 `transcription.resume` 钉住。原子命令仍需可单独使用，端到端命令通过组合这些能力完成任务。`pipeline` 包内依赖方向保持无环：`common ← review ← {transcription.shared, translation, burnin}`，`common ← semantic_state ← {review, revision}`，`retranslate` 依赖 `translation`，`semantic` 依赖 `translation` 与 `{review, revision, semantic_state}`，`resegment` 与 `context` 只依赖 `common`，`burnin` 依赖 `common` 与 `review`（烧录/预览与 workflow 共用同一 QA 放行谓词），`polish` 依赖 `translation`，`revision` 依赖 `common` 与 `semantic_state`；`transcription` 子包内部同样无环：`transcription.shared ← transcription.local ← transcription.remote ← transcription.resume`，`transcription.dispatch ← {transcription.local, transcription.remote}`；新增子模块时不得引入反向依赖，公共入口一律经 `__init__` re-export。**包内已无函数级 import 环**：所有包内依赖都是模块顶层 import，`tests/test_pipeline_imports.py` 同时守卫顶层依赖边白名单与「函数体内不得出现 `from xvt.pipeline.*`」（它按 `rglob` 递归扫描包目录，子包成员在白名单里写成 `transcription.local` 这类点号名，新增子包不会被静默漏扫；**包根不是合法依赖目标**——包内模块不得写 `from xvt.pipeline import X`、`import xvt.pipeline` 或相对 import，包根 `__init__` import 了全部子模块，反向依赖它就是加载期循环的来源，这三类写法一律被报成 `<package root>` 而白名单里没有这一项），需要共享只读状态时把它下移到叶子模块，而不是用惰性 import 规避循环。

## CLI 语义

默认用户路径是 **`run` → `status` → `continue`**（批处理为 `batch` / `batch-continue`）。`status` 输出 `recovery_plan` 与 `advance_steps`，与 `continue` 共用 `plan_advance_steps` 判定，是中断后的导航入口。

- `xvt run` 创建新 Job。没有 `--target-language` 时停在源字幕；提供目标语言后继续翻译；同时提供 `--burn` 时继续烧录；`--burn` 还可带 `--max-resolution N`（成品短边上限，持久化进 `WorkflowConfig.max_resolution`，`batch` 同；为 None 时 `job.json` 与 batch 文件省略该键）。停在 `awaiting_input` 时退出码默认为 0（Agent 协议的正常步骤），只有显式 `--fail-on-waiting` 才返回 10；该旗标不发 `cli_failed`、不改事件流，只改退出码。
- `xvt batch` 固定本地目录输入清单并为每项创建独立 Job；`xvt batch-continue` 只按 `batch.json` 和各 Job 的恢复计划处理未完成项。等待项绝不由批处理自动推进：已登记烧录成品缺失**且具备重新关联资格**（checksum 有效的 v2 proof 等条件全部匹配）时绝不自动重烧，一律停在 `awaiting_input` 等用户显式 `relink-burned-output` 或 `continue`；不具备资格的（例如只有 legacy fingerprint 的旧 Job）按 `retryable` 分类，由批处理重烧。`--fail-on-waiting` 下有等待条目返回 10，有失败条目仍返回 6（**6 优先于 10**）。本地源文件被换成内容不同的文件时，complete 条目照旧复用（原因带注），其余条目随 `status` 的 `manual_fix` 标 failed；每个条目在持有 job 锁之后、分类之前重新绑定一次身份元数据（「拒绝放行之后才重新绑定」的明确例外）。已完成条目丢了 `source.srt` 时 `status` 已改判（修得了 `retryable`、补不回 `manual_fix`），批处理不再单列 `source_srt` 特例。`media.json` 失效时：只丢它的已完成条目照旧 completed（degraded，原因带注），还要渲染的条目能核验就由 `continue` 补回后完成，补不回的随 `manual_fix` 标 failed——原本等待中的也一样，`--fail-on-waiting` 退出码因此由 10 变 6。恢复分类、`degraded` 标注与各目标产物的去向详见 [恢复与回填契约](docs/RECOVERY.md#批处理恢复分类与中断兜底)。
- `xvt status JOB` 展示 stage、`advance_steps` 与下一步命令（优先看这里，不要猜 resume/continue）。产物有效性判定与 `continue` 使用**同一套全量 checksum 校验**，只是同一次判定内对同一文件只哈希一次。它对缺失烧录成品只做静态资格判断，不额外计算源媒体内容 checksum。本地源文件被换成内容不同的文件时，在内部判定的外层改写：已完成且没有剩余工作（`workflow_has_pending_work` 为假）的保持 `complete` 只加注，其余一律 `manual_fix`、不给命令；`status` 不重新绑定身份，元数据变动后每次都要整读源文件，直到下一次会重新绑定的命令（详见 [恢复与回填契约](docs/RECOVERY.md#本地源媒体身份)）。这一层之内还有转写腿外层包装（`source_cues` 有效、转写腿要修时）：已完成而 `source_srt` 失效的改判 `retryable` + `continue`（原子 Job 为 `resume`），`transcription_repair_blocker` 报补不回时改判 `manual_fix`；推荐的命令按动词会进 `continue` / `resume` 修复（含 `--acknowledge-*` 与 `apply … --continue`）而补不回时同样改判，主命令是别的真出口时只滤掉前置与备选里必败的那几条；E16 命中时原样返回（详见 [恢复与回填契约](docs/RECOVERY.md#转写腿修复的导航与-media_info-补回)）。两层之间还有 `media_info` 外层包装（`media_info` 失效、译文侧需要、`source_cues` 有效且转写腿不需修、E16 未命中时）：能补回时在前置首位插 `resume`（只推荐 `continue` 时不插，它自己会补回），完成态把 `verify` 换成 `resume`；补不回时 workflow Job 的 `retryable` / `awaiting_input` 按 `media_info_render_blocker` 改判 `manual_fix`、不给命令，`manual_fix` 保持类别只追加原因并滤掉会读 `media_info` 的命令，完成态只加注（详见 [恢复与回填契约](docs/RECOVERY.md#渲染腿的-media_info-补回与第五道拒绝)）。源身份那一层之外还有最外层的 E16 包装（E16 标记还在时）：primary 按动词会撞上 E16（`continue`、`apply … --continue`、会重新下载视频的 `rebuild-source`）就整体改判 E16 的 `manual_fix`、不给命令（Agent 等待态也改判），只有前置或备选撞上时只滤掉并加注（详见 [恢复与回填契约](docs/RECOVERY.md#e16-标记还在时-status-的最外层包装)）。记忆化边界与元数据证伪/证实的界线详见 [恢复与回填契约](docs/RECOVERY.md#产物有效性校验与-checksum-记忆化)。
- `xvt continue JOB` 读取 `job.config.workflow`（类型化为 `WorkflowConfig`），补齐未完成的翻译和烧录。它不用于没有持久化工作流目标的旧 Job。等待态退出码同 `run`（默认 0，`--fail-on-waiting` 时 10）。本地源文件被换成内容不同的文件、且还有工作要做时，在 E16 与 T7 之前、任何写盘之前以退出码 2 拒绝；没有剩余工作时照旧以 complete 返回。T7 之后还有第四道：转写腿要修、`source_cues` 有效而 `transcription_repair_blocker` 报补不回（远程 Job、没有身份的旧 Job、身份 `path` 不是现存文件，或 `resume_job` 入口另核 `job.input` 会拒绝）时，以退出码 2 拒绝，原因与 `status` 逐字相同；补得回时由 `resume_job` 补回 `media.json`。第五道：转写腿不需修、`media.json` 失效且补不回、推进计划还有 `burn` 以外的步骤（含 `await_*`，等待态因此由退出码 0 改为 2）时，以 `media_info_render_blocker` 的原因拒绝（退出码 2），与 `status` 逐字相同；补得回时在转写腿处理之后、推进之前重新 `load_job` 再补回（完成态 Job 也补回，属自愈）。这五道入口拒绝的唯一实现是 `workflow.continue_entry_check`；带 `--acknowledge-*` 时在写确认记录**之前**预判，拒绝时确认记录不写、事件只有 `cli_failed`（没有 `workflow_started` / `workflow_failed`），没有 `config.workflow` 的原子 Job 跳过预判、保持先写确认的现状。
- **本地源媒体身份的命令入口门**：每条接收 Job 的命令必须在 `cli.py` 的三张表之一表态——自守（`continue` / `resume` / `rebuild-source`，命令内部自己判定）、受限（17 条：`translate`、`apply`（含 `--continue` / `--check`）、`import-translation`、各 `apply-*`、`set-max-resolution`、`burn`、`preview` 等）、豁免（8 条：`status`、`verify`、`drop-*`、`relink-*`、`build-translation-context`、`prepare-source-review`）；**新增接收 Job 的命令必须在三表之一表态**，`tests/test_cli_command_tables.py` 强制。受限命令遇源已换，在取锁之后、分派之前以退出码 2 拒绝，零写盘、零 provider 调用，不看剩余工作；`burn` / `preview` 的 `--media` 用 `samefile` 判定确定不是源身份那个文件时才豁免（「同一个文件」不是「同样的内容」，出错照常判定）；命令正常返回、未带 `--check` 且自己改写过 `job.json` 时才重新绑定身份元数据。详见 [恢复与回填契约](docs/RECOVERY.md#cli-命令入口门)。
- `xvt resume JOB` 只恢复转写 checkpoint，例如规范化音频、词级转写或源 cue（advanced）。重新生成出与旧登记不同的源 cue 时，会失效译文与烧录成品等完整下游（`continue` 同；详见 [恢复与回填契约](docs/RECOVERY.md#转写腿重新生成出不同的源-cue-时失效完整下游与用户意图记录)）。源文修订或重分段仍有效时，重新生成之前先拒绝（退出码 2），出口是放回备份或 `xvt drop-source-revisions JOB`。本地源文件被换成内容不同的文件时（身份 `path` 之外还核对 `job.input`），在 T7 之前即拒绝（退出码 2），不看剩余步骤。源 cue 有效而 `media.json` 失效时，登记了身份、身份 `path` 上就是原文件的 Job 由它重新探测补回（探测前后各 `stat` 一次与身份比对，期间被修改或移走即拒绝）；补不回时在 T7 之后、重新绑定之前以 `transcription_repair_blocker` 的原因拒绝（退出码 2），Job 不改。源 cue 失效的分支不补回，报错逐字不变。译文侧命令（`translate`、`apply*`、`import-translation`、`resegment-translation`、`set-max-resolution` 等）走到需要 `media_info` 的译文 QA 或画幅读取而它已失效时，报 `UserInputError`：能补回时指向「先 `xvt resume JOB` 补回，再 `xvt status JOB` 看下一步」，补不回时给同一句补不回原因；它们自己不就地补回。
- `xvt rebuild-source JOB --strategy asr` 只在用户明确要求时以 ASR 重建媒体 Job 的源时间轴（advanced）。它优先复用 checksum 有效的 words/audio checkpoint，失效旧 source cue 及全部下游产物，并保留 Job 内有效的输入译文副本——**保留不等于还能用**：这份副本能否套回新的源时间轴，由 `status` / `continue` / 本命令收尾共用的只读谓词 `pipeline.common.pending_translation_import_blocker` 当场判定；套不回去时本命令收尾就给出 `import-translation` 出口，`status` 归 `manual_fix`，`continue` 带同一句诊断失败，三侧都不再推荐那条必然失败的 `continue`（判定条件与两条出口的取舍见 [恢复与回填契约](docs/RECOVERY.md#已存译文套不回重建后的源时间轴)）；没有转写 checkpoint 且源无音轨时，在改动 Job 之前拒绝（退出码 2，见 [恢复与回填契约](docs/RECOVERY.md#无声源失败后的-status-与-rebuild-sourcee16-a-组)）；本地源文件被换成内容不同的文件时同样在改动 Job 之前拒绝（排在无声拒绝之前，不在旧 Job 上对新文件重建），没有身份的旧 Job 重新探测时补登身份；纯字幕 Job 不支持。
- `xvt drop-imported-translation JOB` 是**显式放弃导入译文**的唯一入口（advanced）：同时清掉 `input_translation_subtitles` 的 artifact 登记与 `config.workflow.translation_subtitles`（缺一处就会被 `_ensure_translation` 的 `retained_translation or config.translation_subtitles` 捡回来），按依赖图失效 `downstream_of(INPUT_TRANSLATION_SUBTITLES)` 的全部下游并复位相关 stage（不带闭包的话译文仍 checksum 有效，`continue` 会直接判已完成，产物还是来自被放弃的译文），保留两份文件不删字节，并以 `artifact_invalidated` + `translation_import_dropped` 留痕。两处来源都没有时以退出码 2 拒绝。它取代的不是能力而是**旁路**：原子 `translate` 也能绕过去，但两处来源原样留着，下一次 `rebuild-source` 原地复发同一个死局。原子 Job（无 `config.workflow`）同样支持，放弃之后源文修订与重分段的「正在复用导入译文」闸门随之解除（详见 [恢复与回填契约](docs/RECOVERY.md#已存译文套不回重建后的源时间轴)）。
- `xvt drop-source-revisions JOB` 是**显式放弃源侧修订**的唯一入口（advanced）：源 cue 有登记但文件丢失或失效、而源文修订或重分段仍有效时，重新生成必然回退它们，所以 `continue` / `resume` 在重新生成之前先以退出码 2 拒绝（Job 不改），`status` 归 `manual_fix` 并以本命令为首选，三处共用只读谓词 `pipeline.common.source_revisions_at_risk`；`rebuild-source` 不设守卫。本命令只摘 `source_review_revision` 与 `translation_resegmentation` 的登记（不删文件、不碰 `source_cues` 登记、下游、stage 与 config），之后 `continue` / `resume` 按 T1 既有逻辑重新生成并失效下游；**放回备份要在放弃之前**（详见 [恢复与回填契约](docs/RECOVERY.md#转写腿重新生成出不同的源-cue-时失效完整下游与用户意图记录)）。
- `xvt build-translation-context JOB [--export-glossary PATH]` 从源 cue 确定性抽取术语候选包（advanced，零模型调用）。产出 `translation_context` artifact，可选导出可审核的 glossary 骨架——**多词专名拆出的单词照进骨架、只加 `_covered_by` 标注而不排除**（`Claude` 同时被 `Claude Code` 与 `Claude GitHub` 覆盖却是最核心的专名，排除它就把最该固定译名的词丢了；形态上区分不了该留的 `Claude` 与该删的 `Remote`，那是语义判断，本模块不做）。**只产出候选，不产出事实**：不进翻译 prompt、不进任何指纹、不改 stage，候选只有经用户审核后由 `--glossary` 传回才生效。只对「句中普通名词小写」的拉丁语言有效，CJK / 德语 / 源语言未知一律降级（产物记 `extractor_degraded`，退出码仍为 0）。它进 `downstream_of(SOURCE_CUES)`，所以重分段、源文修订与 `rebuild-source` 会一并失效它。
- `xvt prepare-source-review JOB --cue ID` / `apply-source-review-fixes JOB REVIEW` 显式修订源 cue 文本，保留 ID、时间轴、words 和 provenance，立即重跑源字幕 QA，并失效旧翻译及全部下游；导入译文工作流不支持。
- `xvt translate JOB` 是独立翻译入口（advanced）。`--provider auto` 在 Base URL、模型和 API Key 完整时调用兼容 API，否则进入 Agent 模式。
- Agent 模式生成 `translation-batches.json` 并进入 `awaiting_input`。必须先回填再运行 `continue`。
- `xvt apply JOB RESPONSE` 是统一回填入口：人工修订模板按 `task` 字段路由，人工修订 SRT 按固定文件名识别，Agent 响应按 Job 当前等待步骤路由。**路由不出来时报错而不猜测**，改用对应的显式 `apply-*` 命令（它们保留为稳定入口，语义零改动）。**新增等待步骤必须先登记进 `workflow.AWAIT_STEPS`，再在 `cli._STEP_ROUTES` 与 `cli._UNROUTABLE_AWAIT_STEPS` 两张表之一里表态**，守卫测试强制：`tests/test_workflow.py::AwaitStepsCoverageTest` 用 AST 比对 `plan_advance_steps` 实际产出的 `await_*` 与 `AWAIT_STEPS`，双向都不许有差集，闸门内与早退重名的步骤还要按次数登记进 `_EARLY_COVERED_GATED_AWAIT_STEPS`（漏登记会让 `recovery` 的让路判定与 `xvt apply` 的路由一起静默失效）。`--continue` 透传、源文修订拒绝该组合的理由与各场景推荐命令详见 [恢复与回填契约](docs/RECOVERY.md#xvt-apply-统一回填路由)。
- `--translation-quality polished` 在润色候选后必须完成 Q6 语义校对；API 最多修复一次并复查，Agent 使用 `apply-semantic-review` 回填合并响应。仍有 review 问题时运行 `continue --acknowledge-translation-review`；确认不能绕过确定性字幕 QA。
- `xvt polish-translation JOB` 为已有端到端 Job 显式补跑润色；API 模式逐批 checkpoint，Agent 模式必须先运行 `apply-polish-translation`，再由 `continue` 进入语义校对。
- `xvt verify JOB` 重新计算 artifact checksum。恢复逻辑只能复用校验通过的文件。
- `xvt burn JOB` 是独立烧录入口（advanced）。省略的媒体、字体、编码沿用 Job 持久化的烧录目标（与 `preview` 同口径，共用 `_atomic_render_settings`），显式参数覆盖，**输出不沿用**；可选 `--max-resolution N`（短边上限，偶数 144–4320，只缩小、只限成品、与 `preview` 同有），缩放时布局 QA、ASS、码率与媒体 QA 一律按成品画幅比对；省略时沿用持久化上限，没有「单次清除」的写法；本地纯音频 Job 未持久化 `burn_media` 时必须通过 `--media` 提供视频。该原子命令可覆盖持久化 workflow 之外的媒体、字体和编码参数，因此不签发 workflow v2 proof；只有 `run` / `continue` 按持久化目标完成的烧录才登记 checksum 保护的 `version=2` proof，详见 [恢复与回填契约](docs/RECOVERY.md#烧录-proof-与成品重新关联资格)。
- `xvt set-max-resolution JOB N|none` 是修改已有端到端 Job 成品画幅上限的唯一入口（advanced）。只写 `config.workflow.max_resolution` 一个字段，只适用于 `burn=True` 的 workflow Job；成品画幅不变时不写入并如实提示当前持久化值是否对这份源生效，取不到源画幅时退出码 2 拒绝。写入后 `continue` 按新画幅重测重烧（烧录指纹仅在上限非 None 时带 `max_resolution` 键，旧 Job 指纹逐字节不变）；遇 review 停下等待，用 `continue --acknowledge-subtitle-review` 确认。详见 [恢复与回填契约](docs/RECOVERY.md#成品画幅上限max-resolution与-set-max-resolution)。
- `xvt relink-source-media JOB NEW_MEDIA_PATH` 是**源媒体**永久搬家（路径变了、内容没变）后重指持久化路径的唯一入口（advanced）。只写 `config.workflow.burn_media`，以及搬的就是转写源时同步 `config.local_source_identity`（已有身份且 `sha256` 等于 proof 的源媒体 checksum 时改写 `path` 与元数据；没有身份、搬家前烧录媒体就是 `job.input` 时按 proof 新建；其余不动）：不重烧、不碰 artifact 登记、不改 stage，因此不发 artifact 事件。fail closed，只认内容 checksum——新文件内容 checksum 必须等于 checksum 有效的 v2 proof 登记的 `source_media_checksum`，没有 v2 proof 一律拒绝（与 `relink-burned-output` 同口径）。远程 Job 不支持。写入后烧录派生指纹的内容 checksum 回退即成立，Job 零重烧回到 `complete`。恢复导航已接入它：源媒体不在登记路径且 Job 够格（`workflow.source_media_relink_available`，与命令本体共用一份判定）时 `status` 的 `primary_command` 就是这条命令，不够格（例如只有 legacy fingerprint）时维持 `None`——它没有 v2 proof 必然失败，无条件推荐就是又一次「推荐一条必然失败的命令」。详见 [恢复与回填契约](docs/RECOVERY.md#源媒体搬家后的路径重指)。
- `xvt relink-burned-output JOB EXISTING_VIDEO` 是已移动烧录成品的唯一重新关联入口（advanced）。**只认 checksum 有效的 v2 proof**，全部校验项匹配才放行，重复 `burned_video` 一律 fail closed；不具备资格的 Job 按 `retryable` 由 `continue` 重烧。远程 Job 的登记 `source_video` 失效而指纹匹配时，拒绝原因是「源媒体内容无法核验」（出口 `continue`），不再报成指纹过期。`status` 只在源媒体完好时推荐它（本地文件在、远程 `source_video` checksum 有效），否则不推荐一条必然失败的命令。完整匹配条件详见 [恢复与回填契约](docs/RECOVERY.md#烧录-proof-与成品重新关联资格)。

不要把 `resume` 和 `continue` 合并。前者恢复转写状态，后者完成用户最初请求的端到端目标。

## 修改流程

**迭代开发流程（必须遵守）**：每个任务按下面八步走，不得跳步、不得调换顺序；其后的编号条款是各步的细则。

1. **设计**：凡需要出方案的任务，一律用 `/think` skill 设计。方案文档存进 `docs/`（命名沿用 `docs/<主题>_PLAN.md`），随功能分支一起提交留存。
2. **方案对抗审查**：方案出完，直接对它做对抗式审查（细则见下方第 1 条）。有问题就改方案、再审，循环到没有问题，然后交用户批准；批准后才开始开发。
3. **开发**：细则见下方第 2–8 条。
4. **代码审查**：开发完成后用 `/check` 审查改动。审出的问题必须修复，修完再对**修改内容**跑一遍 `/check`，循环到审查通过（细则见下方第 10 条）。
5. **文档**：审查通过之后，再更新关联的项目文档和更新记录（README、架构说明、恢复契约、CHANGELOG、ROADMAP、HANDOFF、方案文档的状态等，细则见下方第 9 条），然后跑通验证命令。
6. **询问提交**：向用户说明审查结论，询问是否提交、推送，以及是否需要开 PR。用户明确同意后才执行。
7. **用户手动合并**：PR 一律由用户手动合并。不得自行合并，也不得开 auto-merge。
8. **收尾**：用户合并后，切回 `main` 拉取最新代码，清理本地内容（已合并的功能分支、临时 worktree、草稿产物），确认工作树干净。然后按 HANDOFF「下一步待办」判断是否继续下一个任务；继续的话从第 1 步重新开始。

各步细则：

1. 开始编码前，用简体中文说明方案、涉及文件和验证方式（出方案用 `/think` skill，方案文档存 `docs/`），**并对方案本身做一遍 review 再交付**：最脆弱的假设是什么、有没有漏掉的协议面与快照影响、改动面是否被低估、验证方式能不能真的证伪。发现问题当场调整并重新过一遍，确认方案没问题才等用户批准、才开始实现——**与第 10 条的代码 review 同一口径**。方案阶段漏判的代价会在实现阶段放大：2026-11-01 的 E1 方案漏了「往 artifact 加字段会改内容 checksum」这一层，直到实现时协议快照 7 条红才发现，返工了一轮设计。
2. 单组修改超过 10 个文件时，拆成可独立验证的小任务。
3. **分支与 PR：默认单分支串行**（按上方迭代开发流程走完一项、用户合并 `main` 并收尾后，再开下一项）。不要多条互不依赖的功能分支同时对着 `main` 开 PR。确需拆分时，后继分支必须基于**前置功能分支**切开（叠放），不要各自从 `main` 并行发散。
4. 查找代码符号时优先使用 LSP。当前环境没有 LSP 工具时，可以降级使用 `rg`，并在进度说明中注明。
5. 使用 `apply_patch` 修改文本文件。不要覆盖用户已有的无关改动。
6. 保持实现简单。不要为尚未确认的 GUI、队列、多租户、数据库或插件体系预留抽象层。
7. 行为变化必须补测试。涉及 FFmpeg、字体、yt-dlp、翻译提供方、恢复逻辑或安全边界时，至少覆盖一个失败或边界场景。
8. **协议快照不得被重构改写**：`tests/test_provider_protocol_snapshot.py` 冻结 provider 编排的事件序列、artifact 内容 checksum、manifest 键序与 fingerprint，golden 在 `tests/fixtures/provider-protocol-snapshot.json`。重构期间它出现 diff，一律回退改动而不是更新期望值；只有刻意的协议变更才允许重新生成 golden，且必须同步 Changelog 与相关文档。
9. CLI 参数、默认行为、artifact、事件或安全边界变化后，同步检查 README、架构、恢复契约、Changelog、Roadmap、Skill 和 HANDOFF。**同步 HANDOFF 不等于往里堆**：它 ≤ 200 行且 ≤ 32KB，单条日期条目 ≤ 2KB，超出就把最旧的条目滚进 [HANDOFF 历史档案](docs/HANDOFF_ARCHIVE.md)（按日期倒序，插在对应日期分组最前面）。实证过程、否决记录、复现数据属于 `docs/REVIEW_FINDINGS_*.md` 或对应专项方案，HANDOFF 条目只留结论、影响和链接。这条由 `tests/test_handoff_budget.py` 强制，不是自觉——2026-10 期间它曾在 4 天内从 61KB 涨到 240KB。
10. **提交前硬门槛（不可跳过）**：
    1. **用 `/check` skill 做 review**，不是随手对照 diff 看一遍——它有固定检查面（范围漂移、同类站点普查、过度设计、硬停项、回归测试在旧代码上是否真会红），能逼出自查漏掉的东西。review 范围与重点要在调用时写清（正确性、边界、与既有语义一致性、安全边界、有哪些文档需要同步——文档本身在审查通过后才更新，见迭代开发流程第 5 步）。
    2. 高/中优先级问题必须修复，修完**重新跑 `/check`**，循环到没有阻断性问题；未修干净不得 `git commit`。同一任务最多三轮，第三轮仍冒出新问题就回头质疑方案本身而不是继续打补丁。
    3. 跑通约定验证命令（至少 ruff + 相关/全量 pytest）；通过后才提交。
    4. 向用户简要说明 review 结论（无问题 / 修了什么），**询问是否提交、推送、开 PR**，得到明确同意才执行；PR 由用户手动合并。

## 验证命令

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

集成测试（`tests/test_e2e.py`、`tests/test_burn.py`）要求 ffmpeg **带 libass 的 `ass` 滤镜**——烧录与预览靠 `-vf ass=filename=...` 送字幕。homebrew 把 ffmpeg 拆成了两个 formula，精简的 `ffmpeg` 不带 `--enable-libass`，**本地与 CI 都要装 `ffmpeg-full`**；缺 libass 时这些测试会跳过并说明原因（`pytest -rs` 可见），不会伪装成通过。

**本地与 CI 还都需要系统能解析到字幕字体**，否则行宽 QA 会**静默降级到保守规则**：`render.font_for_language` 在非 darwin / 非 win32 上给 zh / ja / ko 要 `Noto Sans CJK SC` / `JP` / `KR`、给其余语言要 `DejaVu Sans`（darwin 上要 Hiragino / Helvetica，系统自带），缺字体时 libass 报 `failed to find any fallback with glyph` → `measure_bilingual_line_widths` 抛 `ValueError` → `qa.check_subtitles` 回退保守显示单位上限并只记一条 `layout_measurement_unavailable` warning。**这不会让任何测试变红**（涉及行宽的用例全部打桩了测量函数），所以它靠一步独立的能力断言兜住：

```bash
uv run --no-sync python .github/scripts/verify_layout_measurement.py
```

它对 zh / ja / en 各真的调一次 `measure_bilingual_line_widths` 并断言报告自己的 `layout["measurement"] == "measured"`，**不是** `fc-list | grep cjk` 这类代理指标（「字体包在盘上」≠「fontconfig 解析得到那个家族」≠「libass 量得出包围盒」）。CI 两个平台都跑这一步，Linux 侧装 `fonts-noto-cjk`；该步**必须排在 `uv sync` 之后**（脚本 import xvt），不能像 ffmpeg 那两步一样提到最前。

**格式选择的离线测试**：`tests/test_format_selection_offline.py` 用真实的 yt-dlp 对合成的格式表做选择（含 YouTube 多音轨、渐进流 18 带原音的回归）。CI 用 `uv tool install` 装**固定版本**的 yt-dlp（与本机同版，升级节奏同 uv；它是运行时调用的外部 CLI，不进 `pyproject.toml` / `uv.lock`），并在 pytest 步骤设 `XVT_REQUIRE_YT_DLP=1`：找不到 yt-dlp 时这组测试**失败**而不是跳过，与 ass 滤镜、行宽测量两道能力断言同理。本地没有 yt-dlp 时照旧跳过（`pytest -rs` 可见），所以动 `download.py` 的格式选择时本地仍应确认它真的跑了：

```bash
uv run --no-sync pytest -q tests/test_format_selection_offline.py -rs
```

涉及本机运行时依赖时，再执行：

```bash
uv run --no-sync xvt doctor
```

涉及打包时执行：

```bash
uv build
```

发版流程：升 `pyproject.toml` 与 `src/xvt/__init__.py` 版本号 → **`uv lock`**（锁文件里记着项目自身版本，漏跑会让它停在旧版本：0.2.0 就是这样停在 0.1.1 直到 2026-11-29；CI 的 `uv sync --locked` 现在会直接拦下）→ CHANGELOG 落版本节 → `uv build` → 合并 `main` 后打 annotated tag `vX.Y.Z` 并推送。历史版本 tag 已补齐（`v0.1.0`、`v0.1.1`）。

真实 YouTube、翻译 API 和整段烧录验收需要用户授权，并使用公开素材和用户自己的凭据。不要把这类测试加入默认测试套件。

## 完成标准

- 请求的行为已经实现，原子命令和端到端命令语义一致。
- cue ID 和时间轴没有被翻译或渲染阶段改动。
- Job、stage、artifact、checksum 和事件能够解释任务当前状态。
- 失败路径不会误报 `cli_completed` 或 `workflow_completed`。`_advance_workflow` 在发 `workflow_completed` **之前**断言 `plan_advance_steps(job, config)` 为空，不为空、或 `source_cues` / `source_srt` 任一不 checksum 有效，都按内部不一致抛 `InternalError`（fail closed，不得降级成警告）。
- 「完成」必须对应一个真的完成了的 Job。断言 `status == "completed"` 的测试，其打桩只允许替掉真实的网络、模型与 FFmpeg 调用，**必须照真实运行落盘产物、登记 artifact 并推进 stage**；返回假路径、不碰 Job 的替身会让这条断言永远成立而什么都没验到（2026-10-17 的 F6 / O5 就是这么漏了两道媒体 QA 判定）。
- 测试、Ruff lint 和 Ruff formatter 全部通过。
- 对应文档已经同步，HANDOFF 中的进展和下一步仍然准确。
