"""
模块定位：洋葱架构 application.ports 包入口。
核心职责：集中导出执行仓储、异步触发器、模型、对象存储和沙箱五个核心出站/运行时端口及其值对象。
设计边界：本包只定义契约，不存放任何具体适配器实现或框架胶水代码。
"""

from application.ports.execution_graph import ExecutionGraphPort
from application.ports.execution_repository import (
    CommitOutcome,
    CommitStatus,
    CommitStepCommand,
    CreateExecutionCommand,
    CreateExecutionResult,
    ExecutionRepositoryPort,
    ExecutionSnapshot,
)
from application.ports.model import (
    ModelFinishReason,
    ModelMessage,
    ModelPort,
    ModelRole,
    ModelTurnResult,
    ToolCallProposal,
    ToolDefinition,
)
from application.ports.object_store import ObjectStorePort, StoredObjectRef
from application.ports.tool_registry import (
    RegisteredToolSpec,
    ToolRegistryPort,
    ToolUnavailableError,
)
from application.ports.trigger import ExecutionTriggerPort

__all__ = [
    "CommitOutcome",
    "CommitStatus",
    "CommitStepCommand",
    "CreateExecutionCommand",
    "CreateExecutionResult",
    "ExecutionGraphPort",
    "ExecutionRepositoryPort",
    "ExecutionSnapshot",
    "ExecutionTriggerPort",
    "ModelFinishReason",
    "ModelMessage",
    "ModelPort",
    "ModelRole",
    "ModelTurnResult",
    "ObjectStorePort",
    "RegisteredToolSpec",
    "StoredObjectRef",
    "ToolCallProposal",
    "ToolDefinition",
    "ToolRegistryPort",
    "ToolUnavailableError",
]
