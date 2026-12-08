"""
模块定位：adapters.graph 层 —— A1 最小 LangGraph 聊天图。
核心职责：把一次统一模型端口调用包装为可异步执行的图步骤。
设计边界：图只产生模型结果，不决定执行终态或写入业务账本。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from application.ports.model import ModelMessage, ModelPort, ModelTurnResult


class _ChatState(TypedDict, total=False):
    """LangGraph 内部状态，不作为跨层业务 DTO。"""
    messages: list[ModelMessage]
    result: ModelTurnResult


class ChatExecutionGraph:
    """一次推理的 LangGraph 包装。"""

    def __init__(self, model: ModelPort, *, max_output_tokens: int = 16000) -> None:
        """构造单节点图并固定本次模型调用的输出上限。"""
        async def infer(state: _ChatState) -> dict[str, ModelTurnResult]:
            """仅执行模型端口调用，不写业务账本或裁决终态。"""
            return {"result": await model.generate(state["messages"], max_output_tokens=max_output_tokens)}

        graph = StateGraph(_ChatState)
        graph.add_node("infer", infer)
        graph.add_edge(START, "infer")
        graph.add_edge("infer", END)
        self._graph = graph.compile()

    async def invoke(self, messages: Sequence[ModelMessage]) -> ModelTurnResult:
        """
        功能：异步运行最小执行图并返回单轮模型事实。
        参数：
            messages: 符合 `ExecutionGraphPort` 契约的消息序列。
        返回：
            ModelTurnResult：结构化的模型输出、结束原因与 Token 用量。
        """
        state = await self._graph.ainvoke({"messages": list(messages)})
        return state["result"]
