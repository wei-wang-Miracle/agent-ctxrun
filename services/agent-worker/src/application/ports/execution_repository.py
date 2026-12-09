"""
模块定位：洋葱架构 application.ports 层 —— 执行仓储端口契约。
核心职责：定义应用层对业务账本的原子读写需求，包括执行创建与请求去重、按用户归属查询，
          以及基于 `epoch` 与 `intent_version` 的原子条件提交。
设计边界：只声明抽象协议与跨边界值对象，不包含任何 PostgreSQL/SQLite SQL、ORM 映射或连接池管理。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from core.execution import ExecutionOutcome, ExecutionState, RequestReceipt


class CommitStatus(StrEnum):
    """
    功能：表示业务数据库原子条件提交的四种结果。
    作用：让应用层能够明确区分提交成功、被旧代次淘汰、被新指令抢先或任务已处于终态。
    """

    COMMITTED = "committed"
    STALE_EPOCH = "stale_epoch"
    INTENT_PREEMPTED = "intent_preempted"
    ALREADY_ENDED = "already_ended"


@dataclass(frozen=True, slots=True)
class ExecutionSnapshot:
    """
    功能：表示业务账本中某次执行的当前权威事实快照。
    作用：在应用层与外部入站/执行流程之间传递统一字段，避免数据库 ORM 行对象泄漏进业务层。
    """

    execution_id: str
    user_id: str
    state: ExecutionState
    outcome: ExecutionOutcome | None
    epoch: int
    intent_version: int
    used_model_steps: int
    max_model_steps: int
    goal: str
    system_prompt: str | None = None
    final_answer: str | None = None
    failure_reason: str | None = None


@dataclass(frozen=True, slots=True)
class CreateExecutionCommand:
    """
    功能：表示发起一次新执行写入仓储的输入命令。
    作用：在同一个业务事务内完成“幂等去重查验 + 创建执行记录 + 持久化原回执”。
    """

    execution_id: str
    user_id: str
    request_id: str
    payload_digest: str
    goal: str
    max_model_steps: int
    system_prompt: str | None = None
    file_inputs: tuple[dict[str, str], ...] = ()
    file_rule: str | None = None


@dataclass(frozen=True, slots=True)
class CreateExecutionResult:
    """
    功能：表示创建执行在仓储层的受理结果。
    作用：通过 `is_replayed` 告诉控制面本次是新创建还是断线重发命中的幂等重放，
          避免重复触发后台执行。
    """

    receipt: RequestReceipt
    execution: ExecutionSnapshot
    is_replayed: bool


@dataclass(frozen=True, slots=True)
class CommitStepCommand:
    """
    功能：表示执行循环提交本轮进度或终态的原子更新命令。
    作用：要求仓储在提交前核对 `expected_epoch` 与 `expected_intent_version`，
          守住“过期执行者或过期意图不得覆盖新事实”的并发防线。
    """

    execution_id: str
    expected_epoch: int
    expected_intent_version: int
    used_model_steps: int
    next_state: ExecutionState
    outcome: ExecutionOutcome | None = None
    final_answer: str | None = None
    failure_reason: str | None = None
    artifact: dict | None = None


@dataclass(frozen=True, slots=True)
class CommitOutcome:
    """
    功能：表示原子提交后的仓储裁决与最新执行快照。
    作用：当并发冲突发生时，把 `CommitStatus` 和当前快照返回给应用层决定重试或退场。
    """

    status: CommitStatus
    execution: ExecutionSnapshot | None = None


class ExecutionRepositoryPort(Protocol):
    """
    功能：定义执行主账本与请求去重回执的抽象持久化端口。
    作用：使控制面与执行面不绑定具体数据库驱动，后续可由 PostgreSQL 或 SQLite 适配器实现同一契约。
    """

    async def create_execution(self, command: CreateExecutionCommand) -> CreateExecutionResult:
        """
        功能：在同一数据库事务中按 `(user_id, request_id)` 去重并创建执行记录。
        参数：
            command: 包含执行初始状态、目标与请求内容摘要的创建命令。
        返回：
            CreateExecutionResult：新创建或幂等命中的执行快照及回执；同号异容时由适配器按冲突异常抛出。
        """
        ...

    async def get_execution(self, execution_id: str, user_id: str) -> ExecutionSnapshot | None:
        """
        功能：按归属用户查询指定执行的最新权威状态快照。
        参数：
            execution_id: 执行唯一标识。
            user_id: 当前请求所属用户标识，用于落实跨用户硬隔离（越权与不存在统一返回 None）。
        返回：
            ExecutionSnapshot | None：归属匹配的执行快照；不存在或无权访问时返回 None。
        """
        ...

    async def get_execution_for_worker(self, execution_id: str) -> ExecutionSnapshot | None:
        """按内部稳定标识读取执行；仅供可信执行器使用，不暴露给入站调用方。"""
        ...

    async def get_request_receipt(self, user_id: str, request_id: str) -> RequestReceipt | None:
        """
        功能：按 `(user_id, request_id)` 查询已持久化的受理回执。
        参数：
            user_id: 归属用户标识。
            request_id: 调用方传入的幂等请求标识。
        返回：
            RequestReceipt | None：已保存的回执；未命中时返回 None。
        """
        ...

    async def commit_execution_step(self, command: CommitStepCommand) -> CommitOutcome:
        """
        功能：在短事务内核对 `epoch`、意图版本与终态门禁后，提交本轮进度或终态结果。
        参数：
            command: 包含期望版本与拟提交状态的更新命令。
        返回：
            CommitOutcome：明确返回提交成功、代次失效、意图被抢先或已结束。
        """
        ...
