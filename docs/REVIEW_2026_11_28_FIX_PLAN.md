# 2026-11-28 审查修复方案

处理 [2026-11-28 增量审查发现清单](REVIEW_FINDINGS_2026_11_28.md) 中的 H1、M1、M2、L2、O1、O2、O3，分三批，每批一个 `feat/` 分支、一个 PR，串行合并。三批互不依赖，任何一批不落地，其余照常可用。

**不在本轮**：L1（要重签 proof 或改文档口径，属协议面决策）、L3（守卫的缝，未发现实际漏判）、O4–O6（收益不紧迫）。这几条在发现清单里保持 `待决策`。

## 第 1 批：H1 —— 复用 ASS 前先确认它就是当前配置会渲染出的那一份

### 机制（已核实）

- 原子 `xvt burn`（`persist_workflow_qa=False`）不调复用判定，但会用本次实参的字体覆写 `artifacts/bilingual.ass` 并 `add_artifact(job, "bilingual_ass", ...)` 重新登记（`pipeline/burnin.py:506-515`）；布局 QA 报告只在内存里判定，不写盘（`burnin.py:132`）。
- 工作流烧录腿的 `_reusable_rendered_layout`（`burnin.py:150`）比对六项输入，全部取自**报告**和**当前配置**；`bilingual_ass` 只经过 `valid_artifact_path`——它只证明「文件与登记的 checksum 一致」，而重新登记后这一条恒成立。
- 渲染腿 `_render_translated_outputs`（`pipeline/translation.py:943`）与烧录腿用同样的输入生成 ASS：同一份 `translated_cues`、同一画幅（画幅不同的已被复用判定拒绝）、`AssStyleOptions(config.target_font, config.source_font)`。
- `render.save_bilingual_ass` 最后调 pysubs2 1.8.1 的 `SSAFile.save`；它与 `to_string("ass")` 都走同一个 `to_file`，输出不带时间戳。所以同样的输入产出同样的文本。

### 方案

在复用判定的最后加第七项绑定：**磁盘上的 ASS 必须与「按当前配置现在重渲」的结果逐字相同**，不同就返回 `None`，烧录腿照旧重测、重渲（fail closed）。

1. `render.py`：把 `save_bilingual_ass` 里「构建 `SSAFile`」那段抽成私有的 `_bilingual_ass_file(cues, *, video_width, video_height, options) -> pysubs2.SSAFile`，新增公有的 `bilingual_ass_text(...) -> str`（返回 `_bilingual_ass_file(...).to_string("ass")`）。`save_bilingual_ass` 改为调用 `_bilingual_ass_file` 后 `save`，写盘行为和字节都不变。
2. `pipeline/burnin.py::_reusable_rendered_layout`：在所有既有判定之后、`return ass_path` 之前，读 `ass_path.read_text(encoding="utf-8")` 并与 `bilingual_ass_text(translated, video_width=media_info.width, video_height=media_info.height, options=options)` 比较，不等就返回 `None`。读文件失败（`OSError` / `UnicodeError`）或生成失败（`ValueError`）也返回 `None`。docstring 的「六项」改成七项，写明 H1 的成因。
3. 文本比较用 `read_text` 的通用换行模式，在 Windows 上同样成立，不需要改 `save` 的写盘方式。

**顺带收益**：渲染代码升级、但 `wrap.version` 没升的时候，旧 ASS 和新代码渲出来的不一样，这一项同样会拒绝复用，烧出去的一定是当前渲染器的产物。

### 否决的替代

- **在报告 `layout` 块里记 ASS 的 checksum**：渲染腿先写报告后写 ASS，要调换顺序。报告内容一变，所有在途报告的 checksum 和人工确认都会失效（E2 刚失效过一次），属于协议变更，代价远大于收益。
- **让原子 `xvt burn` 不再写 `bilingual.ass`，改写到独立路径**：要改原子命令对用户可见的产物语义，而且只堵住了这一个写入方。判定放在复用点上，不管文件是谁改的都能挡住。
- **复用时总是重写一遍 ASS**：会让正常复用路径多出 RENDER stage 与 `artifact_created` 事件，正是 `test_workflow_burn_reuses_the_rendered_layout_qa_and_ass` 按事件计数钉住的东西。

### 最脆弱的假设

本方案假设正常流程里「渲染腿写出的 ASS」与「烧录腿按当前配置重渲的文本」逐字相同。**如果不成立，复用会静默失效**：结果仍然正确（重测重渲），但每次工作流烧录都多一次 libass 测量，这是性能退化，不是正确性问题。两道钉子保证它被抓到：

- 新增一条不依赖字体的单元测试：用同一组输入分别走 `_render_translated_outputs` 和 `bilingual_ass_text`，断言文本相同（含 CJK、需要转义的字符、带换行的译文）。
- 既有 e2e `test_workflow_burn_reuses_the_rendered_layout_qa_and_ass` 在 measured 一路断言复用恰好发生（各登记 1 次），假设一破它就会红。CI 两个平台都装了字幕字体（`ci.yml:47` 装 `fonts-noto-cjk`，`:115` 断言测量结果为 measured），所以两边都走复用一路，这条 e2e 在 CI 上同样有效。该测试 docstring（`tests/test_e2e.py:312` 附近）还写着「CI 的 ubuntu 走降级一路」，已经过时，顺手改掉。

### 测试

0. **先修夹具（对抗审查发现，已核实）**：`tests/test_pipeline_burnin.py:881` 的 `_register_rendered_layout` 写的是桩 ASS `"[Script Info]\n"`。第七项排在最后，对桩 ASS 恒判不等。不修的话，正向复用用例会红，而 9 条 `refuses_*` 用例会因为第七项而**永远绿**——删掉任何一项前序判定它们照样绿，等于失去意义。夹具改为用 `save_bilingual_ass` 按**当前**画幅与选项真渲 ASS（不按报告参数渲），保证每条拒绝用例只被它自己那一项拦下。然后对每条拒绝用例做一次「删掉对应判定 → 该用例变红」的变异验证，在报告里逐条列出结果。
1. **H1 回归（红先）**：工作流 Job 渲染完成、报告为 measured 且可复用 → 用字体 B 重写 `bilingual.ass` 并重新登记（模拟原子 burn）→ `_reusable_rendered_layout` 返回 `None`。模拟原子 burn 只用现有的 `save_bilingual_ass` 加 `add_artifact`，**不在模块级 import 新符号 `bilingual_ass_text`**，否则旧代码上整个测试文件报 `ImportError`，红的原因就不是 `AssertionError`。
2. **负向控制**：同样的状态不改 ASS → 仍返回路径（不该红时不红）。
3. **端到端**：在 `tests/test_e2e.py` 现有复用测试旁边补一条：渲染 → 原子 `burn_translated_job(target_font=B)` → 工作流烧录腿（`persist_workflow_qa=True`）→ 断言最终 `bilingual.ass` 是字体 A 的渲染结果（比对 Style 行的字体名，或与渲染腿留下的字节比较），且烧录腿发生了重测重渲（按事件计数）。字体 B 必须选本机真实存在的字体家族，否则原子 burn 的布局门可能因测量降级直接拒绝，测不到复用那一步。依赖 libass，缺失时跳过。
4. **文本同源**：见上一节的单元测试。
5. **协议快照**：`tests/test_provider_protocol_snapshot.py` 的场景都是纯字幕 Job，不走烧录，预期零 diff；跑一遍确认。

### 文档

- `docs/RECOVERY.md`「烧录腿复用渲染腿的布局 QA 与 ASS」：补第七项绑定及其理由。
- `docs/ARCHITECTURE.md:13`：那里逐项列了复用的绑定条件，补上第七项。
- `AGENTS.md` 代码结构表的 `pipeline/burnin` 一行，以及不可破坏约束 4 里关于复用的那句：把「磁盘上的 ASS 必须与当前配置重渲结果相同」写进绑定条件。
- `CHANGELOG.md` 的 `[Unreleased]` 记一条修复；`HANDOFF.md` 补日期条目；发现清单 H1 状态改为已修。

改动面：`render.py`、`pipeline/burnin.py`、三个测试文件（`test_pipeline_burnin.py`、`test_e2e.py`、`test_render.py`），以及五份文档，共约 10 个文件。

### 实施记录

- `/check` 两轮：第一轮无阻断，两条低优测试问题已修；复审无问题。
- 9 条 `refuses_*` 拒绝用例逐条做了「删掉对应判定」的变异验证，全部转红。
- 协议快照零 diff；全量 1256 个测试、349 个子测试通过。

## 第 2 批：M1 + M2 + L2 —— 三处小修

### M1：导航侧资格谓词与命令本体同口径

命令本体对源媒体有两道拒绝：文件不在（`workflow.py:681`），以及拿不到有效的源媒体 checksum（远程 Job 走 `_burn_source_media_checksum`，要求 `source_video` 通过 `valid_artifact_path`，否则在 `:688` 报 fingerprint is stale）。导航侧两道都要补，否则「远程 `source_video` 还在、但内容已被改写」时，仍会推荐一条必然失败的命令（对抗审查发现，已核实）。`workflow.py::burned_output_relink_recovery_available` 在 `proof` 判定之前加：

- **本地媒体**：`missing_burn_source_media(job, config) is not None` 时返回 `False`。只 stat 不哈希，守住该谓词「不读取源媒体内容」的约定。
- **远程媒体**：新增关键字参数 `source_video_valid: bool`，由 `recovery.py:1470` 传入 `"source_video" in valid_artifacts`；为假时返回 `False`。这个值在 checksum 记忆化范围内已经算过，零额外哈希。与 `burned_video_valid` 同一种传法。

影响面：

- 本地 Job 的缺失媒体在 `recovery.py:1443` 已经先被拦下，走 `manual_fix` / `relink-source-media`，这条改动对它们没有行为影响。
- 远程 Job 改为落到 `recovery.py:1507-1517`：推荐 `continue`、分类 `retryable`。`burn_translated_job` 在 `source_video` 无效时会重新下载（`burnin.py:449-458`），这是真实可走通的出口。

测试：

- 远程 Job 删除 `source_video` 文件并移走成品 → `status` 不推荐 `relink-burned-output`，推荐 `continue`。
- 远程 Job 改写 `source_video` 的内容并移走成品 → 同上。
- 负向控制：源媒体完好 → 仍推荐 relink。

### M2：`downloaded_bytes` 缺值报「未知」

`download.py:731` 先取原值，`None`（JSON null 或缺键）直接记为 `None`，否则照旧 `int(float(...))`，解析失败仍走 except。合法的字面 `0` 保留为 0。事件的 `percent` 因此为 `null`；`downloaded_bytes` 字段在未知时照旧输出 0，这是 E9 定下的现有协议，本次不动。

- 测试：同一次下载里先给 50%，再给 `downloaded_bytes: null`，再给缺键 → 后两条事件的 `percent` 为 `None`；负向控制：字面 `0` 仍得到 `percent == 0.0`。

### L2：骨架导出保护自己的报告路径

`pipeline/context.py`：把报告路径 `artifacts/translation-context.json` 的计算提到覆盖保护之前，作为 `extra=(report_path,)` 传给 `protected_job_paths`，与烧录 `--output` 同口径。

- 测试：首次运行（报告尚未登记）时 `--export-glossary` 指向 `artifacts/translation-context.json` → 以用户输入错误拒绝，且不写任何文件、不登记 artifact。

### 文档

- `docs/RECOVERY.md`：`:292-300` 的「远程 Job 刻意例外」与 `:370-383` 的 relink 资格段，补上导航侧的源媒体两道判定。
- `workflow.py::missing_burn_source_media` 的 docstring（`:337-346`）：原文只写了两个调用点、按 `local_only` 区分，改完多了第三个调用点，要补上。
- `CHANGELOG.md` 三条修复；发现清单三条状态改为已修；`HANDOFF.md` 一条日期条目。
- `docs/EVENTS.md` 已经写明「解析不出来 percent 为 null」，无需修改，核对一遍即可。

改动面：4 个源文件（`workflow.py`、`recovery.py`、`download.py`、`pipeline/context.py`）、3 个测试文件、4 份文档。

### 实施记录

- `/check` 无阻断。
- 同类站点普查提出「烧录 `--output` 指向 `media-qa.json` / `burn-fingerprint.json` 会被覆写」。实测 FFmpeg 对 `.json` 扩展名报 `Unable to choose an output format`，退出前不创建文件，不可触发，不修。
- 全量 1262 个测试、347 个子测试通过（含文档同步后 HANDOFF 守卫新增的子测试）。

## 第 3 批：O1 + O2 + O3 —— 唯一实现与死代码

- **O1**：`pipeline/polish.py:186,212` 两处改调 `resolved_translation_policy(job, config)`。`polish → common` 已在 `tests/test_pipeline_imports.py` 的白名单里。
- **O2**：删除 `pipeline/semantic.py` 的 `_agent_manifest_fingerprint`，改从 `xvt.translate` 导入 `agent_translation_manifest_fingerprint`（`semantic` 已经从 `xvt.translate` 导入别的名字）。两份代码逐字相同，在途 manifest 的指纹不变。`tests/test_provider_protocol_snapshot.py:253` 有一条注释引用了被删的名字，一并更新（只改注释，不动 golden）。
- **O3**：删除 `pipeline/translation.py` 的 `_media_data`、`_media_duration_ms` 与 `workflow_config.py` 的 `with_burn_fingerprint`。删除前再 `rg` 一遍全仓与 `tests/`，确认仍是零引用。

纯重构，行为零变化：协议快照必须零 diff（AGENTS 修改流程第 8 条），全量 pytest 通过即为验收。不加 CHANGELOG 条目（用户不可见）；发现清单状态改为已修。

### 实施记录

- `/check` 无阻断、问题清单为空：O1 读码确认严格等价（两处调用点函数开头 `config = config or require_workflow_config(job)`，`TranslationPolicy` 无 `__bool__` / `__len__` 恒为真）；O2 两份实现逐字相同；O3 全仓 `rg` 无动态引用。
- 实际改动 5 个文件（+8 / -34），另由 ruff 清掉随之不用的 `dataclasses.replace` import。
- 全量 1262 个测试通过，协议快照、import 白名单与事件 golden 零 diff。

## 方案对抗审查记录

2026-11-28 由一个 Opus agent 只读审查，没有阻断项，提出 3 条应改、2 条建议，主会话逐条核实后全部采纳，已改进上文：

- **应改**：H1 的单元测试夹具写的是桩 ASS，加第七项后会让 9 条拒绝用例失去意义（实测）；M1 漏了「远程 `source_video` 在、但 checksum 已失效」这一道；两批的文档同步清单都有漏项。
- **建议**：去掉「CI ubuntu 走降级」这条过时表述；补上 H1 红先测试的写法要求，以及 O2 要顺带改的快照注释。

确认成立的前提：
- 两腿渲染逐字相同（实测：pysubs2 字节一致；`load_cues` 读回后渲染一致，含 CJK、花括号、换行与超宽换行）。
- 两腿的字体与画幅同源（读码）。
- 写 `bilingual_ass` 的只有两处。
- M1 的 `continue` 出口真实可走。
- L2 不会误拦合法的重复运行。
- O1 完全等价（`TranslationPolicy` 恒为真，`config` 不可能为 None）。
- O2、O3 没有隐藏引用。
- 协议快照不受影响。

第 1 批算上本方案与发现清单共约 12 个文件，超出修改流程第 2 条的 10 个文件。超出的部分都是文档，源码只有 `render.py` 与 `pipeline/burnin.py` 两个，可以独立验证，所以不再拆分。

## 每批共同的验证与流程

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

按 AGENTS「迭代开发流程」：实现交给 subagent（第 1 批用 Opus，第 2、3 批用 Sonnet）→ `/check` 循环到通过 → 更新文档 → 询问是否提交、推送、开 PR → 用户手动合并 → 拉取收尾，再开下一批。本方案文档与发现清单随第 1 批的分支一起提交。

回滚：三批都只改代码与文档，不迁移任何数据，不改 Job / artifact schema，revert 对应 PR 即可。
