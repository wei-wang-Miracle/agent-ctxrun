"""
模块定位：adapters.models 层 —— OpenAI-compatible LangChain 模型适配。
核心职责：转换统一消息、工具 schema 与模型响应事实，供 DeepSeek 和兼容部署复用。
设计边界：不选择业务模型、不授予工具权限，也不把供应商 SDK 类型返回应用层。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage

from application.ports.model import (
    ModelFinishReason,
    ModelMessage,
    ModelPort,
    ModelRole,
    ModelTurnResult,
    ToolCallProposal,
    ToolDefinition,
)


class LangChainOpenAICompatibleModel(ModelPort):
    """将 `ModelPort` 调用转换为 LangChain 聊天模型调用。"""

    def __init__(self, chat_model: Any) -> None:
        """接收已由启动工厂配置完成的 LangChain 聊天模型。"""
        self._chat_model = chat_model

    async def generate(
        self,
        messages: Sequence[ModelMessage],
        tools: Sequence[ToolDefinition] = (),
        max_output_tokens: int | None = None,
    ) -> ModelTurnResult:
        """调用 LangChain 并映射供应商响应为稳定的模型端口值对象。"""
        provider_messages = [_to_langchain_message(message) for message in messages]
        call_options: dict[str, Any] = {}
        if tools:
            call_options["tools"] = [_to_openai_tool(tool) for tool in tools]
        if max_output_tokens is not None:
            call_options["max_tokens"] = max_output_tokens

        runnable = self._chat_model.bind(**call_options) if call_options else self._chat_model
        response = await runnable.ainvoke(provider_messages)
        if not isinstance(response, AIMessage):
            raise TypeError("聊天模型必须返回 AIMessage")

        raw_finish_reason = response.response_metadata.get("finish_reason")
        finish_reason = _finish_reason(raw_finish_reason, response)
        tool_calls = tuple(
            ToolCallProposal(
                call_id=str(call.get("id") or ""),
                tool_name=str(call["name"]),
                arguments=call.get("args") if isinstance(call.get("args"), Mapping) else {},
            )
            for call in response.tool_calls
        )
        return ModelTurnResult(
            content=_text_content(response.content),
            finish_reason=finish_reason,
            tool_calls=tool_calls,
            output_tokens=_output_tokens(response),
            raw_finish_reason=str(raw_finish_reason) if raw_finish_reason is not None else None,
        )

    async def close(self) -> None:
        """释放 LangChain 客户端持有的异步 HTTP 连接池。"""
        client = getattr(self._chat_model, "root_async_client", None)
        if client is not None:
            await client.close()


def _to_langchain_message(message: ModelMessage) -> BaseMessage:
    """按统一角色映射 LangChain 消息并校验工具回执关联标识。"""
    if message.role is ModelRole.SYSTEM:
        return SystemMessage(content=message.content)
    if message.role is ModelRole.USER:
        return HumanMessage(content=message.content)
    if message.role is ModelRole.TOOL:
        if message.tool_call_id is None:
            raise ValueError("工具回执必须提供 tool_call_id")
        return ToolMessage(content=message.content, tool_call_id=message.tool_call_id, name=message.name)
    if message.role is ModelRole.ASSISTANT:
        return AIMessage(
            content=message.content,
            tool_calls=[
                {
                    "id": proposal.call_id,
                    "name": proposal.tool_name,
                    "args": dict(proposal.arguments),
                    "type": "tool_call",
                }
                for proposal in message.tool_calls
            ],
        )
    raise ValueError(f"不支持的消息角色：{message.role}")


def _to_openai_tool(tool: ToolDefinition) -> dict[str, Any]:
    """把统一工具定义转换为 OpenAI function tool schema。"""
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": dict(tool.parameters_schema),
        },
    }


def _finish_reason(raw: Any, response: AIMessage) -> ModelFinishReason:
    """归一化供应商结束原因，未知枚举留待调用方安全处理。"""
    if response.invalid_tool_calls or raw == "length" and response.tool_calls:
        return ModelFinishReason.ERROR
    if response.tool_calls or raw == "tool_calls":
        return ModelFinishReason.TOOL_CALLS
    return {
        "stop": ModelFinishReason.STOP,
        "length": ModelFinishReason.LENGTH,
        "content_filter": ModelFinishReason.CONTENT_FILTER,
        "error": ModelFinishReason.ERROR,
    }.get(raw, ModelFinishReason.UNKNOWN)


def _output_tokens(response: AIMessage) -> int:
    """读取 LangChain 统一 usage 或 OpenAI 原始 usage 中的输出 Token 数。"""
    usage = response.usage_metadata
    if usage and isinstance(usage.get("output_tokens"), int):
        return usage["output_tokens"]
    token_usage = response.response_metadata.get("token_usage", {})
    if isinstance(token_usage, Mapping) and isinstance(token_usage.get("completion_tokens"), int):
        return token_usage["completion_tokens"]
    return 0


def _text_content(content: str | list[Any]) -> str:
    """从文本或内容块提取可交付文本，不伪造非文本内容。"""
    if isinstance(content, str):
        return content
    return "".join(
        block["text"]
        for block in content
        if isinstance(block, Mapping) and isinstance(block.get("text"), str)
    )
