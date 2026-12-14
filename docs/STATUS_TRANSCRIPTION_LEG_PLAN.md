# 转写腿修复的导航方案：`status` 不再对丢了源 SRT 的 Job 报完成

状态：已实施（2026-12-13）。第三稿经两轮对抗审查后获用户批准（决定 1 接受；决定 2「PR1 之前的存量 Job 用 v2 proof 补回」本次不做），实施偏差、代码审查结论与残留见文末「实施记录」。

本方案处理 HANDOFF 待办「本地源媒体身份遗留」里的两项：

- 「源没换时 (c′) `status` 报 complete 而 `continue` 修转写腿」；
- 「删掉 `media.json` 与源 SRT 后 `continue` 失败、恢复建议却是 complete / verify」。

调研于 2026-12-13 完成，两项都在本地真实 CLI 上复现。

## 问题与目标

`plan_advance_steps` 不管转写腿（见 `workflow.py:1215` 的 docstring）。`continue_workflow` 则在 `transcription_leg_needs_repair` 为真时先修转写腿，修法是：`source_cues` 有效就调 `resume_job`（`workflow.py:1972-1974`）。`status` 只看 `plan_advance_steps`，于是在下面三个场景里给错导航。

| 场景 | `status` 现在说什么 | 照做的结果 | `continue` 实际怎样 |
| --- | --- | --- | --- |
| ① 已完成的 Job 丢了 `source.srt` | complete，推荐 `xvt verify` | `verify` 报 `FAIL source_srt`，退出码 5 | 退出码 0，经 `resume_job` 重新生成 |
| ② 在①的基础上再丢 `media.json` | complete，推荐 `xvt verify` | 同上 | 退出码 2：`job has no valid media_info checkpoint`（`resume.py:281-283`）；失败后打印的恢复建议仍是 complete 加 verify |
| ②′ Agent 等待态 Job 丢了同样两个文件 | awaiting，推荐 `continue` | `continue` 退出码 2 | 同上 |

②的根因：`resume_job` 的媒体分支要求 `media_info` 有效，失效时直接抛错，不重新探测。

**目标**：

1. 能核验源文件的 Job（登记了身份、身份 `path` 上的文件就是登记时那个），由 `resume_job` 在 cues 有效的分支里重新探测，补回 `media_info`。
2. `status` 对①改报 retryable 加 `continue`（原子 Job 改为 `resume`）。
3. 修复确实做不到时，`status`、`continue`、`resume` 在任何写盘之前给出同一句原因，不再推荐必然失败的命令。

## 方案

### 1. 唯一只读谓词：经 `resume_job` 修转写腿会不会失败

在 `pipeline/common.py` 新增 `transcription_repair_blocker(job, source_check: LocalSourceCheck | None = None) -> str | None`。调用方已经算好 `transcription_source_media_check` 的结果时直接传入，谓词不再重算（用法同 `rebind_local_source_identity`）：relink 到副本、原文件留在 `job.input` 时，这个核验每次都要整读 `job.input`，没有快路径（第二轮 M2）。适用前提是 `source_cues` 有效，也就是 `continue` 会走 `resume_job` 的那条分支；前提不成立时返回 None。按 `resume_job` 在这条分支上的拒绝链依次判定，返回第一个阻碍：

1. **`transcription_source_media_check(job).reason`**：`resume_job` 入口的源核验（修第一轮 M5）。它除了身份 `path`，还会核对 `job.input`。`relink-source-media` 搬到副本之后，`job.input` 上出现的无关文件会被它拦下。而 `status` 的外层身份检查只看身份 `path`，看不到这一层。
2. **`media_info` 失效且补不回**，按下表：

| Job | 结果 |
| --- | --- |
| 纯字幕 Job | None（字幕分支不需要 `media_info`） |
| `media_info` 有效 | None |
| 远程 Job | 「远程 Job 的 media.json 已失效，无法就地补回；可以运行 rebuild-source --strategy asr 用已下载的媒体重建源时间轴（会失效旧译文），或新建 Job」（第二轮 L4：`rebuild-source` 在远程 Job 上仍可行，`resume.py:494-503`、`630-635`） |
| 本地 Job，**没有登记身份**（旧 Job） | 「media.json 已失效，而这个 Job 没有登记源文件身份，无法确认源文件还是原来那个，不能补回；rebuild-source 同样无法核验源文件，请用源文件新建 Job」（修第一轮 H1、第二轮 L4） |
| 本地 Job，有身份，身份 `path` 不是现存文件 | 「源媒体不在 {身份 path}，无法补回 media.json；把原文件放回该位置后重新运行 xvt status」。这里报身份 `path`，不是 `job.input`：relink 之后，身份 `path` 才是核验过的新位置（修第一轮 M4） |
| 本地 Job，有身份，身份 `path` 是现存文件 | None，可以补回（第 2 节） |

为什么旧 Job 不补回：旧 Job 唯一的 size 证伪要用 `media_info` 里的 `size_bytes`，而补回恰恰发生在 `media_info` 失效时。这时旧 Job 没有任何核验手段，补回会把一个可能已被换掉的文件洗成新基线。第一轮审查实测了这个后果：补回后 `media.json` 记的是新文件，`continue` 退出码 4，再把原文件放回，反而被判成「已换」。

谓词严格只读：只做 `valid_artifact_path`、`is_file`，以及第 1 步已有的源核验（stat 与必要时的哈希），不探测、不写盘。

### 2. `resume_job`：只在 cues 有效的分支里补回

改的是 `resume.py:281-290` 这一段。cues 有效的分支在 `media_info` 失效时：

- 谓词为 None：对身份 `path` 补回。顺序是：
  1. `stat`，并与身份的元数据四项比对，不一致就抛 `UserInputError`「源文件在补回期间被修改」。这样「源核验 → 探测」整个区间都被夹住（第二轮 L3）；
  2. `probe_media`；
  3. 再 `stat`，与第 1 步不一致同样抛这个错误（修第一轮 L4）；
  4. 写 `media.json`，`add_artifact(job, "media_info", ...)`。

  补回会多发一条 `artifact_created(media_info)` 事件（第一轮 L3），这是既有事件类型。
- 谓词返回原因：抛 `UserInputError(原因)`，退出码 2，与 `status` 逐字相同。各条文案不写「continue 无法补回」这类绑定某个命令的说法，`resume` 与 `continue` 共用（第二轮 L4）。

**cues 失效的分支不改**，`media_info` 失效时照旧抛原来的 `ValueError`。

- 冻结的 legacy 路径与「cues 失效时 `status` 偏悲观」都不在本方案范围（修第一轮 H2、M3）。
- 实现上要把「先取 `media_info`、再分 cues」的顺序改成「先看 cues 是否有效，再决定 `media_info` 失效时补回还是报错」。cues 失效时的行为与报错文案逐字不变。

**拒绝放在 rebind 之前**：`resume_job` 入口现在的顺序是源核验 → T7 → `rebind_local_source_identity`（`resume.py`，`resume_job` 开头），之后才读 `media_info`。补不回的拒绝必须挪到 rebind **之前**，否则拒绝前就可能写了 `job.json`（修第一轮 M2）。

做法是在 T7 之后、rebind 之前调 `transcription_repair_blocker(job, source_check)`，传入入口那次核验结果，命中就抛。只有 cues 有效时才会命中，cues 失效的路径不受影响。这样 `resume` 被拒时 Job 一个字节都不改。

第二轮审查指出：谓词命中时 rebind 本来就不会写盘（远程与旧 Job 没有身份；身份 `path` 不在时没有可重新绑定的结果；`job.input` 被换时入口已先拒）。所以「拒绝挪到 rebind 之后」在 `resume_job` 上是等价变异，但拒绝仍放在 rebind 之前，顺序更清楚（第二轮 L2）。

### 3. `continue`：并进 `continue_entry_check`

`continue_entry_check` 在 T7 之后加一道：`transcription_leg_needs_repair(job)` 为真、`source_cues` 有效、`transcription_repair_blocker(job)` 返回原因时，抛 `UserInputError`。这一道放进函数里已有的 `readonly_checksum_scope`，与源身份那道共用记忆化（第二轮 M2）。入口拒绝由三道变成四道，`continue_entry_check` 的 docstring 与 `cli.py:2304-2310` 的注释同步改（第二轮 L5）。acknowledge 不改变这一道的输入，所以写前预判仍然成立（第二轮已核实）。

- `continue_workflow` 与 `continue --acknowledge-*` 的写前预判自动覆盖这一道，确认记录不会先写（修第一轮 M2）。
- 它在 rebind 之前，被拒时零写盘。
- 这一道放在 E16 之后：E16 命中时 `continue` 先报 E16，`status` 也该先报 E16，所以 `status` 侧同样让 E16 优先（第 4 节规则 2 的例外）。

### 4. `status`：外层包装，只在 base 会把用户带进 `resume_job` 时改判

在 `build_recovery_plan` 的外层，放在 PR1 的 `_with_local_source_check` 之内：

```
base = _build_recovery_plan(job)
base = _with_transcription_leg_check(job, base)
return _with_local_source_check(job, base)
```

`_with_transcription_leg_check(job, base)` 只处理 `source_cues` 有效、`transcription_leg_needs_repair(job)` 为真的 Job，其余原样返回。**E16 命中时整个包装原样返回**，各条规则统一适用这个例外，与 `continue` 先报 E16 同序（第二轮 L1）。规则：

1. **base 是 complete**：
   - 只有 `source_srt` 失效（交付物缺失）时才改判：
     - 谓词为 None → `retryable`，原因「源字幕 SRT 缺失或失效，continue 会用现有 source cues 重新生成」，`primary_command` 为 `continue`，原子 Job 为 `resume`；
     - 谓词返回原因 → `manual_fix`，原因即该文案，不给命令。
   - `source_srt` 有效、只是源选择记录不匹配时**不改判**，保持 complete（批处理里照旧 completed degraded）。这类 Job 的交付物都在，改判会让「已达成目标」的批处理条目变成 failed（修第一轮 H3）。第一稿把它列为待决定事项，现在撤回。
2. **base 推荐的命令会把用户带进 `continue` / `resume`**，且谓词返回原因 → 改判 `manual_fix`、不给命令。
   - 判定按命令动词：对 `primary_command` 用 `shlex.split`，取第二个 token。`continue`（含带 `--acknowledge-*` 的，例如源 QA needs_review 时的 `xvt continue JOB --acknowledge-subtitle-review`，`recovery.py:676-689`）与 `resume` 算进去；`apply … --continue`（语义校对等待时，`recovery.py:335-342`）也算进去，因为它会先写回填、再被这一道拒绝（第二轮 M1）。
   - base 推荐的是别的命令（`rebuild-source`、`drop-source-revisions`、`relink-*`、不带 `--continue` 的 `apply` 等）时不碰，那些是真出口（修第一轮 M1）。
   - 「`apply --continue` 遇补不回时，apply 那一半先写盘」并入 `RECOVERY.md:565` 已登记的同类残留：`status` 不再推荐它，用户自己敲出来时与分开跑两条命令等价。
3. 其余原样返回。

改判时按 PR1 的六字段白名单清空命令与路径字段。`status` 调 `workflow.transcription_leg_needs_repair` 沿用函数级 import。

**批处理**：

- ①现在由 `status` 判为 retryable，批处理照常跑 `continue`。`batch.py:220-234` 的 `_GOAL_ARTIFACT_KINDS_OUTSIDE_PLAN = {"source_srt"}` 特例因此成了死代码，连同注释删掉，`tests/test_batch.py` 相应调整（第一轮 L5）。实现时先确认没有别的路径依赖它，确认不了就保留并改注释，在实施记录里说明。
- ②在源不在、远程或旧 Job 时，条目标 failed，`recovery_plan` 是 manual_fix，不再自相矛盾。

## 不做的事

- **远程 Job 自愈 `media_info`**：可以用已下载的媒体探测，或按 `remote_info` 合成，但远程路径没有实测。本方案只让各处说一样的话，自愈登记为残留。
- **cues 失效时 `status` 偏悲观**：报 unrecoverable，`continue` 却能重新导入用户字幕。根因在 `source_cues is None` 块里 `resumable` 的定义，登记为残留。
- **源选择记录不匹配的已完成 Job**：保持 complete 与 degraded，理由见第 4 节规则 1。
- **PR1 之前的存量 Job 补回**：见「需要你决定的事」第 2 条，按推荐登记为残留。
- **源文件存在但不可读、或是目录**：谓词按「现存文件」判，目录不是现存文件，会报「不在」，文案写成「不是现存的文件」以免误导（第一轮 L6）。不可读时探测会失败，`status` 仍可能推荐必败的 `continue`，极少见，登记为残留。

## 需要你决定的事

1. **能核验源文件的 Job，`continue` / `resume` 自动补回 `media.json`；旧 Job 与远程 Job 不补回，改为明确拒绝并给出出口。** 推荐：接受。原来所有情况都报错并说「run the job again」。
2. **PR1 之前的存量 Job（没有身份）丢了 `media.json` 与源 SRT 后，只能新建 Job、重新付费翻译**（第二轮 L6）。其中带烧录 v2 proof 的，可以用 proof 里的 `source_media_checksum` 核验源文件后补回。推荐：本次不做，登记为残留。理由：
   - 存量 Job 同时丢这两个文件的情形少见；
   - 这条路要再接一套 proof 核验逻辑；
   - 只覆盖带烧录的那一部分存量 Job。

   你如果手上有大量 PR1 之前的 Job，可以改为本次一起做。

（第一稿的「源选择记录不匹配改报 retryable」已撤回，不再需要决定。）

## 最脆弱的假设

**身份 `path` 上的文件就是登记时那个。** 第 1 步的源核验保证这一点：四项元数据快路径，失配就比对内容 SHA-256。它的强度与 PR1 已批的例外相同，不可读时 fail open 也是 PR1 已登记的残留。

**第二个假设：base 推荐 `continue` / `resume` 时，用户照做一定进 `resume_job` 的 cues 有效分支。** 规则 2 的前提是 `source_cues` 有效且 `transcription_leg_needs_repair` 为真，`continue_workflow` 在这个前提下必走 `resume_job`（第一轮已核实）；`resume` 命令本身就是 `resume_job`。

## 改动面

- **源码 4 个**：
  - `pipeline/common.py`：谓词；
  - `pipeline/transcription/resume.py`：分支重排、补回、拒绝前移；
  - `workflow.py`：`continue_entry_check` 加一道；
  - `recovery.py`：外层包装。

  另外 `batch.py` 删除死代码（若确认可删）。`pipeline/__init__.py` 按需 re-export。
- **测试 4–5 个**：新增一个测试文件，以及 `tests/test_local_source_identity.py:596`、`tests/test_pipeline_transcription.py`、`tests/test_batch.py`、`tests/test_workflow.py`（如需）。

**协议面**：

- 无新事件类型；补回时多一条 `artifact_created(media_info)`。
- `resume_job` 在 cues 有效分支的报错由 `ValueError` 改为 `UserInputError`，退出码都是 2，文案变化写进 CHANGELOG。
- `status` 分类变化：
  - ①：complete → retryable；
  - ②：可核验时由「必败」变为「能修好」；不可核验时 complete / awaiting → manual_fix。

## 测试

标「红」的用例在旧代码上应当失败。媒体用 `make_lavfi_media` 现造，ffprobe 真跑；ASR 与翻译用带 `--subtitles` 与导入译文的 Job 绕开，provider 一被调用即失败。

1. **谓词**：
   - 覆盖上表每一行：有效、远程、旧 Job、有身份且源在、有身份且源不在、relink 后报身份 `path`、纯字幕 Job、cues 失效时返回 None；
   - relink 到副本后 `job.input` 被换，第 1 步命中（第一轮 M5）；
   - 只读：断言没有以源文件路径为参数的 `probe_media` 调用，也没有写盘。不断言「`file_checksum` 零调用」，因为 `valid_artifact_path` 本身就要哈希 `media.json`（第一轮 L1）。
2. **`resume` 补回**：
   - 有身份的 Job 删掉 `media.json` 与源 SRT 后，`resume` 成功，`media.json` 与原来字节相同（红）；
   - 旧 Job 被拒，Job 目录字节不变，文案与谓词相同（红）；
   - 补回期间源被 touch，报「源文件在补回期间被修改」；
   - cues 失效、`media_info` 失效时报错与原来逐字相同（钉住不扩大）；
   - relink 到副本、原文件留在 `job.input` 时，`continue` 修转写腿对 `job.input` 只整读一次（第二轮 M2）。
3. **`continue`**：
   - ②可核验：退出码 0，之后 `status` 为 complete（红）；
   - ②旧 Job、远程、源不在：退出码 2，Job 目录字节不变，文案与 `status` 原因逐字相同（红）；
   - `continue --acknowledge-subtitle-review` 在②不可核验时，在写确认记录之前被拒（红）。
4. **`status`**：
   - ①：retryable 加 `continue`（红）；原子 Job：retryable 加 `resume`；
   - ②′ awaiting 且不可核验：manual_fix（红）；awaiting 且可核验：仍是 awaiting；
   - 只丢源选择记录：complete 不变；只丢源选择记录与 `media.json`：complete 不变（钉住 H3 的修正）；
   - E16 叠加②：保持 E16 的 manual_fix；
   - base 推荐 `rebuild-source` 时不改判（用一个手工构造的远程 Job：源 QA 报 error、`media.json` 失效；实施时确认能造出来）；
   - base 推荐 `xvt continue JOB --acknowledge-subtitle-review`（源 QA needs_review）且不可核验：改判 manual_fix（第二轮 M1）；
   - base 推荐 `xvt apply JOB FILE --continue`（语义校对等待）且不可核验：改判 manual_fix（第二轮 M1）；
   - 源被换叠加①：仍是 PR1 的 manual_fix。
5. **同口径**：每个场景跑一次 `status` 推荐的命令，断言它不会以退出码 2 失败；manual_fix 场景断言 `continue` / `resume` 的失败文案与 `status` 原因相同。
6. **不该红时不红**：`test_local_source_identity.py:640-662` 两条守卫；`tests/test_batch.py`、`tests/test_recovery.py`、`tests/test_cli.py` 中受影响的用例，按本方案调整的每一条在实施记录里说明。
7. **批处理**：①的条目跑 `continue` 后 completed；②不可核验的条目 failed，`recovery_plan` 为 manual_fix；只丢源选择记录的条目照旧 completed degraded。

**变异验证**（每一种至少让一条测试变红）：

- 删掉外层包装；
- 规则 1 对源选择不匹配也改判；
- 规则 2 不看 base 推荐的命令，一律改判（用上面那个远程 Job 杀）；
- 规则 2 按整串比对命令，而不是按动词（漏掉带 `--acknowledge-*` 的 `continue`）；
- 规则 2 去掉 E16 例外；
- 原子 Job 也推荐 `continue`；
- 谓词对旧 Job 放行；
- 谓词去掉第 1 步的 `job.input` 核验（只能靠 `status` 侧的分类断言杀：`continue` 侧在 `resume_job` 入口仍会以同一段文案拒绝）；
- 谓词不接受传入的核验结果、自己重算（用整读次数断言杀）；
- 谓词报 `job.input` 而不是身份 `path`；
- `resume_job` 补回扩到 cues 失效分支；
- `continue_entry_check` 不加这一道；
- 补回不做前后 `stat`。

「组合顺序颠倒」（第一轮 L2）与「`resume_job` 里拒绝挪到 rebind 之后」（第二轮 L2）在可达场景下结果相同，按等价变异处理，不列入。

## 验证命令

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

另外在 scratchpad 用真实 CLI 复跑调研矩阵的①、②（可核验、旧 Job、源不在）、②′、只丢源选择记录、删 `source_cues`。最后一项本方案不改，复跑只为确认行为没变。

## 文档（代码审查通过后更新）

- `docs/RECOVERY.md`：
  - `status` 外层包装的顺序与规则；
  - `resume` 补回 `media_info` 的条件与拒绝；
  - 改正约第 561 行「旧 Job 补回」相关的错误判断（第一轮 H1 指出）；
  - 批处理特例删除后的说明。
- `AGENTS.md`：代码结构表 `common` 的谓词、`recovery.py` 与 `workflow.py`（`continue_entry_check` 由三道变四道）；CLI 语义 `status` / `resume` / `continue` 条。
- `docs/ARCHITECTURE.md`：「三道入口拒绝」改为四道。
- `README.md`（第 222、776 行一带）、`CHANGELOG.md`、`HANDOFF.md`（两项残留移除，新残留登记）。

## 第一轮对抗审查修订记录

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| H1 | 旧 Job 补回时完全没有核验，会把替换进来的文件洗成新基线 | 旧 Job 不补回，谓词返回阻碍 |
| H2 | cues 失效时 `continue` 也走 `resume_job`，补回会扩到 cues 失效路径与冻结的 legacy 路径 | 补回只放在 cues 有效分支 |
| H3 | 规则 2 会把只丢源选择记录与 `media.json` 的已完成条目改写成 failed | complete 只在 `source_srt` 失效时改判；撤回「源选择不匹配改报 retryable」 |
| M1 | 规则 2 不论类别都改判，会抢掉 `rebuild-source`、E16 等真出口 | 只在 base 推荐 `continue` / `resume` 时改判，E16 优先 |
| M2 | 拒绝点太深：确认记录先写，rebind 先写 | 并进 `continue_entry_check`，`resume_job` 里挪到 rebind 之前 |
| M3 | 远程 `resume` 的新文案对 cues 失效的 Job 是假话 | 随 H2 收窄自然消除 |
| M4 | relink 之后的出口文案让用户撤销搬家 | 报身份 `path`，并对身份 `path` 补回 |
| M5 | 规则 3 会推荐必败的 `continue`：`resume_job` 额外核对 `job.input` | 谓词第 1 步镜像 `transcription_source_media_check` |
| L1 | 「`file_checksum` 零调用」会恒红 | 改为断言没有以源文件为参数的探测 |
| L2 | 「组合顺序颠倒」杀不掉 | 按等价变异处理，不列入 |
| L3 | 补回会多一条事件 | 如实写明 |
| L4 | 补回没有前后 `stat` | 补上 |
| L5 | 批处理特例变成死代码，改动面漏了 `batch.py` | 删除并调整测试，补进改动面 |
| L6 | 目录、不可读等文案细节 | 文案改为「不是现存的文件」；不可读登记为残留 |
| L7 | 补登源选择记录不恢复 `human_reviewed` | 撤回源选择改判后不再涉及 |

## 第二轮对抗审查修订记录

结论：无阻断、无高，可以进入开发。第一轮各项已正确吸收；第二稿新写的三处事实属实；分支重排后 cues 失效、legacy、纯字幕、`rebuild-source` 各路径行为逐字不变；三处拒绝顺序一致；新的一道不会误拦完成态 Job。

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| M1 | 规则 2 没写清怎么判定「推荐 continue / resume」，会漏掉带 `--acknowledge-*` 的 `continue` 与 `apply --continue` | 按命令动词判定，两者都算；补两条测试；`apply --continue` 的残留并入已登记的同类 |
| M2 | `continue` 修转写腿时源文件会被整读三遍 | 谓词接受传入的核验结果；`continue_entry_check` 的新一道放进已有作用域；补整读次数测试 |
| L1 | E16 例外只写在规则 2 | 提到包装最前面，统一适用 |
| L2 | 「拒绝挪到 rebind 之后」是等价变异 | 标为等价、删掉空断言；拒绝仍放在 rebind 之前 |
| L3 | 补回的 stat 没有夹住「源核验 → 探测」区间 | 第一次 stat 也与身份比对 |
| L4 | 远程与旧 Job 的文案不全或别扭 | 远程补上 `rebuild-source` 出口；旧 Job 写明 `rebuild-source` 同样无法核验；去掉绑定命令的说法 |
| L5 | 入口拒绝已是四道 | docstring、注释、AGENTS、ARCHITECTURE 同步 |
| L6 | PR1 之前的存量 Job 只能新建 | 列入「需要你决定的事」第 2 条，推荐登记为残留 |
| L7 | 删除批处理特例是否安全 | 已核实安全；按方案写法，确认不了就保留 |

## 实施记录

2026-12-13 实施。用户批准第三稿：决定 1 接受；决定 2（PR1 之前的存量 Job 用 v2 proof 补回）本次不做，登记为残留。契约见 [恢复与回填契约](RECOVERY.md#转写腿修复的导航与-media_info-补回)。

### 落地

- `pipeline/common.py`：`transcription_repair_blocker(job, source_check=None)`，经 `pipeline/__init__` re-export，`WorkflowReusesPipelineHelpersTest` 按对象身份钉住（`workflow`、`pipeline`、`transcription.resume` 三处）。
- `pipeline/transcription/resume.py`：拒绝顺序 源核验 → T7 → 谓词 → rebind；cues 有效分支由 `_restore_media_info` 补回（`stat` 比对身份 → `probe_media` → `stat` 比对 → 写盘并登记）；cues 失效分支报错逐字不变。
- `workflow.py`：`continue_entry_check` 加第四道，谓词在已有的 `readonly_checksum_scope` 里算，按序在 T7 之后抛；docstring 与 `cli.py` 预判处的注释同步为四道。
- `recovery.py`：`_with_transcription_leg_check`（内）与 `_with_local_source_check`（外）；两层共用 `_manual_fix_without_commands`；动词判定 `_command_enters_transcription_repair`。
- `batch.py`：删除 `_GOAL_ARTIFACT_KINDS_OUTSIDE_PLAN` 特例与对应分支。
- 测试：新增 `tests/test_transcription_leg_navigation.py`（39 例，覆盖谓词、`resume` 补回、`continue` 第四道、`status` 包装、真实状态下的备选命令、批处理）；`test_workflow.py` 新增对象身份用例；`test_recovery.py`、`test_batch.py`、`test_cli.py` 的合成夹具补登 `source_srt` 或 `media_info`；`test_local_source_identity.py:596` 改为断言 retryable + `continue`。全量 1558 passed / 707 subtests（文档更新后实跑；HANDOFF 滚动后体量守卫按条目计的子测试少了 2 个）。

### 与方案的偏差

1. **`continue` 在 relink 到副本的场景下整读 `job.input` 2 次**，方案写 1 次：入口第四道在只读作用域里读 1 次，`resume_job` 入口再读 1 次。`resume_job` 要写盘，共享不了只读记忆化。带 `--acknowledge-*` 时 CLI 预判再多 1 次（读码推断）。只在罕见场景多读一遍视频，不影响正确性；`test_continue_reads_job_input_twice_after_relink` 钉住 2 次。如要降到 1 次，可以给 `resume_job` 加一个仅供内部用的 `source_check` 参数，由 `continue_workflow` 传入。
2. **改动文件 13 个**（源码 7、测试 6），超出方案估计：多出的是 `cli.py` 注释、`pipeline/__init__.py` re-export，以及合成夹具补登。补登的理由：真实端到端 Job 过了源 QA 必有 checksum 有效的 `source_srt`（`_advance_workflow` 终检要求它），源 QA 被阻断时真实媒体 Job 必有 `media_info`；不补登，新包装会（如实）把这些合成 Job 改判，遮住各用例要测的翻译、烧录、等待分支。
3. **批处理特例删除**。方案写「确认不了就保留」。代码审查实测：E16 标记只由远程下载产生，批处理条目只来自本地目录，「complete 带着失效 `source_srt` 漏过包装」在批处理里不可达；把特例条件改成恒真，全部相关测试仍绿。据此删除。
4. **备选命令过滤是审查后新增的**（审查 L5）：第三稿规则 2 只看 `primary_command`。语义校对源文可疑（primary 是 `apply-source-review-fixes`，备选含 `apply … --continue` 与 `continue --acknowledge-translation-review`）、成品可重新关联（primary 是 `relink-burned-output`，备选是 `continue`）两种 base，叠加补不回时会在备选位推荐必败命令。现在主命令不进修复、而谓词返回原因时，按同一动词判定从前置与备选里滤掉会进修复的命令，其余字段不动。
5. 补回期间文件消失（`stat` 抛 `OSError`）与被修改同样拒绝，文案改为「被修改或移走」（审查 S2）。

### 代码审查

一轮 `/check`，无阻断、无高 / 中。低优先级 5 条与建议 2 条的处理：

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| L1 | 批处理特例的保留理由（E16）不成立，在批处理里不可达 | 删除特例（偏差 3） |
| L2 | `continue` 在 relink 到副本时整读 `job.input` 两次 | 接受，写入偏差 1 与恢复契约 |
| L3 | `test_qa_failures_not_eligible_for_rebuild_remain_manual_fix` 被新包装遮蔽 | 非字幕 case 补登 `media_info`，needs_review case 另断言 `--acknowledge-subtitle-review` |
| L4 | `apply … --continue` 只有打桩测试 | 补真实语义校对等待态用例 |
| L5 | 备选命令里残留必败的 `continue` | 新增备选过滤（偏差 4），补两条真实状态用例 |
| S1 | relink 场景补回的 `media.json` 记副本路径，`_reject_silent_source` 同源条件对不上 | 不改代码，写进恢复契约 |
| S2 | `stat` 抛 `OSError` 时文案只说「被修改」 | 改为「被修改或移走」 |

### 变异验证

方案列出的变异全部被杀（删外层包装、规则 1 对源选择不匹配也改判、规则 2 不看命令一律改判、规则 2 按整串比对、去掉 E16 例外、原子 Job 推荐 `continue`、谓词对旧 Job 放行、谓词去掉 `job.input` 核验、谓词不接受传入结果而重算、谓词报 `job.input`、补回扩到 cues 失效分支、`continue_entry_check` 不加第四道（带 acknowledge 的用例杀）、补回不做前后 `stat`）。审查另补的「`apply --continue` 不再算数」被杀；「批处理特例恒真」存活，正好说明特例是死代码（见偏差 3）。

### 残留

- **P1：丢了 `media.json` 而 `source.srt` 还在、Job 还剩 `render` 步骤时死循环（审查实测）。** `status` 推荐 `continue`，`continue` 以退出码 2 失败（`translation QA requires checksum-valid media metadata`，`pipeline.common.translation_source_media`），失败后的恢复建议又是 `continue`。原子 `translate`、`import-translation`、`retranslate-cues` 同样失败（读码）；`source_suspect` 等待态的主出口 `apply-source-review-fixes` 遇补不回时很可能同类（推断）。根因：补回只在转写腿修复路径上，这类 Job 的转写腿不需要修。建议方向：渲染腿与原子命令读 `media_info` 时，按 `transcription_repair_blocker` 的口径补回或给出同一句出口。已列为 HANDOFF 待办第 1 条；2026-12-13 已由 [渲染腿方案](MEDIA_INFO_RENDER_LEG_PLAN.md) 处理。
- **P2：E16 叠加等待态（既有）。** `_recovery_for_workflow` 的等待分支排在 E16 之前，`status` 推荐 `continue` 而 `continue` 以退出码 3 失败；`test_e16_base_is_kept` 钉住的是包装原样返回，不是这条推荐正确。**已处理（2026-12-14）**：由 [E16 遗留小修方案](E16_STATUS_LEFTOVERS_PLAN.md) 在最外层加 E16 包装，整体改判 E16 的 `manual_fix`；该测试保留内层让路的断言，另断言整体结果。
- **P3：只丢源选择记录且 `media.json` 补不回（既有）。** `status` 有意保持 complete，`continue` 以退出码 2 被第四道拒绝（改动前同样退出码 2）。
- 远程 Job 不自愈 `media_info`；cues 失效时 `status` 偏悲观（报 `unrecoverable`，`continue` 却能重新导入字幕）；PR1 之前的存量 Job 丢了 `media.json` 与源 SRT 只能新建（决定 2）；源文件存在但不可读时 `status` 仍可能推荐必败的 `continue`；`continue` 在 relink 到副本的场景多整读一遍（偏差 1）。
