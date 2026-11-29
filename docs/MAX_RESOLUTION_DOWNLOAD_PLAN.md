# 下载侧画质上限（E12 第二期）方案

第一期（[烧录画质上限方案](MAX_RESOLUTION_PLAN.md)，PR #167、#168）已经落地：`--max-resolution N` 规定成品**短边**不超过 N，烧录时按需缩放。但下载仍按原画进行，同一段 4 分钟视频照样下载 2160p，再把 4K 解码、缩放，带宽、磁盘和 CPU 都多花了。本期让下载同样遵守这个上限，并顺带修复对抗审查实测出的一处**既有**格式选择缺陷。

本文是**第二版**，第一版的问题与改法见文末「方案对抗审查记录」。

## 关键事实

### yt-dlp 自带的 `-S res:N`（已核实）

- `utils/_utils.py:5422` 把 `res` 定义为 `min(height, width)`，也就是按**短边**计算。
- README 原文：`res:720 prefers larger videos, but no larger than 720p and the smallest video if there are no videos less than 720p`，并且说明这个规则对竖屏视频同样成立。
- 对抗审查用本机 yt-dlp 2026.11.23 的 `--load-info-json` 做了离线实测，结论成立：横屏多档时选中 1080p；竖屏选中 1080×1920；只有 2160p 时回退到 2160p；只有合并格式 `b` 时选中 1080p。

所以本期**不自己写 `[height<=N]` 过滤，也不另设回退分支**。

### `lang` 不只作用于音轨（审查 B1，已实测）

YouTube 提取器只给带 `audioTrack` 的格式填 `language`，纯视频流的 `language_preference` 一律是 -1（`yt_dlp/extractor/youtube/_video.py:3289-3304`）。但渐进流 18（640×360，自带音频）在多音轨视频里可能带着原音的 `language_preference=10`。

现在的选择器是 `bv*+ba/b`，其中 `bv*` 允许选中「带音频的视频流」。在 `-S lang,res` 下，`lang` 排在 `res` 前面，于是格式 18 会排到所有纯视频流之前，**整段视频只下到 360p**，带不带上限都是这样。这是**既有缺陷**，只在多音轨、且渐进流带原音标记时触发。同样，只要视频流之间的 `language_preference` 不同，`lang` 就会压过 `res:N` 的上限。

## 方案

### 1. 选择器：YouTube 改为 `bv+ba/b`，其他站点保留 `bv*+ba/b`（修 B1）

新增私有 helper `_video_format_selector(url) -> str`：YouTube 主机返回 `bv+ba/b`，其他站点返回 `bv*+ba/b`。主机集合沿用 `download_remote_media` 里判定「是否 YouTube」的那组主机名（`youtube.com`、`www.youtube.com`、`m.youtube.com`、`youtu.be`），把它提成模块常量，两处共用。探测、预检、直接下载三处都通过这个 helper 拿选择器。

**为什么只改 YouTube**（第二轮审查 S1，实测）：有一类非 YouTube 站点同时提供两种格式，**合并流比纯视频流清晰**，例如合并流 1080p、纯视频流只有 720p。`bv` 会跳过合并流，结果画质从 1080p 降到 720p，而原来的 `bv*` 能选中合并流。YouTube 的渐进流最高只有 360p，不存在这种形状，B1 也只在 YouTube 的多音轨视频上出现，所以只改 YouTube。

YouTube 用 `bv+ba/b` 的效果：

- `bv` 只选纯视频流，它们的 `language_preference` 都是 -1，`lang` 排序对视频选择不再起作用，视频只按 `res[:N]` 挑；
- `ba` 仍按 `lang` 挑原音音轨，[YouTube 下载画质修复](YOUTUBE_DOWNLOAD_QUALITY_PLAN.md) 要求的「原音优先」不变；
- 只有合并格式的站点（没有纯视频流）照旧回退到 `b`，与现在的行为一致。

对普通（单音轨）视频不会有变化：YouTube 的渐进流最高只有 360p，本来就不会成为最优解。

这是一处**用户可见的行为修复**，与是否设上限无关，CHANGELOG 单独写一条。`VIDEO_FORMAT_SELECTOR` 常量（`download.py:23`）保留 `bv*+ba/b`，作为非 YouTube 站点的选择器，另新增 YouTube 用的常量。`tests/test_download.py:219-226` 中断言「探测与下载的 `-f` 都等于该常量」的地方，要改为按 URL 断言，YouTube 与非 YouTube 各一例。

**还有一处既有缺陷，本期不修，只登记**（第二轮审查 S3，实测）：纯视频流的 `acodec` 字段缺省（未知）、另有分离的音频流时，两种选择器都只会下到**没有声音**的视频流。它与上限无关，也不是这次改选择器引入的，作为新条目登记进发现清单，状态为待决策。

### 2. 排序参数只在一处生成

新增私有 helper `_format_sort_args(max_resolution: int | None) -> list[str]`：

- None 时返回 `["--format-sort-force", "-S", "lang,res"]`，与现状逐字节相同；
- 否则返回 `[..., "-S", f"lang,res:{N}"]`。

三处选格式的地方一律调用它：

| 位置 | 现状 | 改为 |
| --- | --- | --- |
| `_probe_video`（`:100-115`），Cookie YouTube 双路径比较的探测 | 硬编码 `lang,res` | 调用 helper，新增 `max_resolution` 参数 |
| `download_remote_media` 的直接下载（`:698-708`） | 硬编码 `lang,res` | 调用 helper |
| 容量预检 `_probe_download_size`（`:231-268`） | **没有任何 `-S`** | 调用 helper |

第三行修的是一处**既有**的不对称：预检的探测与下载看到的排序不同。该函数的 docstring 自己写着「探测与下载必须看到同一组格式」。加了上限之后，这个问题会表现为「按 4K 估算体积，实际只下载 1080p」，可能把空间其实够用的下载误拒。审查读码确认：预检对 `CommandError`、`OSError`、`ValueError` 一律降级为「未知」（`:256-261`），多了 `-S` 不会降低成功率。

Cookie 路径的递归下载用的是精确的 `format_id`（`:701`），纯音频用的是 `bestaudio/best`，这两处不改。

### 3. Cookie 双路径比较改为「按上限排序」（修审查 S1）

现在的比较逻辑（`:322-340`，以及 `reason` 判定 `:405`）隐含「短边越大越好」。加了上限之后，如果一侧恰好拿到 1080p，另一侧只能回退到 2160p，原逻辑会判后者「画质更高」，切换过去下载 4K。

新增私有 helper `_quality_rank(width, height, max_resolution)`，与 `res:N` 同一套口径：

- 没有上限：排序键为短边，越大越好，与现状相同；
- 有上限：不超过上限的格式排在超出上限的格式之前；不超过上限的格式之间，短边越大越好；超出上限的格式之间，短边越小越好。

`>`（`:338` 附近）、`clean_anonymous_tie` 里的 `>=`（`:332`）和 `reason` 判定三处一律改为比较 `_quality_rank`。**不设上限时，排序键就是短边本身**，现有的比较结果逐一不变，`tests/test_download_quality.py` 应当全绿。

### 4. 把上限传到两个下载入口

`download_remote_media` 新增 `max_resolution: int | None = None`，并透传到 `_download_compared_video` 和 `_probe_video`。全仓只有两个下载入口；`resume` 与 `rebuild-source` 的远程补下载都走第一个（审查已读码确认）：

| 调用点 | 传入的值 |
| --- | --- |
| 转写 ACQUIRE（`pipeline/transcription/remote.py:503`） | `workflow.max_resolution`（音频路径不涉及排序，传了也无副作用） |
| 烧录补下载（`pipeline/burnin.py:534`），仅在 `source_video` 无效时执行 | **持久化的** `config.max_resolution`，而不是本次原子命令的显式值（修审查 S2） |

第二行为什么不用显式值：`xvt burn JOB --max-resolution 720` 是一次性覆盖，可是补下载得到的文件会被登记成 Job **持久**的 `source_video`。如果用显式值，之后 `continue` 按持久目标（例如没有上限）烧录时，手里只剩 720p 的源，画质被悄悄降低。改用持久值之后，这次原子烧录仍然按显式的 720 缩放，但登记进 Job 的源始终符合持久目标。没有 workflow 的原子 Job，这个值是 None，补下载按原画进行。

### 5. 不改的东西

- **烧录指纹**：远程 Job 的媒体身份是 `source_video` 的登记 checksum。新下载的格式不同，checksum 自然不同。
- **已有 Job**：`source_video` 有效时不会重新下载，4K 源由第一期的烧录缩放兜底。
- **`source.download.json`**：不加字段，不升版本。消费方只校验 `media_checksum`，实际的 `width` / `height` 已经记录在里面。
- **下载后的尺寸校验**（`:375-383`）：比对的是选中格式的宽高，与上限无关。

### 已有 Job 想按上限重新下载（修审查 S3）

远程 Job 的烧录指纹用的是 `source_video` 的**登记** checksum（`workflow.py:297-298`）。只删掉文件，指纹不会变，`_burn_satisfied` 仍然判定完成，`continue` 什么也不做。正确的路径是三步：

1. `xvt set-max-resolution JOB N`：上限改变，指纹随之变化，`continue` 会排出 `burn`；
2. 删掉 Job 目录下 `input/` 里那个视频文件。`downloaded_media` 与 `source_video` 指向的是同一个文件（`remote.py:510-514`），删一个就够了；
3. `xvt continue JOB`：烧录腿发现 `source_video` 失效（`burnin.py:533`），按持久化的上限补下载，再烧录。

README 按这三步写，并说明：
- **顺序不能调换**：先删文件的话，`set-max-resolution` 读不到源画幅，会以退出码 2 拒绝（`workflow.py:961`）；
- 第 2 步可以省略：不删文件，就保留原画源、靠第一期的缩放出成品，只是省不下带宽和磁盘。

**上限已经持久化、但源是本期之前下载的原画**（第二轮审查 S2，读码确认）：PR-b 之后、本期之前创建的 Job 会处在这种状态。这时 `set-max-resolution N` 是 no-op，因为前后有效画幅相同，指纹不变；只删源文件也不会改变指纹。反过来，重新下载到 1080p 之后再执行 `set-max-resolution none`，同样是 no-op。这几种情况的出口是：**同时删掉源视频和烧录成品，再 `continue`**。成品失效后 `_burn_satisfied` 为假；`source_video` 无效，所以 relink 不够资格（第 2 批 M1）；`continue` 会重烧，并按持久化的上限补下载。这条出口目前是推断，要在测试第 7 条里照真实运行落盘验证。

`reason` 字段（`source.download.json`）保持原取值以保兼容。但两侧都超出上限时，排名更好的反而是**更低**的那一档，`anonymous_higher_resolution` 的字面意思就不准了。EVENTS 和 README 里把它解释为「更符合画质目标」，字段值不改（第二轮审查建议）。

## 最脆弱的假设

本方案假设 **`bv+ba/b` 配合 `-S lang,res[:N]`，在 YouTube 的真实格式形状下总能选到「原音音轨 + 不超过上限的最高纯视频流」**，并且在只有合并格式的站点上照常回退到 `b`。

缓解：**离线实测进入测试套件**。用 `--load-info-json` 对手工构造的 info JSON 运行真实的 yt-dlp，夹具覆盖下列情形，形状按 `_video.py:3289-3304` 构造（纯视频流 `language_preference=-1`，音频流与渐进流带 `language`）：

| 情形 | 期望（上限 1080） | 期望（无上限） |
| --- | --- | --- |
| 横屏多档，单语种 | 1080p + 音频 | 2160p + 音频 |
| 竖屏 | 1080×1920 + 音频 | 竖屏最高档 |
| 只有 2160p | 回退到 2160p | 2160p |
| 只有合并格式 | 1080p 合并流 | 2160p 合并流 |
| 多音轨，没有渐进流 18 | 1080p + 原音音轨 | 2160p + 原音音轨 |
| **多音轨，渐进流 18 带原音 `language_preference=10`** | **1080p + 原音音轨**（旧选择器只能选中 18） | **2160p + 原音音轨** |
| 非 YouTube：合并流 1080p 高于纯视频流 720p | 合并流 1080p（`bv*+ba/b`，不得退化成 720p） | 同左 |
| 非 YouTube：只有合并流（Vimeo HLS 形状） | 合并流 1080p | 合并流 2160p |

最后一行必须红先：在旧选择器 `bv*+ba/b` 下以 `AssertionError` 失败（选中的是 `18`）。本机没有 yt-dlp 时跳过，与 FFmpeg 类集成测试的口径一致。

## 测试

1. `_format_sort_args`：None 时与现状逐字节相同；有上限时为 `lang,res:N`。
2. 三处命令都带上同一组排序参数；`tests/test_download.py` 中「探测与下载一致」的断言（约 `:600-626`）扩展到 `-S`。
3. **预检对齐（红先）**：旧代码的预检探测不带 `-S`，新断言应以 `AssertionError` 失败。
4. `_quality_rank` 与 Cookie 比较：无上限时，`tests/test_download_quality.py` 全部不变；有上限时，「配置侧恰好 1080p、匿名侧只有 2160p」应保留配置侧（红先）；两侧都超过上限时选较小的一侧；原音优先仍然排在画质之前。
5. **透传**：ACQUIRE 传持久值；烧录补下载**传持久值、不传显式值**（S2）。用打桩的 `runner` 断言 yt-dlp 命令行。
6. **离线真实格式选择**：见上文「最脆弱的假设」，其中多音轨、渐进流 18 那一行要红先。
7. **重新下载的两条出口**，都照真实运行落盘，只替换 yt-dlp、FFmpeg 和 ffprobe：
   - 三步路径：`set-max-resolution` → 删除源文件 → `continue`，断言补下载命令带有 `res:N`，并完成烧录；
   - 上限已持久化、源是原画时：同时删掉源视频与烧录成品 → `continue`，断言 `status` 为 `retryable` 而不推荐 relink，补下载命令带有 `res:N`，并完成烧录。这条出口目前是推断，必须由这条测试证实；若走不通，停下来汇报。
8. `tests/test_events.py:636`：把 `-S lang,res:1080` 加进「脱敏后不应被改写」的样本。
9. 协议快照与事件 golden 零 diff。

## 文档

- README：`--max-resolution` 现在也作用于下载；已有 Job 重新下载的三步路径；删掉第一期「下载仍是原画」的说法。
- AGENTS：代码结构表 `download.py` 一行补上「排序参数只由 `_format_sort_args` 生成，画质比较只经 `_quality_rank`；选择器由 `_video_format_selector(url)` 给出：YouTube 用 `bv+ba/b`（`lang` 只挑音轨），其他站点保留 `bv*+ba/b`」。
- CHANGELOG：E12 第二期；**单列一条**「YouTube 多音轨视频只下到 360p」的修复；预检排序与下载对齐。
- RECOVERY：已有 Job 重新下载的路径，以及「为什么只删文件不够」。
- ROADMAP：E12 第二期完成。
- HANDOFF：新增日期条目，更新「下一步待办」。
- 发现清单：`REVIEW_FINDINGS_2026_11_01.md` 中 E12 标为全部修复；多音轨 360p 缺陷作为新条目登记并标为已修；「纯视频流 `acodec` 缺省时只下到无声视频」作为新条目登记为待决策。

改动面：源码 3 个（`download.py`、`pipeline/transcription/remote.py`、`pipeline/burnin.py`），测试约 4 个，文档约 7 份，合计约 14 个文件。超出的部分都是文档；源码只有 3 个，可以独立验证，所以不拆分。

## 验证

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

真实联网下载不进默认测试套件，是否做一次联网验收由用户决定。

回滚：只改命令参数、比较键和透传，不涉及数据与 schema，revert 即可。revert 之后，多音轨视频会重新只下到 360p。

## 方案对抗审查记录

**第一轮**（2026-11-29，Opus，只读，用 `--load-info-json` 离线实测）：1 个阻断、3 处应改，主会话复核后全部采纳，改出本版。

- **B1（阻断）**：第一版假设 `lang` 只作用于音轨。实测表明它也作用于视频格式，多音轨视频里带原音标记的渐进流 18 会排在所有纯视频流之前，只下到 360p。这是既有缺陷，`res:N` 救不了。第一版原计划的离线测试只放了纯视频流，因此全绿，恰好把这个问题盖住。本版把选择器改为 `bv+ba/b`，并把这种形状加进夹具、要求红先。
- **S1**：Cookie 双路径比较隐含「越高越好」。本版改用 `_quality_rank`，与 `res:N` 同口径。
- **S2**：原子 burn 的显式上限会污染持久的 `source_video`。本版让补下载只用持久化的上限。
- **S3**：「删掉 `source_video` 再 `continue`」单独走不通，因为指纹用的是登记 checksum。本版改为 `set-max-resolution` → 删除文件 → `continue` 三步。
- **建议**：预检加 `-S` 不会降低成功率；`-S lang,res:1080` 经脱敏后保持原样；下载入口只有两个。

**第二轮**（离线实测 11 种格式形状）：没有阻断问题，3 处应改和 1 条建议都已写进本文。审查者表示落实后即可进入批准。

- **S1**：实测发现非 YouTube 站点「合并流 1080p 高于纯视频流 720p」时，`bv` 会把画质降到 720p。改为只对 YouTube 用 `bv+ba/b`，其他站点保留 `bv*+ba/b`。
- **S2**：上限已经持久化、源是原画的 Job，三步路径会因为 no-op 而走不通。补上「同时删掉源视频和成品，再 `continue`」这条出口，并写明三步的顺序不能调换。
- **S3**：纯视频流 `acodec` 缺省时只下到无声视频，这是既有缺陷，登记进发现清单。
- **建议**：两侧都超出上限时，`reason` 的字面意思不准，文档改为解释成「更符合画质目标」。

确认成立的前提：
- 第 1–9 种情形下两种选择器选得完全一样，第 6 种（B1）被 `bv` 修好（实测）；
- `_probe_video` 在 `bv+ba` 下的取值与 `original_audio` 判定（读音频流的 `language_preference == 10`，`download.py:184`）都成立；
- `_quality_rank` 无边界问题；
- 补下载改用持久化上限的组合正确；
- 三步路径在上限改变有效画幅时可以走通。

第一轮确认成立的前提：`res:N` 按短边、正好在上限、无合规格式时回退，对竖屏与只有合并格式的情形都成立（实测）；预检有降级路径；只有两个下载入口；`burnin.py` 拿到的是解析后的上限。

## 实施记录

- `/check` 两轮：第一轮两条低优——1 条是 `is_youtube_url` 收拢成唯一实现并加了钉子；2 条是离线格式选择测试在 CI 上跳过（CI 未装 yt-dlp），已写入文档并登记为 HANDOFF 待办；复审没有发现问题。
- 离线格式选择实测：多音轨、渐进流 18 带原音的情形，新代码选 `137+140-0`，旧代码选 `18`。
- 10 个变异加上审查者另做的 5 个，全部被杀。
- 两条重新下载出口（三步、删源视频加成品）都已实测走通。
- 全量测试数见 HANDOFF「当前快照」（1347 个测试、506 个子测试通过）。
