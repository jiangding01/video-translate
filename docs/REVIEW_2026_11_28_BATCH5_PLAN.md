# 2026-11-28 审查第 5 批：六项小修方案

本批处理 [2026-11-28 增量审查发现清单](REVIEW_FINDINGS_2026_11_28.md) 里可以直接动手的六项：N2、L1、L3、T3、T4、T5。下面四项需要用户先拍板，不在本批：N1、T2、T6、T7。O4、O5 暂缓，O6 不做。

本批只有一个分支、一个 PR。源码只改 `workflow.py`，其余全是测试和文档。

## N2：relink 拒绝时说出真正的原因

**现状（已核实）**：`relink_burned_output` 在 `workflow.py:702` 把所有 `_burn_proof_fingerprint_matches(..., require_source_media=True)` 不成立的情况都报成「fingerprint is stale」。远程 Job 的 `source_video` 内容被改写之后，真正的原因是 `_burn_source_media_checksum` 拿不到有效的源媒体 checksum（远程分支要求 `valid_artifact_path(job, "source_video")` 通过）。指纹本身并没有过期。

同一个函数在 `:692-699` 已经为「源媒体文件不在」单独开了一支，注释写明那样做是为了避免错误归因。N2 是那一支漏掉的同类情形。

**修法**：在 `:701` 前加一支，**只在「指纹本身匹配、只是源媒体无法核验」时触发**：`_burn_proof_fingerprint_matches(job, config, proof, require_source_media=False)` 为真，且 `_burn_source_media_checksum(job, config) is None`。此时以 `UserInputError` 报「源媒体内容无法核验（登记的 `source_video` 缺失或 checksum 已失效）」，并给出出口：`continue` 会重新获取源媒体并重烧，这与 M1 修复后 `status` 的推荐一致。拒绝的方向不变，只是把原因说对。

**源媒体只哈希一次**（复核建议）：把 `:701-702` 原有的那次 `_burn_proof_fingerprint_matches(..., require_source_media=True)` 拆成三步，不在它前面再叠一次判定：

1. `_burn_proof_fingerprint_matches(..., require_source_media=False)` 不成立时，报 `fingerprint is stale`；
2. 只调用一次 `_burn_source_media_checksum`，结果为 None 时报新文案；
3. 结果与 `proof["source_media_checksum"]` 不等时，照旧报 `fingerprint is stale`（源媒体内容变了，与原行为一致）。

这三步合起来，与原来那一次 `require_source_media=True` 的调用在判定上等价，只是把失败原因分开了，源媒体仍然只哈希一次。测试里用打桩计数断言：一次 relink 只调用一次 `file_checksum` 或 `valid_artifact_path("source_video")`。

指纹真的过期时，照旧报 `fingerprint is stale`。指纹比对本来就排在源媒体检查之前（`:538-540`），两者同时不成立时，先报更上游的原因。如果新分支只判「源媒体无法核验」而不先确认指纹匹配，就会抢掉这个报告（对抗审查应改 3）。

本地媒体文件不在的情况已经被 `:696` 拦下。文件在时，`_burn_source_media_checksum` 一定会计算并返回 checksum（`:328`）；文件不可读时直接抛异常，而不是返回 None。所以新分支只会在远程 Job 上触发。

**测试**：复用第 2 批的 `_remote_relinkable_job` 夹具。
- 改写 `source_video` 内容后调用 relink：断言报错信息含新文案，**不含** `fingerprint is stale`。
- 负向控制一：源媒体有效、指纹真的过期（例如译文 checksum 变了）时，仍然报 `fingerprint is stale`。
- 负向控制二：**指纹过期且源媒体同时失效**时，仍然报 `fingerprint is stale`。这条钉住判定顺序。

## L1：把 `relink-source-media` 之后的稳态成本写实

**现状（已核实）**：`_burn_fingerprint_satisfied` 的 docstring（`workflow.py:479-483`）说内容 checksum 回退「只在这条**本来就要报失效**的分支上多哈希一次源媒体」。但 `relink-source-media` 只改 `burn_media`，proof 的指纹仍然绑定旧路径的身份，快路径会永久失配。从此每次 `status` 都会走回退，整份哈希一次 GB 级的源媒体，而回退的结果是判**有效**。也就是说，这条分支在这个稳态下并不是「本来就要报失效」。审查实测：连跑 3 次 `status`，哈希了 3 次。

**修法（只改文档口径，不改行为）**：
- 改写这段 docstring：写明 `relink-source-media` 之后这是一个稳态成本，并说明为什么暂不消除它。要消除，就得在 relink 时用新的路径身份重签 v2 proof，而 proof 是约束 7 点名的授权凭据，不该为了一项性能代价去动它。
- 在 `docs/RECOVERY.md`「源媒体搬家后的路径重指」一节补同样一句。

用户可见的影响只有一处：搬家之后 `status` 会变慢，耗时与源媒体大小成正比。

**测试**：无，行为不变。

## L3：等待步骤守卫按出现次数表态

**现状（已核实）**：`tests/test_workflow.py` 的 `test_await_steps_state_their_position_against_the_satisfied_gate`（约 `:4110`）先算出 `gated = _await_literals(gate) - early`，即按**名字**去重。所以，只要某个步骤名在闸门之前的早退里出现过一次，闸门内任意多条同名 return 都会被免检。

第二波审查实测：往闸门里注入一条 `return ("await_agent_translation",)`，谓词不同，守卫 3 条全绿；换一个新名字，守卫才会变红。当前闸门内外重叠的名字只有 `await_agent_translation` 一个，它在闸门内出现了 **2 次**（实测，AST 计数）：
- `:1110`，`agent_translate_and_polish_waiting` 那条：会被早退的 `agent_full_translation_waiting` 覆盖，因为 translate_and_polish 的 manifest 就是 `translation_batches`；
- `:1148`：是 `:1081-1086` 那条早退在「译文未满足」一侧的对应分支。

所以目前没有实际漏判。

**修法**：
- 在 `workflow.py` 的 `_SATISFIED_GATED_AWAIT_STEPS` 旁边新增登记表 `_EARLY_COVERED_GATED_AWAIT_STEPS: Mapping[str, int]`，内容为 `{"await_agent_translation": 2}`，并用注释**为这两条各写一句**为什么被早退覆盖或与早退对应。它和 `_SATISFIED_GATED_AWAIT_STEPS` 一样，只供守卫读取，不参与任何运行时判定。
- 守卫改为：
  1. `_await_literals(gate) - early` 必须等于 `_SATISFIED_GATED_AWAIT_STEPS`（原断言保留）；
  2. 闸门内与早退重名的步骤，**按名统计在闸门内出现的 return / append 次数**，结果必须与 `_EARLY_COVERED_GATED_AWAIT_STEPS` 完全一致。

  新增一条同名 return，计数从 2 变成 3，守卫就会红，逼着改动的人回来表态（对抗审查已实测）。
- 收集范围从 `Return` + `.append` 扩到 `.extend` / `.insert`。对抗审查实测：用 `steps.extend([...])` 插入同名步骤时，计数不变，守卫全绿。既有的 `_planner_await_step_names`（`tests/test_workflow.py:4030-4056`）有同样的盲区。它有自己的一份内联收集逻辑，**没有**调用 `_await_literals`。为了不让两份收集逻辑再次各自漂移，把它改为调用 `_await_literals`，从而共用同一份收集范围。`plan_advance_steps` 里目前没有 `.extend` / `.insert` 调用；两个守卫都只收 `await_` 开头的字符串常量，`insert` 的整数下标会被过滤掉。所以扩范围不会多收字面量，也不会误报（复核实测）。
- 已知不覆盖：把 return 拆进 helper 函数后收集不到。在守卫的 docstring 里写明这一点；不为它做跨函数分析。
- 用 AST 不可能判定两个谓词是否等价，所以这里不尝试判谓词，只逼人工表态：计数一变，就必须回到登记表那条注释前，重新说明为什么安全。

**测试**：守卫本身就是测试。按「先验仪器」的要求，改完后做两次注入，并把结果写进报告：
- 闸门内加同名 return → 守卫变红（`AssertionError`）；
- 恢复后 → 守卫变绿。

AGENTS.md 中描述这道守卫的那句话要同步更新。

## T3：「完成」必须有源字幕，假完成测试改成真

### T3a：`_advance_workflow` 终检补上源字幕

**现状（已核实）**：`_advance_workflow` 在发 `workflow_completed` 之前，只断言 `plan_advance_steps(job, config)` 为空。而 `plan_advance_steps` 不覆盖转写腿。所以对一个只要求源字幕的 Job（`target_language=None`、`burn=False`），即使 `source_cues` 根本不存在，也会报完成。

`test_continue_retries_early_remote_acquisition`（`tests/test_workflow.py:1708`）把 `resume_remote_transcription` 替换成不碰 Job 的 `MagicMock`，照样断言 `completed`，锁住的正是这个缺口。真实的转写函数要么产出、要么抛错，所以这个缺口今天在真实路径上走不到。但「完成」本身并没有被验证，违反 AGENTS 完成标准里「失败路径不会误报 `workflow_completed`」那一条的精神。

**修法**：在 `_advance_workflow` 的 fail-closed 终检里，与「计划为空」并列，加一条：`source_cues` 与 `source_srt` 都必须 checksum 有效，否则按内部不一致抛 `InternalError`。

不变量依据：任何工作流目标都以源字幕为前提。纯字幕 Job、导入译文的 Job 也都有 `source_cues`；翻译与烧录目标更依赖它。

### T3b：把四条假完成测试改成真

对抗审查在临时 worktree 里真的加上了 T3a 的终检，然后跑全量：**4 条红、1270 条过**，协议快照与事件 golden 全绿，真实产出路径上没有一条变红。这 4 条全是假完成测试，都把 `run_transcription` / `resume` 打桩成不落源字幕，在 5 条的阈值以内：
- `test_continue_retries_early_remote_acquisition`
- `test_automatic_translation_and_burn_run_in_order`
- `test_external_translation_skips_provider`
- `test_source_only_workflow_reports_source_subtitle_artifact`（只登记了 `source_srt`，没登记 `source_cues`）

后三条的改法统一：桩照真实运行落盘并登记 `source_cues` 与 `source_srt`，其余断言不变。第一条以及 `:1019` 那条单独说明如下。

- **`test_continue_retries_early_remote_acquisition`**：桩改为 `side_effect` 真的写出并登记 `source_cues` / `source_srt`（可以复用现有夹具里写源字幕的 helper），其余断言不变。再加一条负向用例：桩什么也不做 → `continue` 抛 `InternalError`，且不发 `workflow_completed`。后者就是 T3a 的回归用例，在旧代码上必须以 `AssertionError` 失败。
- **`test_continue_does_not_duplicate_current_burn`**（`:1019`）：它把被测谓词 `valid_artifact_path` 本身替换成返回假路径。改为用真实烧录夹具 `_relinkable_job` 搭出一个烧录完成的 Job，只把 `burn_translated_job` 换成断言不被调用的桩，然后跑 `continue`，断言 `completed` 且 `burn` 未被调用。**不能删**：对抗审查读码确认，`test_e2e.py:163` 与 `test_workflow.py:2582` 只断言 planner 或 `status` 判为完成，没有一条在真实烧录完成的 Job 上跑 `continue`、再断言不重烧。

**同类普查**：T3a 落地后，全量测试里任何「转写打桩不产出、却断言 completed」的用例都会红。这正好把同类假完成测试一次性逼出来。逐条改成真实产出，在报告里列出清单。如果数量超过 5 条，停下来汇报，说明低估了改动面。

## T4：残缺 v2 proof 的防御分支补测

**现状（已核实）**：`_burn_satisfied`（`workflow.py` 约 `:967-977`）在 proof 文档声明是 v2、但字段残缺而解析失败时，判为未完成。审查的变异 M3 删掉这一支后，测试全绿，说明零覆盖。写入方 `_record_burn_fingerprint` 从来不写残缺的 proof，所以这一支今天走不到，但它是 fail closed 的最后一道。

**修法**：只补测试。手工构造一份 checksum 有效、`version=2`、缺 `source_media_checksum` 的 proof 文件并登记，断言 `_burn_satisfied` 为 False、`plan_advance_steps` 含 `burn`。然后重做变异 M3，确认它被这条用例杀死。

## T5：重分段与源文修订之后的跨命令测试

**现状（已核实）**：调用 `resegment_translation` 的测试只在 `test_pipeline_resegment.py` 和 `test_pipeline_transcription.py` 里，之后都没有跑 `continue_workflow`、`plan_advance_steps` 或 `build_recovery_plan`。`apply_source_review_fixes` 之后跑 `continue` 的测试只有 `test_pipeline_revision.py:615` 一处。读码看，失效逻辑是对的，但这两个跨命令场景没有测试证明。

**修法**：只补测试，各加一条。
- **重分段之后**：`status` 推荐翻译（不是 `complete`）；API 打桩下跑 `continue`，最终译文对应重分段后的 cue（ID、时间轴一致），且不复用旧批次。
- **源文修订之后**：同上，并断言烧录 proof 已被清除，`plan_advance_steps` 含 `burn`。

这两条在今天的代码上就应该通过。它们是覆盖测试，不是回归测试，所以不要求红先。但要做一次变异：删掉 `resegment.py` 中失效闭包的那一行，确认新用例变红。

## 文档

- `docs/RECOVERY.md`：
  - L1 的稳态成本，写进「源媒体搬家后的路径重指」；
  - T3a 的终检，写进 `:103` 的终检段落；
  - N2 的拒绝原因与判定顺序。
- `AGENTS.md`：
  - `:161`「完成标准」里关于 `_advance_workflow` 终检的那句，补上源字幕；
  - 代码结构表里 `workflow.py` 对 `AwaitStepsCoverageTest` 的描述，补上计数登记表。
- `CHANGELOG.md`：N2（报错文案变化，用户可见）。L1 只是文档，T3a 只在内部不一致时触发，都不需要写进 CHANGELOG。
- `HANDOFF.md`：当前 32032 字节，上限 32768（`test_handoff_budget.py:25`），只剩 736 字节余量。加条目前**必须**先把最旧的日期条目滚进档案。
- 发现清单：六项状态改为已修。

改动面：源码 1 个（`workflow.py`），测试约 3 个（`test_workflow.py`、`test_pipeline_resegment.py`、`test_pipeline_revision.py`），文档约 5 份，合计约 9–10 个文件。

## 最脆弱的假设

T3a 的不变量「任何走到 `workflow_completed` 的 Job 都有 checksum 有效的 `source_cues` 与 `source_srt`」。

**如果有某种合法流程完成时确实没有 `source_srt`**，例如某个导入路径只产出 cue、不渲染 SRT，那么 T3a 会让一个正常的 Job 抛 `InternalError`，这是回归。缓解办法：
- 实现时，逐个核对 `continue` 能到达完成的输入类型：本地媒体、远程、纯字幕、导入译文；
- 全量测试就是第一道网：任何真实产出路径的测试转红，都说明不变量不成立，这时停下来汇报，不要放宽断言；
- 如果某类输入确实不产出 `source_srt`，就把终检收窄为只要求 `source_cues`，并在报告里说明。

## 方案对抗审查记录

**第一轮**（2026-11-28，Opus，只读，在临时 worktree 里做了实验）：没有阻断问题，提出 3 处应改和 1 条建议。主会话复核了 L3 的计数，确认审查结论成立，已全部写进本文：

- **应改 1**：L3 登记表的计数应为 2，方案原写 1。我只算了名字集合的交集，没有逐条计数。
- **应改 2**：T3b 要改 4 条测试，方案原写 2 条；`:1019` 那条找不到等价覆盖，不能删。
- **应改 3**：N2 的新分支如果不先确认指纹匹配，就会抢掉「指纹过期」的报告。
- **建议**：`.extend` / `.insert` 也会绕过计数守卫，已纳入收集范围。

**第一轮复核**：四处改动都已落实，没有阻断问题。另外改正了两点：
- 方案原先说两个守卫「共用 `_await_literals`」，这个前提写错了。改为让 `_planner_await_step_names` 改调 `_await_literals`。
- 采纳「N2 的源媒体只哈希一次」，把原有的那次判定拆成三步。

确认成立的前提（实测）：
- T3a 的不变量在全部真实产出路径上成立，加上终检后只有那 4 条假完成测试变红；
- 协议快照与事件 golden 零 diff；
- 终检抛错时发 `WORKFLOW_FAILED`、退出码为 4，不会误报完成；
- 本地媒体不会触发 N2 的新分支；
- `continue` 能重新下载远程源媒体。

## 验证

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

另外单独跑协议快照与事件 golden，预期零 diff：快照场景都会真实产出源字幕。

回滚：只改代码和文档，不迁移数据，revert 即可。

## 实施记录

- `/check` 两轮：第一轮无阻断，提出的问题已修；复审无问题。
- 实现偏离方案四处，经 `/check` 判定全部接受：
  1. **N2 的三步比对包进 `readonly_checksum_scope()`**。方案漏了这一层：照字面拆三步时，本地媒体走内容回退会被哈希两次。变异验证：去掉作用域后，`test_relink_hashes_local_source_media_once_on_checksum_fallback` 报 `2 != 1`。
  2. **`_relinkable_job` 夹具补登记一份 `source_srt`**。否则 T3a 终检会误伤 relink 用例。
  3. **`test_external_translation_skips_provider` 的 `/tmp` 假路径换成真实文件**。源字幕落盘后，导入前的只读谓词会真的去读这份译文字幕。
  4. **T5 两条放进 `test_workflow.py`**。这样可以复用那里的 ASR 桩和真实副作用 helper。
- L3 的变异验证，实现者与复审者分别在副本上实跑过，全部成立：
  - 闸门内加一条同名 `return ("await_agent_translation",)`：计数守卫报 `{…: 3} != {…: 2}`；
  - `.extend` 注入：同样报 3 对 2；
  - `.insert` 注入新名字：两条守卫都变红。
- `/check` 指出守卫能被 `steps += [...]` 和「先赋给变量再 return」绕过（低 1）。修法是改为收集函数体内所有以 `await_` 开头的字符串常量，并跳过 `Expr(Constant(str))`（docstring 与独立的字符串语句）。修后变异验证：
  - `steps +=`、赋给变量再 return：都会变红；
  - f-string `f"await_{kind}"` 与拼接 `"await_" + "x"`：都会因为收集到 `"await_"` 片段而大声失败，不会静默漏过；
  - 只在独立的字符串语句里提到步骤名：不误报。
- 已知盲区：拆进 helper 函数的 return、模块常量引用。
- **已接受的残留**：`_relinkable_job` 夹具里的状态是手工拼出来的（译文 cue 为空、SRT 为空文件），不是真实运行的产物；审查标为可选。
- 全量测试数见 HANDOFF「当前快照」（1282 个测试、351 个子测试通过）。
