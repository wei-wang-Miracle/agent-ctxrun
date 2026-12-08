"""
模块定位：core 层单元测试 —— 验证步数预算与“最后一步恰好完成”的循环出口规则。
核心职责：验证派发前预算检查，以及单步完成后“用尽预算但检查全过判 complete”、“超限或未完成判 failed”等边界。
设计边界：纯内存参数测试，不连接真实模型或执行器。
"""

from __future__ import annotations

import pytest

from core.budget import (
    BudgetExitStatus,
    BudgetUsage,
    StepBudgetPolicy,
    check_step_dispatch_budget,
    evaluate_step_budget_exit,
)
from core.execution import CheckEvidence, ExecutionOutcome, evaluate_completion_gate


def test_budget_policy_and_usage_reject_invalid_bounds() -> None:
    """
    功能：验证步数上限小于 1 或已用步数为负数时立即拒绝构造。
    """
    with pytest.raises(ValueError):
        StepBudgetPolicy(max_model_steps=0)

    with pytest.raises(ValueError):
        BudgetUsage(used_model_steps=-1)


def test_last_step_exhausting_budget_with_passing_checks_still_returns_complete() -> None:
    """
    功能：验证最后一步恰好用尽全部预算且必做检查全过时，必须返回 `complete` 而非失败。
    作用：落实验收标准——不因“剩余步数为 0”把恰好卡线完成的任务误判为预算超限失败。
    """
    policy = StepBudgetPolicy(max_model_steps=5)
    usage = BudgetUsage(used_model_steps=5)

    # 达到上限后，下一轮不允许继续派发新模型步骤。
    dispatch_decision = check_step_dispatch_budget(policy, usage)
    assert dispatch_decision.is_allowed is False
    assert dispatch_decision.remaining_steps == 0

    # 但当前第 5 步本身已经完成工作且必做检查全部通过，出口必须判为 complete。
    completion = evaluate_completion_gate(
        [
            CheckEvidence(check_name="output_readable", is_passed=True),
            CheckEvidence(check_name="record_count", is_passed=True),
        ]
    )
    exit_decision = evaluate_step_budget_exit(
        policy,
        usage,
        is_work_done=True,
        completion_decision=completion,
    )

    assert exit_decision.status is BudgetExitStatus.ENDED
    assert exit_decision.outcome is ExecutionOutcome.COMPLETE
    assert exit_decision.is_budget_exhausted is True
    assert exit_decision.remaining_steps == 0


def test_budget_exhausted_or_exceeded_without_completion_returns_failed() -> None:
    """
    功能：验证步数耗尽仍未完成（或必做检查未通过）、以及步数超限越界时，按 `failed` 退出。
    """
    policy = StepBudgetPolicy(max_model_steps=5)
    passing_completion = evaluate_completion_gate(
        [CheckEvidence(check_name="output_readable", is_passed=True)]
    )
    failing_completion = evaluate_completion_gate(
        [CheckEvidence(check_name="record_count", is_passed=False)]
    )

    # 1. 第 5 步耗尽预算但工作未完成 -> failed。
    exhausted_incomplete = evaluate_step_budget_exit(
        policy,
        BudgetUsage(used_model_steps=5),
        is_work_done=False,
        completion_decision=passing_completion,
    )
    assert exhausted_incomplete.status is BudgetExitStatus.ENDED
    assert exhausted_incomplete.outcome is ExecutionOutcome.FAILED

    # 2. 第 5 步耗尽预算，虽产出文件但必做检查未通过且无额度再修 -> failed。
    exhausted_failed_checks = evaluate_step_budget_exit(
        policy,
        BudgetUsage(used_model_steps=5),
        is_work_done=True,
        completion_decision=failing_completion,
    )
    assert exhausted_failed_checks.status is BudgetExitStatus.ENDED
    assert exhausted_failed_checks.outcome is ExecutionOutcome.FAILED

    # 3. 步数严格超限（used=6 > max=5）-> 按失败退出。
    over_budget = evaluate_step_budget_exit(
        policy,
        BudgetUsage(used_model_steps=6),
        is_work_done=True,
        completion_decision=passing_completion,
    )
    assert over_budget.status is BudgetExitStatus.ENDED
    assert over_budget.outcome is ExecutionOutcome.FAILED


def test_within_budget_continues_when_unfinished_or_checks_fixable() -> None:
    """
    功能：验证预算未用尽时，未完成或必做检查未通过应返回 `CONTINUE` 留在循环内修正。
    """
    policy = StepBudgetPolicy(max_model_steps=5)
    usage = BudgetUsage(used_model_steps=3)

    dispatch_decision = check_step_dispatch_budget(policy, usage)
    assert dispatch_decision.is_allowed is True
    assert dispatch_decision.remaining_steps == 2

    failing_completion = evaluate_completion_gate(
        [CheckEvidence(check_name="record_count", is_passed=False)]
    )
    exit_decision = evaluate_step_budget_exit(
        policy,
        usage,
        is_work_done=True,
        completion_decision=failing_completion,
    )

    assert exit_decision.status is BudgetExitStatus.CONTINUE
    assert exit_decision.outcome is None
    assert exit_decision.remaining_steps == 2
    assert exit_decision.is_budget_exhausted is False
