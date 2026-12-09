"""
模块定位：application.ports 层 —— 执行图端口契约。
核心职责：定义应用执行用例向 LangGraph 图适配器提交上下文并接收结构化执行结果的抽象边界。
设计边界：不暴露 LangGraph 状态、节点、checkpoint 或框架类型。
协作关系：由 `application/execution.py`（纯对话）与 `application/file_execution.py`（文件任务）调用，
          由 `adapters/graph/{chat_graph,file_graph}.py` 实现。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from application.ports.execution_repository import ExecutionSnapshot
from application.ports.model import ModelMessage, ModelTurnResult
from application.verification import FileTaskPlan


class ExecutionGraphPort(Protocol):
    """可替换的异步模型执行图契约（纯对话单轮推理）。"""

    async def invoke(self, messages: Sequence[ModelMessage]) -> ModelTurnResult:
        """执行模型图步骤并返回单轮结构化结果。"""
        ...


@dataclass(frozen=True)
class FileGraphResult:
    """
    功能：文件执行图返回的运行事实汇总。
    作用：同时承载消耗步数、可选的文本答复与可选的待交付文件字节，供应用层核验并提交终态。
    """

    used_model_steps: int
    candidate: bytes | None = None
    failure: str | None = None
    final_answer: str | None = None
    candidate_filename: str | None = None
    candidate_content_type: str | None = None


class FileExecutionGraphPort(Protocol):
    """约束文件图的输入与输出，隔离图框架与沙箱实现细节。"""

    async def invoke(
        self,
        execution: ExecutionSnapshot,
        inputs: Sequence[tuple[str, bytes]],
        plan: FileTaskPlan,
        record_dispatch: Callable[[int], Awaitable[bool]],
        begin_tool: Callable[[str, str], Awaitable[bool]],
        finish_tool: Callable[[str, int], Awaitable[None]],
        resume: tuple[list[dict], bytes] | None = None,
        save_step: Callable[[list[dict], bytes], Awaitable[bool]] | None = None,
        persist_checkpoint: Callable[[dict], Awaitable[None]] | None = None,
    ) -> FileGraphResult:
        """
        功能：在隔离沙箱内推进通用工具循环，并返回模型答复或固定候选文件字节。
        参数：
            execution: 当前执行快照。
            inputs: `(安全文件名, 原始字节)` 有序序列。
            plan: 由 `verification.prepare_file_task` 确定的执行与核验计划。
        返回：
            FileGraphResult：包含消耗步数、最终答复与可选候选产物字节的结果对象。
        """
        ...
