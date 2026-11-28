# 项目交接说明

更新时间：2026-11-28（HEAD `9abf6ab`，`main`，工作树干净；写于 Claude Opus 5.5 会话）

2026-11-28 **第二波测试质量审查与 T1 修复：源 cue 被重新生成出不同内容时，`continue` / `resume` 不再把旧时间轴的译文判为已完成。** 第二波只派了一个测试质量切面：12 个变异杀死 10 个（失败全是 AssertionError），存活的是 T4，另一个是等价变异；产出 T1–T5，L3 实测成立。T1 是高优：源 cue 文件丢失后转写腿重新生成，旧译文与烧录成品仍 checksum 有效，修复前被判已完成。现在所有重新生成的源 cue 经 `register_source_cues`（唯一入口）登记，新内容 checksum 与旧登记值不同就失效完整 `downstream_of(SOURCE_CUES)` 外加源文修订、重分段、译文人工修订三项记录，复位 `TRANSLATE` / `RENDER` / `BURN` / `MEDIA_QA`、清烧录指纹，只写一次盘，事件先 invalidated 后 created；读回再写（`regenerated=False`）不触发。**行为变化**：API 模式接着付费重译，Agent 模式停在 `awaiting_input`；做过人工修订的 Job，修订随旧源 cue 失效（「失效前先等人工确认」另立为 T7，已被修复前 bug 弄坏的在途 Job 为 T6）。不改 schema，协议快照零 diff。两轮 `/check` 通过。见 [发现清单](docs/REVIEW_FINDINGS_2026_11_28.md)、[方案](docs/SOURCE_CUES_REGEN_INVALIDATION_PLAN.md)、[恢复契约](docs/RECOVERY.md#转写腿重新生成出不同的源-cue-时失效完整下游与用户意图记录)。

2026-11-28 **第 3 批清理了唯一实现与死代码（O1 / O2 / O3），审查修复方案三批全部落地。** `polish.py` 两处就地重造的策略回退改调唯一实现 `resolved_translation_policy`（`TranslationPolicy` 恒为真、调用点 `config` 恒非 None，与原写法严格等价）；`semantic.py` 删掉与 `translate.agent_translation_manifest_fingerprint` 逐字相同的第二份 manifest 指纹，在途 Agent manifest 指纹不变；删除三个零引用函数（`_media_data`、`_media_duration_ms`、`with_burn_fingerprint`）。纯重构，协议快照零 diff，不进 CHANGELOG。发现清单里仍为 `待决策` 的是 N1、N2、L1、L3、O4–O6，见 [增量审查发现清单](docs/REVIEW_FINDINGS_2026_11_28.md)。

2026-11-28 **第 2 批修了三处小问题（M1 / M2 / L2）。** M1：`status` 只在源媒体完好时才推荐 `relink-burned-output`——本地媒体 stat 文件在不在，远程 Job 要求 `source_video` checksum 有效（取 recovery 已算好的结果，零额外哈希）；不满足时远程 Job 落到 `retryable`，推荐 `continue` 重新下载并重烧，不再推荐必然失败的命令。M2：下载进度里 `downloaded_bytes` 为 JSON null 或缺键时记「未知」，`percent` 为 null，字面 0 保留；事件的 `downloaded_bytes` 字段未知时仍输出 0（既有协议，未动）。L2：`--export-glossary` 的覆盖保护现在也保护 `artifacts/translation-context.json`，首次运行指向它会以退出码 2 拒绝。**影响**：不改 artifact、schema、事件类型。`/check` 无阻断；同类普查提出的「烧录 `--output` 指向 `media-qa.json` 会被覆写」实测 FFmpeg 报 `Unable to choose an output format`，不可触发，不修。新增低优 N2（relink 把源媒体 checksum 失效报成「fingerprint is stale」，只影响文案，待决策）。**待做**：第 3 批（O1–O3）。见 [发现清单](docs/REVIEW_FINDINGS_2026_11_28.md)、[修复方案](docs/REVIEW_2026_11_28_FIX_PLAN.md)、[恢复与回填契约](docs/RECOVERY.md#烧录-proof-与成品重新关联资格)。

2026-11-28 **增量审查产出 12 条发现，第 1 批修了 H1：烧录腿复用 ASS 前先确认它就是当前配置会渲染出的那一份。** 原子 `xvt burn --target-font B` 会覆写并重新登记 `artifacts/bilingual.ass`，之后工作流烧录腿的 `_reusable_rendered_layout` 因「checksum 有效」把它当渲染腿产物复用，成品是字体 B 而布局 QA 与 v2 proof 记的是 A，违反不可破坏约束 4。现在复用判定多了第七项绑定：磁盘 ASS 文本必须与按当前 cue、画幅和样式选项调 `render.bilingual_ass_text` 重渲的结果逐字相同（它与 `save_bilingual_ass` 共用私有的 `_bilingual_ass_file`），否则照旧重测重渲；渲染代码升级而 `wrap` 版本没升时同样拒绝复用。**影响**：不改 artifact、报告、事件、schema，协议快照零 diff，在途 Job 的报告与人工确认都不失效。`/check` 两轮无阻断，9 条拒绝用例变异验证全部转红。**待做**：第 2 批（M1+M2+L2）与第 3 批（O1–O3）按方案推进，L1、L3、O4–O6 与 N1 保持待决策。清单见 [发现清单](docs/REVIEW_FINDINGS_2026_11_28.md)，方案与实施记录见 [修复方案](docs/REVIEW_2026_11_28_FIX_PLAN.md)，契约见 [恢复与回填契约](docs/RECOVERY.md#烧录腿复用渲染腿的布局-qa-与-ass)。

2026-11-02 **`--help` 不再对带硬默认的参数声称「省略时回退 Job 设置」。** 这句写在 `_ARG_HELP` 的共享文案里、一条配 5 个命令，28 个注册点有 18 个是假的——`run` / `batch` 的六个翻译参数最离谱，它们**创建**新 Job，连「已存设置」都不存在。现在它不进共享文案，由注册点按自己有没有 `default` 拼上，只有真会回退的十处带它。`--cue` 的「order matters」同理：`prepare-source-review` 两头都走 `sorted(cue_ids)`、顺序不影响结果，而 `retranslate-cues`（顺序定批次编号并进 fingerprint）与 `apply-cue-retranslation`（必须照原顺序才能重算出同一份 manifest）各有不同含义，三处分开写。**既有守卫差点把这事锁死**：`test_same_argument_has_the_same_help_everywhere` 强制同名参数文案逐字一致，那正是「回退句只能写进共享文案」的成因；现在它比**基础**文案，受控后缀是唯一允许的差异，不是逐处手写的口子。另补三道守卫（带回退句的不得有 `default`、真会回退的四处必须留着那句、三处 `--cue` 的顺序主张各自对账），三处坏实现各注入一次、对应用例都变红。这轮顺带把 HANDOFF 头部格式修回约定、补上 #157–#159 的条目，并校了 README 的规划章节与九处只有参数名没有说明的参数。

2026-11-01 **源文修订有了只读预检与影响面摘要（E7/E8），进度兜底两处修掉并新立不可破坏约束第 10 条（E9/E10）。** `apply --check` 扩到源文修订：`_prepare_source_revision` 从第一次写盘之前切出来，预检与正式 apply 共用它，并**真的跑一遍修订后的源字幕 QA**——只验格式没什么价值，那些错误 apply 时本来就立刻报，值钱的是提前知道改完 QA 会不会挂。**源文侧与译文侧刻意不同口径**：译文侧不 valid 就一个字节都不写，源文侧照旧写盘、失效下游、最后才抛错；预检是让用户在付费重译之前看见代价，不是新增一道拒绝。只读性由全目录 checksum 快照钉住。写盘之后终端直接说 Job 被带到了哪里，不再只给一句分类加路径。进度侧两处是同一个毛病的两种长法：**解析失败兜底成最差的那个值**——ffmpeg 的 `out_time` 与 yt-dlp 的 `downloaded_bytes` 都会给出字面量缺值，兜底成 0 让进度当场倒退，用户读作失败重跑。现在解析失败沿用上一个已知值、一次都没拿到过就报 `null`，归一放在**事件边界**而不是渲染层；进度状态按每次 `runner` 调用新建，否则硬件编码失败回退软件时会把那次的 99% 沿用进从零开始的重编码。该教训已立为 AGENTS 不可破坏约束第 10 条。协议面：`burn_progress.out_time_ms` 改为可空、`download_progress` 新增 `stream_index`，已同步 [事件契约](docs/EVENTS.md)。E1 / E3 / E4 / E5 按既有做法从「下一步待办」划掉而不另立条目，逐条结论见 [验收发现清单](docs/REVIEW_FINDINGS_2026_11_01.md)；仍待决策的 E6 / E11 / E12 已进待办。

2026-11-01 **布局 QA 绑定实际生效的字体与字号（E2）；方案阶段一处前提被独立 review 证伪。** `layout` 此前只记用户显式覆盖，真实字体由 `font_for_language` 按平台推导却从未落盘，于是 macOS 产出的报告拷到 Linux 后 `style_options` 逐字节相同、字体却是 Hiragino 对 Noto，复用判定把两种环境混同（约束 4 的画幅记了、字体没记）。新增 `render.resolved_style_binding` 作为唯一推导，**qa 报告与 ASS 渲染共用它**（各推一遍会让报告记的不是测量时真用的样式，比不记更糟；对象身份与行为两层钉子，两个方向的漂移各被抓住）。**原方案说「加字段必然改 checksum、必须重生成协议快照 golden」是错的**：快照场景全是纯字幕 Job、无画幅，`check_subtitles` 不构建 layout 块，golden 零 diff，已把该覆盖面钉成显式守卫。另补两处原方案漏的：`review.py` 的确认绑定也整块比较 layout（在途已确认的 `needs_review` 会失效一次，属预期，同 wrap v2）；`_styled_subtitles` 不传 `platform_name`，helper 因此穿了可选参数供跨平台用例。残留缺口：两边显式指定同名字体时仍照常复用，字体**文件**身份属下一层，本次不做。

2026-11-01 **真实素材端到端验收跑通，产出 13 条发现清单。** 用公开视频（Claude 官方频道，242 秒、en-US、带 en 人工字幕、2160p）走完 `run` → 语义校对停在 `awaiting_input` → 人工修订源文 → `continue` → 烧录，两段 07:18 + 08:35，终态 `complete`，成品 3840×2160 / 463 MB，烧录 proof `version=2`。逐条结论见 [2026-11-01 验收发现清单](docs/REVIEW_FINDINGS_2026_11_01.md)。**最严重的一条是一条完整因果链**：平台人工字幕因 opt-in 未被请求，而 `source_selection` 把它记成 `platform_subtitles_missing`（与同 Job 的 `remote_info.subtitle_languages == ["en"]` 直接矛盾）→ 白跑 ASR → ASR 把产品名错听三次（两处 `Cloud`→`Claude`）→ 语义校对拦下 → 停在人工环节，而这一整段本可避免。**Q6 语义校对是本次最大亮点**：三条 `source_suspect` 全部命中真实错听，推理链完整（含拿译文反推源文），没有它错误产品名会直接进成品。

2026-10-31 **`xvt build-translation-context`：确定性术语候选包与可审核的 glossary 骨架（Q7a）。** Q7 拆三阶段，协议变更隔离在最后一阶段：Q7a 零模型调用、不进翻译 prompt 与指纹、不改 stage、不接 `plan_advance_steps`（协议快照零 diff），Q7b 接模型推断腿，Q7c 才把上下文接进 prompt。**主判据是实测挑的，不是设计出来的**：规则 D「只出现大写形态且至少一次非句首」在一份真实英文人工字幕（52 cue）上精度与召回各 6/6；两条更直觉的替代各漏 4/6——「出现 ≥2 次才收」漏掉 `Apple` / `CarPlay` / `Android` / `Auto`（各只出现一次，恰是最该统一译名的产品名），「只收形态可辨的」同样漏 4。句边界靠句末标点在**跨 cue 拼成的文本流**上判（cue 常切在句中），`>>` 与 `[...]` 在 token 化前剥除。缺标点或缺大小写双形态时记 `extractor_degraded` 并放弃专名候选、退出码仍 0，所以**只对拉丁字母源文有效**（CJK / 德语 / `auto` 全走降级；CJK 要分词器，归 Q7b）。骨架只导高置信单词、按 casefold 去重、多词短语永不进——`load_translation_policy` 判重复时 casefold 并直接抛，而短语恒等映射会踩 error 级 `glossary_violation`（无 `--acknowledge` 出口）。自查两处：早一版只看连字符，把 `low-slung` / `two-seater` 收成术语并导进骨架（恒等映射＝要求译文出现英文原词），现要求 token 含大写；判定顺序原先让形态规则先跑，`MX-5` 被错标成 `code_identifier`，改成专名优先。五个坏实现各注入一次，对应用例都变红。它在 `downstream_of(SOURCE_CUES)` 里，重分段 / 源文修订 / `rebuild-source` 会一并失效它。骨架导出接了 `paths` 的覆盖保护，盖不掉已登记 artifact。

> 2026-10-24 及以前的日期条目、以及曾经逐字抄在这里的说明书五节，都已搬进 [HANDOFF 历史档案](docs/HANDOFF_ARCHIVE.md)。档案按日期倒序保留原文，**只供 `rg` / `grep` 考古，不要整份读入上下文**；与 [README](README.md) / [架构说明](docs/ARCHITECTURE.md) 不一致时以那两份为准。
>
> **体量约定**：本文件 ≤ 200 行且 ≤ 32KB，单条日期条目 ≤ 2KB，超出就把最旧的条目滚进档案。实证过程、否决记录、复现数据写进 `docs/REVIEW_FINDINGS_*.md` 或对应专项方案，这里只留结论、影响和链接。由 `tests/test_handoff_budget.py` 强制。

## 当前快照

| 项目 | 状态 |
| --- | --- |
| 包名 | `xvt-video-translate` |
| CLI | `xvt` |
| 版本 | `0.2.0`（2026-10-17 发布） |
| Python | 3.11 及以上 |
| 当前主线 | 先完成字幕质量与自适应源字幕闭环，再评估 App |
| Job schema | v1（端到端目标为可选 `config.workflow` / `WorkflowConfig`） |
| 自动化测试 | 1274 个测试、351 个子测试，全部通过（2026-11-28） |
| 静态检查 | Ruff lint 和 formatter 通过 |
| 打包 | wheel 和 source distribution 已验证 |
| CI | GitHub Actions（ubuntu + macos × Python 3.11/3.13 矩阵）跑 ruff、pytest、CLI 冒烟与 `uv build` |
| Git | 功能修改使用 `feat/` 开发分支（早期为 `codex/`），Review 通过后以 PR 合并 `main` |
| 默认 CLI 路径 | `run` → `status` → `continue`（批处理 `batch` / `batch-continue`） |

当前代码可以完成本地视频或 YouTube 视频的转写、翻译、双语字幕生成和可选烧录。端到端流程收敛到 `xvt run`；中断后先 `xvt status` 查看 `recovery_plan` / `advance_steps`，再 `xvt continue` 按持久化目标补齐。翻译与烧录推进与 status 共用 `plan_advance_steps`。由 `run` / `continue` 按持久化目标完成的烧录写入 checksum 保护的 `version=2` burn proof，绑定烧录 fingerprint、`burned_video` checksum 和实际源媒体内容 checksum；高级原子 `xvt burn` 不签发 workflow proof。仅有效 v2 proof 可让 `relink-burned-output` 重新关联已移动成品。若其余静态条件满足但已登记成品缺失或 checksum 失效，`status` 返回 `awaiting_input`，首选重新关联占位命令、备选显式 `continue` 重烧；这只表示成品可能可重新关联，执行时仍会校验实际源媒体内容。`batch-continue` 停在该状态，不自动重烧。旧/legacy fingerprint、媒体 QA/proof/fingerprint 无效仍为 `retryable`，只推荐重烧。

## 项目背景

这个项目要解决的是视频字幕翻译链路中最容易失控的三件事：时间轴、翻译上下文和最终显示质量。用户可以只提供视频，也可以同时提供源字幕、机翻字幕或译文字幕。系统需要识别哪些步骤可以跳过，并且始终以源 cue 的时间轴为准。

方案选择了 Python CLI 作为核心，原因是 FFmpeg、yt-dlp、Whisper 和字幕生态在 Python 中接入成本较低。Skill 只负责调用 CLI 或完成 Agent 翻译，不拥有时间轴和媒体处理逻辑。App 暂缓，未来只消费 `job.json` 和 JSONL 事件，不复制业务逻辑。

## 关键设计决定

1. CLI 是唯一业务内核。Skill 和未来 App 都只做调用与展示。
2. Python 继续作为当前实现语言。暂时没有迁移到 TypeScript 的收益，App 层可以使用 React 和 TypeScript。
3. 时间轴优先于翻译文本。任何翻译优化都必须保持 cue ID 和时间不变。
4. 单目标语言对应单 Job。多语言需求创建多个 Job，避免现在就改 schema 和 artifact 命名。
5. `resume` 和 `continue` 保持独立。一个处理转写 checkpoint，一个处理用户目标。
6. 平台字幕和用户字幕属于可跳过 ASR 的输入，不是 ASR 结果的附属品。
7. Agent 降级是明确的等待状态。缺少 API 配置时不能假装端到端任务已经完成。
8. 硬件编码回退只识别编码器错误。字幕文件、路径或滤镜错误必须原样失败。
9. 批处理只做串行编排；每个输入仍由独立 Job 和原有恢复计划负责状态与产物正确性。

## 已知限制

- 译文超硬显示阈值时，能按禁则切成最多 2 行的已由确定性换行自动放行（记 `target_wrapped` warning）；切不开或切完仍超的仍由 QA 阻断——`_KATAKANA_RUN` 落地后「片假名连续段整体放不下」也是切不开的一种（硬形态，刻意不退回按字切；真撞上频繁 review 时的退路写在 `segment.py` 该常量的注释里）。libass 像素驱动的二分换行与重译缩短未实现（方案见 [docs/TARGET_LINE_WRAP_PLAN.md](docs/TARGET_LINE_WRAP_PLAN.md)）。
- 新 Job 默认生成单遍语义组译文，也可显式选择 `--translation-quality polished`；Agent 主链真实 E2E 已通过，但默认切换仍需多样本质量与成本对照。
- `build-translation-context` 的确定性判据只对「句中普通名词小写」的拉丁语言成立：CJK 没有大小写形态、德语所有名词大写、源语言为 `auto` 时一律降级，只剩形态类候选（型号、产品名、缩写、代码标识符）。CJK 专名抽取要词法边界（分词器），与译文切分的词法边界是同一个卡点，归 Q7b 的模型腿。另外 `H.264` 这类「字母+点+数字」型号名抓不到（点后首字符是数字，不符合任何形态规则）。
- `rebuild-source` 只适用于有媒体的 Job；纯字幕 Job 的源字幕问题仍需人工修复。
- 高级命令 `retranslate-cues` 已与主翻译共用传输/结构重试和 retry 事件语义，但仍只在全部选定 cue 翻译完成后写最终响应；中途失败会重复请求该次命令中已成功的批次，因此不会提前发送意味着已持久化的 `translation_batch_completed`。端到端主翻译的逐批 checkpoint 不受影响。
- 回填失败后的等待保持已修复（契约见 [架构说明](docs/ARCHITECTURE.md) 的「Job 与 Artifact」：用户模式的 `apply-cue-retranslation` / `apply-translation` / `import-translation` 校验失败不改写 stage，`cue_retranslation_waiting` 另外接受 `failed` 以兜住 API 模式重译失败与历史 Job）。仍存在的限制：stage 语义不区分「重译失败」与「等待被放弃」，放弃一次已请求的重译没有专门命令，靠重跑 `retranslate-cues` 重建 manifest，或直接开一轮整轮翻译取代它（`prepare_agent_translation` 会移走重译 manifest，且在途整轮请求优先）。用户模式的回填错误也不在 Job 上留痕（只有命令行报错，stage 不记 `error`），排查要看命令输出而不是 `job.json`。等待期间 `TRANSLATE` stage 停在 `awaiting_input` / `failed` 是表象，不影响判定。
- 目录批处理当前串行执行，不支持后台队列、目录监控或每项不同参数；请求烧录时目录只能包含视频，音频和纯字幕输入必须拆成不烧录的独立批次。
- 不支持远程执行或多租户 Web 服务。
- 没有可视化校对界面和桌面 App。
- `continue` 只适用于带 `job.config.workflow` 的端到端 Job。旧 Job 继续使用原子命令。
- 字面花括号在渲染、导出和导入三侧已闭环（导入端按实际格式分叉，SRT/VTT 保留、ASS/SSA 剥除）。仍存在的边界：SRT/VTT 正文里 `{\…}` 形态的字面文本（`{\an8}`、`{\alpha}` 一类）与真覆盖标签无法区分，仍会被剥除，`{` 与 `\` 之间有空白也一样；SRT 文本里的字面 `\N` 仍被当作换行标签转换。

## 后续任务规划

### Q1-Q6.1：字幕质量与自适应源字幕

完整方案见 [字幕质量与自适应源字幕技术方案](docs/SUBTITLE_QUALITY_PLAN.md)。Q1–Q6.1 已按顺序全部完成：翻译传输可靠性 → 新 Job 自适应源字幕 → 已有 Job 源字幕重建 → 语义组翻译 → 可恢复字幕润色 → 语义校对与一次修复 → 人工修订与提示词加固；逐条完成记录见 [HANDOFF 历史档案](docs/HANDOFF_ARCHIVE.md)。polished Agent 主链真实 E2E 已通过，默认保持 `standard + faithful`。Q6.2 剩余的模型收敛实测需单独授权，已移出近期计划（见 [路线图](ROADMAP.md) 的「暂不规划」）。

关键兼容性决定：不新增 `StageName`，Job schema 继续为 v1；润色和语义校对通过 artifact、事件和现有 stage 的细分状态表达。旧 Job 缺少新配置时保持当前平台字幕/单遍翻译行为。GUI 延后到本方案完成真实 E2E 验收之后。

### R 系列：架构改进与工程加固

2026-08-02 的全量审查（基线 `ab28aff`）产出 [架构改进与工程加固技术方案](docs/ARCH_IMPROVEMENT_PLAN.md)，含 F1–F15 审查发现与 R1/R2/R3 分阶段任务。R1、R2 已全部完成，逐条记录见 [HANDOFF 历史档案](docs/HANDOFF_ARCHIVE.md)。

- **R3 进度**：R3.1 已收尾（Phase 1/2/4a/4b/4c 完成，四条链路共用 `run_provider_batches`；Phase 5 已关闭），R3.2 已取消，R3.3 保持待评估。结论、理由与重新立项的触发条件以 [路线图](ROADMAP.md) 和 [架构改进与工程加固技术方案](docs/ARCH_IMPROVEMENT_PLAN.md) 为准。

## 下一步待办（按建议顺序，每条可独立成 PR）

接手约定：按 AGENTS「迭代开发流程」八步走（`/think` 出方案存 `docs/` → 对抗审查 → 批准后开发 → `/check` 循环 → 更新文档 → 问过再提交 → 用户手动合并 → 拉取收尾）；每条一个 `feat/` 分支、串行开 PR；行为变化补测试且至少一条「不该红时不红」；改完同步 README / ARCHITECTURE / RECOVERY / CHANGELOG / 本文件，并全仓 `rg` 核旧口径残留。本文件受 `tests/test_handoff_budget.py` 守卫，新条目 ≤ 2KB、总量 ≤ 200 行 / 32KB。**头部「更新时间」那行一律写 `（HEAD <父提交>，main，工作树干净；写于 … 会话）`，即便改动要走 `feat/` 分支与 PR，也不要写「本条改动在 `feat/xxx` 上待合并」**：那是一个会变的未来状态，分支合并并删除后它当场过时，而没人会回头改——2026-10-23 至 24 这样连留了四条，每条都要事后补一次提交。父提交 hash 描述的是「这份文件所讲的代码基线」，是提交那一刻的事实，不会过时。

1. **2026-11-28 审查的第 5 批小修与待决策项**（[发现清单](docs/REVIEW_FINDINGS_2026_11_28.md)；H1、M1、M2、L2、O1–O3、T1 已修）。第 5 批小修：N2（远程源媒体被改写时 relink 报错归因成指纹过期）、L1（`relink-source-media` 后每次 status 整份哈希源媒体，先定文档口径）、L3（`AwaitStepsCoverageTest` 字面量去重的缝，补守卫）、T3（两条断言 `completed` 的测试用 no-op 打桩，是假完成）、T4（`_burn_satisfied` 残缺 proof 分支零覆盖）、T5（重分段之后缺补测）。待用户决策：N1（`burn=False` 的 Job 被原子 burn 改写交付 ASS 后与 QA 报告不自洽）、T2（原子 burn 不带字体参数时的口径）、T6（`status` 加 `source_cues_checksum` 交叉核对，发现已被弄坏的在途 Job）、T7（重新生成前先等人工确认修订）；O4–O6（`cli.py` 拆分与重复计算）仍待决策。
2. **三行布局的行距**（观感，**落点已被实测推翻，重写如下；建议等 E2 的重测重渲在真实使用中跑过一轮**）。原落点「两种 Style 共用 `marginv=16`，只调样式参数」是在错误的机制理解上写的：双语不是两个事件，而是 `render.py` 里 `f"{target}\\N{{\\rSource}}{source}"` 的**单事件内换行**，`marginv` 只管整块距底边多远、`Source` 样式的 `marginv` 根本不参与定位。2026-11-01 用验收 Job 实渲四组证实：`marginv` 16→40 只让字幕整体上移、三行相对间距**一模一样**；缩小 `source_size` 反而让那道缝更窄（方向相反）。**真正能动它的只有在 `\N` 处插覆盖标签**（`\N{\fs<gap>}\h\N{\rSource}` 插一个小字号空行）。实渲标定：gap≈0.2×`target_size` 缝≈译文行距、0.3× 分组清晰、0.5× 过头像独立字幕；**用户 2026-11-01 表态不在意分组效果，取 0.2×**（4K 下 target_size=20 即 4），按比例算而非硬编码，但需再渲一组 1080p 确认小画幅成立。**连带代价**：要同步验证测量侧（`measure_bilingual_line_widths` 走另一处事件构造 `render.py:252`，插空行应不改行宽但须实测而非推断），且会让所有布局 QA 报告**再**失效一次——E2 刚失效过一次，建议等它的重测重渲在真实使用中跑过一轮再做。候选帧见会话临时目录（已失效，需要时按上述参数重渲）。
3. **E12：下载与烧录的画质上限（`--max-height` 一类）**（[验收发现清单](docs/REVIEW_FINDINGS_2026_11_01.md) E12，`待决策`）。4 分钟视频按 2160p 下载并烧录，成品 463 MB，而「只要 1080p 成品」是常见需求、现在没有任何参数能压。**「4K/8K 不设上限」是 ROADMAP 记过的有意设计、不是漏项**，所以先要定清楚限的是下载、是烧录、还是两者各自可限（只限下载会连源媒体一起降质，只限烧录则仍按原画下载付带宽与磁盘）。落点在下载格式选择与烧录前缩放，**两处都要进烧录 fingerprint**，否则换了上限的重跑会判已完成并复用旧成品；因此还要同步 v2 proof 的匹配条件与 [恢复与回填契约](docs/RECOVERY.md)。
4. **A2：翻译侧预算按阅读单位计并在 prompt 解释口径**（ROADMAP 近期已立项，**协议变更**）。`translate.py:458/540` 的 `max_target_characters` 改用 `textwidth.reading_units` 口径并去掉或重审 `character_limit=18` 封顶；`translation_provider.py` 翻译 prompt v5→v6、polish v3→v4 向模型说明「标点不计、CJK 下 Latin 半字」并加 BaoCut 的双向表述（`Length is part of correctness` + 预算不压过语义）；按 AGENTS 第 8 条重生成协议快照 golden；CHANGELOG 写明在途 API checkpoint 重置。**前置条件（2026-11-01 重写）**：原写「先拿到『模型因预算过紧砍掉术语』的真实样本」，但实测 21 个历史 Job **带术语表的是 0 个**——从没用过 `--glossary`，而没有术语表就不可能产生「砍掉术语」的样本。所以这条不是「等样本出现」，是**除非开始用 `--glossary` 跑真实任务，否则验证不了**。顺带排除一个伪信号：1636 条中译 cue 的「中译/源文字符比」中位数 0.31、<0.25 的 322 条，看着像过度压缩，但中英字符密度本就差约 3 倍，这个分布分不出「合理意译」与「被预算砍了」，**不可用作证据**。
5. **先测量再决定的两条**（不要直接实现）：① 翻译响应「id 对但内容漂到邻句」的实际漂移率——BaoCut 用 `|源首词..源末词|` 引用标记检测，XVT 靠 id 对账抓不到。**2026-11-01 重写**：缺的不是数据而是**检测手段**。历史 Job 有 17 份可解析的译文响应（2246 条源 cue，结构统一为 `{items:[{id,text}]}`），但响应里**只有 id 与译文、没有任何可对账的冗余信息**；id 由协议保证永远正确，漂移发生在 text 内容里，工具手上没有能发现它的东西。所以要么先改协议加引用标记（协议变更），要么用推断性办法（长度偏离、相邻 cue 语义相似度）——而推断性办法本身要先验证有效性，否则统计出来的是噪声。**不要照原描述「写个只读脚本跑历史 Job」动手，那条路数据到位也走不通。** ② `duration_ms` 对译文质量有无贡献——BaoCut 实测去掉时间信息省 14% 输入；A/B 实测后再决定是否从 `TranslationItem` 去掉。
6. **Q7b：术语候选的模型推断腿（待真实需求触发）**。前置判读已完成（n=2 真实英语素材）：规则 D 召回两份都满（6/6、6/6）、**精度 6/8**，唯一误收落在一句读不通的 ASR 转写上；漏项全是**语义性**的——`Fable 5.1`（版本号不以字母开头，token 正则够不着）与 `medium` / `low` effort 档位名（普通词构成的产品术语，确定性判据必然排除）。**缺口是精度与语义、不是召回**，那正是模型腿的主场。对照的「CJK 分词器」路线已评估并否掉，见 [CJK 分词器评估](docs/reviews/cjk-tokenizer-evaluation-2026-11-01.md)：换行只要词边界、专名要命名实体标签，是两种能力两个依赖——中文侧唯一轻量选项 jieba 实测把 `舒适性` 标成人名且 2020 年起停维护，日文侧可靠标签要背 44–250MB 词典；该文 §6.2/§6.3 另记了换行腿（budoux 只做日文）的触发条件与 `TARGET_WRAP_VERSION` 绑定坑。**本条触发条件**：出现真实 CJK 源 Job 且需要 glossary 候选。届时新等待步骤必须先登记进 `workflow.AWAIT_STEPS`，再在 `cli._STEP_ROUTES` 与 `_UNROUTABLE_AWAIT_STEPS` 之一表态（`AwaitStepsCoverageTest` 用 AST 强制）。Q7c（接进翻译 prompt）照旧排最后，属协议变更。
7. **E11：MLX 模型下载做成它自己的阶段并带自己的进度**（同清单 E11，`待决策`）。`Fetching 4 files: 100%|…` 混在 `[进行中]` 输出里；已确认走 stderr（tqdm 默认），**不违反 `--events-jsonl` 的 stdout 契约**，只是观感。**`HF_HUB_DISABLE_PROGRESS_BARS=1` 一行关掉不是修**：下载发生在 `mlx_whisper.transcribe` 内部，而 `transcribe.py` 的心跳在那个调用之前就起了，下载 1.5GB 期间它打的是「转写音频（mlx）」——关掉等于把一处格式不一致换成一个错误的阶段标签加零进度细节。诚实的修法是接 `huggingface_hub` 的进度回调、给下载自己的阶段与进度事件（协议面新增事件类型）。
8. **E6：CLI 中英文混用两处**（同清单 E6，`待决策`）。一是外层中文、内层英文（`--check` 对不支持的模板报 `--check only supports …`，同屏的「任务失败」「恢复建议」都是中文），纯文案、随手可改；二是模型产出的 issue 语言不定（同一份语义校对报告里两条英文一条中文），要在 prompt 里固定语言，属协议面，**与 A2 一并做**。

## 接手步骤

> 待办首选入口是上一节；查「某条历史问题为什么没做」看 [2026-10-17 review 发现清单](docs/REVIEW_FINDINGS_2026_10_17.md)。

1. 阅读 [AGENTS.md](AGENTS.md)、[README.md](README.md)、[架构说明](docs/ARCHITECTURE.md)、[恢复与回填契约](docs/RECOVERY.md)、[路线图](ROADMAP.md) 和 [贡献指南](CONTRIBUTING.md)。
2. 运行 `uv run --no-sync xvt --help`，确认命令面与本文一致。
3. 运行 Ruff 和全量测试，确认基线没有漂移。
4. 运行 `git status --short --branch -uall`，确认当前分支和 `origin/main` 的同步状态。
5. 从后续任务规划中选择一个小阶段，先提交方案和验收标准，再开始编码。
6. 修改完成后同步相关文档，并更新本文件的测试数量、当前限制和下一步。

基线验证命令：

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

真实 YouTube、API 和烧录验收不应默认执行。需要运行时，先确认公开测试素材、输出目录、网络权限和用户凭据，完成后只记录结论，不记录密钥、Cookie、代理凭据或个人文件路径。
