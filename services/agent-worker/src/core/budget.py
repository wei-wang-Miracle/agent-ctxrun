"""
模块定位：洋葱架构 core 层 —— 步数预算与循环出口裁决规则。
核心职责：
    1. 在派发新一轮模型调用前，校验步数预算是否仍有余量；
    2. 在一轮模型或核验步骤结束后，联合“完成门禁结果”和“已消耗步数”裁决循环出口，
       严格保证“最后一步恰好用完额度且必做检查全部通过时，仍判为 `complete`”，
       而“步数耗尽或超限且未完成验收时，按 `failed` 退出”（A 阶段口径）。
设计边界：
    本模块只做纯整数与布尔逻辑判定，不读取配置 YAML、不访问模型或数据库；
    支持通过 `allow_incomplete` 区分“不可恢复失败（`failed`）”与“现场可接续的预算用尽（`incomplete`）”。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from core.execution import CompletionDecision, ExecutionOutcome


class BudgetExitStatus(StrEnum):
    """
    功能：表示单步结束后的预算与循环出口状态。
    作用：清晰区分“预算仍有余量可继续推进”和“已触及结束条件进入终态”。
    """

    CONTINUE = "continue"
    ENDED = "ended"


@dataclass(frozen=True, slots=True)
class StepBudgetPolicy:
    """
    功能：表示单次执行的步数预算策略。
    作用：固化本次执行允许消耗的最大模型步数上限，创建执行后按当前事实生效。
    参数：
        max_model_steps: 允许消耗的最大模型推理步数，必须为大于等于 1 的正整数。
    """

    max_model_steps: int

    def __post_init__(self) -> None:
        if self.max_model_steps < 1:
            raise ValueError("max_model_steps 必须大于等于 1")


@dataclass(frozen=True, slots=True)
class BudgetUsage:
    """
    功能：表示本次执行截至当前已消耗的步数事实。
    作用：把累计消耗与策略上限分离，方便测试和业务账本按统一字段传递消耗进度。
    参数：
        used_model_steps: 已经完成或已发起的模型步数，必须大于等于 0。
    """

    used_model_steps: int = 0

    def __post_init__(self) -> None:
        if self.used_model_steps < 0:
            raise ValueError("used_model_steps 不能为负数")


@dataclass(frozen=True, slots=True)
class StepDispatchDecision:
    """
    功能：表示派发新一轮模型步骤前的预算检查结果。
    作用：在真正调用模型前拦住超额请求，并返回剩余可用步数。
    """

    is_allowed: bool
    remaining_steps: int
    reason: str = ""


@dataclass(frozen=True, slots=True)
class BudgetExitDecision:
    """
    功能：表示单步结束后的预算与终态联合裁决结果。
    作用：明确告知执行循环是继续下一轮，还是以 `complete` / `failed` 退出。
    """

    status: BudgetExitStatus
    outcome: ExecutionOutcome | None
    remaining_steps: int
    is_budget_exhausted: bool
    reason: str = ""


def check_step_dispatch_budget(
    policy: StepBudgetPolicy,
    usage: BudgetUsage,
) -> StepDispatchDecision:
    """
    功能：检查当前是否还允许派发下一轮模型调用。
    作用：防止在 `used_model_steps >= max_model_steps` 后继续发出超额模型请求。
    参数：
        policy: 当前执行的步数预算策略。
        usage: 当前累计已消耗步数。
    返回：
        StepDispatchDecision：包含是否放行派发、剩余步数及原因说明。
    """
    remaining = max(0, policy.max_model_steps - usage.used_model_steps)
    if usage.used_model_steps >= policy.max_model_steps:
        return StepDispatchDecision(
            is_allowed=False,
            remaining_steps=0,
            reason=(
                f"模型步数已达上限（used={usage.used_model_steps}, "
                f"max={policy.max_model_steps}），禁止继续派发"
            ),
        )

    return StepDispatchDecision(
        is_allowed=True,
        remaining_steps=remaining,
        reason=f"预算充足，剩余可用步数为 {remaining}",
    )


def evaluate_step_budget_exit(
    policy: StepBudgetPolicy,
    usage: BudgetUsage,
    *,
    is_work_done: bool,
    completion_decision: CompletionDecision,
    allow_incomplete: bool = False,
) -> BudgetExitDecision:
    """
    功能：在单步完成后，联合必做检查门禁与步数预算裁决执行出口。
    作用：
        1. 若步数已严格超限（`used > max`），即使本步凑巧完成也按规则越界判为 `failed`；
        2. 在预算范围内（含“最后一步恰好用完额度”，即 `used == max`），只要工作已完成且
           必做检查门禁放行，必须判为 `complete`，绝不因剩余步数为 0 而误报失败；
        3. 若已用尽全部步数（`used == max`）但任务仍未完成或必做检查未通过，因无剩余预算继续修正，
           在 A 阶段直接按 `failed` 退出；
        4. 若仍有剩余步数且尚未满足完成条件，则返回 `CONTINUE` 让执行循环继续推进或修正。
    参数：
        policy: 步数预算策略。
        usage: 包含当前已完成这一步在内的累计消耗步数。
        is_work_done: 模型与执行流是否已产出完整交付物并进入收尾检查。
        completion_decision: `evaluate_completion_gate` 返回的必做检查门禁结果。
    返回：
        BudgetExitDecision：明确的循环出口裁决（继续或进入 `complete`/`failed` 终态）。
    """
    remaining = max(0, policy.max_model_steps - usage.used_model_steps)

    # 第一步：先拦住严格超限（used > max）的异常越界状态。
    # 原因：正常执行循环应由 check_step_dispatch_budget 阻止超额派发，若仍出现超限说明运行异常，按失败退出。
    if usage.used_model_steps > policy.max_model_steps:
        return BudgetExitDecision(
            status=BudgetExitStatus.ENDED,
            outcome=ExecutionOutcome.FAILED,
            remaining_steps=0,
            is_budget_exhausted=True,
            reason=(
                f"模型步数已超出预算上限（used={usage.used_model_steps}, "
                f"max={policy.max_model_steps}），按失败退出"
            ),
        )

    # 第二步：优先判断“工作已完成且必做检查全过”——包括最后一步恰好耗尽预算（used == max）的场景。
    # 原因：契约明确规定“最后一步恰好用完额度且验收通过仍算 complete”，因此完成判定必须优先于“剩余步数为 0”。
    if is_work_done and completion_decision.is_allowed:
        return BudgetExitDecision(
            status=BudgetExitStatus.ENDED,
            outcome=ExecutionOutcome.COMPLETE,
            remaining_steps=remaining,
            is_budget_exhausted=(remaining == 0),
            reason=(
                "任务已完成且全部必做检查通过，允许进入 complete"
                if remaining > 0
                else "在最后一步用尽预算的同时完成全部必做检查，仍判为 complete"
            ),
        )

    # 第三步：未达到完成条件且预算已耗尽（used == max）；若现场可由后续任务接力则判 incomplete，否则判 failed。
    if usage.used_model_steps == policy.max_model_steps:
        failure_detail = "任务尚未完成" if not is_work_done else f"必做检查未通过（{completion_decision.reason}）"
        exhausted_outcome = ExecutionOutcome.INCOMPLETE if allow_incomplete else ExecutionOutcome.FAILED
        suffix = "现场已保存可供接力续跑，按 incomplete 退出" if allow_incomplete else "按失败退出"
        return BudgetExitDecision(
            status=BudgetExitStatus.ENDED,
            outcome=exhausted_outcome,
            remaining_steps=0,
            is_budget_exhausted=True,
            reason=(
                f"模型步数已用尽（used={usage.used_model_steps}, max={policy.max_model_steps}）"
                f"且{failure_detail}，{suffix}"
            ),
        )

    # 第四步：仍有剩余预算，继续留在执行循环中推进或修正未通过的检查项。
    continue_reason = (
        "当前步骤尚未完成交付，继续下一轮执行"
        if not is_work_done
        else f"必做检查未通过（{completion_decision.reason}），退回执行循环继续修正"
    )
    return BudgetExitDecision(
        status=BudgetExitStatus.CONTINUE,
        outcome=None,
        remaining_steps=remaining,
        is_budget_exhausted=False,
        reason=continue_reason,
    )
