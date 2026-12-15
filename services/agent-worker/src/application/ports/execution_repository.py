"""
模块定位：洋葱架构 application.ports 层 —— 执行仓储端口契约。
核心职责：定义应用层对业务账本的原子读写需求，包括执行创建与请求去重、按用户归属查询，
          以及基于 `epoch` 与 `intent_version` 的原子条件提交。
设计边界：只声明抽象协议与跨边界值对象，不包含任何 PostgreSQL/SQLite SQL、ORM 映射或连接池管理。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Protocol

from core.events import ExecutionEvent, ExecutionEventInput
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


class ControlAction(StrEnum):
    """运行中执行允许接收的控制动作枚举。"""

    PAUSE = "pause"
    RESUME = "resume"
    CANCEL = "cancel"
    CORRECT = "correct"
    SUPPLEMENT = "supplement"

    @property
    def requires_text(self) -> bool:
        """判断该控制动作是否必须附带补充或纠偏文本。"""
        return self in (ControlAction.CORRECT, ControlAction.SUPPLEMENT)


@dataclass(frozen=True, slots=True)
class ControlCommand:
    """向执行写入控制请求的不可变应用层命令。"""

    execution_id: str
    user_id: str
    request_id: str
    action: ControlAction
    text: str | None = None
    grant_tools: tuple[str, ...] = ()
    revoke_tools: tuple[str, ...] = ()
    file_inputs: tuple[dict[str, str], ...] = ()
    skill_version_overrides: tuple[tuple[str, str], ...] = ()
    confirm_operation_id: str | None = None
    confirm_decision: Literal["approve", "reject"] | None = None


@dataclass(frozen=True, slots=True)
class ControlReceipt:
    """控制请求的幂等受理回执与生效状态。"""

    request_id: str
    action: ControlAction
    intent_version: int
    applied: bool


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
    pending_control: ControlAction | None = None
    dependencies: tuple[str, ...] = ()
    authorized_tools: tuple[str, ...] = ()
    skill_bindings: tuple[dict[str, str], ...] = ()
    pause_reason: str | None = None
    context_execution_ids: tuple[str, ...] = ()
    coordination_phase: str = "none"
    completion_scope: str = "goal_delivery"
    superseded_by_execution_id: str | None = None
    barrier_by_execution_id: str | None = None
    barrier_expires_at: float | None = None
    handover_command: dict | None = None
    source_snapshot_id: str | None = None
    latest_snapshot_id: str | None = None
    cumulative_context: dict | None = None
    input_files: tuple[dict[str, str], ...] = ()
    verification_rule: str | None = None
    verification: dict | None = None
    pending_confirmation: dict[str, Any] | None = None
    confirmed_operations: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class StageSnapshot:
    """一个可跨 execution 继承的不可变阶段现场与产物清单。"""

    snapshot_id: str
    execution_id: str
    epoch: int
    intent_version: int
    trigger_reason: str
    input_files: tuple[dict, ...]
    workspace_object_key: str | None
    workspace_sha256: str | None
    workspace_size_bytes: int | None
    stage_artifacts: tuple[dict, ...]
    progress: dict
    created_at: datetime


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
    dependencies: tuple[str, ...] = ()
    authorized_tools: tuple[str, ...] = ()
    skill_bindings: tuple[dict[str, str], ...] = ()
    context_execution_ids: tuple[str, ...] = ()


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
    artifacts: tuple[dict, ...] = ()
    verification: dict | None = None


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

    async def get_context_executions(
        self, user_id: str, execution_ids: tuple[str, ...]
    ) -> tuple[ExecutionSnapshot, ...] | None:
        """按传入顺序读取同一用户的关联执行；缺失或归属不符时返回 None。"""
        ...

    async def set_coordination_decision(
        self,
        execution_id: str,
        expected_epoch: int,
        expected_intent_version: int,
        expected_predecessors: tuple[tuple[str, str, str | None, int], ...],
        coordination_phase: str,
        completion_scope: str,
        handover_command: dict | None,
        cumulative_context: dict,
        target_snapshot_id: str | None,
    ) -> bool:
        """复核前序状态版本并原子保存协调裁决及屏障/接棒命令。"""
        ...

    async def commit_stage_snapshot_and_handover(
        self,
        snapshot: StageSnapshot,
        target_state: ExecutionState | None,
        target_outcome: ExecutionOutcome | None = None,
        successor_execution_id: str | None = None,
        expected_intent_version: int | None = None,
    ) -> bool:
        """原子固化阶段快照、引用对象并按需收口来源执行和绑定后继。"""
        ...

    async def get_stage_snapshot(self, snapshot_id: str) -> StageSnapshot | None:
        """按稳定标识读取一个阶段快照。"""
        ...

    async def list_stage_snapshots(self, execution_id: str) -> tuple[StageSnapshot, ...]:
        """按提交时间读取某执行的阶段快照列表。"""
        ...

    async def get_file_graph_checkpoint(self, execution_id: str) -> dict | None:
        """读取文件执行图最新检查点快照；无记录时返回 None。"""
        ...

    async def save_file_graph_checkpoint(self, execution: ExecutionSnapshot, snapshot: dict) -> None:
        """在持租约且未过期代次条件下持久化文件图检查点快照。"""
        ...

    async def get_file_recovery(self, execution: ExecutionSnapshot) -> dict | None:
        """读取当前执行尚未进入终态的文件阶段恢复记录。"""
        ...

    async def save_file_recovery(self, execution: ExecutionSnapshot, record: dict) -> bool:
        """在预期 `epoch` 与 `intent_version` 仍有效时持久化文件阶段恢复记录。"""
        ...

    async def has_unknown_tool_actions(self, execution_id: str) -> bool:
        """判断该执行是否曾有已派发但未确认落盘结束的沙箱工具动作。"""
        ...

    async def requires_previous_workspace(self, execution: ExecutionSnapshot) -> bool:
        """判断是否必须等待或恢复前序工作区后才能安全续跑。"""
        ...

    async def begin_tool_action(self, execution: ExecutionSnapshot, action_id: str, tool: str) -> bool:
        """在执行工具前登记动作状态；仅当租约、代次和意图仍有效且无挂起控制时放行。"""
        ...

    async def finish_tool_action(self, execution: ExecutionSnapshot, action_id: str, exit_code: int) -> None:
        """登记已完成工具动作的退出码，消除不确定窗口。"""
        ...

    async def accept_control(self, command: ControlCommand) -> ControlReceipt | None:
        """按 `(execution_id, request_id)` 幂等受理控制请求，并校验终态门禁与状态约束。"""
        ...

    async def get_control(self, execution_id: str, user_id: str, request_id: str) -> ControlReceipt | None:
        """按归属用户与请求标识查询已受理的控制回执。"""
        ...

    async def apply_control(self, execution_id: str, epoch: int) -> bool:
        """在检查点消费挂起控制（暂停/取消/补充/纠偏）并推进意图或终态。"""
        ...

    async def claim_execution(self, execution_id: str, holder: str, ttl: int) -> ExecutionSnapshot | None:
        """原子领取并返回对应代次的快照。"""
        ...

    async def release_execution(self, execution_id: str, holder: str, epoch: int) -> None:
        """仅释放指定执行代次的租约。"""
        ...

    async def renew_execution(self, execution_id: str, holder: str, epoch: int, ttl: int) -> bool:
        """仅为仍在有效期内的同一执行代次续租。"""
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

    async def pause_execution(
        self,
        *,
        execution_id: str,
        expected_epoch: int,
        expected_intent_version: int,
        used_model_steps: int,
        reason: str,
        pending_confirmation: dict[str, Any] | None = None,
    ) -> CommitOutcome:
        """当缺少权限、锁定 Skill 不可用或等待写操作确认时，原子将运行中执行推入 `paused` 并记录阻断原因。"""
        ...

    async def mark_confirmation_handled(
        self,
        *,
        execution_id: str,
        operation_id: str,
        handled_status: str,
    ) -> None:
        """将已批准或已拒绝的写操作确认记录标记为已处理，避免恢复重放。"""
        ...

    async def resolve_dependencies(
        self,
        user_id: str,
        dependency_ids: tuple[str, ...],
    ) -> list[ExecutionSnapshot]:
        """创建执行前在短事务内校验全部依赖：存在、归属当前用户且已进入 `ended`，否则统一拒绝。"""
        ...

    async def save_batch_shard(self, shard: dict) -> None:
        """登记单批确认产出的不可变分片对象引用、覆盖范围与校验摘要，供冷恢复直接复用。"""
        ...

    async def list_batch_shards(self, execution_id: str) -> list[dict]:
        """按批次序号读取某次执行已持久化的全部新增分片记录。"""
        ...

    async def list_artifacts(self, execution_id: str) -> list[dict]:
        """按展示顺序读取某次执行已登记的全部产物元数据。"""
        ...

    async def append_event(self, event: ExecutionEventInput) -> ExecutionEvent:
        """在短事务内追加一条执行阶段汇报或细粒度轨迹事件，并分配单调递增序号。"""
        ...

    async def list_events(
        self,
        execution_id: str,
        *,
        after_seq: int = 0,
        limit: int = 500,
    ) -> tuple[ExecutionEvent, ...]:
        """按序号升序读取某次执行在 `after_seq` 之后的持久化事件，供回放与断线续传。"""
        ...

    async def get_latest_user_report(self, execution_id: str) -> dict[str, Any] | None:
        """读取某次执行最近一条面向用户的阶段性汇报摘要，用于状态快照快速展示。"""
        ...
