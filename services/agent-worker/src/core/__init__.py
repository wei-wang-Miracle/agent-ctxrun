"""
模块定位：洋葱架构最内层（core 层）包入口。
核心职责：汇总并对外暴露不依赖外部框架的纯内存执行规则、预算裁决与状态契约。
设计边界：严格禁止在本包及其子模块中引入数据库驱动、LangChain/LangGraph、对象存储或容器运行时依赖。
"""

from core.budget import (
    BudgetExitDecision,
    BudgetExitStatus,
    BudgetUsage,
    StepBudgetPolicy,
    StepDispatchDecision,
    check_step_dispatch_budget,
    evaluate_step_budget_exit,
)
from core.execution import (
    CheckEvidence,
    CompletionDecision,
    DeduplicationDecision,
    DeduplicationStatus,
    ExecutionOutcome,
    ExecutionState,
    ExecutionTerminalError,
    ExecutionTransitionResult,
    RequestConflictError,
    RequestReceipt,
    apply_terminal_transition,
    canonical_request_digest,
    evaluate_completion_gate,
    evaluate_request_deduplication,
)

__all__ = [
    "BudgetExitDecision",
    "BudgetExitStatus",
    "BudgetUsage",
    "CheckEvidence",
    "CompletionDecision",
    "DeduplicationDecision",
    "DeduplicationStatus",
    "ExecutionOutcome",
    "ExecutionState",
    "ExecutionTerminalError",
    "ExecutionTransitionResult",
    "RequestConflictError",
    "RequestReceipt",
    "StepBudgetPolicy",
    "StepDispatchDecision",
    "apply_terminal_transition",
    "canonical_request_digest",
    "check_step_dispatch_budget",
    "evaluate_completion_gate",
    "evaluate_request_deduplication",
    "evaluate_step_budget_exit",
]
