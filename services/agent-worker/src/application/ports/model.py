"""
模块定位：洋葱架构 application.ports 层 —— 模型推理端口契约。
核心职责：定义应用层与底层大模型适配器之间统一的消息结构、工具定义与结构化结束事实。
设计边界：不包含任何 LangChain 消息对象或 OpenAI HTTP 客户端细节，所有供应商差异均在 `adapters/models/` 转换。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol


class ModelRole(StrEnum):
    """
    功能：定义送入模型上下文的标准消息角色枚举。
    作用：屏蔽不同模型供应商在角色命名上的细微差异。
    """

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class ModelFinishReason(StrEnum):
    """
    功能：定义模型单轮输出结束原因的结构化枚举。
    作用：把流结束标记转换为应用层可裁决的明确事实（例如区分正常结束、工具调用与长度截断）。
    """

    STOP = "stop"
    TOOL_CALLS = "tool_calls"
    LENGTH = "length"
    CONTENT_FILTER = "content_filter"
    ERROR = "error"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """
    功能：描述本轮允许模型参考调用的工具元数据与 JSON Schema。
    作用：由应用层按本次有效授权装配后传给模型端口，避免未授权工具暴露给模型。
    """

    name: str
    description: str
    parameters_schema: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ToolCallProposal:
    """
    功能：表示模型在本轮输出中提议的一次工具调用。
    作用：显式携带 `is_complete` 标记，落实施工规则中的“半截工具参数零派发”。
    """

    call_id: str
    tool_name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    is_complete: bool = True


@dataclass(frozen=True, slots=True)
class ModelMessage:
    """
    功能：表示与供应商无关的单条对话上下文消息。
    作用：在模型端口边界统一传递系统指令、用户输入、助手回复和工具回执。
    """

    role: ModelRole
    content: str = ""
    tool_calls: tuple[ToolCallProposal, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None


@dataclass(frozen=True, slots=True)
class ModelTurnResult:
    """
    功能：表示单次模型调用返回的标准化结果。
    作用：同时保留可见正文、工具调用提议、结构化结束原因与输入/输出/缓存命中 Token 消耗，供预算、真实基线校准和内核裁决使用。
    """

    content: str
    finish_reason: ModelFinishReason
    tool_calls: tuple[ToolCallProposal, ...] = ()
    output_tokens: int = 0
    raw_finish_reason: str | None = None
    reasoning: str = ""
    input_tokens: int | None = None
    cached_input_tokens: int | None = None


class ModelPort(Protocol):
    """
    功能：定义大语言模型推理的抽象端口。
    作用：让应用层编排和测试替身可以用统一协议驱动推理，而不耦合具体 SDK 或模型供应商。
    """

    async def generate(
        self,
        messages: Sequence[ModelMessage],
        tools: Sequence[ToolDefinition] = (),
        max_output_tokens: int | None = None,
    ) -> ModelTurnResult:
        """
        功能：基于给定上下文与已授权工具列表执行一轮模型推理。
        参数：
            messages: 按时间顺序排列的上下文消息序列。
            tools: 本轮允许模型看到的工具定义列表，默认为空。
            max_output_tokens: 可选的单轮最大输出 Token 限制。
        返回：
            ModelTurnResult：包含正文、工具提议与结构化结束原因的结果对象。
        """
        ...
