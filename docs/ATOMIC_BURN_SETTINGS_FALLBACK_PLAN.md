# 原子 burn 省略参数时沿用持久化目标（T2）方案

处理 [2026-11-28 增量审查发现清单](REVIEW_FINDINGS_2026_11_28.md) 中的 T2。用户在 2026-11-29 判定：这种不对称是缺陷，原子 `burn` 改为与 `preview` 对齐（选项 A）。

## 问题（已核实）

`preview_translated_job`（`pipeline/burnin.py`）在参数省略时，会沿用 Job 持久化的 `config.workflow`，涉及四项：

- `hardware_encoding`：持久化值，没有 workflow 时取 `DEFAULT_HARDWARE_ENCODING`；
- `target_font` / `source_font`；
- `burn_media`：有值时用作媒体，否则回到 `job.input`，远程 Job 则用 checksum 有效的 `source_video`。

原子 `burn_translated_job` 一项都不沿用，CLI（`cli.py:2933`）也是原样透传：

- 字体省略时传 `None`，于是用平台默认字体；
- `--software` 是 `store_true`，省略时 `hardware_encoding=True`；
- 不读 `burn_media`，于是回到 `job.input`。

后果有三条，均已实测或读码确认：

1. `run --burn --target-font X` 之后，用户再跑一次 `xvt burn JOB`，`bilingual.ass` 就被改回默认字体。
2. 跑过 `relink-source-media` 把源媒体搬走之后，`xvt burn JOB` 不带 `--media` 会回到 `job.input`，也就是旧路径。文件已经不在了，所以**必然失败**。用纯音频 Job 加 `--burn-media` 跑出来的 Job 同理。
3. 同一个 Job 上，`preview` 与 `burn` 的结果互相矛盾：预览看到的是字体 X，烧出来的却是默认字体。

文档只在 `--software` 的共享 help 里写了编码这一项的不对称，字体与媒体都没写。CHANGELOG 与 HANDOFF 档案里也找不到「burn 刻意不沿用」的设计记录。

## 方案

### 1. 抽出唯一的沿用判定

在 `pipeline/burnin.py` 新增私有 helper `_atomic_render_settings(job, *, media, hardware_encoding, target_font, source_font)`，返回四项已决议的值：`hardware_encoding`、`target_font`、`source_font`、`configured_media`。规则逐行搬自 `preview` 现有的写法：

- 显式传入的参数优先；
- 省略时取 `get_workflow_config(job)` 里的持久化值；
- 没有 workflow 的原子 Job，字体回到 `None`（平台默认），编码回到 `DEFAULT_HARDWARE_ENCODING`，`configured_media` 为 `None`。

`preview` 与 `burn` 都改调这个 helper，各自只保留远程媒体那一支，因为两者在这里刻意不同：`preview` 要求已有一份 checksum 有效的 `source_video`，`burn` 会去下载。理由是不让两份沿用规则再各自漂移，这正是 T2 的成因。

### 2. `burn_translated_job` 的签名

`hardware_encoding: bool = True` 改为 `bool | None = None`，由 helper 决议。工作流烧录腿（`workflow.py:1471-1477`）显式传入 `config.burn_media`、`config.hardware_encoding`、`config.target_font`、`config.source_font`，所以**行为不变**。

媒体的决议顺序与 `preview` 相同：显式 `--media` 优先；其次是 `configured_media`（持久化的 `burn_media`）；再次是 `job.input`，远程 Job 走原有的 `source_video` 加下载腿。

### 3. CLI

- `burn` 的 `--software` 改为 `action="store_true", default=None`，与 `preview` 相同；`_cmd_burn` 传 `hardware_encoding=(None if arguments.software is None else False)`。
- `preview` 与 `burn` 的 `--media`、`--software`、`--target-font`、`--source-font` 八个注册点改用 `_help_with_job_fallback(...)`，补上 #160 定下的那句回退说明。其中 `preview` 的四个本来就会回退，只是 help 漏写了，这是一处既有缺口，顺带补上。
- `_ARG_HELP["--software"]` 的共享基础文案改写为：只有 `run` / `batch` 在省略时优先硬件编码；`preview` 与 `burn` 改由回退后缀说明。按命令真假不同的说法，不留在共享文案里（#160 的口径）。
- `tests/test_cli_command_tables.py` 的反向守卫 `test_job_fallback_claim_survives_where_it_holds` 目前只覆盖 `TRANSLATION_SETTING_ARGS`，新增一组「`{preview, burn}` × `{--media, --software, --target-font, --source-font}`」的覆盖，计数同步更新。否则把这八个后缀全删掉，守卫照样是绿的。

### 沿用范围只有三项：媒体、字体、编码；输出不沿用

持久化的 `burn_output`（`run --burn --burn-output /x/final.mp4`）**不在**沿用范围内。原子 `burn` 省略 `--output` 时，照旧写到 `artifacts/burned.mp4`。理由是原子命令不应该覆写工作流的最终交付物：用户在自己指定的位置拿到的那份成品，不能因为跑了一次临时的原子烧录就被替换掉。这是既有行为，本方案不改，只在文档里写明。

既有的副作用也要一并写清楚：原子 `burn` 会把 `burned_video` 的登记改指到它这次的输出（`burnin.py:517-519`），之后 `continue` 会因为 proof 失配而按持久化目标重烧，最终交付物回到 `burn_output`。所以 README 和 AGENTS 里一律写「省略的**媒体、字体、编码**沿用持久化目标」，不写笼统的「沿用持久化目标」，免得读者以为输出也会沿用（对抗审查应改 1）。

### 不在范围内

- **原子 burn 之后 `continue` 仍会重烧一次。** 原子 `burn` 按约定不签发 v2 proof（AGENTS CLI 语义、约束 7）。它重新登记 `burned_video` 之后，proof 里登记的成品 checksum 就对不上了，`continue` 会照旧重烧。要消除这一次重烧，就得让原子 `burn` 在「全部参数都来自持久化目标」时签发 proof，这会改动授权凭据的契约，需要单独立项。本方案只消除「字体被改回默认」与「搬家后必然失败」。在发现清单里把 T2 的状态拆成两部分写明。
- **N1**（显式换字体后交付的 ASS 与 QA 报告不一致）：本方案之后，N1 只剩「用户显式传入不同字体」这一种触发方式，仍然待决策。

## 最脆弱的假设

本方案假设 `config.workflow.burn_media` **只可能是已解析的本地绝对路径或 None**，不会是 URL。对抗审查读码确认了这一点：写入点只有两处，`persisted_config`（`workflow.py:249-251`，一律先做 `expanduser().resolve()`）和 `relink-source-media`（`workflow.py:895`，写入的同样是已解析的本地路径）；`batch` 不写这个字段。就算用户给 `--burn-media` 传了 URL，它也会被解析成一个无意义的本地绝对路径，不会以 URL 形态保留下来。`preview` 现在就是直接把它当 `Path` 用的。

路径事后失效时，`burn` 报「video file does not exist」。工作流腿也是这个结果，而且比现在回到 `job.input` 更准确。

所以 helper **不为 URL 形态另设分支**。第一版方案里写的「视同 None」缓解不可达；万一可达，它的处理也和工作流的 `_burn_media_value`（会走远程腿）不一样，等于凭空造出第三套规则（对抗审查建议 3）。改为在 helper 的注释里写明「该字段一定是已解析的本地路径」，并注明写入点所在。

## 测试

1. **字体沿用（红先）**：workflow Job 持久化 `target_font=X`，跑 `xvt burn JOB` 不带字体参数，断言写出的 `bilingual.ass` 的 Style 行是 X。旧代码上它是默认字体，应以 `AssertionError` 失败。打桩只替换 FFmpeg 和 ffprobe。
2. **搬家后能找到媒体（红先）**：`relink-source-media` 之后（或直接构造持久化的 `burn_media`），`xvt burn JOB` 不带 `--media` 应当用新路径。旧代码上应以「video file does not exist」失败；按测试写法，要么断言抛错，要么断言 burn 收到的路径，使失败落在 `AssertionError`。
3. **编码沿用（红先）**：持久化 `hardware_encoding=False`，跑 `xvt burn JOB` 不带 `--software`，断言走软件编码。
4. **显式参数仍然覆盖**（负向控制）：传 `--target-font Y` / `--media P` / `--software`，结果分别是 Y / P / 软件编码。
5. **原子 Job 不受影响**（负向控制）：没有 `config.workflow` 的 Job 仍用平台默认字体、`job.input`、硬件优先。
6. **工作流烧录腿零变化**：既有用例全部通过；另外抽查一条事件计数用例，确认 H1 的复用判定不受影响。持久化字体与 helper 决议出的字体相同，所以复用照常成立。
7. **help 守卫**：新增的反向覆盖要做一次变异，删掉 `burn --target-font` 的回退后缀，确认守卫变红。
8. **协议快照与事件 golden 零 diff**。

## 文档

- `README.md` 中 `:116` 的 `--software` 说明与 `xvt burn` 小节：写明省略的**媒体、字体、编码**沿用持久化目标，**输出不沿用**；显式参数会覆盖沿用值；原子 burn 仍不签发 proof。
- `AGENTS.md` CLI 语义中 `xvt burn` 一条：补「省略的媒体、字体、编码沿用持久化目标（与 `preview` 同口径），输出不沿用」。原文「本地纯音频 Job 必须通过 `--media` 提供视频」要改为「未持久化 `burn_media` 时必须……」。
- `skills/video-translate/SKILL.md`：`:136` 写着纯音频 Job「必须用 `--media` 提供视频」，同上修改，并同步 `--software` 的说明；`:128` 讲 `preview` 的那一句补上回退。AGENTS 第 9 条点名了 Skill（对抗审查应改 2）。
- `docs/RECOVERY.md` 中原子 `burn` / `preview` 的相关段落：同步一句。
- `CHANGELOG.md`：用户可见的行为变化。
- `HANDOFF.md`、发现清单的 T2 状态（标为部分已修，并注明重烧一次属于范围外）。

改动面：`pipeline/burnin.py`、`cli.py` 两个源文件；`test_pipeline_burnin.py`、`test_cli.py`、`test_cli_command_tables.py` 等约三个测试文件；文档约六份（README、AGENTS、RECOVERY、SKILL、CHANGELOG、HANDOFF，另有发现清单）。合计约 11–12 个文件，超出修改流程第 2 条的 10 个。超出的部分全是文档，源码只有两个，能够独立验证，所以不拆分。

## 方案对抗审查记录

**第一轮**（2026-11-29，Opus，只读，在临时 worktree 里做了原型）：没有阻断问题，提出 2 处应改和 1 条建议，审查者表示补齐后即可进入批准。已全部写进本文：

- **应改 1**：没有表态 `burn_output` 是否沿用。补写「输出不沿用」及理由，文档措辞限定为「媒体、字体、编码」三项。
- **应改 2**：文档清单漏了 `skills/video-translate/SKILL.md`。
- **建议 3**：URL 视同 None 的缓解不可达，而且会形成第三套规则，已删除。

**原型实测**：按本方案加上回退之后，全量 1282 条测试**全部通过，零红**。这同时证明两件事：
- 工作流腿、H1 复用判定、事件计数用例和协议快照都不受影响；
- 现有测试里没有一条锁住了旧的不对称，所以三条红先测试都必须新写。

**评估「仍会白烧一次」**：审查判断放在范围外是合理的。曾考虑「默认输出路径时不重新登记 `burned_video`」，这个办法不成立：默认路径就是已登记成品所在的位置，原子 burn 会覆写那个文件，登记的 checksum 当场失效，`continue` 照样会重烧，`verify` 还会报错。硬件编码的输出又不保证逐字节相同，所以不签发 proof 就无法省掉这一次重烧。

确认成立的前提：`burn_media` 只会是已解析的本地路径或 None；工作流腿等价；远程腿拆分干净；help 守卫不冲突，而且反向覆盖必须用显式的 `{preview, burn}` 组合，不能并入 `TRANSLATION_SETTING_ARGS`，否则 `run` / `batch` 的 `--target-font` 会被误要求带上回退句。

## 验证

```bash
uv run --no-sync ruff check src tests
uv run --no-sync ruff format --check src tests
uv run --no-sync pytest -q
uv run --no-sync xvt --help
uv run --no-sync xvt burn --help
uv run --no-sync xvt preview --help
```

回滚：只改代码与文档，不改 schema，revert 即可。

## 实施记录

- `/check` 两轮：第一轮无阻断，提出三条低优问题，已修；复审无问题。
- 三条低优问题的修法：`--software` 共享文案改成对所有命令都成立的写法；删掉死参数 `media`；补 CLI 层用例 `test_burn_maps_software_flag_to_a_tri_state`，钉住 `_cmd_burn` 对 `--software` 的映射：省略时传 `hardware_encoding=None`（交给 helper 沿用持久化值），给出时传 `False`。变异验证：把映射改成 `not arguments.software` 后，该用例以 `AssertionError: True is not None` 失败（实现者与复审者各自实跑）。
- 红先结果：媒体那条在旧路径留一份陈旧副本，让失败落在断言上，而不是因找不到文件而报别的错。
- 范围外残留：原子 burn 仍不签发 v2 proof，之后 `continue` 仍会重烧一次。
- 全量测试数见 HANDOFF「当前快照」（1291 个测试、361 个子测试通过）。
