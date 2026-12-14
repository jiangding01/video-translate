# media.json 丢失后的译文侧方案：能补就补，补不回就在推进之前说清楚

状态：已实施（2026-12-13）。第三稿经两轮对抗审查后获用户批准，「需要你决定的事」三条全部按推荐执行；实施偏差、代码审查结论与残留见文末「实施记录」。契约以 [恢复与回填契约](RECOVERY.md#渲染腿的-media_info-补回与第五道拒绝) 为准。

本方案处理 HANDOFF 待办第 1 条 P1，来源是 [转写腿导航方案](STATUS_TRANSCRIPTION_LEG_PLAN.md) 的残留。调研于 2026-12-13 完成，场景都在本地真实 CLI 上复现过：provider 环境变量清空，代理指向不可达地址。

## 问题与目标

`media.json`（`media_info`）丢了之后，凡是要走译文 QA 的步骤，都会在 `translation_source_media` 里失败（`common.py:76-78`）。上一轮只在转写腿上补回了 `media_info`，这里是剩下的另一半。

| 场景（调研编号） | `status` 怎么说 | 照做的结果 | 之后 |
| --- | --- | --- | --- |
| A 导入译文后完成，删掉 `media.json` 和 `bilingual.ass` | retryable，推荐 `continue` | 退出码 2 | SUBTITLE_QA 被记成 FAILED，`status` 改报「字幕 QA 未通过」，`continue` 退出码 4；**把 `media.json` 放回去也恢复不了** |
| A3 删 `media.json` 和 `qa-translated.json` | 推荐 `continue` | 退出码 2 | 又推荐 `continue`，死循环 |
| A5 完成态只删 `media.json` | complete，推荐 `verify` | `verify` 退出码 5，`continue` 什么都不做 | 原子命令随后失败 |
| B Agent 翻译等待中删 `media.json` | awaiting，前置命令是 `apply` | `apply` 退出码 2，失败前已写 `translated-cues.json` | — |
| C2 烧录 Job 删 `media.json` 和 `bilingual.ass` | 推荐 `continue` | 退出码 2 | manual_fix |
| E1 / E2 语义校对 | 推荐 `continue` 或 `apply … --continue` | 退出码 2 | 稳定死循环 |
| C 烧录 Job 只差重烧；D 带 `--burn-media`；F 纯字幕 Job | — | 正常 | — |

**目标**：

1. 能核验源文件的 Job，由 `continue` 自动补回 `media.json`。补回与上一轮转写腿用的是同一份实现。
2. 补不回、而推进又需要它时，`continue` 在推进之前拒绝；`status` 给出同一句原因，不再推荐必然失败的命令。
3. 这类失败不再被记成「字幕 QA 未通过」。

**非目标**：

- CLI 门层面的拦截：API 模式先付费、`apply-translation` 先写盘，见「不做的事」；
- 已经卡住的存量 Job，只写手工出口；
- P2、远程 Job 自愈。

## 方案

### 1. 下移补回能力，新增一个唯一判定

挪到 `pipeline/common.py`，与上一轮的谓词放在一起：

- **`media_info_restore_blocker(job) -> str | None`**：从 `transcription_repair_blocker` 的第 2 步原样抽出，第 2 步改为调用它。判定表与文案逐字不变。
- **`restore_media_info(job, event_sink) -> Path`**：从 `resume.py:218-249` 原样搬来，`resume.py` 改为调用它。

  `tests/test_transcription_leg_navigation.py` 里三处 patch `xvt.pipeline.transcription.resume.probe_media` 的地方（:305、:325、:355），改为 patch `xvt.pipeline.common.probe_media`。每处都用变异确认它仍会变红（修第一轮 M5）。下移不新增包内依赖边（调研已核实）。
- **`media_info_needed(job, config) -> bool`**：纯字幕 Job、或已设 `config.burn_media` 时为 False（这时 `translation_source_media` 走探测分支），其余为 True。
- **`media_info_render_blocker(job, config) -> str | None`**：唯一判定，`continue` 的第五道与 `status` 共用（修第一轮 L5）。以下条件**全部**成立才命中，返回原因文案：
  1. 有 workflow 配置；
  2. `source_cues` 有效，且 `transcription_leg_needs_repair(job)` 为假（修第一轮 B1）。转写腿要修的 Job 交给第四道与 `resume_job`；远程 Job 下载中断时 cues 无效，原来那条重新获取的路径不受影响；
  3. `media_info` 失效，且 `media_info_needed` 为真；
  4. 「补不回」：`media_info_restore_blocker` 返回原因，返回它的文案；
  5. 推进计划里有 `burn` 以外的步骤，包括 `await_*`（见第 2 节与「需要你决定的事」第 1 条）。

  「可补回」的判定另行写成 `media_info_restorable(job, source_check=None) -> bool`，以下条件**全部**成立才为真：
  - `source_cues` 有效（修第二轮 M-3：这是 `resume_job` 走 cues 有效分支补回的前提，第 4 节推荐 `resume` 也依赖它）；
  - `media_info` 失效；
  - `media_info_needed` 为真；
  - `media_info_restore_blocker` 为 None；
  - 源身份判定没有命中（修第一轮 H2：源已被换时不补回，交给源身份那套判定）。

  廉价条件排在前面。源身份判定可以由调用方传入已算好的结果，否则现算（修第二轮 L-3：`continue` 传入入口那次的结果，避免多整读一遍源文件）。

### 2. `continue`：补回放在转写腿之后、推进之前；补不回时第五道拒绝

**第五道**：`continue_entry_check` 在第四道之后加一道，`media_info_render_blocker` 命中即抛 `UserInputError`，在任何写盘之前。计划的计算放进入口已有的 `readonly_checksum_scope`（修第一轮 L5）。`continue --acknowledge-*` 的写前预判同样覆盖这一道。

条件 5 包括 `await_*` 步骤。等待态的 `continue` 原来只是「继续等」、退出码 0，但这类等待等不出结果：回填（`apply`）必然在 `translation_source_media` 失败。所以改为拒绝（修第一轮 M2，列为「需要你决定的事」第 1 条）。计划只剩 `burn` 时不拒绝，烧录腿直接探测媒体。

**补回**：放在 `continue_workflow` 里转写腿修复那一段**之后**、`_advance_workflow` **之前**（修第一轮 H1）。这时转写腿已经处理完：要修的话 `resume_job` 已经补回过，cues 失效的分支照旧报原错。

做法分三步：
1. 先 `job = load_job(path)` 重新读入（修第二轮 M-1：`resume_job` 自己 load 并保存过，`continue_workflow` 手里的对象可能已经过期；用过期对象 `add_artifact` → `save_job`，会冲掉 `resume_job` 刚写的源 QA 等待记录，越过 QA 闸门）；
2. 判断 `media_info_restorable(job, source_check)`，传入入口那次源身份判定的结果；
3. 为真就调用 `restore_media_info`。

- 完成态 Job（A5）也会补回：`continue` 从「什么都不做」变为「补回后返回 complete」（「需要你决定的事」第 2 条）。
- 补回与 `rebind_local_source_identity` 一样属于**自愈**，不是推进。「拒绝时 Job 一个字节都不改」约束的是入口那五道；补回之后 `_advance_workflow` 内部仍可能停在等待或失败，这是既有行为（修第一轮 L3）。

### 3. 渲染腿：上下文在 `try` 之外先取

`translation._qa_and_render_translation`（`translation.py:884-928`）改为在 `try` **之外**先调用 `translation_qa_context(job)`，然后才进入 `try`、`set_stage(SUBTITLE_QA, RUNNING)`。取不到上下文时直接抛出，不改 stage（修第一轮 M7：放在 `try` 里面的话，`except` 照样会把 stage 记成 FAILED）。

审查已在副本里实测：只改这一处，协议快照和全量测试都没有变化。

已经核实、**不用改**的地方（修第一轮 M7）：

- `semantic._ensure_candidate_qa` 的三个调用点（640、810、1094）取上下文都在任何 `set_stage` 之前，773 在同一次调用里走不到；
- `revision` 不改 stage。

### 4. `translation_source_media` 的报错给出可执行的出口

`media_info` 失效时，抛 `UserInputError`：

- 可补回（`media_info_restorable`）：「media.json 已失效；先运行 xvt resume JOB 补回（它会补回 media.json 并按现有 source cues 重写源字幕产物，不推进翻译与烧录），再运行 xvt status JOB 查看下一步。」
  - 文案**不说「重试本命令」**（修第二轮 H-1）。没有 CLI 门时，`apply`、`apply-translation` 失败前已写入 translated-cues，并把 TRANSLATE 置为 SUCCEEDED；审查实测，按「重试」再跑 `apply` 会报 `job is not awaiting Agent input`，而跑 `continue` 能完成。所以出口一律回到 `status` 导航。
  - 统一推荐 `resume`，不推荐 `continue`：`continue` 会推进整个工作流，可能付费翻译或重烧（修第一轮 M4）。
  - 不写「只补回」：在语义校对等待态下，`resume` 还会把 SUBTITLE_QA / RENDER 从 pending 改为 succeeded，审查实测无害（修第二轮 L-1）。
  - `resume` 的副作用审查已实测七种状态：落盘的只有 `media.json` 与 `job.json`；源 cue、源 SRT、源 QA 重写后字节相同；artifact checksum 全不变，下游没有被失效，之后都能推到 complete。
  - 可补回的定义包含「cues 有效」，所以 `resume_job` 一定走 cues 有效的分支并补回，workflow Job 与原子 Job 都适用。
- 补不回：`media_info_restore_blocker` 的文案。
- 其余情况（例如 cues 失效）：保留原句「translation QA requires checksum-valid media metadata」。

`set_max_resolution` 的 `except ValueError`（`workflow.py:996`）改为同时捕获 `UserInputError`，保留原来的前缀（修第一轮 L1）。报错的异常类型和 `error_category` 会变，退出码不变，写进协议面。

这里**不就地补回**：否则 `apply --check` 会无锁写盘，`set-max-resolution` 的 no-op 也会写盘（调研已核实）。

### 5. `status`：一层新的外层包装

组合顺序：

```
base → 转写腿包装 → media_info 包装（新）→ 本地源身份包装
```

`_with_media_info_check(job, base)` 对 category 为 `retryable`、`awaiting_input`、`complete` 的 base 按下面的规则 1–3 改写（修第一轮 M1）。

`manual_fix` 的 base 已经给了专门的诊断与出口，**不改判**，但要处理（修第二轮 M-2）：

- 补不回时：原因后面追加 blocker 文案，并从 primary、前置、备选里滤掉会读 `media_info` 的命令。primary 被滤掉就置空。不读的出口（例如 `drop-imported-translation`）保留。
- 可补回时：在前置首位插入 `xvt resume JOB`。

涉及 `_repair_polish_draft_manual_fix`（`recovery.py:1376-1440`）与「导入套不回」（`recovery.py:1729-1790`）。这两处的 primary 都是 `import-translation`，`repair_polish_draft` 还会命中第五道；处理之后 `status` 与 `continue` 的说法一致。

「会读 `media_info` 的命令」按命令动词判定，与上一轮的 `_command_enters_transcription_repair` 共用同一个按动词取命令名的 helper。**不读**的是：`relink-burned-output`、`relink-source-media`、`drop-imported-translation`、`drop-source-revisions`、`rebuild-source`、`verify`、`burn`、`preview`、`build-translation-context`、`prepare-source-review`、`apply-source-review-fixes`（修第一轮 L2）、`resume`；其余都算会读。

规则：

1. **workflow Job，`media_info_render_blocker` 命中**：
   - base 是 `retryable` 或 `awaiting_input`：改判 `manual_fix`，原因用 blocker 文案，不给命令。这与 `continue` 第五道同口径。
   - base 是 `complete`：不会命中，因为条件 5 要求计划非空。
2. **补不回，但 blocker 没命中**：例如完成态 Job，或原子 Job。
   - complete：保持 complete，原因加注「media.json 已失效且无法补回；译文侧原子命令将不可用」。
   - 原子 Job（没有 workflow 配置）的 `retryable` / `awaiting_input` base，如果 primary 会读 `media_info`：改判 `manual_fix`，原因为 `media_info_restore_blocker` 的文案（修第一轮 M3）。
3. **可补回**（`media_info_restorable`）：
   - primary、前置、备选三处里，只要有 `continue` 以外会读 `media_info` 的命令，就在前置命令首位插入 `xvt resume JOB`，原因加注「media.json 已失效，先运行 resume 补回」（修第一轮 H3）。只有 `continue` 时不插：`continue` 自己会补回，A 场景仍是一条命令（修第二轮 L-2）。
   - complete：primary 由 `verify` 换为 `xvt resume JOB`，原因加注（修第一轮 L4：`verify` 在 `media_info` 失效时退出码 5）。category 保持 complete，批处理照旧复用。

改判沿用 `_manual_fix_without_commands`。三层包装都写在 `readonly_checksum_scope` 之内。

**批处理**：

- 只丢 `media.json` 的已完成条目：照旧 completed degraded，原因带注。
- A 类条目，可补回：`batch-continue` 跑 `continue`，补回后完成。
- A 类条目，补不回：被第五道拒绝，条目标 failed，`recovery_plan` 为 manual_fix。
- 等待态条目，补不回：从原来的 awaiting 改判为 manual_fix，标 failed；`--fail-on-waiting` 的退出码从 10 变为 6（「需要你决定的事」第 1 条）。

## 不做的事

- **CLI 门层面的拦截**，作为可选的后续 PR 登记进 HANDOFF。它的价值在于 API 模式的 `translate` / `retranslate-cues` 不先付费，`apply-translation`、`apply-cue-retranslation`、`apply_agent_semantic_review`（1042-1083 先写 checkpoint）不先部分写盘。代价是约 18 条 `test_cli` 夹具要改，而且门的文案会抢在命令自身的拒绝之前（审查实测）。本方案之后这些命令仍会失败，但不再留下「字幕 QA 未通过」的死局，报错也给出可执行的出口。
- **已经卡住的存量 Job**：第 3 节只防止新的误记。手工出口审查已实测：放回或补回 `media.json` 后，删掉 `qa-translated.json` 再 `continue`。写进 RECOVERY 的已知残留。
- **`revision._source_qa_context` 静默降级**（`revision.py:239-253`）：`media_info` 失效时不查时长越界，登记为残留。
- **P2、远程 Job 自愈**：沿用既有残留。

## 需要你决定的事

1. **等待态 Job 在 `media.json` 补不回时，`continue` 由「继续等」（退出码 0）改为拒绝（退出码 2），`status` 由 awaiting 改为 manual_fix。** 批处理里的等待条目随之变成 failed，`--fail-on-waiting` 退出码从 10 变成 6。
   - 审查逐个核对过每种 `await_*` 的回填路径：要么本身读 `media_info`，要么下一步必读，所以不算误拒。
   - 也包括叠加在完成态 Job 上的 `await_cue_retranslation`（局部重译等待）：这类 Job 会从「完成 + 等待重译回填」变为 manual_fix（第二轮 L-4）。
   - 推荐：接受。这类等待等不出结果，回填必然失败，如实报告比让用户白填一次更好。
2. **`continue` 对完成态 Job 也会补回 `media.json`**，原来是什么都不做。推荐：接受。
3. **CLI 门不在本方案内**，登记为可选后续。推荐：接受，范围更小、风险更低。

## 最脆弱的假设

**补回时身份 path 上的文件就是登记时那个。** 「可补回」要求 `media_info_restore_blocker` 为 None，且 `local_source_media_check` 没有命中；`continue` 入口还刚做过源身份判定与重新绑定。口径与上一轮已批的相同。

**第二个假设：只剩 `burn` 时不需要 `media_info`。** 调研 C 已实测，审查也核实了 `burnin` 全程直接探测媒体。

## 改动面

- **源码 6 个**：
  - `pipeline/common.py`：下移的两个函数、三个新判定、`translation_source_media` 的报错；
  - `pipeline/transcription/resume.py`：改为调用下移后的函数；
  - `pipeline/translation.py`：上下文移到 `try` 之外；
  - `workflow.py`：第五道、补回、`set_max_resolution` 的捕获；
  - `recovery.py`：新包装与动词 helper；
  - `pipeline/__init__.py`：按需 re-export。
- **测试 5–6 个**：新文件；`test_transcription_leg_navigation.py`（patch 目标迁移）；以及 `test_recovery.py`、`test_workflow.py`、`test_batch.py`、`test_cli.py` 中受影响的合成夹具。去掉 CLI 门后，审查估计合计约 31 条（`status` 侧约 27 条，第五道打红 4 条 `test_workflow`：合成 Job 有 cues 却没有 `media_info`），都补登 `media_info`，每处写明理由。

**协议面**：

- 无新事件类型；补回时多一条 `artifact_created(media_info)`。
- `translation_source_media` 的报错由 `ValueError` 改为 `UserInputError`，`error_category` 随之变化，退出码不变；文案变化。
- 用户可见的变化：
  - `continue` 补回，包括完成态 Job；
  - 补不回时 `continue` 第五道拒绝，包括等待态；
  - `status` 改判、加前置 `resume`、加注；
  - 原子命令的报错给出 `resume` 出口。

## 测试

标「红」的用例在旧代码上应当失败。夹具复用 `_LegFixtures`、`_semantic_wait_job`、`test_local_source_identity` 的工具与 `make_lavfi_media`；provider 一被调用即失败。

1. **下移**：
   - `transcription_repair_blocker` 的既有测试全部保持绿；
   - 三处迁移后的 patch，各做一次变异确认会变红；
   - `media_info_needed`、`media_info_restorable` 覆盖各分支，包括「源已换 → 不可补回」（H2）。
2. **`continue` 补回**：
   - A、A3、C2、E1、E2：都能完成（红）；
   - A5：补回后 complete，`media.json` 字节相同（红）；
   - 源只 touch 过：先重新绑定再补回；
   - 完成态换源再删 `media.json`：退出码 0，不补回，不报「被修改」（H2）；
   - cues 失效的本地 Job：照旧报原错，不重跑 ASR（H1）；
   - 转写腿修复后再补回：补回前已重新 load，`resume_job` 写的源 QA 等待记录不被冲掉。用「补回出来的 media.json 与登记内容不同」构造 checksum 漂移，打桩 `probe_media` 返回多一个字段，钉住第二轮 M-1。
3. **第五道**：
   - 旧 Job、身份 path 不在、远程：退出码 2，零写盘，文案与 `status` 相同（红）；
   - 等待态补不回：退出码 2（红）；
   - 只剩 `burn`：不拒绝；
   - 远程 Job 下载中断（cues 无效）：仍走 `resume_remote_transcription`，不被拒（B1，用审查的 `t_remote.py` 场景）；
   - `--acknowledge-*` 在写确认记录之前被拒。
4. **渲染腿**：
   - 上下文取不到时 SUBTITLE_QA 不记 FAILED（红）；
   - 上下文移回 `try` 之内的变异会红；
   - 放回 `media.json` 后 `continue` 能完成。
5. **`translation_source_media` 报错**：
   - 可补回时文案点名 `resume` 与 `status`，补不回时用 blocker 文案；
   - 照报错跑 `resume`、再照 `status` 走，能到 complete（红）。B 态 `apply` 失败后按此走通（第二轮 H-1）；
   - 零写盘的命令（`apply --check`、`set-max-resolution`）在 `resume` 之后重试即成功；
   - `set-max-resolution` 的报错保留前缀。
6. **`status`**：
   - workflow Job 补不回、base 为 retryable 或 awaiting：manual_fix（红）；
   - base 是 manual_fix（导入套不回、润色草稿修复）：类别不变；补不回时原因追加 blocker，滤掉 `import-translation`，保留 `drop-imported-translation`；可补回时前置首位是 `resume`（第二轮 M-2）；
   - B 态可补回：前置首位是 `resume`，`apply` 在其后（H3，红）；
   - 完成态可补回：primary 为 `resume`，category 仍为 complete；
   - 完成态补不回：加注；
   - 原子 Job 补不回、primary 会读：manual_fix（M3）；
   - 只剩 `burn`：不改判；
   - 远程下载中断：不改判（B1）。
7. **批处理**：四种条目分别验证。
8. **不该红时不红**：上一轮与 PR1、PR2 的守卫用例；受影响的合成夹具逐条说明。

**变异验证**（每一种至少让一条测试变红）：

- `continue` 不补回；
- 补回前不重新 load（第二轮 M-3：定义里加了「cues 有效」之后，「补回挪到转写腿之前」与原实现等价，换成这一条）；
- 补回不看源身份；
- 第五道去掉 B1 前提；
- 第五道去掉 `await_*`；
- 第五道不看「只剩 burn」；
- 第五道去掉；
- 渲染腿上下文移回 `try` 内；
- `status` 新包装去掉；
- 新包装改判 manual_fix base 的类别；
- manual_fix base 补不回时不滤命令；
- 前置里只有 `continue` 时也插 `resume`；
- 可补回时只看 primary；
- 完成态可补回时不换掉 `verify`；
- `media_info_needed` 忽略 `burn_media`；
- `translation_source_media` 可补回时不点名 `resume`；
- patch 目标未迁移（三处）。

## 验证命令

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

另外在 scratchpad 用真实 CLI 复跑调研矩阵的 A、A3、A5、B、C、C2、D、E1、E2、F、G、H、远程下载中断，以及原子命令列表。

## 文档（代码审查通过后更新）

- `docs/RECOVERY.md`：
  - 补回一节扩为转写腿与渲染腿共用；
  - `continue` 入口五道拒绝；
  - `status` 新包装；
  - 渲染腿的时序；
  - 存量 Job 的手工出口（审查 S1）；
  - 已知残留，含 CLI 门的可选后续。
- `AGENTS.md`：代码结构表 `common` 的唯一实现与判定、`workflow.py` 五道、`recovery.py` 三层包装；CLI 语义各条。
- `docs/ARCHITECTURE.md`、`docs/EVENTS.md`（若涉及）、`README.md`、`skills/video-translate/SKILL.md`、`CHANGELOG.md`、`HANDOFF.md`（P1 移除，CLI 门作为可选后续登记）。

## 第一轮对抗审查修订记录

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| B1 | 远程下载中断时第五道误拒，`status` 与门同病 | 判定要求 cues 有效且转写腿不需要修 |
| H1 | `continue` 入口补回不限 cues 有效，重开上一轮否决的 H2 | 补回挪到转写腿之后，并以 blocker 的 cues 前提兜底 |
| H2 | 补回不看换源，完成态换源后报错 | 「可补回」要求 `local_source_media_check` 没有命中 |
| H3 | 可补回时只看 primary，B 态推荐必败的 `apply` | 三处命令里有会读的，就在前置首位插入 `resume` |
| M1 | 新包装改写 manual_fix base，丢失原诊断 | 只改写 retryable、awaiting、complete |
| M2 | 等待态 `continue` 由 0 变 2，影响批处理与 `--fail-on-waiting` | 如实写明，列入「需要你决定的事」第 1 条 |
| M3 | 原子 Job 补不回时仍推荐会失败的命令 | primary 会读时改判 manual_fix |
| M4 | 「先运行 continue」会推进整个工作流 | 统一推荐 `resume` 补回 |
| M5 | patch 目标迁移，三条测试会变红或静默失效 | 迁移到 `xvt.pipeline.common.probe_media`，逐条变异确认 |
| M6 | 改动面低估，门打红 22 条测试 | 采纳 S2，门移出本方案 |
| M7 | semantic / revision 没有现场核；上下文必须放在 `try` 之外 | 写明两处零改动；上下文移到 `try` 外，并加入变异 |
| L1 | `set_max_resolution` 的 `except ValueError` 接不住新异常 | 同时捕获 `UserInputError` |
| L2 | `resegment` 直读 media_info；`apply-source-review-fixes` 不读 | 后者列为不读的命令；`resegment` 由报错文案覆盖 |
| L3 | 补回写盘之后仍可能被拒 | 写明补回属于自愈 |
| L4 | 完成态可补回时 primary `verify` 会退出码 5 | primary 换为 `resume` |
| L5 | 第五道与 `status` 各写一遍 | 共用 `media_info_render_blocker`，计划放进只读作用域 |
| S1 | 存量 Job 有手工出口 | 写进已知残留 |
| S2 | 更小的方案 | 采纳：门移出本方案，登记为可选后续 |

## 第二轮对抗审查修订记录

结论：无阻断；一条高、三条中写进方案后即可进入开发，不必再整轮审查。审查逐个核对了每种 `await_*`、`resume` 在七种状态下的副作用、与既有三层包装的叠加，以及第一轮各项。

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| H-1 | 「补回后重试本命令」会让用户重试必败命令（`apply` 已先写盘） | 文案改为「resume 补回 → status 看下一步」；测试改为照 status 走到 complete |
| M-1 | 补回点手里的 `job` 可能已被 `resume_job` 写过而过期，补回会冲掉源 QA 等待记录 | 转写腿之后先重新 `load_job`；补 checksum 漂移测试 |
| M-2 | manual_fix base 原样保留时，补不回仍推荐必败的 `import-translation` | 不改判类别，但追加 blocker、滤掉会读的命令；可补回时前置插 `resume` |
| M-3 | `media_info_restorable` 缺「cues 有效」，与第 4 节矛盾 | 加入定义；对应变异换成「补回前不重新 load」 |
| L-1 | `resume` 在语义校对等待态会改两个 stage | 文案不写「只补回」 |
| L-2 | 前置只有 `continue` 时多插一条 `resume` | 只在有 `continue` 以外会读的命令时插入 |
| L-3 | 补回点的源身份判定不共享入口记忆化 | `media_info_restorable` 接受传入的判定结果，廉价条件在前 |
| L-4 | 叠加在完成态上的 `await_cue_retranslation` 也会改判 | 写进「需要你决定的事」第 1 条 |
| L-5 | 第五道打红 4 条 `test_workflow` | 计入改动面，合成夹具补登 `media_info` |

## 实施记录

2026-12-13 实施，分支 `fix/media-info-render-leg`。改动面与方案一致：源码 7 个（方案列 6 个，另补了 `pipeline/resegment.py`，见偏差 5；`cli.py` 只改预判处注释），测试为新文件 `tests/test_media_info_render_leg.py` 加 `test_transcription_leg_navigation.py`、`test_recovery.py`、`test_workflow.py`、`test_batch.py` 的调整。`test_cli.py` 没有受影响的用例。

### 与方案的偏差

1. **`media_info_render_blocker` 放在 `workflow.py`**，不在 `pipeline/common.py`：它依赖 `plan_advance_steps` 与 `transcription_leg_needs_repair`，pipeline 包不反向依赖 workflow（与 `workflow_has_pending_work` 同理）。
2. **manual_fix base 可补回时，也只在有 `continue` 以外会读 `media_info` 的命令时才插入 `resume`**，与规则 3 同一条件。审查核实：能走到这条分支的 manual_fix base 都带会读的命令，与无条件插入等价，而且更不吵。
3. **可补回分支只改写四类 base**（complete / retryable / awaiting_input / manual_fix），其余类别原样返回。
4. **第二轮 M-1 的测试用「登记内容与实际探测不同」造 checksum 漂移**：没有漂移时「补回前不重新 load」的变异与原实现等价，测不出来。
5. **新包装在 E16 命中时原样返回**（`continue` 先报 E16），与转写腿包装同口径。
6. **`resegment-translation` 改用统一文案**：方案原列为「由文案覆盖」，代码审查 L6 指出它直读 `media_info`、命令自身报错没有出口，于是补改 `resegment.py`：`source_cues` 与 `translated_cues` 有效、只有 `media_info` 失效时抛 `media_info_unavailable_message` 的 `UserInputError`，其余缺失保留原句。文案因此抽成公有的 `media_info_unavailable_message`，由 `translation_source_media` 与 `resegment` 共用。

### 代码审查

`/check` 无高、中。低优六条全部处理：

- **L1** E16 与新逻辑的交互没有钉住（变异 X1、X2 存活）：补 `test_e16_base_is_kept_and_continue_reports_e16_first`。
- **L2** 新包装的 `media_info_needed` 门没有钉住（变异 X3 存活）：补 `test_burn_media_legacy_job_is_not_rewritten`（带 `--burn-media` 的旧 Job，complete 不加注、retryable 不改判）。
- **L3** `cli.py` 预判处注释仍写四道：改为五道，并写明第五道读推进计划时预判为什么仍等价。
- **L4** 两条「不补回」测试只打桩 `common.probe_media`：改为同时打桩 `common` 与 `transcription.resume` 两处探测。
- **L5** 上下文移出 `try` 的影响面比 `media_info` 更宽：写进恢复契约「渲染腿的时序」（上下文失败一律不记 stage）。
- **L6** `resegment` 直读 `media_info` 报旧文案：见偏差 6。

审查建议 S1（对象身份钉子名单）同步进 AGENTS；S2、S3 是风格问题，未改。审查记的三条 pre-existing 写进恢复契约的已知残留。

### 变异验证

方案列出的 16 个源码变异逐一实测，全部被杀。三处 patch 目标迁移各做一次变异，在新目标下都会变红；对照组换回旧目标时，`:305` 那条在正确代码上就红（旧目标已不再被调用），`:325` 那条的变异静默通过，说明迁移是必要的。审查补充的 X1、X2、X3 在补测之后变红，另加的「`resegment` 回到旧文案」「可补回分支改写四类以外的 base」也都被杀。

### 测试

新增 `tests/test_media_info_render_leg.py`。既有用例的调整都只补「真实 Job 必有」的东西，每处写明理由：`test_recovery.py` 10 处、`test_batch.py` 1 处合成夹具补登 `media_info`；`test_workflow.py` 4 条补登 `media_info`（第五道会拒绝有 cues 而没有 `media_info` 的合成 Job，其中一条是把 `valid_artifact_path` 的打桩扩到 `media_info`）；`test_transcription_leg_navigation.py` 三处 patch 目标由 `transcription.resume.probe_media` 迁到 `pipeline.common.probe_media`。协议快照零 diff。全量 1594 passed、739 subtests；ruff lint 与 formatter 通过。

### 残留

- **CLI 门层面的拦截（可选后续）**：API 模式的 `translate` / `retranslate-cues` 先付费再失败；`apply-translation`、`import-translation`、`apply-cue-retranslation`、`apply-semantic-review` 补不回时先写盘再失败；原子 `acknowledge-translation-review` 先写确认记录。报错已给出 `resume` → `status` 的出口。
- **已被误记 SUBTITLE_QA FAILED 的存量 Job**：实测 `continue` 能核验时会先补回 `media.json`，但仍以退出码 4 失败，`status` 仍报「字幕 QA 未通过」。手工出口是删掉 `artifacts/qa-translated.json` 后再 `continue`（补不回的要先放回原 `media.json`）。本实现之后新产生的失败不再误记，放回 `media.json` 后 `continue` 直接完成（`test_putting_media_info_back_lets_continue_complete`）。
- `revision._source_qa_context` 在 `media_info` 失效时静默降级，不查时长越界。
- `resegment-translation` 直读 `media_info` 的原始宽高，不认 `burn_media` 与 `max_resolution`（既有）。
- 带 `--burn-media` 的完成态 Job 丢了 `media.json` 时，`status` 仍推荐 `verify`，`verify` 退出码 5（既有）。
- P2（E16 叠加等待态）与远程 Job 不自愈 `media_info`，沿用既有残留。P2 已于 2026-12-14 由 [E16 遗留小修方案](E16_STATUS_LEFTOVERS_PLAN.md) 处理。
