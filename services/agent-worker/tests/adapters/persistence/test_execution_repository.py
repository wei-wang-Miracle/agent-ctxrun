"""
模块定位：persistence 适配器契约测试。
核心职责：验证 A1 执行账本的创建幂等、归属隔离与终态提交行为。
设计边界：使用临时 SQLite 文件验证 SQL 行为，不依赖外部 PostgreSQL 服务。
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import create_engine, text

from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
from application.ports.execution_repository import (
    CommitStatus,
    CommitStepCommand,
    CreateExecutionCommand,
)
from core.execution import ExecutionOutcome, ExecutionState, RequestConflictError


def test_create_is_idempotent_and_scoped_by_user(tmp_path) -> None:
    """验证 SQLite 仓储创建幂等、请求冲突及用户归属隔离。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'worker.db'}")
    repository = SqlAlchemyExecutionRepository(engine)
    repository.create_schema()
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT version FROM sys_schema_migrations")) == 1
    command = CreateExecutionCommand(
        execution_id="exec-1",
        user_id="alice",
        request_id="req-1",
        payload_digest="digest-1",
        goal="say hello",
        max_model_steps=4,
    )

    first = asyncio.run(repository.create_execution(command))
    replay = asyncio.run(repository.create_execution(command))
    hidden_from_other_user = asyncio.run(repository.get_execution("exec-1", "bob"))

    assert first.is_replayed is False
    assert replay.is_replayed is True
    assert replay.receipt == first.receipt
    assert replay.execution.execution_id == "exec-1"
    assert hidden_from_other_user is None

    different_payload = CreateExecutionCommand(
        execution_id="exec-2",
        user_id="alice",
        request_id="req-1",
        payload_digest="digest-2",
        goal="different",
        max_model_steps=4,
    )
    with pytest.raises(RequestConflictError):
        asyncio.run(repository.create_execution(different_payload))


def test_commits_terminal_answer_only_for_current_epoch_and_intent(tmp_path) -> None:
    """验证业务仓储只允许当前代次提交一次终态答案。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'worker.db'}")
    repository = SqlAlchemyExecutionRepository(engine)
    repository.create_schema()
    asyncio.run(
        repository.create_execution(
            CreateExecutionCommand("exec-1", "alice", "req-1", "d", "hello", 4)
        )
    )

    committed = asyncio.run(
        repository.commit_execution_step(
            CommitStepCommand(
                execution_id="exec-1",
                expected_epoch=0,
                expected_intent_version=0,
                used_model_steps=1,
                next_state=ExecutionState.ENDED,
                outcome=ExecutionOutcome.COMPLETE,
                final_answer="hello back",
            )
        )
    )
    stale = asyncio.run(
        repository.commit_execution_step(
            CommitStepCommand(
                execution_id="exec-1",
                expected_epoch=0,
                expected_intent_version=0,
                used_model_steps=1,
                next_state=ExecutionState.ENDED,
                outcome=ExecutionOutcome.COMPLETE,
                final_answer="overwrite",
            )
        )
    )

    assert committed.status is CommitStatus.COMMITTED
    assert committed.execution.final_answer == "hello back"
    assert stale.status is CommitStatus.ALREADY_ENDED
    assert stale.execution.final_answer == "hello back"


def test_refuses_database_schema_version_newer_than_worker(tmp_path) -> None:
    """验证较新数据库 schema 不会被旧 Worker 静默接受。"""
    from sqlalchemy import text

    engine = create_engine(f"sqlite:///{tmp_path / 'newer-schema.db'}")
    repository = SqlAlchemyExecutionRepository(engine)
    repository.create_schema()
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE sys_schema_migrations SET version = 99 WHERE version = 1")
        )

    with pytest.raises(RuntimeError, match="高于当前 Worker"):
        repository.create_schema()

    repository.close()
