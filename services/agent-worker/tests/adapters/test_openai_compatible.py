"""
模块定位：models 适配器契约测试。
核心职责：验证供应商无关 ModelPort 数据与 LangChain 聊天消息之间的真实转换。
设计边界：不连接公网，使用确定性聊天模型响应检查适配行为。
"""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from application.ports.model import (
    ModelFinishReason,
    ModelMessage,
    ModelRole,
    ToolCallProposal,
    ToolDefinition,
)
from adapters.models.openai_compatible import LangChainOpenAICompatibleModel


class RecordingChatModel:
    """记录输入并返回指定结果，保留适配器真实的转换逻辑。"""

    def __init__(self, response: AIMessage):
        """初始化测试替身的响应和调用记录。"""
        self.response = response
        self.messages = None
        self.bind_kwargs = {}

    def bind(self, **kwargs):
        """记录适配器绑定的 OpenAI-compatible 工具参数供行为断言。"""
        self.bind_kwargs = kwargs
        return self

    async def ainvoke(self, messages, config=None, **kwargs):
        """返回固定 AIMessage，供适配器真实转换逻辑调用。"""
        self.messages = messages
        return self.response


@pytest.mark.anyio
async def test_maps_messages_tools_tool_calls_finish_reason_and_token_usage() -> None:
    """验证统一消息、工具定义和模型响应事实的完整映射。"""
    model = RecordingChatModel(
        AIMessage(
            content="",
            tool_calls=[
                {"name": "read", "args": {"path": "input.csv"}, "id": "call-1", "type": "tool_call"}
            ],
            response_metadata={"finish_reason": "tool_calls", "token_usage": {"completion_tokens": 7}},
        )
    )
    adapter = LangChainOpenAICompatibleModel(model)
    messages = [
        ModelMessage(role=ModelRole.SYSTEM, content="rules"),
        ModelMessage(role=ModelRole.USER, content="read file"),
        ModelMessage(
            role=ModelRole.ASSISTANT,
            tool_calls=(ToolCallProposal("call-old", "read", {"path": "x"}),),
        ),
        ModelMessage(role=ModelRole.TOOL, content="contents", tool_call_id="call-old", name="read"),
    ]

    result = await adapter.generate(
        messages,
        tools=[ToolDefinition("read", "Read file", {"type": "object"})],
        max_output_tokens=32,
    )

    assert [type(message) for message in model.messages] == [SystemMessage, HumanMessage, AIMessage, ToolMessage]
    assert model.messages[2].tool_calls[0]["name"] == "read"
    assert model.bind_kwargs["tools"][0]["function"]["name"] == "read"
    assert result.finish_reason is ModelFinishReason.TOOL_CALLS
    assert result.tool_calls == (ToolCallProposal("call-1", "read", {"path": "input.csv"}, True),)
    assert result.output_tokens == 7


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("finish_reason", "expected"),
    [
        ("stop", ModelFinishReason.STOP),
        ("length", ModelFinishReason.LENGTH),
        ("content_filter", ModelFinishReason.CONTENT_FILTER),
        ("provider_new_value", ModelFinishReason.UNKNOWN),
    ],
)
async def test_normalizes_provider_finish_reasons(finish_reason, expected) -> None:
    """验证常见及未知供应商结束原因被稳定归一化。"""
    adapter = LangChainOpenAICompatibleModel(
        RecordingChatModel(AIMessage(content="answer", response_metadata={"finish_reason": finish_reason}))
    )

    result = await adapter.generate([ModelMessage(role=ModelRole.USER, content="question")])

    assert result.content == "answer"
    assert result.finish_reason is expected
    if expected is ModelFinishReason.UNKNOWN:
        assert result.raw_finish_reason == finish_reason


@pytest.fixture

def anyio_backend() -> str:
    """固定测试运行在 asyncio 后端，避免跨后端重复执行。"""
    return "asyncio"


def test_factory_builds_configured_deepseek_or_private_compatible_client(tmp_path) -> None:
    """验证模型工厂使用配置中的模型名称和 DeepSeek 公域端点。"""
    from adapters.models.factory import create_model_adapter
    from bootstrap.config import load_config

    config_path = tmp_path / "worker.yaml"
    config_path.write_text(
        """version: 1
worker: {max_concurrent_executions: 1}
database: {dsn_env: DB_DSN}
model: {adapter: openai_compatible, provider: deepseek, name: deepseek-flash, api_key_env: KEY}
""",
        encoding="utf-8",
    )
    settings = load_config(config_path, environ={"DB_DSN": "postgres://db", "KEY": "secret"})

    adapter = create_model_adapter(settings.model)

    assert adapter._chat_model.model_name == "deepseek-flash"
    assert str(adapter._chat_model.openai_api_base).rstrip("/") == "https://api.deepseek.com"


@pytest.mark.anyio
@pytest.mark.parametrize("response", [
    AIMessage(content="", tool_calls=[{"name": "bash", "args": {"command": "exit 0"}, "id": "call"}], response_metadata={"finish_reason": "length"}),
    AIMessage(content="", invalid_tool_calls=[{"name": "bash", "args": "{", "id": "call", "error": "incomplete"}]),
])
async def test_incomplete_tool_responses_are_never_dispatchable(response):
    """截断响应与不完整 JSON 均返回错误事实，避免执行半截参数。"""
    result = await LangChainOpenAICompatibleModel(RecordingChatModel(response)).generate([])
    assert result.finish_reason is ModelFinishReason.ERROR


@pytest.mark.anyio
async def test_extracts_input_and_cached_tokens_for_generate_and_stream():
    """验证非流式与流式响应均准确提取 input_tokens 与 cached_input_tokens（兼容 DeepSeek/OpenAI 字段）。"""
    ds_msg = AIMessage(
        content="ok",
        response_metadata={
            "finish_reason": "stop",
            "token_usage": {
                "prompt_tokens": 1200,
                "completion_tokens": 35,
                "prompt_cache_hit_tokens": 960,
            },
        },
    )
    ds_res = await LangChainOpenAICompatibleModel(RecordingChatModel(ds_msg)).generate([])
    assert ds_res.input_tokens == 1200
    assert ds_res.cached_input_tokens == 960
    assert ds_res.output_tokens == 35

    class StreamUsageChatModel:
        async def astream(self, messages):
            from langchain_core.messages import AIMessageChunk

            yield AIMessageChunk(content="你")
            yield AIMessageChunk(
                content="好",
                usage_metadata={
                    "input_tokens": 800,
                    "output_tokens": 12,
                    "total_tokens": 812,
                    "input_token_details": {"cache_read": 640},
                },
                response_metadata={"finish_reason": "stop"},
            )

    stream_res = await LangChainOpenAICompatibleModel(StreamUsageChatModel()).generate_stream([])
    assert stream_res.content == "你好"
    assert stream_res.input_tokens == 800
    assert stream_res.cached_input_tokens == 640
    assert stream_res.output_tokens == 12
