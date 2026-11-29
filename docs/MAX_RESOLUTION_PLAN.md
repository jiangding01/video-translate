# 烧录画质上限（E12）方案

处理 [2026-11-01 验收发现清单](REVIEW_FINDINGS_2026_11_01.md) 中的 E12：没有参数能限制画质。一段 4 分钟的视频按 2160p 下载并烧录，成品 463 MB；而「只要 1080p 成品」是常见需求。

本文是**第二版**。第一版的问题与改法见文末「方案对抗审查记录」。

ROADMAP 里写的「4K/8K 不设上限」出自 [YouTube 下载画质修复](YOUTUBE_DOWNLOAD_QUALITY_PLAN.md)，意思是「画质比较时总挑最高的那档」，用来修复带 Cookie 下载被卡在 360p 的问题。它不是有意拒绝上限，与本方案不冲突，但要同步改写措辞。

## 范围与分期

已核实：带 `--burn` 的远程 Job 在转写阶段（ACQUIRE）就下好了完整视频（`pipeline/transcription/remote.py:471-515`）。之后再设上限，下载侧不会被触发。所以**烧录时缩放是必需的**，只限制下载不够。

| PR | 内容 | 单独落地后可用的东西 |
| --- | --- | --- |
| **PR-a（本方案第一个 PR）** | `effective_dimensions`；`burn.py` 缩放；码率与媒体 QA 按输出画幅；原子 `burn` / `preview` 的 `--max-resolution` | 已有 Job 能用 `xvt burn JOB --max-resolution 1080 --output ...` 产出不超过上限的成品（限制见下） |
| **PR-b（本方案第二个 PR）** | `run` / `batch` 持久化上限；烧录指纹；渲染腿接入有效画幅；新命令 `xvt set-max-resolution` | 新 Job 端到端带上限；已有 Job 可以经 `set-max-resolution` 加 `continue` 走正规路径，review 有确认出口 |
| 第二期（另立方案） | 下载时按上限选格式（三处格式串加上无可用格式时的回退） | 省带宽与磁盘 |

PR-a 与 PR-b 叠放：PR-b 基于 PR-a 的分支切出，串行合并，符合修改流程第 3 条。

**PR-a 的已知限制**（写进 README 与 PR 描述）：

- 原子 burn 会在缩放后的画幅上重新做布局 QA。如果出现 review 级问题，它会以 `UserInputError` 拒绝（`burnin.py:121-127`），因为原子命令不提供确认入口。PR-a 本身在这里没有出口，要等 PR-b 的 `set-max-resolution` 配合 `continue --acknowledge-subtitle-review`。
- **译文 QA 曾是 `needs_review`、并且已经确认过的 Job，只要发生缩放就一定会被拒绝。** 确认记录会整块比对 `layout`（`review.py:110-111`），而 `layout` 里含 `video_width` / `video_height`（`qa.py:270-271`），所以测量内容即使完全相同，画幅一变也比对不上（审查第二轮应改 2）。
- 其余 Job：等比缩放时行宽比例不变，只有上限 ≤720 而源 >720 时，字号档位才会变（`render.py:135-140`），一般照常放行。
- **在端到端 Job 上走这条路，得到的是一份导出副本，Job 本身不会因此完成。** 原子 burn 会把 `burned_video` 的登记改指到 `--output`；之后 `status` 会显示还差 burn，`continue` 会按原目标重新烧出原画，并重新登记（审查第二轮建议）。

## 语义

**新参数 `--max-resolution N`**：成品视频的**短边**不超过 N 像素，保持宽高比，只缩小不放大。

- 按短边计算：「1080p」本来就按短边算，竖屏 1080×1920 也叫 1080p；下载画质比较也按短边（`download.py:332`、`:338`）。如果按高度算，竖屏视频会被缩成 608×1080。参数名因此不用 `--max-height`。
- 取值为**偶数**整数，范围 `144 ≤ N ≤ 4320`，奇数或超出范围都拒绝（退出码 2）。要求偶数，是为了让短边恰好等于 N，避免舍入突破上限（审查 S1）。
- 源视频短边 ≤ N 时不缩放。
- **只限制成品**：第一期下载仍然是原画，而且要先解码原画再缩放，CPU 开销随源画幅增加。README 写明这一点，并指向第二期。

## 有效画幅：唯一口径

新增纯函数 `render.effective_dimensions(width, height, max_resolution) -> tuple[int, int]`：

- `max_resolution` 为 None，或者短边 ≤ N 时，原样返回；
- 否则短边设为 N（N 为偶数），长边按比例换算，再**向最近的偶数取整**。长边不受上限约束，所以向最近偶数取整不会违反语义。

### 改为有效画幅的站点

| 站点 | PR |
| --- | --- |
| `burn.build_burn_command`（`burn.py:58-102`；`burn_subtitles` 内两处调用都要传参）：需要缩放时滤镜为 `scale=W:H,ass=...`，**`scale` 放在 `ass` 之前**；不缩放时滤镜串逐字节不变（`tests/test_burn.py:67`） | a |
| 原子烧录与预览的 `_check_render_layout`、`save_bilingual_ass` 和 `preview.ass` | a |
| `recommended_video_bitrate`（`burnin.py:437`、`:585`）：按有效画幅的高度计算 | a |
| 媒体 QA（`burnin.py:609-610` 烧录、`:452-453` 预览）：与有效画幅比对。**不缩放时保留原消息** "output dimensions differ from source video"；缩放时消息改为与期望画幅比较 | a |
| 渲染腿 `translation_qa_context`（`pipeline/common.py:56`）：决定 `bilingual.ass` 与 `qa-translated.json` 的画幅。语义候选 QA（`semantic.py:98`）、译文修订预检（`revision.py:1064`）、收尾（`translation.py:894`、`:956`）都经过它（审查已核实） | b |
| 工作流烧录腿的 `_check_render_layout`，以及 H1 复用判定 `_reusable_rendered_layout`（报告画幅比对、ASS 重渲） | b |

### 刻意保持源画幅的站点（审查 S3）

| 站点 | 理由 |
| --- | --- |
| 源 QA：`transcription/shared.py:341`、`local.py:248`、`:332`、`resume.py:162`、`source_selection.py:104` | 不做 libass 测量（`qa.py:267` 只在需要译文时测量），只按宽高比取显示单位上限（`textwidth.py:59-66`）。等比缩放不改变宽高比，结论不变。源 QA 描述的是源字幕，与成品画幅无关 |
| 重分段 `resegment.py:74`、`:100-103` | 同样只依赖宽高比；它直接读 `media.json`、不看 `burn_media`，这是既有的分叉，不在本方案范围内 |
| 源文修订预检 `_source_qa_context`（`revision.py:250`） | 同上，属于源字幕侧 |
| `media.json` 与 `media_info` artifact | 描述的是源媒体，不是成品 |

偶数舍入理论上可能让宽高比跨过 `textwidth` 的 1.2 / 1.6 阈值。但源字幕侧继续用源画幅，不受影响；译文侧统一用有效画幅，两条腿口径一致。

## PR-b：持久化、指纹与 `set-max-resolution`

### 持久化

- `run` / `batch` 新增 `--max-resolution`，要求带 `--burn`（`WorkflowOptions.validate`，`workflow.py:205-212`），写入 `WorkflowConfig.max_resolution`。同步改 `_KNOWN_FIELDS`、`to_dict`、`from_dict`（`workflow_config.py:27-182`）。
- `to_dict` 在值为 None 时省略该键，旧 Job 的 `job.json` 形状因此不变。
- `from_dict` 校验：值必须是 `int` 且**不是 `bool`**（`True` 是 `int` 的子类），必须是偶数，且在 144–4320 范围内；不合法时报错，不静默忽略。
- `batch`：`_workflow_config` 用 `asdict` 持久化（`batch.py:113`）。值为 None 时 **pop 掉该键**，否则旧版本代码回滚后执行 `WorkflowOptions(**batch["workflow"])`（`:385`）会因为多出的键直接 TypeError（审查建议）。
- `_atomic_render_settings` 从四项扩到五项，把上限也纳入「省略时沿用」。

### 烧录指纹：None 时省略

载荷（`workflow.py:320-326`，全仓唯一的构造点：快路径、v2 proof 回退（`:531`）、签发（`:639`）都经过它，两条 relink 命令不会另行构造，审查已核实）新增 `max_resolution` 键，**只在值不为 None 时加入**。这样：

- 旧 Job 与不设上限的 Job，指纹逐字节不变，不触发重烧，relink 照常可用；
- 设置或改变上限会让指纹变化，`continue` 按新目标重烧。

v2 proof 不新增字段。

### 新命令 `xvt set-max-resolution JOB N|none`（解决审查 B1）

这是修改**已持久化上限**的唯一入口（advanced），写法比照 `relink-source-media`：

- **成品画幅不变时不写入**（审查第二轮应改 1）：命令先按烧录源媒体的画幅（`burn_media` 或 `media_info` / `source_video`，与 `translation_qa_context` 同一个来源）分别算出改动前和改动后的 `effective_dimensions`。两者相同时，例如对 720p 的源设置 1080，或者 1080 改成 1440，就打印「成品画幅不变（W×H），未写入」，退出码 0。否则指纹会因为上限值变了而变化，触发一次白白的完整重烧。烧录指纹本身仍然只看上限值，不用在 `status` 的快路径里额外探测源画幅。
- 只写 `config.workflow.max_resolution` 一个字段：`N` 设置上限，`none` 清除上限。不重烧，不碰 artifact 登记，不改 stage，因此不发 artifact 事件；终端会打印新值，并提示「运行 `xvt continue` 按新目标重烧」。
- 只适用于带 `config.workflow` 且 `burn=True` 的 Job，其他情况以退出码 2 拒绝。取值校验与 `--max-resolution` 相同。
- 写入之后：烧录指纹变化，`plan_advance_steps` 排出 `burn`；工作流烧录腿因为报告画幅与有效画幅不一致，H1 复用不成立，于是重新测量，并以 `persist=True` 写回 `qa-translated.json` 与 `bilingual.ass`。出现 review 级问题时 Job 停在等待，**由 `continue --acknowledge-subtitle-review` 确认**，这正是原子命令缺的那个出口。
- 渲染腿的 `_translation_satisfied` 只校验 checksum，不会主动重渲；重渲由烧录腿完成。没有带 burn 目标的 Job 会被这个命令拒绝，所以不存在「改了上限却没有任何一腿重新渲染」的情况。

**为什么不让 `continue` 直接接受 `--max-resolution`**：`continue` 的语义是「完成用户最初请求的端到端目标」，现有的持久化烧录设置（字体、编码）一项都不能经它修改。如果让它同时承担「改目标」，这个语义就混了，以后每加一项设置都会被要求照办。用单一职责的命令把「改目标」和「按目标推进」分开，与 `relink-source-media` 同一种模式。

CLI 登记要求（审查第二轮建议）：
- 加进 `_COMMAND_DISPATCH` 和 `_JOB_MUTATING_COMMANDS`，这样它会取 Job 锁（`cli.py:3005`、`:3038`）；
- 位置参数 `N|none` 要在 `_ARG_HELP` 里有文案，否则 `test_every_argument_has_help_text` 会红；
- 用一个自定义 argparse type 同时接受偶数和 `none`；
- 按命令表守卫（`tests/test_cli_command_tables.py:141-157`）登记为「改写 Job」。

它与 `relink-source-media` 在 status 导航上不冲突：改了上限之后指纹变化，`relink-burned-output` 自然失去资格；源媒体搬家的情形下，status 先推荐 `relink-source-media`，之后 `continue` 重烧。

## 已知问题（不在本方案范围内）

- `recommended_video_bitrate` 按**高度**而不是短边选码率，竖屏视频的高度是长边，码率因此偏高。这是既有行为。改成按短边会改变现有竖屏 Job 的编码参数，所以不顺带改，登记为已知问题。
- 原子 burn 之后再跑 `continue` 仍会重烧一次（T2 的残留），与本方案无关。

## 最脆弱的假设

本方案假设**站点普查是完整的**：上面两张表覆盖了全部依赖画幅的调用点。漏掉 QA 或 ASS 的某个入口不会报错，只会悄悄让「QA 测量的画幅」与「实际烧录的画幅」不一致。缓解措施：

- 实现时用 `rg` 重新普查 `video_width`、`video_height`、`media_info.width`、`media_info.height`、`save_bilingual_ass(`、`check_subtitles(`、`recommended_video_bitrate(` 的全部调用点，与两张表逐行对账，多出的站点停下来汇报；
- 端到端测试（真实 FFmpeg 加真实测量）：源 3840×2160、上限 720，断言 `qa-translated.json` 的 `layout` 是 1280×720、成品是 1280×720、`bilingual.ass` 按 720 档字号、媒体 QA 通过。PR-a 测原子路径，PR-b 测工作流路径；
- 上限为 None 时零变化，由全量测试与协议快照兜底。

## 测试

**PR-a**
1. `effective_dimensions`：横屏、竖屏、短边恰好等于 N、低于 N 不放大、长边舍入到偶数、None 原样返回。
2. `build_burn_command`：缩放时输出 `scale=W:H,ass=...`；不缩放时与 `tests/test_burn.py:67` 逐字节一致。
3. 码率与媒体 QA：2160p 源、上限 1080 时，码率按 1080 选；媒体 QA 与期望画幅比对通过。负向控制：画幅不一致时仍然失败；不缩放时消息保持原文。
4. 原子 `burn` / `preview`：显式 `--max-resolution` 生效；省略时不缩放（PR-a 还没有持久化值）。
5. CLI：奇数、143、4322 都拒绝。PR-a 里 `preview` / `burn` 的 `--max-resolution` **只用基础文案、不带回退句**，也不计入 `ATOMIC_RENDER_SETTING_ARGS`，因为这时还没有持久化值可以回退，写了就是假话（审查第二轮应改 3）。
6. 端到端（原子路径）。

**PR-b**
1. 指纹兼容（红先）：没有 `max_resolution` 的 Job，新代码算出的指纹与旧载荷逐字节相同（用旧载荷写法直接算 sha256 对比）；设了上限后指纹变化。
2. `WorkflowConfig` 往返：`from_dict` 拒绝 bool、奇数、越界值；`to_dict` 在 None 时省略。
3. batch：值为 None 时不写这个键。旧格式的 batch 文件能加载。
4. help 守卫：`preview` / `burn` 的 `--max-resolution` 改为 `_help_with_job_fallback`，与 `_atomic_render_settings` 扩到五项在同一个 PR 里完成；`ATOMIC_RENDER_SETTING_ARGS` 计数从 8 改为 10，并做一次变异验证。
5. `set-max-resolution`：设置和清除都正确；成品画幅不变时不写入（720p 源设 1080 → no-op，`status` 不排出 `burn`）；非 burn Job、原子 Job 被拒绝；写入后 `status` 排出 `burn`；`continue` 重烧、重测，review 时停在等待，确认后完成。这条要照真实运行落盘（AGENTS 完成标准）。
6. 渲染腿：带上限的新 Job，`qa-translated.json` 的画幅等于有效画幅；源短边 ≤ 上限、或没有上限的 Job，报告与旧版逐字节相同。
7. 端到端（工作流路径）。
8. 协议快照与事件 golden 零 diff。

## 文档

- PR-a：README（原子 `burn` / `preview` 的 `--max-resolution`、短边语义、只限成品、review 时的限制）、AGENTS 的 CLI 语义、SKILL、CHANGELOG、HANDOFF。
- PR-b：README（`run` / `batch` 参数、`set-max-resolution` 加 `continue` 的推荐路径）、AGENTS（新命令加进 CLI 语义；烧录指纹的可选键）、RECOVERY（指纹 None 时省略；`set-max-resolution` 之后的重烧与确认路径）、SKILL、CHANGELOG、ROADMAP（改写「4K/8K 不设上限」，登记第二期）、HANDOFF、2026-11-01 发现清单 E12 的状态。

预估改动面：
- **PR-a**：源码 4 个（`render.py`、`burn.py`、`pipeline/burnin.py`、`cli.py`），测试约 4 个，文档约 5 份；
- **PR-b**：源码约 6 个（`workflow.py`、`workflow_config.py`、`pipeline/common.py`、`pipeline/burnin.py`、`batch.py`、`cli.py`），测试约 4 个，文档约 8 份。

两个 PR 都可能超过 10 个文件，超出的部分都是文档，源码均 ≤6 个且可独立验证，所以不再继续拆分。

## 验证

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
uv run --no-sync python .github/scripts/verify_layout_measurement.py
```

## 回滚

- **PR-a**：只新增可选参数，revert 即可。
- **PR-b**：
  - Job 侧写入的 `max_resolution` 在旧代码里会进入 `extras` 被静默忽略，成品回到原画，`continue` 不会报错；
  - `batch.json` 只在设了上限时才带这个键。旧代码加载**设过上限**的 batch 会 TypeError，而 `set-max-resolution` 只改 Job 的 `config.workflow`，改不到 `batch.json`，所以回滚前只能手工删掉 `batch.json` 里 `workflow.max_resolution` 这个键。这一点写进 CHANGELOG。

## 方案对抗审查记录

**第一轮**（2026-11-29，Opus，只读；用 ffmpeg 合成视频做了实测）：1 个阻断、3 个应改、若干建议，主会话复核后全部采纳，改出本版。

- **B1（阻断）**：第一版推荐已有 Job 用原子 `burn --max-resolution` 来降画质。可是原子 burn 在缩放后的画幅上重测时，出现 review 级问题就会直接拒绝，而唯一能给出确认的 `continue` 又读不到这个临时上限；已经确认过的 review，也会因为 `layout` 的画幅变了而失效。本版新增 `set-max-resolution` 命令，并把 PR-a 的限制写明。
- **S1**：「两边都取最近偶数」在 N 为奇数时会突破上限。本版要求 N 为偶数，只对长边舍入。
- **S2**：「不能拆分」的理由不成立，原子路径可以单独落地。本版拆成 PR-a 与 PR-b 叠放。
- **S3**：站点表漏了刻意保持源画幅的几处。本版补齐，并写明理由。
- **建议**：
  - batch 在值为 None 时 pop 掉该键；
  - `from_dict` 拒绝 bool；
  - 不缩放时保留原媒体 QA 消息；
  - 码率按高度选取是既有问题，登记为已知问题；
  - README 写明只限制成品、CPU 开销随源画幅增加；
  - 回滚的说法改准确。

**第二轮**（读码复核）：没有阻断问题，3 处应改和 2 条建议都已写进本文，审查者表示落实后即可进入批准。

- **应改 1**：源视频短边 ≤ N 时，`set-max-resolution` 会白白触发一次完整重烧。改为：改动前后成品画幅相同时不写入。
- **应改 2**：已确认过 `needs_review` 的 Job，在 PR-a 里只要发生缩放就一定会被拒绝，限制说明已改写。
- **应改 3**：PR-a 里还没有持久化值，不能带回退句；help 计数挪到 PR-b。
- **建议**：PR-a 在端到端 Job 上得到的是导出副本，Job 会回到待烧录状态；写明新命令在 CLI 里的登记要求。

确认成立的前提：
- `set-max-resolution` 之后，烧录腿以 `persist=True` 重测，会写回 `qa-translated.json` 并重渲 `bilingual.ass`；
- review 时停下等待，确认记录绑定新 layout；
- 工作流腿不传上限时，PR-a 对它零影响。

**审查实测确认的前提**：
- `scale=1280:720,ass=...` 用 libx264 与 `h264_videotoolbox` 都输出 1280×720，字幕正常渲染；
- 指纹载荷只有一个构造点；
- 不带上限的 Job 零变化；
- 走 `translation_qa_context` 的站点完整；
- 源 QA 一侧只依赖宽高比。

## PR-a 实施记录

- 两轮 `/check`：第一轮无阻断，提出两条低优问题，已处理；复审无问题。
- 低优 1：`persist_workflow_qa` 与 `max_resolution` 互斥，在入口 fail closed（工作流烧录腿不得带上限），已做变异验证；低优 2 写进 README 的 `burn` 一节（省略 `--output` 会覆写全尺寸成品，不写进共享 help）。
- 红先：新参数在旧代码上不存在，只能得到 `TypeError`，所以改用 12 个定点变异补证据，审查者另做 8 个，全部以 `AssertionError` 变红。
- e2e：3840×2160 的源加上限 720，成品 1280×720，字号按 720 档为 22。
- 全量测试数见 HANDOFF「当前快照」（1307 个测试、397 个子测试通过）。

## PR-b 实施记录

- `/check` 两轮：第一轮两条低优（no-op 提示如实说明、测试变量初始化），已修；复审时又补了「生效且值相同」的测试，并做了变异验证。
- 指纹兼容：审查者分别用 main 与分支代码实算，没设上限的 Job 指纹逐字节相同。
- 14 个变异中 12 个被杀，2 个是等价变异。
- e2e 实测：工作流路径下 `qa-translated.json` 与成品都是 1280×720。
- 已知问题：码率按高度选，竖屏视频因此偏高，是既有行为；下载侧上限属第二期。
- 全量测试数见 HANDOFF「当前快照」（1327 个测试、433 个子测试通过）。
