# XVT Video Translate

[![CI](https://github.com/jiangding01/video-translate/actions/workflows/ci.yml/badge.svg)](https://github.com/jiangding01/video-translate/actions/workflows/ci.yml)

XVT 是一个本地优先的视频转写、双语字幕翻译与烧录 CLI。它以稳定的时间轴为核心，支持本地媒体、已有字幕和 YouTube URL，输出 `SRT`、`ASS`，并可选烧录为新视频。

## 能力概览

- 本地视频、音频、YouTube URL 与 HTTP/HTTPS 远程 URL 输入
- MLX Whisper 或 faster-whisper 转写，保留词级时间戳；超宽 ASR 片段会优先按语义边界切分；faster-whisper 显示真实完成比例，MLX 显示诚实的运行时长
- 导入 SRT、VTT、ASS、SSA 源字幕，默认保留原时间轴；输入字幕必须是 UTF-8（容忍 BOM）
- YouTube 平台字幕仅在显式请求时下载；新 Job 以候选 QA 和 `--source-strategy auto|subtitles|asr` 选择最终时间轴
- `xvt build-translation-context` 从源 cue 确定性抽取专名与术语候选，并可导出可审核的 glossary 骨架；零模型调用，候选只有经你审核后由 `--glossary` 传回才生效
- OpenAI-compatible Chat Completions 翻译，或 Agent 翻译批次协议；确定性语义组避免在 provider 批次边界切开句意
- 翻译断点续跑、配置指纹、429/5xx 退避和请求超时
- 已有端到端 Job 可显式补跑可恢复译文润色，支持 API checkpoint 与 Agent 回填
- 对模型生成的简体中文字幕进行保守标点收口：消除全角中文逗号和句号（句中按需替换为半角空格以保留词边界），连续句号归一为单个省略号，保留问号、分号、冒号、破折号和原有换行；导入译文、人工修订、源字幕及非简中不改写
- 原文、译文、双语 SRT，及独立中英样式的双语 ASS
- 按 cue 或时间范围生成短片段预览，复用正式 ASS 样式和烧录参数
- `conservative`、`balanced`、`compact` 三种 ASR 字幕分段预设，默认保持既有平衡行为
- 字幕 QA、媒体 QA、FFmpeg 硬件或软件烧录
- `job.json`、checksum 校验、恢复和 JSONL 结构化事件
- 单命令端到端工作流，以及基于持久化目标的 `xvt continue`
- 目录批处理、独立 Job、失败隔离和可恢复的 `batch.json` 汇总报告

时间轴只由 ASR 或源字幕决定。翻译阶段只能替换文本，不能改动 cue ID 或时间码。

## 下一阶段规划

在开始可视化校对界面之前，项目已完成 Q1–Q6.1 字幕质量闭环、R2.4 烧录成品重新关联、R3.1 provider 传输收敛和 Q7a 确定性术语候选包：翻译传输可靠性、源字幕自适应选择、既有 Job 的 ASR 源重建、语义组翻译、可恢复润色、语义校对与一次定向修复、人工修订与提示词加固，以及零模型调用的术语候选抽取与可审核 glossary 骨架导出。polished API 路径已通过公开素材真实 E2E；polished Agent 主链也已于 2026-10-11 完成真实 E2E，默认保持 `standard + faithful`。Q6.2 剩余的语义复查收敛实测已移出近期计划（离线部分保留，剩余部分需单独授权与真实 API 成本），R3.2 内容寻址缓存已取消、R3.3 待评估；Q7b（术语候选的模型推断腿）待出现真实 CJK 源 Job 触发，Q7c（把审核后的上下文接进翻译 prompt）排在最后、属协议变更。下一步是可视化校对工作台，消费现有 JSONL 事件、`job.json`、QA artifact、人工修订 SRT 和预览能力，不复制媒体、时间轴或 QA 内核。完整顺序见 [路线图](ROADMAP.md)，字幕质量设计见 [字幕质量与自适应源字幕技术方案](docs/SUBTITLE_QUALITY_PLAN.md)。

该文档同时记录已完成和待实现阶段；当前可用命令和行为仍以本 README 其他章节及 `xvt --help` 为准。

## 默认命令路径

日常优先记住三条命令；中断后先看 `status`，再执行它提示的下一步：

```text
xvt run INPUT --output DIR [--target-language LANG] [--translation-quality standard|polished] [--burn]
xvt status JOB.json
xvt continue JOB.json
```

Agent 等待输入时：

```text
xvt apply JOB.json RESPONSE
xvt apply JOB.json RESPONSE --continue  # 回填后在同一进程继续端到端任务
```

`xvt apply` 的路由规则：人工修订 JSON 模板（`source-review-*.json` / `translation-review-*.json`，CLI 生成、用户编辑后原样提交）携带 `task` 字段，按该字段路由；人工修订 SRT（`source-review-<fp12>.srt` / `translation-review-<fp12>.srt`）按固定文件名识别为对应修订通道；Agent 翻译/润色/语义校对响应不含 `task` 字段，按 Job 当前等待的步骤路由——这要求 Job 是 `run`/`batch` 创建的端到端 Job（有持久化 `config.workflow` 目标）。原子 Job（例如 advanced 用法中单独 `xvt translate` 创建的等待）不受统一入口支持，请直接使用对应的 `apply-*` 命令。局部重译（`retranslate-cues`）的响应不由 `xvt apply` 路由——`apply-cue-retranslation` 需要 `xvt apply` 拿不到的 cue ID 与目标语言：无论响应带不带 `task: retranslate_cues`，`xvt apply` 都会以退出码 2 报错并给出可复制的 `xvt apply-cue-retranslation` 命令形状（cue ID 与目标语言可从 `artifacts/cue-retranslation-batches.json` 的 `batches[].items[].id` 与 `target_language` 读出）。增加 `--continue` 可在回填成功后立即继续同一端到端任务；源文修订不接受该参数，因为它会失效译文及下游产物，回填后请先查看 `status`。各 `apply-*` 命令仍是稳定入口，行为不变。

目录批处理：

```text
xvt batch DIR --output DIR ...
xvt batch-continue BATCH.json
```

`resume`、`translate`、`burn`、`preview`、`resegment-translation`、`build-translation-context` 等是**原子/修复**入口（`xvt --help` 中标为 `[advanced]`）。端到端 Job 不要用 `resume` 代替 `continue`：前者只恢复转写 checkpoint，后者完成 `job.config.workflow` 里的目标。

## 完整命令与参数参考

人工修订（**译文与源文都支持**）可先运行 `xvt apply JOB REVIEW --check`（或显式 `apply-translation-review-fixes ... --check`）。预检校验 JSON/SRT 身份、时间轴、译文完整性、术语和行宽，返回结构化 QA；有效退出 0，无效退出 2。它不写 Job、产物或锁文件，不调用翻译 API，也不执行语义复查；`--check` 不能与 `--continue` 合用。正式提交共享同一预检，仍有译文 QA 阻断项时拒绝保存，修好后再运行 `xvt apply JOB REVIEW --continue`。**源文修订的预检同理，而且更要紧**：源文修订会失效译文、润色与全部下游、要重新付费翻译，是不可逆的那个；预检会把修订后的**源字幕 QA** 结果提前算出来，让你在写盘之前就看到改动会不会引入新问题（源文修订不支持 `--continue`，这条不变）。

译文的行宽 QA 在已知画幅时使用 FFmpeg/libass，按最终 ASS 字体、字号和描边测量。超过建议字数但实际放得下时只给 warning；实际超出可用宽度时仍需处理。中文 36 显示单位仍是建议值。无画幅或测量失败时保留原有保守限制，测量失败另有 warning。语义校对、时间轴和术语规则保持有效；不要为满足字数建议删掉原文信息。预览与烧录也检查所选媒体、字体；换画幅或字体后不能复用旧布局确认。原子 `burn` / `preview` 的临时布局检查不覆盖正式 QA，检查失败后仍可按原目标 `continue`；`run` / `continue` 保存工作流目标的布局 QA。同一条 `run` / `continue` 里译文渲染腿已经按这套画幅与字体测过时，烧录腿直接复用那份 `qa-translated.json` 与 `bilingual.ass`，不再做第二次 libass 行宽测量（画幅、字体、媒体时长任一不同，上一次测量降级到保守规则，或那份报告是靠确认放行的 `needs_review`，都照旧现场重测）。原子 `xvt burn` 不复用：它可以覆盖持久化目标之外的媒体与字体，必须按本次实参现场校验。

<!-- cli-reference:start -->

以下内容覆盖当前 CLI 的全部命令和参数。运行 `xvt --help` 查看命令列表，运行 `xvt COMMAND --help` 查看某条命令接受的参数；这里补充参数用途、默认值和容易混淆的行为。方括号表示可选项，`...` 表示可重复参数。

### 全局参数

| 参数 | 说明 |
| --- | --- |
| `--version` | 输出 XVT 版本并退出。版本号不能证明工作区代码是否最新；开发环境还应检查 Git commit 和 `xvt.__file__`。 |

### 公共参数词典

同名参数在各命令中的含义一致；每条命令实际接受的参数以其后面的命令清单为准。

| 参数 | 说明 |
| --- | --- |
| `--output PATH` | 输出目录或输出文件，具体含义由命令决定。`run`、`batch` 必填且表示输出目录；`doctor` 可用它检查目标目录；`preview`、`burn` 中表示媒体输出文件。 |
| `--json` | 输出适合程序读取的单个 JSON 文档。 |
| `--events-jsonl` | stdout 只输出 v1 JSONL 事件；人类可读进度不混入 stdout。 |
| `--engine mlx\|faster` | ASR 引擎，默认 `mlx`。选中的后端没有安装时回退到另一个：会打印 `[回退] ASR 引擎：…`、发出 `transcription_fallback` 事件，并把**实际生效的引擎**写回 `job.config.engine`（请求的引擎只留在该事件里）。 |
| `--language LANG` | 源语言代码，例如 `en`。ASR 不传时自动检测；导入字幕通常应显式提供，未传时以 `auto` 保存。 |
| `--subtitles PATH` | 显式提供源字幕；默认保留其 cue ID 和时间轴并跳过 ASR。 |
| `--source-strategy auto\|subtitles\|asr` | 源字幕选择策略，默认 `auto`。`subtitles` 强制采用候选字幕，`asr` 强制语音转写；详见下方“源字幕选择速查”。 |
| `--align-subtitles` | 对 `--subtitles` 提供的显式源字幕额外运行 ASR（平台字幕是否对齐由 `--source-strategy auto` 自行决定，不经此旗标），并按语音结果修正整体偏移或漂移。需与 `--subtitles` 同用，不能与 `--source-strategy asr` 同用。对齐结果出现 error 级字幕 QA 问题时直接失败，不会静默回退。 |
| `--min-alignment-confidence FLOAT` | 对齐结果的最低置信度，默认 `0.55`。 |
| `--allow-low-confidence-alignment` | 显式接受低于阈值的对齐结果；只放行低置信度，不放行对齐后 error 级 QA 问题，且仍需通过后续字幕 QA。 |
| `--segmentation-preset conservative\|balanced\|compact` | ASR cue 分段预设，默认 `balanced`；不改变导入字幕的既有时间轴。 |
| `--youtube-subtitles` | 对 YouTube 输入请求平台字幕候选；**不传就不会去取**，此时源选择记 `platform_subtitles_not_requested`（区别于「请求过但平台没有」的 `platform_subtitles_missing`），平台确有人工字幕时 CLI 会提示可用语言与参数。`--source-strategy subtitles` **不隐含**本旗标，两者要一起传。必须同时给 `--subtitle-language`。 |
| `--subtitle-language LANG` | 希望下载的平台字幕语言，例如 `en`。下载目录中同时存在多个语言或多个变体的字幕文件时，按该语言优先选取。 |
| `--allow-auto-subtitles` | 人工字幕不可用时允许下载 YouTube 自动字幕候选；需与 `--youtube-subtitles` 同传，单独给它不会去取任何平台字幕。 |
| `--cookies-from-browser BROWSER` | 让 yt-dlp 从指定浏览器读取登录 Cookie，例如 `chrome`；只记录浏览器名称，不持久化 Cookie 内容。 |
| `--proxy URL` | 为远程检查与下载显式指定代理；凭据会在事件和错误边界脱敏。 |
| `--translation-subtitles PATH` | 导入已有译文字幕，跳过翻译提供方并映射到源 cue 时间轴；不能与 `--glossary` 同时使用。 |
| `--target-language LANG` | 目标语言代码，例如 `zh-CN`。 |
| `--translation-quality standard\|polished` | 翻译质量链；`polished` 增加润色、语义校对和最多一次定向修复。`run` / `batch` 默认 `standard`；`prepare-translation` / `translate` 省略时回退 Job 已存设置。 |
| `--provider auto\|openai-compatible\|agent` | 翻译提供方，默认 `auto`：配置完整时调用兼容 API，否则生成 Agent 批次。Job 已固化 Base URL 与模型、当前终端只缺 API Key 时，降级原因会指名缺的是哪个环境变量。 |
| `--base-url URL` | OpenAI-compatible API 根地址；XVT 请求 `<base-url>/chat/completions`。不传时读 `XVT_TRANSLATION_BASE_URL`；端到端 Job 在首个翻译批次成功后把生效值写回 `job.config.workflow`，此后 `continue` / `status` 不再受该环境变量漂移影响。**不得带用户名密码或 query 串**（`https://user:pw@host/v1`、`https://host/v1?api-version=x`）：这类地址会被直接拒绝，凭据请放进 API Key 环境变量。 |
| `--model NAME` | 翻译模型名称。不传时读 `XVT_TRANSLATION_MODEL`；写回规则与 `--base-url` 相同。换模型请重新 `run`，或对已有 Job 执行 `xvt translate JOB --model NEW`。 |
| `--api-key-env NAME` | 保存 API Key 的环境变量名，默认 `XVT_TRANSLATION_API_KEY`；参数值是变量名，不是密钥。 |
| `--batch-size N` | 每个翻译请求最多包含的 cue 数，默认 `25`；语义组不会被批次边界拆开。 |
| `--max-retries N` | 翻译传输失败后的额外重试次数，默认 `4`（连同首次请求最多 5 次传输尝试）；退避为带抖动的指数退避（每次在上一档退避的一半到全额之间随机取值，上限 30 秒），服务端给出 `Retry-After` 时按其指定时刻等待、不加抖动；结构性无效响应另有独立纠错预算。 |
| `--timeout-seconds SECONDS` | 单次翻译 API 请求超时，默认 `180` 秒。 |
| `--glossary PATH` | JSON 术语表；命中源 cue 的术语会进入请求并由确定性 QA 检查。不能与 `--translation-subtitles` 同时使用（术语校验的前提是译文由 XVT 按术语表生成）。 |
| `--translation-style faithful\|natural\|concise` | 翻译风格，默认 `faithful`。 |
| `--burn` | 在端到端工作流中生成双语 ASS、烧录视频并执行媒体 QA。 |
| `--burn-media PATH` | 为本地纯音频 Job 显式提供烧录所需的视频。 |
| `--burn-output PATH` | 指定 `run` 的最终烧录文件；必须是安全的绝对输出路径。 |
| `--media PATH` | 为 `preview` 或原子 `burn` 指定视频媒体。 |
| `--software` | 显式强制使用软件编码。不传时优先硬件编码，仅在编码器明确失败时回退软件编码；`preview` 与原子 `burn` 不传时沿用 Job 保存的编码设置。 |
| `--target-font NAME` | 目标语言字幕字体。 |
| `--source-font NAME` | 源语言字幕字体。 |

### 源字幕选择速查

| 需求 | 推荐参数 | 行为 |
| --- | --- | --- |
| 让 XVT 自动选择 | `--source-strategy auto` | 人工平台字幕没有 error 级问题时走快速路径（`needs_review` 仍会在正式 QA 等待确认）；error 级问题先尝试对齐再回退 ASR；翻译或烧录任务中的自动字幕只作参考并最终采用 ASR。 |
| 无论质量如何都使用下载字幕 | `--source-strategy subtitles --youtube-subtitles` | 强制候选作为时间轴；正式 QA 的 `failed` 或 `needs_review` 仍会阻断任务。 |
| 不信任平台字幕，强制听写 | `--source-strategy asr` | 使用媒体音频重新生成源 cue；可同时请求下载字幕作为候选证据，但不把它作为最终时间轴。 |
| 修复旧 Job 的源时间轴 | `rebuild-source JOB --strategy asr` | 显式重建已有媒体 Job，失效旧翻译及下游，不要新建 Job。 |

### 日常命令

<details>
<summary><code>xvt run</code>：创建 Job 并执行端到端工作流</summary>

```text
xvt run INPUT --output DIR [源字幕参数] [翻译参数] [烧录参数] [--fail-on-waiting]
```

- 位置参数：`input`，本地视频、音频、字幕文件或远程 URL。
- 必填参数：`--output`。
- 源字幕与 ASR：`--engine`、`--language`、`--subtitles`、`--source-strategy`、`--align-subtitles`、`--min-alignment-confidence`、`--allow-low-confidence-alignment`、`--segmentation-preset`。
- YouTube 访问：`--youtube-subtitles`、`--subtitle-language`、`--allow-auto-subtitles`、`--cookies-from-browser`、`--proxy`。
- 翻译：`--translation-subtitles`、`--target-language`、`--translation-quality`、`--provider`、`--base-url`、`--model`、`--api-key-env`、`--batch-size`、`--max-retries`、`--timeout-seconds`、`--glossary`、`--translation-style`。
- 烧录与输出：`--burn`、`--burn-media`、`--burn-output`、`--software`、`--max-resolution`、`--target-font`、`--source-font`、`--events-jsonl`。`--max-resolution N`（成品短边上限，144–4320 的偶数）必须带 `--burn`，持久化进 workflow 配置，之后 `continue` 与原子 `burn` / `preview` 省略时都沿用它；渲染腿、布局 QA、ASS、码率与媒体 QA 都按成品画幅计算。
- 退出码：`--fail-on-waiting`。停在等待态时默认返回 0（`awaiting_input` 是 Agent 协议的正常步骤，这是承诺不是疏漏）；需要脚本区分「完成」与「等待回填」时加上它，等待态返回退出码 10；旗标只改退出码，不发 `cli_failed`，Job / batch 状态与事件流完全不变。

</details>

<details>
<summary><code>xvt status</code>：查看 Job 状态和下一步</summary>

```text
xvt status JOB_FILE [--json]
```

- 位置参数：`job_file`。
- 可选参数：`--json`。优先使用本命令提供的 `recovery_plan` / `advance_steps`，不要猜测该运行 `resume` 还是 `continue`。若烧录目标的其他静态条件和 v2 proof 均有效、但已登记成品缺失或 checksum 失效，状态为 `awaiting_input`：首选命令是 `relink-burned-output`，备选是显式 `continue` 重烧；这只表示成品**可能**可重新关联，命令仍会重新校验实际源媒体内容。
- 语义校对停在 `awaiting_input` 时，`status` 与等待终态都会按 `cue 区间: message` 摘要几行语义问题（单条截到 120 字符、最多 5 条、超出补一行「还有 N 条」），不必自己打开 `translation-semantic-qa.json` 才知道是哪几句、错在哪。完整 message 仍以报告为准，报告路径就列在摘要下面；`--json` 与 `--events-jsonl` 等机器通道不打这几行，机器消费方读报告比读截断摘要准确。
- 校验强度：`status` 对产物做与 `continue` 完全相同的全量 checksum 校验，不是「轻量版 `verify`」；同一次调用内对同一个文件只哈希一次，因此哈希量与 `verify` 相同。两者的差别在输出粒度（`status` 给恢复计划，`verify` 给逐产物 pass/warn/fail）和退出码（`status` 恒为 0，`verify` 有 fail 时为 5）。
- 本地源文件被原位换成内容不同的文件后：还有工作要做的 Job 归 `manual_fix`、不推荐命令；已完成的 Job 保持 `complete`，原因带注。见[本地源文件被原位替换](#1-单命令完成翻译与烧录)。
- 源字幕 `source.srt` 丢失或被改坏（源 cue 仍有效）时，已完成的 Job 不再报 `complete`，改报 `retryable` 并推荐 `continue`（原子 Job 推荐 `resume`），它会用现有源 cue 重新生成。`media.json` 也丢了时，登记了源文件身份、源文件仍在原位的本地 Job 由 `continue` / `resume` 重新探测补回；补不回时（远程 Job、旧版本 xvt 创建、没有登记源文件身份的 Job、源文件不在登记位置）`status` 归 `manual_fix`、不推荐 `continue` / `resume`，原因写明出口：远程 Job 可以 `rebuild-source --strategy asr` 或新建 Job，旧 Job 只能用源文件新建 Job，源文件不在就放回原位后重新运行 `status`。
- 源字幕还在、只是 `media.json` 丢失或被改坏时：能补回的（同上：登记了源文件身份、源文件仍在原位的本地 Job），推荐的 `continue` 会顺带补回；推荐的是 `apply` 等其它会读它的命令时，前置命令首位多一条 `xvt resume JOB`；已完成的 Job 推荐 `resume` 而不是 `verify`。补不回时，还要渲染或在等待回填的 Job 归 `manual_fix`、不推荐命令（原本等待中的也一样，回填必然失败），已完成的 Job 保持 `complete` 只加注。带 `--burn-media` 的 Job 译文侧不读 `media.json`，不受影响。

</details>

<details>
<summary><code>xvt continue</code>：继续端到端目标</summary>

```text
xvt continue JOB_FILE [--cookies-from-browser BROWSER] [--proxy URL]
  [--acknowledge-subtitle-review] [--acknowledge-translation-review]
  [--events-jsonl] [--fail-on-waiting]
```

- 位置参数：`job_file`。
- 远程重试：`--cookies-from-browser`、`--proxy`。
- 人工确认：`--acknowledge-subtitle-review` 只确认当前 `needs_review` 字幕 QA；`--acknowledge-translation-review` 只确认当前译文语义报告。两者都不能绕过 error 级确定性 QA。
- 本地源文件被原位换成内容不同的文件、且还有工作要做时，在写盘之前以退出码 2 拒绝；没有剩余工作时照旧报完成。带 `--acknowledge-*` 时，这道检查（连同 E16、源侧修订两道入口拒绝）在写入确认之前进行，被拒时确认不会写入。
- 源字幕还在、`media.json` 丢失或被改坏时：登记了源文件身份、源文件仍在原位的本地 Job，在推进之前重新探测补回（完成态 Job 也补回，多一条 `artifact_created` 事件）；补不回、而还有翻译、渲染或回填要做时，在写盘之前以退出码 2 拒绝，原因与 `xvt status` 相同（等待回填的 Job 也拒绝，原来是继续等、退出码 0）。
- 事件：`--events-jsonl`。
- 退出码：`--fail-on-waiting`。停在等待态时默认返回 0（`awaiting_input` 是 Agent 协议的正常步骤，这是承诺不是疏漏）；需要脚本区分「完成」与「等待回填」时加上它，等待态返回退出码 10；旗标只改退出码，不发 `cli_failed`，Job / batch 状态与事件流完全不变。

</details>

<details>
<summary><code>xvt apply</code>：自动路由 Agent 或人工修订响应</summary>

```text
xvt apply JOB_FILE RESPONSE_FILE [--check | --continue] [--events-jsonl] [--fail-on-waiting]
```

- 位置参数：`job_file`、`response_file`。
- `--check` 预检人工修订 JSON/SRT（**译文与源文两种**），不保存、不调用模型；有效返回 0，无效返回 2，不能与 `--continue` 合用。源文修订的预检会跑修订后的源字幕 QA。
- 可选参数：`--continue` 在回填成功后继续同一端到端工作流；`--events-jsonl` 输出纯 JSONL 事件。源文修订会失效译文及下游产物，因此不接受 `--continue`。
- 退出码：`--fail-on-waiting`。停在等待态时默认返回 0；加上它之后，`--continue` 的续跑停在 `awaiting_input` 时返回退出码 10；旗标只改退出码，不发 `cli_failed`，Job 状态与事件流完全不变。不加 `--continue` 时该旗标没有作用——单纯的回填不会停在等待态。
- 仅用于有持久化工作流目标且能从响应或等待状态确定路由的 Job；无法安全判断时会报错而不会猜测。

</details>

<details>
<summary><code>xvt batch</code>：串行处理目录输入</summary>

```text
xvt batch INPUT_DIRECTORY --output DIR [--recursive] [转写/翻译/烧录参数]
  [--fail-on-waiting]
```

- 位置参数：`input_directory`；必填参数：`--output`。
- 扫描：`--recursive` 递归扫描子目录；默认只扫描顶层，不进子目录。
- 转写：`--engine`、`--language`、`--source-strategy`、`--segmentation-preset`。
- 翻译：`--target-language`、`--translation-quality`、`--provider`、`--base-url`、`--model`、`--api-key-env`、`--batch-size`、`--max-retries`、`--timeout-seconds`、`--glossary`、`--translation-style`。
- 烧录与输出：`--burn`、`--software`、`--max-resolution`（必须带 `--burn`，每个 Job 各自持久化）、`--target-font`、`--source-font`、`--events-jsonl`。
- 退出码：`--fail-on-waiting`。停在等待态时默认返回 0；加上它之后，「无失败条目、有等待条目」返回退出码 10；有失败条目仍返回 6（**6 优先于 10**，失败压过等待）。

</details>

<details>
<summary><code>xvt batch-continue</code>：继续已有批处理</summary>

```text
xvt batch-continue BATCH_FILE [--events-jsonl] [--fail-on-waiting]
```

- 位置参数：`batch_file`。
- 可选参数：`--events-jsonl`。遇到 `awaiting_input` 会停止该项，不会自动重烧可能已移动、替换的烧录成品，也不会把「等待 Agent 回填」的条目记为已完成；等待项包括 Agent 翻译/润色/语义校对回填、人工译文确认、烧录成品重新关联，以及局部重译（`retranslate-cues`）回填。先按 Job 的 `status` 处理。
- 已完成条目的**中间**产物（`normalized_audio`、`word_transcript`、批次 manifest 等）失效不再改写成失败：条目仍是 `completed`，只在 `item["verification"]` 与 `batch_item_completed` 事件里标注 `degraded` 并列出失效 kind，需要逐项审计时运行 `xvt verify JOB`。交付物失效不适用此放行——缺烧录成品仍停在 relink 引导，缺 `bilingual.ass` 或 `source.srt` 会落到 `continue` 重建（前者由 `render` 零 API 成本重新渲染，后者由 `resume` 重建）；`source.srt` 与 `media.json` 都丢了且补不回 `media.json` 时（见 `xvt status`），条目标为失败，恢复建议写明出口。
- 普通模式（不加 `--events-jsonl`）会在汇总行之后逐条打印需要处理的条目：状态、`job.json` 路径、恢复建议与可复制的下一步命令（最多展开 10 条，其余提示改用 `--events-jsonl` 看全量）。所有打进终端的人读行都会转义控制字符（`\r`、ESC 等显示为 `\r` / `\x1b`，中文等正常 Unicode 不变），避免扫描到的文件名、远端视频标题或错误消息覆盖已打印的行、清屏并伪造出一条 `next:` 命令；这是全 CLI 的统一行为，不限于批处理条目导航。反过来，**stdout 上的纯产物路径清单不转义**——那是给 `xargs` / 管道消费的契约，转义会改掉真实路径；`--events-jsonl` 的事件流同样保留原文。
- 退出码：`--fail-on-waiting`。停在等待态时默认返回 0；加上它之后，「无失败条目、有等待条目」返回退出码 10；有失败条目仍返回 6（**6 优先于 10**，失败压过等待）。
- 本地源文件被原位换成内容不同的文件时：已完成条目照旧复用（原因带注），其余条目标为失败（原本等待中的也一样）。
- 只丢了 `media.json` 的已完成条目照旧复用（原因带注）；还要渲染的条目能补回时由 `continue` 补回后完成，补不回时标为失败，原本等待中的也一样，所以 `--fail-on-waiting` 下这种批次返回 6 而不是 10。

</details>

<details>
<summary><code>xvt verify</code>：重新校验 Job artifact</summary>

```text
xvt verify JOB_FILE [--json]
```

- 位置参数：`job_file`。
- 可选参数：`--json`。本命令重新计算 checksum，但不修改工作流目标。

</details>

<details>
<summary><code>xvt relink-burned-output</code>：重新关联已移动的烧录成品</summary>

```text
xvt relink-burned-output JOB_FILE EXISTING_VIDEO [--events-jsonl]
```

- 位置参数：`job_file`、`existing_video`。
- 只接受 checksum 有效的 `version=2` burn proof：它绑定当前烧录 fingerprint、原 `burned_video` checksum 和实际源媒体内容 checksum。原成品须已通过媒体 QA，候选视频的 SHA-256 还必须与原 artifact checksum 完全相同，才会更新登记路径。
- 旧/legacy fingerprint 仍可按既有轻量完成语义读取，但不能用于重新关联；请先运行 `continue` 重烧一次以生成 v2 proof。重复登记的 `burned_video` 一律拒绝，不会猜测应关联哪一项。
- 普通 `status` 不会为 v2 proof 额外计算源媒体内容 checksum；该 checksum 只在烧录落证和重新关联校验时计算。
- 高级原子命令 `xvt burn` 允许使用临时媒体、字体和编码参数，因此不签发 workflow v2 proof；只有 `run` / `continue` 按持久化目标完成的烧录可供重新关联。
- 命令不复制、移动、删除或重新编码视频；失败时不修改 Job。`--events-jsonl` 输出 artifact 路径切换和 CLI 终态事件。

</details>

<details>
<summary><code>xvt relink-source-media</code>：源媒体搬家后重指持久化路径（advanced）</summary>

```text
xvt relink-source-media JOB_FILE NEW_MEDIA [--events-jsonl]
```

- 位置参数：`job_file`、`new_media`。
- 用途：**源媒体**（不是烧录成品）永久换了位置、内容没变时，把持久化的 `config.workflow.burn_media` 指到新路径。状态机本来就认内容：路径变了但内容 checksum 仍等于 v2 proof 登记那份时，烧录派生指纹照旧成立，因此命令执行完 Job 通常直接回到 `complete`，**零重烧**。此前达成同样效果只能手改 `job.json`。
- 只认内容 checksum：新文件的 SHA-256 必须等于 v2 proof 里的 `source_media_checksum`，否则以退出码 2 拒绝。没有 checksum 有效的 `version=2` burn proof 时同样拒绝——没有基线就证明不了是同一份媒体（legacy fingerprint 不给这条出口，与 `relink-burned-output` 同口径）。
- 只写 `config.workflow.burn_media`，以及在搬的就是转写源时同步 `config.local_source_identity` 里记的路径（用 `--burn-media` 指定的另一个文件不动它）：不重烧、不改 artifact 登记、不改 stage，失败时 Job 一个字节都不改。因为没有产物变动，`--events-jsonl` 只输出 CLI 终态事件（`cli_completed`，带 `media` 字段给出新路径），不发 artifact 事件。
- 存量 v2 proof（缺可选字段 `source_media_identity`，即该 Job 上一次烧录早于该字段引入）仍会被接受并写入新路径，但指纹回退拿不到授权，`status` 会要求重烧一次（重烧后新 proof 即补上该字段）。
- 远程 Job 不支持：媒体是 Job 内登记的下载产物，不是文件系统上的用户文件，「搬家」不适用；下载产物缺失时直接 `continue` 重新获取。
- `status` 已经接入这条命令：源媒体不在登记路径、且 Job 有 checksum 有效的 v2 proof 时，恢复计划的首选命令就是 `xvt relink-source-media JOB NEW_MEDIA_PATH`（新路径是占位符，替换成媒体现在的位置即可）；只有 legacy fingerprint 的旧 Job 不提示它（对它们这条命令会失败），仍只提示把文件原样放回原路径。

</details>

<details>
<summary><code>xvt set-max-resolution</code>：修改已有 Job 的成品画幅上限（advanced）</summary>

```text
xvt set-max-resolution JOB_FILE N|none
```

- 位置参数：`job_file`；`N|none`：成品短边上限（144–4320 的偶数），或 `none` 清除上限。
- 只写 `config.workflow.max_resolution` 一个字段，只适用于 `burn=True` 的 workflow Job；不重烧、不改 artifact 登记。成品画幅不变时不写入，并如实提示当前持久化值对这份源是否生效；取不到源画幅时以退出码 2 拒绝。
- 写入后运行 `xvt continue JOB`：烧录指纹因上限变化而失效，会按新画幅重测布局、重渲 ASS 并重烧。重测遇到 review 级问题时停下等待（此时 `status` 报 `manual_fix`），确认后用 `xvt continue JOB --acknowledge-subtitle-review`。
- 持久化的上限为 None 时 `job.json` 与 batch 文件都省略该键，旧 Job 的烧录指纹逐字节不变。

</details>

<details>
<summary><code>xvt doctor</code>：检查本机运行依赖</summary>

```text
xvt doctor [--output PATH] [--json]
```

- `--output`：额外检查目标输出位置（可写性与可用空间两项）。
- `--json`：输出机器可读诊断结果。

</details>

### 高级、修复与原子命令

<details>
<summary><code>xvt inspect</code>：检查本地媒体或远程 URL</summary>

```text
xvt inspect INPUT [--json]
```

- 位置参数：`input`。
- 可选参数：`--json`。

</details>

<details>
<summary><code>xvt resume</code>：只恢复转写 checkpoint（重新生成出不同源 cue 时会失效译文与烧录成品）</summary>

```text
xvt resume JOB_FILE [--events-jsonl]
```

- 位置参数：`job_file`。
- 可选参数：`--events-jsonl`。它不完成持久化的翻译或烧录目标；端到端 Job 通常应使用 `continue`。
- 远程 Job：优先复用 checksum 有效的已下载媒体（`source_video` / `downloaded_media`）；没有可复用媒体时委派远程恢复路径重新获取，因此**可能触发一次媒体下载**，并使用 Job 已持久化的 Cookie 配置。
- 本地 Job 的源文件被原位换成内容不同的文件时，在任何写盘之前以退出码 2 拒绝。
- 源 cue 有效而 `media.json` 丢失或被改坏时：登记了源文件身份、源文件仍在登记位置的本地 Job 会重新探测源文件补回 `media.json`（多一条 `artifact_created` 事件；探测期间源文件被修改或移走则拒绝）。补不回时（远程 Job、没有源身份的旧 Job、源文件不在登记位置）在任何写盘之前以退出码 2 拒绝，原因与 `xvt status` 给出的相同。
- `translate`、`apply`、`import-translation`、`resegment-translation`、`set-max-resolution` 等命令走到需要 `media.json` 的地方而它已失效时，报错会写明出口：能补回就「先运行 `xvt resume JOB` 补回，再运行 `xvt status JOB` 查看下一步」（不要直接重试原命令，部分命令失败前已写过盘），补不回就给出与 `status` 相同的原因。它们自己不补回。

</details>

<details>
<summary><code>xvt rebuild-source</code>：用 ASR 重建既有 Job 的源 cue</summary>

```text
xvt rebuild-source JOB_FILE --strategy asr
  [--cookies-from-browser BROWSER] [--proxy URL] [--events-jsonl]
```

- 位置参数：`job_file`；必填参数：`--strategy asr`。
- 本地 Job 的源文件被原位换成内容不同的文件时，在改动 Job 之前以退出码 2 拒绝：不在旧 Job 上对新文件重建，新文件请新建 Job。
- 远程访问：`--cookies-from-browser`、`--proxy`。
- 事件：`--events-jsonl`。

</details>

<details>
<summary><code>xvt prepare-translation</code>：生成确定性的 Agent 翻译批次</summary>

```text
xvt prepare-translation JOB_FILE --source-language LANG --target-language LANG
  [--translation-quality standard|polished] [--batch-size N]
  [--glossary PATH] [--translation-style STYLE] [--events-jsonl]
```

- 位置参数：`job_file`。
- 必填参数：`--source-language`（被导入字幕的源语言代码，如 `en`）、`--target-language`。
- 策略：`--translation-quality`、`--batch-size`、`--glossary`、`--translation-style`。
- 策略回退：在端到端 Job（有持久化 `config.workflow`）上不传 `--glossary` / `--translation-style` / `--batch-size` 时，逐字段回退到 Job 已固化的术语表、风格与批次大小，与 `continue` / `status` 看到同一套策略；显式传入的字段以显式值为准。没有 `config.workflow` 的原子 Job 仍取各自默认值（风格 `faithful`、批次 `25`）。

</details>

<details>
<summary><code>xvt apply-translation</code>：回填 Agent 翻译响应</summary>

```text
xvt apply-translation JOB_FILE RESPONSE_FILE --target-language LANG [--events-jsonl]
```

- 位置参数：`job_file`、`response_file`。
- 必填参数：`--target-language`。
- 可选参数：`--events-jsonl`。
- manifest 绑定：`prepare-translation` 生成的标准 manifest 记录 `source_cues_checksum`；源 cue 在 prepare 之后发生变化时，旧响应会被拒绝，需重新 `prepare-translation` 并翻译新 manifest。已登记的 manifest 若 checksum 失效、文件缺失或内容损坏，同样拒绝回填；从未登记过 manifest 的极旧 Job 以及修复前生成、没有该字段的旧 manifest 仍按原样接受。

</details>

<details>
<summary><code>xvt import-translation</code>：导入已有译文字幕</summary>

```text
xvt import-translation JOB_FILE SUBTITLE_FILE --target-language LANG [--events-jsonl]
```

- 位置参数：`job_file`、`subtitle_file`。
- 必填参数：`--target-language`。
- 可选参数：`--events-jsonl`。

</details>

<details>
<summary><code>xvt drop-imported-translation</code>：放弃导入译文，回到重新翻译（advanced）</summary>

```text
xvt drop-imported-translation JOB_FILE [--events-jsonl]
```

- 位置参数：`job_file`。
- 可选参数：`--events-jsonl`。
- 用途：Job 的译文来自 `--translation-subtitles` / `import-translation`，而你决定**不再使用这份译文**（例如 `rebuild-source --strategy asr` 换掉源时间轴之后它已经套不回去）时，用这条命令显式放弃它。此前只能跑原子 `xvt translate` 绕过去：那样能产出新译文，但错位的导入译文副本与持久化目标里的 `translation_subtitles` 原样留着，下一次 `rebuild-source` 会在同一处复发同一个死循环，Job 的持久化目标也仍写着「用导入译文」。
- 同时清两处来源，缺一不可：移除 `input_translation_subtitles` 的 artifact 登记，并清掉 `config.workflow.translation_subtitles`。只清一处时，工作流会从另一处把它捡回来。
- 带失效闭包：按 artifact 依赖图失效 `input_translation_subtitles` 的全部下游（`translation_mapping`、`translated_cues`、`translated_srt`、`bilingual_*`、整条润色与语义链路、`preview_*`、`burned_video`、`media_qa`、`burn_fingerprint` 等 21 个 kind），复位 `translate` / `subtitle_qa` / `render` / `burn` / `media_qa` 五个 stage 并清除烧录派生指纹。不带闭包的话译文仍然 checksum 有效，`continue` 会直接判已完成，产物依旧来自被放弃的那份译文。
- **保留文件，不删字节**：Job 内的副本（`artifacts/input-translation.srt`）与用户原始译文文件都留在原处，只是不再被 Job 登记或引用。被放弃的 kind、路径与内容 checksum 会写进 `artifact_invalidated` 与 `translation_import_dropped` 事件。
- **放弃不等于完成**：命令结束后译文需要重新产出，输出里直接给出下一步。`--provider auto` 且当前终端没有 API 配置时，随后的 `continue` 会停在 Agent 等待（`awaiting_input`），按提示回填即可。
- 原子 Job（没有 `config.workflow`）同样支持，那里只有 artifact 一个来源；之后用 `xvt translate` 重新翻译。放弃之后 `prepare-source-review` 与 `resegment-translation` 的「正在复用导入译文」闸门随之解除。
- 两处来源都不存在时以退出码 2 拒绝，不会静默成功。
- 覆盖保护的影响：清掉 `config.workflow.translation_subtitles` 之后，那份用户原始译文文件不再属于烧录/预览的覆盖保护集（Job 确实已经不再把它当输入）。仍需要保护时，不要把 `--output` 指向它。

</details>

<details>
<summary><code>xvt drop-source-revisions</code>：确认放弃源侧修订，让丢了源 cue 的 Job 能重新生成（advanced）</summary>

```text
xvt drop-source-revisions JOB_FILE [--events-jsonl]
```

- 位置参数：`job_file`。
- 可选参数：`--events-jsonl`。
- 背景：源 cue 有登记、文件却丢失或失效，而登记的是做过源文修订（`apply-source-review-fixes`）或重分段之后的版本时，重新生成只能得到修订前的基线，修订必然被回退，随后译文、渲染与烧录成品全部随之失效、需要重新翻译。因此 `continue` / `resume` 在重新生成**之前**以退出码 2 拒绝，Job 一个字节都不改；`status` 归 `manual_fix`，首选命令就是本命令。
- 两条出口：把备份的源 cue 文件放回登记路径（唯一不丢任何东西的出口，拒绝文案里排第一）；或确认丢弃，运行本命令。
- 动作：只从登记里摘掉 `source_review_revision` 与 `translation_resegmentation`（文件保留在原处），每项一条 `artifact_invalidated`；不碰 `source_cues` 登记、下游产物、stage、config 与源选择。之后 workflow Job 用 `continue`、原子 Job 用 `resume` 重新生成源字幕，并按既有规则失效译文与全部下游。重新生成需要的输入（Job 内字幕副本、`media.json`、转写 checkpoint 或原始媒体）不全时会失败，此时只能从备份恢复。
- 放回备份要在放弃**之前**：源文修订放弃后再放回，源选择会被重新登记成 `asr` / `subtitles`（修订文本被记成非人工来源）；重分段放弃后再放回，选择不变，只丢那份重分段报告记录。
- 源 cue 仍然有效，或没有可放弃的源侧修订记录时，以退出码 2 拒绝。
</details>

<details>
<summary><code>xvt translate</code>：原子翻译入口</summary>

```text
xvt translate JOB_FILE --target-language LANG [翻译参数] [--events-jsonl]
```

- 位置参数：`job_file`；必填参数：`--target-language`。
- 翻译：`--translation-quality`、`--provider`、`--base-url`、`--model`、`--api-key-env`、`--batch-size`、`--max-retries`、`--timeout-seconds`、`--glossary`、`--translation-style`。
- 提供方身份：在端到端 Job（有持久化 `config.workflow`）上不传 `--base-url` / `--model` 时回退到 Job 已固化的值而不是环境变量，与 `continue` / `status` 看到同一套身份；显式传入则覆盖并在首个批次成功后写回 Job。API Key 仍只读环境变量。
- 策略回退：`--glossary` / `--translation-style` / `--batch-size` / `--translation-quality` 同样在端到端 Job 上逐字段回退 Job 固化值（不回退会让译文丢掉术语表，而译文 QA 仍按 Job 策略判 `glossary_violation`；策略与批次大小都进翻译指纹，漂移会清零批次进度并重付一次翻译费）。原子 Job 取各自默认值。
- 事件：`--events-jsonl`。

</details>

<details>
<summary><code>xvt polish-translation</code>：为已有译文补跑可恢复润色</summary>

```text
xvt polish-translation JOB_FILE [--provider PROVIDER] [--base-url URL]
  [--model NAME] [--api-key-env NAME] [--batch-size N]
  [--max-retries N] [--timeout-seconds SECONDS] [--events-jsonl]
```

- 位置参数：`job_file`。
- 翻译提供方覆盖：`--provider`、`--base-url`、`--model`、`--api-key-env`、`--batch-size`、`--max-retries`、`--timeout-seconds`；不传时优先复用 Job 配置。
- 事件：`--events-jsonl`。
- 落到 Agent 等待时直接打印下一步命令（`apply-polish-translation` → `continue`），不必再跑一次 `status`。
- 不适用于 `task=translate_and_polish` 的 Agent `polished` Job（润色已在初译那一步完成），这类 Job 上以退出码 2 拒绝并说明原因。

</details>

<details>
<summary><code>xvt apply-polish-translation</code>：回填 Agent 润色响应</summary>

```text
xvt apply-polish-translation JOB_FILE RESPONSE_FILE [--events-jsonl]
```

- 位置参数：`job_file`、`response_file`。
- 可选参数：`--events-jsonl`。

</details>

<details>
<summary><code>xvt apply-semantic-review</code>：回填 Agent 语义校对与一次修复响应</summary>

```text
xvt apply-semantic-review JOB_FILE RESPONSE_FILE [--events-jsonl]
```

- 位置参数：`job_file`、`response_file`。
- 可选参数：`--events-jsonl`。

</details>

<details>
<summary><code>xvt apply-translation-review-fixes</code>：应用人工译文修订</summary>

```text
xvt apply-translation-review-fixes JOB_FILE RESPONSE_FILE [--check] [--events-jsonl]
```

- 位置参数：`job_file`、`response_file`；支持生成的 JSON 模板或固定命名的修订 SRT。
- 可选参数：`--check` 只预检不保存；`--events-jsonl` 输出纯 JSONL。

</details>

<details>
<summary><code>xvt prepare-source-review</code>：生成源 cue 修订模板</summary>

```text
xvt prepare-source-review JOB_FILE --cue ID [--cue ID ...] [--events-jsonl]
```

- 位置参数：`job_file`。
- 必填可重复参数：`--cue`（不得重复；顺序不影响结果——模板内容与 fingerprint 都按 cue ID 排序）。
- 可选参数：`--events-jsonl`。命令同时生成同 fingerprint 的 JSON 与 SRT；JSON 供 Agent/脚本编辑，SRT 供字幕工具编辑。

</details>

<details>
<summary><code>xvt apply-source-review-fixes</code>：应用人工源文修订</summary>

```text
xvt apply-source-review-fixes JOB_FILE RESPONSE_FILE [--events-jsonl]
```

- 位置参数：`job_file`、`response_file`；支持生成的 JSON 模板或固定命名的源文修订 SRT。
- 可选参数：`--events-jsonl`。修改源文后会重跑源字幕 QA，并失效旧翻译及全部下游产物；回填后先运行 `xvt status JOB_FILE`，再按恢复计划继续。
- **写盘之后直接给出影响面**：修订了几条源 cue（连号压成区间）、哪几个下游 kind 真的失效要重新产出、译文是否要重新付费翻译、修订后的源字幕 QA 是否需人工确认。计数**不含**本次就地替换掉的 `source_cues` / `source_selection` / `subtitle_qa` / `source_review_revision`（以及 QA 放行时一并重写的 `source_srt`）——那几项你拿到的是新的那份，算进「失效 N 项」是讲重了。`--events-jsonl` 的 `cli_completed` 带同一组字段（`changed_cue_count` / `invalidated_kinds` / `qa_status` / `retranslation_required`），机器侧不必解析人读摘要。
- QA 失败时（error 级问题）照旧写盘、失效下游，最后以 `RuntimeError` 退出——错误文案自己说明这点。要在动手之前预演，用 `xvt apply JOB FILE --check`（只读，会把修订后的源字幕 QA 提前算出来）。

</details>

<details>
<summary><code>xvt acknowledge-translation-review</code>：单独确认当前语义复核报告</summary>

```text
xvt acknowledge-translation-review JOB_FILE [--events-jsonl]
```

- 位置参数：`job_file`。
- 可选参数：`--events-jsonl`。日常路径也可使用 `continue --acknowledge-translation-review`。

</details>

<details>
<summary><code>xvt build-translation-context</code>：抽取术语候选包（advanced）</summary>

```text
xvt build-translation-context JOB_FILE [--export-glossary PATH] [--events-jsonl]
```

- 位置参数：`job_file`。
- 可选参数：`--export-glossary`、`--events-jsonl`。
- 零模型调用、零 API 成本：全部判据是确定性的，产物是**候选**而不是事实。它不进翻译 prompt、不进任何指纹，也不改 stage；候选只有经你审核后通过 `--glossary` 传回才会影响翻译。
- `--export-glossary PATH` 写出一份可审核的术语表骨架：只含高置信的单词候选（多词短语不进骨架），`target` 预填 `source`，每条带 `_evidence` 指回原文 cue。属于某个多词专名的条目另带 `_covered_by`（覆盖它的短语），CLI 也会当场列出几条——`Remote` 这类碎片该删，`Claude`（同时属于 `Claude Code` 与 `Claude GitHub`）这类必须留，工具只给证据不替你判断；要固定整词译名就删掉组成部分、手动加一条整词条目。**请逐条审核**：不需要在译文里保持原文的条目要删掉，否则就是要求译文里出现该英文原词，会被确定性 QA 判 `glossary_violation`。
- 导出路径与烧录输出共用同一道覆盖保护：盖不掉 job 文件、源媒体、你的原始输入文件或任何已登记 artifact，目标目录不存在也会被拒（两者都是退出码 2，且在写任何文件、登记任何 artifact 之前就拒绝）。
- **只对拉丁字母源文有效**。主判据是「只出现大写形态且至少一次出现在非句首位置」，它要求源语言「句中普通名词小写」。中日韩没有大小写形态、德语所有名词大写、源语言为 `auto`（未知）时一律降级：不产出专名候选，在产物的 `extractor_degraded` 里写明原因（`no_case_signal` / `no_sentence_boundary`），退出码仍为 0。形态可辨的候选（型号、产品名、缩写、代码标识符）不依赖大小写，降级时照旧产出。

</details>

<details>
<summary><code>xvt resegment-translation</code>：重切超宽 ASR cue</summary>

```text
xvt resegment-translation JOB_FILE [--events-jsonl]
```

- 位置参数：`job_file`。
- 可选参数：`--events-jsonl`。只支持具有词级时间戳的 ASR cue；会失效旧翻译及下游。

</details>

<details>
<summary><code>xvt retranslate-cues</code>：局部重译指定 cue</summary>

```text
xvt retranslate-cues JOB_FILE --cue ID [--cue ID ...] --target-language LANG
  [--provider PROVIDER] [--base-url URL] [--model NAME]
  [--api-key-env NAME] [--max-retries N] [--timeout-seconds SECONDS]
  [--events-jsonl]
```

- 位置参数：`job_file`。
- 必填参数：可重复的 `--cue`（不得重复；**顺序有意义**——批次编号按传入顺序分配，并进 manifest fingerprint）、`--target-language`。
- 翻译提供方：`--provider`、`--base-url`、`--model`、`--api-key-env`、`--max-retries`、`--timeout-seconds`。
- 事件：`--events-jsonl`。
- Agent 模式下 Job 会进入等待：`status` 归为 `awaiting_input`，并给出带具体 cue ID 与目标语言的可复制 `apply-cue-retranslation` 命令；未回填前 `continue` 不会宣告完成，`batch-continue` 也会停在该条目上。

</details>

<details>
<summary><code>xvt apply-cue-retranslation</code>：回填局部重译结果</summary>

```text
xvt apply-cue-retranslation JOB_FILE RESPONSE_FILE --cue ID [--cue ID ...]
  --target-language LANG [--events-jsonl]
```

- 位置参数：`job_file`、`response_file`。
- 必填参数：可重复的 `--cue`（**顺序必须与当初 `retranslate-cues` 的完全一致**：回填按它重算 manifest 再与登记的那份逐字节比对，顺序不同会报成「manifest 与当前版本生成的不一致」，而你的输入一个字节都没变。照 `artifacts/cue-retranslation-batches.json` 里 `batches[]` 的顺序读 `items[].id` 就不会错）、`--target-language`。
- 可选参数：`--events-jsonl`。

</details>

<details>
<summary><code>xvt preview</code>：生成短片段双语预览</summary>

```text
xvt preview JOB_FILE [--cue ID | --start SECONDS] [--duration SECONDS]
  [--media PATH] [--output PATH] [--software] [--max-resolution N]
  [--target-font NAME] [--source-font NAME] [--events-jsonl]
```

- 位置参数：`job_file`。
- 范围：`--cue` 与 `--start`（预览起点，单位为秒）互斥；`--duration` 默认 `15` 秒。
- 媒体与输出：`--media`、`--output`、`--software`、`--max-resolution`、`--target-font`、`--source-font`。省略的媒体、字体、编码、`--max-resolution` 沿用 Job 持久化的烧录目标，显式参数覆盖它。`--max-resolution N` 的含义同 `burn`（预览片段的短边不超过 N 像素）。
- 事件：`--events-jsonl`。
- 前置条件：需要 checksum 有效的译文 cue 与译文 QA 报告，并通过与 `burn` 相同的 QA 门；`needs_review` 须已在端到端 Job 上确认。缺产物或 QA 未放行时以退出码 4（`workflow`）失败。
- 本地源文件被原位换成内容不同的文件后，执行之前以退出码 2 拒绝、不写盘；`--media` 指定的是另一个文件时不拦。见[本地源文件被原位替换](#1-单命令完成翻译与烧录)。

</details>

<details>
<summary><code>xvt burn</code>：原子烧录入口</summary>

```text
xvt burn JOB_FILE [--media PATH] [--output PATH] [--software] [--max-resolution N]
  [--cookies-from-browser BROWSER] [--proxy URL]
  [--target-font NAME] [--source-font NAME] [--events-jsonl]
```

- 位置参数：`job_file`。
- 媒体与输出：`--media`、`--output`、`--software`、`--max-resolution`、`--target-font`、`--source-font`。省略的媒体、字体、编码、`--max-resolution` 沿用 Job 持久化的烧录目标（与 `preview` 同口径），显式参数覆盖它（没有「单次清除上限」的写法，要清除用 `set-max-resolution JOB none`）；**输出不沿用**，省略 `--output` 时照旧写 `artifacts/burned.mp4`。原子 `burn` 仍不签发 v2 proof。
- `--max-resolution N`：成品**短边**不超过 N 像素。N 必须是 144–4320 的偶数，否则以退出码 2 拒绝；只缩小不放大，等比缩放；**同时限制下载**：探测、容量预检与直接下载共用同一个排序参数（`-S lang,res:N`，按短边、不超过 N 的优先，没有则选最小），所以 `run` / `batch --burn --max-resolution N` 下载的源就不会超过 N。布局 QA、ASS 字号、码率与媒体 QA 都按成品画幅计算（需要缩放时媒体 QA 的文案是 `output dimensions differ from expected output dimensions`）。已有 Job 想要小成品：推荐 `xvt set-max-resolution JOB 1080` 再 `xvt continue JOB`（按新画幅重测重烧）；只想要一份不影响 Job 的导出副本时用 `xvt burn JOB --max-resolution 1080 --output /path/out.mp4`。
- 原子 `burn --max-resolution` 的限制：① 它在缩放后的画幅上重测布局，遇到 review 级问题时拒绝，**没有确认入口**；已确认过 `needs_review` 的 Job 只要发生缩放就一定被拒，因为确认记录绑定了画幅，要走 `set-max-resolution` 加 `continue --acknowledge-subtitle-review`。② 在端到端 Job 上走这条路得到的是一份**导出副本**：`burned_video` 会改指到这次的输出，Job 回到 `retryable`，`continue` 会按持久化目标重烧。③ **省略 `--output` 时会覆写工作流的成品 `artifacts/burned.mp4`**，所以建议配合 `--output` 使用。**已有 Job 的源不会自动重新下载**，想按新上限重新下载有两条出口：① `xvt set-max-resolution JOB N` → 删掉 `input/` 下的源视频 → `xvt continue JOB`（**顺序不能调换**：先删文件会让 `set-max-resolution` 读不到源画幅而报错）；② 上限已经持久化、但源是原画（第①条的第一步会 no-op）时，同时删掉源视频和烧录成品，再 `continue`。另：YouTube 多音轨视频不再只下到 360p（此前 `bv*` 让带原音的渐进流排到纯视频流之前）。码率按高度选，竖屏视频因此偏高，这是既有行为。
- 远程访问：`--cookies-from-browser`、`--proxy`。
- 事件：`--events-jsonl`。
- 前置条件：需要 checksum 有效的译文 cue 与译文 QA 报告，并通过 fail-closed 的译文 QA 门；`needs_review` 须已在端到端 Job 上经 `continue --acknowledge-subtitle-review` 确认。QA 门在远程媒体下载之前执行。
- 本地源文件被原位换成内容不同的文件后，执行之前以退出码 2 拒绝、不写盘；`--media` 指定的是另一个文件时不拦。见[本地源文件被原位替换](#1-单命令完成翻译与烧录)。

</details>

<!-- cli-reference:end -->

## 环境要求

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)
- FFmpeg，烧录时需包含 libass，建议同时具备 VideoToolbox 或 libx264
- 能渲染目标语言全部字形的字幕字体（macOS 系统自带 Hiragino，默认中文字幕字体为 libass 可读取的 `Hiragino Sans GB`；Linux 上中日韩需要 `fonts-noto-cjk` 一类包）。缺字时行宽 QA 无法测量，会回退保守限制并给出 warning，报告同时按 cue 与腿给出 `font_missing_glyph`，点名缺的是哪个码位：**可见字符**判 `review`，烧录停在 `needs_review`（确认后可用 `xvt continue JOB --acknowledge-subtitle-review` 放行），零宽与控制字符只记 warning、不拦烧录。`xvt doctor` 的字体检查会报 fail 并点名是哪种语言的哪个字体
- yt-dlp，仅 YouTube 输入需要
- macOS Apple Silicon 使用 MLX Whisper 时安装 `asr-mlx` extra

安装开发环境：

```bash
uv sync --extra dev --extra asr-mlx
```

作为本地 CLI 安装：

```bash
uv tool install '.[asr-mlx]'
xvt doctor
```

检查运行时依赖：

```bash
uv run --no-sync xvt doctor
uv run --no-sync xvt doctor --json
```

`doctor` 会检查 FFmpeg、ffprobe、yt-dlp、libass、字幕字体的一帧实渲染、VideoToolbox、libx264 和已安装的 ASR 引擎；给了 `--output` 还会检查该位置的可写性与可用空间。每项结果分 `PASS` / `WARN` / `FAIL` 三档，整体结论取「有 `FAIL` 即 `fail`，否则有 `WARN` 即 `warn`，全过才 `pass`」，**退出码只在 `fail` 时为 3，`warn` 与 `pass` 都是 0**——`warn` 的语义是「这台机器能跑，只是有一项降级」。当前有两项会给 `WARN` 而不是 `FAIL`：缺 VideoToolbox（`hardware_encoder`，烧录会回退软件编码，只是更慢）与输出位置可用空间低于 2 GiB（`output_free_space`，阈值是经验值，真正按所选格式大小判定的闸门在下载前那道预检；可用空间拿不到时这一项整个不出现，不猜）。字体检查对 zh / ja / ko / en 四种语言**各渲染一帧**（`font_for_language` 按语言给出不同家族，只探中文会让日语用户拿到一份全绿的 doctor 和一屏豆腐块），失败时 `subtitle_font` 这一项点名是哪种语言的哪个字体。ffmpeg 能力探测（30 秒）与字体渲染检查（每次 60 秒）都有超时上限，任一探测超时按该检查项失败处理，不会让命令无限期挂住；探测与其余外部命令走同一条执行路径，超时或 Ctrl-C 时整个进程组（含 ffmpeg 自己派生的子进程）都会被清理，不会留下后台进程继续占用 CPU。

## 快速开始

### 1. 单命令完成翻译与烧录

本地视频可以直接串联转写、翻译、双语字幕和烧录：

```bash
uv run --no-sync xvt run "/path/to/video.mp4" \
  --output "/absolute/path/to/output" \
  --language en \
  --target-language zh-CN \
  --provider auto \
  --glossary "/path/to/glossary.json" \
  --translation-style natural \
  --segmentation-preset balanced \
  --burn \
  --burn-output "/path/to/bilingual.mp4"
```

已有源字幕时增加 `--subtitles source.srt`，会跳过 ASR；同时已有译文字幕时再增加 `--translation-subtitles translated.srt`，会继续跳过翻译 API。`--provider auto` 在兼容 API 配置完整时自动翻译，否则生成 Agent 批次并将工作流置为 `awaiting_input`，不会误报全部完成。

YouTube 全流程示例：

```bash
uv run --no-sync xvt run "https://www.youtube.com/watch?v=VIDEO_ID" \
  --output "/absolute/path/to/output" \
  --youtube-subtitles \
  --subtitle-language en \
  --allow-auto-subtitles \
  --target-language zh-CN \
  --burn
```

请求烧录时，远程视频会在前置阶段下载一次；ASR 和后续烧录复用同一文件。

**下载到无声视频会 fail closed（E16）**：无 Cookie / 非 YouTube 的直接下载完成后，若 ffprobe 显示没有音轨、而 yt-dlp 的格式清单里确有音频格式（常见成因：格式清单没有标注编码，yt-dlp 合并时丢弃了音轨），XVT 会删掉这次下载的文件，以退出码 3 失败，文案以 `[source-audio-missing]` 开头并说明根因。重试不会变好（同一份清单、同一版 yt-dlp，结果是确定的），`status` 归为 `manual_fix` 且不给命令，`continue` 在重新下载之前就拒绝。这条诊断在 Job 处于别的状态时同样优先：例如烧录补下载撞上它之后又运行了 `translate --provider agent`、Job 停在等待回填，`status` 也不再推荐 `continue` 或 `apply … --continue`，而是给出同一份诊断；主推荐本身可行（例如 `relink-burned-output`）时只从备选里去掉 `continue`，并在原因里注明。出口：手动下载带音轨的视频，用本地文件新建 `run`；已有字幕时加 `--subtitles`。**升级 yt-dlp 之后仍需新建 Job**——旧 Job 不会被自动重试。远程视频本身无声、或预检失败无从判断时不拦。

**无声视频需要转写时同样会被拒绝**：规范化音频之前发现源媒体没有音轨（本地文件，或下载闸门没拦下的远程无声视频），XVT 以退出码 2 失败，报错点名实际需要音频的选项（`rebuild-source --strategy asr` / `--source-strategy asr` / `--align-subtitles`，或普通转写）并给出出口。出口一律是**新建 Job**：没提供过源字幕就加 `--subtitles`；提供过源字幕，就提供同一份字幕、去掉需要音频的选项（`--source-strategy` 用 auto 或 subtitles），保留源字幕原时间轴；远程 Job 还可以改用平台字幕，或手动下载带音轨的视频改用本地文件。之后 `status` 归为 `manual_fix`，原因写明「源媒体没有音轨（路径），当前 Job 无法生成源时间轴」加同一段出口，不推荐任何命令（旧版本留下的这类 Job 同样识别得到；`rebuild-source` 在规范化音频之前就被打断的 Job 也一样）；`batch-continue` 汇总里的恢复建议同样带上这个根因。远程 Job 用平台字幕、而平台字幕时间轴有 error、源又没有音轨时，`status` 不再推荐 `rebuild-source --strategy asr`（它必然拒绝），而是说明当前 Job 内修不了，出口是修好字幕后用同一来源加 `--subtitles` 新建 Job。不要在原路径换上带音轨的文件后 `continue`：这个 Job 的时间轴与媒体信息都来自原文件，换成内容不同的文件后 `continue` / `resume` / `rebuild-source` 会以退出码 2 拒绝（见下文「本地源文件被原位替换」），出口仍是新建 Job。

**本地源文件被原位替换**：本地 Job 在 `run` 时记下源文件的内容身份（路径、大小、时间戳与 SHA-256，存在 `job.json` 的 `config.local_source_identity`），所以 `run` 会多整读一遍源文件（1 GB 文件热缓存下约多 0.3 秒；带 `--subtitles` 的 Job 原本不读整个源文件）。之后在原路径把源文件换成内容不同的文件：

- 还有工作要做时，`continue`、`resume`、`rebuild-source` 在写盘之前以退出码 2 拒绝，原因写明「本地源媒体在 Job 创建后被换成了内容不同的文件」；`status` 归 `manual_fix`、不推荐命令；`batch-continue` 把这类条目标为失败（原本等待中的条目因此也计为失败，退出码 6）。
- 已经完成、没有剩余工作的 Job 保持 `complete`，`status` 只在原因后加注「交付物对应原文件」；`continue` 照旧报完成，`batch-continue` 照旧复用。
- 出口：把原文件放回原路径后重新运行 `xvt status`；要处理新文件，请用它**新建 Job**。

只 `touch`、`chmod`、不带 `-p` 的 `cp` 或用播放器打开过源文件（内容没变）不会被误判，只是之后的 `status` 要整读一遍源文件确认内容；下一次 `continue`、`resume`、`rebuild-source`、`batch-continue`，或一条改写了 Job 的原子命令（见下）会把新的时间戳记回 Job，`status` 随之回到不读文件的快路径。

**原子命令同样受这项检查**：换源之后，`translate`、`prepare-translation`、`import-translation`、`apply`（含 `--continue` 与 `--check`）及各 `apply-*`、`polish-translation`、`retranslate-cues`、`resegment-translation`、`set-max-resolution`、`acknowledge-translation-review`、`burn`、`preview` 在执行之前就以退出码 2 拒绝，不写盘、不调用翻译 API；已完成的 Job 也一样，因为这些命令会拿原文件的状态重做一部分工作。`status`、`verify`、`drop-*`、`relink-*`、`build-translation-context`、`prepare-source-review` 照常运行。`burn` / `preview` 用 `--media` 显式指定**另一个文件**时不拦；指向源文件本身（换个大小写、硬链接或符号链接也算）照样拦。注意这里判的是「是不是同一个文件」，不是「内容是否相同」：把新文件复制一份再传给 `--media` 不会被拦。

普通运行无需额外参数即可在终端看到阶段进度。阶段切换会立即显示，下载、faster-whisper 转写和烧录会显示百分比、速度或剩余时间，MLX Whisper 会显示已运行时长，翻译会显示当前批次。进度写入 stderr，最终 Job 和产物路径仍写入 stdout，现有脚本可以继续读取路径。

下载分离格式（视频流 + 音频流各下一次）时按流分段显示：从第二条流起标注「流 N」，每条流各自从 0% 走到 100%，**这不是失败重试**。速度与剩余时间只在当前流已累计 3 秒以上时显示——yt-dlp 给的是按该流起点算的累计平均值，流开头那几百毫秒的平均值没有意义（会报出「剩余 18 分钟」然后几秒就下完）。任何进度字段解析不出来时显示为未知，不会兜底成 0 让进度条倒退。

### 2. 只创建源字幕作业

```bash
uv run --no-sync xvt run "/path/to/video.mp4" \
  --output "/absolute/path/to/output" \
  --engine mlx \
  --language en \
  --events-jsonl
```

完成后，任务目录会包含 `job.json`、`artifacts/source-cues.json` 和 `artifacts/source.srt`。

`--segmentation-preset conservative` 使用更长的停顿和时长阈值，适合更完整的句子；默认 `balanced` 保持既有分段；`compact` 使用更短的阈值，适合需要更频繁换行的短视频。三个预设都遵守中日文的行首行尾禁则（禁則処理）：cue 不会以闭合括号、句读、小字假名、长音符或叠字记号开头，也不会以起始括号结尾。禁则只管**排版**，不保证切在词的边界上——日文逐字转写下仍可能切在一个词的中间。预设仅作用于 ASR 分段：直接导入源字幕会保留原时间轴；`--align-subtitles` 跳过分段预设，并仅在用户明确请求时按 ASR 对齐修正时间轴。

已有源字幕时可跳过 ASR，并保留其时间轴：

```bash
uv run --no-sync xvt run "/path/to/video.mp4" \
  --output "/absolute/path/to/output" \
  --subtitles "/path/to/source.srt" \
  --language en
```

只有确认字幕存在整体偏移或漂移时，才使用 `--align-subtitles`。该模式会额外运行 Whisper 并写入 `artifacts/alignment.json` 与 `artifacts/aligned-subtitle-qa.json`（对齐后字幕 QA 报告，两份都是 checksum 登记的产物）。对齐后 QA 出 error 级问题时强制对齐会失败，那份报告逐条列出是哪些 cue 的哪些 issue，不必重跑一遍去猜；`--allow-low-confidence-alignment` 不放行这类问题。

强制对齐是 fail-closed 的：对齐结果置信度低于阈值时失败（可用 `--allow-low-confidence-alignment` 显式放行），对齐后的字幕 QA 出现 error 级问题时同样失败，且 `--allow-low-confidence-alignment` 不放行这一类问题。后一种失败请读 `aligned-subtitle-qa.json`：它在算出之后、任何判定之前就落盘登记，所以**失败的 Job 上也一定有**，逐条给出是哪个 cue 的哪个 issue 码。此时去掉 `--align-subtitles` 会**保留源字幕原有时间轴**（不是回退到 ASR 分段）；确实需要按语音重建时间轴时，请改用 `--source-strategy asr`（不能与 `--align-subtitles` 同用），或先修复源字幕本身。

两种失败**都不要重跑 `continue`**：对齐选项固化在 `job.config` 里，`continue` 拿同一份字幕与同一份转写重跑，每次都复现同一个退出码 2。`status` 对两者都归 `manual_fix`，首选命令是真正能推进的 `xvt rebuild-source JOB --strategy asr`（它关闭对齐、改用 ASR 时间轴，并复用已有的词级转写），对齐后 QA 失败这一种还会在 `report_paths` 里给出 `aligned-subtitle-qa.json` 的路径。注意上面三条出口里只有「用 ASR 重建时间轴」能作用在**既有 Job** 上：去掉 `--align-subtitles`（保留源字幕文本与原时间轴）和修复源字幕都要重新运行 `run` 创建新 Job——Job 内 checksum 有效的 `input-subtitles.srt` 副本优先于 `--subtitles` 指向的原始文件，改原文件对既有 Job 不起作用。

### 3. 纯字幕文件工作流

源字幕可以直接作为输入创建 Job，无需提供视频或音频：

```bash
uv run --no-sync xvt run "/path/to/source.srt" \
  --output "/absolute/path/to/output" \
  --language en \
  --target-language zh-CN \
  --provider auto
```

支持 SRT、VTT、ASS 和 SSA。该模式保留用户时间轴，输出 `source.srt`、`translated.srt` 和 `bilingual.srt`，并照常支持 Agent 翻译、`continue`、`verify` 和术语表 QA。由于没有媒体尺寸，不生成 ASS，也不支持 `--align-subtitles`、烧录、预览或 `resegment-translation`。

### 4. 目录批处理

目录中的本地视频、音频和字幕文件可以按稳定顺序串行处理，每个输入创建独立 Job：

```bash
uv run --no-sync xvt batch "/path/to/input-directory" \
  --output "/absolute/path/to/output" \
  --target-language zh-CN \
  --provider auto \
  --burn
```

默认只扫描目录第一层；使用 `--recursive` 才递归扫描。批处理支持常见视频、音频及 SRT、VTT、ASS、SSA，忽略隐藏文件和输出目录。使用 `--burn` 时目录只能包含视频；音频和纯字幕输入应拆成不烧录的独立批次。单项失败不会阻断后续文件，执行状态会原子写入 `batches/<batch-id>/batch.json`，其中包含每个输入的 Job 文件、产物、错误和恢复计划。

批次刚创建、首个条目尚未开始时收到中断，也会把 `batch.json` 写成 `interrupted` 并留下 `next_action`。中断、部分失败或 Agent 等待后，继续原批次：

```bash
uv run --no-sync xvt batch-continue "/path/to/batch.json"
```

`batch-continue` 会校验已有 Job，只跳过**目标产物**和 checksum 均有效的已完成项；可重试项调用原有 `continue` 工作流，需要人工修复或 Agent 回填的项保留恢复指令。已完成条目上只有中间 checkpoint（`normalized_audio`、`word_transcript`、批次 manifest 等）失效时，条目保持 `completed` 并带上 `verification: {"status": "degraded", "invalid_artifacts": [...]}` 标注——这类文件对成品毫无价值，清理磁盘删掉它们不应该让一个已经产出成品的条目变成永远走不出去的失败（旧行为是 `failed` + 退出码 6，且引导给的 `xvt verify` 只报告不修复，再跑一次仍是 6）。交付物失效不走这条放行：烧录成品缺失仍停在 `awaiting_input` 的 relink 引导；`bilingual.ass` 已在「译文目标是否满足」的判定内，缺它的条目根本不会被判成已完成，而是落到 `continue` 由 `render` 从现有译文 cue 零 API 成本重新渲染；`source.srt` 缺失会落到 `continue` 由 `resume` 真正重建（`media.json` 同时丢失且补不回时条目标为失败，恢复建议写明出口，见 `xvt status`）。普通模式下汇总行之后会逐条打印需要处理的条目及其恢复命令，不必为了看到 relink 一类的出口改用 JSONL。批处理当前串行执行，不监控目录变化，也不提供队列或后台并发。

### 5. 单独翻译字幕

配置任意兼容 Chat Completions 的服务：

```bash
export XVT_TRANSLATION_BASE_URL="https://provider.example.com/v1"
export XVT_TRANSLATION_MODEL="model-name"
export XVT_TRANSLATION_API_KEY="secret"

uv run --no-sync xvt translate "/path/to/job.json" \
  --target-language zh-CN \
  --glossary "/path/to/glossary.json" \
  --translation-style natural
```

DeepSeek 示例：

```bash
export XVT_TRANSLATION_BASE_URL="https://api.deepseek.com"
export XVT_TRANSLATION_MODEL="deepseek-v4-flash"
export XVT_TRANSLATION_API_KEY="secret"
```

`--provider auto` 仅在 Base URL、模型和 API Key 都存在时调用 API。配置不完整时会安全降级为 Agent 模式，生成 `artifacts/translation-batches.json`。显式传入 `--provider openai-compatible` 时，缺失配置会直接失败。Job 已固化 Base URL 与模型、当前终端只缺 API Key 时，降级原因会点名 Job 钉住的提供方身份与缺失的环境变量（例如 `this job is pinned to openai-compatible (model=…, base_url=…) but the current shell lacks $XVT_TRANSLATION_API_KEY`），不会静默换成 Agent 批次。

Base URL 带用户名密码（`https://user:pw@host/v1`）或 query 串时，只要这条 Base URL 真的会被用来发请求（即 Base URL、模型与 API Key 都齐备），`auto` 与 `openai-compatible` 都会直接报错。报错只点名主机名，不回显凭据。配置不齐全时 `auto` 仍按既有契约降级成 Agent 模式——那条 Base URL 既不发请求也不落盘。原因：这类地址在发请求时抛的是 `nonnumeric port: 'pw@host'`，不带协议前缀，脱敏规则够不着它，而 Base URL 还会随 `job.config.workflow` 落盘。

API Key 只从环境变量读取，不会写入命令行、事件或 `job.json`。stage 失败原因在写进 `job.json` 之前统一脱敏，`xvt status --json` 输出的失败消息与 JSONL 事件里的是同一份文本。翻译按批次保存到 `artifacts/translation-progress.json`，只有输入（源 cue checksum、目标语言）、模型、端点、批次大小、提示词版本、语义分组版本和翻译策略完全一致时才复用进度。429 会遵循 `Retry-After`，网络错误、5xx、分块响应中途断开和 TLS 连接中途终止会退避重试；证书校验失败等信任链问题立即失败。

端到端 Job 的 Base URL 与模型在**首个翻译批次成功后**（或全部批次都命中 checkpoint 时）写回 `job.config.workflow`，此后 `continue` 与 `status` 都按 Job 内的值解析提供方与进度指纹，不再受 `XVT_TRANSLATION_BASE_URL` / `XVT_TRANSLATION_MODEL` 在另一个终端里的漂移影响；首批就失败时不写回，环境变量里的过期模型名不会先被钉进 Job（`continue` 没有 `--model`，写进去就没有入口再改）。API Key 永不落盘。要换模型：重新 `run`，或对已有 Job 执行 `xvt translate JOB --target-language LANG --model NEW`（显式值覆盖并写回），或直接编辑 `job.json` 里的 `config.workflow.base_url` / `model`。

提供方返回 HTTP 错误时，错误消息为 `translation provider returned HTTP <code> [x-request-id=…] (model=…, base_url=…): <响应体>`：追踪 ID（`x-request-id` 或 `x-ds-trace-id`）只在响应头带有时出现；生效的模型与端点只在不可重试的状态码（4xx 配置类错误）上附带，可重试的 429 / 5xx 不附带；响应体折成一行、剥离控制字符、截断到 500 字符，并经过与事件同一套脱敏。

兼容 API 默认每批最多翻译 25 个 cue，请求超时时间为 180 秒；可用 `--batch-size` 和 `--timeout-seconds` 针对单个新任务调整。已创建的 Job 继续使用其持久化配置。

`translate` 和 `prepare-translation` 支持结构化术语表及 `faithful`（默认）、`natural`、`concise` 三种风格。Q4 不改变默认风格：新 Job 仍使用 `faithful`，除非显式传入 `--translation-style`。术语表是 JSON 文件；命中当前批次源 cue 的术语才会写入 API 请求或 Agent 批次，避免无关提示膨胀：

```json
{
  "terms": [
    {"source": "OpenAI", "target": "OpenAI"},
    {"source": "Whisper", "target": "Whisper"}
  ]
}
```

`translate`、`prepare-translation` 和端到端 `run` 都支持该策略。`--glossary` 与 `--translation-subtitles` 互斥：导入译文时 XVT 没有按术语表翻译过，把用户自写译文里的术语偏差判成 error 级 `glossary_violation` 只会造成无出口的死锁，因此该组合在 `run` 入口就以退出码 2 拒绝，Job 不会创建。确实需要按术语表校对导入的译文时，先 `import-translation`，再用 `retranslate-cues` 逐条重译需要修正的 cue（该命令复用 Job 保存的策略快照）。`--translation-style` 不受此限制：导入译文的 Job 同样保存风格快照，风格不影响导入本身，但会对后续 `retranslate-cues` / `polish-translation` 生效。端到端 Job 会保存解析后的策略快照而不是术语表路径，因此 `continue` 即使在原术语表文件移动、修改或删除后，仍使用首次运行时的相同术语和风格。策略也会进入 API 翻译指纹；修改风格或术语表后不会复用旧的批次进度。译文 QA 会确定性检查命中源 cue 的术语是否包含要求的目标词；违规会以 `glossary_violation` 写入 `qa-translated.json`，阻断渲染和烧录。阻断的 error 级问题**全部**是 `glossary_violation` 时，`status` 会直接给出 `xvt retranslate-cues JOB --cue <违规 cue> --target-language LANG`——`glossary_violation` 是 error 级，`--acknowledge-subtitle-review` 只覆盖 review 级，没有这条出口该状态就是死路。它复用 Job 保存的策略快照，因此重译会按同一份术语表进行；`standard` Job 上只改写指定 cue，其余译文与全部时间轴保持不变，`polished` Job 上回填结果会成为新的翻译草稿并重启润色与语义校对（真实模型成本）。若判断是术语表本身需要调整，另一条路是改术语表后重跑翻译。报告里混有其他 error（时间轴、缺译文、显示宽度等）时不给该出口，仍需先修字幕。

Q4 在翻译前按已有 cue 确定性建立语义组：句末标点、相邻 cue 间隔达到 650ms、20 个 cue 或 30 秒会形成边界；达到上限时优先在句末、软标点、连接词前或最大停顿处分界。provider 批次默认最多容纳 25 个 cue，但只以完整语义组装箱，不会从组中切开；可通过 `--batch-size` 调整。批次中的 `semantic_groups` 仅记录各组的 cue ID，时间轴、cue 数量和顺序始终不变。响应只覆盖当前批次自己的 cue ID，不得输出作为只读上下文的相邻组的 ID。

新 Job 可显式选择翻译质量，默认仍为 `standard`：

```bash
uv run --no-sync xvt run INPUT --output OUTPUT \
  --target-language zh-CN \
  --translation-quality polished
```

`run`、`batch`、`translate` 和 `prepare-translation` 都支持 `standard|polished`。API 模式的 `polished` 先保存完整翻译草稿，再逐批润色；Agent 模式生成带 `task=translate_and_polish` 和 fingerprint 的单个 `translation-batches.json`。润色候选随后必须经过 Q6 语义校对；API 对可修复问题按完整语义组最多修复一次并复查，Agent 生成 `task=semantic_review_and_repair` manifest，使用 `apply-semantic-review JOB RESPONSE` 回填。旧 Job 或旧 batch 缺质量字段时继续按 `standard`。`--translation-subtitles` 不能与新 Job 的 `polished` 同时使用，应先导入译文再执行 `polish-translation`。

Q6.1c 要求 API 和 Agent 都把每个语义组作为连续话语处理：先理解完整组，再在不改变 cue ID 和时间轴的前提下生成自然、连贯的目标语言文本。翻译和润色优先使用直接、口语化的字幕表达，避免模型无依据添加破折号、公式化对比、空泛连接词或宣传式措辞；原文确有的对比、强调、列举、打断、语气和信息必须保留。专名、产品名和代码标识符没有术语表证据时不得猜测修正；语义校对只有在上下文矛盾、明显误听或可识别专名异常时才报告 `source_suspect`，源文修改继续由人工修订入口完成。

模型生成的显式简中译文（`zh-CN`、`zh-Hans` 及 `zh-Hans-*` 区域后缀形式）写入时还会经过保守的确定性标点收口：消除全角 `，`、`。`，其中句中位置按需替换为一个半角空格以保留 `OpenAI GPT-5` 一类词边界，行尾与换行前直接移除；模型把省略号写成的连续全角句号归一为单个 `…`；`？`、`！`、`；`、`：`、`——`、ASCII URL/版本号/代码标点及模型原有换行一律保留。左右同形引号按上下文推断开闭，但英文词内撇号和数字后的尺寸符号不参与引号计数。源 cue 末尾为问句而译文没有句末语义标点时补 `？`，位置镜像源文中问号相对末尾闭合符号的位置：源文 `(ready?)` 得到 `（准备好了吗？）`，源文 `Is it (a)?` 得到 `是吗（a）？`；译文闭合符号少于源文时按译文实际数量收敛。语义审查把半角空格和 cue 边界视为有效分隔，不会仅因缺少全角逗号或句号报告 `awkward_join`。导入译文、人工译文修订、源字幕、bare `zh`、繁中及其他目标语言保持原样。

语义复查或候选译文确定性 QA 仍有可修复问题时，XVT 会生成绑定当前候选、语义报告和 `translation_candidate_qa` 的 JSON/SRT 修订模板。两种载体都必须完整保留模板 cue ID 集合，并可用 `xvt apply JOB REVIEW --continue` 一步回填并继续。系统记录实际变化的 `changed_ids`，只重新检查包含这些 ID 的完整语义组，相邻组仅作只读上下文，未触及问题保持原结论；不会重新翻译、润色或再次自动修复，候选 QA 会完整重跑。存在 `source_suspect` 时还会生成源文模板；源文修改会失效译文及下游，因此不支持 `apply --continue`，`status` 会明确提示高成本路径与备选方案。详见 [Q6.1 方案](docs/Q6_1_HUMAN_REVISION_PLAN.md)。

源字幕存在误听或专名错误时，可显式生成源文修订模板。该路径只修改指定 cue 的源文字段，立即重新执行确定性源字幕 QA，并使旧翻译、润色、语义报告、渲染和烧录结果失效；ID、时间轴、词级时间戳和 provenance 保持不变：

```bash
uv run --no-sync xvt prepare-source-review JOB --cue 13 --cue 14
# 编辑命令输出的 source-review-*.json 中 items[].text；或用字幕工具编辑同名 .srt
uv run --no-sync xvt apply-source-review-fixes JOB REVIEW.json
# SRT 通道等价：保留 #<cue id> 注释、时间轴和文件名，只改源文
uv run --no-sync xvt apply-source-review-fixes JOB source-review-<fp12>.srt
# 源文变化会使旧译文失效，先确认新的恢复计划
uv run --no-sync xvt status JOB
# 按 status 输出的 next / before 命令继续
```

两种载体都绑定相同 source checksum 和精确 cue ID 集合，并汇聚到同一回填流程；改时间轴、增删 cue、注释与时间轴不符或修改 fingerprint 文件名都会被拒绝。源文修订与 `--translation-subtitles` 导入译文工作流不能组合，因为旧译文不再可信；准备和回填命令都会提前拒绝，`status` 也不会展示不可执行的源文路径。QA 的 `failed` 或 `needs_review` 仍会阻断翻译，修订命令不会绕过门禁；纯 `needs_review` 持久化为 `awaiting_input` 并返回确认/修订命令，只有 error 级问题记为 `failed`。

已有端到端 Job 具备 checksum 有效的 `translated_cues` 时，可显式补跑 Q5a 润色（**Agent 模式的 `polished` Job 除外**，见本节末尾）：

```bash
uv run --no-sync xvt polish-translation "/path/to/job.json"
```

命令先保存不可变草稿，再将工作流质量目标设为 `polished` 并失效旧译文下游。API 模式逐批写入 `translation-polish-progress.json`，中断后执行 `xvt continue JOB` 只续跑未完成批次；配置不完整的 `auto` 模式生成 `translation-polish-batches.json`，完成 Agent 响应后执行：

```bash
uv run --no-sync xvt apply-polish-translation "/path/to/job.json" RESPONSE.json
uv run --no-sync xvt continue "/path/to/job.json"
```

润色响应必须回传当前 `translation-polish-batches.json` 的 `fingerprint`、精确覆盖全部请求 ID，并且只能替换译文文本；旧响应不能用于新的 draft。`continue` 随后进入语义校对。如果语义报告仍有问题，`status` 会优先给出可编辑模板与回填命令：

```bash
uv run --no-sync xvt apply "/path/to/job.json" "/path/to/review.json" --continue
# 或用字幕工具编辑 review/ 下同名的 .srt 后回填（两条通道等价）：
uv run --no-sync xvt apply "/path/to/job.json" "/path/to/translation-review-<fp12>.srt" --continue
# 或在确认当前问题可接受时：
uv run --no-sync xvt continue "/path/to/job.json" --acknowledge-translation-review
```

`review/translation-review-<fp12>.json` 的字段如下。**回填只读取 `items[].id` 与 `items[].text`**，其余字段都是帮你判断「哪条必改、要缩到多少、原文是什么」的只读标注，改了不会生效，也不影响 fingerprint 校验；顶层的 `task` / `revision_fingerprint` / `scope` 必须原样保留：

| 字段 | 说明 |
| --- | --- |
| `task` / `scope` / `revision_fingerprint` / `report` / `qa_report` | 模板身份与来源报告路径；`revision_fingerprint` 绑定当前候选与报告，内容变化后旧模板失效 |
| `issues` / `qa_issues` | 本次触发修订的语义问题与候选译文 QA 阻断项全集（只读） |
| `items[].id` | cue ID，回填时必须完整保留模板的 ID 集合，且顺序为 ID 升序 |
| `items[].source_text` | 该 cue 的源文（只读标注） |
| `items[].must_fix` | 该 cue 是否被候选译文 QA 阻断；`true` 表示必须改到 QA 通过才能继续（只读标注） |
| `items[].qa` | 该 cue 的阻断项列表，每项含 `code`、`message`；行宽超限时额外给出 `display_width`、`limit`、`width_unit`，单位为 `ASS pixels` 或回退时的 `display units`。译文行宽项再给 `max_lines`：`limit` 是**每行**上限，译文最多占 `max_lines` 行；源文永不换行，其宽度项不带该键（均为只读标注） |
| `items[].text` | 当前译文，**唯一会被回填读取的可编辑字段** |

同名的 `.srt` 通道只含 `#<cue id>` 注释行与译文正文，不带任何标注——那些注释行是解析锚点，不能改动。需要看标注时对照 JSON 模板即可，两条通道等价。

确认绑定当前候选、完整语义处理 artifact 链和报告 checksum；内容变化后自动失效。初次报告包含可修复问题时不能提前确认，修复完成后仍会保留未改动源文对应的 `source_suspect`。确定性 QA 失败仍会阻断渲染与烧录。Q5a 的显式补跑仍只支持带工作流配置的端到端 Job；原子 `translate --translation-quality polished` 通过重跑同一命令恢复 API draft、润色和语义校对 checkpoint。

`translation-draft-cues.json` 是恢复润色的必要检查点。它缺失或 checksum 失效时，`status` 会要求人工恢复原始译文草稿，不会把已润色的最终译文再次复制为 draft。

**Agent 模式的 `polished` Job 不在上面两段的适用范围内**：`task=translate_and_polish` 的 manifest 把初译与润色合在同一次回填里完成，这类 Job 从来不写 `translation-draft-cues.json`，因此既不能用 `polish-translation` 补跑 Q5a 润色，也不存在「草稿失效需要恢复」这件事。在这类 Job 上执行 `polish-translation` 会以退出码 2 直接拒绝，并说明润色是在哪一步完成的；要改译文请走 `retranslate-cues`（逐条重译）或重跑一轮完整翻译。`polish-translation` 仍适用于 API 模式的 `polished` Job，以及先 `standard` 翻译、之后才决定补润色的端到端 Job。

对 QA 报告中定位出的单个或多个 cue，可使用 `retranslate-cues`。它只发送指定 cue，带相邻源 cue 作为只读上下文，复用 Job 已保存的术语策略（端到端 Job 以 workflow 的策略快照为准，与译文 QA 的术语校验同源；原子 Job 读顶层配置）；回填后保留其他译文与全部时间轴，重新执行完整译文 QA，并使旧 ASS、烧录视频和媒体 QA 失效：

```bash
uv run --no-sync xvt retranslate-cues "/path/to/job.json" \
  --cue 18 --cue 24 \
  --target-language zh-CN
```

Agent 模式会生成绑定当前源文、译文、策略和提示词版本的 `cue-retranslation-batches.json`；响应必须复制其中的 fingerprint，并且只回填这些 cue ID。旧响应或输入变化前生成的响应会被拒绝：

```bash
uv run --no-sync xvt apply-cue-retranslation "/path/to/job.json" \
  "/path/to/cue-retranslation-response.json" \
  --cue 18 --cue 24 \
  --target-language zh-CN
```

Agent 模式请求重译后，Job 一直停在等待态直到回填：`status` 报 `awaiting_input` 并列出 manifest 路径与拼好的回填命令，`continue` 不会宣告完成、也不会继续渲染或烧录，`batch-continue` 把该条目记为 `awaiting_input` 而不是已完成。回填失败（fingerprint 对不上、`--cue` 或 `--target-language` 写错、顺序不一致等）不会让这次等待作废：这些校验全是只读的，`TRANSLATE` 保持 `awaiting_input`，盘上的 manifest 原样保留，改对参数再回填一次即可推进。`TRANSLATE` 因别的原因落到 `failed` 时（例如 API 模式的 `retranslate-cues` 已经写出 manifest、随后调用提供方失败，或旧版本 xvt 留下的 Job）这次等待同样挂得住：只要 manifest 与当前源文、译文仍然对得上，`status` 与 `continue` 就继续提示回填，不会改口报完成，也不会重复给出你刚跑过的 `retranslate-cues`——那份 manifest 可以直接拿去走 Agent 回填。要放弃一次重译，重新运行一轮完整翻译（`xvt translate JOB --target-language LANG`）即可取代它：准备新批次时会把这份重译 manifest 移出登记，Job 转为等待新的整轮回填（新的整轮请求登记更晚，因此优先于这次重译等待，也优先于上一次译文 QA 留下的阻断）。`xvt continue` 本身会停在这次重译等待上，不会替你放弃；仍然可以手工删除 `artifacts/cue-retranslation-batches.json`，删除后 `status` 恢复原有分类。

拼回填命令时 `--cue` 的顺序必须与 manifest 里的批次顺序一致（也就是当初 `retranslate-cues` 的 `--cue` 顺序）：`apply-cue-retranslation` 会用传入的顺序重新构造 manifest 并做全等比对，顺序不同会被拒绝。`status` 给出的命令已经按 manifest 顺序拼好，直接复制即可。

回填的实际代价按质量档不同：`standard` Job 上只有选中的 cue 被改写，其余译文与全部时间轴保持不变，随后重跑确定性译文 QA 与渲染；`polished` Job 上回填结果会成为**新的翻译草稿**（`translation-draft-cues.json`），旧的润色候选、语义校对结论与最终译文一并失效，需要重新走一遍润色与语义校对——这条腿会真实调用模型，不是零成本。

若端到端 Job 请求烧录，QA 通过并生成字幕后再执行 `xvt continue JOB`。局部修复不支持改变目标语言，也不接受重复或不存在的 cue ID。

不使用 API 时，可走 Agent 协议：

```bash
uv run --no-sync xvt prepare-translation "/path/to/job.json" \
  --source-language en \
  --target-language zh-CN \
  --glossary "/path/to/glossary.json" \
  --translation-style natural

uv run --no-sync xvt apply-translation "/path/to/job.json" \
  "/path/to/translation-response.json" \
  --target-language zh-CN
```

响应格式见 [翻译协议](skills/video-translate/references/translation-protocol.md)。

manifest 与源 cue 绑定：`prepare-translation` 之后若源 cue 发生变化（例如执行了源文修订或 `rebuild-source`），旧响应会被拒绝，必须重新 `prepare-translation` 再翻译新 manifest。已登记的 manifest 文件被改动或损坏（checksum 失效）时同样拒绝回填。

响应写错不会毁掉这次等待：`apply-translation`（统一入口 `xvt apply` 同理）与 `import-translation` 的读取、结构校验、ID 覆盖比对与字幕映射全是只读动作，都在触碰 Job 状态之前完成——文件读不出、不是 UTF-8、ID 覆盖不全、源 cue 已变或字幕对不上时命令以退出码 2 失败，但 `TRANSLATE` 原地保持 `awaiting_input`，`status` / `continue` / `batch-continue` 继续提示回填，换对文件再回填一次即可推进，不需要（也不该）重新跑一轮翻译。局部重译的 `apply-cue-retranslation` 同此约定。

如果已有机翻字幕，可直接导入：

```bash
uv run --no-sync xvt import-translation "/path/to/job.json" \
  "/path/to/machine-translated.srt" \
  --target-language zh-CN
```

源字幕时间轴始终优先。数量不一致的译文只有在时间覆盖完整时才能合并。

### 6. 只使用 YouTube 字幕

```bash
uv run --no-sync xvt run "https://www.youtube.com/watch?v=VIDEO_ID" \
  --output "/absolute/path/to/output" \
  --youtube-subtitles \
  --subtitle-language en \
  --allow-auto-subtitles
```

XVT 仅在传入 `--youtube-subtitles` 时请求平台候选字幕，且只有传入 `--allow-auto-subtitles` 才会请求自动字幕。yt-dlp 会把语言写进字幕文件名，同一 Job 的下载目录可能同时留有多个语言或变体；XVT 选取时先精确匹配 `source.<language>.srt`，再匹配 `source.<language>-*` 与 `source.<language>.*`（大小写不敏感），都没有才回退到字典序第一个。新 Job 默认 `--source-strategy auto`：人工候选 QA 通过直接采用，失败时先尝试对齐再回退 ASR；自动候选在翻译或烧录任务中最终使用 ASR，在只生成源字幕且 QA 通过时可直接采用。`subtitles` 强制候选为时间轴，`asr` 强制媒体转写（不能用于纯字幕输入，也不能与 `--align-subtitles` 同用）；注意 `subtitles` 不会自己去请求平台字幕，没有候选时它会直接失败并提示补 `--youtube-subtitles`。候选 QA 与最终选择会写入 `source-candidate-qa.json`、`source-selection.json`。需要登录态或代理时，必须由用户显式传入 `--cookies-from-browser` 或 `--proxy`。

显式请求 YouTube 平台字幕并传入 `--cookies-from-browser` 时，若登录态查询未找到匹配的人工字幕，且没有有效的已下载字幕或用户源字幕，XVT 会补做一次匿名查询。找到同一视频的匹配人工字幕后，字幕也匿名下载；该路径忽略 yt-dlp 本机配置以避免重新带入 Cookie，但保留显式代理，媒体下载仍使用原访问参数。补查失败会报错，不把提取失败当成字幕不存在。匿名来源记录在 `remote.json` 的 `subtitles_anonymous` 与 `remote_subtitles_selected` 事件的 `anonymous` 字段中。此行为同样适用于 `polished`；已有候选保留原来源分类，已生成源 cue 的 Job 不会自动更换源字幕。

### YouTube 视频下载画质

完整 YouTube 视频下载显式使用 `bv*+ba/b`、`lang,res` 排序，不设 1080p 上限。传入浏览器 Cookie 时比较原访问方式与忽略本机配置的匿名方式，保留显式代理；优先原音轨，再比较短边分辨率，同等条件保留原访问方式；但平局时若只有 Cookie 侧提取不完整而匿名侧干净，改走匿名侧（画质一致因此没有降级风险，`reason` 记为 `anonymous_clean_extraction`）。选定一侧后、下载开始**之前**先做一次磁盘容量预检：按所选格式的登记大小（`filesize` 优先于 `filesize_approx`）与目标目录所在文件系统的可用空间比较，明显不够就以退出码 3 失败并发 `download_space_insufficient` 事件，一个字节都不下载。video / audio 分离的格式下载后要合并，合并完才删中间文件，所以门槛按两份算；单文件格式按一份。探测拿不到大小时**跳过**预检而不是拦下（只做证伪，不猜），所以它不会误拦空间充足的下载。**没有 Cookie、或不是 YouTube 的完整视频下载同样会预检**：那条路径本来没有探测数据，所以下载前自己探一次（用与下载完全相同的格式选择器与访问参数，否则量的不是要下的）；站点元数据拿不到或形状不同时一律跳过预检、照常下载，不让一次探测把下载弄挂。只有音频下载（转写用的 `bestaudio/best`，通常几十 MB）不做预检。固定获选格式 ID 下载后，以 ffprobe 核对尺寸、音视频流和时长；格式提取不完整或比较失败时停止，不悄悄改选低清。匿名查询失败也会保守停止，受限视频可使用本地媒体入口。

成功下载可生成 `source.download.json` 与可选 `media_download_selection` artifact，记录尺寸、访问方式、音轨身份与 checksum，不保存 Cookie 或签名 URL。该摘要不决定媒体有效性。升级后旧 Job 仍复用 checksum 有效的低清媒体，不自动重下载；已有译文需要高清重烧时使用 `xvt burn JOB --media /path/to/HD.mp4 --output /path/to/output.mp4`。

### 7. 重建既有 Job 的源字幕

当媒体 Job 的源字幕 QA 出现 error 时，可显式用 ASR 重建时间轴：

```bash
uv run --no-sync xvt rebuild-source "/path/to/job.json" \
  --strategy asr \
  --cookies-from-browser "firefox" \
  --proxy "http://127.0.0.1:7890"
```

这是 advanced 原子命令，`continue` 不会自动执行。它优先复用校验通过的词级转写、规范化音频和本地或已下载媒体；只有远程 Job 缺少这些可复用内容时，才按显式 Cookie/代理重新获取。命令持久化 ASR 策略与修复意图并关闭对齐，失效旧候选 QA、source cue、选择、重分段及全部下游产物，但保留 Job 内 checksum 有效的输入译文副本，以便原始外部译文文件已移动时仍可按新时间轴重新映射。**保留不等于还能用**：新的源时间轴可能与那份译文完全对不上，命令收尾会当场判定并说明——对不上时它不再提示 `xvt continue`（那条命令必然失败），而是给出 `xvt import-translation JOB <对齐新时间轴的译文> --target-language ...`，`xvt status` 同步归为需要人工处理并给出同一条出口。修复中断后 `status` 会继续给出显式重试命令；源媒体没有音轨、又没有可复用的词级转写或规范化音频时（远程 Job 指已下载的可复用媒体没有音轨；没有可复用媒体时照旧重新下载），命令在改动 Job 之前就以退出码 2 拒绝（「本次未改动 Job」），此时只能新建 Job，见上文「无声视频需要转写时同样会被拒绝」；成功后端到端 Job 运行 `xvt continue JOB`，旧原子 Job 运行 `xvt translate JOB --target-language ...`。`status` 在三种状态下会建议此命令：非 ASR 源字幕 QA 为 error 且可重建时（首次建议，ASR 自身 QA error、`needs_review` 和译文 QA 不会重复建议重建；登记的媒体信息说源没有音轨、又没有可复用的词级转写或规范化音频时不建议，见上文「无声视频需要转写时同样会被拒绝」；远程 Job 撞上下载无声视频（E16）之后，会重新下载视频的重建同样不建议），以及 `--align-subtitles` 的两种 fail-closed 失败——对齐置信度低于门限、或对齐后字幕 QA 出 error 级问题——此时它是唯一能作用在既有 Job 上的出口。

### 8. 生成短片段预览

在烧录整段视频前，可以围绕指定 cue 快速检查字体、位置、换行和同步：

```bash
uv run --no-sync xvt preview "/path/to/job.json" \
  --cue 18 \
  --duration 15
```

也可以显式指定起点和输出路径：

```bash
uv run --no-sync xvt preview "/path/to/job.json" \
  --start 90 \
  --duration 15 \
  --output "/absolute/path/to/preview.mp4"
```

不传 `--cue` 或 `--start` 时，默认从第一条有效译文 cue 附近生成 15 秒预览。预览使用与正式烧录相同的字体、分辨率自适应码率和硬件回退逻辑，但不会修改正式 `burn`、`media_qa` stage，也不会覆盖 `bilingual.ass` 或 `burned.mp4`。本地纯音频 Job 以及没有有效 `source_video` 的远程 Job 必须通过 `--media` 提供视频。

预览与烧录共用同一道 fail-closed 译文 QA 门（见下文“译文 QA 门”）。缺少 checksum 有效的译文 cue 或译文 QA 报告时，命令以退出码 4（`workflow` 类别）失败——这是 Job 状态问题，不是参数错误。

### 9. 单独烧录双语字幕

```bash
uv run --no-sync xvt burn "/path/to/job.json" \
  --media "/path/to/video.mp4" \
  --output "/path/to/bilingual.mp4"
```

默认优先 VideoToolbox，仅在 FFmpeg 报出已知的硬件编码器错误（会话创建失败、编码器打开失败、硬件繁忙、编码器不支持该质量参数等，判据是 `burn.py` 的 `HARDWARE_ENCODER_ERRORS` 特征串）时回退 libx264；字幕文件、路径或滤镜错误一律原样失败，不回退。使用 `--software` 可直接指定软件编码。远程作业未传 `--media` 时会下载视频流；本地音频作业则必须通过 `--media` 提供视频。

烧录和预览把 `bilingual.ass` / `preview.ass` 作为 `-vf ass=filename=...` 传给 FFmpeg，字幕路径按 filtergraph 的两层规则转义，因此 Job 目录（由 `--output` 决定）路径中的单引号、逗号、分号、方括号和冒号都不影响烧录，例如 `--output "/Users/me/Tom's Videos"` 可正常工作。

#### 译文 QA 门

原子 `xvt burn` 和 `xvt preview` 与端到端链路共用同一道 fail-closed 的译文字幕 QA 门，不能用来绕过 QA：

- 必须同时存在 checksum 有效的译文 cue 和译文 QA 报告；任一缺失或 checksum 失效都会被拒绝。
- 报告为 `pass` / `warning` 时放行；出现 error 级问题或报告结构异常一律拒绝。
- 报告为 `needs_review` 时，只有报告内**全部** review 级问题都已被仍然有效的确认记录覆盖才放行。确认记录同时绑定当前源 cue 与**它被给出时你看到的那份 QA 报告**：源字幕或译文任一变化，报告就变了，旧确认自动失效，需要重新查看报告再确认（不会出现「为旧译文确认过，新译文恰好同样超宽就被自动放行」）。确认通道只有 `xvt continue JOB --acknowledge-subtitle-review`，因此确认必须在 `xvt run` 创建的端到端 Job 上完成。
- 原子 Job（单独 `xvt translate` 创建、没有持久化 `config.workflow`）上 `xvt continue` 不可用，报错会引导重跑 `xvt translate JOB --target-language LANG` 重新生成译文与 QA 报告。
- `burn` 的 QA 门在远程媒体下载之前执行：注定被拒的 Job 不会先下载整段视频。
- 端到端 Job 上，QA 报告单独缺失或 checksum 失效（译文 cue 与字幕文件都仍然有效）时，`xvt status` 归为 `retryable`，`xvt continue` 会从现有译文 cue 重算 QA 并重新写出字幕渲染产物，**不会重新翻译**（零翻译 API 调用）。重算内容与旧产物一致时 checksum 不变，也不会触发重新烧录。`needs_review` 的既有确认记录仍然有效，重算后依旧放行；重算结果为 `failed` 或出现新的 review 级问题时按常规 QA 阻断处理（`failed` 以退出码 4 失败）。

## 输出与质量控制

典型产物位于 `jobs/<job-id>/artifacts/`：

| 文件 | 用途 |
| --- | --- |
| `source.srt` | 原文字幕 |
| `translation-context.json` | 确定性术语候选包（只在跑过 `build-translation-context` 的 Job 上出现） |
| `translation-batches.json` | Agent 翻译批次 |
| `translation-progress.json` | API 翻译断点进度 |
| `translation-draft-cues.json` | 润色前的不可变译文草稿 |
| `translation-polish-batches.json` | Agent 润色批次 |
| `translation-polish-progress.json` | API/Agent 润色恢复进度 |
| `translation-polished-cues.json` | 完成润色且待统一收尾的 cue |
| `translated.srt` | 仅译文字幕 |
| `bilingual.srt` | 中英双语字幕 |
| `bilingual.ass` | 带独立中英样式的字幕 |
| `preview.ass`、`preview.mp4` | 短片段预览字幕和视频 |
| `qa.json`、`qa-translated.json` | 字幕 QA 报告 |
| `aligned-subtitle-qa.json` | 对齐后字幕 QA 报告（只在跑过 `--align-subtitles` 或自动对齐的 Job 上出现） |
| `burned.mp4` | 烧录视频 |

**按 Job 登记表取产物，不要按固定文件名取。** 上表是典型命名，不是契约：产物的有效性只认 Job 登记表里的内容 checksum（`xvt status --json` 的 `recovery_plan.reusable_artifacts`、`job.json` 的 `artifacts[]`，`xvt verify` 逐项复核）。两类情况会让固定路径取到错误内容：

- 源文修订（`apply-source-review-fixes`）把 `source_cues` / `source_srt` / `subtitle_qa` 重新指向 `source-reviewed-cues-<fp12>.json`、`source-reviewed-<fp12>.srt`、`source-review-qa-<fp12>.json`，而**带旧文本的 `artifacts/source.srt` 仍留在原地**。
- `rebuild-source` / `resegment-translation` / 源文修订会一并失效 `translation-context.json`：候选包的 `evidence.cue_ids` 与 `source_cues_checksum` 都绑定旧那套 cue，留着就是一份讲不清现状的旧证据。需要时重跑 `xvt build-translation-context`。
- `rebuild-source` / `resegment-translation` 失效下游后，`translated.srt`、`bilingual.srt`、`bilingual.ass`、`qa-translated.json` 会被移出登记表，但**文件本身仍以陈旧内容留在目录里**。

这些残留文件是刻意保留的恢复证据，不会被自动删除。按固定路径读取产物的脚本请改读 Job 登记表，或先用 `xvt verify JOB` 确认。

双语输出会折叠每种语言内部的源字幕换行，确保每个 cue 为“译文一到两行 + 原文一行”；译文只在整段超显示上限时才切成两行（见下）。对 16:9 横版英文，64 个显示单位以内通过，65 到 72 个显示单位仅警告，超过 72 才需复核；窄画幅会自动收紧上限。中文维持更严格的每行上限（36 个显示单位）。

译文整段超过显示上限时，QA 与 ASS 写出会先按禁则确定性地把它切成最多 2 行（`segment.wrap_target_lines`，行首行尾禁则不得违反），两行都不超限就通过并在报告里记一条 `target_wrapped` warning；切不开（单个词或字、整段放不下的片假名连续段、只能违禁才切得开）或切完仍超限才像以前一样要求复核，文案仍以 `target line width N exceeds M display units` 开头，后缀为 ` after wrapping into 2 lines`。切分不会把一个词从中间劈开：`OpenAI GPT-5` 一类 Latin / 数字连续段与 `グラフィックス` 一类片假名连续段各算一个整体，中点 `・` 与双连字符 `゠` 前后仍是合法切点；日文的平假名与汉字仍按字切（那要分词器才能判，禁则与字符类都挡不住）。ASS 写出与 libass 行宽测量使用同一份切分，QA 量的就是烧出去的；cue 的 ID、起止时间和数量不变，`translated.srt` / `bilingual.srt` 不换行，源文也不换行。

字幕 QA 的 `reading_speed` 提醒按「阅读单位」每秒计：空白与标点不计，CJK 语言下 ASCII 字母与数字每个计半个单位（向上取整）；上限为 zh 9、ja / ko 13、其余语言 20 单位/秒。该口径只用于 QA 判定，翻译侧的 `max_target_characters` 预算仍按字符数计。

烧录完成后会做媒体 QA，结果写入 `media-qa.json`：检查输出有视频流；源媒体有音频时输出也必须有音频流；输出若有音频，编码必须是 AAC；输出分辨率必须与源视频一致；输出时长与源媒体的偏差不得超过 500ms。任一项不满足则报告为 `failed`，任务以失败收口，不宣告完成。

字幕文本里的字面花括号会被保留：`bilingual.ass` 渲染时把 cue 文本中的 `{` `}` 转义为 libass 的 `\{` `\}`，因此 `{x}`、`{0}` 一类占位符会正常显示，而 `{\an8}`、`{\pos(...)}` 只作为文本呈现、不会真的改变字幕位置或样式；`source.srt`、`translated.srt`、`bilingual.srt` 导出时同样原样保留花括号。导入端按字幕的实际格式分叉（判定依据是解析出的格式而不是文件后缀，`.srt` 后缀装着 ASS 内容仍按 ASS 处理）：

- SRT/VTT（`--subtitles`、`--translation-subtitles`、`import-translation`）保留字面花括号，因此“导出 SRT → 用字幕工具编辑 → 再 `import-translation` 导回”这条链路不再丢失花括号内容。人工修订 SRT（`source-review-<fp12>.srt` / `translation-review-<fp12>.srt`）使用独立的纯文本解析器，同样保留。
- ASS/SSA 里的 `{...}` 是覆盖标签或注释块的语法本身，导入时仍整段剥除。

**输入字幕必须是 UTF-8（容忍 BOM）。** `--subtitles`、`--translation-subtitles`、`import-translation`、纯字幕输入以及人工修订 SRT 都按 UTF-8 读取，文件开头的 BOM 会被自动去掉（带 BOM 的 VTT 因此不再被误判成 SRT）。GBK、Big5、Shift_JIS、带 BOM 的 UTF-16/32 等非 UTF-8 文件会以退出码 2 报错并给出转码建议（例如 `iconv -f gb18030 -t utf-8 old.srt > new.srt`，或用编辑器另存为 UTF-8）；只有命中 UTF-16/32 的 BOM 时才会在消息里点名疑似编码。不带 BOM 的 UTF-16/32 能被 UTF-8 解码器「成功」解出夹带 NUL 的文本，因此它走的是解析失败分支（同样是退出码 2），消息会提示文件含 NUL 字节、疑似无 BOM 的 UTF-16/32。XVT 不猜测本地编码——猜错会把乱码写进翻译请求、checksum 和成品画面。内容无法按字幕解析时同样以退出码 2 报错，而不是抛出裸 traceback。

已知限制：SRT/VTT 里任何 `{\…}` 形态的字面文本（`{\an8}`、`{\alpha}` 一类公式或转义写法）与真正的覆盖标签无法区分，仍会被剥除，`{` 与 `\` 之间有空白也一样；SRT 文本里的字面 `\N` 仍被当作换行标签转换。字幕的写出只支持 `.srt` / `.vtt`，`.ass` / `.ssa` 会以 `unsupported subtitle output format` 拒绝——带样式的 ASS 输出由 `bilingual.ass` 的渲染路径负责。

若译文 QA 因超过硬显示阈值而失败，可对具有词级时间戳的 ASR cue 执行重切：

```bash
uv run --no-sync xvt resegment-translation "/path/to/job.json"
```

该命令只按语义优先边界重切超宽 cue，不会按字符拆旧译文；这里的「超宽」指整段译文超过显示上限的 cue，不论是否已被换行。它会重建 `source-cues.json` 和 `source.srt`，使旧翻译批次、译文、QA、ASS 与烧录产物失效，并写入 `translation-resegmentation.json` 审计报告。端到端 Job 随后执行 `xvt continue JOB`，原子 Job 则按提示重新执行 `xvt translate`。用户导入的源字幕没有 ASR 词级时间戳，命令会拒绝改写其时间轴。

## 恢复与诊断

```bash
uv run --no-sync xvt status "/path/to/job.json"
uv run --no-sync xvt verify "/path/to/job.json" --json
uv run --no-sync xvt continue "/path/to/job.json" --events-jsonl
uv run --no-sync xvt resume "/path/to/job.json" --events-jsonl
uv run --no-sync xvt batch-continue "/path/to/batch.json" --events-jsonl
```

`continue` 根据 `run` 时持久化的目标补齐未完成步骤：远程检查或下载失败时会在同一个 Job 中重新获取素材，API 翻译、润色或语义校对中断会复用各自批次进度（Base URL 与模型取 Job 内已固化的值，换一个环境变量不同的终端也不会让指纹漂移、进度清零；API Key 仍只读当前终端的环境变量），Agent 等待会停在 `apply-translation`、`apply-polish-translation` 或 `apply-semantic-review`，局部重译（`retranslate-cues`）的等待停在 `apply-cue-retranslation`（`status` 会把具体 cue ID 与目标语言拼进命令；这一步不由 `continue` 或 `xvt apply` 推进），烧录失败只重跑烧录。译文交付物被删除或改坏时，`continue` 会从现有译文 cue 零 API 成本重建：`translated.srt`、`bilingual.srt`、`qa-translated.json` 与 `bilingual.ass` 都是「译文目标是否满足」的判定条件，其中任何一项失效都会让 `status` 归 `retryable` 并由 `continue` 走一次重算 QA + 重新渲染（不调用翻译提供方、不重写 cue）；`bilingual.ass` 这一项只对已经渲染过 ASS 的 Job 生效，纯音频与纯字幕 Job 从来不产出 ASS，不会因此永远收敛不了。上一次译文 QA 失败（例如术语死锁）之后又开了一次新的 Agent 等待时——最典型的是放弃局部重译、改跑一轮完整的 `xvt translate --provider agent`——等待优先于旧的 QA 阻断：`continue` 返回 `awaiting_input` 并提示回填，而不是抛错要求先修字幕，`status` 与 `batch-continue` 同口径（条目停在 `awaiting_input`，不记为失败）。烧录成品只有在 checksum、派生指纹和媒体 QA 全部有效时才会复用；媒体 QA 失败不会被 `status` 或批处理误判为完成。`run` / `continue` 在宣告完成（`workflow_completed`）之前还会重跑一次恢复计划做终检：计划仍有剩余步骤说明执行侧与 `status` 对同一份 Job 给出了相反结论，命令以退出码 4 失败并列出剩余步骤，而不是先报完成再让 `status` 说还差一步。正常完成路径不受影响；真实任务上撞到它请运行 `xvt status JOB` 并附该 Job 反馈，这是程序侧问题。`polished` Job 的润色草稿（`translation-draft-cues.json`）缺失或 checksum 失效时，只有翻译进度 checkpoint 能零 API 成本重建草稿，`continue` 才会继续；否则它以人工修复提示停下，不会静默重新翻译并重新润色全文，`status` 的分类与该判定一致；该判定本身不产生任何副作用，翻译提供方当前无法解析（配置不全）时按「不可重建」处理。这种 `manual_fix` 不再是死路：Job 内仍有 checksum 有效的 `translated.srt` 时，`status` 的首选命令是 `xvt import-translation JOB <那条字幕的确切路径> --target-language LANG`（它会把这份字幕重新写成译文草稿，Job 随后可照常 `continue`；代价是这份字幕被登记为导入译文，现有译文与语义校对结论一并失效、润色腿要重跑）；没有 checksum 有效的译文字幕时仍然不给首选命令（物理文件在不在盘上不作数），但会点名那个缺失或已变化的草稿文件路径。两种情形都附带 `xvt translate JOB --target-language LANG --provider …` 作为备选，它是整轮重译 + 重润色。原子/历史 Job（没有持久化 `config.workflow`，例如旧版本 xvt 落盘或只用过 advanced `xvt translate` 的任务）上，若译文 cue 仍然有效、只有 `qa-translated.json` 失效，`status` 不再报「已完成」——烧录与预览的安全门以这份报告为硬前置，报完成会让用户在「门说去修、status 说已完成」之间打转。它现在归为 `retryable`，首选命令是 `xvt import-translation JOB artifacts/translated.srt --target-language LANG`：该命令与端到端 `continue` 的 render 走同一个收尾，从 Job 内仍然 checksum 有效的译文字幕零 API 成本重建 QA 与渲染产物（它会把这份字幕登记为导入译文，Job 从此带上「导入译文」的痕迹）；Job 内没有可复用的译文字幕时归为 `manual_fix`，只能重跑 `xvt translate`（会重新调用翻译提供方）。原子 `xvt burn` / `xvt preview` 的 QA 门文案给出同一条命令。这条零成本出口**不适用于 `polished` 质量的 Job**：`import-translation` 与其余回填路径共用同一个收尾，在 `polished` Job 上会把这份字幕写成一份新的润色草稿，QA 不重建、渲染不执行，润色候选、语义校对结论与最终译文一并失效，整条润色腿要重跑（真实模型成本）。因此 `polished` 原子 Job 上这种状态直接归 `manual_fix`，只推荐重跑 `xvt translate`，QA 门也回到通用文案。另有一条相邻的等待态残留：`TRANSLATE` 停在 `awaiting_input` 但 Job 内已经没有 checksum 有效的翻译批次 manifest 时，没有任何响应能回填这次等待，`status` 归 `retryable` 并引导重跑 `translate` 重建批次，而不是给一条注定被 fingerprint 拒绝的 `apply-translation`。**`polished` 原子 Job 上「润色候选仍有效」同样给在途等待让路**：`TRANSLATE` 停在 `awaiting_input` 且翻译批次 manifest checksum 有效时，`status` 报等待并引导 `apply-translation`，不再推荐 `xvt translate --translation-quality polished`——那条命令在这个状态下不会继续语义校对（Agent 模式下它只重写一遍 manifest 就返回），用户当初显式传过 `--batch-size` 或 `--glossary` 时还会改掉 manifest 的 fingerprint、让手里准备好的响应被拒收。`resume` 仅负责从规范化音频、词级转写或源 cue 恢复转写主链路。`verify` 会重新计算 artifact 的 SHA-256。`status` 使用同一套结构化恢复计划，区分可重试、等待输入、需要人工修复、不可自动恢复和已完成（对应 `retryable`、`awaiting_input`、`manual_fix`、`unrecoverable`、`complete`），并只把 checksum 有效的 artifact 视为可复用产物；`--json` 会额外输出 `recovery_plan`。

任务创建后会立即显示 `job.json` 路径。后续失败时，普通模式会显示失败阶段、任务路径和结构化恢复建议；已有 Job 的原子命令同样保留任务路径。恢复建议按「待编辑文件 → 前置命令 → 首选命令 → 备选命令」固定顺序输出，只有失败/中断和 `status` 这两个需要溯源的场景才额外列出报告路径；同一修订通道的 JSON 与同名 SRT 不各占一行，只列 JSON 并在行尾注明「（同名 .srt 亦可）」，两副载体都照旧接受。等待态里 `恢复建议：` 与紧邻的 `[等待] 翻译需要输入：` 逐字相同时不重复打印；这一去重仅在事件流与 stdout 同时连到终端（TTY）时生效，任一侧被重定向（例如 `xvt run … > out.txt`）时 `恢复建议：` 仍会打印，避免管道或日志里丢掉这条原因。用户按 Ctrl-C（SIGINT）或向进程发送 SIGTERM 时，外部命令的整个进程组会被清理，当前运行阶段记录为失败，CLI 分别返回退出码 130 和 143 并重新计算恢复计划；被打断阶段的错误文本为 `interrupted by user`。独立 `preview` 被打断不会生成正式工作流恢复计划，而是提示重新运行 `preview`。批处理在任何时刻被打断都会落盘：仍在运行的条目降级为 `interrupted`，`batch.json` 的 `status` 同样写成 `interrupted` 并带上 `next_action`（继续用 `xvt batch-continue`），不会停在 `running` 且没有下一步。字幕 QA 失败只展示报告和人工修复提示，不会错误建议继续烧录。字幕 QA 的 error 级问题记为 `failed`，纯 `needs_review` 记为 `awaiting_input`，两者都会停止工作流、不允许继续烧录；原子命令同样不会误发 `cli_completed`。 对 `needs_review` 级的报告（例如导入字幕折叠后超宽），确认可接受后可用 `xvt continue JOB --acknowledge-subtitle-review` 显式放行：确认记录绑定当前字幕内容、被确认的那份 QA 报告与具体问题集合，源字幕或译文变化（报告随之变化）或出现新的 review 问题后自动失效；error 级问题（时间轴无效、缺失译文、术语违规等）永远不能通过该通道放行。当前 schema 的 Job 缺少必填字段、stage 或正确字段类型时会返回无效输入错误，不输出 Python traceback；`source-cues.json`、`translated-cues.json` 等 cue 产物结构损坏时同样收口为无效输入错误（退出码 2 并发出 `cli_failed`），未知字段按前向兼容忽略。命令行里给出的 `job.json` / `batch.json` 路径不存在（或指向目录），以及 Agent response 文件缺失、不是 UTF-8 编码或不是合法 JSON，都以退出码 2（`invalid_input`）报错并给出路径，不再归入依赖故障（退出码 3）——这些位置参数永远来自用户输入。响应文件的编码要求与输入字幕一致（UTF-8，容忍 BOM），非 UTF-8 时 `xvt apply` 会附上转码建议（例如 `iconv -f gb18030 -t utf-8 old.json > new.json`）。这类回填失败只影响这一次命令：校验是只读的，Job 状态不变，原本在等的那一步仍在等，换对文件重来即可。反过来，Job 内**已登记**的 artifact 文件缺失不是用户输入错误：路径来自 Job 自己，仍按依赖或工作流问题处理，用 `xvt status` / `xvt verify` 定位。远程端到端任务即使尚未形成媒体 checkpoint，也可以用 `xvt continue JOB` 重试检查和下载；重新提供 `--cookies-from-browser` 或 `--proxy` 时，这些参数同时用于远程检查与素材下载。任务创建前的参数或输入错误仍需修正后重新执行。

`run`、`continue`、`batch`、`batch-continue`、`translate`、`prepare-translation`、`apply`、`apply-translation`、`polish-translation`、`apply-polish-translation`、`apply-semantic-review`、`acknowledge-translation-review`、`import-translation`、`build-translation-context`、`resegment-translation`、`retranslate-cues`、`apply-cue-retranslation`、`preview` 和 `burn` 支持 `--events-jsonl`。该模式保留机器接口：stdout 只输出逐行 JSON 事件，不混入普通进度文本；端到端链路还会输出 `workflow_started`、`workflow_waiting`、`workflow_completed`、`download_progress`、`transcription_progress` 和 `burn_progress`，其中完成事件会列出 checksum 有效的用户产物，仅生成源字幕时也包含 `source.srt`。完整步骤计划 `workflow_planned` **只有 `run` 首跑会发**：`continue` 只发带 `continuation=true` 的 `workflow_started`、不重发计划，它的剩余步骤由 `status` / `recovery_plan` 的 `advance_steps` 给出。批处理会输出 `batch_started`、逐项终态和带汇总计数的 `batch_finished`，预览会输出 `preview_started`、`preview_progress` 和 `preview_completed`。`transcription_progress` 的 `determinate=true` 表示可用真实百分比（当前为 faster-whisper），MLX 使用 `determinate=false` 和 `elapsed_seconds`，只有词级时间戳验证成功后才发送 100%。完成或失败时以结构化终态事件收口；批处理存在失败项或等待输入项时不会发出 `cli_completed`。命令事件和批处理错误报告会脱敏代理账号、密码、Cookie、鉴权请求头和常见签名查询参数（签名查询参数的脱敏与有没有 `https://` 前缀无关：yt-dlp 与 urllib3 那种只带 `/videoplayback?sig=…` 路径、或协议相对 `//host/…?sig=…` 的失败消息同样覆盖）；翻译提供方 HTTP 错误里回显的响应体，以及写进 `job.json`、由 `status --json` 原样输出的失败原因，在产生消息处就套用同一套脱敏，不依赖事件边界。

`apply-translation-review-fixes` 同样支持 `--events-jsonl`，并通过 `translation_review_input_ready` / `translation_review_revised` 表达模板准备和修订接受；事件不会携带字幕正文。

## 退出码

CLI 使用集中定义的退出码表达终态语义（见 `src/xvt/errors.py`）：

| 退出码 | 含义 |
| --- | --- |
| 0 | 命令成功完成 |
| 2 | 用户输入或配置错误，需修正后重试 |
| 3 | 外部依赖或子进程故障（`doctor` 未通过、翻译提供方故障等） |
| 4 | 内部工作流不变量被破坏，或 Job 状态不满足命令前置条件（例如 `preview` / `burn` 缺少 checksum 有效的译文与 QA 报告，译文 QA 未放行，或 `run` / `continue` 的完成终检发现恢复计划仍有剩余步骤） |
| 5 | `verify` 校验未通过，artifact checksum 不一致 |
| 6 | 批处理整体完成但存在失败条目 |
| 7 | 目标 Job 或 batch 正被另一个 XVT 进程独占执行 |
| 10 | 命令按设计停在 `awaiting_input`（仅 `run` / `continue` / `apply --continue` / `batch` / `batch-continue` 显式加 `--fail-on-waiting` 时返回；不代表出错） |
| 130 | 被用户中断（SIGINT / Ctrl-C） |
| 143 | 被 SIGTERM 终止，中断状态已持久化 |

默认行为不变：`run` / `continue` / `apply --continue` / `batch` / `batch-continue` 停在 `awaiting_input` 时仍返回 0，现有脚本与 Agent 流程无需改动——每一次 Agent 模式的 `xvt run` 都会停在 `awaiting_input`，把它默认判成失败会在流程第一步就中断设计好的协作路径。需要脚本区分「完成」与「等待回填」时加 `--fail-on-waiting`：等待态返回退出码 10（`AWAITING_INPUT`），失败仍返回各自的失败码（批处理有失败条目时是 6，**优先于 10**）。10 不代表出错：不发 `cli_failed`，Job 状态、batch 状态、事件流与 stdout 文本都与不加旗标时完全一致，旗标唯一改变的是进程退出码。`--events-jsonl` 与 `--fail-on-waiting` 正交，可同时使用；JSONL 消费端也可以继续按「没有 `cli_completed`」或 `batch_finished.status` 判断，无需改用退出码。

旗标刻意只加在这 5 个导航级命令上：`prepare-translation` / `retranslate-cues` / `prepare-source-review` 的「等待」就是它们的交付物本身（生成批次文件让 Agent 去填），返回非零毫无意义；`translate` / `polish-translation` / 各条显式 `apply-*` 是原子步骤，调用方本来就在逐步驱动。`xvt apply --continue` 在列，是因为它就是 Agent 循环的主推进命令：回填一次、继续跑到下一个等待态，无人值守流水线正需要区分「跑完了」和「停在下一个等待」。不加 `--continue` 时它退化成一次纯回填，旗标没有作用。这是取舍，不是遗漏。仓库自带的 Skill 不使用该旗标，沿用默认的退出码 0。

## 开发

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
```

更多设计说明见 [架构说明](docs/ARCHITECTURE.md)，恢复与回填语义见 [恢复与回填契约](docs/RECOVERY.md)，已完成和待完成工作见 [路线图](ROADMAP.md)，协作约定见 [贡献指南](CONTRIBUTING.md)。

## License

[MIT](LICENSE)
