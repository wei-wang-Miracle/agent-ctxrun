"""
模块定位：PostgreSQL 执行仓储集成测试。
核心职责：在提供临时 PostgreSQL DSN 时验证真实 PG schema、幂等约束和条件提交。
设计边界：不自动创建或连接任何数据库；只有显式设置测试 DSN 才运行。
"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest

from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
from application.ports.execution_repository import (
    CommitStatus,
    CommitStepCommand,
    ControlAction,
    ControlCommand,
    CreateExecutionCommand,
)
from core.execution import ExecutionOutcome, ExecutionState


@pytest.mark.skipif(not os.getenv("AGENT_WORKER_TEST_POSTGRES_DSN"), reason="未设置临时 PostgreSQL 测试 DSN")
def test_postgresql_schema_idempotency_and_terminal_commit() -> None:
    """验证临时 PostgreSQL 中的并发请求幂等和终态条件提交。"""
    async def scenario() -> None:
        """组合临时数据库、触发器和模型替身执行 HTTP 场景。"""
        repository = SqlAlchemyExecutionRepository.from_dsn(os.environ["AGENT_WORKER_TEST_POSTGRES_DSN"])
        repository.create_schema()
        suffix = uuid4().hex
        user_id = f"test-user-{suffix}"
        execution_id = f"exec-{suffix}"
        command = CreateExecutionCommand(execution_id, user_id, "req", "digest", "hello", 1)

        concurrent_command = CreateExecutionCommand(
            f"exec-loser-{suffix}", user_id, "req", "digest", "hello", 1
        )
        first, replay = await asyncio.gather(
            repository.create_execution(command),
            repository.create_execution(concurrent_command),
        )
        winner_id = first.execution.execution_id
        expired = await repository.claim_execution(winner_id, "worker-a", 0)
        old_commit = CommitStepCommand(winner_id, expired.epoch, 0, 1, ExecutionState.RUNNING)
        assert (await repository.commit_execution_step(old_commit)).status is CommitStatus.STALE_EPOCH

        lease = await repository.claim_execution(winner_id, "worker-b", 45)
        assert lease.epoch == expired.epoch + 1
        assert (await repository.commit_execution_step(old_commit)).status is CommitStatus.STALE_EPOCH
        committed = await repository.commit_execution_step(
            CommitStepCommand(
                winner_id,
                lease.epoch,
                0,
                1,
                ExecutionState.ENDED,
                ExecutionOutcome.COMPLETE,
                final_answer="world",
            )
        )
        stored = await repository.get_execution(winner_id, user_id)

        assert {first.is_replayed, replay.is_replayed} == {False, True}
        assert first.execution.execution_id == replay.execution.execution_id
        assert committed.execution.final_answer == "world"
        assert stored.outcome is ExecutionOutcome.COMPLETE
        cancel_id = f"cancel-{suffix}"
        await repository.create_execution(
            CreateExecutionCommand(cancel_id, user_id, "create-cancel", "digest", "hello", 2)
        )
        active = await repository.claim_execution(cancel_id, "worker-b", 45)
        cancel = ControlCommand(cancel_id, user_id, "cancel", ControlAction.CANCEL)
        accepted = await repository.accept_control(cancel)
        assert not accepted.applied
        late = await repository.commit_execution_step(
            CommitStepCommand(
                cancel_id, active.epoch, accepted.intent_version, 1,
                ExecutionState.ENDED, ExecutionOutcome.COMPLETE, final_answer="late",
            )
        )
        assert late.status is CommitStatus.INTENT_PREEMPTED
        assert await repository.apply_control(cancel_id, active.epoch)
        assert (await repository.accept_control(cancel)).applied
        assert (await repository.get_execution(cancel_id, user_id)).outcome is ExecutionOutcome.CANCELED
        action_id = f"action-{suffix}"
        await repository.create_execution(
            CreateExecutionCommand(action_id, user_id, "new-action", "digest", "hello", 2)
        )
        action_owner = await repository.claim_execution(action_id, "worker-a", 45)
        assert await repository.begin_tool_action(action_owner, f"tool-{suffix}", "write")
        corrected = await repository.accept_control(
            ControlCommand(action_id, user_id, "correct", ControlAction.CORRECT, "revised")
        )
        assert not corrected.applied
        assert not await repository.begin_tool_action(action_owner, f"late-{suffix}", "write")
        assert await repository.apply_control(action_id, action_owner.epoch)
        assert await repository.has_unknown_tool_actions(action_id)
        assert (await repository.get_execution(action_id, user_id)).goal == "revised"
        repository.close()

    asyncio.run(scenario())
