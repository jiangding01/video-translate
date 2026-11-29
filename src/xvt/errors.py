from __future__ import annotations

from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0  # 命令成功完成
    USER_ERROR = 2  # 用户输入或配置错误，需要用户修正后重试
    DEPENDENCY_ERROR = 3  # 外部依赖或子进程故障（doctor 未通过、翻译提供方故障等）
    WORKFLOW_ERROR = 4  # 内部工作流不变量被破坏，属于程序侧问题
    VERIFY_FAILED = 5  # verify 校验未通过，artifact checksum 不一致
    PARTIAL_FAILURE = 6  # 批处理整体完成但存在失败条目
    LOCKED = 7  # 目标 Job 或 batch 已被另一进程占用（由 locking.py 的 flock 独占锁抛出）
    # 命令按设计停在 awaiting_input。**只有显式 --fail-on-waiting 才会返回**，
    # 且不代表失败：不发 cli_failed，Job 状态与事件流与不加旗标时完全一致。
    # 选 10 是为了避开 bash 保留区（126/127/128+n）与已用的 0/2-7，8/9 留白给失败类。
    AWAITING_INPUT = 10
    INTERRUPTED = 130  # 被用户中断（SIGINT / Ctrl-C）
    TERMINATED = 143  # 被 SIGTERM 终止（128 + 15），中断状态已持久化


class XvtError(Exception):
    """XVT 领域异常基类，携带退出码与结构化分类。

    子类通过覆盖类属性表达对外分类；顶层异常映射优先识别本层次，
    据此决定进程退出码和 `cli_failed` 事件的 category 字段。
    """

    exit_code: ExitCode = ExitCode.WORKFLOW_ERROR
    category: str = "workflow"


class UserInputError(XvtError):
    """用户输入或配置错误，例如缺失的翻译提供方配置。"""

    exit_code = ExitCode.USER_ERROR
    category = "invalid_input"


class DependencyError(XvtError):
    """外部依赖或子进程故障，例如翻译提供方返回不兼容响应。"""

    exit_code = ExitCode.DEPENDENCY_ERROR
    category = "dependency_or_process"


class InternalError(XvtError):
    """内部工作流不变量被破坏，属于程序侧数据完整性问题。"""

    exit_code = ExitCode.WORKFLOW_ERROR
    category = "workflow"


class JobLockedError(XvtError):
    """目标 Job 或 batch 正被另一个 XVT 进程独占执行。"""

    exit_code = ExitCode.LOCKED
    category = "locked"


# E16「有音频格式却下到无声视频」的固定标记。``SourceAudioMissingError`` 的文案以它开头，
# 经 ``set_stage`` 写进 ``job.json`` 的 ``record.error``；``status`` 与 ``continue`` 只能靠它
# 识别这次失败（``error_category`` 只进事件、不进 ``job.json``）。纯 ASCII 字面量，
# ``redact_text`` 不会改动它。
SOURCE_AUDIO_MISSING_MARKER = "[source-audio-missing]"


class SourceAudioMissingError(DependencyError):
    """直接下载得到的视频没有音轨，而预检的格式清单里明明有音频格式（E16）。

    同一份格式清单、同一版 yt-dlp 下结果是确定的，重试不会变好：出口是手动下载带音轨的
    视频后，用本地文件新建 ``run``。
    """

    category = "source_audio_missing"
