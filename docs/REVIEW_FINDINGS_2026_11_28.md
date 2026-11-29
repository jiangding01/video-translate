# 2026-11-28 增量审查发现清单

本文件是一次增量代码审查的结论存档，供后续逐条处理。**它是待办清单，不是契约**；每条处理完就在状态栏标记，全部清空后本文件可以删除。修复方案见 [2026-11-28 审查修复方案](REVIEW_2026_11_28_FIX_PLAN.md)。

## 来源与可信度

- **基线**：`main @ a7dd35b`。范围是上次全量审查（[2026-10-17](REVIEW_FINDINGS_2026_10_17.md)，基线 `9166d3a`）之后改动的 28 个源文件（约 +5.6k / -2.4k 行），以及这些改动和既有代码交界的地方。
- **执行方式**：Fable 5.2 统筹，派出两个只读切面——正确性与恢复契约（Opus）、优化与可维护性（Sonnet）。合计约 46 万 token。安全边界、测试质量、文档漂移三个切面本轮没有执行。
- **主干复核**：H1、M1、M2 三条由主会话逐行读过关键代码，链条成立。

可信度分三档，逐条标注：

- **○ 实测复现**：写了最小复现或做了注入，并看到了失败。
- **✅ 读码确认**：完整链条逐行读过。
- **△ 推断**：静态推断，低置信。

状态：`待修` / `已修（PR #NN）` / `待决策` / `暂缓` / `不做`。

## 发现

| 编号 | 级别 | 位置 | 问题 | 可信度 | 状态 |
| --- | --- | --- | --- | --- | --- |
| H1 | 高 | `pipeline/burnin.py:150`（`_reusable_rendered_layout`） | 原子 `xvt burn --target-font B` 会覆写并重新登记 `bilingual.ass`（不写布局 QA 报告）。之后 `continue` 重烧时，复用判定只比对报告 `layout` 块与当前配置，没有任何一项绑定 ASS 文件本身与报告同源，于是放行字体 B 的 ASS：成品是 B，布局 QA 与 v2 proof 记的是 A，`status` 报完成。违反不可破坏约束 4「不跨字体复用」 | ○（真实 FFmpeg） | 已修（第 1 批） |
| M1 | 中 | `workflow.py:549`（`burned_output_relink_recovery_available`） | 远程 Job 的下载源媒体被删、成品又被移动时，导航侧资格谓词不查源媒体是否存在（远程指纹只比对登记的 checksum，不 stat 文件），`status` 推荐 `relink-burned-output`；命令本体在 `workflow.py:681` 以 source media is missing 拒绝。`batch-continue` 不推进 `awaiting_input`，条目永久停摆。这是「推荐必然失败的命令」这一类缺陷的又一例 | ○（构造态） | 已修（第 2 批） |
| M2 | 中 | `download.py:731` | `progress.get("downloaded_bytes") or 0` 把 JSON null 和缺键都变成 0，不进 except，`percent` 报 0.0%，进度倒退。E9 只修了非数值字符串那条路，旁边的注释声称已按「未知」处理。违反不可破坏约束 10 | ○（桩 runner 注入） | 已修（第 2 批） |
| L1 | 低 | `workflow.py:470`（`_burn_fingerprint_satisfied`） | `relink-source-media` 只改 `burn_media`，proof 的指纹仍绑旧路径身份，快路径永久失配，此后每次 `status` 都整份哈希 GB 级源媒体（实测 3 次 status 哈希 3 次）。docstring「只在本来就要报失效的分支上多哈希一次」在此状态下不成立 | ○ | 已修（第 5 批） |
| L2 | 低 | `pipeline/context.py:93` | `--export-glossary` 的覆盖保护排在报告登记之前，且没把报告路径放进 `extra`：首次运行时骨架路径恰好指向 `artifacts/translation-context.json`，会覆写刚登记的 artifact 并使它失效 | ✅ | 已修（第 2 批） |
| L3 | 低 | `tests/test_workflow.py:3730`（`AwaitStepsCoverageTest`） | 按字面量去重：某个步骤名在闸门前的早退里出现过一次，闸门内谓词不同的同名 return 就被视为已表态。当前没有发现实际漏判，是守卫自身的缝 | ○（第二波实测：闸门内注入同名 await 的新 return，守卫 3 条全绿；换新名字则红） | 已修（第 5 批） |
| O1 | 优化 | `pipeline/polish.py:186,212` | 两处 `config.translation_policy or translation_policy_from_dict(...)` 就地重造了 `common.resolved_translation_policy` 的回退。今天与唯一实现等价，但 AGENTS 点名该回退必须同口径 | ✅ | 已修（第 3 批） |
| O2 | 优化 | `pipeline/semantic.py:799` 与 `translate.py:364` | Agent manifest 指纹两份逐字相同。任一份改了编码参数，Agent 响应就会被误判过期 | ✅ | 已修（第 3 批） |
| O3 | 优化 | `pipeline/translation.py:931,938`、`workflow_config.py:113` | `_media_data`、`_media_duration_ms`、`with_burn_fingerprint` 三个函数全仓（含 tests）零引用 | ✅ | 已修（第 3 批） |
| O4 | 优化 | `cli.py:2814`（`_cmd_apply`） | 116 行，前 80 行是纯路由解析，可拆成独立可测单元 | ✅ | 暂缓（下次大改 `cli.py` 时顺手做） |
| O5 | 优化 | `cli.py` 约 970–1860 行 | 人类可读输出层（`_HumanEventSink` 等约 900 行）可纯搬移成独立模块 | ✅（未经统筹复核） | 暂缓（下次大改 `cli.py` 时顺手做） |
| N1 | 低 | `workflow.py:892`（`_bilingual_ass_satisfied`） | 修 H1 时的 `/check` 顺带发现：`burn=False` 的工作流 Job 跑过原子 `xvt burn --target-font B` 之后，交付的 `bilingual.ass` 是字体 B，`qa-translated.json` 记的却是字体 A。满足度判定只校验 checksum，状态因此自相矛盾。根子在原子 burn 会覆写工作流的交付物，属于产物语义问题，H1 的复用点修法管不到 `burn=False` 的这种情况 | ✅ | 待决策 |
| N2 | 低 | `workflow.py:702`（relink 命令本体的指纹比对处） | 第 2 批审查顺带发现：远程 Job 的 `source_video` 内容被改写时，`relink-burned-output` 报「fingerprint is stale」，真实原因是源媒体 checksum 失效，属错误归因，只影响报错文案，拒绝方向正确 | ✅ | 已修（第 5 批） |
| O6 | 优化 | `recovery.py:936` 与 `:1299` | `qa_blocked and workflow` 分支把 `plan_advance_steps` 算两遍；checksum 记忆化使它不重复哈希，只是重复 CPU | ✅ | 不做（有 checksum 记忆化兜底，收益可忽略） |

## 第二波：测试质量（2026-11-28）

单个 Opus 切面，只读，约 16 万 token。12 个变异点里 10 个被杀，失败原因全是 AssertionError；存活的 M3 即 T4，M5 是等价变异（死判定）。L3 的实测结论已更新进上表。

| 编号 | 级别 | 位置 | 问题 | 可信度 | 状态 |
| --- | --- | --- | --- | --- | --- |
| T1 | 高 | `workflow.py:1731-1751`；`transcription/` 下四处 `add_artifact(job, "source_cues", ...)` | `continue` / `resume` 重新生成源 cue 时，只替换登记，不失效旧译文（整个转写子包只有 `rebuild-source` 跑 `downstream_of(SOURCE_CUES)`）。重新生成的源 cue 与原来不同时（重跑 ASR、分段算法升级、平台字幕更新），旧时间轴的译文与成品仍被判有效，`continue` 报 `completed`。违反不可破坏约束 1、7 与「完成必须是真完成」。方案见 [源 cue 重新生成失效方案](SOURCE_CUES_REGEN_INVALIDATION_PLAN.md) | ○（ASR 打桩，其余真实路径） | 已修（T1 批） |
| T2 | 低 | `pipeline/burnin.py:449-488` 对比 `:297-310` | 原子 `xvt burn` 不带字体参数时不回退持久化的字体与 `burn_media`，`preview` 会回退。`run --burn --target-font X` 之后再跑一次 `xvt burn JOB`，`bilingual.ass` 被改回默认字体；proof 失配使 `continue` 自愈，代价是白烧一次 | ○ | 部分已修（T2 批）：字体 / 媒体 / 编码已沿用；原子 burn 后 continue 仍重烧一次，属范围外 |
| T3 | 低 | `tests/test_workflow.py:1703`、`:1014` | 两条断言 `completed` 的测试用 no-op 或假路径桩：前者 `resume_remote_transcription` 是不碰 Job 的 MagicMock；后者把被测谓词 `valid_artifact_path` 本身替掉。违反 AGENTS 完成标准 | ✅ | 已修（第 5 批） |
| T4 | 低 | `workflow.py:975-977` | `_burn_satisfied` 中「v2 proof 字段残缺 → 判未完成」的防御分支零覆盖（变异 M3 存活）；写入方从不写出残缺 proof，当前不可达 | ○ + ✅ | 已修（第 5 批） |
| T5 | 低 | `test_pipeline_resegment.py`、`test_pipeline_revision.py` | 重分段之后没有任何测试跑 `continue` / `status`；源文修订之后只有一处。读码看失效逻辑正确，但跨命令场景没有测试证明 | ✅ | 已修（第 5 批） |
| T6 | 低 | `recovery.py`（`status` 导航） | T1 修复的已知残留：已经被 T1 弄坏的在途 Job（源 cue 已换新、译文仍是旧时间轴）登记值与文件一致，修复后的登记入口发现不了。要发现它们，需在 `status` 里加一次只读的 `source_cues_checksum` 交叉核对（语义与确认类报告已记该字段），属于新增判定面 | △ | 待决策 |
| T7 | 低 | `transcription/shared.py`（`register_source_cues`，T1 修复后） | 做过源文修订、重分段或译文人工修订的 Job，源 cue 文件丢失后被 `continue` / `resume` 重新生成时，这些修订随旧源 cue 一起失效并触发重译（有 `artifact_invalidated` 留痕），不会先等人工确认。方案第二版的守卫经审查需要转写入口、`recovery`、批处理三处共用只读谓词并按 Job 类型给出口，用户决定拆出另立（照 `pending_translation_import_blocker` 的模式） | ✅ | 已修（[方案](SOURCE_REVISION_REGEN_GUARD_PLAN.md)：`continue` / `resume` 在重新生成前拒绝，`status` 归 `manual_fix`，出口 `xvt drop-source-revisions`；残留见方案「实施记录」） |

## 审查确认无问题的检查面

`plan_advance_steps` 判定顺序与路由表双向一致；checksum 记忆化没有把证伪误用成证实；`translation_context` 的失效闭包正确；源文修订 `apply --check` 确实只读；`relink-source-media` 只写 `burn_media` 且 fail closed；transcription 拆包经 AST 级函数比对没有行为漂移；`_advance_workflow` 的终检没有绕过路径；新增持久化出口都走脱敏边界。AGENTS 标注的「唯一实现」除 O1 / O2 外全部守住。

## 第二波

统筹建议只铺「测试质量」一个切面：H1 这类「原子命令改写工作流交付物后再 `continue`」的跨命令场景，目前没有任何测试覆盖。等第 1 批修完再决定。
