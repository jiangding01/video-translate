# 源侧修订在源 cue 重新生成前的守卫方案（T7）

处理 [2026-11-28 增量审查发现清单](REVIEW_FINDINGS_2026_11_28.md) 的 T7。T1（[源 cue 重新生成时失效完整下游](SOURCE_CUES_REGEN_INVALIDATION_PLAN.md)）第二版曾经提过这道守卫，审查出 C1 / A2 / A3 / D2 四个问题后，用户决定把它拆出来另做。本方案逐条回应这四点。本文是**第二版**（含第二轮审查的措辞修订），各轮的问题与改法见文末「方案对抗审查记录」。

## 问题

源 cue 有登记，但文件丢失或 checksum 失效时，`continue` / `resume` 会重新生成源 cue。`register_source_cues` 发现新 checksum 与登记值不同，就失效完整下游和三项用户意图记录（T1 的行为），随后重译，全程不先等人工确认。

调研（2026-11-29，Opus 只读）确认了两种情形的差别：

- **源文修订（`source_review_revision`）或重分段（`translation_resegmentation`）仍有效时，丢失是必然的。** 登记的 `source_cues` 是修订后的版本，而重新生成只能得到修订前的基线（转写 checkpoint 加纯函数分段，或重新解析输入字幕），checksum 一定不同（源文修订必然改变文本，`revision.py` 拒绝没有改动的修订）。用户对源文的修正、重分段会被**静默回退**，再拿回退后的文本付费重译；随之失效的还有 `translation_review_revision`、全部译文与 Agent 回填的 response。
- **只有译文人工修订（`translation_review_revision`）时，未必会丢。** words checkpoint 或输入字幕副本有效时，重新生成逐字节相同，T1 什么都不做。只有在需要重跑 ASR、重新下载平台字幕或者分段算法变了时，才会真的丢失。事先没法知道属于哪种情况。

## 方案

### 1. 唯一只读谓词 `pipeline.common.source_revisions_at_risk(job) -> str | None`

同时满足以下两条时，返回**原因文案**，否则返回 `None`：

- `source_cues` **有登记但无效**：`artifact_checksum_for(job, "source_cues")` 不为 None，而 `valid_artifact_path(job, "source_cues")` 为 None。
- 至少一项**源侧修订记录**仍然有效：
  - `source_review_revision` 的记录本身 checksum 有效，且其 `reviewed_source_cues_checksum` 等于 `source_cues` 的登记 checksum。比较用登记值，文件丢了也拿得到；
  - 或者 `translation_resegmentation` 的记录 checksum 有效。这份记录不带 checksum，靠不变量判定：凡是改写 `source_cues` 的路径都会摘掉或替换它（审查读码确认：`register_source_cues` 遇到不同 checksum 时摘掉，`apply_source_review_fixes` 摘掉，`rebuild_source` 摘掉，`resegment` 用新记录替换，读回再写内容不变），所以它还在，就说明当前登记的是重分段的产物。

原因文案写明三件事：
- 哪几项源侧修订会被回退；
- 重新生成后**还会**随之失效的人工劳动与代价，与 `SourceRevisionResult.retranslation_required` 同一口径：只在 `resolve_target_language(job)` 不为 None 时写「全部译文需要重新翻译（API 模式付费，Agent 模式重新回填）」；`translation_review_revision` 只在登记有效时点名；有烧录目标时加一句「烧录成品需要重新烧录」。没有目标语言的 Job（源文修订照样能做）不写重译代价；
- `source_cues` 的登记路径（用户可以把备份放回去）。

谓词**只给原因，不给导航命令**：命令由各消费方自己接（`status` 经 `_job_command` 做 resolve 与 shlex 引号，谓词侧拼不对），与 `pending_translation_import_blocker` 同一写法。只读，不写盘。经 `pipeline/__init__` re-export，并加进 `WorkflowReusesPipelineHelpersTest` 的对象身份清单。

`translation_review_revision` **不作为触发条件**（回应 A2）：它在常见情形下不会丢，作为触发条件会误拦；用户照提示执行放弃命令后，还会把一条本来能保住的记录删掉。代价登记为残留：只有它、而重新生成又确实需要重跑 ASR 或重新下载平台字幕时，它仍会被静默失效（有 `artifact_invalidated` 留痕）。源侧记录命中时，它的丢失由原因文案点名。

### 2. 三侧消费（回应 C1、D2）

- **`continue`**：在 `continue_workflow` 的 `try` 里、E16 闸门（`source_audio_missing_failure`）之后，取 `source_cues` 之前，命中就抛 `UserInputError`（退出码 2），文案为「原因 + 出口」。在这之前只有 `load_job`、`require_workflow_config` 和发出 `WORKFLOW_STARTED`，没有写盘，所以 Job 一个字节都不改，也不存在 stage 归属问题（D2）；又在 `try` 里，会照常发出 `WORKFLOW_FAILED`。`apply --continue` 走同一个入口。**例外**：`continue --acknowledge-subtitle-review` / `--acknowledge-translation-review` 由 CLI 在进 `continue_workflow` 之前先写入确认记录（`cli.py` 的 `_cmd_continue`）。这条既有顺序不改：确认记录绑定 `source_cues_checksum`，源 cue 一换就自动失效，不会越过人工判断。测试只对裸 `continue` 断言 `job.json` 逐字节不变。
- **`resume`**：在 `resume_job` 开头、`load_job` 之后、按 `input_kind` 分支之前。这里没有外层 `try`，也没有任何 `set_stage`。
- **`rebuild-source`**：不设守卫。它是用户显式要求的重建，在调用 `resume_job` 之前就已经摘掉 `SOURCE_CUES` 的登记和三项记录（`resume.py` 的 `rebuild_source`），谓词在这时天然为假。
- **`status`**：放在 `_build_recovery_plan` 的 `source_cues is None` 块的**最前面**，排在 `source_rebuild_requested` 等全部既有分支之前（回应审查 B1）。这样做是安全的：重建中断的 Job 已经摘掉了 `SOURCE_CUES` 的登记，谓词必然为假，不会抢掉真正「重建未完成」的那条分支。**只要谓词命中就出声**，与 `continue` / `resume` 同口径（回应 A1），不再附加「原本会 retryable」的条件。分支内部先判 E16：`source_audio_missing_failure` 命中时直接返回 E16 的 manual_fix，与 `continue` 的判定顺序一致（回应 A2）。否则归 `manual_fix`，原因就是谓词的原因文案（与 `continue` / `resume` 拒绝时的原因部分逐字相同），`primary_command` 是第 3 节的放弃命令。原因文案里「放回备份」排第一：它是唯一不丢任何东西的出口；而重新生成需要的输入（Job 内字幕副本、`media.json`、转写 checkpoint 或原始媒体）不全时，它是**唯一**能走通的出口。文案用这句通用说法，不逐类枚举条件（第二轮审查 A1：逐类枚举在本地 ASR、本地媒体加用户源字幕两类上说错，又漏了 `media_info` 失效一类）。
  选 `manual_fix` 而不是 `awaiting_input`：这里不是在等一份回填输入，与 `pending_translation_import_blocker`、E16 同口径。
- **`batch-continue`**：零改动。`manual_fix` 本来就不推进、条目标为 failed（`batch.py` 约 :372）。

判定时机在重新生成之前，所以不会出现「ASR 跑完才拒绝」（C1）。`status` 推荐的放弃命令一定能执行成功；但放弃**之后**能不能重新生成，取决于转写 checkpoint 与输入字幕是否还在，本方案不承诺（见第 3 节收尾提示）。

### 3. 显式放弃命令 `xvt drop-source-revisions JOB`（回应 A3）

照 `drop-imported-translation` 的先例：它是「确认丢弃」的唯一入口，对所有 Job 类型都走得通，包括纯字幕 Job、平台字幕 Job、用户源字幕 Job。`rebuild-source` 对后两类会把策略改成 ASR，对纯字幕 Job 根本不支持，所以不能拿它当出口。

- **前提**：谓词命中，否则以 `UserInputError`（退出码 2）拒绝，并说明原因（源 cue 仍有效，或没有源侧修订记录）。源 cue 有效时没有任何东西会丢，没有理由放弃。
- **动作**：只从登记里摘掉 `source_review_revision` 与 `translation_resegmentation`，不删文件，每项发一条 `artifact_invalidated`，一次 `save_job`。**不碰** `source_cues` 的登记、下游产物、stage 和 `source_strategy`：之后的 `continue` / `resume` 重新生成时，`register_source_cues` 会按 T1 的既有逻辑失效完整下游与 `translation_review_revision`。放弃只做一件事，失效语义仍然只有 T1 一份实现。审查实测：五类 Job 放弃后都能按 T1 的既有路径重新生成（`human_reviewed` 的源选择只在 `source_cues` 有效时被读取，源 cue 无效时会无条件重新登记）。
- **收尾提示**：打印已摘掉的记录，以及下一步「workflow Job 用 `xvt continue`，原子 Job 用 `xvt resume` 重新生成源字幕；重新生成需要的输入（Job 内字幕副本、`media.json`、转写 checkpoint 或原始媒体）不全时会失败，此时只能从备份恢复」。不承诺一定能走通。
- **放回备份要在放弃之前**，两种记录的后果不同，文案分开写：
  - 源文修订：放弃之后再把修订版的源 cue 文件放回去，读回路径会按 provenance 把源选择重新登记成 `asr` / `subtitles`，修订后的文本会被记成非人工来源；
  - 重分段：源选择早在重分段后的读回路径上就登记成了 `asr`，checksum 对得上，放回之后选择不变，代价只是丢了那份重分段报告记录。
- **不新增事件类型**：`artifact_invalidated` 已经足够留痕。`drop-imported-translation` 有自己的事件，是因为它还改了 `config.workflow`；本命令不改 config。
- **执行锁**：登记进 `_JOB_MUTATING_COMMANDS`，与其他改写 Job 的命令一样持有 `flock`。
- **实现位置**：`pipeline/revision.py` 新增 `drop_source_revisions(job_file, event_sink)`。该模块已经依赖 `common`，不引入新的依赖边。

## 不做的东西

- **自动重放**（调研选项 C）：源文修订记录里存有全部 cue 的 `{id, text}`，理论上可以重放到重新生成的基线上，再用登记 checksum 校验，主场景可以零损失恢复。但那要改 `register_source_cues` 的返回值与 4 个调用点、重新登记源选择、把重分段循环抽成公共函数，改动面是本方案的两倍以上。T7 的严重度是「低」，先只做守卫。等真有用户丢过源 cue 文件，再评估。
- **只改 `status` 分类**（调研选项 A，照 relink 先例）：交互式 `continue` 仍然会静默丢失修订，不解决 T7 本身。
- **`translation_review_revision` 作为触发条件、两条 review 确认记录**（`subtitle_review_acknowledgment` / `translation_review_acknowledgment`）：理由见第 1 节；两条确认记录绑定 `source_cues_checksum`，源 cue 一换就自动失效，之后 `continue` 会照常停在 review 等待再次确认，不会越过人工判断。
- **`status` 的「可续跑」近似**（审查 A1 顺带发现的既有问题）：本地媒体加用户源字幕、不跑 ASR 的 Job，以及转写 checkpoint 全丢的本地媒体 Job、远程原子 Job，源 cue 丢失（且没有源侧修订）时 `status` 判 `unrecoverable`，而 `continue` / `resume` 其实能重新生成。T7 的分支排在最前、只要命中就出声，不受它影响；但放弃之后 `status` 会回到这个既有判断。登记为既有问题，不在本方案内修。
- **`source_rebuild_requested` 永不清除**（既有问题）：T7 分支排在它前面之后，它不再能把带源侧修订的 Job 引向 `rebuild-source`；剩下的只是文案「重建尚未完成」与事实不符，不在本方案内修。

## 改动面

- 源码：`pipeline/common.py`、`pipeline/__init__.py`、`pipeline/revision.py`、`workflow.py`、`pipeline/transcription/resume.py`、`recovery.py`、`cli.py`，共 7 个。
- 测试：新建 `tests/test_source_revision_guard.py`；`tests/test_workflow.py` 的身份清单，以及**重写** `SourceCuesRegenerationInvalidationTest` 里两条断言 T7 要禁止的行为的用例（`test_regeneration_invalidates_source_review_revision`、`test_subtitle_job_reparsed_from_input_invalidates_revision`，见验证第 8 条）；CLI 命令表与 README 参考相关测试按需调整。约 3–4 个。
- 文档：README、RECOVERY、ARCHITECTURE（:144 「`resume` / `continue` 重新生成出不同的源 cue 时失效完整下游」一处要补守卫）、AGENTS、`skills/video-translate/SKILL.md`（列有 `drop-imported-translation`，新命令同步）、CHANGELOG、HANDOFF、发现清单，加上本方案，共 9 份。

合计约 20 个文件，超过修改流程第 2 条的 10 个。

**不拆分的理由**：只落「谓词、守卫与 `status`」而不带放弃命令，纯字幕 Job、平台字幕 Job、用户源字幕 Job 会被拦下，却没有任何出口，比现状更糟，违反阶段独立可用。反过来只落命令也没有意义。所以合成一个 PR。

协议面：新增一条 CLI 命令（README 的 CLI 参考与命令表守卫会强制同步），不新增事件类型，不改 artifact 内容与 schema，协议快照零 diff（审查以模拟守卫跑过快照测试，为绿）。

## 最脆弱的假设

第一版点名的假设「放弃之后五类 Job 都能重新生成」，已被审查逐类实测证实，而且是平凡地成立：放弃不碰 `source_cues` 的登记，重新生成走的就是 T1 的既有路径。

真正脆弱的是**导航一致性**：`status` 推荐的命令必须与 `continue` / `resume` 的判定逐条对得上，否则就又是「推荐一条必然失败或会静默丢东西的命令」。第一版三处对不上（B1、A1、A2），都出在 `status` 的插入位置与出声条件。所以本版把 T7 分支放到块首、只要谓词命中就出声、分支内先判 E16；验证第 4 条逐一覆盖这三种组合。

另有一条残留风险（推断，目前不可达）：谓词比较的是 checksum。将来如果改了 `Cue` 的序列化格式，读回再写会让登记 checksum 偏离 `reviewed_source_cues_checksum`，谓词就会漏判。这份脆弱性来自既有的 `source_selection_matches`，现在两边写盘都走 `write_json(asdict)`、逐字节相同，记为残留。

## 验证

测试（`tests/test_source_revision_guard.py`，走真实入口，只桩外部调用；按「红先」约定，新命令的用例在旧代码上的失败要是 `AssertionError`，而不是命令不存在导致的 argparse 退出）：

1. **谓词与原因文案**：没有目标语言的 Job 命中时不写重译代价，有烧录目标时写重新烧录；源 cue 有效时为 None；登记丢失且没有记录时为 None；源文修订但 `reviewed_source_cues_checksum` 与登记值不同时为 None；源文修订匹配时命中；重分段时命中；只有 `translation_review_revision` 时为 None（A2 回归）；`rebuild-source` 摘掉之后为 None；命中且有 `translation_review_revision` 时原因文案点名它。
2. **`continue` 拒绝**：命中时退出码 2，ASR、下载和 `set_stage` 都没有发生，裸 `continue` 下 `job.json` 逐字节不变，发出 `WORKFLOW_FAILED`；原因部分与 `status` 逐字相同。必须包含一条**远程平台字幕**用例：远程 Job 缺 `media_info` 或转写 checkpoint 时，`continue_workflow` 直接调 `resume_remote_transcription`，不经过 `resume_job`，只在 `resume_job` 加守卫的实现会让这条静默重新生成。做一次变异：删掉 `continue` 侧的守卫，确认这条用例变红。
3. **`resume` 拒绝**：同上。
4. **`status`**：
   - 命中时为 `manual_fix`，`primary_command` 是放弃命令；
   - `source_rebuild_requested` 为真的 Job 命中时，仍给 T7 而不是 `rebuild-source`（B1）；
   - 本地媒体加用户源字幕、没有转写 checkpoint 的 Job 命中时出声（A1，旧设计在这里不出声）；
   - `resumable` 与 E16 同时命中时给 E16 的 manual_fix，而不是推荐 `continue`（A2）。
5. **`batch-continue`**：命中的条目不推进、标为 failed。
6. **放弃命令**：未命中时退出码 2 拒绝；命中时只摘两项记录、文件保留、发 `artifact_invalidated`、`job.json` 只写一次；之后谓词为 None，`build_recovery_plan` 不再给 T7 的 manual_fix。
7. **放弃后逐类重新生成**：本地 ASR + 源文修订、本地 ASR + 重分段、纯字幕 + 源文修订、用户源字幕 + 源文修订、远程平台字幕 + 源文修订，放弃后 `continue`（原子 Job 用 `resume`）走到底，源 cue 重新登记，下游按 T1 失效。另加一条：纯字幕 Job 的 `input_subtitles` 也丢了时，放弃前的原因文案把「放回备份」列为出口，放弃后的收尾提示如实写明可能失败。
8. **重写两条 T1 用例**：改成「先放弃、再 `continue`」。`test_subtitle_job_reparsed_from_input_invalidates_revision` 是 T1 变异验证 `resume.py`（`resume_job` 里纯字幕分支 `regenerated=True`）的**唯一**哨兵；放弃之后 `source_review_revision` 已不在登记里，它出现在 invalidated 里这条断言区分不了 True / False，所以必须保留 `translation_batches` 等下游失效的断言，并**重新做一次变异**（把该处改成 `regenerated=False`）确认用例变红。第二轮审查读码确认这样够：变异后旧的 `translation_batches` 仍有效，「它被失效」与「新批次里不出现旧文本」两条断言都会变红；两种记录在 `_REGENERATION_INVALIDATED_KINDS` 里的覆盖仍由 `tests/test_pipeline_transcription.py` 的 `test_changed_checksum_invalidates_closure_in_one_write` 直接钉住，不会因重写而丢失。
9. **既有行为不变**：没有源侧修订时，源 cue 丢失后 `continue` 照旧重新生成，其余 T1 用例原样通过。

另外按 AGENTS 跑协议快照、事件 golden、`tests/test_pipeline_imports.py`，以及：

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

回滚：只改代码和文档，不迁移数据、不改 schema，revert 即可。已执行过放弃命令的 Job，revert 之后照样能用：被摘掉的只是两条留痕记录，对应的文件仍在盘上。

## 方案对抗审查记录

**第一轮**（2026-11-29，Opus，只读，以临时 pytest 插件模拟守卫并逐类实测）：1 个阻断、4 个应改、6 个建议，主会话复核后全部采纳，改出本版。

- **B1（阻断）**：`status` 的 `source_rebuild_requested` 分支排在 T7 前面。做过一次 `rebuild-source` 的 Job，之后做源文修订、再丢失源 cue，`status` 会推荐 `rebuild-source`，照做就静默丢掉修订，与 `continue` 的拒绝相矛盾。本版把 T7 分支移到块首。
- **A1**：`status` 只在「原本会 retryable」时出声，而 `continue` 无条件拒绝。本地媒体加用户源字幕、没有转写 checkpoint 的 Job，`status` 永远不出声。本版改为只要谓词命中就出声，「放回备份」排第一，放弃后的提示不承诺一定能走通。
- **A2**：「E16 命中时 T7 不出声」会掉进排在 E16 之前的 retryable 分支，推荐一条会被 E16 拒绝的 `continue`。本版在 T7 分支内部先判 E16。
- **A3**：两条既有 T1 用例断言的正是 T7 要禁止的行为，会变红；其中一条是 T1 变异验证的唯一哨兵。本版把重写列入改动面，并要求重新做变异。
- **A4**：谓词命中时，`translation_review_revision` 与全部译文同样必然丢失，原因文案却不点名。本版补上。
- **建议（采纳）**：补 ARCHITECTURE 与 SKILL 两处文档；谓词只给原因、不给导航；`--acknowledge-*` 会在守卫之前写 Job，测试只对裸 `continue` 断言逐字节不变；「放回备份要在放弃之前」写进文案；序列化漂移记为残留；验证第 6 条加 `build_recovery_plan` 断言，用例按「红先」约定。

确认成立的前提：放弃后五类 Job 都能按 T1 的既有路径重新生成（实测）；重分段记录的不变量成立（读码）；源文修订必然改变文本；守卫位置之前没有写盘；`rebuild-source` 时谓词必然为假（全量实测中模拟守卫只在上述两条 T1 用例里触发）；批处理零改动；不引入新的 import 边；协议快照零 diff。

**第二轮**（复核修订内容，读码加第一轮实测）：没有阻断，2 个应改（都是第二版新加的措辞），3 个建议，全部采纳；审查者表示改完不需再审。

- **A1**：「哪些 Job 放弃后无路可走」逐类枚举说错两类（本地 ASR 在原始媒体还在时可重跑 ASR；本地媒体加用户源字幕从来没有转写 checkpoint，照样能走通），漏了一类（`media_info` 失效）。本版改为通用说法。审查另提的「明显死局时把放弃命令降为备选」是可选项，不做：粗判定本身又是一份「可续跑」近似，正是 A1 的成因。
- **A2**：重译代价没区分有没有目标语言。本版按 `retranslation_required` 同口径，并补烧录成品。
- **建议（采纳）**：验证第 2 条加远程平台字幕用例与删守卫变异；「放回备份要在放弃之前」按两种记录分开写；第 8 条哨兵足够的理由写进方案。

确认成立的前提（第二轮）：块首、只要命中就出声不抢任何既有分支；分支内先判 E16 与 `continue` 顺序一致（E16 是终态）；`source_cues is None` 块之外的路径只读回再写，不涉及 T7；第 4 条三个子项在旧代码与放错位置的实现上都会以 AssertionError 变红。

## 实施记录

**状态：已实施**（2026-11-29，分支 `fix/t7-source-revision-guard`，基线 `f054273`）。

- **改动（源码 7 个文件）**：`pipeline/common.py` 新增唯一只读谓词 `source_revisions_at_risk(job)`（经 `pipeline/__init__` re-export）；`workflow.py` 的 `continue_workflow` 在 `try` 内、E16 闸门之后命中即抛 `UserInputError`；`pipeline/transcription/resume.py` 的 `resume_job` 开头命中即拒绝；`recovery.py` 的 `source_cues is None` 块块首增加 `manual_fix` 分支（分支内先判 E16，`primary_command` 为 `xvt drop-source-revisions JOB`）；`pipeline/revision.py` 新增 `drop_source_revisions`；`cli.py` 新增命令、分发与 `_JOB_MUTATING_COMMANDS` 登记。`rebuild-source` 与 `batch-continue` 零改动。
- **测试**：新建 `tests/test_source_revision_guard.py`（29 条）；`tests/test_workflow.py::SourceCuesRegenerationInvalidationTest` 两条改为「先放弃、再 `continue`」并保留 `regenerated=True` 哨兵；身份清单加 `source_revisions_at_risk`。
- **变异**：实现者 6 个、审查者复现 3 个，全部被杀（含删除 `continue` 侧守卫、把纯字幕分支 `regenerated` 改 `False`）。
- **审查**：一轮 `/check`（deep），无高/中优先级问题。
- **残留（登记，不在本次范围）**：① 修订文件与修订记录一起丢失（例如按 `source-review*` 通配删除）时谓词不命中，`continue` 静默重新生成；② `continue` 失败时长原因文案在「任务失败」与「恢复建议」各打印一次（既有渲染方式）；③ 原子 Job 上 E16 与 T7 同时成立时，`status` 给 E16、`resume` 推荐放弃命令（极难到达）；④ 只有 `translation_review_revision`、而重新生成需重跑 ASR 或重下平台字幕时，它仍静默失效；⑤ `status` 的「可续跑」近似与 `source_rebuild_requested` 永不清除（既有问题）；⑥ 自动重放未做。
