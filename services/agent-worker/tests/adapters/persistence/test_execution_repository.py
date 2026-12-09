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

    lease = asyncio.run(repository.claim_execution("exec-1", "worker-a", 45))
    committed = asyncio.run(
        repository.commit_execution_step(
            CommitStepCommand(
                execution_id="exec-1",
                expected_epoch=lease.epoch,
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
                expected_epoch=lease.epoch,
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


def test_expired_lease_fences_commit_before_and_after_takeover(tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'lease.db'}")
    repository = SqlAlchemyExecutionRepository(engine)
    repository.create_schema()

    async def scenario():
        await repository.create_execution(
            CreateExecutionCommand("exec-1", "alice", "req-1", "d", "hello", 4)
        )
        first = await repository.claim_execution("exec-1", "worker-a", 45)
        assert first.epoch == 1
        assert await repository.claim_execution("exec-1", "worker-b", 45) is None
        assert await repository.renew_execution("exec-1", "worker-a", first.epoch, 45)
        assert not await repository.renew_execution("exec-1", "worker-b", first.epoch, 45)

        with engine.begin() as connection:
            connection.execute(text("UPDATE exec_executions SET lease_expires_at = 0"))

        old_commit = CommitStepCommand("exec-1", first.epoch, 0, 1, ExecutionState.RUNNING)
        assert (await repository.commit_execution_step(old_commit)).status is CommitStatus.STALE_EPOCH
        assert not await repository.renew_execution("exec-1", "worker-a", first.epoch, 45)
        second = await repository.claim_execution("exec-1", "worker-b", 45)
        assert second.epoch == 2
        assert (await repository.commit_execution_step(old_commit)).status is CommitStatus.STALE_EPOCH
        new_commit = CommitStepCommand("exec-1", second.epoch, 0, 1, ExecutionState.RUNNING)
        assert (await repository.commit_execution_step(new_commit)).status is CommitStatus.COMMITTED

    asyncio.run(scenario())
    repository.close()


def test_cancel_receipt_survives_takeover_and_blocks_success(tmp_path) -> None:
    from application.ports.execution_repository import ControlAction, ControlCommand
    from core.execution import ExecutionTerminalError

    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'control.db'}")
    repository.create_schema()

    async def scenario():
        await repository.create_execution(
            CreateExecutionCommand("exec-1", "alice", "create", "d", "hello", 4)
        )
        first = await repository.claim_execution("exec-1", "worker-a", 45)
        command = ControlCommand("exec-1", "alice", "cancel", ControlAction.CANCEL)
        accepted = await repository.accept_control(command)
        assert not accepted.applied
        assert await repository.get_control("exec-1", "bob", "cancel") is None
        old_commit = CommitStepCommand(
            "exec-1", first.epoch, accepted.intent_version, 1,
            ExecutionState.ENDED, ExecutionOutcome.COMPLETE, final_answer="late",
        )
        assert (await repository.commit_execution_step(old_commit)).status is CommitStatus.INTENT_PREEMPTED

        await repository.release_execution("exec-1", "worker-a", first.epoch)
        second = await repository.claim_execution("exec-1", "worker-b", 45)
        assert second.pending_control is ControlAction.CANCEL
        assert not await repository.apply_control("exec-1", first.epoch)
        assert await repository.apply_control("exec-1", second.epoch)
        assert (await repository.get_execution("exec-1", "alice")).outcome is ExecutionOutcome.CANCELED
        assert (await repository.accept_control(command)).applied
        with pytest.raises(RequestConflictError):
            await repository.accept_control(ControlCommand("exec-1", "alice", "cancel", ControlAction.PAUSE))
        with pytest.raises(ExecutionTerminalError):
            await repository.accept_control(ControlCommand("exec-1", "alice", "another", ControlAction.CANCEL))

    try:
        asyncio.run(scenario())
    finally:
        repository.close()


def test_sqlite_worker_exclusively_owns_database_until_shutdown(tmp_path) -> None:
    dsn = f"sqlite:///{tmp_path / 'exclusive.db'}"
    first = SqlAlchemyExecutionRepository.from_dsn(dsn)
    second = SqlAlchemyExecutionRepository.from_dsn(dsn)
    try:
        first.start()
        with pytest.raises(RuntimeError, match="已有 Worker"):
            second.start()
        with create_engine(dsn).connect() as connection:
            assert connection.scalar(text("PRAGMA journal_mode")) == "wal"
        first.close()
        second.start()
    finally:
        first.close()
        second.close()


def test_takeover_marks_unconfirmed_tool_outcome_unknown(tmp_path) -> None:
    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'actions.db'}")
    repository.create_schema()

    async def scenario():
        await repository.create_execution(CreateExecutionCommand("job", "alice", "new", "d", "hello", 4))
        first = await repository.claim_execution("job", "worker-a", 45)
        assert await repository.begin_tool_action(first, "action-1", "bash")
        await repository.release_execution("job", "worker-a", first.epoch)
        second = await repository.claim_execution("job", "worker-b", 45)
        await repository.finish_tool_action(first, "action-1", 0)
        assert await repository.has_unknown_tool_actions(second.execution_id)
        assert not await repository.begin_tool_action(second, "action-2", "bash")

    try:
        asyncio.run(scenario())
    finally:
        repository.close()


def test_correction_replaces_goal_and_supplement_keeps_it(tmp_path) -> None:
    from application.ports.execution_repository import ControlAction, ControlCommand

    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'intent.db'}")
    repository.create_schema()

    async def scenario():
        await repository.create_execution(CreateExecutionCommand("job", "alice", "new", "d", "old", 4))
        first = await repository.claim_execution("job", "worker", 45)
        correction = ControlCommand("job", "alice", "change", ControlAction.CORRECT, "new goal")
        assert not (await repository.accept_control(correction)).applied
        with pytest.raises(RequestConflictError):
            await repository.accept_control(
                ControlCommand("job", "alice", "change", ControlAction.CORRECT, "different goal")
            )
        assert not await repository.begin_tool_action(first, "obsolete", "write")
        assert await repository.apply_control("job", first.epoch)
        second = await repository.claim_execution("job", "worker", 45)
        assert second.goal == "new goal"
        supplement = ControlCommand("job", "alice", "detail", ControlAction.SUPPLEMENT, "extra detail")
        assert not (await repository.accept_control(supplement)).applied
        assert await repository.apply_control("job", second.epoch)
        third = await repository.claim_execution("job", "worker", 45)
        assert third.goal == "new goal\n\nextra detail"
        assert third.intent_version == 2

    try:
        asyncio.run(scenario())
    finally:
        repository.close()


def test_file_recovery_record_is_available_only_for_current_intent(tmp_path):
    from application.ports.execution_repository import ControlAction, ControlCommand

    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'recover.db'}")
    repository.create_schema()

    async def scenario():
        await repository.create_execution(CreateExecutionCommand(
            "job", "alice", "create", "digest", "process", 2,
            file_inputs=({"object_key": "input", "filename": "input.csv"},),
        ))
        first = await repository.claim_execution("job", "first", 45)
        record = {"used_model_steps": 1, "final_answer": "answer"}
        assert await repository.save_file_recovery(first, record)
        await repository.release_execution("job", "first", first.epoch)
        second = await repository.claim_execution("job", "second", 45)
        assert await repository.get_file_recovery(second) == record
        assert not await repository.save_file_recovery(first, record)
        await repository.accept_control(ControlCommand("job", "alice", "correct", ControlAction.CORRECT, "revised"))
        await repository.apply_control("job", second.epoch)
        third = await repository.claim_execution("job", "second", 45)
        assert await repository.get_file_recovery(third) is None

    try:
        asyncio.run(scenario())
    finally:
        repository.close()


@pytest.mark.parametrize("tool,can_restart", [("read", True), ("write", False), ("bash", False)])
def test_takeover_requires_workspace_for_finished_writes(tmp_path, tool, can_restart):
    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'workspace.db'}")
    repository.create_schema()

    async def scenario():
        await repository.create_execution(CreateExecutionCommand("job", "alice", "new", "d", "hello", 4))
        first = await repository.claim_execution("job", "first", 45)
        assert await repository.begin_tool_action(first, "previous", tool)
        await repository.finish_tool_action(first, "previous", 0)
        assert await repository.begin_tool_action(first, "next", "read")
        await repository.finish_tool_action(first, "next", 0)
        await repository.release_execution("job", "first", first.epoch)
        second = await repository.claim_execution("job", "second", 45)
        assert await repository.begin_tool_action(second, "after-restart", "read") is can_restart

    try:
        asyncio.run(scenario())
    finally:
        repository.close()


def test_offline_object_collection_keeps_references_and_recent_uploads(tmp_path):
    """停写回收只删除超过保留期且无正式引用的对象。"""
    from adapters.persistence.execution_repository import _ObjectUpload

    repository = SqlAlchemyExecutionRepository.from_dsn(
        f"sqlite:///{tmp_path / 'object-collection.db'}"
    )
    repository.start()

    class Store:
        """记录维护命令批准删除的对象。"""

        removed = []

        def remove_object(self, key):
            """记录回收决定。"""
            self.removed.append(key)

    try:
        for key in ("old", "referenced", "recent"):
            with repository.protect_object_upload(key):
                pass
        asyncio.run(repository.save_uploaded_file("alice", "file", "input", "text/plain", 1, "referenced"))
        with repository._write_transaction() as session:
            session.add_all([
                _ObjectUpload(upload_id="crash", object_key="crash"),
                _ObjectUpload(upload_id="stale", object_key="referenced", stopped_at=1),
            ])
            session.query(_ObjectUpload).filter_by(object_key="old").update({"stopped_at": 1})
        store = Store()
        assert repository.collect_unreferenced_objects(store) == 1
        assert store.removed == ["old"]
        assert repository.collect_unreferenced_objects(store) == 0
    finally:
        repository.close()


def test_collect_unreferenced_objects_skips_analysis_manifest_without_object_key(tmp_path) -> None:
    """验证纯分析文件任务的 artifact_manifest 缺少 object_key 时，离线回收不会抛出 KeyError。"""
    from adapters.persistence.execution_repository import _ObjectUpload
    from core.execution import ExecutionOutcome

    class Store:
        """记录被回收对象键的内存桩对象存储。"""

        def __init__(self) -> None:
            self.removed: list[str] = []

        def remove_object(self, key: str) -> None:
            self.removed.append(key)

    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'gc_analysis.db'}")
    repository.create_schema()
    try:
        async def setup() -> None:
            await repository.save_uploaded_file(
                "alice", "f1", "note.txt", "text/plain", 12, "inputs/alice/f1"
            )
            await repository.create_execution(
                CreateExecutionCommand(
                    execution_id="exec-analysis",
                    user_id="alice",
                    request_id="req-analysis",
                    payload_digest="digest",
                    goal="总结文件要点",
                    max_model_steps=3,
                    file_inputs=(
                        {
                            "file_id": "f1",
                            "object_key": "inputs/alice/f1",
                            "filename": "note.txt",
                            "content_type": "text/plain",
                            "size_bytes": "12",
                        },
                    ),
                )
            )
            claimed = await repository.claim_execution("exec-analysis", "worker-1", 45)
            assert claimed is not None
            await repository.commit_execution_step(
                CommitStepCommand(
                    execution_id="exec-analysis",
                    expected_epoch=claimed.epoch,
                    expected_intent_version=claimed.intent_version,
                    used_model_steps=1,
                    next_state=ExecutionState.ENDED,
                    outcome=ExecutionOutcome.COMPLETE,
                    final_answer="分析完成",
                    artifact={
                        "rule": "general.file_analysis.v1",
                        "inputs": ["inputs/alice/f1"],
                    },
                )
            )

        asyncio.run(setup())
        with repository._write_transaction() as session:
            session.add(_ObjectUpload(upload_id="expired-orphan", object_key="tmp/orphan.bin", stopped_at=1))

        store = Store()
        assert repository.collect_unreferenced_objects(store) == 1
        assert store.removed == ["tmp/orphan.bin"]
    finally:
        repository.close()


def test_schema_migration_renames_legacy_lease_until_to_lease_expires_at(tmp_path) -> None:
    """验证 v10 历史库的 lease_until 列在升级到 v11 时自动迁移为 lease_expires_at。"""
    from sqlalchemy import inspect

    db_path = tmp_path / "legacy_v10.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE sys_schema_migrations (version INTEGER PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
        ))
        connection.execute(text("INSERT INTO sys_schema_migrations (version, applied_at) VALUES (10, '2026-01-01T00:00:00Z')"))
        connection.execute(text(
            """
            CREATE TABLE exec_executions (
                execution_id VARCHAR(64) PRIMARY KEY,
                user_id VARCHAR(255) NOT NULL,
                state VARCHAR(16) NOT NULL,
                outcome VARCHAR(16),
                epoch INTEGER NOT NULL DEFAULT 0,
                pending_control VARCHAR(16),
                lease_holder VARCHAR(64),
                lease_until FLOAT,
                intent_version INTEGER NOT NULL DEFAULT 0,
                used_model_steps INTEGER NOT NULL DEFAULT 0,
                max_model_steps INTEGER NOT NULL,
                goal TEXT NOT NULL,
                system_prompt TEXT,
                final_answer TEXT,
                failure_reason TEXT,
                created_at TIMESTAMP NOT NULL,
                updated_at TIMESTAMP NOT NULL
            )
            """
        ))
        connection.execute(text(
            """
            INSERT INTO exec_executions (
                execution_id, user_id, state, epoch, intent_version, used_model_steps,
                max_model_steps, goal, lease_holder, lease_until, created_at, updated_at
            ) VALUES (
                'exec-legacy', 'alice', 'running', 1, 0, 0, 4, 'goal', 'worker-old', 123.0,
                '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
            )
            """
        ))

    repository = SqlAlchemyExecutionRepository(engine)
    repository.create_schema()
    try:
        column_names = {col["name"] for col in inspect(engine).get_columns("exec_executions")}
        assert "lease_expires_at" in column_names
        assert "lease_until" not in column_names
        with engine.connect() as connection:
            migrated_value = connection.scalar(text(
                "SELECT lease_expires_at FROM exec_executions WHERE execution_id = 'exec-legacy'"
            ))
            latest_version = connection.scalar(text("SELECT MAX(version) FROM sys_schema_migrations"))
        assert migrated_value == 123.0
        assert latest_version == 11
    finally:
        repository.close()
