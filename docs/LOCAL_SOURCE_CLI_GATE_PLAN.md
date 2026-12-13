# 本地源媒体身份 PR2 方案：CLI 命令入口门

状态：**已实施**（2026-12-13）。第三稿经两轮对抗审查后获批，「需要你决定的事」6 项全部按推荐批准；代码审查无高 / 中问题。实施与方案的偏差见文末「实施记录」，以那里为准。

本方案是 [本地源媒体身份方案](LOCAL_SOURCE_IDENTITY_PLAN.md) 的 PR2，取代其中「PR2：CLI 命令入口门」一节。原节在 PR1 落地后有两处不再成立，见下文「为什么重写」。PR1 已合并（#177）。

调研于 2026-12-13 完成。调研方用一个只在测试进程里生效的原型门（替换 `cli._hold_execution_locks`）跑了全量 pytest。

## 问题与目标

PR1 给 `continue` / `resume` / `rebuild-source` / 批处理 / `status` 加了源身份判定，但**原子命令**仍按旧状态运行。调研实测，换源之后下面三个命令都返回 0 并改写了 `job.json`：

- `translate --provider agent`
- `burn --software`（换成更长的源后仍然出片）
- `import-translation`

（`build-translation-context` 同样照常运行，但它只产出不进任何指纹与 QA 的候选包，本方案将它豁免，见「需要你决定的事」第 2 条。）

另有两条组合路径会先写盘、再被 `continue_workflow` 拒绝：

- `continue --acknowledge-*` 先写确认记录（`cli.py:2299` / `:2303`），到 `:2306` 才进入 `continue_workflow`；
- `apply --continue` 先分派路由命令写盘（`:3110`），再进入 `_cmd_continue`（`:3120`）。

**目标**：会消费源媒体或派生状态的原子命令，在源已变化时于**分派之前**以退出码 2 拒绝：零写盘，零 provider 调用。与 `status` 的说法一致，并由守卫测试强制每个接收 Job 的命令表态。

**非目标**：

- 不改 PR1 已落地的 `continue` / `resume` / `rebuild-source` / 批处理语义；
- 不处理 PR1 登记的残留（不可读源 fail open、旧 `--burn-media` Job、远程站点内容变化等）。

## 为什么重写原 PR2 节

调研方的原型按原节实现，全量 pytest **2 failed / 1479 passed**，红的两条都在 PR1 的测试里：

1. **`continue` 放进门，推翻了 PR1 的完成态语义**。PR1 规定：已完成、没有剩余工作的 Job 换源后，`continue` 照旧返回 complete（`workflow.py:1925-1928`，判定用 `workflow_has_pending_work`）。CLI 门不看剩余工作，直接拒绝（`test_local_source_identity.py:535` 红）。
2. **「门放行后重新绑定」违反 PR1 的 M7**，即「拒绝时 Job 一个字节都不改」。门在命令内部的拒绝判定（T7、E16 等）之前就 `save_job`，`continue` 随后被 T7 拒绝时，`job.json` 已经变了（`:643` 红）。这对所有受限命令都成立：门看不到命令内部还有哪些拒绝。

## 方案

### 1. 三张表，守卫测试强制每个接收 Job 的命令表态

`build_parser` 内省出 28 条带 `job_file` 的命令（`tests/test_cli_command_tables.py:123` 的 `_commands_with_dest("job_file")`）。分成三张互不相交、并集等于全集的表：

**`_SOURCE_IDENTITY_SELF_GUARDED_COMMANDS`**：命令自己在正确的位置判定，门不重复判定。

- `continue`：PR1 的门，只在有剩余工作时拒绝；
- `resume`、`rebuild-source`：PR1 的门，用更严的 `transcription_source_media_check`，额外核对 `job.input`。

不进门的理由：门只能用一个判定、在命令内部的拒绝判定之前运行，复刻不了这三个命令各自的语义（完成态放行、额外核对 `job.input`、在 E16 / T7 之后才重新绑定）。

**`_SOURCE_IDENTITY_GATED_COMMANDS`**：由门在分派之前判定，共 17 条：

| 命令 | 消费什么 |
| --- | --- |
| `apply`（全部路由，含 `--continue`） | 回填后走 QA 与渲染 |
| `apply-translation`、`import-translation` | 同上 |
| `prepare-translation`、`translate` | 翻译源自旧源 cue，`translate` 会调 provider |
| `polish-translation`、`apply-polish-translation`、`apply-semantic-review` | 调 provider，或走 QA |
| `retranslate-cues`、`apply-cue-retranslation` | 同上 |
| `apply-translation-review-fixes`、`apply-source-review-fixes` | 修订预检读 `media_info` |
| `resegment-translation` | 直接读 `media_info` 画幅（`resegment.py:56-75`） |
| `set-max-resolution` | 经 `translation_source_media` 取源画幅 |
| `acknowledge-translation-review` | 原子 Job 上会走 finalize，读 `media_info` |
| `burn`、`preview` | 烧录的时间轴来自旧源 |

`apply-source-review-fixes` 的 parser 没有 `--check`，只能经 `apply --check` 的路由副本到达。

**`_SOURCE_IDENTITY_EXEMPT_COMMANDS`**：不判定，共 8 条：

- 只读：`status`、`verify`；
- 只摘登记、不消费源：`drop-imported-translation`、`drop-source-revisions`；
- 自身按内容 checksum 校验：`relink-burned-output`、`relink-source-media`；
- 只产出候选、不进任何指纹与 QA：`build-translation-context`；
- 只读 `source_cues`、只写一份 review 模板、不写 `job.json`、不读 `media_info`：`prepare-source-review`（`revision.py:103-166`），见下面的调整说明。

三张表合计 3 + 17 + 8 = 28，等于内省全集。原方案是受限 21 条、豁免 7 条：`continue` / `resume` / `rebuild-source` 三条挪进自守表，`prepare-source-review` 挪进豁免表。实现时以内省全集为准，三张表的条目数写进测试。

> 对原方案归类的调整（调研依据）：`prepare-source-review` 从受限改为豁免。它产出的是一份待用户编辑的模板，随后真正写盘的 `apply-source-review-fixes` 仍在受限表里。`continue` / `resume` / `rebuild-source` 从受限改为自守。

**守卫测试**（`tests/test_cli_command_tables.py`，照 `:150-161` 的等值断言写）：

- 三表两两不相交，并集等于 `_commands_with_dest("job_file")`；
- 三张表的条目数分别为 3 / 17 / 8；
- 新增命令漏表态时测试变红。

文件开头 docstring 写着「四份命令表」，要同步改为七份。

### 2. 门：判定位置与行为

新函数 `_enforce_local_source_identity(parsed)`，在 `_execute` 里 `_hold_execution_locks(parsed)` 之后、`_run_command(parsed)` 之前调用（`cli.py:3284-3285`）：

1. 命令不在受限表 → 直接返回。
2. `burn` / `preview` 的 `--media` **按真值**判断（与 `burnin.py:534` 的 `if media:` 同口径；`--media ""` 视为没给）。给了时，用 `os.path.samefile` 与身份 `path`（没有身份的旧 Job 用 `job.input`）比较：**是同一个文件**（含大小写不同的路径、硬链接、符号链接、`~`）就照样判定；**确定不是同一个文件**才豁免。`samefile` 抛 `OSError`（例如 `--media` 指向的文件不存在）时**不豁免**、照常判定（fail closed，第二轮 N1：豁免后 `burn` 自己报错时，`burnin.py:674` 的 `except Exception` 会把 RENDER 记成 failed 写进 `job.json`）。第一轮 M1 实测 `resolve()` 字符串比较被大小写、硬链接、空串三种写法绕过，第二轮实测新判断把这三种与符号链接都拦住了。
   - `samefile` 判的是「同一个文件」，不是「同样的内容」：把换掉的文件复制一份再传给 `--media` 会被豁免，与 PR1 方案 M2 的语义一致（显式选别的文件即用户的选择），RECOVERY 里写一句（第二轮 L1）。
   - 只比较显式的 `--media`，不解析 `burn_media` / `source_video` 那条选择链。
   - 没给 `--media` 时一律判定。哪怕持久化的 `burn_media` 是另一个文件（`--burn-media X` 的 Job），也照样判定：时间轴来自换掉的 `job.input`，fail closed，用户要绕过就显式传 `--media`。
   - 这样就不需要一个「最终烧录媒体」的单点解析。`preview`（`burnin.py:340-356`）与 `burn`（`:533-556`）各有一份解析，本 PR 不碰。
3. `load_job(parsed.job_file)` 失败时，门不出声、直接返回，交给命令自己报原本的错。捕获 `XvtError`、`OSError`、`ValueError`：第一轮审查用 14 种畸形 `job.json` 实测，只会抛这三类（L6）。
4. 远程 Job、纯字幕 Job：`local_source_media_check` 本身返回未变化，无需特判。
5. `check = local_source_media_check(job)`。命中时，先调一次 `_event_sink(parsed)` 建好 sink，再抛 `UserInputError(check.reason)`。这样失败输出与 PR1 拒绝 `continue` 时一致：人读模式有任务文件与恢复建议，JSONL 的 `cli_failed` 带 `recovery_plan`（`status` 给的是 `manual_fix`）。
   - `set-max-resolution` 没有 `--events-jsonl`，调 `_event_sink` 已实测安全；被拒时输出变成中文的「任务失败」格式（L7），与其他命令一致。
   - `preview` 在 `:3334` 被硬性排除恢复计划，被门拒绝时没有导航，与它现有的其他失败一致，不改。
   - 恢复计划不一定是 `manual_fix`：已完成的 Job 换源后被原子命令拒绝时，`status` 给的是 complete 加注（PR1 的语义），`recovery_plan` 也就是 complete 加 `xvt verify`（L2）。门的原因文案已说明源被换了，两者不矛盾。
6. 门**只判定、不写盘**。判定严格只读，只做 stat 与哈希。

### 3. 重新绑定：命令正常返回、且命令自己写过 Job 之后

不在门里重新绑定（违反 M7）。改为在 `_execute` 里，`_run_command` **正常返回（没有抛异常）之后**才做：

- 条件同时满足：
  - 命令在受限表；
  - 未带 `--check`；
  - 正常返回，不看返回码：受限命令要么正常返回、要么抛异常，返回码只在 `--fail-on-waiting` 的等待态下才非 0，而等待态不是拒绝（第一轮 M4）；
  - 门的判定结果 `check.rebind` 不为 None，即第 3 段判定内容相同；
  - **命令自己改写过 `job.json`**：门里读一次 `job.json` 字节，命令返回后再比对，相同就不重新绑定（第一轮 M5）。只在可能重新绑定时（受限、未带 `--check`、`check.rebind` 不为 None）才读这份字节（第二轮 L2）。任何 `save_job` 都算写过（`updated_at` 会变），这是有意的：第二轮核实过，没有受限命令在 no-op 路径上调 `save_job`。这样 `set-max-resolution` 的「未写入」、`resegment-translation` 的「任务未改动」这类 no-op 承诺仍然逐字成立，重新绑定只搭命令自己那次写入的车。
- 做法：`rebind_local_source_identity(load_job(parsed.job_file), check)`。
  - 必须重新 `load_job`：命令可能已经改写了 Job，不能用门里那个旧对象覆盖。
  - 函数自己会再 `stat` 一次、与哈希之前的 stat 比较，不一致就放弃。命令执行期间源被改动过，就不会误绑。
- 这时命令已经成功、不会再有拒绝，M7 自然成立；仍持有命令取的 job 锁。
- 抛异常时不重新绑定；等待态正常返回时，只要命令写过 Job 就重新绑定，等待态是 Agent 协议的正常步骤，不是拒绝。
- 另在 `rebind_local_source_identity` 里加一行：身份元数据已与当前值相同时不写盘（L4），避免无谓写入。比较要用**改写前那次 `stat` 的结果**。`apply --continue` 路径下，`continue_workflow` 内部已经重新绑定过一次，外层随后的那次就靠这一行判定为已是最新、不再写盘（第二轮实测日志 `REBIND-NOOP`）。
- 收益：只用原子命令的用户，元数据漂移之后不会每条命令都整读一遍源文件。这兑现了 PR1 方案「需要你决定的事」第 7 条里「PR2 的受限命令会重新绑定」的说法。

### 4. `continue` 入口的三道拒绝合成一个函数，`--acknowledge-*` 写前先过（修第一轮 M2、M3）

`continue` 是自守命令，CLI 门不管它，但 `_cmd_continue` 会在进入 `continue_workflow` 之前先写确认记录（改 config、复位 stage，`review.py:204-262`）。而 `continue_workflow` 入口有**三道**拒绝都在确认记录之后才发生：本地源身份（`workflow.py:1925-1928`）、E16（`:1934`）、T7（`:1942`）。只补源身份一道是同一种缺陷只修了三分之一。

修法：

- 把这三道拒绝按原顺序抽成唯一函数 `continue_entry_check(job, config, job_file) -> LocalSourceCheck`，放在 `workflow.py`。`job_file` 由调用方传入 resolve 之后的路径，T7 文案里的路径与现在逐字相同；函数内部若改用 `get_job_file(job)`，Job 目录被搬走或经软链访问时文案会变（第二轮 L3）：
  - 源已变化且 `workflow_has_pending_work` 为真：抛 `UserInputError`；
  - E16：抛 `SourceAudioMissingError`；
  - T7：抛 `UserInputError`，文案不变；
  - 全部放行时返回本次的 `LocalSourceCheck`。
  - 源身份判定与剩余工作判定在同一个 `readonly_checksum_scope` 内。
- **返回 `LocalSourceCheck`**，不是 `str | None`：`continue_workflow` 随后的重新绑定（`:1945`）要复用它，否则源文件要读两遍（R3-L3），PR1「touch 后只读 1 次」的测试会红（第一轮 M2）。
- `continue_workflow` 在原来的 `try` 里改调它，三道拒绝的顺序、文案、异常类型逐字不变，事件序列（`workflow_started` → `workflow_failed`）也不变。完成态时返回的检查结果 `reason` 不为 None（源已换、但没有剩余工作），`continue_workflow` 里「`reason is None` 才重新绑定」那道守卫要保留。
- `_cmd_continue` 在写任何确认记录之前，带 `--acknowledge-*`、**且 Job 有 workflow 配置**时，先 `load_job`、调用它；抛错就直接失败，确认记录不写。第二轮核实：除这两处确认记录外，`_cmd_continue` 在进入 `continue_workflow` 之前没有别的写盘；确认只把字幕 QA 复位为 PENDING，不改变三道判定的输入，所以预判的结论与之后的判定等价。
- 没有 workflow 配置的原子 Job 跑 `continue --acknowledge-*`：**跳过预判，保持现状**，即先写确认记录、再报「没有 workflow」以退出码 2 失败（第二轮 N2）。字幕 QA 确认没有独立的原子命令，可能有人依赖这个副作用（推断）。列入「需要你决定的事」第 5 条。这时 `continue_workflow` 会再判一次，源文件可能多读一遍，只在带确认参数且元数据漂移时发生，接受。
- 不带确认参数时 `_cmd_continue` 不预判，事件序列与现在完全相同。带确认参数且被预判拒绝时，没有 `workflow_started` / `workflow_failed`，只有 `cli_failed`；这是一处事件序列变化，如实写进 CHANGELOG。

`apply --continue`：`apply` 在受限表，门在分派前就拦下，apply 那一半不会写盘。

### 5. 批处理

不经过 CLI，不受本 PR 影响：`batch.py:388` 直接调 `continue_workflow`，由 PR1 的门兜住。

## 需要你决定的事

1. **`burn` / `preview` 的 `--media` 豁免**：保留，改用 `samefile` 判断「是不是同一个文件」，堵住第一轮实测的三种绕过；`samefile` 出错时照常判定。推荐：保留。替代：取消豁免，换源后 `burn` / `preview` 一律拒绝；这推翻了 PR1 方案已批的决定，用户想用另一份视频烧录旧字幕时只能放回原文件或新建 Job。
2. **`prepare-source-review` 与 `build-translation-context` 豁免**：两者都读 `source_cues`（派生状态），按「消费派生状态就受限」这条字面判据应当受限（第一轮 L1）。豁免的理由：
   - 一个产出待编辑的模板，一个产出不进任何指纹与 QA 的候选包，都不会让错误状态进入交付物；
   - 随后真正写盘的 `apply-source-review-fixes` 仍受限。

   代价：换源后用户可能先白改一份模板，到 apply 时才被拒。推荐：豁免。这改动了 PR1 方案的归类（`prepare-source-review` 原为受限）。
3. **重新绑定只在命令自己写过 `job.json` 时发生**：no-op 命令（`set-max-resolution` 设成当前值、`resegment-translation` 无改动）的「未写入」承诺仍然成立；代价是只跑这类命令的用户，元数据漂移后每次都要整读源文件。推荐：接受。
4. **推翻 RECOVERY 记载的一处有意例外**：`docs/RECOVERY.md` 约第 183 行把「`continue --acknowledge-*` 的确认记录先于 T7 写入」记为有意的例外。本方案让 T7（以及源身份、E16）在写确认记录之前就拒绝，这个例外不再存在。推荐：接受，文档同步改写。
5. **原子 Job 上的 `continue --acknowledge-*`**：没有 workflow 配置时跳过预判，保持「先写确认记录、再报没有 workflow」的现状。推荐：保持现状。替代：提前拒绝，但可能有人依赖这个副作用来做字幕 QA 确认（推断）。
6. **JSONL 事件序列的一处变化**：带 `--acknowledge-*` 且被预判拒绝时，只有 `cli_failed`，没有 `workflow_started` / `workflow_failed`。推荐：接受，写进 CHANGELOG 与 `docs/EVENTS.md`。

## 不做的事

- 不统一 `preview` / `burn` 的最终媒体解析，见第 2 节第 2 条。
- `apply --continue` 在元数据漂移后会读两遍源（门一次、`continue_workflow` 一次），门拒绝后的失败路径（恢复计划）还会再哈希一次；只在元数据漂移时发生，接受（L4）。
- 不改 `preview` 失败时不给恢复计划的既有行为。
- 被拒绝的原子命令不发命令内部事件：门在命令之前拒绝，只有 `cli_failed`，与其他入口参数错误一致。`continue` 不带确认参数时事件序列不变，带确认参数且被预判拒绝时见第 4 节。
- PR1 登记的全部残留，照旧挂在 HANDOFF。

## 最脆弱的假设

**假设一：门之前没有任何写盘。** `_hold_execution_locks` 只取锁（会写 `.xvt.lock` 的 pid，既有行为，快照比对排除它，L3）；`_event_sink` 只建 sink，事件写到 stdout，不写 Job 目录（第一轮已实测 9 条命令字节不变）。实现时用全量受限命令的零写盘测试钉住，对整个 Job 目录做字节快照。

**假设二：「命令正常返回」等于「这次没有拒绝、可以安全重新绑定」。** 如果某个受限命令在内部拒绝了却正常返回，就会在拒绝之后改写 `job.json`，违反 M7。第一轮审查核对过：受限命令的拒绝都以异常出口。另加「命令自己写过 `job.json` 才重新绑定」一道，进一步缩小面：没写过的命令无论如何都不会被重新绑定。测试用一条已知会被内部拒绝的组合钉住，例如 `apply` 一份不合法的回填。

## 改动面

**源码 3 个**：

- `cli.py`：三张表、门、正常返回后重新绑定、`_cmd_continue` 的写前预判；
- `workflow.py`：抽出 `continue_entry_check`；
- `pipeline/common.py`：`rebind_local_source_identity` 在元数据已是最新时不写盘。

**测试 3 个**：`tests/test_cli_command_tables.py`、`tests/test_local_source_identity.py`（扩展）、`tests/test_workflow.py`。

代码加测试共 6 个文件；文档约 7 个，在审查通过后更新（L8）。参数化测试把门的位置绑定在 `_execute` 里、`_run_command` 之前，这是有意的约束：门挪进命令内部就是「拦截点放太深」。

**协议面**：无新事件、无新 artifact、无新参数，`job.json` 结构不变。用户可见的变化：换源后，受限原子命令以退出码 2 拒绝，`continue --acknowledge-*` 在写确认记录之前被拒。写进 CHANGELOG 与 README。

## 测试

标「红」的用例在旧代码上应当失败。夹具复用 `tests/test_local_source_identity.py` 的 `_Fixtures`、`_cli`、`_snapshot`、`_touch`、`_same_size_swap`、`_SourceHashCounter`、「被调用即失败」的打桩清单（`:551-558`），以及 `tests/test_recovery.py:2290` 的 `_agent_response`。

1. **命令表守卫**：三表不相交、并集等于全集、条目数 3 / 17 / 8；受限表 ⊆ `_JOB_MUTATING_COMMANDS`，保证重新绑定时一定持锁（L5）。
2. **门拒绝**：换源后以下命令退出码 2，Job 目录字节快照不变，provider 一被调用即失败（红）：
   - `translate --provider agent`、`prepare-translation`、`import-translation`、`apply`（含 `--continue`）、`resegment-translation`、`set-max-resolution`、`acknowledge-translation-review`；
   - `burn` 与 `preview`（未传 `--media`）。
3. **参数化覆盖**：受限表里每条命令，用最小参数跑一遍门，断言在分派前拒绝。替换 `_run_command`，断言调用次数为 0；不必让每条命令都能真的跑通。
4. **豁免与边界**：
   - `burn --media <别的文件>` 不拦；`--media <原路径>`、大小写不同的同一路径（大小写不敏感的文件系统上）、指向原文件的硬链接、`--media ""` 都照样拦（红，第一轮 M1 的三种绕过）；
   - 豁免命令（`verify`、`drop-*`、`relink-*`、`prepare-source-review`、`build-translation-context`）换源后照常运行；
   - `load_job` 失败时报的是命令原本的错；
   - 远程 Job、纯字幕 Job 不受影响。
5. **失败输出**：人读模式含任务文件与恢复建议；JSONL 的 `cli_failed` 带 `manual_fix` 的 `recovery_plan`。
6. **`--check`**：`apply --check` 在源未变化、只是 `touch` 过时照常放行，且 `job.json` 字节不变（不重新绑定）；源已变化时被拒绝。
7. **正常返回后重新绑定**：
   - `touch` 之后跑一次会写 Job 的受限原子命令（不调 provider 的，如 `prepare-translation`），身份元数据被改写、`sha256` 不变，**且命令自己的写入仍在**（钉住「重新 `load_job`、不复用旧对象」）；
   - 第二次同样的命令，源文件整读次数为 0；
   - 命令抛异常时不重新绑定；
   - no-op 命令（`set-max-resolution` 设成当前值）在 `touch` 之后跑，`job.json` 字节不变（第一轮 M5）；
   - 身份已是最新值时，`rebind_local_source_identity` 不写盘。
8. **假设二**：一条会被命令内部拒绝的受限命令，源只 `touch` 过，`job.json` 除命令自身既有的写入外不被重新绑定改写。
9. **`continue --acknowledge-*`**：
   - 有剩余工作的 Job 换源后，`continue --acknowledge-subtitle-review` 以退出码 2 拒绝，确认记录没写，Job 目录字节不变（红）；
   - T7 成立时同样在写确认记录之前拒绝（红）；E16 是远程 Job 的拒绝，构造同理，有现成夹具就补一条；
   - 完成态 Job 换源后照旧放行；
   - 打桩 `xvt.workflow.continue_entry_check` 让它抛错，断言 `continue_workflow` 与 `_cmd_continue` 都确实调用了它（不是对象身份比对，第一轮 M4）；
   - PR1「touch 后 `continue` 只读 1 次」的测试保持绿（钉住返回 `LocalSourceCheck` 供重新绑定复用）。
10. **PR1 回归**：`test_local_source_identity.py:535` 与 `:643` 保持绿。

**变异验证**（每一种至少让一条测试变红）：

- 删掉门；
- 门挪到 `_hold_execution_locks` 之前（测试在进程内先持有该 Job 的锁再跑受限命令：门在锁后时退出码 7，挪到锁前变成 2，第一轮 M4 已实测可杀）；
- 某条受限命令从表里删掉，或挪进豁免表；
- `--media` 豁免改成「只要传了就豁免」；
- 门里重新绑定；
- 命令没写过 `job.json` 也重新绑定；
- 带 `--check` 也重新绑定；
- 重新绑定复用门里的旧 Job 对象、不重新 `load_job`；
- `--media` 豁免改用字符串比较，或改用 `is not None` 判断；
- `_cmd_continue` 的写前预判删掉，或挪到写确认记录之后；
- `continue_entry_check` 只含源身份一道（去掉 E16 / T7）；
- `continue_entry_check` 改回返回 `str | None`；
- `continue` 挪进受限表；
- `load_job` 失败时门抛自己的错。

## 验证命令

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

另外在 scratchpad 用真实 CLI 复跑调研时的四个空窗命令：`translate --provider agent`、`burn --software`、`import-translation` 三条受限命令都以退出码 2 拒绝，`build-translation-context` 作为豁免照常运行（L8 措辞更正）。

## 文档（代码审查通过后更新）

- `docs/RECOVERY.md`「本地源媒体身份」一节：空窗小节改为门的说明，包括三张表、`--media` 豁免（含「同一个文件不是同样的内容」那句）、正常返回后重新绑定与 `--check`；约第 183 行「确认记录先于 T7 写入」的有意例外改写（第二轮 L4）。
- `AGENTS.md`：
  - CLI 语义补门与三张表，以及「新增接收 Job 的命令必须在三表之一表态」；
  - 代码结构表的 `cli.py` 与 `workflow.py` 行。
- `docs/EVENTS.md`：带确认参数被预判拒绝时的事件序列。
- `README.md`、`CHANGELOG.md`、`HANDOFF.md`（PR2 移出待办，空窗关闭）、`skills/video-translate/SKILL.md`。
- 方案文档：`docs/LOCAL_SOURCE_IDENTITY_PLAN.md` 的 PR2 节标注已被本文件取代；本文件回填实施记录。

## 第一轮对抗审查修订记录

结论：无阻断，修改后可进入开发。原型照第一稿实现，全量 pytest 1481 passed，PR1 的 `:535`、`:643` 都绿。

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| M1 | `--media` 豁免被大小写、硬链接、空串三种写法实测绕过 | 按真值判断，用 `samefile` 比较；补三条测试与变异；豁免与否列入「需要你决定的事」第 1 条 |
| M2 | 抽出的函数丢了重新绑定要复用的判定结果 | 返回 `LocalSourceCheck` |
| M3 | `--acknowledge-*` 写前只补了源身份一道，E16 / T7 同病 | 三道拒绝合成 `continue_entry_check`，写确认记录之前调用 |
| M4 | 三项变异杀不死；对象身份测试证明不了调用 | 持锁测试杀「门挪到锁前」；重新绑定条件改为正常返回；测试 7 断言命令写入仍在；测试 9 改打桩 |
| M5 | no-op 命令也会被重新绑定写盘 | 只在命令自己写过 `job.json` 时重新绑定；列入「需要你决定的事」第 3 条 |
| L1 | 豁免判据与「消费派生状态」字面冲突 | 列入「需要你决定的事」第 2 条 |
| L2 | 拒绝时恢复计划不一定是 `manual_fix` | 写明完成态是 complete 加注 |
| L3 | 锁文件会写 pid | 快照比对排除 `.xvt.lock` |
| L4 | 重复读盘与重复写盘 | 重新绑定在已是最新值时不写；重复读盘登记为接受的成本 |
| L5 | 缺「受限表 ⊆ 取锁表」的守卫 | 补进测试 1 |
| L6 | `load_job` 异常范围 | 按实测改为三类 |
| L7 | `set-max-resolution` 被拒时的输出格式 | 写明 |
| L8 | 文件数与措辞 | 改动面如实写为代码加测试 6 个、文档约 7 个；更正措辞；写明门位置是有意约束 |

## 第二轮对抗审查修订记录

结论：无阻断、无高，可以进入开发。原型照第二稿实现，全量 pytest 1480 passed；唯一失败是原型自己替换了被对象身份断言检查的函数，与方案无关。第一轮三种绕过与符号链接都已实测拦住。

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| N1 | `--media` 指向不存在的文件时被豁免，`burn` 报错时仍写盘 | `samefile` 出错时照常判定（fail closed） |
| L1 | `samefile` 判的是同一个文件，不是同样的内容 | RECOVERY 写一句，语义与 PR1 M2 一致 |
| L2 | 门不必总读 `job.json` 字节 | 只在可能重新绑定时读 |
| L3 | T7 文案的路径在函数内部取不到 | `continue_entry_check` 接收 `job_file` 参数 |
| N2 | 原子 Job 跑 `continue --acknowledge-*` 时预判行为未定义 | 跳过预判、保持现状；列入「需要你决定的事」第 5 条 |
| L4 | RECOVERY 约第 183 行的有意例外被推翻，文档清单漏列 | 补进文档清单；列入「需要你决定的事」第 4 条 |
| 决定 1、2 | 措辞过重；与「问题与目标」自相矛盾 | 更正措辞；「问题与目标」不再把 `build-translation-context` 列为待修 |
| 遗漏的决定 | 事件序列变化、推翻有意例外、原子 Job 的处理 | 补为「需要你决定的事」第 4–6 条 |

## 实施记录（2026-12-13）

**落地范围**：源码 4 个（`cli.py`、`workflow.py`、`pipeline/common.py`、`pipeline/__init__.py`），测试 3 个（`tests/test_local_source_identity.py` 扩展、`tests/test_cli_command_tables.py`、`tests/test_cli.py`），新增 37 个测试，全量 1518 passed / 689 subtests。无新事件类型、无新 artifact、无新参数，`job.json` 结构不变，provider 协议快照零 diff。契约见 [恢复与回填契约](RECOVERY.md#cli-命令入口门)。

### 与方案的偏差（以代码为准）

| 方案 | 实施 | 原因 |
| --- | --- | --- |
| 源码 3 个 | 另在 `pipeline/__init__.py` re-export `LocalSourceCheck` | `cli.py` 与 `workflow.py` 的签名要用到它；包内公共名一律经 `__init__` 导出 |
| 测试改 `tests/test_workflow.py` | 没改它；改了 `tests/test_cli.py` 一处替身 | 新用例都放在 `test_local_source_identity.py`；`test_cli.py` 里被打桩的 `xvt.cli.load_job` 现在也会被门调用，替身补一个不存在的 `input`，门判未变化 |
| 测试 9：打桩 `xvt.workflow.continue_entry_check` | 两处分别打桩：`xvt.cli.continue_entry_check`（`_cmd_continue` 的预判）与 `xvt.workflow.continue_entry_check`（`continue_workflow`） | `cli.py` 按名字导入，只打桩 workflow 模块拦不到 CLI 的那次调用 |
| 测试 7 主用例用 `prepare-translation` | 改用 `set-max-resolution`（另有 Agent Job 上的写盘用例） | 它既能写盘又能 no-op，一条夹具同时钉住「命令自己的写入仍在」与「no-op 不绑」 |
| `samefile` 只捕获 `OSError` | 另捕获 `ValueError` | 路径含 NUL 字节时 `samefile` 抛 `ValueError`，同样按出错处理、不豁免 |
| 重新绑定失败的处理未写明 | `_rebind_after_command` 用 `suppress(XvtError, OSError, ValueError)` 吞掉，含 `save_job` 写失败 | 命令已经成功、`cli_completed` 已发出，改报失败会出现两个终态；最多残留 `.job.json.tmp` |

### 审查与验证

- **代码审查**：一轮，无高 / 中问题，4 条低优先级：
  - L1：三个变异存活（预判只看 `--acknowledge-subtitle-review`；`--media` 只与 `job.input` 比较；预判的 `job_path` 不 resolve）。补了三条用例：`--acknowledge-translation-review` 的预判、经软链传入 job_file 时，预判的 T7 文案路径与 `continue_workflow` 自己拒绝时逐字相同、`relink-source-media` 之后 `--media` 与新身份 path 比较。
  - L2：重新绑定期间 Ctrl-C 会多一个终态事件。不改，写进 docstring 与残留。
  - L3：`suppress` 吞掉 `save_job` 写失败。保留，docstring 写明是有意的。
  - L4：`local_source_media_check` 的消费方清单、`_cmd_continue` 注释里「只复位字幕 QA」的说法不全。已改。
- **变异**：方案列出的 14 类，加上补充的 8 项（开发方补的 5 项 X15–X19，加上代码审查时存活、补测试后被杀的 3 项 M21–M23），每一项都至少让一条测试变红。
- **旧代码上红**：审查者在 main 上只补三张表让测试模块可 import，两个测试文件合计 56 条失败，失败几乎都是断言失败。

### 残留

- **`apply --continue` 遇 E16 / T7**：门只补了源身份一道；E16 或 T7 成立时 apply 那一半先写盘，再由 `continue_workflow` 拒绝。等同分开跑两条命令，写入的是用户回填的合法结果。要对称处理，可在 `_cmd_apply` 的 `--continue` 分支派发之前同样调用 `continue_entry_check`。
- **重新绑定期间 Ctrl-C**：`cli_completed` 之后再发一条 interrupted 的 `cli_failed`、退出码 130。窗口极窄，不处理。
- **既有：畸形 `job.json` 打 traceback**：`{"schema_version": []}` 让 `load_job` 抛 `TypeError`（`schema_version in _MIGRATIONS` 遇不可哈希值），逃出门的静默捕获与 `_execute`；新旧代码同样崩。方案 L6「只会抛三类」因此不严格。
- **既有：`save_job` 写 `output_root/jobs/<id>/job.json`**，不是用户传入的路径。Job 目录被整体搬走时，门比对的字节看不到变化，于是不重新绑定（保守方向）。
- PR1 登记的残留照旧挂在 HANDOFF。
