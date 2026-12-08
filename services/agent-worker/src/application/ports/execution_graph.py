"""
模块定位：application.ports 层 —— 执行图端口。
核心职责：定义应用执行用例向执行图提交消息并接收模型轮结果的边界。
设计边界：不暴露 LangGraph 状态、节点、checkpoint 或框架类型。
"""

from __future__ import annotations

from typing import Protocol, Sequence

from application.ports.model import ModelMessage, ModelTurnResult


class ExecutionGraphPort(Protocol):
    """可替换的异步模型执行图契约。"""

    async def invoke(self, messages: Sequence[ModelMessage]) -> ModelTurnResult:
        """执行模型图步骤并返回单轮结构化结果。"""
        ...
