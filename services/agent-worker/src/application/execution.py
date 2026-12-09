"""
模块定位：application 层执行用例。
核心职责：读取已受理执行、通过执行图完成一轮纯文本模型调用，并经核心规则门禁与业务仓储提交结果。
设计边界：不持有数据库行、HTTP 对象或供应商类型；终态提交仍由仓储端口原子完成。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import uuid4

from application.ports.execution_graph import ExecutionGraphPort
from application.ports.execution_repository import (
    CommitStatus,
    CommitStepCommand,
    ExecutionRepositoryPort,
    ExecutionSnapshot,
)
from application.ports.model import ModelFinishReason, ModelMessage, ModelRole
from core.budget import (
    BudgetExitStatus,
    BudgetUsage,
    StepBudgetPolicy,
    check_step_dispatch_budget,
    evaluate_step_budget_exit,
)
from core.execution import (
    CheckEvidence,
    ExecutionOutcome,
    ExecutionState,
    apply_terminal_transition,
    evaluate_completion_gate,
)


logger = logging.getLogger(__name__)

LEASE_SECONDS = 45
HEARTBEAT_SECONDS = 10
CONTROL_POLL_SECONDS = 0.25


async def record_model_dispatch(
    repository: ExecutionRepositoryPort,
    execution: ExecutionSnapshot,
    used_steps: int,
) -> bool:
    """在发起模型调用前先条件提交已耗步数，防止并发过期代次或被控制指令抢先后继续烧步数。"""
    result = await repository.commit_execution_step(
        CommitStepCommand(
            execution_id=execution.execution_id,
            expected_epoch=execution.epoch,
            expected_intent_version=execution.intent_version,
            used_model_steps=used_steps,
            next_state=ExecutionState.RUNNING,
        )
    )
    return result.status is CommitStatus.COMMITTED


class ExecutionRunner:
    """
    功能：编排 A1 单轮纯文本对话执行并落库提交终态。
    作用：串联“派发前预算校验 → 图推理 → 服务侧门禁与预算出口裁决 → 原子条件提交”主链路。
    """

    def __init__(
        self,
        repository: ExecutionRepositoryPort,
        graph: ExecutionGraphPort,
    ) -> None:
        """
        功能：注入业务账本仓储与执行图端口。
        参数：
            repository: 业务账本持久化端口。
            graph: 框架无关的模型执行图端口。
        """
        self._repository = repository
        self._graph = graph
        self._holder = uuid4().hex

    async def run(self, execution_id: str) -> None:
        """
        功能：执行一轮纯文本推理，并经 core 层完成门禁与步数预算裁决后提交终态。
        参数：
            execution_id: 待推进的执行唯一标识。
        返回：无返回值；结果通过业务仓储原子提交持久化。
        """
        await self.run_with_lease(execution_id, self._execute)

    async def run_with_lease(
        self,
        execution_id: str,
        execute: Callable[[ExecutionSnapshot], Awaitable[None]],
    ) -> None:
        """领取执行租约并在监督心跳下推进任务，退出时按当前代次安全释放租约。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + LEASE_SECONDS
        execution = await self._repository.claim_execution(execution_id, self._holder, LEASE_SECONDS)
        if execution is None or loop.time() >= deadline:
            return

        try:
            if execution.pending_control is not None:
                await self._repository.apply_control(execution_id, execution.epoch)
                return
            await self._supervise(execution, execute, deadline)
        finally:
            await self._repository.release_execution(execution_id, self._holder, execution.epoch)

    async def _supervise(
        self,
        execution: ExecutionSnapshot,
        execute: Callable[[ExecutionSnapshot], Awaitable[None]],
        deadline: float,
    ) -> None:
        """监督工作协程，周期续租并轮询账本挂起控制，一旦发现被抢占或收到控制即中断并落地控制。"""
        loop = asyncio.get_running_loop()
        heartbeat_at = loop.time() + HEARTBEAT_SECONDS
        work = asyncio.create_task(execute(execution))
        pending_control = False
        try:
            while loop.time() < deadline:
                remaining = deadline - loop.time()
                until_heartbeat = max(0, heartbeat_at - loop.time())
                await asyncio.wait({work}, timeout=min(CONTROL_POLL_SECONDS, remaining, until_heartbeat))
                started_at = loop.time()
                if started_at >= deadline:
                    break
                try:
                    async with asyncio.timeout_at(deadline):
                        if started_at >= heartbeat_at and not work.done():
                            heartbeat_at = started_at + HEARTBEAT_SECONDS
                            if not await self._repository.renew_execution(
                                execution.execution_id, self._holder, execution.epoch, LEASE_SECONDS
                            ):
                                break
                            deadline = started_at + LEASE_SECONDS
                        current = await self._repository.get_execution_for_worker(execution.execution_id)
                except Exception as error:
                    if work.done():
                        await work
                        raise
                    logger.warning("执行监督读取失败（%s）", type(error).__name__)
                    continue
                if current is None or current.epoch != execution.epoch:
                    break
                pending_control = current.pending_control is not None
                if pending_control:
                    break
                if work.done():
                    await work
                    break
        finally:
            if not work.done():
                work.cancel()
            await asyncio.gather(work, return_exceptions=True)

        if pending_control:
            await self._repository.apply_control(execution.execution_id, execution.epoch)

    async def _execute(self, execution: ExecutionSnapshot) -> None:
        # 第二步：派发前核对步数预算，未过门禁直接按失败收尾，不发起模型调用。
        budget = StepBudgetPolicy(execution.max_model_steps)
        usage = BudgetUsage(execution.used_model_steps)
        dispatch_decision = check_step_dispatch_budget(budget, usage)
        if not dispatch_decision.is_allowed:
            await self._finish_failed(execution, execution.used_model_steps, dispatch_decision.reason)
            return

        # 第三步：按统一消息格式装配请求并调用执行图（耗时 I/O 在事务外运行）。
        messages: list[ModelMessage] = []
        if execution.system_prompt:
            messages.append(ModelMessage(role=ModelRole.SYSTEM, content=execution.system_prompt))
        messages.append(ModelMessage(role=ModelRole.USER, content=execution.goal))

        used_steps = execution.used_model_steps + 1
        if not await record_model_dispatch(self._repository, execution, used_steps):
            return
        try:
            result = await self._graph.invoke(messages)
        except Exception as error:
            # SDK 异常内容可能包含请求头或服务端诊断；账本仅记录类型，避免凭据或正文泄露。
            await self._finish_failed(
                execution,
                used_steps,
                f"模型调用失败（{type(error).__name__}）",
            )
            return

        # 第四步：联合服务侧必做检查门禁与步数预算规则，裁决本次执行出口。
        completion_decision = evaluate_completion_gate(
            [CheckEvidence("answer_present", bool(result.content.strip()))],
            expected_required_checks=("answer_present",),
        )
        is_work_done = result.finish_reason is ModelFinishReason.STOP
        exit_decision = evaluate_step_budget_exit(
            budget,
            BudgetUsage(used_steps),
            is_work_done=is_work_done,
            completion_decision=completion_decision,
        )

        # A1 为单轮纯文本对话：仅当预算内完成工作且全部必做检查通过时才进入 complete；
        # 其余未完结或超限情况均按失败退出并记录安全原因摘要。
        if exit_decision.status is BudgetExitStatus.ENDED and exit_decision.outcome is ExecutionOutcome.COMPLETE:
            transition = apply_terminal_transition(
                execution.state,
                ExecutionOutcome.COMPLETE,
                completion_decision,
            )
            await self._repository.commit_execution_step(
                CommitStepCommand(
                    execution_id=execution.execution_id,
                    expected_epoch=execution.epoch,
                    expected_intent_version=execution.intent_version,
                    used_model_steps=used_steps,
                    next_state=transition.state,
                    outcome=transition.outcome,
                    final_answer=result.content,
                )
            )
            return

        if not is_work_done:
            reason = f"模型结束原因未满足纯对话交付：{result.finish_reason.value}"
        elif not completion_decision.is_allowed:
            reason = completion_decision.reason
        else:
            reason = exit_decision.reason
        await self._finish_failed(execution, used_steps, reason)

    async def _finish_failed(
        self,
        execution: ExecutionSnapshot,
        used_steps: int,
        reason: str,
    ) -> None:
        """
        功能：经核心终态迁移门禁校验后提交 `failed` 终态。
        参数：
            execution: 当前执行快照，提供 `epoch` 与 `intent_version` 条件提交凭据。
            used_steps: 本轮结束时的累计步数。
            reason: 不含敏感凭据的失败原因摘要。
        返回：无返回值。
        """
        transition = apply_terminal_transition(execution.state, ExecutionOutcome.FAILED)
        await self._repository.commit_execution_step(
            CommitStepCommand(
                execution_id=execution.execution_id,
                expected_epoch=execution.epoch,
                expected_intent_version=execution.intent_version,
                used_model_steps=used_steps,
                next_state=transition.state,
                outcome=transition.outcome,
                failure_reason=reason,
            )
        )
