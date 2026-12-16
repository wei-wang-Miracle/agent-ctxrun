"""
模块定位：洋葱架构 application.ports 层 —— C2 外部工具（搜索/读网页/下载/API）抽象端口。
核心职责：定义带操作幂等标识 `operation_id` 与错误契约分类的外部工具调用及超时查证接口。
设计边界：不包含具体 HTTP SDK 逻辑或重试策略实现，权限判定由内核/应用层在派发前完成。
协作关系：由 `adapters/tools/` 实现（或测试注入），被执行编排层在通过权限卡口后调用。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from core.capabilities import ExternalErrorKind, ExternalToolPermission


@dataclass(frozen=True, slots=True)
class ExternalToolRequest:
    """
    功能：封装单次已过权限卡口的外部工具派发请求。
    作用：携带固定 `operation_id`，确保远端写入在超时后可先查证或安全幂等重放。
    """

    tool_name: str
    permission: ExternalToolPermission
    arguments: dict[str, Any]
    operation_id: str


@dataclass(frozen=True, slots=True)
class ExternalToolResult:
    """
    功能：封装外部工具调用的结构化返回与契约错误分类。
    作用：明确区分空结果、参数错、安全临时故障、权限失败与远端写入结果未知。
    """

    ok: bool
    payload: str
    error_kind: ExternalErrorKind | None = None
    idempotent: bool = False
    remote_status: str | None = None
    file_bytes: bytes | None = None
    filename: str | None = None
    content_type: str | None = None
    # 未包裹安全围栏的纯净外部返回原文，供执行图按结构外置或瘦身，避免安全标签污染落盘文件。
    raw_payload: str | None = None


class ExternalToolsPort(Protocol):
    """受权限门禁保护的外部能力执行端口。"""

    async def invoke(self, request: ExternalToolRequest) -> ExternalToolResult:
        """执行一次外部工具调用并返回结构化结果（不含任何敏感凭据）。"""
        ...

    async def query_operation_status(
        self,
        *,
        operation_id: str,
        tool_name: str,
    ) -> ExternalToolResult:
        """当远端写入超时未收到回执时，携带原 `operation_id` 向远端查证实际执行状态。"""
        ...
