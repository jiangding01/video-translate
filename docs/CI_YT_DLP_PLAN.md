# CI 安装固定版本的 yt-dlp 方案

E12 第二期（#169）新增了离线格式选择测试 `tests/test_format_selection_offline.py`：用真实的 `yt-dlp --load-info-json` 验证 XVT 下发的 `-f` / `-S`，其中包括「YouTube 多音轨视频只下到 360p」（E15）的回归守卫。但 CI 没有安装 yt-dlp，这组测试在 CI 上恒为跳过。**这个回归守卫目前只在本地生效**，CI 全绿并不代表它被验证过。本方案让它在 CI 上真正运行起来。

## 方案

### 1. 在 CI 安装固定版本的 yt-dlp

在 `.github/workflows/ci.yml` 的 `Install uv` 之后、`Sync dependencies` 之前加一步：

```yaml
- name: Install yt-dlp (offline format-selection tests)
  run: |
    uv tool install "yt-dlp==2026.11.23"
    uv tool dir --bin >> "$GITHUB_PATH"
```

- **固定版本，与本机一致**（`yt-dlp --version` 为 `2026.11.23`）。测试断言的是 yt-dlp 的格式排序语义，版本漂移可能让 CI 红得与 XVT 无关；升级节奏同 uv：本机升级了就一起升。
- **用 `uv tool install`，不进 `pyproject.toml` / `uv.lock`**。yt-dlp 是 XVT 在运行时调用的外部 CLI，不是 Python 依赖，`download.py` 只通过 `process.run_command` 以命令行调用它。装成项目依赖会让它出现在 `uv sync` 的环境里，并把运行时依赖面扩大到所有安装 XVT 的用户，这与它的定位不符。
- **`uv tool dir --bin >> "$GITHUB_PATH"`** 把 uv 的工具目录显式加进后续步骤的 PATH，不依赖 runner 镜像碰巧把 `~/.local/bin` 放进了 PATH。
- 两个平台、两个 Python 版本都装。`uv tool install` 用的是 uv 自己管理的 Python，与矩阵里的 Python 版本无关。

### 2. CI 上缺了 yt-dlp 就失败，不能静默跳过

这一步照抄现有的 `Verify ffmpeg provides the ass filter` 与 `verify_layout_measurement.py`：**断言真实能力，不靠代理指标**。少了这一步，哪天安装悄悄失败，测试会退回跳过，CI 照样全绿，回到本方案要修的状态。

- 离线测试的 `setUp` 改为：没有 yt-dlp 时，如果设置了环境变量 `XVT_REQUIRE_YT_DLP=1` 就 `self.fail(...)`，否则照旧 `skipTest`。本地开发者没装 yt-dlp 时，行为与现在相同。
- CI 的 `Test (pytest)` 步骤设置 `env: XVT_REQUIRE_YT_DLP: "1"`。
- 另加一步紧跟在安装之后：`yt-dlp --version`，确认命令能找到、能运行，失败就直接红，报错位置比 pytest 里更早、更清楚。

### 不改的东西

- `pyproject.toml`、`uv.lock`：不动。
- 其他测试：doctor 相关的测试都对 `shutil.which` 打了桩（`tests/test_doctor.py:46` 等），不受 CI 上多一个 yt-dlp 的影响。本机一直装着 yt-dlp，全量测试是绿的，所以 CI 装上之后的环境就是本机已验证过的那套。
- 不联网：离线测试只用 `--load-info-json` 加 `--skip-download`。`uv tool install` 从 PyPI 下载这一步本来就需要网络，与 `uv sync` 相同。

## 对抗审查（方案阶段自审）

改动只涉及 CI 配置与一处测试的跳过条件，我在方案阶段做了逐项自审：

| 攻击点 | 结论 |
| --- | --- |
| **最脆弱的假设**：`uv tool dir --bin` 在 uv 0.12.1 下可用，并且输出的路径加进 `GITHUB_PATH` 之后，后续步骤能找到 `yt-dlp` | 这个子命令是 uv 早已提供的稳定接口。但**本地无法模拟 GitHub runner**，只有真实 CI 能证实。所以第 2 节的「缺了就失败」是必需的：假设一旦不成立，CI 会**红**，而不是静默跳过 |
| 版本固定会不会过时、导致 YouTube 真实下载失败 | 不会。CI 上的 yt-dlp 只用于离线格式选择测试，不参与真实下载；用户机器上的 yt-dlp 版本由用户自己管理（`xvt doctor` 会检查） |
| 环境变量开关会不会让本地开发者的测试变红 | 不会。默认不设，行为与现在一致；只有 CI 显式设置 |
| macOS runner 上 brew 已经装了别的 yt-dlp，会不会冲突 | `GITHUB_PATH` 追加的目录排在 PATH **前面**，uv 装的固定版本优先。第 1 节紧跟的 `yt-dlp --version` 会把实际用到的版本打进日志，可以核对 |
| CI 耗时 | `uv tool install` 约数秒，离线测试约 9 秒，每个矩阵格子增加约 15 秒，可以接受 |

**验证方式**：本地能验证的只有测试侧，两种情形——设置 `XVT_REQUIRE_YT_DLP=1` 并临时让 PATH 里找不到 yt-dlp 时，测试失败而不是跳过；不设置时照旧跳过。CI 侧**只能由这个 PR 的真实 CI 运行来证实**，验收标准是：CI 日志里离线格式选择测试显示为 PASSED，而不是 SKIPPED（`pytest -rs` 的跳过摘要里不再出现它）。

## 文档

- AGENTS「验证命令」：「CI 上跳过、本地必跑」改为「CI 安装固定版本的 yt-dlp 并强制运行；本地没有 yt-dlp 时跳过」。
- 离线测试的模块 docstring 同步修改。
- HANDOFF：「下一步待办」第 1 条标为完成；新增一条日期条目。
- CHANGELOG：不加。这是 CI 改动，用户不可见。

改动面：`.github/workflows/ci.yml`、`tests/test_format_selection_offline.py`，加两份文档，共 4 个文件。

回滚：revert 即可，不涉及代码与数据。

## 实施记录

- 实现与方案一致：`Install yt-dlp` 与 `Verify yt-dlp is on PATH` 两步排在 `Install uv` 之后、`Sync dependencies` 之前（yaml 解析核对）；`Test (pytest)` 设 `XVT_REQUIRE_YT_DLP=1`。
- 本地验证：PATH 中去掉 yt-dlp 且设该变量时 3 个用例失败（`AssertionError`），不设时 3 个用例跳过；正常情况 3 passed、16 subtests passed。
- `/check`（quick）：无问题。本机 yt-dlp 2026.11.23 的 METADATA 为 `Requires-Python: >=3.11`，满足 CI 矩阵 3.11 / 3.13。CI 固定的 uv 0.12.1 是否提供 `uv tool dir --bin` 为读码推断，由真实 CI 证实；不成立时 `Verify yt-dlp is on PATH` 与强制开关都会让 CI 变红，不会静默。
- 顺带发现的既有漂移：CI 的 uv（0.12.1）落后于本机（0.13.5），已登记为 HANDOFF 待办。
