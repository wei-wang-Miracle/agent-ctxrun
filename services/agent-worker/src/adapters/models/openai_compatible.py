"""
模块定位：adapters.models 层 —— OpenAI-compatible LangChain 模型适配。
核心职责：转换统一消息、工具 schema 与模型响应事实，供 DeepSeek 和兼容部署复用。
设计边界：不选择业务模型、不授予工具权限，也不把供应商 SDK 类型返回应用层。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage, SystemMessage, ToolMessage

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
        input_tokens, cached_input_tokens = _input_tokens(response)
        return ModelTurnResult(
            content=_text_content(response.content),
            finish_reason=finish_reason,
            tool_calls=tool_calls,
            output_tokens=_output_tokens(response),
            raw_finish_reason=str(raw_finish_reason) if raw_finish_reason is not None else None,
            reasoning=_reasoning_content(response),
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
        )

    async def generate_stream(
        self,
        messages: Sequence[ModelMessage],
        tools: Sequence[ToolDefinition] = (),
        max_output_tokens: int | None = None,
        *,
        on_text_delta: Callable[[str], None] | None = None,
        on_reasoning_delta: Callable[[str], None] | None = None,
    ) -> ModelTurnResult:
        """
        功能：以流式方式执行一轮模型推理，边接收供应商分片边回调增量文本与思考内容。
        作用：让前端实时呈现打字机正文与思考进度，同时在流结束时返回与 `generate()` 完全同构的权威 `ModelTurnResult`。
        """
        provider_messages = [_to_langchain_message(message) for message in messages]
        call_options: dict[str, Any] = {}
        if tools:
            call_options["tools"] = [_to_openai_tool(tool) for tool in tools]
        if max_output_tokens is not None:
            call_options["max_tokens"] = max_output_tokens

        runnable = self._chat_model.bind(**call_options) if call_options else self._chat_model
        astream = getattr(runnable, "astream", None)
        if astream is None:
            result = await self.generate(messages, tools, max_output_tokens)
            if on_reasoning_delta is not None and result.reasoning:
                on_reasoning_delta(result.reasoning)
            if on_text_delta is not None and result.content and not result.tool_calls:
                on_text_delta(result.content)
            return result

        aggregated: AIMessageChunk | AIMessage | None = None
        reasoning_parts: list[str] = []
        seen_tool_chunk = False
        try:
            async for chunk in astream(provider_messages):
                if not isinstance(chunk, (AIMessageChunk, AIMessage)):
                    continue
                chunk_reasoning = _reasoning_content(chunk)
                if chunk_reasoning:
                    reasoning_parts.append(chunk_reasoning)
                    if on_reasoning_delta is not None:
                        on_reasoning_delta(chunk_reasoning)
                if getattr(chunk, "tool_call_chunks", None) or getattr(chunk, "tool_calls", None):
                    seen_tool_chunk = True
                chunk_text = _text_content(chunk.content)
                if chunk_text and not seen_tool_chunk and on_text_delta is not None:
                    on_text_delta(chunk_text)
                if aggregated is None:
                    aggregated = chunk
                elif isinstance(aggregated, AIMessageChunk) and isinstance(chunk, AIMessageChunk):
                    aggregated = aggregated + chunk
                else:
                    aggregated = chunk
        except Exception:
            # 部分兼容网关或本地 Mock 仅返回非流式 JSON；若尚未收到任何有效流分片则透明回退整包调用。
            if aggregated is not None:
                raise
            result = await self.generate(messages, tools, max_output_tokens)
            if on_reasoning_delta is not None and result.reasoning:
                on_reasoning_delta(result.reasoning)
            if on_text_delta is not None and result.content and not result.tool_calls:
                on_text_delta(result.content)
            return result

        if aggregated is None:
            result = await self.generate(messages, tools, max_output_tokens)
            if on_reasoning_delta is not None and result.reasoning:
                on_reasoning_delta(result.reasoning)
            if on_text_delta is not None and result.content and not result.tool_calls:
                on_text_delta(result.content)
            return result

        raw_finish_reason = aggregated.response_metadata.get("finish_reason")
        finish_reason = _finish_reason(raw_finish_reason, aggregated)
        tool_calls = tuple(
            ToolCallProposal(
                call_id=str(call.get("id") or ""),
                tool_name=str(call["name"]),
                arguments=call.get("args") if isinstance(call.get("args"), Mapping) else {},
            )
            for call in aggregated.tool_calls
        )
        input_tokens, cached_input_tokens = _input_tokens(aggregated)
        return ModelTurnResult(
            content=_text_content(aggregated.content),
            finish_reason=finish_reason,
            tool_calls=tool_calls,
            output_tokens=_output_tokens(aggregated),
            raw_finish_reason=str(raw_finish_reason) if raw_finish_reason is not None else None,
            reasoning="".join(reasoning_parts) or _reasoning_content(aggregated),
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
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


def _input_tokens(response: AIMessage | AIMessageChunk) -> tuple[int | None, int | None]:
    """
    功能：读取上游响应携带的真实输入 Token 数与前缀缓存命中 Token 数。
    作用：供预算模块对齐真实模型上下文开销（含工具 Schema）并量化观测 Prompt Cache 命中率；
          若兼容网关未回传 usage，则返回 None 交由上层平滑退回无依赖估算。
    """
    input_tokens: int | None = None
    cached_tokens: int | None = None

    usage = getattr(response, "usage_metadata", None)
    if isinstance(usage, Mapping):
        raw_in = usage.get("input_tokens")
        if isinstance(raw_in, int) and not isinstance(raw_in, bool):
            input_tokens = raw_in
        details = usage.get("input_token_details")
        if isinstance(details, Mapping):
            raw_cached = details.get("cache_read")
            if isinstance(raw_cached, int) and not isinstance(raw_cached, bool):
                cached_tokens = raw_cached

    meta = getattr(response, "response_metadata", None)
    if isinstance(meta, Mapping):
        raw_usage = meta.get("token_usage") or meta.get("usage")
        if isinstance(raw_usage, Mapping):
            if input_tokens is None:
                raw_prompt = raw_usage.get("prompt_tokens")
                if isinstance(raw_prompt, int) and not isinstance(raw_prompt, bool):
                    input_tokens = raw_prompt
            if cached_tokens is None:
                # 兼容 DeepSeek (`prompt_cache_hit_tokens`) 与 OpenAI (`prompt_tokens_details.cached_tokens`)
                raw_ds_cached = raw_usage.get("prompt_cache_hit_tokens")
                if isinstance(raw_ds_cached, int) and not isinstance(raw_ds_cached, bool):
                    cached_tokens = raw_ds_cached
                else:
                    prompt_details = raw_usage.get("prompt_tokens_details")
                    if isinstance(prompt_details, Mapping):
                        raw_oai_cached = prompt_details.get("cached_tokens")
                        if isinstance(raw_oai_cached, int) and not isinstance(raw_oai_cached, bool):
                            cached_tokens = raw_oai_cached

    return input_tokens, cached_tokens


def _text_content(content: str | list[Any]) -> str:
    """从文本或内容块提取可交付文本，不伪造非文本内容。"""
    if isinstance(content, str):
        return content
    return "".join(
        block["text"]
        for block in content
        if isinstance(block, Mapping) and isinstance(block.get("text"), str) and block.get("type") != "thinking"
    )


def _reasoning_content(message: AIMessage | AIMessageChunk) -> str:
    """兼容 DeepSeek/OpenAI 兼容思考模型，从响应附加字段或 thinking 块提取推理过程。"""
    kwargs = getattr(message, "additional_kwargs", None)
    if isinstance(kwargs, Mapping):
        for key in ("reasoning_content", "reasoning"):
            value = kwargs.get(key)
            if isinstance(value, str) and value:
                return value
    if isinstance(message.content, list):
        parts = [
            str(block.get("thinking") or block.get("text") or "")
            for block in message.content
            if isinstance(block, Mapping) and block.get("type") == "thinking"
        ]
        return "".join(parts)
    return ""
