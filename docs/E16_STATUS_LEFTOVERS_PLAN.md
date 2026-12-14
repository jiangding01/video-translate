# E16 遗留小修方案：E16 残留时与无声源上，status 不再推荐必然失败的命令

状态：**已实施**（2026-12-14，第二稿经一轮对抗审查后获批，「需要你决定的事」第 1 条按推荐；代码审查无高 / 中；全量 1606 个测试、776 个子测试通过，其中本方案新增 12 个测试；代码改完时为 778 个子测试，文档更新把两条 HANDOFF 条目滚进档案，体量守卫随之少了 2 个子测试）。实施与方案的偏差见文末「实施记录」。

处理 HANDOFF 待办第 1 条「E16 遗留」中的两项（下称 X、Y），它们属于同一类问题：`status` 推荐了一条必然失败的命令。调研于 2026-12-14 完成，两项都已在 scratchpad 里离线复现：只替换网络，ffprobe 真跑。

## 问题与目标

### X：E16 标记残留时，`status` 仍推荐 `continue`

E16 的谓词是 `source_audio_missing_failure`：远程下载拿到无声视频，某个 FAILED stage 带着 `[source-audio-missing]` 标记，记在 ACQUIRE 或 RENDER 上。`continue_entry_check` 判 E16 时**不看剩余工作**（`workflow.py:1983-1985`），只要标记还在，就以退出码 3 拒绝。

但 `recovery._build_recovery_plan` 里有多个分支排在 E16 判定之前（E16 判定在 `recovery.py:1227`、`:1839`），会推荐 `continue`：

| 分支 | 推荐的命令 | 可达性 |
| --- | --- | --- |
| `:1668` `await_agent_translation` | `continue` | **真实流程可达**（调研 E1，即上一轮登记的 P2）：远程烧录 Job 补下载时遇到 E16（记在 RENDER），再运行 `xvt translate --provider agent`，RENDER 上的标记保留。之后 `status` 推荐 `continue`，`continue` 退出码 3，失败后打印的恢复建议又是 `continue` |
| `:1214` `resumable` | retryable + `continue` | 构造可达（E4） |
| `:1309`、`:1319`、`:1347` qa_blocked 三支 | `continue` 或 `continue --acknowledge-subtitle-review` | 构造可达（E6、E7、E8），未找到真实路径 |
| `:1818` relink | 备选命令里有 `continue` | 构造可达（E5） |
| `:1687`、`:1697`、`:1712`、`:1741` 等 | `continue`、`apply … --continue` 等 | 读码可达，未实测 |

另外 `:1165` 的 `source_rebuild_requested` 分支也排在 E16 之前，会反复推荐 `rebuild-source`（调研 L，已实测）：远程 Job 每跑一次就真下载一遍，然后以退出码 3 失败。

现有的两层外层包装（转写腿、`media_info`）在 E16 命中时都原样返回 base，对 X 既不修也不加重。

`docs/RECOVERY.md:376` 说 P2「只能靠手工破坏才走得到」，与实测不符。

### Y：源字幕 QA 有 error 时，对无声源推荐必败的 `rebuild-source`

`recovery.py:1333` 这一支在源字幕 QA 有 error、且 `_source_can_be_rebuilt`（`:442-457`）为真时推荐 `rebuild-source`，但 `_source_can_be_rebuilt` 不看音轨。而 `rebuild-source` 在没有转写 checkpoint、且源无音轨时，会在改动 Job 之前以退出码 2 拒绝（`resume.py:497-525`）。

- **真实可达**（调研 Y1）：远程 Job，带 `--youtube-subtitles --source-strategy subtitles --burn`，源视频无音轨，平台字幕时间轴重叠。结果是：`run` 退出码 4 → `status` 推荐 `rebuild-source` → 照做退出码 2 → CLI 打印的恢复建议又是它。
- **本地 Job 走不到这条路**：用户字幕有 error 时，在导入阶段就报错了。

### 目标

E16 命中时，`status` 不再推荐会进 `continue` 或 `rebuild-source` 的命令，改报 E16 的诊断。源无音轨、而 `rebuild-source` 必然拒绝时，`status` 不再推荐它。

### 非目标

- 调研 M：标记被 `invalidate_rendered_artifacts` 清掉之后，`continue` 会再重下一遍。这与 PR-a 登记的「原子 `burn` 补下载重下」同属一族，根因在标记的生命周期，不在 `status` 的导航。
- 修法 (c)、预检失败时不拦、残留 ③④，照旧挂在 HANDOFF。

## 方案

### 1. X：最外层再包一层，E16 命中时滤掉必败命令

在 `build_recovery_plan` 的组合里加一层 `_with_source_audio_missing_check(job, base)`，放在**最外层**：

```
base → 转写腿 → media_info → 本地源身份 → E16（新）
```

本地源身份只管本地 Job，E16 只管远程 Job，两者互斥，所以叠放顺序不影响结果。放最外层是为了让它覆盖所有内层给出的命令。

规则：

- `source_audio_missing_failure(job)` 没命中：原样返回。
- 命中时，看 base 的 primary、前置、备选三处，是否有命令按动词判定会撞上 E16 拒绝。会撞上的命令有：
  - `continue`（含带 `--acknowledge-*` 的）：`continue_entry_check` 判 E16 时不看剩余工作；
  - 带 `--continue` 的 `apply`；
  - `rebuild-source`，但**只在远程 Job、且没有 checksum 有效的 `source_video` / `downloaded_media` 时**才算（修审查 H1）：
    - 这时它必然重新下载，再撞上 E16（调研 L 已实测）。有 `word_transcript` 也挡不住：`resume_job` 的远程分支只要没有本地媒体就重新获取（`resume.py:309-315`，审查实测 B）。
    - 有可复用媒体时它不下载，会把 ACQUIRE 置为 SUCCEEDED、把 RENDER 复位，从而清掉标记。用户把有音轨的下载文件放回登记路径后，这条出口能一路走通（审查实测 L、B2），**不能挡**。
    - 第一稿说「有可复用的无声媒体时会被它自己的无声拒绝挡下」，这句是错的：E16 闸门会删掉下到的无声文件，这种状态出现不了。

  动词判定复用 `_command_tokens`。**不复用** `_command_enters_transcription_repair`：它把 `resume` 也算进去了，语义不同（调研已指出）。
  - primary 会撞上：整体改判为 E16 的 manual_fix，原因与命令都按 `_source_audio_missing_manual_fix` 的那一份给，与 `continue` 退出码 3 的诊断一致。`advance_steps` 保留，与 `recovery.py:1839` 那支 E16 分支同形（审查低）。
  - primary 不会撞上（例如 relink 分支的 primary 是 `relink-burned-output`）：保留 base，只从前置与备选里滤掉会撞上的命令，并在原因后加注 E16 的诊断。不加注的话，用户看不出为什么少了 `continue`（审查低）。

**`resume` 不算进去**（审查 M5 已实测）：
- cues 有效时，`resume` 退出码 0，而且会清掉标记；
- 只有 cues 失效、又没有本地媒体时，它才会下载一次后以退出码 3 失败。

它只是有条件地失败，而且工作流 Job 在 E16 下，base 里本来就不会出现 `resume`。

`recovery.py:1840-1844` 的注释写的是「等待分支排在 E16 之前，因为它们是更好的出口」。新外层推翻了这个设计（见「需要你决定的事」第 1 条），注释要同步改写。

需要更新的两条现有测试，它们把错误行为固化成了期望值：

- `tests/test_transcription_leg_navigation.py::StatusWrapperTest::test_e16_base_is_kept`（:566）；
- `tests/test_media_info_render_leg.py::StatusWrapperTest::test_e16_base_is_kept_and_continue_reports_e16_first` 的 `waiting` 子测试（:903）。

两条都改为断言改判成 E16 manual_fix。这两条测试原本要钉的意图是「两层内层包装在 E16 命中时让路」，这一点不变：内层仍然原样返回，改判发生在新的外层。实现时把断言对象从 `build_recovery_plan` 改为内层的 `_with_*` 结果，再另加一条断言整体结果，两层意图都保住。

### 2. Y：`_source_can_be_rebuilt` 看已登记的音轨

把 `source_no_audio_failure`（`common.py:509-521`）里解析 `media_info` 的那一段抽成一个唯一的只读 helper：`registered_media_has_no_audio(job) -> bool`。它在下面三条同时成立时返回 True：

- `media_info` 的 checksum 有效；
- 严格满足 `has_audio is False`；
- `format_name != "remote"`。

最后一条把合成的远程元数据排除在外：合成元数据固定写 `has_audio=False`，不能当作「已探测确认无声」。`source_no_audio_failure` 改为调用它，行为逐字不变。

`_source_can_be_rebuilt` 在开头加一条：`registered_media_has_no_audio(job)` 返回路径，且没有 checksum 有效的 `word_transcript` 或 `normalized_audio`（没有转写 checkpoint）时，返回 False。这与 `rebuild-source` 自己拒绝无声源的条件同口径：有 checkpoint 时它不拒。

helper 返回 `str | None`（无声源的路径），不是 bool：`source_no_audio_failure` 要用到这个路径（审查低）。

**不加「同源」条件**。审查推断 `media_info` 与实际复用的媒体可能不是同一份文件，但加上同源条件后，Ya 情形（可复用媒体失效、`media_info` 仍有效）下 helper 会返回 None，又会推荐那条会先改 Job、再以退出码 2 失败的 `rebuild-source`，结果更糟。这条分歧登记为残留。

三个调用点的影响：

- `:538` 对齐后 QA 死局的守卫：它已经要求 `word_transcript` 有效，所以不受影响。
- `:1165` 重建未完成时再推荐 `rebuild-source`：如果只是让 `_source_can_be_rebuilt` 返回 False，会落到 retryable + `continue`，审查实跑退出码 2，等于把一条必败命令换成另一条（审查 M1）。所以这一支在 `_source_can_be_rebuilt` 判定之前，先判 `registered_media_has_no_audio` 有命中、且没有 checkpoint：命中就直接返回 manual_fix，不给命令。原因写成「源媒体没有音轨（路径），当前 Job 无法生成源时间轴。」加 `silent_source_exit_hint(job)`，与 `:1155` 无声分支同一种写法。hint 的第一条规则就是 `source_rebuild_requested`，文案正好对得上。
- `:1333` 即 Y（审查 M3）：不落到 `subtitle_qa_failure_guidance`。那句「修复字幕后再继续」在这个 Job 里做不到：源文修订只改文本，`resegment` 需要 ASR 的词级时间戳，源策略也改不回来。改为在这一支里，当 `registered_media_has_no_audio` 有命中、且没有 checkpoint 时，给专用的 manual_fix，不给命令，附上 `qa.json`。原因为：

  > 源字幕 QA 有 error，而源媒体没有音轨（路径），无法用 ASR 重建时间轴；当前 Job 内也无法修复平台字幕的时间轴。请修好字幕后，用同一来源加 --subtitles 新建 Job。

  `subtitle_qa_failure_guidance` 本身不动。

  `silent_source_exit_hint` 在这里不合适，调研已说明：它建议的路径正是这个 Job 已经在用、并且 QA 失败了的那条。

静态判定与 `rebuild-source` 现场探测之间的分歧（调研已列出）：

- 远程 Job 的可复用媒体已失效、而 `media_info` 仍有效时，静态判定偏悲观，不推荐重建。但这时 `rebuild-source` 会重新下载同一个站点的无声视频，结局仍是失败（撞 E16，或在 normalize 处被拒），所以偏悲观的结论是对的。
- `media_info` 失效时，`status` 无法静态判定，维持现状，登记为残留。

## 不做的事

- **调研 M（标记被清掉后重下）**，以及 PR-a 的「原子 `burn` 补下载重下」：根因都在标记的生命周期，登记为残留。能清掉标记的命令还有 `resume`（cues 有效时）与成功的 `rebuild-source`，一并写进残留（审查 M5）。
- **E16 + complete + `source_srt` 缺失**（审查 M4，构造可达：E5 → relink 成功 → 删掉 `source.srt`）：`status` 给 complete + `verify`，`continue` 退出码 3，而 `resume` 能修好并清掉标记。这是转写腿包装在 E16 时有意让路留下的角落，造法要先 relink 再手工删文件，登记为残留。
- **relink 之后 Job 是 complete，但 E16 标记还在**：`continue` 仍以退出码 3 拒绝，登记为残留（审查低）。
- **批处理不受影响**：`batch.py:81` 只收本地目录，而 E16 只出现在远程 Job（审查已核实）。
- **修法 (c)、预检失败时不拦、残留 ③④**：照旧。
- **`media_info` 失效时 Y 的静态判定**：做不到，登记为残留。

## 需要你决定的事

1. **E16 命中、而 base 是 Agent 等待态（调研 E1，即 P2）时，整体改判为 E16 的 manual_fix，不再列出 `apply RESPONSE` / `apply-translation`。**
   - 推荐：接受。理由：
     - 与 `continue` 退出码 3 的诊断一致，用户先看到「源没有音轨」这个根因；
     - 回填会清掉标记，之后 `status` 又会推荐 `continue`，再下载一遍、再撞 E16（调研 M），是一条绕路。
   - 替代：保留不带 `--continue` 的 `apply` / `apply-translation` 作为前置命令。它们能产出译文字幕，新建本地 Job 时可以直接拿去用，省一次翻译费用（审查 M2）。代价是上面说的那条绕路。

## 最脆弱的假设

**E16 命中时，列入「会撞上」的命令都必然失败。**

- `continue` 与 `apply … --continue`：`continue_entry_check` 判 E16 时不看剩余工作，已读码核实。
- `rebuild-source`：判据已收窄为「远程 Job、且没有可复用媒体」，审查实测这时必然重下、再撞 E16。有可复用媒体时它能走通，不在列入范围内。

第一稿的判据（「没有转写 checkpoint」）被审查实测推翻，教训是：判断「必败」要看命令**实际会不会下载**，不能看间接条件。

## 改动面

- **源码 2 个**：
  - `recovery.py`：新外层包装、`_source_can_be_rebuilt`、`:1165` 与 `:1333` 两支、`:1840` 的注释；
  - `pipeline/common.py`：抽出 helper。

  `pipeline/__init__.py` 按需 re-export。
- **测试 3 个**：一个新文件，加上两条现有测试的调整。

**协议面**：无新事件、无新 artifact、无新参数。用户可见的变化只在 `status` 的分类与推荐命令，写进 CHANGELOG。

`workflow.py:1401` 也读恢复计划的分类，审查推断它不受影响；实现时核对一次，并在实施记录里写明。

## 测试

标「红」的用例在旧代码上应当失败。夹具复用以下几处：

- `test_source_audio_missing.py`：`_StubbedRemote` 与 `test_burn_leg_redownload_fails_closed_at_render` 的造法；
- `test_silent_source_status.py`：`_RemoteNetwork`、`_fake_inspect`、`_no_asr`；
- 调研 `exp_y.py` 的平台字幕网络桩；
- `make_lavfi_media`；
- `SilentRebuildSourceTest._writes`。

用例：

1. **X 的 P2**：用真实流程造 E1，`status` 改报 E16 的 manual_fix、不给命令；照 `continue` 跑仍是退出码 3，失败后打印的恢复建议不再是 `continue`（红）。
2. **X 的构造场景**：E4、E6、E7、E8 各一，改判 E16 manual_fix（红）。
3. **X 的 relink**：E5，primary 保留为 `relink-burned-output`，备选里的 `continue` 被滤掉（红）。
4. **调研 L**：远程 `rebuild-source` 撞 E16 之后，`status` 不再推荐 `rebuild-source`（红）；把有音轨的下载文件放回登记路径后，`status` 照旧推荐 `rebuild-source`，照做能成功（钉住 H1，不挡可行出口）。
4b. **`:1165`**：重建在 normalize 之前被打断、源无声、没有 checkpoint 时，`status` 给 manual_fix 加 `silent_source_exit_hint`，不给命令（红）。
5. **不该红时不红**：没有 E16 的 Job 原样返回；本地 Job 原样返回。
6. **Y1**：真实流程，`status` 不再推荐 `rebuild-source`，改为专用的 manual_fix 文案并附 `qa.json`（红）；有转写 checkpoint 时照旧推荐；合成的远程元数据（Y2）照旧。
7. **helper**：`source_no_audio_failure` 的既有用例全部保持绿；helper 覆盖各分支。
8. **两条调整过的现有测试**：内层包装让路的断言保持，整体结果改为 E16 manual_fix。

**变异验证**（每一种至少让一条测试变红）：

- 删掉新外层包装；
- 只看 primary 而不看备选；
- 动词集合去掉 `rebuild-source`；
- `rebuild-source` 不看可复用媒体、一律算作会撞上（用审查实测 L 的「放回有音轨的文件」场景杀）；
- E16 改判时清空 `advance_steps`；
- `_source_can_be_rebuilt` 不看音轨；
- `:1165` 不先判无声（会落到 retryable + `continue`）；
- `:1333` 落到 `subtitle_qa_failure_guidance`，而不是专用文案；
- 不看转写 checkpoint；
- helper 不排除 `format_name == "remote"`。

## 验证命令

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

另外在 scratchpad 用真实 CLI 复跑调研的 E1、E5、L、Y1。

## 文档（代码审查通过后更新）

- `docs/RECOVERY.md`：
  - E16 一节补上新外层包装的规则与组合顺序；
  - 改正第 376 行「P2 只能靠手工破坏」；
  - 无声源一节补 `_source_can_be_rebuilt` 看音轨；
  - 已知残留里登记调研 M。
- `docs/RECOVERY.md` 另有三处要改：
  - 第 598 行「三层外层包装」改为四层；
  - 第 404 行残留②写的是「实测未找到触发路径」，现在已经找到并修了；
  - E16 的判定位置还有 `:1141`、`:1157` 两处，要一并写清。
- `recovery.py` 内：`_command_tokens` 的 docstring（多了一个消费方），以及 `:1840` 的注释。
- `AGENTS.md`：代码结构表的 `recovery.py`（四层外层包装）与 `common` 的新 helper；CLI 语义的 `status` 条。
- `CHANGELOG.md`、`HANDOFF.md`（待办第 1 条去掉 X、Y），以及 E16 相关方案文档的状态回填。

## 第一轮对抗审查修订记录

结论：无阻断，改完即可进入开发；源码仍然只动 `recovery.py` 与 `common.py`。原型跑全量测试，失败的只有方案里列出的 2 条，其余都通过。

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| H1 | 「E16 时 `rebuild-source` 必败」不成立；第一稿的备用判据也错 | 只在远程 Job、且没有可复用媒体时算作会撞上；删掉「可复用的无声媒体」这句错误陈述 |
| M1 | `:1165` 落到 retryable + `continue`，换成另一条必败命令 | 先判无声，直接给 manual_fix 加 `silent_source_exit_hint` |
| M2 | E1 清空命令会丢掉可行的 `apply` 回填 | 列入「需要你决定的事」第 1 条；同步改 `:1840` 的注释 |
| M3 | Y 落到的通用文案「修复字幕后再继续」做不到 | 给专用文案，指向「修好字幕后新建 Job」；不动 `subtitle_qa_failure_guidance` |
| M4 | E16 + complete + `source_srt` 缺失时，仍报 complete | 构造可达，登记为残留 |
| M5 | `resume` 只是有条件地失败 | 不算进会撞上的命令；删掉「误加 `resume`」变异；残留补上会清标记的命令 |
| 低 | helper 返回 bool；没加同源条件；`advance_steps` 被清空；只滤不改判时原因里不提 E16；批处理；`workflow.py:1401`；文档清单缺漏 | 改为返回路径；不加同源条件（会更糟），登记为残留；保留 `advance_steps`；滤命令时加注 E16；写明批处理不受影响；协议面写明 `workflow.py:1401`；补齐文档清单 |

## 实施记录

2026-12-14 实施。源码只动 `recovery.py` 与 `pipeline/common.py`；测试新增 `tests/test_e16_status_leftovers.py`（12 个用例），调整两条既有测试。

**与方案的偏差**：

- **`:1165` 并入 `:1155` 的无声分支判定**，不另写一支：`source_no_audio_failure` 不命中而 `source_rebuild_requested` 为真时，补判 `_silent_source_without_checkpoint`，命中后走同一份「先判 E16、再给无声 `manual_fix` 加 `silent_source_exit_hint`」。效果与方案相同，原有无声分支逐字不变。
- **`:1333` 的专用分支排在 rebuild 推荐之后**，不排在之前：非纯字幕 Job 上，只要无声且没有 checkpoint，`_source_can_be_rebuilt` 必然为假，两种排法等价；排在后面，变异 M6（`_source_can_be_rebuilt` 不看音轨）才杀得掉。守卫是 `source_rebuild_candidate` 加 `input_kind != "subtitle"`。
- **只滤不改判时的加注文案是实现时自拟的**：「注意：此前下载到的视频没有音轨（该站点提供了音频格式，yt-dlp 合并时丢弃了音轨），continue 与需要重新下载视频的命令都会以 E16 诊断（退出码 3）失败，已从推荐中移除。」（审查 L3 后改为点名「E16 诊断（退出码 3）」。）
- **`rebuild_redownloads` 多了 `workflow.burn` 条件**（审查 L1）：没有烧录目标时，`rebuild-source` 重新获取只下载音频，E16 闸门只在视频直接下载路径上触发，不会再撞。方案写的是「远程 Job、且没有可复用媒体」。
- helper 返回 `str | None`（方案第二稿已改），由 `_silent_source_without_checkpoint` 包一层「没有转写 checkpoint」的判断，`_source_can_be_rebuilt`、`:1155`、`:1333` 三处共用。
- `workflow.py:1401`（`_translation_review_waiting_reason`）核对后不受影响：它只在 `_advance_workflow` 里调用，`continue_entry_check` 对 E16 先拒，`run` 只会在 ACQUIRE 撞 E16、在翻译之前就失败。

**代码审查**：一轮，无高 / 中，四条低与两条建议：

- L1 `rebuild_redownloads` 对没有烧录目标的远程 Job 判得过宽（读码判定为不可达）：已加 `workflow.burn` 条件，并补用例钉住。
- L2 `_with_media_info_check` docstring 的组合顺序缺 E16 层：已同步。
- L3 加注文案「同一诊断」指代不明：已改。
- L4 新测试里「本地 Job 带标记」那段没真写标记，绿而无效：已修。
- S1 改判与只滤的不对称：保持（已批准的设计），写进 [恢复契约](RECOVERY.md#e16-标记还在时-status-的最外层包装)。
- S2 AGENTS 与文档里的「三层」：已同步为四层。

**变异**：方案列出的 M1–M10 全部被杀，另加一条「`rebuild_redownloads` 不看 `workflow.burn`」由补充用例杀死；两条既有测试调整后，分别删掉两层内层包装里的 E16 让路，各自变红（断言失败）。

**审查顺带发现的既有问题**（不是本改动引入，不在本方案范围，登记进 [恢复契约](RECOVERY.md) 与 HANDOFF 待办）：

- CLI 成功路径里硬编码的「xvt continue」提示不经过恢复计划：`set-max-resolution` 在 E16 Job 上退出码 0 并提示运行 `continue`，照做退出码 3（已实测）；`translate`、`retranslate-cues` 的 API 模式同类（读码）。
- 远程 Job 用 `--subtitles` 传入的用户字幕导入失败后，`status` 推荐 `retryable` + `continue`，`continue` 必然以退出码 2 再失败，形成死循环（已实测，与 E16 无关）。
- 非重建 Job 在 normalize 之前中断、源无声、没有 checkpoint 时，`status` 仍推荐 `continue`（读码）；失败一次后进入无声分支，诊断准确，可以接受。

**残留**（「不做的事」所列照旧，另加上面三条）：标记的生命周期一族（`import-translation`、`apply` 回填、`resume`、成功的 `rebuild-source` 清掉标记后 `continue` 再下载一遍，PR-a 的「原子 `burn` 补下载重下」同族）；E16 + 完成态 + `source_srt` 缺失；relink 之后完成态而标记仍在；`registered_media_has_no_audio` 不加同源条件；`media_info` 失效时 Y 无法静态判定；修法 (c)、预检失败不拦、A 组残留③④。
