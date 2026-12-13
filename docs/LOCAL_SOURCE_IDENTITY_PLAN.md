# 本地源媒体身份方案：源文件被原位替换后 fail closed

状态：**PR1 已实施**（2026-12-12，第四稿经三轮对抗审查后获批，「需要你决定的事」8 项全部按推荐批准；代码两轮独立审查通过）；**PR2 已由 [CLI 命令入口门方案](LOCAL_SOURCE_CLI_GATE_PLAN.md) 取代并实施**（2026-12-13），下文「PR2」一节只作历史记录。实施与方案的偏差见文末「PR1 实施记录」，以那里为准。

本方案处理 [E16 A 组方案](E16_STATUS_SILENT_SOURCE_PLAN.md) 登记的残留①。

- **调研**（2026-12-12）：本地场景真跑 CLI，不跑 ASR、不调用翻译 API；带 checkpoint 的场景只读代码分析。
- **第一轮审查**：做了一个方案原型（pytest 插件加 CLI 包装）实测。修订记录见文末。

## 问题与目标

本地 Job 与它的源媒体之间**没有任何身份绑定**。用户在原路径把源文件换成另一个文件后，Job 照样沿用旧的元数据和由旧文件派生的产物，还会报完成。

调研确认：

- **`media.json` 只在少数地方写入**：本地 `run` 首次探测（`local.py:572-578`），以及 `rebuild-source` 在没有转写 checkpoint 时（`resume.py:483-492`）。`continue` / `resume` 只读、从不刷新。
- **`media.json` 不含源身份**：没有 mtime，也没有内容 checksum。
- **派生 checkpoint 不绑定出处**：`normalized_audio`、`word_transcript`、`source_cues` 的 checksum 只校验各自的文件。
- **只有烧录这条路有源身份**：烧录派生指纹，且只在 `burn=True` 时存在。发现源变化后也只会重烧。

| 场景 | 现在发生什么 | 证据 |
| --- | --- | --- |
| (a) 无声源失败后原位换成有声文件，再 `continue` | normalize 和转写用新文件，分段、QA、进度用旧时长和旧画幅 | 读码；审查实验 o5 |
| (b) normalize 成功、转写中断后换源 | 旧 `normalized_audio` 被直接复用，新视频配旧字幕 | 读码 |
| (c) 已完成、不烧录的 Job 换源 | `status` 报 complete，`continue` 直接 complete | 实测 |
| (c′) 已完成的 Job 换成更短的源，并删掉源 SRT | 按旧时长重跑源 QA，结果 **pass**；新建 Job 会在导入阶段失败 | 实测，**约束 4 失守** |
| (d) 带烧录的已完成 Job 换成更长的源 | 只重烧，报 complete，时间轴却属于旧源 | 实测 |
| (f) 有 checkpoint 时跑 `rebuild-source` | 沿用旧 `media.json` 和旧 words / audio | 读码 |
| (g) 带用户字幕的 Job | 同 (c)、(c′)、(d) | 实测 |
| 原子命令（翻译、修订、重分段、烧录等） | 按旧画幅、旧时长跑 QA 和渲染，或先付费翻译 | 第一轮审查实测 |

远程 Job 基本不受影响：下载文件是登记 artifact，checksum 失效会重新下载并重新探测。

**目标**：本地 Job 的源文件在 Job 创建后被换成内容不同的文件时：

- 凡是会消费源或派生状态、还有工作要做的入口，都在写盘和付费之前 fail closed；
- `status` 如实报告；
- 已经完成的 Job 不被改判成失败。

## 分两个 PR（AGENTS 修改流程第 2、3 条：超过 10 个文件就拆，后继 PR 基于前置分支）

- **PR1**：身份登记、谓词、`status`、`continue` / `resume` / `rebuild-source`、批处理语义、`relink-source-media` 同步身份。PR1 单独合并后，`continue`、`resume`、`rebuild-source` 与批处理都受保护；两条组合路径要到 PR2 才挡住，因为它们在进入 `continue` 之前就先写了盘（第二轮 M6）：
  - `xvt apply --continue`：apply 那一半先写盘，之后才走到 `continue` 的拒绝；
  - `continue --acknowledge-*`：先写确认记录（`cli.py:2298`），再进入 `continue`。

  其中 `apply` 会走 `_qa_and_render_translation`，按旧 `media_info` 跑 QA 并登记 `bilingual.ass`，确实会产生按旧画幅算出的派生产物（第三轮 R3-M3），随后的 `continue` 仍会拒绝。

  不只是这两条组合路径：PR1 合并、PR2 未合并期间，**全部原子命令**（包括不带 `--continue` 的 `xvt apply`）都按现状运行，不做源检查。是否接受这段空窗，列入「需要你决定的事」第 8 条。
- **PR2**：CLI 命令入口门，覆盖全部原子命令。基于 PR1 的分支切开，PR1 合并后再开。

两个 PR 共用本方案文档。

## PR1

### 1. 登记源身份

本地媒体 Job（`job.input` 不是 URL，`input_kind != "subtitle"`）在 `local.py` 写 `media.json` 的同一处登记 `job.config["local_source_identity"]`，与 `media_info` 在同一次 `save_job` 里落盘：

```
{"path": <job.input>, "size": int, "mtime_ns": int, "ctime_ns": int, "ino": int, "sha256": str}
```

- **键名**：不叫 `source_media_identity`，那是 v2 proof 里一个 schema 不同的字段（修 L1）。
- **防 TOCTOU**（修 L2）：哈希前后各 `stat` 一次，两次 `(size, mtime_ns, ctime_ns, ino)` 不一致时抛 `UserInputError`：「源文件在登记期间被修改」。
- **`rebuild-source`**：本地分支重新探测、写 `media.json` 时同样登记。旧 Job 第一次走这条路时也会补上身份。
- **为什么放在 `job.config`**：放进 `media.json` 会让 `resume.py:270` 的 `MediaInfo(**json)` 直接报 TypeError（第一轮审查已核实）；provider 协议快照不含 `config`。
- **代价**：`run` 时多整读一遍源文件。带 `--subtitles`、不跑 normalize 的 Job，这是新增的一次整读（修 L4）。实施记录要写明实测耗时。

### 2. 唯一只读谓词 `local_source_media_check(job) -> LocalSourceCheck`

（第四稿写的是 `local_source_media_changed(job) -> str | None`，实施时改为返回 `LocalSourceCheck(reason, path, rebind)`，以便把第 3 段的判定结果交给重新绑定、不再读一遍源文件；见文末实施记录。下文「谓词」均指它。）

放在 `pipeline/common.py`，经 `pipeline/__init__` re-export，加进 `WorkflowReusesPipelineHelpersTest`。源文件**存在且内容与登记的身份不同**时返回原因文案，否则返回 None。

**不适用的 Job**：远程 Job、纯字幕 Job，以及身份里的 `path` 不是现存文件。源文件缺失由既有逻辑处理。旧 Job 没有身份，就用 `job.input`。

**登记了身份时**，三段判定：

1. `stat` 的 size 与登记值不同：内容必然不同，判**已变化**，不哈希（纯证伪）。
2. size、mtime_ns、ctime_ns、ino 四项都与登记值相同：判**未变化**（快路径）。
3. 其余情况：算内容 SHA-256。与登记值相同判**未变化**，不同判**已变化**。哈希走 `recovery.file_checksum`，在 `status` 里与烧录指纹回退共用同一份记忆化。

**快路径加了 ctime_ns 和 ino**（修 M4 的可选收窄）。`touch` / `utime` 能伪造 mtime，却伪造不了 ctime：任何写入、改名覆盖、元数据修改都会把 ctime 推到当前时间。所以四项全同，就意味着登记之后这个 inode 没被写过、也没被换掉。这仍是约束 9「元数据只能证伪」的**第二处例外**，需要你批准（见「需要你决定的事」），但它比烧录指纹的 `{size, mtime}` 例外强得多：要命中，得有 root 权限或者改系统时钟。

**旧 Job（没有身份）**：只做一项纯证伪。同时满足以下两条时判**已变化**：

- checksum 有效的 `media_info` 里 `path == job.input`（修 L3 的护栏）；
- `size_bytes` 是正整数（排除 bool），且不等于当前 `st_size`。

其余情况判**未变化**，登记为残留。第一轮审查实测了 17 种容器，ffprobe 的 `format.size` 都等于 `st_size`，这条证伪可靠。

**身份格式不对**（缺键、类型不对，int 排除 bool）时，按旧 Job 处理。

**原因文案**（修 M3）：

> 本地源媒体在 Job 创建后被换成了内容不同的文件：{path}。这个 Job 的时间轴、转写与翻译都来自原文件，不能沿用到新文件上。放回原文件后重新运行 xvt status 查看下一步；要处理新文件，请用它新建 Job。

### 3. 会写盘的入口：内容未变时重新绑定元数据（修第一轮 H3）

`touch`、不带 `-p` 的 `cp`、备份还原、Finder / QuickTime 打开文件时写的 `xattr`、`chmod` 之后，mtime / ctime / ino 会变而内容没变，谓词每次都会落到第 3 段哈希。为免稳态反复哈希，提供唯一的重新绑定函数 `rebind_local_source_identity(job) -> bool`：在第 3 段判定**内容相同**时，就地把身份的 `size`、`mtime_ns`、`ctime_ns`、`ino` 改写为当前值（`sha256` 不变），哈希前后各 `stat` 一次，两次不一致就放弃改写。

调用规则：

- **只在持有 Job 锁、且全部拒绝判定都放行之后调用**（第二轮 M7）。拒绝时 Job 一个字节都不改，这是 E16、T7 拒绝的既有契约。
  - `continue_workflow`：在本谓词、E16、T7 的拒绝判定都放行之后调用。
  - `resume_job`、`rebuild_source`：入口判定放行之后调用。
  - PR2 的命令门：放行后调用；但命令带 `--check` 时**只判定、不重新绑定**（第二轮 H3）。`--check` 不取锁（`cli.py:3224`），而且约束 4 要求 `apply --check` 只读。
  - `batch-continue`：每个条目在持有 job 锁之后、按 `status` 分类之前调用一次（第二轮 M4），这样 complete 条目也能回到快路径。这是「拒绝判定放行之后」这条规则的**明确例外**（第三轮 R3-L2）：它不改变任何拒绝结论（源已换时内容不同，重新绑定不会写），不违反 E16 / T7「拒绝时不改 Job」的契约，锁序也照旧是先 batch 锁、后 job 锁（`batch.py:331`）。
- **同一次判定不读两遍源文件**（第三轮 R3-L3）：谓词第 3 段算出的哈希直接交给重新绑定函数，或在同一命令内记忆化。
- **`status` 保持只读，不重新绑定**。只用 `status` 查看、从不运行写命令的 Job，元数据变动之后每次 `status` 都会整读一遍源文件（热缓存下 1 GiB 约 0.36 秒，冷读或网络盘更慢）。如实写进 RECOVERY「status 的成本边界」，并列入「需要你决定的事」。

### 4. 两个唯一判定：转写腿是否要修、是否还有工作（修第二轮 H1、第三轮 R3-H1）

第二轮审查实测：已完成的 Job 删掉 `source.srt` 后，`status` 报 complete，`plan_advance_steps` 返回空。原因是 `plan_advance_steps` 不管转写腿，`continue_workflow` 在 `workflow.py:1880-1904` 另有一段转写腿修复。所以只用「计划为空」判断「没有工作」不成立。

拆成两个函数，都放在 `workflow.py`：

- **`transcription_leg_needs_repair(job) -> bool`**：逐字照抄 `workflow.py:1880-1883` 的三个条件，包括 `"source_strategy" in job.config and not source_selection_matches(job)` 这道守卫。没有这道守卫，缺 `source_strategy` 的旧 Job 会被判成「永远要修」，因为没有 source_selection 登记时 `source_selection_matches` 恒为 False（`shared.py:269-272`）。`continue_workflow` 进入转写腿修复的判断**改为调用它**，行为逐字不变，不留两份。
- **`workflow_has_pending_work(job, config) -> bool`** = `plan_advance_steps(job, config)` 非空，或 `transcription_leg_needs_repair(job)`。**只**给 `status` 的外层包装与 `continue` 的源变化门用，`continue_workflow` 的推进逻辑不用它。否则只要还有翻译或烧录步骤，`continue` 就会先进 `resume_job`，重跑源字幕 QA、重写 `source.srt` 并发出事件，那是回归。

没有 workflow 的原子 Job 恒为 False：这类 Job 不走 `continue`。

`continue` 在计划为空时还有 `subtitle_qa_failure_guidance` 与 `finalize_acknowledged_subtitle_review` 两段工作，不在新判定里（第三轮 R3-L1）。这类 Job 换源后，`status` 报 `manual_fix`（源已换），`continue` 给出 QA 引导或等待：两边都不推进，只是给的原因不同。登记为残留。

附带登记一条**既有**不一致：源文件没换时，(c′) 场景的 `status` 也报 complete，而 `continue` 会去修复转写腿。本方案不修，写进 HANDOFF。

### 5. `status`：只给还有工作要做的 Job 改判（修第一轮 H2）

改在 `build_recovery_plan` 外层（`recovery.py:763`），写在 `readonly_checksum_scope` **之内**，让谓词与烧录回退共用记忆化（第二轮 M3）：

```
with readonly_checksum_scope():
    base = _build_recovery_plan(job)
    changed = local_source_media_check(job).reason   # 实施时的写法见 recovery._with_local_source_check
    if changed is None:
        return base
    if base.category == "complete" and not workflow_has_pending_work(job, config):
        return dataclasses.replace(base, reason=base.reason + 加注)
    return dataclasses.replace(
        base, category="manual_fix", reason=changed, primary_command=None,
        并清空 prerequisite_commands / alternative_commands / input_paths / report_paths / advance_steps,
    )
```

- **实现细节**：`plan()` 是 `_build_recovery_plan` 内部的闭包，外层只能用 `dataclasses.replace`（`RecoveryPlan` 是 frozen dataclass，已核实可行）。改判时清空的字段按白名单：`primary_command`、`prerequisite_commands`、`alternative_commands`、`input_paths`、`report_paths`、`advance_steps`，否则 `awaiting_input` 计划里的 apply 命令会残留（第二轮 M3）。`current_stage`、`completed_stages`、`reusable_artifacts` 这些状态字段保留，与 T7、无声源等现有 `manual_fix` 分支一致（第三轮 R3-M2）。测试按这份白名单断言。
- **加注文案**：「注意：本地源媒体在 Job 创建后被换成了内容不同的文件：{path}。交付物对应原文件；要处理新文件，请用它新建 Job。」批处理还会在 reason 后面拼接 `degraded` 文案，实现时检查拼接后是否通顺（第二轮 L4）。
- **已完成的 Job 保持 complete、只加注**：交付物对应原文件，目标已经达成。改判 failed 会违背 `batch.py:334-340` 写明的原则（「把已达成目标的条目改写成 failed 既不真实，也没有任何前进路径」），批处理会永远返回 6。场景 (c) 因此得到 complete 加注，不再沉默。
- **还有工作要做的 Job 一律改为 `manual_fix`、不给命令**，包括 `awaiting_input`、`retryable`、`manual_fix`，以及「complete 但 `workflow_has_pending_work` 为真」的 (c′)。场景 (d) 的烧录指纹失效原本是 retryable，也改为 `manual_fix`。
  - 批处理的退出码随之变化：`awaiting_input` 条目原本让 `--fail-on-waiting` 返回 10，改判后按失败返回 6。列入「需要你决定的事」。
- **放在外层**：内部判定顺序一处不动，不会抢掉 relink、导入译文、E16 等分支。
- **成本**：平时只多一次 `stat`；只有快路径不命中时才哈希，并与烧录回退共用记忆化。
- **批处理**：complete 条目照旧复用（原因带注）；其余条目标成 failed，`recovery_plan.reason` 带原因。

### 6. `continue` / `resume` / `rebuild-source`

- **`continue_workflow`**：在 E16 提前拒绝与 T7 守卫之前，判定谓词：
  - 命中且 `workflow_has_pending_work` 为真：在任何写盘之前抛 `UserInputError`（退出码 2），文案即原因文案。
  - 命中但没有剩余工作：照旧以 complete 返回，与 `status` 的「complete 加注」同口径。
  - 未命中、且全部拒绝判定都放行之后：按第 3 节重新绑定。
  - E16 只管远程 Job，本谓词只管本地 Job，两者互斥。
- **`resume_job` 与 `rebuild_source` 入口**：命中即拒绝，不看剩余步骤。另加一道（第三轮 R3-M1）：`job.input` 存在、且不等于身份 `path`（例如 relink 到副本、原文件留在原处）时，把 `job.input` 的内容也与 `identity.sha256` 比对，不同就拒绝。转写腿读的始终是 `job.input`，身份 `path` 改到副本之后，它就失去了谓词的保护。`status` 与 `continue` 的门照旧只看身份 `path`，所以第一轮 M1 的误报不会回来；`continue` 一旦需要修转写腿，会经过 `resume_job`，同样被这一道挡住。这两个命令显式重做转写腿，必然消费源文件。`rebuild-source` 统一拒绝的理由：旧 Job 里的导入译文、用户意图记录与源字幕配置都属于原文件，不在旧 Job 上半换半留。拒绝位置在 E16 A 组的无声拒绝之前。
- 批处理不经 CLI，所以 `continue_workflow` 里的判定是批处理的唯一保护，PR2 的命令门不能替代它。

### 7. `relink-source-media` 同步身份（修第一轮 M1、第二轮 H2 / M1）

`relink-source-media` 搬的是**烧录媒体**（`_burn_media_value`），不一定是 `job.input`。用 `--burn-media X` 的 Job，烧录媒体是另一个文件，盲目同步会把身份写成「X 的路径 + `job.input` 的 sha256」，从此永久误判（第二轮 H2）。

所以只在内容校验通过（新文件的 checksum 等于 v2 proof 的 `source_media_checksum`）之后，按下面两种情况处理：

- **已有身份，且 `identity.sha256 == proof.source_media_checksum`**：搬的就是转写源。把身份的 `path` 与元数据四项改写为新位置的值，`sha256` 不变。
- **没有身份（旧 Job），且 relink 之前的烧录媒体就是 `job.input`**：用 proof 的 checksum 为新位置新建身份（第二轮 M1）。这是有内容背书的绑定，不是「首次运行顺手绑定」。否则旧 Job 的 size 证伪会在旧路径上误报。
- **其余情况不动身份**：搬的是另一个文件。

不这样做的话，旧路径上一旦出现无关文件，完成态 Job 就会被误判。第一轮审查的实验 r2 实测了这一点。

proof 的 `source_media_checksum` 与 `checksums.file_checksum` 是同一算法，已核实：本地媒体走 `_burn_source_media_checksum` → `recovery.file_checksum` → `checksums.file_checksum`，都是分块 SHA-256 十六进制。

情形二有一个边角（第三轮 R3-L4）：旧 Job 的源如果在烧录**之前**就被同 size 替换过，用 proof 建的身份绑定的是替换后的内容。并入残留。

### 8. 对 E16 A 组与 PR-b 既有内容的影响（修第一轮 M6）

- **`_reject_silent_source` 的现场复核保留**。有了 size 证伪之后，它只在「没有身份的旧 Job、换成大小完全相同的文件」时才走得到。`local.py:63-75` 的 docstring 照实改写。
- **`test_resume_rechecks...` 类用例**改为不带身份的旧 Job，替换内容保持与 fixture 的 `size_bytes`（5 字节）同长，钉住复核对旧 Job 仍然有效。另加一例：带身份的 Job 换文件后被拒。
- **E16 A 组的 `test_successful_normalize_releases_the_predicate`**改为断言 `continue` 以源已变化拒绝。「谓词随 normalize 成功解除」继续由谓词单测覆盖。
- **需要改写的文档表述**：
  - `CHANGELOG.md:17`（未发布）：原位换文件后 `continue` 现在会被身份检查拒绝，复核只对旧 Job 起作用。
  - `docs/E16_SILENT_DOWNLOAD_PLAN.md:68`
  - `RECOVERY.md:367`
  - README 第 690 行一带

## PR2：CLI 命令入口门（修 B1、H1）

> **已由 [CLI 命令入口门方案](LOCAL_SOURCE_CLI_GATE_PLAN.md) 取代并实施（2026-12-13）。** 本节在 PR1 落地后有两处不再成立（`continue` 放进门会推翻完成态语义；门放行后重新绑定违反「拒绝时 Job 不改」），实际落地为三张表（自守 / 受限 / 豁免）、正常返回后才重新绑定，`prepare-source-review` 改为豁免。以下保留原文作历史记录。

第一稿把原子命令的拒绝放在 `translation_source_media`，审查实测发现三个问题：

- **拦不全**：`translate --provider agent` 与 `prepare-translation` 根本不经过它。
- **先付费再拦**：API 翻译、润色、局部重译、语义校对都先跑完 provider 批次，才走到它。
- **拦下时已经写盘**：`_qa_and_render_translation` 的 `except Exception` 会把拒绝记成 stage FAILED，并摘掉四项登记。

另外，`resegment.py:56-75` 与源文修订（`revision.py:239-253`）直接读 `media_info`，也不经过它。

改为在 `cli.py` 的 `_hold_execution_locks` 之后、命令分派之前设一道门：

- **新增两张表**：
  - `_SOURCE_IDENTITY_GATED_COMMANDS`：会消费源媒体或派生状态的 Job 命令；
  - `_SOURCE_IDENTITY_EXEMPT_COMMANDS`：只读或与源无关的命令，如 `status`、`verify`、各 `drop-*`、`relink-*`、`build-translation-context` 等。
- **守卫测试**：在 `tests/test_cli_command_tables.py` 里强制每个接收既有 Job 的子命令必须在两表之一表态，与 `_JOB_MUTATING_COMMANDS` 的既有守卫同模式。新增命令漏表态会红。
- **逐项归类**（第二轮审查第 5 问给出，本稿采纳）：
  - **受限**：`continue`、`resume`、`rebuild-source`、`apply`（全部路由）、`apply-translation`、`import-translation`、`prepare-translation`、`translate`、`polish-translation`、`apply-polish-translation`、`apply-semantic-review`、`retranslate-cues`、`apply-cue-retranslation`、`apply-translation-review-fixes`、`apply-source-review-fixes`、`prepare-source-review`、`resegment-translation`、`set-max-resolution`、`acknowledge-translation-review`（第二轮 L1）、`burn`、`preview`。
  - **豁免**：`status`、`verify`、`drop-imported-translation`、`drop-source-revisions`、`relink-burned-output`、`relink-source-media`、`build-translation-context`。
  - 实现时以 `test_cli_command_tables` 现有的 `job_file` 内省枚举为准；与上表有出入时先停下核对，不要自行归类。
- **门的行为**：对受限命令，谓词命中即在分派之前以 `UserInputError`（退出码 2）拒绝。这时还没有写盘，也没有调用任何 provider。放行后按第 3 节重新绑定；命令带 `--check` 时只判定、不重新绑定（第二轮 H3）。
- **`load_job` 失败时，门不出声**，交给命令自己报原本的错（第二轮 L3）。
- **原子 `burn` / `preview` 的豁免**：只有 `--media` 解析后指向的不是身份里的 `path`（旧 Job 为 `job.input`）时才豁免（第二轮 M2）。`--media <原路径>` 照样受限，不能用来绕过。
- `translation_source_media` 里不放这道判定。
- `continue` / `resume` / `rebuild-source` 同时在两表之一表态（受限）。它们自己的入口判定保留，因为批处理不经 CLI。门先命中、先拒绝，文案逐字相同。

## 不做的事

- **不做「接受新文件、在原 Job 里重来」**：要失效几乎全部产物、复位 stage，再重跑 ASR 和付费翻译，结果与新建 Job 等价，却要维护一套「半换半留」的状态机。新建 Job 零新增面。
- **不让 `DERIVES_FROM` 里声明却从未生效的 `MEDIA_INFO` 派生边开始生效**。
- **以下登记为残留，写进 HANDOFF**：
  - 远程 Job 站点内容变了又被重新下载（推断）；
  - 用 `--burn-media` 的 Job，烧录媒体被原位替换后，场景 (d) 照旧发生（修 M2）；
  - 外部 `--subtitles` 文件被原位替换（修 L5）；
  - 旧 Job 只能按 size 证伪；带 v2 proof 的旧烧录 Job 可以用 proof 里的身份做更强的基线（修 L6），本方案不做，保持实现简单；
  - `rebuild-source` 在「`media_info` 失效、`normalized_audio` 有效」时会给当前文件补登身份，同时复用旧文件的音频；只在旧 Job 同 size 替换时可达（第二轮 L2）。**更正（2026-12-13）**：旧 Job 的 size 证伪以 `media_info` 有效为前提，而这条路径恰恰发生在 `media_info` 失效时，所以并不限于同 size 替换，见 [STATUS_TRANSCRIPTION_LEG_PLAN.md](STATUS_TRANSCRIPTION_LEG_PLAN.md) 与 RECOVERY「本地源媒体身份」的已知残留；
  - 计划为空时 `continue` 的 QA 引导与确认收尾两段工作不在新判定里，换源后与 `status` 给的原因不同（第三轮 R3-L1）；
  - 旧 Job 的源在烧录之前就被同 size 替换过时，relink 按 proof 建的身份绑定的是替换后的内容（第三轮 R3-L4）；
  - 源没换时 (c′) 场景 `status` 报 complete 而 `continue` 会修转写腿，属既有不一致（第二轮 H1 附带）；
  - 调研附带发现：本地 Job 删掉 `media.json` 和源 SRT 后，`continue` 失败，失败后打印的恢复建议却仍是「complete / verify」。

## 需要你决定的事（第二轮 M8 补全）

下面八项都按「推荐」写进了方案；你不同意的，指出编号即可。

1. **约束 9 的第二处例外**：用 `{size, mtime_ns, ctime_ns, ino}` 四项全同作为「未变化」的快路径。推荐：批准。
   - 替代一：不批快路径，`status` 每次都整读源视频。
   - 替代二：`status` 完全不做源检查，只拦写命令。代价是 `status` 会推荐一条必然被拒的 `continue`，违反「不推荐必然失败的命令」这条既有契约。
   - 例外强度与文件系统有关：
     - APFS 上很强（已实测）；
     - ext4 按 POSIX 推断同样很强，未实测，由 CI 的 Linux 侧测试 9 实测；
     - FAT 上退化为「size + 2 秒粒度的 mtime + 改名才变的 ino」（已实测）；
     - exFAT、SMB 未实测，存疑。
2. **已完成的 Job 换源后，`status` 保持 complete、只加注**，批处理照旧复用。推荐：批准。不批的话，就要改写 `batch.py` 的既有原则，接受这类条目永远失败。
3. **撤销 PR-b 一条未发布的承诺**：CHANGELOG 第 17 行写着「同一路径换上带音轨的文件后 resume/continue 不会被旧探测误拦」，本方案之后这样做会被拒绝。推荐：撤销并改写。
4. **还在 `awaiting_input` 的 Job 换源后改判 `manual_fix`**。退出码随之变化：
   - 批处理带 `--fail-on-waiting` 时，从 10 变成 6；不带时，从 0 变成 6；
   - 单个 Job 的 `continue` 从 0 变成 2。

   推荐：接受；它已经不能按 Agent 协议推进。
5. **`rebuild-source` 换源后统一拒绝**，不允许在旧 Job 上对新文件重建。推荐：接受；新文件请新建 Job。
6. **`run` 多整读一遍源文件**，用来算 SHA-256；带 `--subtitles` 的 Job 原本不整读。推荐：接受；实施记录写明实测耗时。
7. **元数据变动之后，`status` 每次都整读源文件，直到下一次重新绑定**：比如源文件被 Finder 或 QuickTime 打开、写了 `xattr` 之后。
   - 会重新绑定的只有 `continue`、`resume`、`rebuild-source`、`batch-continue` 和 PR2 的受限命令；
   - 豁免的写命令、带 `--check` 的命令，以及 PR1 合并后、PR2 合并前的原子命令都不会。

   推荐：接受。
8. **PR1 合并、PR2 未合并期间，原子命令仍按旧状态运行**（第三轮建议补充）。推荐：接受空窗，PR2 紧接着做；或者两个 PR 都合并后再一起发版，这样发布出去的版本里没有空窗。

## 最脆弱的假设

**ctime 无法被普通用户伪造。** 快路径的强度建立在它之上。POSIX 规定写入与元数据变更都会更新 ctime，`utime` / `touch` 不能设置它。

第二轮审查的实测：

- **APFS**：凡是 ino 变化的操作，ctime 也必然一起变，包括 `mv` 覆盖、`rm` 后 `cp -p`、编辑器原子保存、`cp -c` 克隆、ditto。在 APFS 上「四项全同」等价于「登记之后没被写过、没被换掉」。
- **FAT32**：ctime 恒等于 mtime，mtime 粒度 2 秒；`rm` 后 `cp -p` 会复用 ino，只有改名覆盖才改 ino。快路径退化为「size + 2 秒粒度的 mtime + 改名才变的 ino」，仍不弱于烧录指纹的既有例外。
- **exFAT、SMB 等网络盘**：未实测，存疑，写进 RECOVERY。
- **Linux 的 ext4 / tmpfs**：按 POSIX 推断，CI 的 Linux 侧由测试 9 实测。

失效的后果是退回到与烧录指纹例外同等的强度，不会比现状更差。

**第二个假设：`workflow_has_pending_work` 为假，等于「`continue` 没有工作要做、不会消费源」。** 它照抄 `continue_workflow` 自己的分支条件，而且 `continue_workflow` 也改用它，两边不会再分叉。测试 4 用两种 Job 钉住：complete Job 换源后 `continue` 零写盘、零 provider 调用；(c′) 换源后 `status` 与 `continue` 都判为还有工作并拒绝。

## 改动面

**PR1**：

- 源码 7 个：`pipeline/common.py`（谓词、重新绑定）、`pipeline/__init__.py`、`transcription/local.py`、`transcription/resume.py`、`workflow.py`（`workflow_has_pending_work`、`continue` 入口、`relink-source-media`）、`recovery.py`、`batch.py`（条目分类前重新绑定）。
- 测试 4 个：新文件，E16 A 组测试，PR-b 复核测试，`test_workflow.py` 身份清单。

**PR2**：

- 源码 1 个：`cli.py`。
- 测试 2 个：`test_cli_command_tables.py`，以及新文件或 PR1 测试文件的扩展。

**协议面**：

- `job.json` 的 `config` 新增 `local_source_identity`，不进 provider 协议快照，验证时跑快照测试确认 golden 不变。
- 无新事件、无新 artifact、无 CLI 参数变化。
- 用户可见的行为变化写进 CHANGELOG 与 README：
  - 原位换源文件后，还有工作要做的 `continue`、`resume`、`rebuild-source`、PR2 的受限原子命令都以退出码 2 拒绝；
  - `status` 归 `manual_fix`，已完成的 Job 则保持 complete 并加注；
  - `run` 多一次源文件哈希。

## 测试

标「红」的用例在旧代码上应当失败。媒体由 `make_lavfi_media` 现造，ffprobe 真跑。ASR 与翻译一律用带用户字幕的 Job 绕开，或替换成「被调用即失败」。

**PR1：**

1. **登记**：本地 `run` 之后，身份六项与 `stat`、`file_checksum` 一致（红）；远程 Job、纯字幕 Job 不写身份；哈希期间修改文件会报错（替换 `file_checksum`，在它里面改写文件）。
2. **谓词单测**：
   - 未变化 → None；
   - 换成不同大小的文件 → 命中，且哈希调用次数为 0；
   - 同大小、不同内容 → 命中；
   - 只 `touch -m`（mtime、ctime 变了，内容相同）→ None；
   - `cp` 回同样内容（ino、ctime 变了）→ None；
   - 源文件缺失 → None；
   - 远程 Job、纯字幕 Job → None；
   - 旧 Job：`size_bytes` 不同 → 命中，相同 → None，`path` 不等于 `job.input` → None，`size_bytes` 为 bool → None；
   - 身份格式不对 → 按旧 Job 处理。
3. **重新绑定**：`touch` 之后跑一次 `continue`，身份的元数据四项被改写、`sha256` 不变；第二次 `continue` 的哈希调用次数为 0。`status` 不改写 `job.json`（字节不变）。
4. **`status` / `continue`**：
   - (c) 不烧录的完成 Job 换源：`status` 仍是 complete，原因带注；`continue` 照旧 complete，零写盘、零 provider 调用（钉住第二个假设）；
   - (c′)：`status` 为 `manual_fix`（`base` 是 complete，但 `workflow_has_pending_work` 为真），`continue` 以退出码 2 拒绝，`job.json` 字节不变（红）；
  - `awaiting_input` 的 Job 换源：改判后的计划里不残留 apply 命令，白名单六个字段为空，`current_stage` 等状态字段保留；
  - 缺 `source_strategy` 的旧完成态 Job 换源：`status` 是 complete 加注，不是 `manual_fix`（钉住 R3-H1 的守卫）；
  - 有翻译剩余步骤、源没换的 Job 跑 `continue`：`resume_job` 不被调用（钉住 R3-H1 的复用范围）；
   - (d) 烧录 Job 换源：`status` 为 `manual_fix`，不再是 retryable（红）；`continue` 拒绝，不重烧（红）；
   - (a)：源变化先于无声分支；
   - 放回原文件 → 回到原来的计划。
5. **`resume` / `rebuild-source`**：换源后拒绝，零写盘（替换调用点名字，并配一个对照用例）（红）。
6. **`relink-source-media`**：之后旧路径出现无关文件，完成态仍是 complete，不带注；新路径的文件被换掉才命中（红）。
7. **批处理**：complete 条目换源后照旧复用，原因带注；未完成条目换源后标成 failed，原因带根因（红）。
8. **E16 A 组与 PR-b 用例**：按第 7 节调整。
9. **ctime 先验仪器**：`touch -m -d` 之后，`st_ctime_ns` 发生变化。这条钉的是平台假设，不是代码；它在 CI 的 Linux 与 macOS 上各跑一次。
10. **快路径的伪造 stat 单测**：用伪造的 `os.stat_result` 分别只改 ctime、只改 ino，断言都落到哈希。这两项用真实文件操作杀不死，因为在 APFS 上 ino 变时 ctime 必然一起变。
11. **重新绑定的时机**：`continue` 被 T7 或 E16 拒绝时，`job.json` 字节不变，即拒绝时不重新绑定；`batch-continue` 之后 complete 条目的身份元数据已更新；`apply --check` 之后 `job.json` 字节不变（PR2）。
12. **relink 同步**：`--burn-media` Job 被 relink 之后身份不变；旧 Job relink 之后按 proof 新建身份；relink 到副本后原位替换原文件，`resume` 被 R3-M1 那一道拒绝。

**PR2：**

13. **命令表守卫**：每个接收既有 Job 的子命令必须在受限表或豁免表之一表态。
14. **门的行为**：
    - 换源后，`translate --provider agent`、`prepare-translation`、`import-translation`、源文修订 apply、`resegment`、`acknowledge-translation-review`、默认媒体的 `burn` 与 `preview` 都以退出码 2 拒绝；`job.json` 字节不变，provider 调用次数为 0（红）。
    - `--media` 指向别的文件时，`burn` 不拦；`--media` 指向原路径时照样拦。
    - 豁免命令（如 `verify`）照常运行。
    - `load_job` 失败时，报的是命令原本的错。

**变异验证**（每一种至少让一条测试变红）：

- `status` 不区分 complete，一律改判；
- 删掉 `status` 的判定；
- `continue` 不看剩余步骤，一律拒绝；
- 删掉 `continue` / `resume` / `rebuild-source` 的判定（逐个）；
- 快路径去掉 ctime 或 ino；
- size 不同时仍哈希；
- 不重新绑定；
- `status` 也重新绑定；
- relink 不同步身份；
- 删掉旧 Job 的 size 证伪；
- `run` 不写身份；
- 重新绑定挪到 E16 / T7 拒绝之前；`--check` 也重新绑定；`batch-continue` 不重新绑定；
- `status` 改判时不清空命令字段；
- `workflow_has_pending_work` 只看 `plan_advance_steps`；
- `transcription_leg_needs_repair` 去掉 `"source_strategy" in job.config` 守卫；
- `continue_workflow` 的推进逻辑改用 `workflow_has_pending_work`；
- 去掉 `resume` 入口对 `job.input` 的额外比对；
- relink 不校验 `identity.sha256 == proof` 就同步；
- PR2：删掉门；把某个命令从两表中删除；`--media` 豁免改成「只要传了就豁免」。

## 验证命令

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

另外在 scratchpad 用真实 CLI 复跑场景 (a)、(c)、(c′)、(d)、(g) 与 relink 场景，并实测一个约 1 GB 的 lavfi 文件，记录 `run` 多出来的哈希耗时。

## 文档（各 PR 的代码审查通过后更新）

- **`docs/RECOVERY.md`**：
  - 新增「本地源媒体身份」小节：谓词、各入口、`status` 的位置、complete 加注、重新绑定、已知例外；
  - 「一处已知例外」一节补上第二处例外，并改写第 296 行「没有可比对的基线」；
  - 改写「status 的成本边界」；
  - 同步 E16 小节第 367 行。
- **`AGENTS.md`**：
  - 代码结构表的 `common` 谓词清单；
  - 约束 9 后补一句本地源身份的快路径例外；
  - CLI 语义里 `continue` / `resume` / `rebuild-source` / `status` / `relink-source-media` 各补一句（PR2 再补命令门与两张表）；
  - `WorkflowReusesPipelineHelpersTest` 清单。
- **其他**：`README.md`、`skills/video-translate/SKILL.md`、`docs/ARCHITECTURE.md`、`CHANGELOG.md`（含第 17 行的改写）、`docs/E16_SILENT_DOWNLOAD_PLAN.md:68`、`HANDOFF.md`（残留①移除，补上新登记的残留）、E16 A 组方案与发现清单的状态回填。

## 第一轮对抗审查修订记录

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| B1 | 在 `translation_source_media` 拦截：拦不全、先付费、拦下时已写盘 | 改为 PR2 的 CLI 命令入口门，加两张表和守卫测试；`translation_source_media` 不放判定 |
| H1 | 重分段、源文修订直接读 `media_info`，覆盖表漏了 | 由 PR2 的命令门覆盖 |
| H2 | 已完成条目改判 failed，违背批处理原则 | `status` 对 complete 只加注；`continue` 只在有剩余步骤时拒绝 |
| H3 | 稳态哈希、成本边界说法不准 | 会写盘的入口在内容未变时重新绑定；改写成本边界一节 |
| M1 | relink 之后旧路径出现无关文件会误报 | 身份记 `path`，relink 时同步改写 |
| M2 | `--burn-media` 原位替换未登记 | 登记为残留 |
| M3 | 「放回原文件后可以继续」在三种情形下不对 | 改为「放回原文件后重新运行 xvt status」 |
| M4 | 约束 9 第二处例外需要批准 | 快路径收窄为四项全同，列入「需要你决定的事」 |
| M5 | 改动面低估 | 拆成 PR1 / PR2，补上 `pipeline/__init__.py` |
| M6 | 复核成了近乎死代码，同步清单有遗漏 | 照实改写 docstring；用例按 5 字节构造；补齐三处文档 |
| L1 | 键名与 v2 proof 的字段撞名 | 改名为 `local_source_identity` |
| L2 | 身份与 `media_info` 分开落盘，存在 TOCTOU | 同一次 `save_job`，哈希前后各 `stat` 一次 |
| L3 | int 校验没排除 bool，旧 Job 证伪缺 path 护栏 | 两处都补上 |
| L4 | 带字幕的 Job 本来不整读源文件 | 实施记录如实写 |
| L5 | 外部 `--subtitles` 文件被替换是同类缺口 | 登记为残留 |
| L6 | 旧烧录 Job 可以用 v2 proof 做基线 | 登记为残留，本方案不做 |

## 第二轮对抗审查修订记录

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| H1 | 只看 `plan_advance_steps` 判「没有工作」，漏了转写腿修复 | 新增唯一判定 `workflow_has_pending_work`，`continue_workflow` 也改用它；(c′) 的既有不一致登记进 HANDOFF |
| H2 | relink 会把 `--burn-media` Job 的身份写坏 | 只在 `identity.sha256 == proof` 时同步 |
| H3 | `--check` 下重新绑定会在锁外写 `job.json` | `--check` 只判定、不重新绑定 |
| M1 | 没有身份的旧 Job relink 后仍会误报 | relink 前烧录媒体就是 `job.input` 时，按 proof 新建身份 |
| M2 | `--media <原路径>` 能绕过门 | 只有解析后指向别的文件才豁免 |
| M3 | `status` 外层的实现细节不清 | 用 `dataclasses.replace`、清空命令字段、写在记忆化作用域内 |
| M4 | 批处理与只看 `status` 的 Job 拿不到重新绑定 | `batch-continue` 分类前重新绑定；只看 `status` 的成本交用户决定 |
| M5 | ctime / ino 的实测与变异 | 写进假设；伪造 stat 单测负责杀变异；ctime 用例改作先验仪器 |
| M6 | PR1 的独立性说过头 | 如实写明两条组合路径要等 PR2 |
| M7 | 重新绑定破坏「拒绝时不改 Job」 | 全部拒绝放行之后才重新绑定 |
| M8 | 漏了应交用户决定的事 | 「需要你决定的事」补到七条 |
| L1 | `acknowledge-translation-review` 没表态 | 归受限 |
| L2 | rebuild-source 补登身份时可能复用旧音频 | 登记为残留（当时写「只在旧 Job 同 size 替换时可达」，2026-12-13 更正为不限同 size，见上文更正注记） |
| L3 | `load_job` 失败时门会盖掉原本的报错 | 门不出声，交给命令自己报错 |
| L4 | 加注与 degraded 文案拼接 | 实现时检查是否通顺 |

## 第三轮对抗审查修订记录

结论：没有阻断，路线已收敛；按下表改完即可进入开发，不必再开一整轮审查。代码审查时把 R3-H1 列为必查项。

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| R3-H1 | 判定抄漏了 `source_strategy` 守卫；`continue_workflow` 复用范围写宽 | 拆成 `transcription_leg_needs_repair`（逐字照抄，`continue_workflow` 只用它）与 `workflow_has_pending_work`（只给 `status` 与源变化门用）；补两条测试 |
| R3-M1 | relink 到副本后，转写腿读的原文件失去保护 | `resume` / `rebuild-source` 入口额外比对 `job.input` 的内容 |
| R3-M2 | 改判时清空的字段过宽 | 改为六个字段的白名单，保留状态字段 |
| R3-M3 | PR1 的空窗描述不实 | 如实写明 apply 会产生按旧画幅算的产物，以及全部原子命令的空窗；列入决定第 8 条 |
| R3-L1 | 计划为空时的两段工作不在判定里 | 登记为残留 |
| R3-L2 | 批处理重新绑定与第 3 节规则字面冲突 | 写成明确例外 |
| R3-L3 | 重新绑定时会把源读两遍 | 交接哈希结果或记忆化 |
| R3-L4 | relink 按 proof 建身份的边角 | 登记为残留 |
| 决定 1、4、7 | 措辞不准 | 按审查意见改写；补第 8 条 |

## PR1 实施记录（2026-12-12）

**落地范围**：源码 7 个（`pipeline/common.py`、`pipeline/__init__.py`、`transcription/local.py`、`transcription/resume.py`、`workflow.py`、`recovery.py`、`batch.py`），测试 4 个（新文件 `tests/test_local_source_identity.py` 51 例，`test_pipeline_transcription.py`、`test_silent_source_status.py`、`test_workflow.py` 调整），共 11 个文件，超过 AGENTS 第 2 条的 10 个，已获用户接受。`job.json` 的 `config` 新增 `local_source_identity`；无新事件、无新 artifact、无 CLI 参数变化，provider 协议快照零 diff。契约见 [恢复与回填契约](RECOVERY.md#本地源媒体身份)。

### 与方案的偏差（以代码为准）

| 方案 | 实施 | 原因 |
| --- | --- | --- |
| 谓词 `local_source_media_changed(job) -> str \| None` | `local_source_media_check(job) -> LocalSourceCheck`（`reason` / `path` / `rebind`）；旧名已删 | 第 3 段判定内容相同时，把哈希**之前**那次 `stat` 交给重新绑定，改写前再 `stat` 一次比对，不读第二遍源文件（R3-L3） |
| `resume` / `rebuild-source` 入口额外比对 `job.input` | 独立函数 `transcription_source_media_check` | 只给这两个入口用，`status` / `continue` 不受影响 |
| 登记时哈希前后各 `stat` 一次 | `local_source_identity_record(path, stat_before=…)`：第一次 `stat` 取在 `probe_media` **之前**，探测与哈希都在两次 `stat` 之间；`rebuild-source` 补登同此 | 代码审查 L2：只括住哈希时，探测与哈希之间换文件会让 `media.json` 与身份描述不同的文件 |
| 未定 | 另有 `registered_local_source_identity`（格式校验）、`local_source_stat`、常量 `LOCAL_SOURCE_IDENTITY_KEY` | 各消费方共用，`WorkflowReusesPipelineHelpersTest` 按 workflow / batch / resume / local 四个消费方逐名钉住 |
| 旧 Job 的 size 证伪只带 `path == job.input` 护栏 | 另加：workflow `burn_media` 有值且解析后不等于 `job.input` 时不证伪 | 代码审查 L3：本改动之前做过 `relink-source-media` 的旧 Job，`job.input` 上可能是无关文件，会误报。代价见残留 N2 |
| 第 3 段读文件失败未规定 | 读不了（`OSError`）判未变化，`transcription_source_media_check` 同口径；重新绑定遇 `OSError` 静默返回 | 代码审查 L1：原实现在 `chmod 000` 的源上让 `status` 崩溃、批处理把已完成条目改判失败。fail open 的代价见残留 N1 |
| `rebuild-source` 重新探测时登记身份 | 已有身份时不再整读，只做重新绑定；没有身份的旧 Job 补登 | 入口判定已证明内容与身份相同 |
| `relink-source-media` 写身份 | 写身份前后也各 `stat` 一次，不一致拒绝 | 与登记同一 TOCTOU 口径；代码审查 L4 补了测试，并删掉谓词里与重新绑定重复的哈希后 `stat` |
| 判定位置 | `resume` 的源变化判定排在 T7 之前；`rebuild-source` 在「纯字幕 Job 不支持」之后、其余校验与 E16 A 组无声拒绝之前；`continue` 的判定与 `workflow_has_pending_work` 在同一个只读记忆化作用域里算 | 代码审查 L5：烧录 Job 的指纹回退会再哈希源文件，不共用作用域会读两遍 |

### 审查与验证

- **方案**：三轮独立对抗审查，修订记录见上。
- **代码第一轮**：M1（`rebuild-source` 补登身份没有测试）、L1–L5（见上表）与一组无生产调用方的公共名（`local_source_media_changed`、`LocalSourceCheck` 的 re-export）全部修复。
- **代码第二轮**：无阻断。N1（不可读源 fail open）选择**维持 fail open**，改正了 docstring 里「真要消费源的命令会在读文件时照常报错」这句不准确的说法，登记为残留；N2（旧 `--burn-media` Job 的 size 证伪被护栏关掉）登记为残留；N3（`transcription_source_media_check` 的 `OSError` 捕获没有测试，变异存活）补了测试。
- **变异**：首轮 23 项、修复轮 11 项、N3 1 项，全部杀死。
- **测试**：全量见 HANDOFF 当前快照。
- **耗时实测**：1 GB 文件热缓存下 `run` 多约 0.33 秒（冷读未测）。

### 新增残留（在「不做的事」之外）

- **N1：不可读源 fail open**。「同 size 替换、且替换后不可读」会漏判；`continue` 的翻译与字幕 QA 步骤不读源文件，漏判时可能先推进（甚至付费翻译），到转写或烧录读文件时才失败。审查者倾向按调用方区分（`status` 加注「无法核验」、写命令 fail closed），用户选择维持现状。
- **N2：旧的 `--burn-media` Job 不再被 size 证伪**。上表 L3 护栏在用户一开始就显式 `--burn-media X` 时同样成立，单靠 config 区分不出「relink 搬走的」与「一开始就是另一个文件」。典型是本地纯音频 Job 配视频烧录：没有身份的这类旧 Job，`job.input` 被换成大小不同的文件后不再被证伪。
- **批处理两遍读**：`batch-continue` 遇「同 size 换了内容」时，重新绑定判定一次、`status` 分类再判一次，各整读一遍源文件（性能残留，结论正确）。

### PR2 之前的空窗

PR1 合并、PR2 未合并期间，全部原子命令按旧状态运行，不做源检查（「需要你决定的事」第 8 条，用户已接受；推荐两个 PR 连续做，或都合并后再一起发版）。**已关闭**：PR2 于 2026-12-13 按 [CLI 命令入口门方案](LOCAL_SOURCE_CLI_GATE_PLAN.md) 实施，两个 PR 都在同一个未发布版本里。
