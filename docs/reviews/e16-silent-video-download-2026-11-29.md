# E16 调研：纯视频流缺 `acodec` 时只下到无声视频

日期：2026-11-29。范围：本机 yt-dlp 2026.11.23 源码，以及 `--load-info-json` 离线实测，不联网。由 Fable 5.2 统筹，两个子 agent 执行（Opus 负责 yt-dlp，Sonnet 负责 XVT），主会话复核了关键行。下文 `Y` 指 yt-dlp 的 `yt_dlp/YoutubeDL.py`，`C` 指 `yt_dlp/extractor/common.py`。

## 结论

E16 的成因已经确认（读码 + 实测）。**两种选择器失败的机制不同**，而且**只靠改选择器修不了**。推荐的修法是在下载后加一道 fail-closed 检查，方案见 [E16 修复方案](../E16_SILENT_DOWNLOAD_PLAN.md)。

## 成因（读码确认，主会话已复核；实测）

视频流缺 `acodec` 键时，`f.get('acodec')` 返回 None。Y:2600-2608 的三个谓词：
- `bv`：要求 `acodec == 'none'`。None 不等于 `'none'`，所以**选不出这条流**；
- `bv*`：只要求 `vcodec != 'none'`，选得出；
- `b`：要求 `vcodec` 和 `acodec` 都 `!= 'none'`。None 能通过，所以**把这条流当成音视频完整的流**。

于是：

- **YouTube 用的 `bv+ba/b`**：`bv` 什么都选不到，`bv+ba` 整段失败，落到 `/b`，而 `b` 选中的正是那条无声视频流。实测：单独跑 `-f bv+ba` 报 "Requested format is not available"，`-f b` 输出 `dash-v1080`。
- **其他站点用的 `bv*+ba/b`**：确实走到了合并这一步。但 `_merge`（Y:2451-2472）在没有开 `--audio-multistreams` 时，会把每个 `acodec != 'none'` 的流都算作一路音频。acodec 为 None 的视频流先占了这一路，`ba` 选出的真正音频随即被 pop 掉（Y:2465-2468）；最后只剩一路流，原样返回。实测：`-f bv*+ba` 输出 `dash-v1080`，连显式写 `-f dash-v1080+dash-a1` 也只剩 `dash-v1080`；加上 `--audio-multistreams` 之后才输出 `dash-v1080+dash-a1`。

原先的推测是「yt-dlp 把它当成了视频+音频」，只说对了 `b` 分支那一半；合并时丢掉音频是这次新发现的另一条路。

## 影响面（读码确认；哪些提取器会触发属于推断）

触发条件是：**存在 acodec 缺省的纯视频流，同时还有分离的音频流**。会产生这种形状的路径：

- **HLS**（C:2413-2429）：`EXT-X-STREAM-INF` 缺少 `CODECS`，并且引用了带 URI 的音频组。yt-dlp 在这种情况下**刻意不假设**该变体没有音频（注释说明现实中确实存在引用了音频组、自身又带音频的清单），只有 `CODECS` 存在时才把它标成 `acodec='none'`。音频组照常产出分离的音频格式，正好凑成 E16 的形状。
- **DASH**（C:2963-2972）：Representation 缺少 `codecs` 属性时，`parse_codecs('')` 返回空 dict，`vcodec` 和 `acodec` 两个键都没有。还有更坏的一种：音频那个 AdaptationSet 也缺 codecs，这时 `ba`（判定条件是 `vcodec=='none'`）连音频流都选不到，**开了 multistreams 也修不了**（实测）。
- **不会触发的情况**：codecs 只写了一侧时，`parse_codecs` 会把另一侧显式补成 `'none'`；ISM 会显式写 none；YouTube 从 mimeType 解析 codecs，**实际上不会触发**。
- **可能触发的提取器**：generic 处理裸 m3u8 / mpd，这是最主要的通道；vimeo、twitch 走 HLS / DASH，取决于清单是否规范。vimeo 的 http 渐进流同样缺 acodec，但那些流确实带音频。可见「acodec 未知」两种真相都存在，**不能一律当成无声处理**。

## XVT 现状下用户实际看到什么（读码确认；静默那条路径属于推断）

通用下载路径**完全不校验音频**：`download_remote_media` 只确认文件存在，`has_audio` 只在 Cookie 比较路径与烧录 / 预览的 QA 里用到。结局分两种：

- **需要转写的 Job**：在 NORMALIZE_AUDIO 阶段，ffmpeg 以 `-vn -ac 1 -ar 16000` 失败，退出码 3。报错是 `Command failed with exit code N: <ffmpeg stderr 原文>`，**没有指出根因**。
- **已有平台字幕或用户源字幕、又带 `--burn` 的 Job**：转写整段被跳过。而烧录的媒体 QA 只有在 `media_info.has_audio and not burned_info.has_audio` 时才报问题（`pipeline/burnin.py:650`，主会话已复核），源本身无声就直接放行。于是**一路静默跑完，交出一个没有声音的烧录成品**。这违反了不可破坏约束 4。

## 修法候选（实测：E16 形状，加上既有的 8 种形状 × 有无上限共 16 组；基线 16 组全部符合期望）

| 候选 | E16（generic） | 16 组回归 | 结论 |
| --- | --- | --- | --- |
| (a1) `bv*[acodec=none]+ba/bv*+ba/b` | **仍然无声** | 形状 7 的两组退化（`mp4-1080` 变成 `dash-720+dash-audio`） | 无效且有害：`[acodec=none]` 对 None 判假（Y:2258-2266），合并时照样 pop |
| (a2) 选择器不变，加 `--audio-multistreams` | 修好 | 形状 7 的两组变成 `mp4-1080+dash-audio`，烧出双音轨成品（`burn.py` 的 `-map 0:a?` 会把所有音轨都烧进去） | 凡是渐进流胜出的站点，都会多下载一路音频 |
| (a3) `b[acodec~=.]/bv*+ba/b` 加 multistreams 等变体 | 修好 | 16 组零退化，但遇到「渐进 360p + 纯视频 1080p」这种形状会退到 360p | 零退化只是因为测试套件没覆盖这种形状 |
| 读码结论 | — | — | **不开 multistreams，任何纯选择器方案都修不了**：pop 在 `_merge` 里无条件执行，任何带 `+` 的合并都要经过它 |

- **(b) 下载后 fail closed**：成本低，不碰选择器，也覆盖 multistreams 修不了的「DASH 两侧都缺 codecs」变体。
- **(c) 两段式**：探测到 E16 形状时，只对这一次下载追加 `--audio-multistreams` 或 `<id>+ba`。

## 建议

**做 (b)，必做；(c) 等真有用户报告这类站点再做。** 另外，离线测试缺一种形状：「渐进低清 + 纯视频高清 + 分离音频」，记为 X1，应补进测试套件。

## 被推翻的推测

- 原先的推测只覆盖了 `b` 分支；`bv*+ba` 实际上走到了合并，是在 `_merge` 里被 pop 掉的，机制不同。
- (a1) 无效，还会引入退化。
- multistreams 不是万能解，有 DASH 两侧都缺 codecs 的变体。
- 「16 组零退化」不足以证明选择器安全，因为测试套件存在 X1 这个覆盖缺口。
