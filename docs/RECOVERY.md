# 恢复与回填契约

## YouTube 视频下载画质与恢复

新获取的 Cookie YouTube 完整视频比较配置与匿名访问的原音轨和分辨率，固定格式 ID 下载并校验实际媒体；匿名查询错误、获选路线或匿名路线的缺格式警告、视频 ID/时长不一致、实际尺寸或音轨缺失均拒绝成功登记。Cookie 路线缺格式但匿名路线完整且胜出时可使用匿名结果；不设 1080p 上限，不以目标字幕语言选择音轨。

下载使用本次独立临时目录，不复用旧同名文件，发布时拒绝覆盖现有目标（含并发创建）。可选 `media_download_selection` 摘要记录已验证媒体 checksum；摘要缺失、损坏或失效不会触发重下载。旧 Job 的 checksum 有效媒体继续复用，`status` 不新增网络访问。已有低清 Job 需要用户提供高清文件并用 `burn --media` 显式重烧，不更换源 cue 或译文时间轴。

## 人工译文预检与布局确认

已知画幅但测量失败时仍保存请求画幅、字体样式及 `measurement=unavailable`；成功时为 `measured` 并保存宽度。回退字数规则不会丢失确认上下文，因此另一画幅或字体的旧确认也不能复用。

`xvt apply JOB REVIEW --check` 和 `xvt apply-translation-review-fixes JOB REVIEW --check` 仅检查人工译文 JSON/SRT，不写 Job、artifact、事件日志或锁文件，不调用模型。返回 `translation_review_preflight`，包括 `valid`、`changed_ids`、`blockers` 和完整 `qa`；无效退出 2。统一入口仅允许译文修订路由使用该旗标，拒绝与 `--continue` 合用。正式提交重新执行相同检查，译文超宽或 error 未解决时不保存、不失效旧产物。

已知画幅时，候选及最终译文 QA 按实际 ASS 样式测量可见宽度；建议字数超限但能容纳的降为 warning。测量失败保留原阻断规则。报告可包含 `layout`（画幅、样式、宽度和可用宽度），subtitle acknowledgment 绑定相同布局；旧无 layout 的确认仅匹配旧无 layout 的报告。确认同时绑定被确认那份报告的 checksum（`report_kind` + `report_checksum`），译文变化后报告 checksum 随之变化、旧确认自动失效；QA 报告是确定性的，`continue` 零成本重算出的同内容报告逐字节相同，不会误伤「确认 → continue」。换画幅、字体或测量结果后需重新判断，不能用旧确认放行新布局。恢复/status 仍严格只读，旧候选报告在实际推进时重算；烧录重查实际媒体与字体，新的 review 返回 workflow 等待态，不宣告完成。预览不改写正式 QA。

本文是 `status` / `continue` / `batch` / `batch-continue` / `xvt apply` / `relink-burned-output` / `relink-source-media` 共用恢复语义的单一来源。判定顺序、产物有效性口径、回填路由和烧录 proof 资格都以这里为准，其它文档不得另立说法。

原子 `burn --max-resolution N` 缩放后的成品是一份导出副本：它在端到端 Job 上会让 `burned_video` 改指到这次的输出，Job 因此回到 `retryable`，`continue` 按持久化目标重烧（要让缩放成为持久化目标，用 `set-max-resolution`）（省略 `--output` 时还会覆写全尺寸的 `artifacts/burned.mp4`）；缩放后画幅上的布局 review 级问题没有确认入口，直接拒绝。原子 `burn` 与 `preview` 省略媒体、字体、编码参数时沿用 Job 持久化的烧录目标（共用 `_atomic_render_settings`；显式参数覆盖，输出不沿用，原子 `burn` 仍不签发 v2 proof，所以之后 `continue` 仍会重烧一次）。它们对所选媒体、字体执行只读布局 QA，不覆盖正式 `translated_subtitle_qa` 或更新字幕 QA stage；布局检查失败时在渲染与烧录前拒绝。本地替代媒体或字体导致**布局失败**时 Job 不变（这条路径抛 `UserInputError`，`burn_translated_job` 的兜底刻意不把它记成 stage 失败）；远程媒体若在检查前下载，仍按原契约登记并持久化。临时媒体过短、画幅过窄或字体过宽不会污染原工作流的 QA，随后仍可按原目标 `continue`。只有 `run` / `continue` 按持久化目标执行烧录时，才保存布局报告并更新字幕 QA stage；新的 review 进入等待，error 仍失败。

**「Job 不变」只覆盖布局 QA 这一类失败，不是「原子命令不写 stage」。** 原子 `burn` 成功时就会推进 `render` / `burn` / `media_qa` 三个 stage，因此布局 QA 之外的失败同样按 stage 记账：临时 `--media` 不存在、没有视频流，或 ffprobe 探测损坏文件失败时，`stages.render` 会被记成 `failed` 并写入错误文本（退出码 3 属 `dependency_or_process`）。这只影响 stage 展示，不影响恢复判定——产物齐全时 `status` 仍给出 `recovery: complete`、`verify` 全 PASS，下一次成功的 `burn` / `continue` 会把 stage 推回 `succeeded`。如实记录而不是承诺更强的口径。

模块职责、artifact 依赖图与失效闭包见 [架构说明](ARCHITECTURE.md)；事件名与字段见 [事件说明](EVENTS.md)。

## 远程字幕获取的访问方式

显式请求 YouTube 字幕并传入浏览器 Cookie 时，缺少匹配人工字幕会触发一次匿名补查。发现同一视频的匹配人工字幕后，`remote_info` 以 `subtitles_anonymous=true` 保存并重新登记 checksum；后续字幕下载匿名执行、忽略 yt-dlp 本机配置，显式代理仍保留，媒体访问参数不变。字幕下载中断后，重新进入 acquire 会从有效 `remote_info` 恢复匿名访问方式；旧元信息缺少该字段时默认使用原访问参数。补查失败会使 inspect 失败，必须显式重试，不得当成字幕缺失继续 ASR。已生成的源 cue、译文和烧录产物不会因补查规则更新而自动失效或替换。

有效的已下载字幕、已复制用户字幕或显式用户源字幕配置会阻止补查：保留候选的原来源分类，不用新查到的人工字幕语言列表把旧自动字幕重标为人工字幕。

## 批处理恢复分类与中断兜底

### 中断兜底

批次首次落盘后的 `batch_started` 事件必须位于批处理的中断兜底内。任何中断都要留下 `interrupted` 与 `next_action`，不允许出现「批次已落盘但事件流里看不出被中断」的状态。

### 等待项绝不自动推进

- 已登记烧录成品缺失、但具备重新关联资格的 Job 会停在 `awaiting_input`，**绝不由批处理自动重烧**。用户须先显式 `relink-burned-output`，或明确选择 `continue` 重烧。
- 未回填的局部重译（`retranslate-cues`）同样是等待项，条目记为 `awaiting_input` 而不是已完成。
- 通则：等待项绝不由批处理自动推进。

### 已完成条目的产物失效分类

**非目标产物**（`normalized_audio`、`word_transcript`、批次 manifest 等中间 checkpoint）失效只做标注，不改写终态：

- `item["verification"].status == "degraded"`
- `batch_item_completed.verification`

**目标产物**失效仍按各自路径处理：

- `burned_video`：走 relink / 重烧的 `awaiting_input`。
- `bilingual_ass`：已经在 `plan_advance_steps` 的译文满足度判定内（登记过就必须有效），失效时条目的恢复分类根本不是 `complete`，直接落到 `continue`，由 `render` 零 API 成本重建。
- `source_srt`：不在 `plan_advance_steps` 判定内，但在纯转写批次上就是交付物，不得当作「非目标产物」放行。它失效时 `status` 的转写腿外层包装已经改判，分类到不了 `complete`：修得了是 `retryable`，条目落到 `continue` 由 `resume_job` 真正重建；补不回是 `manual_fix`，条目标 failed。所以批处理不再单列特例，原 `_GOAL_ARTIFACT_KINDS_OUTSIDE_PLAN` 已于 2026-12-13 删除；E16 命中时包装原样返回的例外在批处理里不可达（条目只来自本地目录，E16 只由远程下载产生）。只丢源选择记录的已完成条目交付物都在，照旧 completed degraded。见「[转写腿修复的导航与 `media_info` 补回](#转写腿修复的导航与-media_info-补回)」。

**`media.json` 失效**时（2026-12-13 起）：只丢它的已完成条目照旧 completed（degraded），原因带「先运行 resume 补回」的注；还要渲染的条目能核验时由 `continue` 补回后完成，补不回时随 `status` 的 `manual_fix` 标 failed，原本等待中的条目同样改判 failed。见「[渲染腿的 `media_info` 补回与第五道拒绝](#渲染腿的-media_info-补回与第五道拒绝)」。

**本地源文件被换成内容不同的文件**时：complete 条目照旧复用，原因带注；其余条目随 `status` 改判的 `manual_fix` 标成 failed，`recovery_plan.reason` 带根因。每个条目在持有 job 锁之后、分类之前会重新绑定一次身份元数据。详见「[本地源媒体身份](#本地源媒体身份)」。

### 输出与退出码

- 普通模式下 `batch` / `batch-continue` 会逐条打印需要处理的条目及其恢复命令。数据取自**已持久化的 `recovery_plan`**，不重算。
- 两者同样支持 `--fail-on-waiting`：无失败条目、有等待条目时返回 10；有失败条目仍返回 6（**6 优先于 10**）。

## 端到端推进计划的判定顺序

### 译文满足度

译文满足度包含 SRT、译文 QA 报告与**已登记过**的 `bilingual_ass`。渲染侧只对有正整数宽高的媒体写 ASS，因此从未登记过 ASS 的 Job 不要求它。缺渲染、QA 报告或 ASS 时走 `complete_translated_outputs`。

### 判定顺序

**通则：在途等待优先于「已满足」。** 任何「某个产物/目标已满足」的判定都不得盖掉一次仍然挂得住的在途 Agent 等待。等待步骤与这道闸门的相对位置必须显式表态：要么写在 `_translation_satisfied` 判定**之前**早退，要么登记进 `workflow._SATISFIED_GATED_AWAIT_STEPS` 并写明理由（`tests/test_workflow.py::AwaitStepsCoverageTest` 用 AST 强制，两边对不上就红）。

1. `plan_advance_steps` 在**函数体最前**判定局部重译等待（`await_cue_retranslation`）。理由：它会叠加在一个译文目标已满足的 Job 上，放在后面就会被「已满足」短路掉。
2. 紧接着、仍在 `_translation_satisfied` 之前，判定**整轮 Agent 翻译等待**：`agent_full_translation_waiting`（`TRANSLATE` 停在 `awaiting_input` 且 `translation_batches` checksum 有效）为真，且整轮 manifest 是**有效**取代 kind 里最后登记的那份在途请求（公有单点 `workflow.full_translation_request_is_newest`，与 `cue_retranslation_batches` / `translation_polish_batches` / 三份语义报告按登记次序比较，但**只有 checksum 有效的取代 kind 参与比较**，登记仍在、文件已失效的取代 kind 一律忽略）时，早退为 `await_agent_translation`。理由与第 1 条完全同构：`await_agent_translation` 的其余 return 分支都埋在 `not _translation_satisfied` 里，旧译文仍有效时根本不会被求值，于是「按 `status` 的提示放弃重译、改跑一轮完整翻译」之后 `status` 报 complete、`continue` 报完成、`xvt apply` 又说 `not awaiting Agent input`，导航闭环断掉。登记次序这一条不能省：润色 manifest 与语义报告在译文被改写时不会被失效闭包带走，残留文件照样 checksum 有效，只看前两个条件会把它们的等待盖成整轮等待；反过来，用户在整轮等待之后又显式 `retranslate-cues` 时，重译请求更新，第 1 条照旧优先。只认**有效**取代 kind 的理由同样成立：所有取代类等待（重译 / 润色 / 语义）的等待谓词都要求自身 artifact 有效，失效的取代登记背后不可能挂着活等待；若让它参与比较，「整轮等待 → 局部重译 → 重译 manifest 被删（登记仍在）」会让 `plan_advance_steps` 返回空、`status` 报 complete、`continue` 发 `workflow_completed`、统一 `xvt apply` 拒收，而 `TRANSLATE` 仍停在 `awaiting_input`、第二轮 manifest 完好可回填（2026-10-20 实测）。有效性只认内容 checksum，登记次序只用来在有效的在途请求之间定先后。
3. 在 `TRANSLATE` 等输入且 `translation_batches` checksum 有效时，译文未满足的分支里同样早退为 `await_agent_translation`（与第 2 条共用单点谓词 `agent_full_translation_waiting`）。这一早退**必须排在 `translated_cues` → `render` 之前**：新整轮请求不会失效旧译文，按 render 先判会把等待误报成「只差渲染」。
4. `TRANSLATE` 等输入但 manifest 已 checksum 失效、且没有有效 `translated_cues` 时落到最后的兜底分支，给出 `translate`（导入译文 Job 给出 `import_translation`），**不报等待**。没有 manifest 就没有任何响应能回填这次等待，报等待会让 `status` 说等回填、`xvt apply` 被 manifest 校验拒绝、`continue` 只发一次 waiting，三方互指没有出口。`_ensure_translation` 的等待分支复述同一个条件，manifest 失效时落到 `run_translation` 重建批次；recovery 的原子分支对同一状态早已是 `retryable` + `translate`，三侧由此一致。

### 已知遗留：满足度之后才判的三类等待

`await_agent_polish` / `await_agent_semantic_review` / `await_translation_review` 刻意只在「译文目标未满足」的分支里判定（登记在 `workflow._SATISFIED_GATED_AWAIT_STEPS`）。理由：它们的产物（polished cues、语义报告与人工确认）本身就是 polished 质量下译文满足度的组成部分，正常流程里「已满足」与「自己那次等待仍挂着」互斥。

遗留情形：用户在一个**已满足**的 polished Job 上显式重开 `polish-translation` 或语义校对的 Agent 等待时，计划仍会是空的（`status` 报 complete）。它不是本轮修复的路径，也没有已知的 E2E 复现；真要修就按第 2 条同样补一条满足度之前的早退，并同步更新上面那张表态表。

相邻但**不同**的一种情形已经有出口：Agent `task=translate_and_polish` 的一次成型 Job 结构上就没有 `translation-draft-cues.json`，`polish-translation` 对它根本开不起来——`pipeline.polish._prepare_draft` 复用 `agent_translate_and_polish_started` 识别这类 Job，以退出码 2 明确拒绝并说明「润色在初译那一步就完成了」，不再和「当前目标已完成」的恢复建议拼成一句自相矛盾的话。「draft 曾存在但 checksum 失效」仍走原来那条「需要恢复原始译文草稿」的引导，两种情形不共用文案。

### `repair_polish_draft` 的恢复出口

`repair_polish_draft` 先问 `translation_progress_rebuildable`（status 与 continue 共用的单点谓词）：checkpoint 覆盖全部批次且 fingerprint 一致时归 `retryable`，首选 `continue`，零 API 成本重建草稿。不可零成本重建时归 `manual_fix`，诊断文案仍是 `REPAIR_POLISH_DRAFT_MANUAL_FIX_MESSAGE`（与 `continue` 抛出的那句逐字相同），其后按 Job 里**有没有 checksum 有效的译文字幕**分成两种导航：

- **有** checksum 有效的 `translated_srt`（且目标语言已持久化）：首选命令是 `xvt import-translation JOB <那条字幕的确切路径> --target-language LANG`。诊断文案自己说的「重新导入原始译文草稿」就是它——polished Job 上 `import-translation` 经 `finalize_translation` 的 draft 分支，把回填结果写成 `translation-draft-cues.json` 并重新登记 `translation_draft_cues`，计划随即从 `repair_polish_draft` 回到 `polish`。代价必须在 `reason` 里讲明：这份字幕会被登记为导入译文，现有译文与语义校对结论一并失效，润色腿要重跑（openai-compatible 模式下是真实 API 成本）。
- **没有**：保持 `primary_command=None`，但 `reason` 点名那个缺失或内容已变化的草稿文件的绝对路径。此前这里只有一句 `hint: re-check with xvt status ... after repairs`，既没有命令也没有路径，对用户是纯死路。

两种情形的 `alternative_commands` 都是 `xvt translate JOB --target-language LANG --provider <持久化 provider>`（整轮重译 + 重润色，成本更高）。`continue`（在这个状态下退出码 4）与 `polish-translation`（退出码 2）**不放进任何推荐位**。

只认 checksum 有效的 artifact 是刻意的（约束 9）：`pipeline.polish._reset_for_polish` 只是把下游产物**移出登记**，`artifacts/translated.srt` 之类的物理文件往往还在原地，但没有登记就没有可比对的基线，照「通常还在」推荐等于再给一条可能指向不存在文件的命令。kind 选 `translated_srt` 而不是 `bilingual_srt`：前者是纯译文、cue ID 与时间轴和 `source_cues` 一一对应，后者掺着原文，导入回去会污染译文文本。

### 一次成型 `translate_and_polish` 不留草稿记录

`complete_agent_polished_outputs`（一次成型路径的唯一收尾点）在收尾时把 `translation_draft_cues` 登记移出 `job.artifacts`。这条路径结构上从不写 `translation-draft-cues.json`：初译与润色在同一次回填里完成，`translation_polished_cues` 派生自 `source_cues` 与那份响应。此前某一轮 Q5a 润色留下的草稿登记会一路挂到 `completed`，于是 `status` 报 `complete` 并推荐 `xvt verify`，而 `verify` 必然以 `artifact file is missing` 失败——「Job、artifact、checksum 能解释当前状态」不成立，推荐的也是一条注定失败的命令。

摘记录沿用既有的「按 kind 过滤 `job.artifacts`」失效机制，只摘这一条，**不**走 `downstream_of(TRANSLATION_DRAFT_CUES)`（那个闭包含刚刚产出的 `translation_polished_cues`）。不影响恢复依据：planner 的 polished 腿对一次成型 Job 只看 manifest 与响应（`agent_translate_and_polish_core_satisfied` / `agent_translate_and_polish_started`），`polish-translation` 本来就以 `AGENT_ONE_SHOT_POLISH_RERUN_MESSAGE` 拒绝这类 Job，`translation_progress` 等 checkpoint 记录原样保留；物理文件不删，只是不再登记为本 Job 的产物。

### 宣告完成前的终检守卫

`_advance_workflow` 在发 `workflow_completed` **之前**重新跑一次 `plan_advance_steps`，不为空就抛 `InternalError`（`category="workflow"`，退出码 4），消息列出剩余步骤。执行侧与 planner 对同一份 Job 状态给出相反结论属于内部不一致：`status` 会说还差一步而 `continue` 说已完成，`batch-continue` 更会把条目记成完成，用户不会再回来看它。守卫刻意 fail closed，不降级成警告。

**第二条并列的终检**：源字幕 `source_cues` 与 `source_srt` 必须都 checksum 有效，否则同样抛 `InternalError`（消息列出缺哪项）。`plan_advance_steps` 不覆盖转写腿，只要求源字幕的 Job（无目标语言、不烧录）计划恒为空，单靠第一条会在 `source_cues` 根本不存在时照样报完成；任何工作流目标都以源字幕为前提，只在内部不一致时触发。

这条守卫同时是「`completed` 必须对应一个真的完成了的 Job」的常驻回归网：测试里打桩只允许替掉真实的网络、模型与 FFmpeg 调用，产物落盘、artifact 登记与 stage 推进必须照真实运行来，否则守卫会在断言 `completed` 之前先抛错。

### 翻译策略与批次大小的回退

`xvt translate` / `xvt prepare-translation` 在端到端 Job 上未显式传入 `--glossary` / `--translation-style` / `--batch-size` 时，**逐字段**回退 `config.workflow` 的 `translation_policy` 与 `batch_size`（与 `base_url` / `model` 同口径，单点实现 `pipeline.translation._resolved_translation_inputs`）。不回退会让这两条命令产出不带术语的译文，而译文 QA 仍按 workflow 快照判 `glossary_violation`——术语死锁没有出口；策略与 `batch_size` 都进翻译指纹，漂移还会清零批次进度、全部批次重付一次翻译费。逐字段而不是整份替换：只给 `--glossary` 时风格仍沿用快照，只给 `--translation-style` 时术语表仍沿用快照。调用方直接传 `policy=`（workflow 执行路径）时原样采用。原子 Job（无 `config.workflow`）保持历史行为：顶层 `translation_policy` 由本次调用重写，翻译与 QA 用的是同一份策略，不存在同款死锁。

### 原子 Job 的 qa_blocked 让路

`SUBTITLE_QA` 停在 `failed` / `awaiting_input` 只说明上一次译文 QA 没过，它不会因为随后开了一次新的 Agent 等待而复位。端到端 Job 先问 planner（首步是正式等待步骤就改走工作流恢复分支）；原子 Job 没有 planner，改用 planner 内部的同一份谓词 `workflow.agent_full_translation_waiting`（`TRANSLATE` 停在 `awaiting_input` 且 `translation_batches` checksum 有效）跳过 `qa_blocked`，由原子等待分支给出 `apply-translation` 引导。否则术语死锁后改跑 `translate --provider agent` 的用户会继续拿到 `retranslate-cues`，照做会盖掉刚写入的整轮 manifest。manifest 已经不在的等待态残留不放行，QA 引导照旧生效。

### polished 原子 Job 的「润色候选有效」让路

原子分支内部还有一条同判据的让路，位置在「润色候选有效，可以重新执行原子翻译命令继续语义校对」那条 `retryable` 上。它排在既有的原子等待分支**之前**，而两者在同一个状态上同时成立：`prepare_agent_translation` 只把 `TRANSLATE` 置为 `awaiting_input`，**不失效** `translation_polished_cues`，所以「润色候选仍有效」与「整轮 Agent 翻译正在等回填」可以叠在一起（典型路径：polished 原子 Job 回填过一轮、语义报告缺失或失效，用户又开了一轮整轮 `translate --provider agent`）。

不让路时 `status` 推荐的是 `xvt translate JOB --target-language LANG --translation-quality polished`，而它在这个状态下**不会**继续语义校对：Agent 模式下 `run_translation` 走到 `prepare_agent_translation` 就返回，`_cmd_translate` 后面的润色与语义校对腿根本不执行。后果有两层：

- 命令零推进。manifest 被原样重写一遍（内容逐字相同），`status` 的分类与推荐逐轮不变，形成一个没有出口的循环；真正能推进的 `apply-translation` / `xvt apply` 从头到尾不出现在导航里。
- 用户当初显式传过 `--batch-size`（或 `--glossary`）时更糟。原子 Job 的策略与 batch size **不**回退 Job 内的快照（见上文「翻译策略与批次大小的回退」），重写会把 manifest 的 `batch_size` 与 `fingerprint` 一起改掉，手里那份已经准备好的响应随即被 `apply-translation` 的指纹校验拒收（`translation response fingerprint does not match the current manifest`），一次本可回填的等待变成要重新回填。

因此该分支额外要求 `not workflow.agent_full_translation_waiting(job)`——与上面 `qa_blocked` 让路**同一份谓词**，不另造条件。让路后由原子等待分支给出 `apply-translation` 引导；`TRANSLATE` 不在等待态、或 manifest 已经不在的等待态残留，本分支照旧生效（后者不让路正是因为那种状态下没有任何响应能回填）。

**相邻缺口（已修）**：原子分支的两条语义等待（`agent_semantic_review_waiting` / `semantic_review_waiting`）排在更前面，此前不判「整轮请求是不是最新的那一份」，于是语义等待态下再开一轮整轮 `translate` 时 `status` 仍指向已被取代的 `apply-semantic-review`（照做会静默作废用户的新一轮并留下残留死循环）。现在这两条分支前计算 `agent_full_translation_waiting(job) and full_translation_request_is_newest(job)`（与 `plan_advance_steps` 满足度早退闸门同一份组合判定），为真时让路给原子等待分支的 `apply-translation` 引导。**必须带 newest 条件**：正常语义等待（初译已回填、停在 Agent 语义校对）上 `agent_full_translation_waiting` 恒为真（manifest 仍有效、`TRANSLATE` 仍 `awaiting_input`），裸谓词让路会推荐 `apply-translation` 重放初译后回到一模一样的状态（零推进死循环）。上面「润色候选有效」那道闸门则**保持裸谓词**：语义报告失效的形态里登记次序上 `semantic_qa` 仍在 `translation_batches` 之后，给它加 newest 条件会倒退。

### 强制对齐置信度不足的死循环出口

`--align-subtitles` 与 `--allow-low-confidence-alignment` 都固化在 `job.config` 里，置信度门不过时 `ALIGN` 记 `failed`、`source_cues` 缺失，但转写 checkpoint 全在。此前这种 Job 落到「存在 checksum 有效的转写 checkpoint，可以从断点继续」，首选命令是 `continue`，`alternative_commands` 为空——而 `continue` 拿的是同一份 `input_subtitles` 与同一份 `word_transcript`，对齐是确定性的，每次都复现同一个退出码 2，用户没有任何出口。

恢复计划现在在这个状态下归 `manual_fix`，首选命令是 `xvt rebuild-source JOB --strategy asr`（它把 `align_subtitles` 置为 `false` 并优先复用 checksum 有效的 words/audio checkpoint，是真正能推进的出口；另一条出口是重新运行 `run` 调整对齐选项）。判定只看 Job 状态，不猜异常：媒体 Job、`align_subtitles is True`、未放行低置信、`subtitle_alignment` checksum 有效且其 `confidence` 低于 `minimum_alignment_confidence`，并且 **`word_transcript` 与 `input_subtitles` 两份对齐输入都 checksum 有效**。缺任一输入时重跑可能得到不同置信度，不能断言「必然失败」，那种 Job 仍按既有的转写 checkpoint 恢复处理。批处理侧 `manual_fix` 记为 `failed` 并保留恢复指令，不再反复重试一条注定失败的 `continue`。

### 强制对齐被对齐后 QA 拒绝的死循环出口

`--align-subtitles` 的第二种失败：对齐本身置信度达标，但**对齐后的字幕 QA 出 error 级问题**，强制对齐被那道门拒绝（报错点名「rerun without `--align-subtitles`」）。形态与上一节相同——`ALIGN` 记 `failed`、`source_cues` 缺失、转写 checkpoint 全在，`continue` 拿同一份 `input_subtitles` 与同一份 `word_transcript` 重跑，对齐与对齐后 QA 都是确定性的，实测连跑两次 stderr 逐字相同、退出码都是 2。此前它同样落到「存在 checksum 有效的转写 checkpoint，可以从断点继续」+ `primary_command=xvt continue`、`alternative_commands` 为空（本仓库第 9 次同类缺陷）。

恢复计划现在归 `manual_fix`，首选命令是 `xvt rebuild-source JOB --strategy asr`（实测退出码 0，之后 Job 能被驱动到 `completed`、`xvt verify` 全项 PASS）。单点实现是只读谓词 `recovery._alignment_post_qa_deadlock`，成立时返回那份报告的路径，守卫链：

- 不是纯字幕 Job（纯字幕 Job 不支持 ASR 重建，也不支持对齐）。
- `align_subtitles is True`。**自动策略**下对齐后 QA 失败不是死局：那一支会回落 ASR 并正常产出 `source_cues`（`source-selection.json` 记 `alignment_post_qa_failed`），不能被判死。
- `aligned_subtitle_qa` checksum 有效，且报告里有 error 级 issue。判据直接取自这份报告（`_qa_report_has_errors`，与译文 QA 侧同一份实现），而不是 `subtitle_alignment`：挡住对齐的就是报告里的 error 级 issue。这份报告自「对齐后 QA 报告落盘」那次改动起在抛出之前无条件登记，所以失败的 Job 上一定有。
- **`word_transcript` 与 `input_subtitles` 两份对齐输入都 checksum 有效**，与置信度门同一条守卫：缺任一输入时重跑会重新转写或重新导入，结论可能不同，不能断言「必然失败」。
- **`_source_can_be_rebuilt`**——比置信度门**多的一道**。本条的唯一出口就是 `rebuild-source --strategy asr`，而 `media_info` 失效且本地媒体也不在盘上时那条命令自己会以「source rebuild requires an available local media file」失败；推荐一条跑不起来的命令正是这条判定要修的毛病，所以不留这个角。不成立时让既有分类原样生效，那种 Job 的去向与本改动之前完全相同。刻意**不**回头给置信度门补这道守卫：那会改动一条既有判定，不在本条的范围内。

**与置信度门的关系**：两道门可以在同一个 Job 上同时成立（置信度低且对齐后 QA 也有 error），而执行侧先抛置信度门，所以本判定**排在 `_alignment_confidence_deadlock` 之后**，文案对得上先失败的那一条。两条谓词各自独立、互不覆写；测试 `AlignmentPostQaDeadlockTest::test_confidence_gate_keeps_its_own_reason_when_both_gates_trip` 钉住这个顺序。

**刻意不照抄的一条守卫**：`--allow-low-confidence-alignment` 与本条**无关**，本判定不看它。那个旗标只放行「低置信但 QA 干净」的对齐，对齐后 QA 的 error 门在它之后无条件执行（`pipeline.transcription`），照抄会让带旗标的 Job 继续卡在必然失败的 `continue` 上。

`report_paths` 带上 `aligned-subtitle-qa.json` 的绝对路径，`reason` 点名这个文件名。该字段本来就不是 `SUBTITLE_QA` stage 专属（局部重译等待带 `cue-retranslation-batches.json`、语义等待带语义 QA 报告，都在 `TRANSLATE` stage），这里属于同一种用法；`xvt status` 与命令失败时的恢复导航都按 `verbose` 渲染它（`report: <路径>`），用户不必再拿 `alignment.json` 去跟 `media.json` 的时长对账。

**没有第二条命令可推荐**，`alternative_commands` 刻意为空，理由都实测过：

- 报错点的「rerun without `--align-subtitles`」与「`--source-strategy asr`」都是 `run` 的旗标，**会创建新 Job**，推不动这一个；`align_subtitles` 固化在 `job.config` 里，除 `rebuild-source` 外没有命令会把它翻成 `false`。前者保留的是用户字幕的**文本与原时间轴**，与 `rebuild-source`（改用 ASR 文本与 ASR 时间轴）并不等价，因此只在 `reason` 里点名，不进推荐位。
- 「fix the source subtitles」在既有 Job 上**没有受支持的入口**。`prepare-source-review` / `apply-source-review-fixes` 不适用（实测以 `source review requires valid source cues` 退出码 2 拒绝——这个 Job 的源 cue 还没产出），也没有「重指源字幕」的命令（`relink-source-media` 只管源媒体）。改用户原始字幕文件本身也不起作用：`_candidate_from_job` 优先取 Job 内 checksum 有效的 `input_subtitles` 副本，实测改原文件后 `continue` 仍复现同一个失败。这同样只在 `reason` 里以「修好源字幕后重新运行 `run`」出现。
- `continue` 必然再次失败，**任何推荐位都不放**。

批处理侧 `manual_fix` 记为 `failed` 并保留恢复指令，`batch-continue` 不再每轮重撞同一个失败。**约束 4 不受影响**：只改导航分类与文案，QA 的放行与阻断判定、错误文案与退出码一字未改，强制对齐失败仍然失败。

### 转写腿重新生成出不同的源 cue 时，失效完整下游与用户意图记录

`continue` / `resume` 在源 cue 文件丢失或失效后会重新生成它（从 words 重新分段，或从输入字幕重新解析）。此前新内容登记进来后，旧译文、渲染与烧录成品仍 checksum 有效，`continue` 因此把绑定旧时间轴的译文判为已完成（违反约束 1、7）。

现在重新生成的源 cue 统一经 `pipeline.transcription.shared.register_source_cues` 登记（**唯一**入口）。它拿新内容的 checksum 与旧**登记值**（不是旧文件，触发这条路径的正是旧文件丢失或损坏）比较：

- 没有旧登记（首次转写），或新旧 checksum 相等（同一份 words 的确定性重切）：等同普通登记，什么都不失效。
- 不等：失效完整的 `downstream_of(SOURCE_CUES)`，外加三项绑定旧源 cue 的用户意图记录（`source_review_revision`、`translation_resegmentation`、`translation_review_revision`）；复位 `TRANSLATE` / `RENDER` / `BURN` / `MEDIA_QA`，清掉烧录指纹。用户输入的 `input_translation_subtitles` 照旧保留。与 `rebuild-source`、重分段同口径。

**单次写盘**：全部改动在内存里完成后只 `save_job` 一次，stage 直接改写而不调 `set_stage`（后者每调一次就写一次盘，会在「已摘掉产物、未复位 stage」之间留下崩溃窗口）。**事件顺序**：落盘之后先发 `artifact_invalidated`，再发新 `source_cues` 的 `artifact_created`；重分段的顺序相反，没有消费方依赖这个顺序。

**读回再写不触发失效**：把一份 checksum 有效的源 cue 读回再写（如只缺 `source_srt`）的路径，内容语义没变，调用方显式传 `regenerated=False`（`_finish_subtitle_job` / `_finish_resumed_source` 的这个参数刻意没有默认值，漏传直接 `TypeError`）。不按字节比较，是因为将来只要改了 `Cue` 字段或序列化格式，所有老 Job 就会被整片重译、重烧。`resume` 单独运行同样触发失效，不只是 `continue`。

**用户可见的行为变化**：API 模式会接着付费重译；Agent 模式停在 `awaiting_input`；做过人工修订的 Job，修订随旧源 cue 一起失效（有 `artifact_invalidated` 留痕）。源 QA 不放行而提前返回时，`source_srt` 等留空，下一次 `continue` 重跑转写腿，这是 fail closed。

**源侧修订在重新生成前的守卫（T7，[方案](SOURCE_REVISION_REGEN_GUARD_PLAN.md)）**：源文修订（`source_review_revision`）或重分段（`translation_resegmentation`）仍有效时，源 cue 丢失后的重新生成**必然**回退它们（登记的是修订后的版本，重新生成只能得到基线），再拿回退后的文本付费重译。所以重新生成之前先过唯一只读谓词 `pipeline.common.source_revisions_at_risk(job)`：`source_cues` 有登记但无效，且 `source_review_revision` 有效并且其 `reviewed_source_cues_checksum` 等于登记 checksum、或 `translation_resegmentation` 有效（重分段记录不带 checksum，靠「凡改写 `source_cues` 的路径都会摘掉或替换它」的不变量判定）时，返回原因文案，否则返回 `None`。`translation_review_revision` **不是**触发条件（常见情形下重新生成逐字节相同，它不会丢；作触发条件会误拦），命中时原因文案点名它也会随之失效。文案写明会回退的修订、重新生成后还会失效的东西（重译代价只在有目标语言时写，重新烧录只在 `workflow.burn` 为真时写），并把「把备份放回登记路径」排在第一。谓词只给原因、不给命令，只读。

三侧消费同一份谓词：

- `continue`：`continue_workflow` 的 `try` 内、E16 闸门之后、取 `source_cues` 之前命中，即以 `UserInputError`（退出码 2）拒绝，发 `WORKFLOW_FAILED`，Job 不改。带 `--acknowledge-subtitle-review` / `--acknowledge-translation-review` 时同样不改：CLI 在写确认记录**之前**先用入口判定的唯一实现 `workflow.continue_entry_check` 预判，命中即拒绝、确认记录不写（此前「确认记录先于 T7 写入」是有意例外，2026-12-13 起取消；事件序列与原子 Job 的例外见「[`continue` 入口的五道拒绝与确认参数预判](#continue-入口的五道拒绝与确认参数预判)」）。
- `resume`：`resume_job` 开头命中即拒绝。`rebuild-source` 不设守卫：它在调用 `resume_job` 之前已摘掉 `source_cues` 登记，谓词天然为假。
- `status`：`_build_recovery_plan` 的 `source_cues is None` 块**块首**（早于 `source_rebuild_requested` 等全部既有分支）命中即归 `manual_fix`；分支内先判 E16，与 `continue` 的判定顺序一致；`primary_command` 是 `xvt drop-source-revisions JOB`。`batch-continue` 零改动（`manual_fix` 不推进、标 failed）。

两条出口：**放回备份**（唯一不丢任何东西，需要重新生成的输入不全时是唯一走得通的）；或**确认丢弃**——`xvt drop-source-revisions JOB`（advanced）：谓词未命中以退出码 2 拒绝；命中时只摘 `source_review_revision` 与 `translation_resegmentation` 的登记（同 kind 多条一并摘），不删文件，不碰 `source_cues` 登记、下游、stage、config 与 `source_strategy`，一次 `save_job`，每项一条 `artifact_invalidated`，不新增事件类型，持有 Job 执行锁。之后 `continue`（workflow Job）/ `resume`（原子 Job）按上面 T1 的既有逻辑重新生成并失效下游，失效语义仍只有 T1 一份实现；所需输入不全时会失败，只能从备份恢复。**放回备份要在放弃之前**：源文修订放弃后再放回，源选择会被重新登记成 `asr` / `subtitles`；重分段放弃后再放回，选择不变，只丢那份重分段报告记录。

**已知残留**（见 [2026-11-28 发现清单](REVIEW_FINDINGS_2026_11_28.md)）：T6——已经被修复前的 bug 弄坏的在途 Job（源 cue 已换新、译文仍是旧时间轴）登记值与文件一致，这条入口发现不了，要在 `status` 里加只读的 `source_cues_checksum` 交叉核对。T7 已修，仍留下：① 修订文件与修订记录一起丢失（例如按 `source-review*` 通配删除）时谓词不命中，`continue` 静默重新生成；② `continue` 失败时长原因文案在「任务失败」与「恢复建议」各打印一次（既有渲染方式）；③ 原子 Job 上 E16 与 T7 同时成立时 `status` 给 E16、`resume` 推荐放弃命令（极难到达）；④ 只有 `translation_review_revision`、而重新生成需重跑 ASR 或重下平台字幕时，它仍静默失效（有 `artifact_invalidated` 留痕）。方案另登记：`status` 「可续跑」近似、`source_rebuild_requested` 永不清除、自动重放未做。

### 已存译文套不回重建后的源时间轴

> 转写腿在 `continue` / `resume` 中**自己**重新生成出不同源 cue 时的失效范围见上一节「转写腿重新生成出不同的源 cue 时，失效完整下游与用户意图记录」。

端到端 Job 上「补齐译文」这一步不一定调用翻译提供方：`workflow._ensure_translation` 会优先把 Job 内保留的 `input_translation_subtitles` 副本（退而求其次是 `config.workflow.translation_subtitles` 指向的用户原始文件）重新套到当前 `source_cues` 上。`rebuild-source --strategy asr` 换掉源时间轴之后，这份已存译文可能根本套不回去：`map_subtitle_translations` 原地失败（退出码 2），而失败发生在 `set_stage(RUNNING)` **之前**，Job 一个字节都不改。此前恢复计划照旧给 `retryable` + `primary_command=xvt continue JOB`、`alternative_commands` 为空——`continue` 失败后自荐的还是刚失败的那一条，导航零变化，用户没有出口（本仓库第 7 次同类缺陷）。

`recovery` 严格只读、不感知运行期异常，所以判定必须从 artifact + config 纯推导，和上一节的对齐置信度死局同一范式。单点实现是 `pipeline.common.pending_translation_import_blocker(job, config)`：**只读纯谓词**，不写盘、不登记 artifact、不改 stage，重叠度量直接复用 `translate.map_subtitle_translations`（连同它的 `require_timeline_overlap` 语义与 `_timeline_overlap_ratio` 阈值），不在恢复侧另造一套。`status`（`recovery._recovery_for_workflow` 的 `translate` / `import_translation` 分支）、`continue`（`_ensure_translation` 回填前的闸门）与 `rebuild-source` 收尾三处消费同一份实现与同一句诊断。

出声的条件（任一不成立就返回 `None`，让既有分类原样生效）：

- 持久化目标有 `target_language`，且质量档**不是** `polished`——polished 腿的 `_ensure_translation` 永远在自己的块里返回，draft 失效时直接 `run_translation`，从不重新套用已存译文，对它出声会把一次真能推进的 `continue` 判死。
- 取到一份待回填的译文：`input_translation_subtitles` checksum 有效时用它，否则用 `config.workflow.translation_subtitles`（取值顺序与 `_ensure_translation` 逐字一致）。两者都没有时这一步会真的去调用提供方，不归本谓词管。
- `source_cues` checksum 有效且非空（约束 9：产物有效性只认内容 checksum）。源 cue 本身不可信时断言「译文套不上」没有依据。
- 用上面两份输入真跑一次映射并失败。

诊断分两种成因，给用户的动作不同，文案因此分开：**那份文件读不出来**（用户原始文件被删或改坏，只可能出现在 `config` 那一支——artifact 那一支的 checksum 已经证明文件在）与**时间轴对不上**。两者都点名那份字幕的绝对路径，后者还带上 `map_subtitle_translations` 的实测细节。

分类是 `manual_fix` 而不是 `awaiting_input`：这不是「等一份可回填的输入」，而且 `batch` 把 `manual_fix` 归入「绝不自动推进」并记 `failed`，`batch-continue` 因此不再每轮重撞同一个失败（此前这类条目是 `retryable`）。

三条出口都实测走得通，但不等价（顺序即推荐位顺序：首选 + 两条 `alternative_commands`）：

- **首选 `xvt import-translation JOB TRANSLATED_SUBTITLE --target-language LANG`。** 导入一份对齐当前源 cue 的译文后 Job 走到 `completed`、`verify` 全项 PASS；而且 `add_artifact` 按 kind 去重，这一次导入会**顶掉**那份错位的 `input_translation_subtitles` 登记——死局本身被拆掉。字幕路径是占位符：哪一份译文对齐了新时间轴只有用户知道，导航不猜（与 `relink-source-media` 的 `NEW_MEDIA_PATH` 同款写法）。
- **备选一 `xvt drop-imported-translation JOB`。** 不打算再用这份译文时的诚实出口：两处来源一起清、带完整失效闭包，随后 `continue` 走常规重新翻译。它不需要目标语言，因此在 `alternative_commands` 里不受 `target_language` 守卫约束。详见下一节。
- **备选二 `xvt translate JOB --target-language LANG --provider <持久化 provider>`。** 同样能走到 `completed`，但它**只是绕过**：错位的 `input_translation_subtitles` 与 `config.workflow.translation_subtitles` 原样留着，再跑一次 `rebuild-source` 会在同一处复发（上面那条命令存在的理由）。`reason` 里必须讲明这一点（openai-compatible 模式下它还是真实 API 成本）。

`continue` 在这个状态下必然再次失败，**任何推荐位都不放**。`xvt resegment-translation` 也不是出口：它换的是源 cue 的切分，解决不了「这份译文对不上」；持久化了 `workflow.translation_subtitles` 的 Job 上它还有一道配置级闸门（`resegment.py`），恒以退出码 2 拒绝。

`continue` 抛出的异常类型刻意保持 `ValueError`（今天这条路径就是 `map_subtitle_translations` 的 `ValueError` 一路冒到 CLI，退出码 2），提前失败只是把同一句话说得更清楚，不顺手改调用方看得见的异常契约。`rebuild-source` 收尾同样复用 `build_recovery_plan` 的命令，不在调用点自己拼：重建完成后当场告诉用户这条路已经断了，别让他们再跑一次注定失败的 `continue` 才发现。

### 第三条出口：显式放弃这份导入译文

`xvt drop-imported-translation JOB`（advanced）是「不再用这份译文」的出口，排在 `alternative_commands` 的**第一位**（整轮重译退到第二位）。它不新增能力，是把一条既有的**隐式旁路**诚实化：今天直接跑原子 `xvt translate` 也能走到 `completed`——那条命令不看导入分支、直接改写 `translated_cues`，之后 `_ensure_translation` 在导入分支**之前**就按译文有效满足返回——但错位的 `input_translation_subtitles` 与 `config.workflow.translation_subtitles` 原样留着，实测再跑一次 `rebuild-source` 原地复发同一个死循环，而且 Job 的持久化目标仍写着「用导入译文」，解释不了自己的产物从哪来。

两条纪律，缺一条这条命令就是空话：

- **双源同时清。** 只摘 artifact 登记不行：`_ensure_translation` 的 `retained_translation or config.translation_subtitles` 会从持久化目标把它捡回来。只清 config 也不行：`plan_advance_steps` 会改口说 `translate`（那一步只看 `config.translation_subtitles`），而执行侧仍旧重新套用 Job 内那份副本。
- **必须带失效闭包。** 健康导入 Job 上只摘登记的话，`translated_cues` 仍然 checksum 有效，`_ensure_translation` 更早的一道早退直接判满足，产物**仍然来自被放弃的译文**——drop 等于没做。照 `resegment` 的纪律：`downstream_of(INPUT_TRANSLATION_SUBTITLES)`（21 个 kind）+ 这条登记自身 + stage 复位（`translate` / `subtitle_qa` / `render` / `burn` / `media_qa`）+ `clear_burn_fingerprint`。

刻意**不**并入 `translation_candidate_qa` 与 `translation_review_revision`（`resegment` 把它们显式并入）：那里的理由是重分段丢弃了 cue id、报告永久作废，而这里源 cue 一个字节都没动。两者都以内容 checksum 绑定在被放弃的那份候选上（`candidate_qa.translation_candidate_qa_issues` 比对 `candidate_cues_checksum`，`semantic_state.human_revision_scope` 先要求 `translation_reviewed_cues` 仍是当前候选），候选失效后它们自行判否；读它们的两条恢复分支又都在 `await_translation_review` 之内，而那个等待步骤要求候选有效。候选 QA 报告会在下一次候选产生时按原路径重写。

其余刻意边界：

- **保留文件，不删字节。** 导入译文是 `shutil.copy2` 进 Job 的副本（`artifacts/input-translation.srt`），摘登记不丢数据；用户原始文件更不碰。留痕按约束 7 走两层：每个被失效的 artifact 一条 `artifact_invalidated`，外加一条 `translation_import_dropped` 记下 kind、被放弃副本的路径与内容 checksum、被清掉的 `translation_subtitles` 与失效 kind 清单。路径进事件不违反约束 5（禁的是凭据与内容，路径不是），文本仍走 `create_event` 的统一脱敏。
- **两处来源都没有时以退出码 2 拒绝**，不静默成功：这条命令的全部作用就是移除某样东西，没得移时报成功会让用户以为自己改对了 Job。代价如实记：它因此**不是幂等的**，连跑两次第二次失败。
- **原子 Job（无 `config.workflow`）支持**，那里只有 artifact 一个来源，之后用 `xvt translate` 重新翻译。drop 之后 `revision.source_review_supported`（**双源**：config 或 artifact）的「正在复用导入译文」闸门会从拒绝**翻转成放行**——这是正确的（Job 确实不再复用任何导入译文），语义由 `tests/test_drop_imported_translation.py` 钉住。`resegment` 的那道闸门**不是双源，是 config-only**（详见下节），原子导入 Job 本来就不被它拦住；drop 之后重分段仍会以「缺 `translated_cues`」拒绝，只是拒绝的理由换成了真正的那一个。

### 重分段闸门为什么只看 config

`pipeline/resegment.py` 的导入译文闸门只问 `workflow.translation_subtitles`，不问 `input_translation_subtitles` 这条 artifact 登记；`pipeline/revision.py` 的 `source_review_supported` 两处都问。**这不是遗漏，两道闸门防的不是同一件事**，2026-10-18 用真实命令逐条实测确认：

- **`revision` 防的是「用户的原文↔译文配对」被改坏。** 修订源 cue 文本之后那份导入译文再也对不上，而它是用户亲手交的、系统无法重新生成——只要这份译文还在被复用，无论来自 config 还是 artifact，都不能动源文。双源是对的。
- **`resegment` 防的是「自动重新导入」的复发循环。** 持久化了 `workflow.translation_subtitles` 的 Job 上，重分段换掉时间轴后 `continue` 会把同一份译文再套一遍、再次超宽、再次要求重分段。原子导入 Job 没有那条持久化目标：重分段按失效闭包把 `input_translation_subtitles` 连同全部下游一起移出登记（文件留在盘上），Job 干净地回到 `translate`，没有东西会把旧译文捡回来。

实测对照（同一支素材、同一份译文字幕）：端到端导入 Job（`run --translation-subtitles`）上 `xvt resegment-translation` 以退出码 2 拒绝；原子导入 Job（`run --target-language` → `import-translation`）上它跑完并退出 0，6 条新 `asr_resegmented` 源 cue 落盘，`status` 给 `retryable` / `steps: translate`。

**刻意不把 `resegment` 收紧成双源。** 那会新增一条**没有出口**的拒绝：重分段要靠 `translated_cues` 量超宽，而唯一的「放弃导入译文」命令 `xvt drop-imported-translation` 会连 `translated_cues` 一起失效——实测 drop 之后 `resegment-translation` 立刻以「缺 `translated_cues`」退出码 2 失败。被收紧的用户只剩「先花钱整轮重译一遍，才被允许重分段」这一条路，而他手里本来就有一份能用来量宽度的译文。保持现状。
- **放弃不等于完成。** 命令收尾复用 `build_recovery_plan` 打印下一步（不在调用点自己拼命令）：`--provider auto` 且当前终端没有 API 配置时，随后的 `continue` 会落到 Agent 模式停在 `awaiting_input`，输出必须让用户看出「下一步是重新翻译」而不是「已经好了」。
- **覆盖保护集随之收缩。** `paths.py` 的 `_user_input_paths` 把 `config.workflow.translation_subtitles` 算作受保护的用户原始输入；清掉它之后那份文件退出保护集，Job 内那份副本也因为不再登记而退出 artifact 保护。这是正确的——Job 确实不再把它们当输入——但如实记下来：此后 `burn` / `preview` 的 `--output` 指向那两个路径不会再被拦住。`job.input` 与 `config["subtitles"]` 的保护不受影响。

## 翻译提供方身份的固化

### 固化时机

- 端到端 Job 的 `config.workflow.base_url` / `model` 允许在 `run` 时为 null，由环境变量补齐。两者都进入 API 翻译进度指纹，因此 `continue` 若在另一个环境变量不同的终端里执行，指纹会漂移、批次进度清零，还可能拿过期模型名去撞 4xx。
- openai-compatible 模式在**首个翻译批次成功后**（或全部批次都命中 checkpoint、指纹按这套身份校验通过时）把实际生效的 `base_url` / `model` 写回 `config.workflow`，与该批次的 `save_job` 一并落盘。此后 `continue` / `status` 读到非 null 值，解析提供方与指纹都不再受进程环境影响。
- `xvt translate` 在端到端 Job 上不传 `--base-url` / `--model` 时回退到 Job 固化值（与 `polish-translation` 同口径），显式传入则覆盖并按同一时机写回，保证 `translate` 与 `continue` / `status` 看到同一套身份。

### 失败不写回的原因

- 写回必须排在首个批次成功**之后**：先写回再请求，环境变量里的过期模型名会先被钉进 `job.json`，而 `continue` 没有 `--model`，用户修好环境变量也没有入口再改它。首批 4xx 后字段保持 null，修好环境变量即可直接 `continue`。
- 指纹早在解析时已按同一份 provider 配置算出，推迟写回不影响一致性。
- Agent 降级不写回（半套配置会误导下一次 `continue`）；原子 Job 没有 `config.workflow`，不写。
- `api_key` 永不落盘，仍只读当前终端的环境变量。Job 已固化身份、当前终端只缺 API Key 时，auto 模式的降级原因会点名 Job 钉住的 `model` / `base_url` 与缺失的环境变量，不静默降级。
- 换模型的途径：重新 `run`，或 `xvt translate JOB --target-language LANG --model NEW`，或直接编辑 `job.json`。

## 产物有效性校验与 checksum 记忆化

### 与 continue 同一套校验

`status` 的产物有效性判定与 `continue` 使用**同一套全量 checksum 校验**，只是同一次判定内对同一文件只哈希一次：进程内、单次调用作用域内的记忆化，不跨命令、不落盘。

### 已知且被接受的边界

记忆化的身份键含 `st_mtime_ns`，由此有一条已知且被接受的边界：在同一个只读作用域执行期间（毫秒级）把文件改成等长内容并把 mtime 恢复原值，会复用旧哈希——与 git 的 racy-timestamp 取舍同类。

`build_recovery_plan` 本身只读，但 `batch` 会把 plan 及其完成分类写入 `batch.json`，所以该窗口里的误判**可能持久化**。接受它的理由：

- 命中需要外部写入者绕过 Job 锁、精确插入首次哈希后的极短窗口。
- 无缓存时「计划返回后、落盘前」仍有更宽的同类 TOCTOU。
- `xvt verify JOB` 会在作用域外重新哈希并识破。

### 元数据只能证伪，不得证实

除上述记忆化窗口外，size、mtime 等文件元数据只能用于**证伪**（元数据与登记值不符即判失效），不得用于**证实**有效——`cp -p`、`rsync -a` 和备份还原都会保留 mtime。

既有成例同此界线：

- `add_artifact` 写后立即哈希登记。
- 所有**已登记 artifact** 的有效性（`verify_artifact` / `valid_artifact_path`）只认内容 checksum，元数据不参与。

元数据起「证实」作用的已知例外有两处，下面两节分别记录。

### 已知例外之一：烧录派生指纹里的源媒体身份

本地源媒体在 `_burn_fingerprint` 里的身份是 `{path, size, mtime_ns}`，不是内容 checksum（刻意如此：`status` 不为每次查询哈希整个视频文件，见下文「status 的成本边界」）。该指纹又是 `_burn_satisfied` 的放行条件之一，所以这里的 size+mtime **确实起了「证实」作用**：把源媒体换成一个 size 与 mtime 都相同的不同文件，`_burn_satisfied` 仍判烧录已完成，不触发重烧。

如实记录而不是承诺更强的口径。接受它的理由：

- 命中需要外部写入者精确伪造 size 与 mtime（`cp -p` / `rsync -a` 只在**同一份内容**上保留 mtime，不构成命中）。
- 源媒体是用户自己的输入文件，不是 Job 登记的产物，烧录指纹本身不含它的内容 checksum。本地媒体 Job 现在另有一份 `local_source_identity` 记着 `run` 时的内容 SHA-256（见「[本地源媒体身份](#本地源媒体身份)」），烧录满足度不消费它，但它排在前面：转写源被换成内容不同的文件时，`status` 先改判、`continue` 先拒绝，走不到这里。还会落到本例外的只有身份判定覆盖不到的情形：没有身份的旧 Job 同 size 替换，以及 `--burn-media` 指定的另一份媒体被原位替换。
- v2 proof 里存有实际源媒体内容 checksum，`relink-burned-output` 写入前会重算并比对，这条路径不受影响。
- 需要确证时，用户可以显式 `xvt burn` / `continue` 重烧。

**不要再把 `touch` 源媒体当作「让指纹失效」的手段**（本文此前如此推荐，已不成立）：元数据漂移现在走下面的内容 checksum 回退，内容没变就不判失效。要强制重烧请直接运行 `xvt burn JOB` / `xvt continue JOB`。

### 已知例外之二：本地源媒体身份的快路径

`local_source_media_check`（见「[本地源媒体身份](#本地源媒体身份)」）在身份登记的 `size`、`mtime_ns`、`ctime_ns`、`ino` **四项全同**时判源文件未变化，不哈希。这是元数据起「证实」作用的第二处，经用户批准（[方案「需要你决定的事」第 1 条](LOCAL_SOURCE_IDENTITY_PLAN.md#需要你决定的事第二轮-m8-补全)）。它比上一处强得多：

- `touch` / `utime` 能伪造 mtime，伪造不了 ctime：POSIX 规定任何写入、改名覆盖、元数据修改都会把 ctime 推到当前时间。四项全同，就意味着登记之后这个 inode 没被写过、也没被换掉。要命中得有 root 权限或者改系统时钟。
- 强度与文件系统有关：APFS 上已实测（凡是 ino 变化的操作 ctime 必然一起变）；ext4 按 POSIX 推断，CI 的 Linux 侧由先验用例实测；FAT 上退化为「size + 2 秒粒度的 mtime + 改名才变的 ino」（已实测），仍不弱于上一处；exFAT、SMB 等网络盘未实测，存疑。
- 失效的后果是退回与上一处同等的强度，不比改动前更差。

不用快路径的代价是 `status` 每次都整读源视频；`status` 完全不做源检查则会推荐一条必然被拒的 `continue`。两者都不可取。

### 指纹不匹配时的源媒体内容 checksum 回退

上面那条「只能证伪、不得证实」的通则有一个反方向的坑：元数据证伪的可能是一个**内容上完全有效**的完成态。只 `touch` 一次源媒体（内容 checksum、size、路径全不变）就会让 `status` 从 `complete` 翻成 `retryable - 烧录派生指纹已失效`，代价是整段重编码；不带 `-p` 的 `cp`、不带 `-a` 的 `rsync` 和备份还原同样触发。

因此指纹判定现在是两段式，单点实现 `workflow._burn_fingerprint_satisfied`（烧录满足度与 v2 proof 比对共用）：

- **快路径**：已登记指纹与现算的 `{path, size, mtime_ns}` 指纹相等即放行。常见情形走这里，**零额外 IO，`status` 的成本边界不变**（下文那条承诺继续成立）。
- **回退**：快路径判不匹配时才执行，要求三条**全部**成立，否则照旧判失效（fail closed）：
  1. 存在 checksum 有效的 v2 proof，且其 `fingerprint` 就是已登记那份（legacy fingerprint 拿不到这条回退）；
  2. proof 里登记的烧录时源媒体身份（`source_media_identity`）与**当前**其余指纹输入重算出的指纹仍等于已登记指纹——这一步证明指纹差异**只**来自媒体身份；
  3. 源媒体当前内容 checksum 等于 proof 登记的那份内容 checksum。

为什么这不破坏成本边界：回退只发生在**本来就要报「失效」**的那条分支上，而那条分支的后果是重新编码整部视频，一次哈希远比它便宜；快路径命中时一次额外的读都没有。

为什么第 2 条不能省：没有它，「手改 `job.json` 里的 `target_font` / `source_font` / `hardware_encoding` 后指纹漂移」会被内容 checksum 一起放过，`continue` 报「已完成」而新设置永远烧不上去。指纹的另一项输入 `translated_cues_checksum` 不需要单独判：`burn_fingerprint` 在 `artifacts.DERIVES_FROM` 里是 `burned_video` 的下游（而它派生自 `translated_cues`），改写译文的各条路径还会显式 `clear_burn_fingerprint`，proof 登记随即消失，第 1 条就不成立。媒体 `path` 漂移无害：换到另一份**内容相同**的媒体上，烧录结果本来就一致。

**已知边界**：`source_media_identity` 是本次新增的**可选**字段，只对本地媒体登记（远程媒体的身份本就是内容 checksum，不含 mtime，不会假失效）。存量 v2 proof 没有它，回退对那些 Job 不生效（仍按旧行为重烧一次），下一次由 `run` / `continue` 完成的烧录即补上。proof 文档的三个必需字段口径未变，存量 proof 的既有完成语义与 relink 资格一律不受影响。

### 源媒体不在登记路径时的导航与报错

源媒体不在登记路径时 `render` 与 `burn` 都会以 `video file does not exist: <path>` 失败（两步都要读实际媒体文件）。因此：

- **`status` / `continue` 的恢复分类**：计划只剩 `render` / `burn` 且**本地**源媒体不在登记路径时归 `manual_fix`，`reason` 点名那个路径——不推荐一条必然再次失败的 `continue`。导航给出两条出口：把源媒体**原样**放回该路径，或者（媒体是永久搬家时）用下一节的 `relink-source-media` 把持久化路径指到新位置。**`primary_command` 只在 `relink-source-media` 真的会成功时才给它**：该命令本身要求 checksum 有效的 v2 proof，拿不到就以退出码 2 失败，因此这道资格交给 workflow 侧的 `source_media_relink_available` 把关（与命令本体共用同一份判定，不在 `recovery` 就地重造）；只有 legacy fingerprint 的旧 Job 维持 `primary_command` 为 `None`，只点名那个路径。两支都**不**承诺「放回去就不必 `continue`」——指纹快路径要求 `{path, size, mtime_ns}` 全等，mtime 变了得走内容 checksum 回退，而存量 proof 缺 `source_media_identity` 时回退拿不到授权、Job 仍落到 `burn`；因此统一让用户之后重新运行 `xvt status` 看下一步。`alternative_commands` 两支都为空。刻意**不**推荐 `xvt burn JOB --media NEW`：它能产出合格成品，但不改持久化的源媒体路径，Job 会继续停在同一状态。
- **远程 Job 刻意例外**：下载产物缺失时 `continue` 能重新获取媒体，那是真出口，仍按 `retryable` 处理；缺失成品的 relink 推荐同样要求 `source_video` checksum 有效，否则也落到 `retryable` / `continue`（见「烧录 proof 与成品重新关联资格」）。
- **计划里还有 `translate` 等步骤时不拦**：那些步骤 `continue` 能真正推进。
- **`relink` 的报错**：源媒体不在原路径时报「source media is missing: `<path>`」而不是「fingerprint is stale」——指纹并没有过期，是算不出来。方向不变（两者都拒绝），只是说对了原因。

**媒体是永久搬家（而不是临时不在）时**，出口是下一节的 `xvt relink-source-media`，它把持久化路径指到新位置。**恢复导航已经接入它**：Job 具备 checksum 有效的 v2 proof 时 `primary_command` 就是 `xvt relink-source-media JOB NEW_MEDIA_PATH`，新路径位置是**占位符**——媒体搬到哪里只有用户知道，导航不猜（与 `relink-burned-output` 的 `EXISTING_VIDEO` 同款写法）。分类仍是 `manual_fix` 而不是 `awaiting_input`：这个状态确实需要人工给出新路径，而 `batch.py` 把 `manual_fix` 归入「绝不自动推进」，改分类会改变批处理语义。

## 成品画幅上限（`max_resolution`）与 `set-max-resolution`

`config.workflow.max_resolution`（成品短边上限）为 None 时 `job.json` 与 batch 文件都省略该键。**烧录派生指纹只在上限非 None 时加入 `max_resolution` 键**，所以没设上限的旧 Job 指纹逐字节不变（审查者分别用 main 与本分支代码实算，结果相同）；设置或改变上限会改变指纹，`continue` 因此重烧。

渲染腿、烧录腿与 H1 复用判定一律按成品的有效画幅（`render.effective_dimensions`，源画幅经 `pipeline.common.translation_source_media` 唯一取得）出布局报告、渲 ASS 并比对；报告记的画幅是成品画幅，换上限后旧报告不复用，照旧现场重测重渲。

`xvt set-max-resolution JOB N|none` 只写这一个字段（只适用于 `burn=True` 的 workflow Job，取不到源画幅时退出码 2 拒绝；成品画幅不变时不写入）。写入后 `continue` 按新画幅重测重烧；重测遇到 review 级问题时停下等待，此时 `status` 报 `manual_fix`（既有口径），用 `continue --acknowledge-subtitle-review` 确认。**回滚注意**：设过上限的 batch 文件，旧代码加载时会 `TypeError`，需手工删掉 `batch.json` 里的 `workflow.max_resolution` 键。

### 已有 Job 按新上限重新下载

`--max-resolution` 同时限制远程下载，但**已有 Job 的源不会自动重新下载**：源视频 checksum 有效，`continue` 没有理由重下。有两条出口：

1. `set-max-resolution N` → 删掉 `input/` 下的源视频 → `continue`。顺序不能调换：先删文件，`set-max-resolution` 读不到源画幅就报错。
2. 上限已经持久化、但源是原画时，第 1 条的第一步会 no-op：同时删掉源视频和烧录成品，再 `continue`。

**为什么只删源视频文件不够**：远程 Job 的烧录指纹用的是 `source_video` 的**登记** checksum，不是磁盘上的文件。只删文件而指纹仍匹配，Job 不会被判需要重烧；必须让指纹因上限变化而失效，或把成品一并删掉。烧录补下载**只用持久化的上限**，不用原子命令的显式值，否则补下载的低清源会被登记成持久的 `source_video`。

## 下载到无声视频（E16）：`source_audio_missing`

远程直接下载（无 Cookie / 非 YouTube）完成后，XVT 用 ffprobe 核对音轨：**没有音轨、而 yt-dlp 的格式清单里确有音频格式**（`download._has_audio_format` 的四条判据，第一条与 yt-dlp 判 `ba` 的谓词同口径、能识别 HLS 音频组）时，删掉本次下载的文件并抛 `SourceAudioMissingError`（退出码 3，文案以 `[source-audio-missing]` 开头）。远程视频本身无声、或预检失败无从判断时**不拦**。

失败会记在**两个入口**之一的 stage 上：转写阶段下载记 `ACQUIRE`，烧录补下载记 `RENDER`。判定是 `pipeline.common.source_audio_missing_failure`（唯一的只读谓词）：任意 stage 为 FAILED 且 `error` 带标记即命中。命中时：

- `status` 归 `manual_fix`，不给任何命令；排在 E16 判定之前的分支（Agent 等待、qa_blocked、relink 等）给出的必败命令，由最外层包装改判或滤掉（见下文「[E16 标记还在时 `status` 的最外层包装](#e16-标记还在时-status-的最外层包装)」）；
- `continue` 在**任何下载之前**就以退出码 3 拒绝；
- `batch-continue` 不推进该条目，标为 failed（与其他 `manual_fix` 同口径）。

**不能「重试」**：同一份格式清单、同一版 yt-dlp，结果是确定的，推荐 `retryable` + `continue` 只会让它再白下一遍视频后原地失败。远程 Job 也不能改指本地媒体（`relink-source-media` 不支持远程 Job），出口只有：手动下载带音轨的视频，用本地文件新建 `run`（已有字幕加 `--subtitles`）。升级 yt-dlp 之后仍需新建 Job。

### E16 标记还在时 `status` 的最外层包装

[方案](E16_STATUS_LEFTOVERS_PLAN.md)（2026-12-14）。`_build_recovery_plan` 有两处 E16 判定（`source_cues is None` 块里的一支，与 `_recovery_for_workflow` 里的一支），排在它们之前的分支——Agent 等待、qa_blocked 三支、`resumable` 的 `retryable`、relink、`repair_polish_draft` 等——在标记还在时照旧推荐 `continue` 一类命令。而 `continue_entry_check` 判 E16 时**不看剩余工作**，只要标记还在就以退出码 3 拒绝。这不是只能手工破坏才走得到的状态：远程烧录 Job 补下载撞 E16（记在 `RENDER`）之后再跑 `xvt translate --provider agent`，`RENDER` 上的标记保留，Job 停在 Agent 等待；修复前 `status` 推荐 `continue`，`continue` 退出码 3，失败后打印的恢复建议又是 `continue`。

现在 `build_recovery_plan` 在最外层再套一层 `recovery._with_source_audio_missing_check`，组合顺序为 base → 转写腿 → `media_info` → 本地源身份 → **E16**。本地源身份只管本地 Job，E16 只出自远程下载，两者互斥，叠放顺序不影响结果；放在最外层，是为了覆盖所有内层给出的命令（两层内层包装在 E16 命中时本来就原样返回）。

**哪些命令会撞上**：按命令动词判定（`recovery._command_hits_source_audio_missing`，与转写腿、`media_info` 两层共用 `_command_tokens`）：

- `continue`，含带 `--acknowledge-*` 的；
- 带 `--continue` 的 `apply`：回填之后进 `continue_workflow`；
- `rebuild-source`，**只在有烧录目标的远程 Job、且没有 checksum 有效的 `source_video` / `downloaded_media` 时**算：这时它必然重新下载视频、再撞 E16。有可复用媒体时它不下载，并且会清掉标记（例如用户把有音轨的下载文件放回登记路径），是可行出口，不挡；没有烧录目标时它只下载音频，E16 闸门不在那条路上。
- `resume` **不算**：源 cue 有效时它成功并清掉标记，只是有条件地失败。所以刻意不复用把 `resume` 也算进去的 `_command_enters_transcription_repair`。

**规则**：

1. `source_audio_missing_failure` 不命中：原样返回。
2. primary 会撞上：整体改判为 E16 的那一份 `manual_fix`（与 `_source_audio_missing_manual_fix` 逐字相同，与 `continue` 退出码 3 的诊断一致），不给命令；`advance_steps`、`current_stage` 等状态字段保留，与 `_recovery_for_workflow` 里的 E16 分支同形。**Agent 等待态同样整体改判**，不再列出 `apply RESPONSE` / `apply-translation`：回填会清掉标记，之后 `continue` 再下载一遍、再撞 E16，是一条绕路（2026-12-14 用户决定）。
3. primary 不会撞上，而前置或备选里有会撞上的（例如 relink 分支：primary 是 `relink-burned-output`，备选是 `continue`）：保留 base，只滤掉那几条，并在原因后加注「注意：此前下载到的视频没有音轨（该站点提供了音频格式，yt-dlp 合并时丢弃了音轨），continue 与需要重新下载视频的命令都会以 E16 诊断（退出码 3）失败，已从推荐中移除。」
4. 三处都没有会撞上的命令：原样返回。

**改判与只滤之间的不对称是有意的**：第 3 条保留下来的命令本身可行，但做完之后下一步的 `continue` 仍会撞 E16，那时 `status` 按新状态再判一次。只有 primary 本身必败时才整体改判。

包装在 `readonly_checksum_scope` 之内调用，严格只读。批处理不受影响：`batch` 只收本地目录，不会出现 E16。

**已知残留**：

- ① 原子 `xvt burn` 在远程 Job 上补下载遇到 E16 后，再跑一次仍会重下一遍、下完才报同样的错。它与下面的「标记的生命周期」同族。
- ② ~~`status` 里排在插入点之前的少数分支，在标记残留时仍可能推荐 `continue`（当时写的是「只能靠手工破坏才走得到」）~~：2026-12-14 已由上面的最外层包装处理。当时的说法与实测不符，Agent 等待态在真实流程中可达。
- ③ 预检失败时不拦。
- ④ 探测到 E16 形状时只对这一次下载追加 `--audio-multistreams` 的修法 (c)，待决策。
- ⑤ 转写入口的可读报错已由 PR-b 完成（见下节）。
- **标记的生命周期**（2026-12-14 登记）：`import-translation`、`apply` 回填、`resume`（源 cue 有效时）、成功的 `rebuild-source` 都会清掉标记（[调研 M](E16_STATUS_LEFTOVERS_PLAN.md#不做的事)）；之后 `status` 照常推荐 `continue`，`continue` 再下载一遍、再撞 E16。根因在标记的生命周期，不在 `status` 的导航。
- **E16 + 完成态 + `source_srt` 缺失**（构造可达：relink 成功后删掉 `source.srt`）：`status` 报 `complete` + `verify`，`continue` 退出码 3，而 `resume` 能修好并清掉标记。这是转写腿包装在 E16 时有意让路留下的角落。
- **relink 之后 Job 已完成，但 E16 标记还在**：`continue` 仍以退出码 3 拒绝。
- **CLI 成功路径里硬编码的「xvt continue」提示**（既有）：这些提示不经过恢复计划，最外层包装管不到。`set-max-resolution` 在 E16 Job 上退出码 0，并提示运行 `continue` 重烧，照做退出码 3（已实测）；`translate`、`retranslate-cues` 的 API 模式成功后提示「继续烧录: xvt continue」，同类（读码）。可以改走 `_print_recovery_navigation`。

### 转写入口的无声源拒绝（E16 PR-b）

需要转写（或对齐、重建时间轴）的 Job，在 `_normalize_audio` 调用 ffmpeg 之前，由 `transcription/local._reject_silent_source` 判定源媒体有没有音轨；`_normalize_audio_and_transcribe` 与 legacy 的 `remote._process_acquired_media` 两个调用方都显式传入 `media_info`（keyword-only、无默认值）。

- **触发条件**：调用方手里的 `media_info` 与这份 source 同源（`path == str(source)`），且不是 `media_info_from_remote_metadata` 合成的 `format_name="remote"`，且 `has_audio` 为假。不同源或没有 media_info 时不额外探测，照旧交给 ffmpeg——不需要下载视频的远程 Job 之后被原子 `burn` 补下了 `source_video`，`media.json` 不会刷新，不加同源条件会对有音轨的源误报。
- **拒绝前现场复核**：`resume` / `continue` 读的是旧 `media.json`，用户可能已在同一路径换上带音轨的文件，所以拒绝前 `probe_media(source)` 再探测一次；复核有音轨就照常规范化，复核仍无音轨才抛 `UserInputError`（退出码 2），不调用 ffmpeg。复核本身失败（`OSError` / `RuntimeError` / `ValueError`）说明不了「没有音轨」，不拦，交给 ffmpeg（即改动前的行为）。复核只读，不刷新 `media.json`。登记了本地源身份的 Job 原位换文件后，在 `continue` / `resume` / `rebuild-source` 入口就被身份判定拒绝（见「[本地源媒体身份](#本地源媒体身份)」），走不到这里；没有身份的旧 Job 换成大小不同的文件，也会被 `media_info` 的 size 证伪拦下。所以复核只在「没有身份的旧 Job、换成大小完全相同的文件」时才走得到，这时 `continue` 虽能越过这里，`media.json` 记的却仍是旧文件的时长与画幅（旧 Job 只能按 size 证伪，是已登记的残留）。任何出口文案都不推荐原位换文件，出口一律是新建 Job。
- **出口文案**：`源媒体没有音轨，无法转写：{source}；` 加 `pipeline.common.silent_source_exit_hint(job)`。这个纯函数只读 `job.config` 与 `job.input`，按顺序取第一条命中的规则，点名实际生效的选项：`source_rebuild_requested` 为真 → 点名 `rebuild-source --strategy asr`（**不**点名 `--source-strategy asr`，那是 `rebuild-source` 自己写进去的），有 `subtitles` 时「新建 Job，提供同一份源字幕，不做 ASR 重建」，否则「新建 Job 并提供源字幕」；`source_strategy == asr` → 新建 Job 并提供 `--subtitles`，`--source-strategy` 用 auto 或 subtitles；`align_subtitles` 为真 → 新建 Job，提供同一份源字幕、去掉 `--align-subtitles`；有 `subtitles`（防御性兜底，现有路径到不了）→ 新建 Job 并加 `--source-strategy subtitles`；其余 → 新建 Job 并提供 `--subtitles`。远程 Job 再追加两句：`--subtitles` 不能与 `--youtube-subtitles` 同用、平台有字幕时可改用平台字幕；站点其实有音频时可手动下载带音轨的视频、改用本地文件。出口一律是新建 Job：已有 Job 上没有命令能把 `source_strategy` / `align_subtitles` / `source_rebuild_requested` 改回去。`status` 的无声失败分支（下节）逐字复用同一个函数。
- **失败归属**：`NORMALIZE_AUDIO` 记 FAILED，`error_category=invalid_input`，沿用既有失败事件。`status` 归 `manual_fix`（下节）。

### 无声源失败后的 `status` 与 `rebuild-source`（E16 A 组）

[方案](E16_STATUS_SILENT_SOURCE_PLAN.md)。**识别**：唯一只读谓词 `pipeline.common.source_no_audio_failure(job)` **按 Job 状态判定、不读 `error` 文本**，所以 PR-b 的文案、PR-b 之前的 ffmpeg stderr 都能命中，旧版本留下的 Job 也覆盖到。四条同时成立时返回 `media_info` 记的源路径：

1. `NORMALIZE_AUDIO` 为 FAILED；
2. 上游 `INSPECT` / `ACQUIRE` / `IMPORT_SUBTITLES` 都不是 FAILED（上游失败更新时，下游的 FAILED 是上一轮的残留）。这份上游列表在 `common.py` 手写成常量：运行时 `IMPORT_SUBTITLES` 排在 normalize 之前，与 `StageName` 枚举顺序不同；将来在 normalize 之前新增 stage 时必须同步；
3. `media_info` checksum 有效；
4. 其内容严格 `has_audio is False` 且 `format_name != "remote"`（合成的远程元数据没真下载过）。缺键、类型不对或 JSON 解析失败一律不命中。

第 3、4 两条是「已登记的媒体元数据说没有音轨」，2026-12-14 抽成唯一只读 helper `pipeline.common.registered_media_has_no_audio(job)`（命中时返回 `media_info` 记的路径），`source_no_audio_failure` 逐字等价地改调它，`status` 的 `rebuild-source` 推荐守卫也用它（见下文），不得就地重造。它只看登记的元数据，不现场探测，也不核对它与将被复用的媒体是否同一份文件。

任何一次跑通 normalize 都会把 `NORMALIZE_AUDIO` 置为 SUCCEEDED，谓词随之解除，不会残留。

**`status` 的判定顺序**（`_build_recovery_plan` 的 `source_cues is None` 块）：T7 守卫 → **无声源失败**（2026-12-14 起也含「重建在 normalize 之前中断、登记无声、没有 checkpoint」，见下文）→ `source_rebuild_requested` 未完成 → 对齐置信度死局 → 对齐后 QA 死局 → 源字幕可续跑 / 转写 checkpoint 可续跑（两条 `retryable`）→ E16 → 远程「重新获取素材」的 `retryable` → `unrecoverable`。无声分支命中时先判 E16（防御性，与 T7 块内同构：`continue` 对 E16 最先拒绝），否则归 `manual_fix`，原因是「源媒体没有音轨（路径），当前 Job 无法生成源时间轴。」加 `silent_source_exit_hint`，`primary_command` 为 `None`（出口是新建 Job，要用户自己的字幕路径，没法替用户拼命令，与 T7 同理）。排在 T7 之后，因为 `continue` 先过 T7 守卫再转写；排在 `source_rebuild_requested` 之前，因为无声源上重跑 `rebuild-source` 必然再失败；也自然排在远程 `retryable` 之前，因为 `downloaded_media` 有效时 `continue` 直接复用同一份无声文件。CLI 失败路径打印的「恢复建议」与 `batch-continue` 汇总的 `recovery_plan.reason` 来自同一份计划，随之带上根因。

**`continue` / `resume` 不加提前拒绝**：重跑本地不用下载，远程 `downloaded_media` 有效时直接复用，只多一次 ffprobe 就会在 normalize 被同一个拒绝挡住，结果与提前拒绝相同；再加一道就多一处与 `_reject_silent_source` 同口径的判断。

**`rebuild-source` 在改动 Job 之前拒绝无声源**：没有任何转写 checkpoint（`word_transcript` 与 `normalized_audio` 都不有效）时，ASR 必然需要音频。本地在现场探测 `job.input` 之后、写 `media.json` 之前，远程在探测可复用的下载文件之后，`has_audio` 为假即抛 `UserInputError`（退出码 2）：「源媒体没有音轨，无法用 ASR 重建源时间轴：{source}；本次未改动 Job。」此时不写 `media.json`、不摘登记、不改 config、不发事件、不 `save_job`。有转写 checkpoint 时不拦：沿用 checkpoint 不需要音频（本地判断刻意不复用把 `media_info` 也算进去的 `has_checkpoint`，「`media_info` 失效、`normalized_audio` 有效」照常成功）。远程 Job 没有可复用的下载文件时不拦，照旧重新下载。旧版本留下的「重建后无声失败」Job 再跑 `rebuild-source` 会被同一句拒绝，随后打印的恢复建议来自上面的无声分支，导向新建 Job。

**`status` 不推荐必然被上面那条拒绝挡下的 `rebuild-source`**（2026-12-14，[方案](E16_STATUS_LEFTOVERS_PLAN.md)）。判据 `recovery._silent_source_without_checkpoint`：`registered_media_has_no_audio` 命中，且 `word_transcript` 与 `normalized_audio` 都不有效，与 `rebuild-source` 自己的无声拒绝同口径。`media_info` 失效时无法静态判定，维持原样。它用在三处：

- **`_source_can_be_rebuilt`**：命中时返回假，所有「可以用 ASR 重建」的推荐都随之不再给出。
- **重建在 normalize 之前就中断**（`source_rebuild_requested` 为真，`NORMALIZE_AUDIO` 不是 FAILED，所以 `source_no_audio_failure` 不命中）：并入上面的无声分支，给同一份 `manual_fix`「源媒体没有音轨（路径），当前 Job 无法生成源时间轴。」加 `silent_source_exit_hint`，不给命令。只让 `_source_can_be_rebuilt` 返回假不够：那样会落到 `retryable` + `continue`，同样在 normalize 处失败，等于把一条必败命令换成另一条。
- **源字幕 QA 有 error**：原本推荐 `rebuild-source` 的那一支，在登记无声、没有 checkpoint、非纯字幕 Job 时改给专用的 `manual_fix`：「源字幕 QA 有 error，而源媒体没有音轨（路径），无法用 ASR 重建时间轴；当前 Job 内也无法修复平台字幕的时间轴。请修好字幕后，用同一来源加 --subtitles 新建 Job。」附上源字幕 QA 报告，不给命令。不落到 `subtitle_qa_failure_guidance`：它说的「修复字幕后再继续」在这个 Job 里做不到（源文修订只改文本，`resegment` 要 ASR 的词级时间戳，源策略也改不回来），该函数本身不动；也不用 `silent_source_exit_hint`，它建议的正是这个 Job 已经在用、并且 QA 失败了的那条路。这一支只有远程平台字幕路径可达（例如 `--youtube-subtitles --source-strategy subtitles --burn`、源无音轨、平台字幕时间轴有 error）：用户自带的字幕有时间轴 error 时，在导入阶段就失败了。

**已知残留**（详见 [方案「不做的事」](E16_STATUS_SILENT_SOURCE_PLAN.md#不做的事)）：① ~~本地 Job 原位换源文件后 `continue` / `resume` 不刷新 `media.json`，会带着旧的时长与画幅跑完~~——已由「[本地源媒体身份](#本地源媒体身份)」处理（[方案](LOCAL_SOURCE_IDENTITY_PLAN.md) PR1）：换源后还有工作要做的 `continue` 与 `resume` / `rebuild-source` 一律拒绝，出口是新建 Job；原子命令由 PR2 的「[CLI 命令入口门](#cli-命令入口门)」在分派之前拒绝；② ~~源字幕 QA 有 error 时推荐 `rebuild-source` 的分支用的 `_source_can_be_rebuilt` 不看音轨，可能对无声源推荐它（当时写「实测未找到触发路径」）~~：2026-12-14 找到真实触发路径（远程平台字幕时间轴有 error、源无音轨）并已处理，见上一段；③「合成 `media_info` + `xvt resume`」这条窄路径不被识别，落回原有行为（推断）；④ 远程 Job 没有可复用的下载文件时，`rebuild-source` 仍会先改 Job、重新下载，再在 normalize 失败（之后 `status` 给出的出口是对的）。PR-b 登记的四条残留（远程无声下载被推荐 `continue`、带字幕的 `rebuild-source` 遇无声源被反复推荐 `rebuild-source`、本地无声失败原因不点名、`--source-strategy asr` 两步才到出口）已由本节处理。

2026-12-14 登记（详见 [方案「不做的事」与「实施记录」](E16_STATUS_LEFTOVERS_PLAN.md)）：

- ⑤ `registered_media_has_no_audio` 不加「同源」条件：登记的 `media_info` 与 `rebuild-source` 实际复用的媒体可能不是同一份文件。加上同源条件后，「可复用媒体已失效、`media_info` 仍有效」时 helper 不命中，又会推荐那条先改 Job、再以退出码 2 失败的 `rebuild-source`，结果更糟，所以不加。远程 Job 在这种状态下重建会重新下载同一站点的无声视频，结局仍是失败，偏悲观的结论是对的。
- ⑥ `media_info` 失效时，源字幕 QA error 那一支无法静态判定源有没有音轨，维持原样，仍可能推荐 `rebuild-source`：本地 Job 由它重新探测后在改动 Job 之前拒绝；远程 Job 没有可复用媒体时它会先重新下载、下载之后才失败（与 A 组残留④同族）。
- ⑦ 非重建的 Job 在 normalize 之前中断、登记无声、没有 checkpoint 时，`status` 仍给 `retryable` + `continue`（读码）。`continue` 会在 normalize 入口以正确的诊断失败一次，之后 `status` 进入无声分支；只多失败一次、诊断准确，可以接受。
- ⑧ 远程 Job 用 `--subtitles` 传入的用户字幕导入失败后，`status` 推荐 `retryable` + `continue`，`continue` 必然以退出码 2 再失败，恢复建议又是 `continue`（已实测，overlap 与 outside_media 都复现）。本地 Job 同一场景给 `unrecoverable`，两边口径不一致。与无声无关，同属「推荐必败命令」一类，另行处理。

## 源媒体搬家后的路径重指

`xvt relink-source-media JOB NEW_MEDIA_PATH`（advanced）是把持久化的烧录源媒体路径指到新位置的唯一入口。

**它不是新的状态机行为，是给一个已经正确的行为配一个入口。** 上一节的内容 checksum 回退本来就处理得了「媒体搬家」：路径变了、内容没变时，回退的三条件仍然全部成立（proof 里的烧录时身份重算出的指纹不变，源媒体当前内容 checksum 不变），指纹照旧判成立、Job 零重烧回到 `complete`。此前缺的只是一个受支持的方式去改那个路径——只能手改 `job.json`。

**稳态成本**：`relink-source-media` 只改 `burn_media`，proof 登记的仍是旧路径身份，指纹快路径从此永久失配，之后每次 `status` / `continue` 都走内容 checksum 回退、整份哈希一遍源媒体（可能是 GB 级），耗时与源媒体大小成正比，结论是判有效。暂不消除：消除需在 relink 时重签 v2 proof，而 proof 是约束 7 点名的授权凭据，不为性能代价去改它。

### 放行条件（全部满足才写入）

- Job 身份匹配、有持久化 workflow 目标且 `burn` 为真。
- 媒体不是远程 URL（见下）。
- 存在 checksum 有效的 `version=2` burn proof。没有它就没有可比对的基线，证明不了是同一份媒体；legacy fingerprint 不给这条出口，与 `relink-burned-output` 同口径。
- 候选文件存在且是文件，其内容 checksum 等于 proof 登记的 `source_media_checksum`。

其中「`burn` 为真」「媒体不是远程」「存在 v2 proof」三条（与候选文件无关、只看 Job 本身的条件）收敛在 `workflow.source_media_relink_blocker` 一份实现里：命令本体消费它的标签取报错文案，恢复导航消费布尔包装 `source_media_relink_available` 决定要不要把这条命令放进推荐位。两侧同口径是刻意的——只暴露「有没有 proof」会让另外两条前置条件在导航侧再写一遍，命令收紧时导航不跟着动。

任一条不满足以退出码 2 拒绝，Job 一个字节都不改。

### 写入面与事件

写 `config.workflow.burn_media`，以及在搬的就是转写源时同步 `config.local_source_identity`（三种情况见「[本地源媒体身份](#relink-source-media-同步身份)」），除此之外什么都不写。不重烧、不碰 artifact 登记、不改 stage，因此**刻意不发 artifact 事件**——`relink-burned-output` 发 `artifact_invalidated` / `artifact_created` 是因为它真的改写了 `burned_video` 的登记路径，这条命令借用那两个事件会谎报产物变动。改动落在 `job.json`（恢复依据本身），JSONL 模式下由 `cli_completed` 的 `media` 字段带出新路径。候选已经是当前生效媒体时直接返回，不写盘。

### 刻意的边界

- **不要求源媒体「当前确实缺失」**：指到另一份内容相同的副本同样安全（烧录结果本来就一致），多一道状态判定只会多一条没必要的拒绝路径。
- **`burn_media` 原本为 `None` 的 Job 照写**（媒体来自 `job.input` 的常见情形）。代价如实记录：`_burn_media_value` 是 `config.burn_media or job.input`，写入后 `burn_media` 覆盖 `job.input` 成为烧录与 QA 的媒体来源。可观察到的差异有两处，都只在后续**重跑翻译链路**时出现：`pipeline.common.translation_qa_context` 对有 `burn_media` 的 Job 改为 `probe_media(burn_media)`（而不是读 `media_info` artifact），因此布局 QA 多一次 ffprobe，且媒体若再次移走会直接探测失败而不是回落到 `media_info`；`paths.py` 的覆盖保护里，`job.input` 一直在 `_user_input_paths` 中无条件受保护，而 `burn_media` 只在它是本次烧录/预览实际使用的媒体时经 `media_path` 受保护（这一条与 `run --burn-media` 的既有行为一致，不是本命令引入的）。
- **存量 v2 proof（缺可选字段 `source_media_identity`）仍放行**：授权依据是 v2 的必需字段 `source_media_checksum`，匹配即证明是同一份媒体，写入是正确的。零重烧是回退判定的性质、不是本命令的承诺——缺身份字段时回退拿不到授权，Job 落到 `burn` 重烧一次（新 proof 随即补上该字段）。拒绝它才是把用户推回手改 `job.json` 的死角。
- **远程 Job 不支持**：媒体是 Job 内登记的下载产物（`source_video`），它在指纹里的身份本就是内容 checksum、不含路径，「搬家」这个概念不适用；把 `burn_media` 指到一个本地路径还会把媒体身份从「内容 checksum」口径换成 `{path, size, mtime_ns}` 口径，指纹必然漂移、反而逼出一次重烧。下载产物自身缺失时 `continue` 能重新获取，那是真出口。

## 本地源媒体身份

[方案](LOCAL_SOURCE_IDENTITY_PLAN.md)（PR1 已实施；PR2 按 [CLI 命令入口门方案](LOCAL_SOURCE_CLI_GATE_PLAN.md) 实施）。此前本地 Job 与它的源文件之间没有任何身份绑定：用户在原路径把源文件换成另一个文件后，Job 照样沿用旧 `media.json` 与由旧文件派生的 checkpoint，按旧时长与画幅跑 QA、把旧时间轴配到新视频上，甚至报完成（触及约束 1 / 4）。现在本地 Job 登记一份源身份，换源之后凡是还会消费源或派生状态的入口都 fail closed，`status` 如实报告，已经完成的 Job 不被改判失败。

**出口一律是新建 Job**：在原 Job 里「接受新文件、重来」要失效几乎全部产物再重跑 ASR 与付费翻译，结果与新建 Job 等价，却要维护一套半换半留的状态机。

### 登记

- **谁登记**：本地媒体 Job（`job.input` 不是 URL，`input_kind != "subtitle"`）。`run` 首次探测时写 `job.config["local_source_identity"]`（常量 `LOCAL_SOURCE_IDENTITY_KEY`）：`{path, size, mtime_ns, ctime_ns, ino, sha256}`，与 `media_info` 在同一次 `save_job` 里落盘。远程 Job、纯字幕 Job 不登记。
- **键名**刻意不叫 `source_media_identity`：那是 v2 proof 里一个 schema 不同的字段。放在 `config` 而不是 `media.json`：后者会让 `MediaInfo(**json)` 直接 TypeError；provider 协议快照不含 `config`，golden 不变。
- **防 TOCTOU**：第一次 `stat` 取在 `probe_media` **之前**，探测与哈希都落在两次 `stat` 之间（`local_source_identity_record(path, stat_before=…)`），四项不一致即以 `UserInputError` 拒绝：「源文件在登记期间被修改」。
- **`rebuild-source`**：本地分支重新探测、写 `media.json` 时，已有身份不重复整读（入口判定已证明内容未变），只做下文的重新绑定；没有身份的旧 Job 在这里补登。
- **代价**：`run` 多整读一遍源文件算 SHA-256。1 GB 文件热缓存下约多 0.33 秒，冷读未测。带 `--subtitles`、不跑规范化的 Job 原本不整读源文件，这是新增的一次。

### 判定：唯一只读谓词 `local_source_media_check`

`pipeline.common.local_source_media_check(job) -> LocalSourceCheck`（`reason`：命中时的原因文案；`path`：被判定的文件；`rebind`：供重新绑定的元数据四项）。严格只读，不写盘、不改 Job。`status`、`continue`、`batch-continue`、CLI 受限原子命令的入口门共用它，`resume` / `rebuild-source` 经下面的 `transcription_source_media_check` 共用它，不得就地重造。

远程 Job、纯字幕 Job、被判定的文件不是现存文件（缺失由既有逻辑处理）恒判未变化。被判定的文件：登记了身份时是身份里的 `path`，旧 Job 是 `job.input`。

**登记了身份时三段判定**：

1. `size` 与登记值不同：内容必然不同，判**已变化**，不哈希（纯证伪）。
2. `size`、`mtime_ns`、`ctime_ns`、`ino` 四项都与登记值相同：判**未变化**（快路径，约束 9 的第二处例外，见「[已知例外之二](#已知例外之二本地源媒体身份的快路径)」）。
3. 其余：算内容 SHA-256 与登记值比对。哈希走 `recovery.file_checksum`，在 `status` 的只读作用域内与烧录指纹回退共用记忆化。文件读不了（`OSError`，例如 `chmod 000`）时无法核验，判**未变化**：`status` 不该因此崩溃，批处理也不该把已完成的条目改判失败。这是 fail open，代价见已知残留。

**旧 Job**（没有身份，或身份缺键、类型不对，int 排除 bool）只做一项纯证伪：checksum 有效的 `media_info` 里 `path == job.input`，`size_bytes` 是正整数且不等于当前 `st_size` 时判已变化，其余判未变化。护栏：workflow 的 `burn_media` 有值、且解析后不等于 `job.input` 时不证伪——本改动之前做过 `relink-source-media` 的旧 Job，`job.input` 上可能是无关文件。ffprobe 的 `format.size` 在实测的 17 种容器上都等于 `st_size`，这条证伪可靠。

**原因文案**：「本地源媒体在 Job 创建后被换成了内容不同的文件：{path}。这个 Job 的时间轴、转写与翻译都来自原文件，不能沿用到新文件上。放回原文件后重新运行 xvt status 查看下一步；要处理新文件，请用它新建 Job。」

**转写腿入口多核一处**：`transcription_source_media_check` 在上面之外，`job.input` 存在且不是身份 `path` 时（例如 relink 到副本、原文件留在原处），把 `job.input` 的内容也与 `sha256` 比对，不同即判已变化。转写腿读的始终是 `job.input`，身份 `path` 改到副本之后它就失去了谓词的保护。`status` 与 `continue` 的门只看身份 `path`：`job.input` 上出现一个与转写无关的文件，不该让完成态 Job 被误判；`continue` 一旦要修转写腿，会经过 `resume_job`，同样被这一道挡住。

### 各入口与判定顺序

- **`status`**：在 `build_recovery_plan` 外层包装（`recovery._with_local_source_check`），写在 `readonly_checksum_scope` 之内。`_build_recovery_plan` 的内部判定顺序一处不动，不抢 relink、导入译文、E16、T7 等分支。命中时：
  - 内部计划是 `complete`，且没有剩余工作（`workflow_has_pending_work` 为假，或 Job 没有 workflow）：**保持 `complete`，只在原因后加注**「注意：本地源媒体在 Job 创建后被换成了内容不同的文件：{path}。交付物对应原文件；要处理新文件，请用它新建 Job。」交付物对应原文件，目标已经达成；改判失败会违背批处理「不把已达成目标的条目改写成 failed」的原则，让 `batch-continue` 永远返回 6。
  - 其余（`awaiting_input`、`retryable`、`manual_fix`，以及「`complete` 但转写腿要修」）：**改判 `manual_fix`、不给命令**。原因换成谓词文案；按白名单清空 `primary_command`、`prerequisite_commands`、`alternative_commands`、`input_paths`、`report_paths`、`advance_steps`；`current_stage`、`completed_stages`、`reusable_artifacts` 等状态字段保留，与 T7、无声源等 `manual_fix` 分支一致。烧录 Job 换源后原本是「烧录派生指纹已失效」的 `retryable`，也改为 `manual_fix`。
  - `status` 保持只读，不重新绑定身份。
  - 组合顺序为 base → 转写腿包装（`recovery._with_transcription_leg_check`）→ `media_info` 包装（`recovery._with_media_info_check`，2026-12-13 起）→ 本层 → E16 包装（`recovery._with_source_audio_missing_check`，2026-12-14 起）：`_with_source_audio_missing_check(job, _with_local_source_check(job, _with_media_info_check(job, _with_transcription_leg_check(job, base))))`。本层原是最外层；E16 包装只出自远程 Job，与本层互斥，叠在外面不改变本层的结论。源被换时以源身份的结论为准，与 `continue` 入口先判源身份同序。转写腿那一层见「[转写腿修复的导航与 `media_info` 补回](#转写腿修复的导航与-media_info-补回)」，`media_info` 那一层见「[渲染腿的 `media_info` 补回与第五道拒绝](#渲染腿的-media_info-补回与第五道拒绝)」，E16 那一层见「[E16 标记还在时 `status` 的最外层包装](#e16-标记还在时-status-的最外层包装)」。
- **`continue`**：在 E16 提前拒绝与 T7 守卫**之前**判定，与「还有没有工作」在同一个只读记忆化作用域里算（烧录 Job 的指纹回退不会再读一遍源文件）。命中且 `workflow_has_pending_work` 为真：任何写盘之前以 `UserInputError`（退出码 2）拒绝，Job 一个字节都不改。命中但没有剩余工作：照旧以 complete 返回，不消费源，与 `status` 的加注同口径。E16 只管远程 Job，本判定只管本地 Job，两者互斥。入口拒绝（本判定、E16、T7，以及 2026-12-13 起的第四道「转写腿补不回」与第五道「渲染腿 `media_info` 补不回」）的唯一实现是 `workflow.continue_entry_check`，带 `--acknowledge-*` 时在写确认记录之前预判（见下文「[`continue` 入口的五道拒绝与确认参数预判](#continue-入口的五道拒绝与确认参数预判)」）。
- **`resume`**：入口判定排在 T7 之前，命中即拒绝（退出码 2），不看剩余步骤：它显式重做转写腿，必然消费源文件。拒绝顺序是 源核验 → T7 → 转写腿补不回 → 重新绑定。
- **`rebuild-source`**：在「纯字幕 Job 不支持」之后、其余校验与无声源拒绝之前判定，命中即拒绝（退出码 2），不写盘。统一拒绝、不允许在旧 Job 上对新文件重建：旧 Job 里的导入译文、用户意图记录与源字幕配置都属于原文件。
- **`batch-continue`**：批处理不经 CLI，`continue_workflow` 里的判定是它的保护。条目照 `status` 分类：complete 条目照旧复用（原因带注，与 `degraded` 文案拼在同一个 `reason` 里）；其余换源条目标成 failed，`recovery_plan.reason` 带根因。退出码随之变化：原本等待中的条目改判后按失败计，带 `--fail-on-waiting` 时从 10 变成 6，不带时从 0 变成 6。
- **原子命令**：由 CLI 入口门在分派之前判定，受限命令命中即拒绝（退出码 2），零写盘、零 provider 调用；它不看剩余工作，已完成的 Job 换源后同样拒绝。见下文「[CLI 命令入口门](#cli-命令入口门)」。

「还有没有工作」由 `workflow.py` 的两个唯一判定给出：

- `transcription_leg_needs_repair(job)`：`continue` 是否要先补齐转写腿——`source_cues` 或 `source_srt` 无效，或 `"source_strategy" in job.config` 且 `source_selection_matches` 为假。`continue_workflow` 进入转写腿修复的判断就是调用它，原先就地写的三个条件已删，不留两份。`source_strategy` 守卫不能省：没有 `source_selection` 登记时 `source_selection_matches` 恒为假，缺 `source_strategy` 的旧 Job 会被判成「永远要修」。
- `workflow_has_pending_work(job, config)`：`plan_advance_steps` 非空，或 `transcription_leg_needs_repair` 为真。`plan_advance_steps` 不管转写腿：已完成的 Job 删掉 `source.srt` 后计划为空，`continue` 却仍要修它，所以只看计划判不出「没有工作」。它**只**给 `status` 的外层包装与 `continue` 的源变化门用，`continue_workflow` 的推进逻辑不用它——否则还有翻译或烧录步骤的 Job 会先进 `resume_job`，重跑源字幕 QA、重写 `source.srt` 并发出事件。

### 重新绑定

`touch`、不带 `-p` 的 `cp`、备份还原、Finder / QuickTime 写 `xattr`、`chmod` 之后，mtime / ctime / ino 会变而内容没变，判定每次都会落到第 3 段整读源文件。唯一的重新绑定函数 `rebind_local_source_identity(job, check)` 在第 3 段判定**内容相同**时，把身份的元数据四项改写为当前值并落盘（`path`、`sha256` 不变）：

- 复用调用方入口那次判定的结果，不再读一遍源文件；改写前再 `stat` 一次，与哈希**之前**那次不一致就放弃（哈希期间文件被动过）。读源遇 `OSError` 静默返回：重新绑定只是省掉下一次哈希。
- **只在持有 Job 锁、且全部拒绝判定都放行之后调用**，拒绝时 Job 一个字节都不改（E16、T7 拒绝的既有契约）：`continue` 在本判定、E16、T7 都放行之后；`resume` 在 T7 之后；`rebuild-source` 在全部拒绝判定之后、写 `media.json` 之前；CLI 受限原子命令在命令正常返回、且命令自己改写过 `job.json` 之后（见「[CLI 命令入口门](#cli-命令入口门)」）。
- 身份的元数据四项已与改写前那次 `stat` 相同时不写盘（例如 `apply --continue`：`continue_workflow` 内部刚绑定过，CLI 在命令返回后又来一次）。
- **`batch-continue` 是明确例外**：每个条目在持有 job 锁之后、按 `status` 分类之前调用一次，让 complete 条目也回到快路径。它不改变任何拒绝结论（源已换时内容不同，不会写），锁序照旧先 batch 锁、后 job 锁。
- **`status` 不调用**：元数据变动之后、下一次重新绑定之前，每次 `status` 都整读一遍源文件（见「[status 的成本边界](#status-的成本边界)」）。

### `relink-source-media` 同步身份

`relink-source-media` 搬的是**烧录媒体**（`config.burn_media or job.input`），不一定是转写源：用 `--burn-media X` 的 Job，烧录媒体是另一个文件，盲目同步会把身份写成「X 的路径 + `job.input` 的 sha256」，从此永久误判。所以只在内容校验通过之后，分三种情况：

- **已有身份，且 `sha256` 等于 proof 的 `source_media_checksum`**：搬的就是转写源。把身份的 `path` 与元数据四项改写为新位置的值，`sha256` 不变。
- **没有身份的旧 Job，且搬家前的烧录媒体就是 `job.input`**：用 proof 的 checksum 为新位置新建身份。这是有内容背书的绑定，不是「首次运行顺手绑定」；不这样做，旧路径上一旦出现大小不同的无关文件，size 证伪就会在那里误报完成态 Job。
- **其余情况不动身份**：搬的是另一个文件。

写身份前后各 `stat` 一次，不一致以 `UserInputError` 拒绝。proof 的 `source_media_checksum` 与身份的 `sha256` 是同一算法（分块 SHA-256 十六进制）。

### CLI 命令入口门

[方案](LOCAL_SOURCE_CLI_GATE_PLAN.md)（PR2，2026-12-13 实施）。PR1 只保护了 `continue` / `resume` / `rebuild-source` / 批处理 / `status`，原子命令换源后仍按旧状态运行（调研实测 `translate --provider agent`、`burn --software`、`import-translation` 都返回 0 并改写 `job.json`）。现在 `cli._execute` 在 `_hold_execution_locks` 之后、`_run_command` 之前调用 `_enforce_local_source_identity`。

**三张表态表**：每条接收 Job（带 `job_file`）的命令必须在 `cli.py` 的三张表之一表态。`tests/test_cli_command_tables.py` 强制三表两两不相交、并集等于 `build_parser()` 内省出的全集、条目数 3 / 17 / 8，以及受限表 ⊆ `_JOB_MUTATING_COMMANDS`（重新绑定时一定持锁）。**新增接收 Job 的命令必须先在三表之一表态**，漏了守卫就红。

- `_SOURCE_IDENTITY_SELF_GUARDED_COMMANDS`（自守，3 条）：`continue`、`resume`、`rebuild-source`。它们在命令内部的正确位置自己判定（`continue` 只在有剩余工作时拒绝；`resume` / `rebuild-source` 另核 `job.input`；重新绑定排在 E16 / T7 之后），门不重复判定，也复刻不了这些语义。
- `_SOURCE_IDENTITY_GATED_COMMANDS`（受限，17 条）：`apply`（全部路由，含 `--continue` 与 `--check`）、`apply-translation`、`import-translation`、`prepare-translation`、`translate`、`polish-translation`、`apply-polish-translation`、`apply-semantic-review`、`retranslate-cues`、`apply-cue-retranslation`、`apply-translation-review-fixes`、`apply-source-review-fixes`、`resegment-translation`、`set-max-resolution`、`acknowledge-translation-review`、`burn`、`preview`。它们消费源媒体，或由它派生的状态（`media_info` 的画幅与时长、旧源 cue）。
- `_SOURCE_IDENTITY_EXEMPT_COMMANDS`（豁免，8 条）：只读的 `status`、`verify`；只摘登记的 `drop-imported-translation`、`drop-source-revisions`；自身按内容 checksum 校验的 `relink-burned-output`、`relink-source-media`；只产出不进任何指纹与 QA 的候选或待编辑模板的 `build-translation-context`、`prepare-source-review`。随后真正写盘的 `apply-source-review-fixes` 仍受限；代价是换源后用户可能先白改一份模板，到 apply 时才被拒。

**门的行为**：只判定、不写盘。

- 命令不在受限表就直接返回。`load_job` 失败（`XvtError` / `OSError` / `ValueError`）时不出声，交给命令自己报原本的错。
- 判定就是 `local_source_media_check`：远程 Job、纯字幕 Job 恒判未变化，旧 Job 只做 size 证伪。命中时先建事件 sink，再抛 `UserInputError`（退出码 2）。拒绝时 Job 目录除 `.xvt.lock` 外字节不变，不调用任何 provider，也不发命令内部事件，只有一条 `cli_failed`。
- 失败输出与 `continue` 被拒时一致：人读模式有任务文件与恢复建议，JSONL 的 `cli_failed` 带 `recovery_plan`。恢复计划不一定是 `manual_fix`：已完成的 Job 换源后被原子命令拒绝时，`status` 给的是 complete 加注，`recovery_plan` 也就是它；门的原因文案已说明源被换了，两者不矛盾。`preview` 失败时照旧不带恢复计划（既有行为）。
- 门不看剩余工作：已完成的 Job 换源后，受限原子命令同样被拒（它们会拿旧状态重做一部分工作）。只有 `continue` 在没有剩余工作时放行。
- 门里不重新绑定：门看不到命令内部还有哪些拒绝（T7、E16、回填校验等），在门里改写身份会违反「拒绝时 Job 一个字节都不改」。
- `--check` 不取锁，门照常判定：`apply --check` 遇源已变化同样被拒，源只是 `touch` 过时照常放行且不改写 `job.json`。

**`burn` / `preview` 的 `--media` 豁免**：显式传了 `--media`，且 `os.path.samefile` 判定它**确定不是**身份 `path`（没有身份的旧 Job 比 `job.input`）那个文件时，门放行：用户显式选了别的媒体，换掉的源与这次烧录无关。

- `--media` 按真值判断，`--media ""` 视为没给，与 `burnin` 的 `if media:` 同口径。
- 大小写不同的路径、硬链接、符号链接、`~` 都认作同一个文件，照常判定。`samefile` 出错（例如 `--media` 指向不存在的文件、路径含 NUL）时不豁免，照常判定：豁免之后 `burn` 自己报错，会把 RENDER 记成 failed 写进 `job.json`。
- **`samefile` 判的是「同一个文件」，不是「同样的内容」**：把换上来的新文件复制一份再传给 `--media` 会被豁免。这与 PR1 方案「显式选别的文件即用户的选择」是同一语义。
- 没给 `--media` 时一律判定，哪怕持久化的 `burn_media` 是另一个文件：时间轴来自换掉的 `job.input`，要绕过就显式传 `--media`。门只比较显式的 `--media`，不解析 `burn_media` / `source_video` 那条选择链。
- `relink-source-media` 改过身份 `path` 之后，比较的是新位置，不是 `job.input`。

**正常返回后的重新绑定**：`_run_command` 正常返回之后（不看返回码，`--fail-on-waiting` 的等待态也算），下列条件全部满足才调用 `rebind_local_source_identity`：

- 命令在受限表，且未带 `--check`；
- 门的判定 `rebind` 不为 `None`，即第 3 段判定内容相同（元数据变了、内容没变）；
- **命令自己改写过 `job.json`**：门在判定之后读一次 `job.json` 字节，命令返回后再比，相同就不绑。no-op 命令（`set-max-resolution` 设成当前值、`resegment-translation` 无改动）的「未写入」承诺因此逐字成立；代价是只跑这类命令的用户，元数据变动后每次都要整读源文件。

绑定前重新 `load_job`：命令可能已经改写了 Job，不能用门里那个旧对象覆盖。这时仍持有命令取的 Job 锁。受限命令的拒绝都以异常出口，所以「正常返回」即没有拒绝，不违反「拒绝时 Job 不改」；抛异常时不绑。重新绑定失败一律静默，包括 `save_job` 写失败（最多残留一个 `.job.json.tmp`）：命令已经成功、`cli_completed` 也已发出，改报失败会让一次调用出现两个终态。

### `continue` 入口的五道拒绝与确认参数预判

`continue_workflow` 入口的五道拒绝按序是：本地源身份（还有剩余工作时）、E16、T7、转写腿补不回、渲染腿 `media_info` 补不回。后两道都是 2026-12-13 加的：

- 第四道：转写腿要修（`transcription_leg_needs_repair`）、`source_cues` 有效、`transcription_repair_blocker` 返回原因时拒绝，判定见「[转写腿修复的导航与 `media_info` 补回](#转写腿修复的导航与-media_info-补回)」。
- 第五道：`workflow.media_info_render_blocker` 返回原因时拒绝，即推进计划里还有 `burn` 以外的步骤（含 `await_*`）、而它们需要的 `media_info` 补不回，判定见「[渲染腿的 `media_info` 补回与第五道拒绝](#渲染腿的-media_info-补回与第五道拒绝)」。它要求转写腿不需要修，与第四道互斥。

五道收敛为唯一实现 `workflow.continue_entry_check(job, config, job_file) -> LocalSourceCheck`，严格只读，由 `continue_workflow` 与 CLI 的 `_cmd_continue` 共用。

- 返回 `LocalSourceCheck` 而不是原因文案：`continue_workflow` 随后的重新绑定要复用这次判定，不再整读一遍源文件。完成态换源（没有剩余工作）放行时，返回值的 `reason` 不为 `None`，调用方只在 `reason is None` 时重新绑定。
- `job_file` 由调用方传入 resolve 之后的路径，T7 文案里点名的路径与此前逐字相同。
- `continue_workflow` 仍在原来的 `try` 里调用它，不带确认参数时前三道拒绝的顺序、文案、异常类型与事件序列（`workflow_started` → `workflow_failed`）都不变；第四道被拒时事件序列相同。
- 第四道的谓词与源身份那道在同一个 `readonly_checksum_scope` 里算、共用记忆化，按序在 T7 之后才抛。它在重新绑定与任何写盘之前，被拒时 Job 一个字节都不改，原因与 `status`、`resume` 逐字相同。没有剩余工作时转写腿也不需要修，所以这一道不会误拦完成态 Job。
- 第五道的谓词（含推进计划）同样在这个作用域里算，只在前面没有命中时才算，按序在第四道之后才抛；被拒时 Job 一个字节都不改，事件序列与第四道相同，原因与 `status` 逐字相同。计划为空的完成态 Job 不会命中。

**确认参数预判**：`xvt continue --acknowledge-subtitle-review` / `--acknowledge-translation-review` 会先写确认记录（改 config、复位 stage），再进入 `continue_workflow`。现在 CLI 在写确认记录**之前**先调用 `continue_entry_check`，拒绝时确认记录不写，Job 一个字节都不改。两种确认分别只把字幕 QA 或 `TRANSLATE` stage 复位为 PENDING，不改变前四道判定的输入（源身份、剩余工作、E16 标记、源侧修订，以及源 cue、源 SRT、源选择记录与 `media_info` 的登记）。第五道还读推进计划，确认会改变计划，但结论不变：确认只把等待推进到 `render`（译文侧收尾），而 `render` 同样需要 `media_info`，确认前后计划都含 `burn` 以外的步骤。所以预判与随后的判定等价。此前「确认记录先于 T7 写入」是 T7 一节记载的有意例外，现已取消。

- **事件序列变化**：带确认参数且被预判拒绝时，只有 `cli_failed`，没有 `workflow_started` / `workflow_failed`。
- **原子 Job 例外**：没有 `config.workflow` 的 Job 跳过预判、保持现状，即先写确认记录，再由 `continue_workflow` 报「没有 workflow」（退出码 2）。字幕 QA 确认没有独立的原子命令，可能有人依赖这个副作用（推断）。
- `apply --continue`：`apply` 在受限表，换源时门在分派前就拦下，apply 那一半不写盘。E16 / T7 / 转写腿补不回 / `media.json` 失效的情形见下面的残留。

### 转写腿修复的导航与 `media_info` 补回

[方案](STATUS_TRANSCRIPTION_LEG_PLAN.md)（2026-12-13 实施）。`plan_advance_steps` 不管转写腿，`continue_workflow` 却在 `transcription_leg_needs_repair` 为真时先修它：`source_cues` 有效就调 `resume_job`。此前 `status` 只看计划，于是导航出错：

- 已完成的 Job 丢了 `source.srt`：`status` 报 complete、推荐 `verify`，`verify` 却退出码 5；
- 再丢 `media.json`：`continue` 以「job has no valid media_info checkpoint」失败（退出码 2），失败后打印的恢复建议仍是 complete 加 `verify`；
- Agent 等待态丢了同样两个文件：`status` 推荐 `continue`，照做同样失败。

**唯一只读谓词 `pipeline.common.transcription_repair_blocker(job, source_check=None)`**：判断经 `resume_job` 的 cues 有效分支修转写腿会不会失败，会失败时返回原因，否则 `None`。`source_cues` 失效时恒为 `None`，那条路径照旧由既有逻辑处理。`status`、`continue_entry_check`、`resume_job` 三处共用同一句原因，不得就地重造。按序判定，返回第一个阻碍：

1. `transcription_source_media_check` 的原因。它另核 `job.input`，`status` 的源身份外层看不到这一层。调用方已经算好这次核验时传入 `source_check`，谓词不重算。
2. `media_info` 失效且补不回。这张判定表与文案 2026-12-13 起抽成唯一实现 `pipeline.common.media_info_restore_blocker(job)`，渲染腿的补回与第五道共用（见「[渲染腿的 `media_info` 补回与第五道拒绝](#渲染腿的-media_info-补回与第五道拒绝)」）；它不看 `source_cues`，也不看源是否已被换掉：
   - 纯字幕 Job，或 `media_info` 有效：`None`。
   - 远程 Job：不就地补回。原因给出两个出口：`rebuild-source --strategy asr` 用已下载的媒体重建（会失效旧译文），或新建 Job。
   - 没有登记身份的旧 Job：不补回，出口是新建 Job。旧 Job 唯一的 size 证伪以 `media_info` 有效为前提，补回恰恰发生在它失效时；此时没有任何核验手段，补回会把可能已被换掉的文件洗成新基线。`rebuild-source` 同样无法核验。
   - 有身份，身份 `path` 不是现存文件：报身份 `path`（relink 之后它才是核验过的位置），出口是放回原文件后重新运行 `xvt status`。
   - 有身份，身份 `path` 是现存文件：`None`，可以补回。

谓词严格只读：只做 `valid_artifact_path`、`is_file` 与第 1 步的源核验，不探测、不写盘。

**`resume_job` 补回 `media_info`**：

- 拒绝顺序是 源核验 → T7 → 补不回（谓词，传入入口那次核验）→ `rebind_local_source_identity`。被拒时 Job 一个字节都不改。
- cues 有效的分支遇 `media_info` 失效时，由 `restore_media_info` 对身份 `path` 补回（2026-12-13 起由 `transcription/resume` 下移到 `pipeline.common`，函数体逐字不变，渲染腿的补回共用这一份），顺序是：
  1. `stat`，与身份的元数据四项比对；
  2. `probe_media`；
  3. 再 `stat` 比对；
  4. 写 `media.json`，`add_artifact` 登记。

  补回多发一条既有类型的 `artifact_created(media_info)` 事件。任一次 `stat` 不一致，或文件已不在，就以 `UserInputError`「源文件在补回期间被修改或移走」拒绝，不登记。非 relink 场景补回的 `media.json` 与原来逐字节相同。
- cues 有效分支补不回时，报错由原来的 `ValueError`（「job has no valid media_info checkpoint; run the job again」）改为谓词文案的 `UserInputError`，退出码同为 2。
- **cues 失效的分支不补回**：`media_info` 失效时照旧抛那条 `ValueError`，文案逐字不变。
- 补回的 `MediaInfo.path` 是身份 `path`，relink 到副本之后它与 `job.input` 不同。`_reject_silent_source` 要求 `media_info.path == str(source)`，而转写腿用的是 `job.input`，所以这类 Job 以后若走 cues 失效的分支重新转写、源又无声，无声源的提前拒绝会退化为 ffmpeg 报错。这要求「relink 到副本 + 丢 `media.json` + 之后 cues 也失效 + 源无声」同时成立，不处理。

**`continue`**：入口第四道，见上一节。被放行时 `continue_workflow` 照旧进 `resume_job`，由它补回。转写腿不需要修、而推进计划需要 `media_info` 的 Job，由渲染腿的补回处理，见下一节。

**`status`：外层包装 `recovery._with_transcription_leg_check`**。它是四层外层包装里最内的一层，之外依次是 `media_info` 包装、源身份包装与 E16 包装（见「[各入口与判定顺序](#各入口与判定顺序)」），只处理 `source_cues` 有效、`transcription_leg_needs_repair` 为真的 Job，其余原样返回。E16 命中时整个包装原样返回，因为 `continue` 先报 E16；这时 base 里的必败命令交给最外层的 E16 包装改判或滤掉。规则：

1. **base 是 `complete`**：只在 `source_srt` 失效时改判。
   - 谓词为 `None`：改判 `retryable`，原因「源字幕 SRT 缺失或失效，continue 会用现有 source cues 重新生成。」，`primary_command` 是 `continue`，原子 Job 是 `resume`。
   - 谓词返回原因：改判 `manual_fix`、不给命令。
   - `source_srt` 有效、只是源选择记录不匹配时保持 `complete`：交付物都在，改判会把已达成目标的批处理条目写成 failed。
2. **base 的 `primary_command` 会进入修复、且谓词返回原因**：改判 `manual_fix`、不给命令。「会进入修复」按命令动词判定：`shlex.split` 之后第二个 token 是 `continue`（含带 `--acknowledge-*` 的）或 `resume`，或者是带 `--continue` 的 `apply`。
3. **primary 不会进入修复**（`rebuild-source`、`drop-source-revisions`、`relink-*`、不带 `--continue` 的 `apply` 等真出口）：不改判。但谓词返回原因时，`prerequisite_commands` / `alternative_commands` 里按同一动词判定会进入修复的命令必然被拒，会被滤掉，其余字段原样保留。例如语义校对源文可疑时备选的 `apply … --continue` 与 `continue --acknowledge-translation-review`，以及成品可重新关联时备选的 `continue`。

改判 `manual_fix` 时与其余外层包装共用 `_manual_fix_without_commands`，按同一份六字段白名单清空；按动词切分命令的 `_command_tokens` 与 `media_info` 包装、E16 包装共用。包装必须在 `readonly_checksum_scope` 之内调用，严格只读。

**批处理**：规则 1 让「complete 但 `source_srt` 失效」不再报 complete，批处理里的 `_GOAL_ARTIFACT_KINDS_OUTSIDE_PLAN` 特例随之删除，见「[已完成条目的产物失效分类](#已完成条目的产物失效分类)」。

**整读次数**：relink 到副本、原文件留在 `job.input` 时，`transcription_source_media_check` 每次都要整读 `job.input`，没有快路径。

- `resume` 读 1 次。
- `continue` 读 2 次：入口第四道在只读作用域里读 1 次，`resume_job` 入口再读 1 次。方案原写 1 次，但 `resume_job` 要写盘，共享不了只读记忆化。
- 带 `--acknowledge-*` 时，CLI 预判再多读 1 次（读码推断）。
- `status` 只在需要谓词时读：base 是 complete 且 `source_srt` 失效，或主命令、前置命令、备选命令里有会进入修复的。

只在这种罕见场景发生，不影响正确性。

### 渲染腿的 `media_info` 补回与第五道拒绝

[方案](MEDIA_INFO_RENDER_LEG_PLAN.md)（2026-12-13 实施）。上一节只在转写腿修复路径上补回 `media_info`。转写腿不需要修、而推进还要走译文 QA 的 Job（还剩 `render`、等待 Agent 回填、语义校对等），都会在 `pipeline.common.translation_source_media` 失败。此前：

- `status` 推荐 `continue`，`continue` 以退出码 2 失败（`translation QA requires checksum-valid media metadata`）。失败还被记成 SUBTITLE_QA FAILED，之后 `status` 改报「字幕 QA 未通过」、`continue` 退出码 4，事后放回 `media.json` 也出不来；
- 同时丢了 `qa-translated.json` 时，`status` 反复推荐 `continue`，死循环；
- 完成态只丢 `media.json` 时推荐 `verify`，`verify` 退出码 5；
- Agent 等待态推荐 `apply`，`apply` 先写 `translated-cues.json` 再失败。

**唯一判定**（`pipeline.common`，严格只读，不得就地重造）：

- `media_info_restore_blocker(job)`：补不回的判定表与文案，见上一节第 2 步。
- `media_info_needed(job, config)`：译文侧是否需要 `media_info`。纯字幕 Job，或持久化了 `burn_media`（`translation_source_media` 这时直接探测它）时为假。转写腿不适用：它无论 `burn_media` 都要 `media_info`。
- `media_info_restorable(job, source_check=None)`：以下全部成立才为真。`media_info` 失效；`media_info_needed`；`source_cues` 有效（`resume_job` 走 cues 有效分支补回的前提）；`media_info_restore_blocker` 为 `None`；源身份判定没有命中（源已被换时不补回，交给源身份那套判定）。廉价条件在前；调用方已算好源身份判定时传入，否则现算。
- `restore_media_info(job, event_sink)`：唯一的补回实现，见上一节。
- `media_info_unavailable_message(job)`：命令自身报错的唯一文案，见下文。

`workflow.media_info_render_blocker(job, config)` 是第五道与 `status` 共用的唯一判定：渲染腿推进需要 `media_info` 而它补不回时，返回 `media_info_restore_blocker` 的文案。以下全部成立才命中：

1. 有 workflow 配置；
2. `source_cues` 有效，且 `transcription_leg_needs_repair` 为假。转写腿要修的 Job 交给第四道与 `resume_job`；远程 Job 下载中断时 cues 无效，重新获取那条路径不受影响；
3. `media_info` 失效，且 `media_info_needed` 为真；
4. 补不回；
5. 推进计划里有 `burn` 以外的步骤，包括 `await_*`：这类等待的回填本身或下一步必读 `media_info`，等不出结果。只剩 `burn` 时不命中，烧录腿直接探测媒体。

它放在 `workflow.py` 而不是 `pipeline.common`：它依赖 `plan_advance_steps` 与 `transcription_leg_needs_repair`，pipeline 包不反向依赖 workflow（与 `workflow_has_pending_work` 同理）。

**`continue`**：

- **第五道拒绝**：见「[`continue` 入口的五道拒绝与确认参数预判](#continue-入口的五道拒绝与确认参数预判)」。等待态 Job 补不回时，`continue` 由原来的「继续等」（退出码 0）改为拒绝（退出码 2）；叠加在完成态上的局部重译等待同样被拒。
- **补回**：放在转写腿处理之后、`_advance_workflow` 之前。先重新 `load_job`：`resume_job` 自己 load 并保存过，手里的对象可能已过期，用它 `add_artifact` → `save_job` 会冲掉 `resume_job` 刚写的记录（例如源 QA 等待）。然后 `media_info_restorable(job, source_check)` 为真就调 `restore_media_info`，多发一条 `artifact_created(media_info)`。传入的是入口那次源身份判定：完成态换源放行到这里时不补回。
- **补回属于自愈，不是推进**，与 `rebind_local_source_identity` 同性质。完成态 Job 也补回：`continue` 由「什么都不做」变为补回后返回 complete。「拒绝时 Job 一个字节都不改」约束的是入口五道；补回之后 `_advance_workflow` 内部仍可能停在等待或失败，这是既有行为，例如下面「已知残留」里被误记过 SUBTITLE_QA FAILED 的存量 Job。

**渲染腿的时序**：`translation._qa_and_render_translation` 在 `try` **之外**、`set_stage(SUBTITLE_QA, RUNNING)` 之前取 `translation_qa_context`。取不到时直接抛出、不改 stage：那不是 QA 结论，不能被 `except` 记成 SUBTITLE_QA FAILED。

- 这条对上下文的**所有**失败都成立，不只 `media_info` 失效：`burn_media` 或 `source_video` 探测失败（文件缺失、ffprobe 报错）、`get_workflow_config` 的 `ValueError` 同样不再写进 `stages.subtitle_qa.error`。外层 `workflow_failed` 照发，`status` 按失败前的状态导航。
- 成功路径的事件序列不变，协议快照零 diff。
- `semantic` 的三个调用点取上下文都在任何 `set_stage` 之前，`revision` 不改 stage，两处零改动。

**命令自身的报错**：`translation_source_media` 在 `media_info` 失效时改抛 `UserInputError`（原为 `ValueError`），退出码同为 2，`error_category` 随之变化。文案取 `media_info_unavailable_message`：

- **可补回**：「media.json 已失效；先运行 xvt resume JOB 补回（它会补回 media.json 并按现有 source cues 重写源字幕产物，不推进翻译与烧录），再运行 xvt status JOB 查看下一步。」
  - 不说「重试本命令」：`apply`、`apply-translation` 这类命令失败前已写过盘，重试必然失败（例如报 `job is not awaiting Agent input`），出口一律回到 `status` 导航。
  - 推荐 `resume` 而不是 `continue`：后者会推进整个工作流，可能付费翻译或重烧。
  - `resume` 实测只写 `media.json` 与 `job.json`：源 cue、源 SRT、源 QA 重写后字节相同，下游不失效。
- **补不回**：`media_info_restore_blocker` 的文案。
- **其余**（例如 `source_cues` 失效）：保留原句 `translation QA requires checksum-valid media metadata`。

同一句文案还有两处消费方：

- `resegment-translation` 直读 `media_info`。`source_cues` 与 `translated_cues` 都有效、只有 `media_info` 失效时，同样抛这句 `UserInputError`；其余缺失照旧报 `re-segmentation requires valid source_cues, translated_cues, and media_info`。
- `set-max-resolution` 同时捕获 `UserInputError`，保留 `cannot determine the burn source media dimensions: ` 前缀。

这些命令都不就地补回：否则 `apply --check` 会无锁写盘，`set-max-resolution` 的 no-op 也会写盘。

**`status`：外层包装 `recovery._with_media_info_check`**，夹在转写腿包装与源身份包装之间（源身份包装之外还有最外层的 E16 包装）。只处理同时满足以下条件的 Job，其余原样返回：`media_info` 失效、`media_info_needed` 为真、`source_cues` 有效、转写腿不需要修（要修的交给转写腿包装）、E16 未命中（`continue` 先报 E16）。源已被换时，既不可补回、`media_info_restore_blocker` 也不看换源，原样返回，交给外层的源身份包装。规则：

1. **可补回**（`media_info_restorable`）：
   - `complete`：primary 是 `verify`（`media_info` 失效时退出码 5）时换成 `xvt resume JOB`，原因加注「注意：media.json 已失效，先运行 resume 补回。」category 保持 complete，批处理照旧复用。
   - `retryable` / `awaiting_input` / `manual_fix`：primary、前置、备选三处里有 `continue` 以外会读 `media_info` 的命令时，在前置首位插入 `xvt resume JOB`，原因加注同上。只有 `continue` 时不插：`continue` 自己会补回，一条命令就够。
   - 其余类别不改。
2. **补不回**：
   - `manual_fix`：base 已给了专门的诊断与出口（例如导入译文套不回、润色草稿修复），**不改类别**。原因后追加 blocker 文案，并从 primary、前置、备选里滤掉会读的命令，primary 被滤掉就置空；不读的出口（例如 `drop-imported-translation`）保留。
   - `complete`：保持 complete，原因加注「注意：media.json 已失效且无法补回；译文侧原子命令将不可用。」
   - workflow Job 的 `retryable` / `awaiting_input`：`media_info_render_blocker` 命中时改判 `manual_fix`，原因用 blocker 文案、不给命令，与 `continue` 第五道同口径；没命中（例如只剩 `burn`）不改。
   - 原子 Job（没有 workflow 配置）的 `retryable` / `awaiting_input`：primary 会读 `media_info` 时改判 `manual_fix`，原因为 blocker 文案。

「会读 `media_info`」按命令动词判定（`_command_reads_media_info`，与转写腿包装共用 `_command_tokens`）。不在 `_MEDIA_INFO_FREE_VERBS` 里的一律算会读，`apply` 按动词整体算会读。不读的 12 个动词：`relink-burned-output`、`relink-source-media`、`drop-imported-translation`、`drop-source-revisions`、`rebuild-source`、`verify`、`burn`、`preview`、`build-translation-context`、`prepare-source-review`、`apply-source-review-fixes`（源 QA 在 `media_info` 失效时降级而不失败，见下面的残留）、`resume`（自己会补回）。

改判沿用 `_manual_fix_without_commands`。包装在 `readonly_checksum_scope` 之内调用，严格只读：可补回判定里的源身份判定与外层源身份包装共用同一份记忆化。

**批处理**：条目照 `status` 分类。

- 只丢 `media.json` 的已完成条目：照旧 completed（degraded），原因带「先运行 resume 补回」的注。
- 可补回、还要渲染的条目：`batch-continue` 跑 `continue`，补回后完成。
- 补不回、还要渲染的条目：被第五道拒绝，条目标 failed，`recovery_plan` 为 `manual_fix`、不给命令。
- 补不回的等待条目：由原来的 `awaiting_input` 改判 `manual_fix`，标 failed。批次退出码随之变化：带 `--fail-on-waiting` 时由 10 变为 6，不带时由 0 变为 6。

### 已知残留

- **不可读源 fail open**：「同 size 替换、且替换后不可读」会漏判。`continue` 的翻译与字幕 QA 步骤不读源文件，漏判时可能先推进（甚至付费翻译），到转写或烧录读文件时才失败。`resume` / `rebuild-source` 对 `job.input` 的额外比对同一口径。
- **旧的 `--burn-media` Job 不再被 size 证伪**：上面的 relink 护栏（`burn_media` 不等于 `job.input` 时不证伪）在用户一开始就显式 `--burn-media X` 时同样成立，单靠 config 区分不出「relink 搬走的」与「一开始就是另一个文件」。典型是本地纯音频 Job 配视频烧录：没有身份的这类旧 Job，`job.input` 被换成大小不同的文件后不再被证伪。
- **批处理可能把源读两遍**：`batch-continue` 遇「同 size 换了内容」时，重新绑定判定一次、`status` 分类再判一次，各整读一遍源文件。
- **旧 Job 只能按 size 证伪**：没有身份的旧 Job 被同 size 替换时判不出来；而且这条证伪以 `media_info` 有效为前提，`media_info` 失效时任何替换都判不出来（所以 `resume` / `continue` 不为旧 Job 补回 `media.json`）。带 v2 proof 的旧烧录 Job 本可以拿 proof 里的身份做更强的基线，刻意不做。
- **`--burn-media` 指定的烧录媒体被原位替换**：不在身份覆盖范围内，烧录腿照旧只重烧。
- **外部 `--subtitles` 文件被原位替换**：同类缺口，不处理。
- **远程 Job**：站点内容变了又被重新下载的情形不在本方案范围内（推断）。
- **`rebuild-source` 补登身份的边角**：「`media_info` 失效、`normalized_audio` 有效」时会给当前文件补登身份，同时复用旧文件的音频。旧 Job 被替换时可达，**不限同 size**：旧 Job 的 size 证伪以 `media_info` 有效为前提，而这条边角的前提恰恰是 `media_info` 失效（2026-12-13 更正，此前写的是「只在旧 Job 同 size 替换时可达」）。
- **relink 按 proof 建身份的边角**：旧 Job 的源如果在烧录**之前**就被同 size 替换过，按 proof 建的身份绑定的是替换后的内容。
- **计划为空时 `continue` 的两段工作不在判定里**：`subtitle_qa_failure_guidance` 与 `finalize_acknowledged_subtitle_review`。这类 Job 换源后 `status` 报 `manual_fix`（源已换），`continue` 给出 QA 引导或等待：两边都不推进，只是给的原因不同。
- ~~**既有不一致**：「已完成的 Job 删掉源 SRT」时 `status` 报 complete 而 `continue` 会修转写腿；删掉 `media.json` 和源 SRT 后 `continue` 失败、恢复建议却是「complete / verify」~~：2026-12-13 已由「[转写腿修复的导航与 `media_info` 补回](#转写腿修复的导航与-media_info-补回)」处理。
- ~~**丢了 `media.json` 而 `source.srt` 还在、Job 还剩 `render` 步骤时死循环（已实测）**：`status` 推荐 `continue`，`continue` 以退出码 2 失败，失败后的恢复建议又是 `continue`~~：2026-12-13 已由「[渲染腿的 `media_info` 补回与第五道拒绝](#渲染腿的-media_info-补回与第五道拒绝)」处理（能核验的由 `continue` 补回，补不回的在推进之前拒绝，`status` 同口径）。
- **原子命令先付费或先写盘、再失败（可选后续：CLI 门层面拦截）**：`media.json` 失效时，API 模式的 `translate` / `retranslate-cues` 先付费翻译，到译文 QA 才失败；`apply-translation`、`import-translation`、`apply-cue-retranslation`、`apply-semantic-review` 先写盘（`translated-cues.json`、`job.json` 或语义 checkpoint）再失败；原子 `acknowledge-translation-review` 先写确认记录再失败。现在报错给出可执行出口（`resume` → `status`），`status` 也会照新状态导航，但部分写入已经发生。在 CLI 门层面提前拦截要改约 18 条 `test_cli` 夹具，门的文案还会抢在命令自身的拒绝之前，2026-12-13 决定不在本次做，登记为可选后续。
- **已被误记 SUBTITLE_QA FAILED 的存量 Job**：修复之前的版本遇 `media.json` 失效时，会把 SUBTITLE_QA 记成 FAILED。本次只防新的误记，这类存量 Job 实测仍是 `status` 报「字幕 QA 未通过」（`manual_fix`、不给命令），`continue` 能核验时会先补回 `media.json`，但仍以退出码 4 失败。手工出口：删掉 Job 的 `artifacts/qa-translated.json`（译文 QA 报告），`status` 变为 `retryable` + `continue`，`continue` 重跑译文 QA 后完成；补不回的 Job 要先放回原 `media.json`。新版本上不会再进入这个状态：上下文失败不记 stage，放回 `media.json` 后 `continue` 直接完成。后续可按状态识别「SUBTITLE_QA FAILED 而译文 QA 报告有效且通过」，不读 error 文本。
- **源文修订预检在 `media_info` 失效时静默降级**：`revision._source_qa_context` 取不到 `media_info` 时不查时长越界，`apply-source-review-fixes` 因此被列为不读 `media_info` 的命令。
- **`resegment-translation` 不走源画幅的唯一取法（既有）**：它直读 `media_info` 的原始宽高，不经 `translation_source_media` 与 `render.effective_dimensions`，不认 `burn_media`，也不按 `max_resolution` 折算。
- **带 `--burn-media` 的完成态 Job 丢了 `media.json`（既有）**：译文侧不需要 `media_info`（`media_info_needed` 为假），新包装不管，`status` 仍推荐 `verify`，而 `verify` 以退出码 5 失败。
- ~~**E16 叠加等待态（既有）**：`_recovery_for_workflow` 的等待分支排在 E16 之前，「E16 + Agent 翻译等待」时 `status` 推荐 `continue`，`continue` 以退出码 3 失败（当时写「状态是合成的，现实中较难出现」）~~：2026-12-14 已由「[E16 标记还在时 `status` 的最外层包装](#e16-标记还在时-status-的最外层包装)」处理。这个状态在真实流程中可达（远程烧录 Job 补下载撞 E16 后运行 `translate --provider agent`）；`test_e16_base_is_kept` 仍钉住转写腿包装在 E16 时让路，另断言整体结果改判为 E16 的 `manual_fix`。
- **只丢源选择记录且 `media.json` 补不回（既有）**：已完成 Job 只丢源选择记录时 `status` 有意保持 complete（交付物都在），此时 `continue` 修转写腿会以退出码 2 被第四道拒绝（改动前同样是退出码 2，报的是 `ValueError`）。
- **远程 Job 不自愈 `media_info`**：可以用已下载的媒体探测或按 `remote_info` 合成，未实测，只让各处给出同一句出口。
- **cues 失效时 `status` 偏悲观**：报 `unrecoverable`，`continue` 却能重新导入用户字幕。根因在 `source_cues is None` 块里 `resumable` 的定义。
- **PR1 之前的存量 Job 丢了 `media.json` 与源 SRT 只能新建**：没有身份，不补回。其中带烧录 v2 proof 的本可以用 proof 的 `source_media_checksum` 核验源文件后补回，2026-12-13 决定本次不做。
- **源文件存在但不可读**：谓词按「现存文件」判，放行后探测失败，`status` 仍可能推荐必然失败的 `continue`。
- **`apply --continue` 遇 E16 / T7 / 转写腿补不回**：门只补了源身份这一道。其余三道成立时，apply 那一半仍先写盘，再由 `continue_workflow` 拒绝。结果等同分开跑 `apply` 再跑 `continue`，写入的是用户回填的合法结果，不属于「拒绝后改写 Job」。转写腿补不回或 E16 命中时 `status` 已不再推荐这条命令（包括备选位；E16 见「[最外层包装](#e16-标记还在时-status-的最外层包装)」），只在用户自己敲出来时出现。`media.json` 失效时，`apply` 那一半自己就要读 `media_info`，先写盘再在译文 QA 处失败，到不了第五道，见上面「原子命令先付费或先写盘、再失败」。
- **重新绑定期间按 Ctrl-C**：重新绑定发生在 `cli_completed` 之后，这时中断会落进 `_execute` 的中断分支，再发一条 interrupted 的 `cli_failed`、退出码 130，一次调用出现两个终态。窗口很窄（不哈希，只有 `stat`、两次读 `job.json` 与一次原子写），不处理。
- **Job 目录被整体搬走时不重新绑定（既有行为的连带）**：`save_job` 写的是 `output_root/jobs/<id>/job.json`，不是用户传入的路径；门比对的是用户路径的字节，看不到变化，于是不绑。保守方向，不会误绑。
- **畸形 `job.json` 打 traceback（既有）**：`{"schema_version": []}` 让 `load_job` 抛 `TypeError`，逃出门的静默捕获与 `_execute` 的异常处理；新旧代码上同样崩，与门无关。

## `xvt apply` 统一回填路由

`xvt apply JOB RESPONSE` 是统一回填入口，但路由规则依响应类型而不同。

### 路由规则

- **人工修订模板**（`source-review-*.json` / `translation-review-*.json`，CLI 生成、用户编辑后原样提交）携带 `task` 字段，按该字段路由。
- **人工修订 SRT**（固定命名 `translation-review-<fp12>.srt`）按文件名识别为修订通道，不与 `import-translation` 的字幕输入混淆。
- **Agent 翻译/润色/语义校对响应**契约（见 `translation-protocol.md`）不含 `task` 字段，按 Job 当前等待步骤路由——仅支持有持久化 `config.workflow` 目标的端到端 Job。
- **原子 Job**（无 `config.workflow`，例如单独 `xvt translate` 创建的等待）不受统一入口支持。路由不出来时**报错而不猜测**，需改用对应的显式 `apply-*` 命令。

### `--continue` 与 `--fail-on-waiting`

译文相关响应可加 `--continue` 在回填后继续同一工作流。`--fail-on-waiting` 透传给这次续跑：停在下一个等待态时返回 10；不加 `--continue` 时该旗标无作用。

源文修订会失效译文及下游，必须先独立回填并查看 `status`，因此**拒绝 `--continue` 组合**。

### 推荐命令

- 端到端 Job 上的人工 translation review：`xvt apply JOB FILE --continue`（回填并续跑同一工作流）。
- 原子 Job（无 `config.workflow`）拿不到 `--continue`，推荐命令退回 `xvt apply-translation-review-fixes JOB FILE`。
- 人工 source review 的推荐命令仍是 `xvt apply-source-review-fixes JOB FILE` 加一次显式 `status`，保持两步。

各 `apply-*` 命令保留为稳定入口，语义零改动。

### 刻意不纳入路由的命令

需要额外参数的 `apply-cue-retranslation` 与输入非 JSON 的 `import-translation` 不纳入统一路由。

局部重译现在是 `plan_advance_steps` 的一个正式等待步骤（`await_cue_retranslation` ∈ `AWAIT_STEPS`），但仍刻意不进 `_STEP_ROUTES`——`apply-cue-retranslation` 必须显式收 `--cue` 与 `--target-language`，而 `xvt apply` 的命令行里没有这两个参数、也不能从响应里安全地推出来。

理由显式登记在 `cli._UNROUTABLE_AWAIT_STEPS`。**新增等待步骤必须先登记进 `workflow.AWAIT_STEPS`，再在两张表（`_STEP_ROUTES` / `_UNROUTABLE_AWAIT_STEPS`）之一里表态**，两道都由守卫测试强制：`tests/test_workflow.py::AwaitStepsCoverageTest` 用 AST 比对 `plan_advance_steps` 实际产出的 `await_*` 与 `AWAIT_STEPS`（双向不许有差集），`tests/test_cli_command_tables.py` 管路由表。漏了第一道，`recovery` 的让路判定（`workflow_steps[0] in AWAIT_STEPS`）与 `xvt apply` 的路由会同时静默失效，两处都只是「不命中」、不报错。

## 烧录 proof 与成品重新关联资格

### proof 的签发

- `xvt burn JOB` 是独立烧录入口（advanced）。该原子命令可覆盖持久化 workflow 之外的媒体、字体和编码参数，因此**不签发 workflow v2 proof**。
- 只有 `run` / `continue` 按持久化目标完成的烧录，才登记 checksum 保护的 `version=2` `burn_fingerprint` proof，绑定 fingerprint、`burned_video` checksum 和实际源媒体内容 checksum。
- 旧 / legacy fingerprint 可按既有轻量完成语义读取，但**不能用于 relink**。

### relink 的匹配条件

`xvt relink-burned-output JOB EXISTING_VIDEO` 是已移动烧录成品的唯一重新关联入口（advanced）。仅接受 checksum 有效的 v2 proof，且以下必须**全部匹配**：

- 重算的源媒体内容 checksum
- 原 `burned_video` checksum
- 当前 fingerprint
- 媒体 QA
- 候选文件 SHA-256

重复 `burned_video` 一律 fail closed。

**判定分三步，放在一个只读 checksum 作用域里（源媒体只哈希一次）**：① 不要求源媒体的指纹比对；② 取源媒体内容 checksum；③ 与 proof 登记的 `source_media_checksum` 比较。**顺序固定**，两者同时不成立时先报更上游的指纹过期。报错因此分两种：指纹真的过期，或源媒体内容与 proof 不符，报 `fingerprint is stale`；指纹匹配但算不出源媒体内容 checksum（只会出现在远程 Job，登记的 `source_video` 缺失或 checksum 失效），报「source media content cannot be verified…」，出口是 `continue`（重新下载源媒体并重烧）。此前后一种也被报成「fingerprint is stale」，是错误归因。

**导航侧还有两道源媒体前置判定**（`burned_output_relink_recovery_available`，`status` 推荐 relink 之前先过，与命令本体同口径）：本地媒体文件必须在登记路径（只 stat，不哈希源媒体内容）；远程 Job 的 `source_video` 必须 checksum 有效（取 recovery 已算好的结果，零额外哈希）。任一不满足都不推荐 `relink-burned-output`，远程 Job 落到 `retryable`、推荐 `continue`（会重新下载并重烧），避免推荐一条必然失败的命令。

### 不具备资格的情形

legacy proof、媒体 QA、proof 或 fingerprint 无效的 Job 都不具备重新关联资格，按 `retryable` 恢复并由 `continue` 重烧。旧 Job 必须先 `continue` 重烧一次生成 v2 proof，不得宣称可直接 relink。源媒体不在原路径属另一类，报错与导航见「源媒体不在登记路径时的导航与报错」。

### 媒体 QA 放行与 proof 比对的单点实现

「媒体 QA 过了」只有一份实现 `workflow.media_qa_failure`（stage 必须 succeeded → 报告 checksum 有效 → 可解析 → `status == "pass"`，返回失败原因标签），烧录满足度、relink 资格、`relink_burned_output` 与 `recovery` 的烧录原因文案一律复用它，不得就地重造。v2 proof 的指纹比对同样单点实现 `_burn_proof_fingerprint_matches`，源媒体内容 checksum 是否参与比对由参数表达（status 侧不参与、relink 侧参与）。

刻意保留的差异：`_burn_satisfied` 要求成品**有效**而 relink 资格要求成品**已失效**；`_burn_satisfied` 不要求 `translated_cues` 有效（译文满足度单独判），relink 两处要求；`_burn_satisfied` 对「无 proof artifact 或 proof 文档不是 v2」的 legacy Job 只认指纹匹配即判完成，relink 一律要求 checksum 有效的 v2 proof。

### 烧录腿复用渲染腿的布局 QA 与 ASS

译文渲染腿（`pipeline.translation._qa_and_render_translation`）与工作流烧录腿（`pipeline.burnin.burn_translated_job`，`persist_workflow_qa=True`）此前各自算一遍同一件事：同一条 `run` / `continue` 里译文刚落盘，渲染腿按持久化目标测一次 libass 行宽、写 `qa-translated.json` 并渲出 `bilingual.ass`，紧接着烧录腿按同一份目标把两件事原样再做一遍。产物逐字相同、Job 状态正确，纯属重复做功——代价是**每次烧录多一次整轮 libass 测量**（`measure_bilingual_line_widths` 起一个 ffmpeg 进程，渲染 cue 数 × 2 帧过 `ass` 滤镜 + `bbox`），长片上按 cue 数线性增长。

现在烧录腿在 `_reusable_rendered_layout` 判定可复用时直接沿用已登记的两份产物：不重测、不重写 `qa-translated.json`、不重渲 `bilingual.ass`、不重记 `RENDER`（它已经是 `succeeded`）。**全部条件成立才复用，否则照旧现场重测重渲（fail closed）**：

- `SUBTITLE_QA` 与 `RENDER` 两个 stage 都是 `succeeded`；
- 报告 status 是 `pass` 或 `warning`。**已确认的 `needs_review` 刻意不复用**：那条路径的放行来自存档确认，`complete_qa_stage` 要为它发一条 `subtitle_review_acknowledged`（「这次放行依据哪条确认」的唯一事件证据），而布局确认正是约束 4 点名要绑定的东西，省下的一次测量不值这笔；
- `translated_subtitle_qa` 与 `bilingual_ass` 都 checksum 有效（两者都在 `downstream_of(TRANSLATED_CUES)` 的失效闭包里，译文一变登记当场被摘掉，复用不到旧产物）；
- 报告**自己**的 `layout` 块里 `measurement == "measured"`、`video_width` / `video_height` / `style_options` 与本次烧录真正要用的画幅和 `AssStyleOptions` 完全一致——画幅与字体的绑定取自那份报告被测量时的真实输入，不是「当前配置碰巧长这样」的推断，手改 `job.json` 的字体也绕不过去；
- 报告 `layout.resolved_style` 必须等于当前 `render.resolved_style_binding()` 的输出（实际生效的字体与字号）。`style_options` 只记用户的**显式覆盖**，未指定字体时它在两台机器上逐字节相同而真实字体一个是 Hiragino 一个是 Noto，所以单绑它挡不住「macOS 测量、Linux 复用」；这一项绑的是 `font_for_language` 与 `default_target_size` 推导**之后**的值。qa 报告与 ASS 渲染共用同一份推导（`render.resolved_style_binding`），因此报告记下的就是那次测量真正用的样式。引入前的旧报告没有这个键，一律不复用（fail closed）。**残留缺口**：两边都显式指定同名字体时这一项相等、照常复用，而字体文件与版本仍可能不同——那属于绑定字体**文件**身份的范围，当前不覆盖。
- 报告 `layout.wrap` 必须等于当前绑定的 `{version: 2, max_lines: 2}`（译文超宽的确定性换行规则；`version` 2 自 2026-10-24 把片假名连续段并成一个 token 起，1 是换行刚落地时的按字切）。旧报告没有该键一律不复用、照旧重测重渲：旧 QA 量的是单行，新代码烧出去的可能是两行，复用就是量的与烧的不一致；
- 本次烧录媒体的时长已知，且全部 cue 都落在时长内。媒体时长没有记进报告，所以这一项不推断而**就地重判**：时长在整份报告里只影响 `outside_media`（error 级）一条，按本次媒体重算一次即可，时长未知（0）时拒绝复用。
- 第七项：磁盘上的 `bilingual.ass` 文本必须与「按当前 cue、画幅与样式选项现在重渲」的结果**逐字相同**（`render.bilingual_ass_text`，与 `save_bilingual_ass` 同源）。前六项取自报告和当前配置，`bilingual_ass` 本身只过 `valid_artifact_path`，而它只证明「文件与登记的 checksum 一致」——原子 `xvt burn --target-font B` 会用别的字体覆写并**重新登记**它（布局 QA 报告不写盘），重新登记后这一条恒成立，于是报告记的是字体 A、成品却是 B，违反约束 4「不跨字体复用」。这一项直接比对文件内容，不管是谁改的都能挡住；读文件或重渲失败一律不复用。顺带收益：渲染代码升级而 `wrap.version` 没升时，旧 ASS 与新渲染不同，同样拒绝复用。它不改 artifact、报告、事件或 schema，在途报告与人工确认都不失效。

`layout` 块还有**第二个**整块比较的消费点：`pipeline/review.py` 的 `subtitle_review_acknowledgment` 绑定（`record.get("layout") != report.get("layout")`）。因此给 `layout` 加字段会让**在途已确认的 `needs_review`** 失效一次：报告被重算后 layout 与 checksum 都变，用户要对同样的问题重新确认。`resolved_style` 引入（2026-11-01）与 `wrap` v2 引入都走过这一遭，属预期而非回归。

术语表不参与比对：两腿都调 `required_glossary_terms(job)`，同一个 Job 必然同值，且该判定与画幅、字体、媒体一概无关。

**约束 4 不因此松动。** 放行判定仍在复用判定**之前**执行：`_assert_translated_qa_gate` 对同一份报告跑 `review_gate_satisfied`（与 `complete_qa_stage` 同口径），`failed` 或未确认的 `needs_review` 在那里就以 `RuntimeError` 拦住，烧录一帧都不会开始。复用只省掉一次**结论必然相同**的重算，不省掉任何一次判定。

**原子 `xvt burn` 不复用**（`persist_workflow_qa=False`）：它可以覆盖持久化目标之外的媒体、字体与编码参数，必须按本次实参现场校验，而且它从不紧跟在渲染腿之后，本来就没有第二遍可省。`xvt preview` 同理不变。

### status 的成本边界

普通 `status` 不会为 v2 proof 额外计算源媒体内容 checksum；内容 checksum 只在烧录落证、relink 校验，以及**指纹快路径已判不匹配**后的回退判定（见「指纹不匹配时的源媒体内容 checksum 回退」）时计算。后者不削弱这条边界：快路径命中时一次额外的读都没有，而快路径不命中的那条分支本来就要整段重编码。

本地源媒体身份判定（见「[本地源媒体身份](#本地源媒体身份)」）给普通 `status` 加了一次 `stat`；身份的元数据四项全同（快路径）时一次额外的读都没有，`size` 不同时直接判已变化、也不读。只有元数据变了而 size 没变时，`status` 才整读一遍源文件算 SHA-256，与上面的烧录回退共用同一份记忆化，同一次判定内不读两遍。**这条成本是持续的**：`status` 保持只读、不重新绑定身份，所以源文件的元数据一旦变动（`touch`、`chmod`、Finder 或 QuickTime 打开后写 `xattr`、不带 `-p` 的 `cp`、备份还原），之后**每次** `status` 都整读一遍源文件（热缓存下 1 GiB 约 0.36 秒，冷读或网络盘更慢），直到下一次会重新绑定的命令跑过：`continue`、`resume`、`rebuild-source`、`batch-continue`，以及正常返回、未带 `--check` 且自己改写过 `job.json` 的受限原子命令（见「[CLI 命令入口门](#cli-命令入口门)」）。豁免命令、带 `--check` 的命令、没有写盘的 no-op 命令都不重新绑定。转写腿外层包装另有一处整读：relink 到副本、原文件留在 `job.input`，且转写腿要修、需要判定能不能补回时，`status` 会整读一遍 `job.input`（见「[转写腿修复的导航与 `media_info` 补回](#转写腿修复的导航与-media_info-补回)」的整读次数）。`media_info` 外层包装判定「可补回」时也要跑一次源身份判定，与最外层的源身份包装在同一个作用域里共用记忆化，不多读。

`xvt status JOB` 对缺失的已登记烧录成品只做静态资格判断，不额外计算源媒体内容 checksum；符合资格时归类为 `awaiting_input`，优先给出 `relink-burned-output`，并列出显式 `continue` 重烧作为备选。
