# 锁文件与 CI 的 uv 版本对齐方案

处理 HANDOFF「下一步待办」第 1 条：CI 的 uv 固定在 0.12.1，本机已经是 0.13.5。`ci.yml` 的注释要求「升级节奏同 uv.lock——本机 `uv --version` 变了就一起升」。

## 核实过程（推测被推翻）

我原先以为，锁文件需要更新是 uv 版本不同、锁文件格式随之变了。核实结果否定了这个推测：

- 本机 uv 0.13.5 执行 `uv lock --check`，退出码为 1，提示「The lockfile at `uv.lock` needs to be updated」。这一步只读，工作区保持干净。
- `uv.lock` 的头部（由用户在本机读取，因为权限设置不允许我读这个文件）是 `version = 1`、`revision = 2`。
- 用户执行 `uv lock --dry-run`，输出**只有一行变化**：`Update xvt-video-translate v0.1.1 -> v0.2.0`。

所以**真正的原因是发版遗漏**：2026-10-17 发布 0.2.0 时，`pyproject.toml` 与 `src/xvt/__init__.py` 的版本号升了，但没有重新生成 `uv.lock`。锁文件里记录的项目自身版本还停在 0.1.1，没有任何第三方依赖的解析变化。

这个遗漏一直没被发现，是因为 CI 用的是**不带 `--locked`** 的 `uv sync --extra dev`（`ci.yml:129`）：每一次 CI 都在 runner 上悄悄补齐了这一处差异，从不报错。也就是说，CI 测的从来不是仓库里提交的那份锁文件，而 AGENTS 的发版流程里本来就没有 `uv lock` 这一步。

## 方案（三处改动，放在同一个 PR）

1. **重新生成 `uv.lock`**：用本机 uv 0.13.5 执行 `uv lock`。预期变化只有项目自身的版本 0.1.1 → 0.2.0，0.13.5 写文件时也可能顺带调整 `revision`。**这一步由用户在本机执行**，因为权限设置保护着 `uv.lock`，我不绕开。执行后用 `git diff --stat uv.lock` 和 `uv lock --check`（应当退出码为 0）确认。
2. **CI 的 uv 升到 0.13.5**：只改 `ci.yml:99` 的 `version: "0.12.1"`。注释照旧。
3. **CI 改用 `uv sync --locked --extra dev`**：以后锁文件一旦落后，CI 会直接报错，而不是悄悄改写。这一条正好能拦住本次这种发版遗漏。

**三处必须在同一个 PR 里**：
- 只加 `--locked`，不重新生成锁文件：CI 会立刻变红，因为锁文件确实过期了。
- 只升 uv、不改锁文件：CI 继续在 runner 上悄悄补齐，问题照旧。
- 锁文件如果由 0.13.5 写出并调整了 `revision`，CI 也必须用 0.13.5 读它，版本才是一致的。

**同步发版流程**（AGENTS「发版流程」，`AGENTS.md:159`）：在「升 `pyproject.toml` 与 `src/xvt/__init__.py` 版本号」之后加上「→ `uv lock`」，并写明 CI 的 `--locked` 会拦下遗漏。这是这次发现的、目前文档里还没有的约束，按 Knowledge Sync 原则应写进 AGENTS。

### 不改的东西

- README（`:618`）与 CONTRIBUTING（`:6`）里给开发者的 `uv sync --extra dev --extra asr-mlx`：那是本地开发时同步依赖的命令，开发者改了依赖之后就需要它去更新锁文件。如果改成 `--locked`，正常开发会被挡住。
- yt-dlp 的固定版本 `2026.11.23`：与本机一致，不改。
- 第三方依赖：dry-run 显示没有任何变化。

## 对抗审查（方案阶段自审）

| 攻击点 | 结论 |
| --- | --- |
| **最脆弱的假设**：`uv lock` 的实际写入与 dry-run 一致，只改项目自身版本 | dry-run 是 uv 官方的预演，用的是同一套解析。用户执行后，用 `git diff uv.lock` 核对：如果出现第三方包的变化，就**停下来**，逐个列出再决定，不直接提交 |
| `revision` 如果被改成 3，旧版 uv（0.12.1）能不能读 | 同一个 PR 里 CI 已经升到 0.13.5，CI 不受影响。开发者本机版本不一，本来就以 CI 为准；README 已写明使用 uv，这一条不额外要求版本 |
| `--locked` 会不会让 setup-uv 的缓存或别的步骤出问题 | `--locked` 只断言锁文件是最新的，不改变安装行为。setup-uv 的缓存键基于 `uv.lock` 的内容，锁文件变了，缓存会自然失效一次 |
| 升到 uv 0.13 后，`uv run --no-sync`、`uv tool install`、`uv tool dir --bin`、`uv build` 的行为有没有变 | 本机就是 0.13.5，这些命令在本会话里都跑过并且通过：全量测试、`uv tool dir --bin`；`uv build` 本会话没跑过，实现时补跑一次。CI 侧由真实运行证实 |
| 以后有人在 CI 上加依赖却忘了 `uv lock` | 正是 `--locked` 要拦的：CI 会红，并给出 `uv lock` 的提示 |

**验证**：
- 本地：`uv lock --check` 退出码为 0；`uv build` 成功；全量测试通过。
- CI：本 PR 的四个矩阵格子在 `uv sync --locked` 步骤都通过，日志里 uv 版本为 0.13.5。

## 文档

- AGENTS「发版流程」补上 `uv lock`。
- `ci.yml` 中 `Sync dependencies` 一步加注释，说明为什么用 `--locked`。
- HANDOFF：「下一步待办」第 1 条标为完成，新增一条日期条目，写明发版遗漏这个根因。
- CHANGELOG：不加。这是 CI 与锁文件的内部改动，用户看不到。

改动面：`uv.lock`（由用户执行 `uv lock` 生成）、`.github/workflows/ci.yml`、`AGENTS.md`、`HANDOFF.md`，加上本方案，共 5 个文件。

回滚：revert 即可。

## 实施记录

- 用户本机执行 `uv lock`（uv 0.13.5）。逐层核对 diff（权限设置禁止我读取 `uv.lock`，证据均为用户贴出的输出）：
  1. `uv lock --dry-run`：唯一的解析变化是 `xvt-video-translate v0.1.1 -> v0.2.0`；
  2. 把 `upload_time` 与 `upload-time` 视作相同后过滤 diff：只剩 `revision = 2 → 5`、项目版本，以及 `numpy` 与 7 个 `nvidia-*` 的 marker；
  3. 带正负号的 diff：`numpy` 是 `scipy` 两个按 Python 版本拆开的条目下的重复条件被删除；7 个 `nvidia-*` 的父包是 `cuda-toolkit`，条件由「Linux 的 aarch64 / x86_64 或 Windows AMD64」简化为「aarch64 或 x86_64」；
  4. `uv export --all-extras --no-hashes --frozen` 显示 `cuda-toolkit==13.0.3.0 ; sys_platform == 'linux'`，所以第 3 点的简化严格等价。
  结论：没有任何包的版本、hash、url 变化，依赖语义不变。方案里「最脆弱的假设」所预期的「只改项目自身版本」不完全准确：还多出了格式修订与冗余 marker 简化，但两者都不改变语义。
- `ci.yml`：uv 改为 0.13.5；`Sync dependencies` 改为 `uv sync --locked --extra dev`，并注释写明起因。本地验证：`uv lock --check` 退出码 0，`uv build` 成功，ruff 与全量测试通过。本地**没有**运行 `uv sync --locked`，因为它会卸掉 venv 里的非 dev extra。
- `/check`（quick）：无问题。CI 中所有 `uv run` 都带 `--no-sync`，`uv sync` 只出现在一处，没有绕过 `--locked` 的路径。
- 方案阶段曾推测「锁文件过期是 uv 版本带来的格式变化」，已被 dry-run 推翻：真正原因是发版遗漏。
