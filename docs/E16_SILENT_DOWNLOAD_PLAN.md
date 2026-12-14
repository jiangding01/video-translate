# E16 修复方案：远程视频下载后，无声就 fail closed

处理 [2026-11-01 发现清单](REVIEW_FINDINGS_2026_11_01.md) 的 E16。调研结论见 [E16 调研](reviews/e16-silent-video-download-2026-11-29.md)。

调研结论有三点：
- 纯视频流缺 `acodec` 时，yt-dlp 会交出一个无声的视频文件，原因有两条机制：YouTube 选择器里 `bv` 选不出这条流，退到 `b`；其他站点选择器的 `_merge` 把真音频 pop 掉了。
- **不开 `--audio-multistreams`，任何纯选择器方案都修不了。**
- XVT 的直接下载路径完全不校验音频。「已有平台字幕或用户源字幕 + `--burn`」的 Job 会一路静默跑完，交出无声成品，违反不可破坏约束 4。

本方案**不动选择器**，在下载之后加一道确定性的闸门。

## 方案

### 1. 预检顺带判断「格式清单里有没有音频格式」

`_probe_download_size`（`download.py:280`）本来就跑 `--dump-single-json`，返回的 JSON 里有完整的 `formats` 列表。在 `_DownloadSize` 上加一个字段 `audio_available: bool | None`：

- 新增纯函数 `_has_audio_format(formats) -> bool`。只要有任意一条格式满足下面任一条件，就判为「有音频格式」：
  - **`vcodec == 'none' and acodec != 'none'`**：这就是 yt-dlp 自己判断 `ba` 用的谓词，`acodec` 缺省也算。**这是第一条判据，也是 E16 最主要那条路径唯一能命中的判据**：yt-dlp 为 HLS 的 `EXT-X-MEDIA TYPE=AUDIO` 生成的格式只有 `'vcodec': 'none'`，没有 `acodec`、`abr`、`asr`，`ext` 取调用方传入的值，generic 传的是 `mp4`（`extractor/common.py:2311-2327`，主会话已复核；第一轮审查用离线 `--dump-single-json` 实测，原来的三条判据全部判假）；
  - `acodec` 是真实编码名（不是 None，也不是 `'none'`）；
  - `abr` 或 `asr` 为正数；
  - `ext` 属于常见音频扩展名：`m4a`、`mp3`、`aac`、`opus`、`ogg`、`oga`、`wav`、`flac`、`weba`。
- 排除项：storyboard（`mhtml`）显式写了 `acodec: 'none'`，第一条判据会排除它（审查实测）。E16 的视频流 `vcodec` 不是 `'none'`、`acodec` 缺省、没有 `abr`/`asr`、`ext` 为 `mp4`，四条判据都不成立，不会被误判。
- 预检失败（解析失败、命令失败）时为 None，与现有的「未知就跳过」口径一致。

### 2. 直接下载完成后用 ffprobe 核对

`download_remote_media` 的**直接下载路径**（无 Cookie / 非 YouTube，`audio_only=False`，`_selection is None`）在拿到下载文件之后、返回之前：

- **只在预检的 `audio_available is True` 时**调用 `probe_media(downloaded, runner=runner)`。两个调用方下载之后本来就会 probe（`remote.py:508`、`burnin.py` 补下载），所以这不会多出一种新的失败方式；传入 `runner` 是为了让测试桩能接到 ffprobe。
- 如果 `has_audio` 为假，**并且**预检的 `audio_available is True`：删除这次刚下载的文件（只删本次调用产出的那一个路径），然后抛出新增的 `SourceAudioMissingError`。它是 `DependencyError` 的子类，退出码 3，`category = "source_audio_missing"`，报错文案以固定标记 `[source-audio-missing]` 开头（这个标记定义为 `errors.py` 里的模块常量），指向根因。删除文件时如果抛 `OSError`，照样抛这个错误，并在文案里写明残留文件的路径：
  > 下载到的视频没有音轨，但该站点提供了音频格式：格式清单没有标注编码，yt-dlp 合并时丢弃了音轨（已知 yt-dlp 行为，见 E16）。可手动下载带音轨的视频后，用本地文件作为输入。
- `audio_available` 为 False（站点真的没有音频，比如无声片段），或为 None（预检失败、无从判断）时：**不拦**，行为与现在一致。

**为什么只拦「有音频格式却下到无声」**：远程视频本身无声也是合法输入（平台字幕 + 烧录）。fail closed 只针对「明明有音频，却因为 yt-dlp 的合并规则被丢掉」这一种矛盾状态。

**为什么删掉文件**：文件还没登记成 artifact。如果留在 `input/` 目录里，下次运行时 yt-dlp 会认为已经下载过，直接复用这个无声文件，导致同一个错误反复出现。删掉的只是本次调用自己产出的那一个文件。

**Cookie 比较路径不改**：它只服务 YouTube，而 YouTube 从 mimeType 解析 codecs，不会触发 E16。它本来就有「选中的格式有音频、实际下载却没有」的校验（`download.py:437`）。

**纯音频下载不改**：`bestaudio/best` 的判定要求 `vcodec == 'none'`，不受 E16 影响。

### 3. `status` 与 `continue` 不得推荐或执行一条必然失败的命令（第一轮审查 S2）

下载在 ACQUIRE 阶段失败时，`source_cues` 还没有登记。`recovery.py` 对这种远程 Job 走「重新获取并继续」分支，归为 `retryable` 并推荐 `continue`。但同一份格式清单交给 yt-dlp，结果是确定的，`continue` 会稳定地再失败一次，还白白重下一遍 GB 级的视频。这正是项目反复禁止的「推荐一条必然失败的命令」。

`error_category` 只写进事件，**不写进 `job.json`**：`StageRecord` 没有这个字段，`recovery.py` 也不读它（主会话已核实）。所以这里不改 `StageRecord` 的结构，而是：

- 在 `pipeline/common.py` 新增只读谓词 `source_audio_missing_failure(job) -> str | None`，作为**唯一实现**：Job 中**任意一个 stage** 为 `FAILED`、且持久化的 `error` 文本以 `[source-audio-missing]` 开头时，返回那段诊断文案，否则返回 None。
  - **为什么是「任意 stage」**（第二轮审查 S1，读码确认）：下载有两个入口，失败时记到的 stage 不同。转写阶段的下载由 `run_remote_transcription` / `resume_remote_transcription` 外层的 except 接住，记到 **ACQUIRE**（`remote.py:273-286`、`:547-560`）。烧录阶段补下载（`burnin.py:534`）发生在 `burn_translated_job` 的 `try` 里，此前 `current_stage` 已经设为 RENDER，所以会被通用 except 记成 **RENDER FAILED**。后者正是 E12 那条「三步重新下载」（`set-max-resolution` → 删除源文件 → `continue`）的入口。`set_stage` 写入的 `record.error` 会先经过 `redact_text`；这个标记是纯 ASCII 字面量，不会被脱敏改动。实现时要用测试钉住这一点。
- **`status`**：谓词命中时归为 `manual_fix`，`primary_command` 为 None。**插入两处**，都排在各自分支的 `retryable` 之前：
  1. `recovery.py:824` 的 `if source_cues is None:` 块内，紧挨着「远程任务可以重新获取并继续」那一支（约 `:876-891`）之前。它排在 `rebuild-source` 重建未完成、对齐死锁两条 `manual_fix` 之后，不会抢掉它们；E16 失败时 `media.json` 还没写盘，`resumable` 为假，也不会被前面的 `retryable` 抢先（第二轮审查读码确认）；
  2. 烧录分支：`source_cues` 有效、计划只剩 `render` / `burn` 时，在推荐 `continue` 重烧之前。
  `batch-continue` 会直接跳过 `manual_fix` 的条目（`batch.py:372`），分类自然随之改变。
  原因与出口照写。原因写明：该站点的格式清单没有标注编码，yt-dlp 合并时丢弃了音轨；出口是手动下载带音轨的视频，然后用本地文件新建一个 `run`（如果已有字幕，可加 `--subtitles`）。远程 Job 不能改指本地媒体，`relink-source-media` 不支持远程 Job。
- **`continue`**：谓词命中时，在重新下载**之前**就以同一段诊断失败，抛 `SourceAudioMissingError`，退出码 3，与首次失败的异常契约一致。位置放在 `continue_workflow` 的 `try` 里、转写腿判定（`workflow.py:1731` 一带）之前，这样会照常发出 `WORKFLOW_FAILED`；这一处同时挡住转写腿和烧录腿两个下载入口。（既有的 `pending_translation_import_blocker` 是在 `_ensure_translation` 里以 `ValueError` 抛出，位置与异常类型都不同，这里不照搬。）
- **再试一次的出口**：E16 在同一份格式清单、同一版 yt-dlp 下结果是确定的，所以只能新建 Job。README 写明「升级 yt-dlp 之后仍需新建 Job」。不把 yt-dlp 版本记进诊断来自动放行：那样会多出一套版本比对逻辑，只为一个低频场景（第二轮审查建议，取简单的写法）。
- 这个谓词只读，不写盘，与 `pending_translation_import_blocker` 同一种模式。

### 4. 转写前给出可读的报错

`pipeline/transcription/local.py` 的 `_normalize_audio`（约 `:53`）之前没有任何检查，ffmpeg 失败时用户只看到 stderr 原文。改为：在规范化入口处，**只有当调用方手里的 media_info 确实是对这份 `source` 的探测结果时**才做判定，即 `media_info.path == str(source)` 且 `media_info.format_name != "remote"`；此时 `has_audio` 为假，就以 `UserInputError`（退出码 2）报出「源媒体没有音轨，无法转写；如果已有字幕，请用 `--subtitles` 提供源字幕」，不再调用 ffmpeg。

调用方手里没有探测结果，或结果不是对这份 `source` 的探测时，**不额外探测**，保持现状。原因见第一轮审查 S1：不需要下载视频的远程 Job，`media.json` 是由 `media_info_from_remote_metadata` 合成的（`pipeline/common.py:134-147`），`has_audio=False`、`format_name="remote"`。如果这个 Job 之后由原子 `burn` 补下载了 `source_video`，`media.json` 不会刷新；若不加上面的同源条件，`resume` 会对一个其实有音轨的源误报「没有音轨」。`_normalize_audio` 只有两个调用方（`local.py:165` 经 `_normalize_audio_and_transcribe` 进入，以及 `remote.py:133` 的 legacy 路径），两者都持有 media_info（审查读码确认）。这一条覆盖「本地无声视频 + 需要转写」的情形，与第 2 条互补。

**设计调整（PR-b 的 /check 第一轮，MEDIUM-1 / MEDIUM-2）**：

- **拒绝前现场复核（MEDIUM-2）**：`resume` / `continue` 读的是旧 `media.json`，用户可能已在同一路径换上带音轨的文件。同源且记着无音轨时，拒绝前 `probe_media(source)` 再探测一次，有音轨就放行；复核本身失败（`OSError` / `RuntimeError` / `ValueError`）不拦，交给 ffmpeg。不刷新 `media.json`。**后续变化（2026-12-12）**：[本地源媒体身份方案](LOCAL_SOURCE_IDENTITY_PLAN.md) PR1 之后，登记了源身份的本地 Job 原位换文件会在 `continue` / `resume` / `rebuild-source` 入口就被拒绝，没有身份的旧 Job 换成大小不同的文件也会被 size 证伪拦下；这次复核只在「没有身份的旧 Job、换成大小完全相同的文件」时才走得到，「换上带音轨的文件后继续」不再是出口，出口一律是新建 Job。
- **两种文案（MEDIUM-1）**：判据是 `job.config["subtitles"]`（只在创建时由 `--subtitles` 写入；不用 `input_subtitles` artifact，平台字幕也登记成它）。没给源字幕：提示新建 Job 并加 `--subtitles`；给了却仍要规范化，只可能是显式要求用音频对齐或重建时间轴，此时提示去掉 `--align-subtitles` / `--source-strategy asr` / `rebuild-source --strategy asr`，保留源字幕原时间轴，而不是「请提供 --subtitles」。

## 不改的东西

- 选择器与排序参数（调研已证明改选择器无效或有害）。
- 烧录媒体 QA（`burnin.py:650` 的「源无声就放行」是对的，合法的本地无声视频需要它）。
- 事件与协议：不新增事件类型。新的 `SourceAudioMissingError` 沿用既有的失败事件，只是 `category` 字段取值为 `source_audio_missing`（`cli_failed` / stage 失败事件里本来就有 category 字段）。`StageRecord` 的结构不变。

## 已知残留

- **预检失败（`audio_available is None`）时不拦**，静默无声的风险在这条窄路径上依然存在。预检失败本来就少，而且失败时连站点有没有音频都无从判断，硬拦会误伤合法的无声视频。
- **修法 (c)**：探测到 E16 形状时只对这一次下载追加 `--audio-multistreams`，可以把无声成品真正修成有声。等有用户报告这类站点再做，登记为待决策。

## 最脆弱的假设

本方案假设 **`_has_audio_format` 的启发式判断既不漏判、也不误判**。两种失败的后果不同：

- **漏判**（有音频格式却判为没有）：不拦，退回现状的静默风险。后果是没修到，不会引入新错误。
- **误判**（把 E16 的视频流误当成音频格式）：E16 本来就该拦，没有影响。真正的风险是一个真正无声的站点里，有某条格式被误判为音频格式，导致合法下载被拒。缓解：四条判据都要求「这条格式明确是音频」：yt-dlp 的 `ba` 谓词（`vcodec == 'none'` 且 `acodec != 'none'`）、真实的音频编码名、`abr` / `asr` 为正、音频扩展名。纯视频流一般四条都不满足。第一轮审查实测，storyboard 显式写了 `acodec: 'none'`，会被第一条排除。

单元测试逐一钉住正例和反例：HLS 音频组格式（只有 `vcodec: 'none'`，`ext` 为 `mp4`）、E16 视频流、真音频、两侧 codecs 都缺的 DASH 音频、storyboard、纯视频 mp4、带音频的渐进流。

## 测试

1. **`_has_audio_format`**：上面列出的各种形状，逐一断言结果。
2. **直接下载路径（红先）**：预检的 info 是 E16 形状（`audio_available=True`），下载桩写出文件，`probe_media` 桩报 `has_audio=False`。断言抛出 `DependencyError`、报错文案包含根因、下载的文件已被删除。旧代码会直接返回路径，所以这条在旧代码上要以 `AssertionError` 失败。
3. **负向控制**：站点真的没有音频格式（`audio_available=False`）时照常返回；预检失败（None）时照常返回。
4. **端到端（平台字幕 + `--burn`）**：跑 `run` → 在下载阶段以 `SourceAudioMissingError` 失败，**不产出烧录成品**；`status` 归为 `manual_fix`，不推荐 `continue`；再跑 `continue`，在重新下载**之前**就失败（runner 桩断言 yt-dlp 的下载命令没有被第二次调用）。**注入方式**（第一轮审查 S3）：`remote.py:503` 调用 `download_remote_media` 时不传 `runner`，而默认值 `run_command` 在函数定义时就已绑定，patch `run_command` 不会生效；把整个 `remote.download_remote_media` 打桩掉又会绕过新闸门，测试永远是绿的。所以用 `functools.partial(真实的 download_remote_media, runner=桩)` 替换 `remote.download_remote_media`，保证新闸门真的被执行。打桩只替换 yt-dlp、ffprobe 和 FFmpeg。
4b. **`source_audio_missing_failure` 谓词**：ACQUIRE 为 FAILED 且带标记时命中；RENDER 为 FAILED 且带标记时也命中；其他错误、stage 不是 FAILED 时不命中；标记经过 `redact_text` 之后保持不变（第二轮审查已实测）。
4c. **烧录补下载的端到端用例**（第二轮审查 S1）：一个 `source_cues` 有效、`source_video` 失效的远程 Job，执行 `continue` → 烧录补下载以 `SourceAudioMissingError` 失败，记为 RENDER FAILED；`status` 归为 `manual_fix`；再跑 `continue`，在重新下载之前就失败。
5. **转写报错**：已探测为无音轨、且 media_info 与 source 同源的媒体进入规范化 → 报 `UserInputError`，ffmpeg 没有被调用。负向控制：有音轨时照常执行；**合成的远程 media_info（`format_name="remote"`）不拦**（S1 的回归用例，旧写法下应当误报）。
6. **离线格式选择测试补上 X1 形状**（「渐进低清 + 纯视频高清 + 分离音频」），断言 YouTube 选择器与非 YouTube 选择器在这种形状下各自的选择结果，作为以后改选择器时的回归守卫。
7. 协议快照与事件 golden 零 diff。

## 文档

- README：在远程下载部分写明「下载到无声视频而站点有音频时会拒绝，并给出原因」。
- RECOVERY：新的失败出口（退出码 3，文件已删除，`status` 归为 `manual_fix`，`continue` 会在重新下载之前就拒绝；出口是手动下载后用本地文件新建 `run`）。**不写「可以重试」**：结果是确定的。
- AGENTS：代码结构表 `download.py` 一行补上「直接下载后按 `_has_audio_format` 核对音轨」；`pipeline/common` 一行补上 `source_audio_missing_failure` 是「E16 下载失败」的**唯一**只读谓词，由 `status` 与 `continue` 消费；`errors.py` 一行补上新异常。
- CHANGELOG：Fixed，「远程下载静默产出无声视频」。
- 发现清单：E16 标为「已修 (b)」，并新增 (c) 待决策；同时把成因从推测更新为已确认。
- HANDOFF：**当前约 32.6KB，加条目之前必须先滚档。**

改动面：源码 6 个（`download.py`、`errors.py`、`pipeline/common.py`、`recovery.py`、`workflow.py` 的 `continue` 入口、`pipeline/transcription/local.py`），测试约 4 个，文档约 7 份，合计约 17 个文件，超出修改流程第 2 条的 10 个。可拆成两个 PR：**PR-a** 包含下载闸门与 `status` / `continue` 的谓词（第 1–3 节），**PR-b** 包含转写入口的可读报错（第 4 节）。PR-b 不依赖 PR-a，单独落地也可用；建议按此拆分、串行合并。

## 方案对抗审查记录

**第一轮**（2026-11-29，Opus，只读，离线 `--load-info-json` 实测）：1 个阻断、3 处应改，主会话复核后全部采纳，改出本版。

- **B1（阻断）**：原判据识别不出 E16 最主要那条 HLS 路径。yt-dlp 为 HLS 音频组生成的格式只有 `vcodec: 'none'`，没有 `acodec`、`abr`、`asr`，`ext` 为 `mp4`；按原判据 `audio_available` 为 False，闸门形同虚设，测试却会全绿。本版把第一条判据改为 yt-dlp 自己判断 `ba` 的谓词。
- **S1**：转写入口的检查会把合成的远程 media_info（`has_audio=False`）误当成真实探测结果。本版加上同源条件。
- **S2**：ACQUIRE 失败后，`status` 会推荐一条必然再次失败的 `continue`。本版新增标记、只读谓词，`status` 改为 `manual_fix`，`continue` 提前拒绝。
- **S3**：按原写法，端到端测试注入不进新闸门。本版改用 `functools.partial` 注入真实函数。
- **建议**：只在 `audio_available` 为 True 时才调 `probe_media`；删除文件失败照样抛错并写明残留路径。

确认成立的前提：storyboard 不会被误判（实测）；预检拿到的是全量格式列表，并且与下载看到同一组格式；删除只作用于 root 内本次调用产出的那个路径；`_normalize_audio` 只有两个调用方，都持有 media_info。

**第二轮**（复核，脱敏一条实测，其余读码）：没有阻断问题，1 处应改，审查者表示补齐后即可进入批准。

- **S1**：烧录补下载失败时记到的是 RENDER FAILED，而不是 ACQUIRE。原谓词只认 ACQUIRE，会漏掉 E12「三步重新下载」这条入口。本版改为「任意 stage」，`status` 两处插入，并补了端到端用例 4c。
- **建议**：再试一次的出口，取「README 写明升级 yt-dlp 之后仍需新建 Job」，不在诊断里记录 yt-dlp 版本。

确认成立的前提：
- 转写阶段的下载失败记到 ACQUIRE；
- 标记经过脱敏后不变（实测）；
- `status` 的插入点不会抢掉既有的 `manual_fix`；
- `batch-continue` 会跳过 `manual_fix` 的条目；
- PR-b 不依赖 PR-a。

## 验证

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

回滚：revert 即可，不涉及数据与 schema。

## PR-a 实施记录

- 两轮 `/check`：第一轮两条低优——`status` 口径收紧（删掉 `burn_is_the_rest` 条件）、导入路径与注释，已修；复审时问题清单为空。
- 变异验证：实现者 4 个、审查者 6 个，全部被杀。
- 端到端测试用 `functools.partial` 注入真实的 `download_remote_media`。
- X1 形状实测：两种选择器带 1080 上限都选 `dash-1080+dash-audio`。
- 已知残留：原子 `burn` 补下载遇 E16 后再跑仍会重下一遍（2026-12-14 归入「标记的生命周期」一族，仍待决策）；`status` 插入点之前的少数分支仍可能推荐 `continue`（`continue` 会拒绝兜底）——**已处理（2026-12-14）**：由 [E16 遗留小修方案](E16_STATUS_LEFTOVERS_PLAN.md) 在 `status` 最外层加 E16 包装，当时「只能靠手工破坏」的判断不对，Agent 等待态真实流程可达；预检失败时不拦；修法 (c) 待决策；PR-b（转写入口可读报错）未做。
- 全量测试数见 HANDOFF「当前快照」（1362 个测试、537 个子测试通过）。

## PR-b 实施记录

- 改动：`pipeline/transcription/local.py` 新增 `_reject_silent_source`，`_normalize_audio` 在调用 ffmpeg 之前调用它；新增 keyword-only 参数 `media_info`（无默认值），两个调用方（`_normalize_audio_and_transcribe`、legacy `remote._process_acquired_media`）显式传入。同源且复核仍无音轨才抛 `UserInputError`（退出码 2）；失败归属 `NORMALIZE_AUDIO`、`error_category=invalid_input`，本地 Job 的 `status` 归 `unrecoverable`。
- 审查：两轮 `/check`，第一轮 MEDIUM-1（两种文案）、MEDIUM-2（现场复核）已修，第二轮 no issues found。
- 变异验证：实现者 9 个、审查者 5 个，全部被杀。`tests/test_pipeline_transcription.py` 新增 11 个用例。
- 已知残留：①–④ 已由 [E16 A 组方案](E16_STATUS_SILENT_SOURCE_PLAN.md) 处理（`status` 按 `media_info` 状态识别无声失败并归 `manual_fix`，出口文案改由 `silent_source_exit_hint` 按 Job 配置生成，`rebuild-source` 在改动 Job 之前拒绝无声源）；原文保留如下。① 远程 Job 下到无声媒体而下载闸门没拦时，`status` 仍给 `retryable` + `continue`（`recovery.py:893-902`），必然再失败，且与文案「新建 Job」字面矛盾（既有问题）；② 本地带用户字幕的 Job 跑 `rebuild-source --strategy asr` 遇无声源时，`status` 再推荐 `rebuild-source`（`recovery.py:825-834`），文案「去掉选项」无法执行（既有问题）；③ 本地无声失败时 `status` 原因文案不点出「没有音轨」；④ `run --source-strategy asr` 不带 `--subtitles` 时文案只提示补 `--subtitles`，保留 asr 会再撞第二种文案。PR-a 的残留照旧。
