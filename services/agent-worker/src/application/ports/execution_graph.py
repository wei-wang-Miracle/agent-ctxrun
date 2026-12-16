"""
模块定位：application.ports 层 —— 统一执行图端口契约。
核心职责：定义应用执行用例向唯一统一执行图适配器提交上下文并接收结构化执行结果的抽象边界。
设计边界：不暴露 LangGraph 状态、节点、checkpoint 或框架类型。
协作关系：由 `application/agent_execution.py` 调用，由 `adapters/graph/unified_graph.py` 实现。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from application.ports.execution_repository import ExecutionSnapshot
from application.ports.external_tools import ExternalToolsPort
from application.ports.skill_registry import LoadedSkillPackage
from application.verification import FileTaskPlan
from core.capabilities import ExternalToolPermission
from core.events import ExecutionEventInput


@dataclass(frozen=True)
class ExecutionGraphResult:
    """
    功能：统一执行图返回的运行事实汇总。
    作用：同时承载消耗步数、可选的文本答复、可选候选交付字节与暂停/续跑标记，供应用层独立核验并提交终态。
    """

    used_model_steps: int
    candidate: bytes | None = None
    failure: str | None = None
    final_answer: str | None = None
    candidate_filename: str | None = None
    candidate_content_type: str | None = None
    paused_reason: str | None = None
    can_continue_via_dependencies: bool = False
    handover_requested: bool = False
    handover_messages: tuple[dict, ...] = ()
    handover_archive: bytes | None = None
    workspace_archive: bytes | None = None
    workspace_overflow: bool = False
    stage_artifacts: tuple[dict, ...] = ()
    delivered_artifacts: tuple[dict, ...] = ()
    pending_confirmation: dict[str, Any] | None = None
    handover_compaction_state: dict[str, Any] | None = None


class ExecutionGraphPort(Protocol):
    """约束统一模型与工具执行循环的输入和输出，隔离图框架与沙箱实现细节。"""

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
        skill_packages: Sequence[LoadedSkillPackage] = (),
        external_tools: ExternalToolsPort | None = None,
        authorize_external_tool: Callable[[ExternalToolPermission], Awaitable[bool]] | None = None,
        persist_artifacts: bool = True,
        check_interrupt: Callable[[], Awaitable[str | None]] | None = None,
        on_keep_running_snapshot: Callable[[tuple[dict, ...], bytes | None, tuple[dict, ...], bool], Awaitable[None]] | None = None,
        emit_event: Callable[[ExecutionEventInput], Awaitable[None]] | None = None,
        emit_stream_delta: Callable[[str, int, str], None] | None = None,
        resume_compaction_state: dict[str, Any] | None = None,
    ) -> ExecutionGraphResult:
        """
        功能：推进统一模型与工具循环（支持纯对话直出、外置工具、Skill 及按需沙箱），返回最终结果对象。
        参数：
            execution: 当前执行快照。
            inputs: `(安全文件名, 原始字节)` 有序序列。
            plan: 由 `verification.prepare_file_task` 确定的执行与核验计划。
        返回：
            ExecutionGraphResult：包含消耗步数、最终答复与可选候选产物字节的结果对象。
        """
        ...
