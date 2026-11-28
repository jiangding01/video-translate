# 源 cue 重新生成时失效旧译文（T1）方案

处理 [2026-11-28 增量审查发现清单](REVIEW_FINDINGS_2026_11_28.md) 第二波的 T1。本文是**第三版**。前两版各自的错误与改法见文末「方案对抗审查记录」。第二版提出的用户意图守卫，经用户决定（2026-11-28，选项 A）拆出另立为 T7，本批不做。

## 问题（已核实）

`continue_workflow` 的转写腿（`workflow.py:1731-1751`）在三种情况下会重新生成源 cue：`source_cues` 无效、`source_srt` 无效、源选择不匹配。它调用的是 `resume_job` / `resume_remote_transcription`。转写子包登记 `source_cues` 的四处（`transcription/local.py:434`、`:574`，`remote.py:182`，`resume.py:127`）都只调 `common.add_artifact`，而 `add_artifact` 只替换登记项、不做任何失效（`common.py:260`）。整个子包里只有 `rebuild-source`（`resume.py:440`）会跑 `downstream_of(SOURCE_CUES)`。

所以，只要重新生成的源 cue 与原来不同，旧的 `translated_cues`、渲染产物与烧录成品都仍然 checksum 有效，`_translation_satisfied` 判为已完成。审查 agent 实测（ASR 打桩，其余全走真实路径）：`continue` 返回 `completed`，新源 cue 是 `(1, 3000-4350, "Goodbye.")`，译文却还是旧时间轴的 `(1, 1000-1950, "你好")`。这违反不可破坏约束 1、约束 7，也违反「完成必须对应一个真的完成了的 Job」。

**触发条件**：`source_cues` 失效，并且重新生成的内容与原来不同。现实中有三条路径：
- 词级 checkpoint 也不在了，只能重跑 ASR；
- xvt 升级后分段算法变了，同一份 words 切出不同的 cue；
- 远程平台字幕被更新了。

**不会触发**：words 还在、算法没变时，重切出来的字节与原来逐字相同（实测）。

## 方案

### 1. 登记点按调用方显式分类

两个共用函数会被「读回再写」和「重新生成」两种调用方共同调用，函数本身没有可用来区分的条件。所以给它们各加一个关键字参数 `regenerated: bool`，**由调用方传入，函数内部不推断**（审查 A1）。逐处分类如下（审查读码确认）：

| 登记点 | 调用方 | 分类 | 处理 |
| --- | --- | --- | --- |
| `local.py:434`（`_process_adaptive_media`） | — | 重新生成 | 走 helper |
| `remote.py:182`（legacy `_process_acquired_media`） | — | 重新生成 | 走 helper |
| `local.py:574`（`_finish_subtitle_job`） | `resume.py:194` | 读回再写（`cues_path` 有效） | `regenerated=False` |
| 同上 | `resume.py:220` | 重新生成（从 `input_subtitles` 重新解析） | `regenerated=True` |
| 同上 | `local.py:682` | 首次转写 | `regenerated=True`（没有旧登记，helper 不做任何事） |
| `resume.py:127`（`_finish_resumed_source`） | `resume.py:239` | 读回再写 | `regenerated=False` |
| 同上 | `resume.py:369`（legacy） | 重新生成 | `regenerated=True` |

`regenerated=False` 的路径继续用 `add_artifact`，并加注释说明原因：这份内容来自一份 checksum 有效的源 cue，语义上没有变。如果这里也按字节比较，将来只要改了 `Cue` 的字段或序列化格式，所有老 Job 都会被整片重译、重烧。

新增参数**不设默认值**。漏传会直接 `TypeError`，避免某个调用点被静默归错类。

### 2. 唯一的重新生成登记入口 `transcription.shared.register_source_cues(job, path, event_sink)`

1. 取旧登记的 checksum（`artifact_checksum_for` 返回的**登记值**）和新文件的 checksum。旧登记不存在（首次转写），或者两者相等（确定性重切），就直接 `add_artifact` 返回。
2. 两者不等时，全部在内存里完成，写法照 `resegment.py:154-178`：
   - 失效集合 = 完整的 `downstream_of(SOURCE_CUES)`，**一项都不扣**（审查 B1），再并入三项用户意图记录：`SOURCE_REVIEW_REVISION`、`TRANSLATION_RESEGMENTATION`、`TRANSLATION_REVIEW_REVISION`。这三项都绑定旧的源 cue，留着就是 `status` / `verify` 里的假证据（审查 S3）。这与 `rebuild-source`、重分段的处理口径一致。
   - 从 `job.artifacts` 摘掉失效集合，并直接构造新的 `Artifact("source_cues", ...)` 追加进去；
   - 直接改写 `TRANSLATE`、`RENDER`、`BURN`、`MEDIA_QA` 四个 stage 记录为 `PENDING`，**不调 `set_stage`**（它每调一次就写一次盘，`common.py:175`，审查 D1）；
   - 调 `clear_burn_fingerprint(job)`；
   - **只调一次 `save_job`**；
   - 写盘之后先为每个被摘掉的 artifact 发 `artifact_invalidated`，再发新 `source_cues` 的 `artifact_created`。顺序与 `rebuild-source` 一致：先落盘，再发事件。

### 3. 为什么失效完整闭包

`source_selection`、`source_srt`、`subtitle_qa` 也在闭包里，而且都由转写腿自己重新产出。

- 正常路径上，它们会紧接着被重新登记。`_record_source_selection` 本身要求 `source_cues` 已经登记（`shared.py:139`），所以只会发生在登记之后。
- 源 QA 不放行时，四处登记点都会提前 return，不渲染 `source.srt`（`local.py:448`、`:591`，`remote.py:184`，`resume.py:150`）；QA 整体失败时会 raise。这时三项缺失，下一次 `continue` 的入口条件（`workflow.py:1731`）会重跑转写腿，这才是 fail closed。如果扣掉 `source_srt`，就会留下一份 checksum 有效、时间轴却是旧的 `source.srt`。

### 4. 保留不动的东西

- `input_translation_subtitles` 是用户输入，与 `rebuild-source` 同口径保留。它能否套回新的源时间轴，由既有谓词 `pending_translation_import_blocker` 判定。
- `ALIGNED_SUBTITLE_QA` / `SOURCE_CANDIDATE_QA` / `SUBTITLE_ALIGNMENT` 在 `SOURCE_CUES` 的上游，现代路径会在同一次运行里重算。
- 润色和语义校对没有独立的 stage，进度 checkpoint 都在闭包里。字幕与译文的人工确认记录绑定 `source_cues` checksum（`review.py:53`、`:348`），会自动失效。失效之后，API 模式不会复用旧批次，`plan_advance_steps` 会排出 `translate`（审查读码确认）。

### 冻结 legacy 路径

AGENTS 说的「冻结」是不跟进功能演进。这次是正确性修复，并且经同一个 helper 统一接入，所以 legacy 登记点同样按上表处理。

### 行为变化（用户可见）

`continue` 和 `resume` 现在可能失效译文与烧录成品：前提是重新生成的源 cue 与原来不同。

- API 模式会接着重译，要付费；Agent 模式会停在 `awaiting_input`。
- 做过源文修订、重分段或译文人工修订的 Job，如果源 cue 文件丢失后被重新生成，**这些修订会随旧源 cue 一起失效**，并有 `artifact_invalidated` 事件留痕。这种情况下改为先等待人工确认，属于 T7，另立项。

### 否决的替代

- **把「checksum 变了就失效下游」做进 `add_artifact`**：重分段、源文修订、`rebuild-source` 的失效范围各不相同，全局化会造成重复失效或错误范围。
- **让 `_translation_satisfied` 绑定 `source_cues` 的 checksum**：要往产物里加字段，协议快照要重新生成，在途 Job 全部失效一次；而且它只挡判定，陈旧产物仍然留在盘上。
- **本批就做用户意图守卫**：第二版审查显示，它需要转写入口、`recovery`、批处理三处共用一个只读谓词，还要按 Job 类型分别给出口，否则 `status` 会推荐一条必然失败的命令。按用户决定拆为 T7，照 `pending_translation_import_blocker` 的模式单独立项。

### 已知残留

- **T6**：已经被 T1 弄坏的在途 Job，登记值与文件一致，helper 发现不了。
- **T7**：在用户意图记录存在时，重新生成会静默失效这些记录并触发重译，不会先等人工确认。

两项都在发现清单中，状态 `待决策`。

## 最脆弱的假设

本方案假设上表中的「读回再写」调用方都确实读的是 **checksum 有效**的源 cue。判据是调用方里的显式条件，例如 `resume.py:194` 的 `cues_path` 有效。

**如果某个读回再写调用方，其实是在源 cue 失效后从别处拼出来的内容**，它会被错分，T1 在那条路径上残留。缓解办法：

- 实现时逐个读这三处调用方（`resume.py:194`、`:239`，以及 `local.py:682` 的首次转写），确认条件成立，并在报告里引用条件所在的行；
- 分不清的，一律传 `regenerated=True`（宁可误失效，不残留 T1）；
- 两类各至少配一条测试。

## 测试

1. **T1 回归（红先）**：照 `tests/test_workflow.py` 的 `_translated_video_job`（约 `:3384`）搭一个已完成的翻译 Job，删掉 `source-cues.json` 和 `word_transcript`，ASR 打桩返回**不同**的 transcript，跑 `continue_workflow`。这条要走真实的 `local.py:434` 路径。断言：
   - 旧的 `translated_cues` 已被摘掉；
   - API 打桩下，最终译文对应新的源 cue；Agent 模式下停在 `awaiting_input`；
   - 不得以旧译文判 `completed`。

   旧代码上必须以 `AssertionError` 失败。
2. **负向控制**：words 仍在、只删 `source-cues.json` → 重切出相同字节 → 不发 `artifact_invalidated`，译文保留，`continue` 直接完成，不重译，也不调用 ASR。
3. **源 QA 不放行路径（审查 B1）**：重新生成的源 cue 让源 QA 判为 `needs_review` → 确认放行后 `continue` → 断言 `source.srt` 对应新时间轴，没有用旧的 `source.srt` 交付。
4. **用户意图记录随之失效**：做过源文修订的 Job 丢失源 cue 后 `continue` → 断言 `source_review_revision` 已摘掉，并发出了对应的 `artifact_invalidated`。
5. **读回再写不触发失效**：覆盖 `resume.py:194` 或 `:239` 的读回再写路径（例如只缺 `source_srt`、`source_cues` 有效）→ 不发 `artifact_invalidated`。
6. **helper 单元测试**（`tests/test_pipeline_transcription.py`）：首次登记、同 checksum 时都不失效；checksum 不同时，失效集合恰好等于「完整闭包 + 三项用户意图记录」；事件顺序是 invalidated 在前、created 在后；整个过程 `save_job` 只调用一次（打桩计数）；stage 记录直接改写，`set_stage` 没有被调用（打桩断言），防止实现时退回去用会多次写盘的 `set_stage`。
7. **`resume` 单独运行**同样会失效，不只是 `continue`。
8. **协议快照与事件 golden 零 diff**。

注意（审查 N3）：纯字幕 Job 上，`_finish_subtitle_job` 会把 `TRANSLATE` / `BURN` / `MEDIA_QA` 改回 `SKIPPED`，所以测试不要断言运行结束后这些 stage 是 `PENDING`。

## 文档

- `docs/RECOVERY.md`：补上「转写腿重新生成出不同的源 cue 时，失效完整下游与用户意图记录」。
- `README.md:298`（`xvt resume`）与 `docs/ARCHITECTURE.md:144`：原文写「只恢复转写 checkpoint」，改为写明上述行为变化。
- `AGENTS.md`：代码结构表 `transcription/shared` 一项补上 `register_source_cues`；CLI 语义里的 `resume` 一条同步更新。
- `CHANGELOG.md`、`HANDOFF.md`、发现清单（T1 状态，以及新增的 T7）。

改动面：4 个源文件（`transcription/shared.py`、`local.py`、`remote.py`、`resume.py`）、2 个测试文件、约 7 份文档。

## 验证

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
```

另外单独跑协议快照、事件 golden，以及 `tests/test_pipeline_imports.py`。

回滚：只改代码和文档，不迁移数据、不改 schema，revert 即可。

## 方案对抗审查记录

**第一轮**（Opus，只读）：1 个阻断、3 个应改、3 个建议，主会话复核后全部采纳。

- **B1**：第一版把 `SOURCE_SRT` 扣出了失效集合。但源 QA 不放行时会提前 return，留下时间轴陈旧的 `source.srt`。
- **S1**：第一版说「`resume.py:83` 在 `:127` 之前登记源选择」，这与事实相反——`:83` 位于 `:159` 才被调用的函数里。成因是拿 grep 出来的行号先后去推断执行先后。
- **S2**：「先登记、后失效」之间留有崩溃窗口。
- **S3**：漏了三类用户意图记录。
- **N1**：读回再写不应走失效判定。
- **N2**：在途已损坏的 Job（即 T6）。
- **N3**：纯字幕 Job 的 stage 复位会被覆盖；另漏了 README / ARCHITECTURE 两处同步项。

**第二轮**：1 个阻断、3 个应改、2 个建议。

- **C1**：守卫拒绝之后，`status` 和批处理仍会推荐必然失败的 `continue`，而且每次都是 ASR 跑完才拒绝。
- **A1**：两个登记函数被两类调用方共用，没有可用的分支条件。
- **A2**：`TRANSLATION_REVIEW_REVISION` 会长期留在登记里，放进守卫会误拦。
- **A3**：守卫给的两条出口，对纯字幕 Job 和平台字幕 Job 走不通。
- **D1**：`set_stage` 会多次写盘，事件也应在落盘之后再发。
- **D2**：守卫放在 `try` 块里，会把失败记到错误的 stage 上。

处理：C1、A2、A3、D2 都源于守卫，按用户决定把守卫拆为 T7；A1 改为显式参数；D1 改为照重分段的写法单次写盘。

**第三轮（最后一轮）**：没有阻断问题，可以进入用户批准。审查确认了以下几点：

- 分类表七行准确：`_finish_subtitle_job` 只有 3 个调用点，`_finish_resumed_source` 只有 2 个。读回再写的前提 `valid_artifact_path` 会做一次全量 checksum 校验（`recovery.py:118-141`）。
- `clear_burn_fingerprint` 本身不写盘（`workflow_config.py:221-237`）。
- 三项修订记录被失效之后，`status` 给出 `translate`，不会走进死胡同。
- `tests/` 里没有直接调用这两个函数的地方，改动面没有被低估。

采纳一条建议：单元测试里断言 `set_stage` 没有被调用。

确认成立的前提：T1 可复现；words 在时重切逐字相同；进度 checkpoint 都在闭包里；确认记录绑定 `source_cues` checksum；不存在「`source_cues` 登记缺失而译文仍有效」的路径；新增 import 不成环；重分段之后源选择不匹配、只缺 `source_srt` 这两种情况都走读回再写。

### 实施记录

- `/check` 两轮：第一轮无阻断，提出两条低优测试问题，已修；复审无问题。
- 两类调用点都做了变异验证，实现者与复审者各自实跑：
  - **重新生成**一类：把 `resume.py:239`（纯字幕 Job 从 `input_subtitles` 重新解析）的 `regenerated=True` 改成 `False`，只有 `test_subtitle_job_reparsed_from_input_invalidates_revision` 一条变红，报 `AssertionError: 'source_review_revision' not found in []`。这条用例是第一轮 `/check` 指出缺失后补上的。
  - **读回再写**一类：把两处读回再写的调用点改传 `True`，两条读回用例都以 `AssertionError` 变红。
- 全量测试数见 HANDOFF「当前快照」（1274 个测试、351 个子测试通过）。
