"""
模块定位：application 层 —— 执行租约监督与预算派发基础设施。
核心职责：提供统一执行循环所需的模型步数派发记录、租约领取/心跳续期与控制指令轮询监督机制。
设计边界：不持有具体图实现或数据库表定义，所有状态流转通过 `ExecutionRepositoryPort` 原子提交。
协作关系：由 `application/agent_execution.py` 中的 `AgentExecutionRunner` 复用驱动全部执行请求。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from application.ports.execution_repository import (
    CommitStatus,
    CommitStepCommand,
    ExecutionRepositoryPort,
    ExecutionSnapshot,
)
from core.execution import ExecutionState


logger = logging.getLogger(__name__)

LEASE_SECONDS = 45
HEARTBEAT_SECONDS = 10
CONTROL_POLL_SECONDS = 0.25
DRAIN_TIMEOUT_SECONDS = 10.0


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


async def _supervise(
    repository: ExecutionRepositoryPort,
    holder: str,
    execution: ExecutionSnapshot,
    execute: Callable[[ExecutionSnapshot], Awaitable[None]],
    deadline: float,
    *,
    drain_timeout_seconds: float | None = None,
) -> None:
    """监督工作协程并续租；控制或交接到达后给在途工作一个有界自然收束窗口。"""
    loop = asyncio.get_running_loop()
    heartbeat_at = loop.time() + HEARTBEAT_SECONDS
    work = asyncio.create_task(execute(execution))
    pending_control = False
    drain_deadline: float | None = None
    drain_window = DRAIN_TIMEOUT_SECONDS if drain_timeout_seconds is None else drain_timeout_seconds
    try:
        while loop.time() < deadline:
            now = loop.time()
            if drain_deadline is not None and now >= drain_deadline:
                break
            remaining = deadline - loop.time()
            until_heartbeat = max(0, heartbeat_at - loop.time())
            timeouts = [CONTROL_POLL_SECONDS, remaining, until_heartbeat]
            if drain_deadline is not None:
                timeouts.append(max(0, drain_deadline - now))
            await asyncio.wait({work}, timeout=min(timeouts))
            started_at = loop.time()
            if started_at >= deadline:
                break
            if drain_deadline is not None and started_at >= drain_deadline:
                break
            try:
                async with asyncio.timeout_at(deadline):
                    if started_at >= heartbeat_at and not work.done():
                        heartbeat_at = started_at + HEARTBEAT_SECONDS
                        if not await repository.renew_execution(
                            execution.execution_id, holder, execution.epoch, LEASE_SECONDS
                        ):
                            break
                        deadline = started_at + LEASE_SECONDS
                    current = await repository.get_execution_for_worker(execution.execution_id)
            except Exception as error:
                if work.done():
                    await work
                    raise
                logger.warning("执行监督读取失败（%s）", type(error).__name__)
                continue
            if current is None or current.epoch != execution.epoch:
                break
            pending_control = current.pending_control is not None
            handover_requested = current.handover_command is not None
            if pending_control or handover_requested:
                if drain_deadline is None:
                    drain_deadline = loop.time() + drain_window
            else:
                drain_deadline = None
            if work.done():
                await work
                break
    finally:
        if not work.done():
            work.cancel()
        await asyncio.gather(work, return_exceptions=True)

    if pending_control:
        await repository.apply_control(execution.execution_id, execution.epoch)


async def run_with_lease(
    repository: ExecutionRepositoryPort,
    holder: str,
    execution_id: str,
    execute: Callable[[ExecutionSnapshot], Awaitable[None]],
    *,
    drain_timeout_seconds: float | None = None,
) -> None:
    """领取执行租约并在监督心跳下推进任务，退出时按当前代次安全释放租约。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LEASE_SECONDS
    execution = await repository.claim_execution(execution_id, holder, LEASE_SECONDS)
    if execution is None or loop.time() >= deadline:
        return

    try:
        if execution.pending_control is not None:
            await repository.apply_control(execution_id, execution.epoch)
            return
        await _supervise(
            repository,
            holder,
            execution,
            execute,
            deadline,
            drain_timeout_seconds=drain_timeout_seconds,
        )
    finally:
        await repository.release_execution(execution_id, holder, execution.epoch)
