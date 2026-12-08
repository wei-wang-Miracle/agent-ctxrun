"""
模块定位：洋葱架构 application.ports 层 —— 受隔离沙箱端口契约。
核心职责：定义沙箱启动前的隔离边界自检契约，以及受限内置能力 `read`、`write`、`bash` 与销毁接口。
设计边界：不包含具体容器引擎（Docker/Podman/Namespace）命令拼接，隔离必须由底层适配器通过 OS 硬边界落实。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class SandboxIsolationStatus:
    """
    功能：表示沙箱运行前四项强制隔离边界的自检结果。
    作用：落地设计契约——四条红线（用户输入只读、工作区隔离、容器断网、凭据不入容器）
          缺一不可，少任何一条都必须拒绝派发执行。
    """

    is_user_input_readonly: bool
    is_workspace_isolated: bool
    is_network_disabled: bool
    are_credentials_excluded: bool
    detail: str = ""

    @property
    def is_fully_isolated(self) -> bool:
        """
        功能：判断四项隔离边界是否全部生效。
        返回：
            bool：仅当四项全部为 True 时返回 True。
        """
        return (
            self.is_user_input_readonly
            and self.is_workspace_isolated
            and self.is_network_disabled
            and self.are_credentials_excluded
        )


@dataclass(frozen=True, slots=True)
class SandboxCommandResult:
    """
    功能：表示沙箱内一次 `bash` 命令执行的标准化返回。
    作用：如实向应用层和模型传递退出码、标准输出/错误以及是否超时，但绝不以 `exit_code == 0` 替代独立核验。
    """

    exit_code: int
    stdout: str
    stderr: str
    is_timed_out: bool = False


class SandboxPort(Protocol):
    """
    功能：定义受隔离任务沙箱的抽象操作端口。
    作用：让应用层能够统一执行隔离前置校验与 `read` / `write` / `bash` 内置工具动作，而不绑定容器运行时。
    """

    async def verify_isolation(self, execution_id: str, user_id: str) -> SandboxIsolationStatus:
        """
        功能：在向沙箱派发动作前，检查当前任务沙箱的四项隔离边界是否均已生效。
        参数：
            execution_id: 当前执行唯一标识。
            user_id: 当前任务归属用户标识。
        返回：
            SandboxIsolationStatus：逐项报告隔离状态，未全过时调用方必须拒绝执行。
        """
        ...

    async def read_file(self, execution_id: str, relative_path: str) -> bytes:
        """
        功能：在沙箱边界内读取输入或当前任务工作区中的文件内容（对应内置 `read` 能力）。
        参数：
            execution_id: 当前执行唯一标识。
            relative_path: 沙箱允许视图内的相对路径。
        返回：
            bytes：读取到的文件字节内容。
        """
        ...

    async def write_file(self, execution_id: str, relative_path: str, content: bytes) -> None:
        """
        功能：向当前任务可写工作区写入文件（对应内置 `write` 能力；用户原件目录须由沙箱拒绝写入）。
        参数：
            execution_id: 当前执行唯一标识。
            relative_path: 任务工作区内的目标相对路径。
            content: 待写入的文件字节内容。
        返回：无返回值；若尝试写入只读原件目录或越界路径，由适配器抛出权限异常。
        """
        ...

    async def run_bash(
        self,
        execution_id: str,
        command: str,
        timeout_seconds: int = 30,
    ) -> SandboxCommandResult:
        """
        功能：在断网、无凭据、工作区隔离的沙箱环境中执行 `bash` 命令。
        参数：
            execution_id: 当前执行唯一标识。
            command: 待执行的 Shell 命令文本。
            timeout_seconds: 命令允许运行的最长秒数，超时后应终止进程组并标记 `is_timed_out=True`。
        返回：
            SandboxCommandResult：包含退出码、标准输出/错误和超时标志的结果对象。
        """
        ...

    async def destroy(self, execution_id: str) -> None:
        """
        功能：释放并销毁指定执行关联的沙箱环境。
        参数：
            execution_id: 当前执行唯一标识。
        返回：无返回值。
        """
        ...
