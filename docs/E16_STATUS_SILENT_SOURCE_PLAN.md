# E16 A 组方案：无声源失败后，status 不再推荐必然失败的命令

状态：**已实施**（2026-12-12，第三稿经两轮对抗审查后获批；代码审查已通过；全量 1428 个测试、582 个子测试通过，其中本方案新增 25 个测试、45 个子测试，另 2 个子测试来自文档守卫随本次文档更新增加）。实施与方案的偏差见文末「实施记录」。

本方案处理 [E16 方案](E16_SILENT_DOWNLOAD_PLAN.md)「PR-b 实施记录」里登记的四条残留，下称 A 组。

- **调研**（2026-12-12）：本地场景真跑 CLI；远程场景离线替换 `inspect_remote` / `download_remote_media`，ffprobe 真跑。
- **第一轮对抗审查**：三条高、六条中、五条低，修订记录见文末。

## 问题与目标

源媒体没有音轨时，转写入口已经能给出可读的报错（PR-b），但这个根因只活在那一次命令的输出里。`status` 读不出它，结果有两种：要么推荐一条必然再失败的命令，要么只给一句通用的「不能自动续跑」。

调研确认的现状：

| 场景 | 现在 `status` 给什么 | 推荐的命令会怎样 | 真正可执行的出口 |
| --- | --- | --- | --- |
| ① 远程 Job 下到无声媒体，闸门没拦（预检失败；或不带 `--burn`，走根本不预检的 `audio_only` 下载） | `retryable` +「远程任务可以重新获取素材并继续」+ `continue`（`recovery.py:909-919`） | 必然再失败，退出码 2。`downloaded_media` 有效，不会重下 | 新建 Job，带 `--subtitles`；或手动下载带音轨的视频，用本地文件 |
| ② 带字幕的 Job 跑 `rebuild-source --strategy asr` 遇无声源（本地、远程都会） | `manual_fix` +「ASR 源字幕重建尚未完成」+ `rebuild-source`（`recovery.py:845-857`） | 必然再失败，退出码 2；`run` 的失败输出下一行还推荐同一条命令 | 没有现成命令能救，只能新建 Job |
| (a) `run silent.mp4` | `unrecoverable` + 通用原因，无命令 | — | 新建 Job，带 `--subtitles` |
| (c) `--subtitles --align-subtitles` | 同上 | — | 新建 Job，去掉 `--align-subtitles` |
| (d) `--source-strategy asr`，无字幕 | 同上；报错只说「补 `--subtitles`」 | 照做但保留 asr，会撞上 (e) | 新建 Job，带 `--subtitles`，strategy 用 auto 或 subtitles |
| (e) `--subtitles --source-strategy asr` | 同上；报错说「去掉这些选项」，列的却是三个选项的全集 | — | 新建 Job，strategy 用 auto 或 subtitles |

另有三点：

- **批处理汇总丢根因**。`batch-continue` 先把 `item["error"]` 清成 None（`batch.py:310`），再把 `manual_fix` / `unrecoverable` 条目标成 failed，条目上只留 `recovery_plan`（`batch.py:372-383`）。所以「没有音轨」在批处理汇总里完全消失。`status` 的原因改对后，批处理跟着变对，不用单独改。
- **②是 `rebuild-source` 自己造出来的**。它在任何失效之前已经现场探测过媒体（本地 `resume.py:466-475`，远程 `:458-463`），手上有新鲜的 `has_audio`，却继续摘登记、写 `source_rebuild_requested=True`、`save_job`，最后才在 normalize 被拒。
- **旧版本留下的②不带任何可识别的文本**。PR-b 之后的 error 是无前缀的中文文案，PR-b 之前是 ffmpeg 的 stderr。所以只靠错误文本里的标记识别，修不到这些已经卡住的 Job（第一轮审查 H2）。

**目标**：

1. 源媒体没有音轨导致的转写失败（包括旧版本留下的），`status` 一律归 `manual_fix`，原因点名「没有音轨」，并给出**对这个 Job 真正可执行**的出口。
2. `rebuild-source` 在动 Job 之前拒绝无声源。
3. 报错文案点名实际生效的选项（修 ④）。

**非目标**见文末「不做的事」。

## 方案

### 1. 按 Job 状态识别无声失败，不往错误文本里加标记

第一稿给 `_reject_silent_source` 的报错加标记，再让 `status` 按标记识别。第一轮审查指出它有三处毛病：

- 修不到旧 Job（H2）；
- 标记会跨运行残留，盖过之后的上游失败（H3）；
- 会和 E16 的标记同时出现（H1）。

E16 当初只能用文本标记，是因为「站点有音频格式」这个事实只出现在那一次下载里，不进任何 artifact。这里不同：「源没有音轨」就写在已登记的 `media_info`（`media.json`）里，`status` 可以直接读状态。

`pipeline/common.py` 新增唯一只读谓词 `source_no_audio_failure(job) -> str | None`，与 `source_audio_missing_failure` 并列。下面四条**同时**成立时，返回无声源的路径字符串（`media_info` 记的 `path`）：

1. `NORMALIZE_AUDIO` 为 FAILED。
2. 它的上游 stage 都**不**是 FAILED。这一条修 H3：上游失败更新，下游的 FAILED 是上一轮的残留。上游列表在 `common.py` 手写成模块常量 `(INSPECT, ACQUIRE, IMPORT_SUBTITLES)`，注释写明：运行时 `IMPORT_SUBTITLES` 排在 normalize 之前，与 `StageName` 枚举顺序（`models.py:12-24`）不同；`stages.py` 只有跳过表，没有可以推导的全量顺序表。
3. `media_info` artifact 的 checksum 有效（复用 `valid_artifact_path`，走既有的记忆化校验）。
4. 它的内容严格满足 `has_audio is False`，且 `format_name != "remote"`。缺键、类型不对或 JSON 解析失败一律视为不命中。`format_name` 这一条排除 `media_info_from_remote_metadata` 合成的那份：没真下载过，不知道有没有音轨。

几点说明：

- **为什么能用这四条判定根因**：源确实没有音轨时，normalize 的失败必然由它导致，无论报错是 PR-b 的文案、更早的 ffmpeg stderr，还是将来别的写法。所以谓词不读 `error` 文本。旧版本卡住的②（rebuild-source 已写下真实探测的 `media.json`）、PR-b 之前的 Job 都能命中。
- **不会残留**：任何一次跑通 normalize，`NORMALIZE_AUDIO` 都会变成 SUCCEEDED（`common.py:193-197`），谓词自然不再命中。
- **status 读 artifact 内容有先例**：`_load_qa_report`、`source_revisions_at_risk` 都这样做，不碰源媒体，不违反「status 不现场探测」的约定（第二轮审查已核实）。
- **I/O 开销**：谓词要读 `media.json` 并校验 checksum。`status` 本来就对全部 artifact 做 checksum 校验，有记忆化，同一次判定内同一文件只哈希一次，所以只多一次小 JSON 解析。实现时复用既有的有效性判定入口，不另起一份 checksum 逻辑。
- **测试不用大改**：`_reject_silent_source` 的判定和退出码都不变，PR-b 的 11 个用例只因文案变化（第 2 节）调整断言。

### 2. 出口文案按 Job 配置生成，报错与 `status` 共用一份

`pipeline/common.py` 新增纯函数 `silent_source_exit_hint(job) -> str`，只读 `job.config` 与 `job.input`，返回「为什么需要音频 + 去哪儿」。

规则按顺序取第一条命中的：

| 条件 | 「为什么需要音频」点名 | 出口 |
| --- | --- | --- |
| `source_rebuild_requested` 为真 | `rebuild-source --strategy asr`（**不**点名 `--source-strategy asr`：那是 rebuild 自己写进去的，`resume.py:490`，用户没用过，修 M3） | 有 `subtitles`：新建 Job，提供同一份源字幕，不做 ASR 重建（保留源字幕原时间轴）。无 `subtitles`：新建 Job 并提供源字幕（`--subtitles`） |
| `source_strategy == asr` | `--source-strategy asr` | 新建 Job 并提供源字幕（`--subtitles`），`--source-strategy` 用 auto 或 subtitles |
| `align_subtitles` 为真 | `--align-subtitles` | 新建 Job，提供同一份源字幕，去掉 `--align-subtitles`（保留源字幕原时间轴） |
| 有 `subtitles` | 通用句：当前 Job 需要音频才能生成源时间轴（现有路径都到不了这一行，`remote.py:363`，属防御性兜底，修 L1） | 新建 Job，提供同一份源字幕，并加 `--source-strategy subtitles` |
| 其余 | 转写需要音频 | 新建 Job 并提供源字幕（`--subtitles`） |

两条附加规则：

- **远程 Job**（`job.input` 是 http(s) URL）在上面的出口后再加两句：
  - 「新建 Job 时 `--subtitles` 不能与 `--youtube-subtitles` 同用；平台提供字幕的话，也可以用 `--youtube-subtitles --subtitle-language LANG --source-strategy subtitles` 直接用平台字幕（只有自动字幕时再加 `--allow-auto-subtitles`）」。写法与 `local.py:331-334` 的现成文案一致。这一条修 L4 与第二轮 N3。
  - 「如果站点其实有音频，可以手动下载带音轨的视频，改用本地文件运行」。这一条修 M2：预检失败时下到的无声文件，根因可能就是 E16。
- 不做「多项同时生效」的组合。`--align-subtitles` 与 `--source-strategy asr` 在 CLI 层互斥（`workflow.py:186`）；`rebuild-source` 会把 `align_subtitles` 写回 False（`resume.py:492`）。所以按顺序取第一条就够了。

为什么出口一律是「新建 Job」：调研确认，已有 Job 上没有任何命令能把 `source_strategy` / `align_subtitles` / `source_rebuild_requested` 改回去，全仓只有 `resume.py:490-492` 写这三个键，而且只写 asr / True / False。

`_reject_silent_source` 的文案改为 `源媒体没有音轨，无法转写：{source}；` 加 `silent_source_exit_hint(job)`。`status` 用同一个函数，两边说法逐字一致。

### 3. `status`：无声失败归 `manual_fix`，不给命令

插入位置：`recovery.py` 的 `source_cues is None` 块内，**T7 守卫之后、`source_rebuild_requested` 分支之前**：

```
silent_source = source_no_audio_failure(job)
if silent_source is not None:
    if source_audio_missing_failure(job) is not None:      # 修 H1，与 T7 块内同构
        return _source_audio_missing_manual_fix(plan)
    reason = "源媒体没有音轨（" + silent_source + "），当前 Job 无法生成源时间轴。" + silent_source_exit_hint(job)
    return plan("manual_fix", reason, primary_command=None)
```

为什么放在这里：

- **在 T7 之后**：`continue` 的执行顺序是 E16 提前拒绝 → T7 守卫 → 转写（第一轮审查已核实）。`status` 要和先失败的那一条对得上。
- **先判 E16（防御性）**：上游条件（第 1 节第 2 条）已经排除了「ACQUIRE 上的 E16 是更新的失败」这一情形。E16 记在 `RENDER`（原子 `burn` 补下载）而同时有无声失败的组合，现有流程造不出来（`rebuild-source` 会复位 RENDER，`resume.py:503-512`），只能手工改 `job.json` 得到。分支内仍先判 E16，因为 `continue` 对 E16 最先拒绝，写法与 T7 块内同构，代价只有一行。
- **在 `source_rebuild_requested` 之前**：修掉②，旧 Job 也覆盖到（第 1 节）。
- **自然排在远程 `retryable` 之前**：修掉①。远程 Job 只要真下载了，`remote.py:514` 就会真跑 `probe_media`，`media_info` 是真实探测结果。
- **不提「原位换文件后 continue」**：第二轮审查实测（实验 `o5`），本地 `continue` 走 `resume_job`，直接读盘上旧的 `media.json`，复核也不刷新它。换成 10 秒、640x360、带音轨的文件后，Job 能走到 complete，`media.json` 却仍是 5 秒、320x240、无音轨。过期的时长和画幅会进分段裁剪、QA 越界判定与布局 QA（推断），碰到不可破坏约束 1 和 4。所以本地和远程的出口统一为「新建 Job」，不推荐这条路径。原位换文件后 `media.json` 过期，是早于本方案就存在的问题，登记为残留（见「不做的事」）。

`primary_command` 留空，理由与 T7 相同：出口是新建 Job，要用户自己的字幕路径，没法替用户拼命令。CLI 失败路径的 `_recovery_plan_for_sink`（`cli.py:1767`）打印的是同一份计划，所以 `run` / `continue` / `rebuild-source` 失败时的「恢复建议」也随之变对。

### 4. `continue` / `resume` 不加提前拒绝

与 E16 不同，这里**不**在 `continue` 开头拒绝：

- **重跑几乎没有代价**。E16 提前拒绝是为了省一次必然白费的视频下载。这里本地不用下载；远程 `downloaded_media` 有效时直接复用，调研和第一轮审查都实测过下载 0 次。重跑只多一次 ffprobe，就会在 normalize 被同一个拒绝挡住。
- **提前拒绝没有收益，反而多一处判定**。重跑的结果与提前拒绝相同（同一句报错、同一个退出码），只是晚一次 ffprobe；再加一道拒绝，就要多维护一处与 `_reject_silent_source` 同口径的判断。
- **远程 `downloaded_media` 失效时会重下**。这本来就是 `continue` 对失效 artifact 的既有行为，下到的若仍无声，会再次落到本分支。

### 5. `rebuild-source` 在动 Job 之前拒绝无声源

在 `resume.rebuild_source` 已有的两处探测之后、任何写盘之前加判断。条件是 `word_transcript is None and normalized_audio is None`，即没有任何转写 checkpoint。有 checkpoint 就沿用 checkpoint，不需要音频；这样写还与远程分支同口径（修 L2）。

- **本地**：`probed = probe_media(source)` 之后、`write_json(media.json)` 之前，`probed.has_audio` 为假即拒绝。注意本地这里原本的 `has_checkpoint` 把 `media_info` 也算进去，判断条件不能直接复用它：「`media_info` 失效、`normalized_audio` 有效」时，现行代码能成功，不应拒绝。
- **远程**：`reusable_remote_media_info` 探测之后，`has_audio` 为假即拒绝。`reusable_remote_media_info` 为 None（没有可复用的下载文件）时不拦，照旧重新下载；下到的若无声，会在 normalize 被拒，再由第 3 节给出出口。

拒绝抛 `UserInputError`，退出码 2。文案：

> 源媒体没有音轨，无法用 ASR 重建源时间轴：{source}；本次未改动 Job。

第一稿还写了「现有源字幕保持原样」，旧②Job 上这句不对（源字幕早已被摘掉），已删去（修 L3）。随后 `_recovery_plan_for_sink` 打印的恢复建议来自第 3 节：旧②Job 得到「新建 Job」，一个正常的、带有效源字幕的 Job 则走到它原本的分支。

拒绝发生时什么都不写：不写 `media.json`、不摘登记、不发事件、不 `save_job`。`_cmd_rebuild_source`（`cli.py:2248`）没有自己的 stage 记账。

## 不做的事

- **不新增「撤销重建」或 `rebuild-source --strategy subtitles`**。调研在 Job 副本上验证过：把 `source_strategy` 改回 auto、删掉 `source_rebuild_requested` 后，`continue` 能以退出码 0 跑完，说明数据够用，缺的只是入口。但第 5 节已经阻止新的②发生，剩下的只是本版本之前已经卡住的 Job，`status` 现在会把它们正确导向新建 Job。为此加一个新命令面不值得；如果你认为值得，单独立项。
- **修法 (c)**（`--audio-multistreams`）与 PR-a 的其他残留（原子 `burn` 补下载重下、预检失败不拦、插入点之前的分支）照旧挂在 HANDOFF。其中「插入点之前的分支」已于 2026-12-14 由 [E16 遗留小修方案](E16_STATUS_LEFTOVERS_PLAN.md) 处理。
- **`subtitle_resumable` 不动**。它只认 `input_kind == "subtitle"`（`recovery.py:818-820`），与本问题无关。
- **原位换源文件后 `media.json` 过期**（第二轮审查 N1 发现，早于本方案存在）：本地 Job 的 `continue` / `resume` 不刷新 `media.json`，换了源文件后会带着旧的时长和画幅跑完。本方案只保证不推荐这条路径；问题本身登记进 HANDOFF，另行立项。**已处理（2026-12-12）**：由 [本地源媒体身份方案](LOCAL_SOURCE_IDENTITY_PLAN.md) PR1 处理，换源后还有工作要做的 `continue` 与 `resume` / `rebuild-source` 一律拒绝，`status` 归 `manual_fix`（已完成的 Job 保持 complete 并加注）；原子命令由 PR2 的 [CLI 命令入口门](LOCAL_SOURCE_CLI_GATE_PLAN.md)（2026-12-13）在执行之前拒绝。
- **「合成 `media_info` + `xvt resume`」这条窄路径**（推断）：会跳过拒绝，落到 ffmpeg 报错。这时 `media_info` 是合成的（`format_name == "remote"`），谓词不命中，`status` 退回原有行为，不会比现在更差。登记为残留。

## 最脆弱的假设

**本方案假设：`media_info` 记录的就是 normalize 实际处理的那个文件。**

- 本地 Job 的 `media.json` 由 `run` 现场探测 `job.input` 写下；`continue` / `resume` **不**刷新它（第二轮审查实测，纠正了第二稿的错误陈述）。
- 远程 Job 的 `media.json` 由 `remote.py:514` 对下载文件探测写下。

唯一已知的脱节路径是本地原位换源文件。这时 `media.json` 仍记无声，normalize 的复核却会看到新文件：

- 新文件仍无声：谓词命中，结论正确。
- 新文件有音轨：`continue` 会越过 normalize，`NORMALIZE_AUDIO` 变成 SUCCEEDED，谓词不再命中，`status` 不会误报。

所以脱节不会让本方案给出错误结论。它带来的「旧元数据跑完全程」是既有问题，已登记为残留（后由 [本地源媒体身份方案](LOCAL_SOURCE_IDENTITY_PLAN.md) PR1 处理：登记了身份的 Job 换成内容不同的文件后，`continue` 在入口就拒绝，走不到 normalize 的复核）。

第二个假设：手写的上游列表 `(INSPECT, ACQUIRE, IMPORT_SUBTITLES)` 就是 normalize 之前全部可能失败的 stage。将来如果在 normalize 之前新增 stage，要同步这个常量；测试里用「每个上游 stage 单独 FAILED 都不命中」逐一钉住。

## 改动面

**源码 4 个文件**：`pipeline/common.py`（谓词与 hint）、`pipeline/transcription/local.py`（文案）、`pipeline/transcription/resume.py`（提前拒绝）、`recovery.py`（新分支）。

- 不改 `errors.py`。
- 不需要经 `pipeline/__init__` re-export：`recovery.py` 沿用函数级 `from xvt.pipeline.common import ...` 的既有写法；`local` → `common` 在依赖白名单里。

**测试 4–5 个文件**；**文档约 8 个文件**（见下）。代码加测试不超过 10 个文件，不拆 PR。

**协议面**：

- 无新事件、无新 artifact、无 CLI 参数变化，`job.json` 结构不变。
- `_reject_silent_source` 的文案变化会进 `job.json` 的 stage `error`。它不进 provider 协议快照，验证时跑 `tests/test_provider_protocol_snapshot.py` 确认 golden 不变。
- `rebuild-source` 对无声源由「改了 Job 再失败」变为「不改 Job、直接拒绝」，属于用户可见的行为变化，写进 CHANGELOG 与 README。

## 测试

标「红」的用例在旧代码上应当失败。

1. **谓词**（`test_source_audio_missing.py` 新类或新文件）：
   - 命中：本地真探测的无声 `media.json`，加上 NORMALIZE_AUDIO FAILED。
   - 不命中：
     - 上游 ACQUIRE FAILED（H3 的残留场景，按审查实验 `o2` 构造：先无声失败，再网络失败）；
     - 上游 INSPECT、IMPORT_SUBTITLES 各自单独 FAILED；
     - `media.json` 缺 `has_audio` 键或无法解析；
     - `media_info` checksum 失效；
     - `format_name == "remote"`；
     - `has_audio` 为真；
     - NORMALIZE_AUDIO 不是 FAILED。
   - 旧文本：error 为 PR-b 无前缀文案、或 ffmpeg stderr 时，照样命中（H2）。
2. **`silent_source_exit_hint`**：上表五行逐一断言；远程 Job 附加的两句；rebuild 行不点名 `--source-strategy asr`。
3. **`_reject_silent_source`**：PR-b 的 11 个用例只改文案断言。判定逻辑不变，所以复核、同源、合成跳过这些用例应当照常通过。
4. **`status`**（`test_recovery.py`，远程复用 `test_source_audio_missing.py` 的 `_StubbedRemote`）。断言一律用新分支**独有**的文本「当前 Job 无法生成源时间轴」，不用「没有音轨」：E16 的文案也含这几个字（修 M4）。
   - 本地 (a)(c)(d)(e)：`manual_fix`，原因含对应出口，`primary_command is None`（红）。
   - 远程无声下载：`manual_fix`，不再是 `retryable` + `continue`（红）。
   - 远程不带 `--burn` 的 `audio_only` 下载到无声文件：同上（红）。
   - 旧②：真跑旧流程造出的 Job，error 无前缀，带 `source_rebuild_requested`。得到 `manual_fix`，不再推荐 `rebuild-source`（红）。
   - H1：按审查实验 `o1` 构造「NORMALIZE_AUDIO 无声失败 + 之后 ACQUIRE 上的 E16」，得到 E16 的 manual_fix。再加一例手工构造的「E16 记在 RENDER」（防御性判定，现有流程造不出），同样得到 E16 的 manual_fix。
   - H3：按 `o2` 构造，得到 `retryable` + `continue`，与现行一致。
   - T7 与无声同时成立：T7 优先。
   - 不该红时不红：`test_recovery.py:250` / `:263` / `:275` / `:912` 与 `test_workflow.py:1684` 这些不带无声 `media_info` 的既有用例原样通过。
5. **`rebuild-source`**（`test_rebuild_source.py`）。替换**调用点上的名字** `xvt.pipeline.transcription.resume.write_json` / `save_job` / `add_artifact`（替换定义处会让调用次数恒为 0、测试假绿），断言**调用次数为 0**，再加 `job.json` 字节不变。先用一个有音频的对照用例确认替换生效、调用次数大于 0。只比对 `media.json` 字节证伪不了：`probe_media` 是确定性的，重写出来的内容逐字相同（修 M5）。
   - 本地无声、无 checkpoint → `UserInputError`（红）。
   - 远程可复用媒体无声 → 同样拒绝（红）。
   - 旧②Job 再跑 `rebuild-source` → 拒绝，且 CLI 打印的恢复建议不再是 `rebuild-source`（红）。
   - `media_info` 失效、`normalized_audio` 有效、源已无声 → 不拦，沿用 checkpoint（钉住 L2）。
   - 有音频 → 既有用例不变。
6. **端到端入口**：本地 `run` / `continue` / `resume` 与远程 `run` / `continue` 失败后，`status` 都落到新分支。这组用例只替换网络与模型调用，媒体探测真跑。
7. **批处理**：`batch-continue` 遇无声条目，条目 `recovery_plan.reason` 含新分支独有文本。
8. **谓词随 normalize 成功解除**：本地无声失败后，把原路径换成有音轨的文件跑 `continue` 越过 normalize，之后 `status` 不再落到新分支。这条只钉住谓词不残留，不代表推荐这条路径（见第 3 节）。

**变异验证**（落地后实测，每一种至少让一条测试变红）：

- 删掉 `status` 新分支；
- 把它挪到 `source_rebuild_requested` 之后；
- 去掉分支内的 E16 优先判定；
- 谓词不检查上游 FAILED；
- 上游列表漏掉 `IMPORT_SUBTITLES`；
- 谓词不检查 `format_name`；
- `has_audio is False` 放宽为 `not has_audio`（缺键会误命中）；
- 谓词改为只认 error 文本（模拟第一稿）；
- `rebuild-source` 的判断挪到 `write_json` 之后；
- `rebuild-source` 判断条件改回本地的 `has_checkpoint`；
- hint 的 rebuild 行点名 `--source-strategy asr`。

## 验证命令

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

另外在 scratchpad 用 `ffmpeg -f lavfi -i color=c=black:s=320x240:d=5 -an silent.mp4` 复跑调研的 (a)–(e) 与②，逐条确认 `status` 输出符合第 3 节。调研留下的旧②Job（`out-b`、`out-r1`）在新代码下也要跑一遍 `status`。

## 文档（审查通过后更新）

- **`docs/RECOVERY.md`**：
  - E16 章节补无声失败的 `status` 分类，以及 `source_cues is None` 块的判定顺序；
  - 改写 `:368` 一带「两种出口」整段。
- **`skills/video-translate/SKILL.md`**：第 35 行讲 rebuild-source 的出口，第 166 行写着「中断后照 status 跑 rebuild-source」，两处都要改（修 M6）。
- **`AGENTS.md`** 代码结构表：`common` 的新谓词与 hint；`local` / `resume` 的行为。
- **`README.md`**：`rebuild-source` 对无声源的行为。
- **`CHANGELOG.md`**、**`HANDOFF.md`**。
- **状态回填**：E16 方案文档里 PR-b 的残留标为已处理，2026-11-01 发现清单的 E16 同步。

## 第一轮对抗审查修订记录

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| H1 | 无声与 E16 两个失败会同时出现在一个 Job 上 | 分支内先判 E16；上游条件也挡掉一部分 |
| H2 | 文本标记修不到旧Job，提前拒绝还会把它们变成零动作死循环 | 改为按 `media_info` 状态识别，放弃文本标记 |
| H3 | 残留标记盖过之后的上游失败 | 谓词要求上游 stage 都不是 FAILED |
| M1 | 「换了文件可以 continue」对远程 Job 不可执行 | 第二稿改为只对本地 Job 输出；第三稿整句删除（见第二轮 N1） |
| M2 | 远程无声的根因可能是 E16，漏了「手动下载用本地文件」的出口 | 远程 Job 的 hint 加这条出口 |
| M3 | rebuild 写的 `source_strategy=asr` 会被误点名；组合用例不可达 | rebuild 行优先、不点名 asr；去掉组合用例 |
| M4 | 断言「没有音轨」分不清新分支与 E16 分支 | 断言新分支独有的文本 |
| M5 | 字节比对证伪不了「判断挪到 `write_json` 之后」 | 改为替换后断言调用次数为 0 |
| M6 | 文档清单漏了 SKILL.md 与 RECOVERY 的一段 | 补进清单 |
| L1 | 规则表第 4 行的例子不成立 | 改为「只有 legacy 路径可达」 |
| L2 | 判断条件会误拒「`media_info` 失效、`normalized_audio` 有效」 | 条件改为 `word_transcript is None and normalized_audio is None` |
| L3 | 「现有源字幕保持原样」对旧②Job 不准确 | 删去 |
| L4 | `--youtube-subtitles` 的出口不完整 | 远程 hint 补互斥说明与平台字幕出口 |
| L5 | 行号 | `batch.py:309` 改为 `:310` |

## 第二轮对抗审查修订记录

第二轮结论：没有阻断、没有高，改完三条「中」即可进入开发，由主会话对照清单核对。

| 编号 | 问题 | 处理 |
| --- | --- | --- |
| N1 | 本地 `continue` 不刷新 `media.json`，「原位换文件后 continue」会带着旧时长和画幅跑完 | 删掉这句，出口统一为新建 Job；改正「最脆弱的假设」；测试 8 只钉谓词不残留；既有问题登记为残留 |
| N2 | `stages.py` 没有可推导的全量顺序表，枚举顺序与运行顺序不同 | 上游列表手写常量并注释；补 IMPORT_SUBTITLES 用例与变异 |
| N3 | 平台字幕出口漏了 `--subtitle-language` 与 `--allow-auto-subtitles` | 按 `local.py:331-334` 的写法补全 |
| L-a | 规则表第 4 行现有路径都到不了 | 注明防御性兜底 |
| L-b | 谓词返回 `Path` 却拼接字符串 | 签名改为 `str \| None` |
| L-c | 读 JSON 应严格判 `has_audio is False` | 写进谓词条件，补用例与变异 |
| L-d | 「E16 记在 RENDER」与无声共存只能手工构造 | 如实写成防御性判定 |
| L-e | 替换错位置会让调用次数恒为 0 | 写明替换调用点名字，并加有音频的对照用例 |
| L-f | 谓词只有 recovery 用，可放进 `recovery.py` | 不采纳：与 `source_audio_missing_failure`、`source_revisions_at_risk` 同类的只读谓词都放在 `common`，保持一处 |

## 实施记录

- 改动：源码 4 个文件与第 1–5 节一致（`pipeline/common.py` 的 `source_no_audio_failure` / `silent_source_exit_hint`、`transcription/local.py` 文案、`transcription/resume.py` 的 `_reject_silent_rebuild`、`recovery.py` 新分支），无协议面变化。
- 测试：新增 25 个测试、45 个子测试。`tests/test_silent_source_status.py`（20 个）覆盖第「测试」节 1、2、4、6、7、8：谓词、hint、`status` 新分支与端到端入口、批处理、谓词随 normalize 成功解除；`tests/test_rebuild_source.py::SilentRebuildSourceTest`（5 个）覆盖第 5 条，含有音频的对照用例。`tests/test_pipeline_transcription.py` 实际只有 1 个用例（`--align-subtitles` 那条）因文案变化改断言，其余 PR-b 用例的断言在新文案下仍成立（例如无字幕那条断言的「新建 Job 并提供源字幕（--subtitles）」原样保留），未改。
- 与方案的偏差：
  - 谓词与 `status` 的用例没有分散进 `test_source_audio_missing.py` / `test_recovery.py`，集中放在新文件 `tests/test_silent_source_status.py`：这些用例要真跑 ffprobe 才能得到真实的 `has_audio=False`，而 `test_source_audio_missing.py` 的 `_StubbedRemote` 会把 ffprobe 一并桩掉。新文件只替换 `inspect_remote` / `download_remote_media`（网络）与 ASR。
  - 造无声 / 有音轨小视频的 lavfi helper（`make_lavfi_media`、`media_tools_available`）放进共享的 `tests/ffmpeg_support.py`，供两个测试文件共用；视频编码用 FFmpeg 内置 `mpeg4`，不依赖 libx264。
- 审查与验证：方案经两轮独立 subagent 对抗审查（修订记录见上两节）；代码经一轮 `/check`，无阻断 / 高 / 中问题。「测试」节变异清单逐项注入，加上一项「asr 行排到 rebuild 行之前」，共 12 项，每项至少让一条测试变红，还原后 `git diff -- src` 与注入前逐字节相同。真实 CLI 复跑 (a)–(e)、② 与旧 Job（本地 `out-b`、远程 `out-r1` 的副本），`status` 输出与第 3、5 节一致。
- 残留：见「不做的事」，另加一条实施时确认的：源字幕 QA 有 error 时推荐 `rebuild-source` 的分支（`recovery.py` 约 1030–1045 行）用的 `_source_can_be_rebuilt` 不看音轨，理论上可能对无声源推荐它；`rebuild-source` 现在会不改 Job 直接拒绝，危害小，实测未找到触发路径。**已处理（2026-12-14）**：[E16 遗留小修方案](E16_STATUS_LEFTOVERS_PLAN.md) 找到了真实触发路径（远程平台字幕时间轴有 error、源无音轨），`_source_can_be_rebuilt` 改看登记的音轨，这一支改给专用的 `manual_fix`。全部残留已登记进 HANDOFF「下一步待办」第 1 条。
