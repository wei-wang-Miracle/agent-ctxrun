"""
模块定位：洋葱架构 application.ports 层 —— 已注册 HTTP Tool 运行时规格拉取端口。
核心职责：定义 Worker 从注册中心按调用方身份拉取 Tool 完整运行规格（含鉴权凭据与契约）的抽象契约。
设计边界：仅暴露内存值对象与端口协议，不涉及 HTTP 传输细节；`auth_headers`/`auth_query` 仅限内存执行期使用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol


class ToolUnavailableError(RuntimeError):
    """Tool 不存在、已停用或调用方已失去访问权限时抛出。"""

    def __init__(
        self,
        message: str,
        *,
        tool_id: str,
        is_revoked_or_offline: bool = False,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.tool_id = tool_id
        self.is_revoked_or_offline = is_revoked_or_offline
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class RegisteredToolSpec:
    """从注册中心获取的已注册 HTTP Tool 完整运行时规格（凭据仅留存内存）。"""

    tool_id: str
    name: str
    display_name: str
    description: str
    status: Literal["active", "disabled"]
    http_method: str
    url_template: str
    input_schema: dict[str, Any] = field(default_factory=dict)
    param_bindings: dict[str, dict[str, Any]] = field(default_factory=dict)
    static_headers: dict[str, str] = field(default_factory=dict)
    auth_headers: dict[str, str] = field(default_factory=dict)
    auth_query: dict[str, str] = field(default_factory=dict)
    side_effect: Literal["read", "write"] = "read"
    idempotent: bool = True
    require_confirmation: bool = False
    timeout_seconds: float = 10.0
    max_response_bytes: int = 65536


class ToolRegistryPort(Protocol):
    """已注册 HTTP Tool 运行时规格加载端口。"""

    async def load_runtime_tool(
        self,
        *,
        user_id: str,
        tool_id: str,
    ) -> RegisteredToolSpec:
        """按调用方身份实时拉取并核验单个 Tool 的运行时规格。"""
        ...

    async def list_runtime_tools(
        self,
        *,
        user_id: str,
        tool_ids: list[str],
    ) -> dict[str, RegisteredToolSpec]:
        """批量按调用方身份实时拉取多个 Tool 的运行时规格（按 tool_id 映射）。"""
        ...
