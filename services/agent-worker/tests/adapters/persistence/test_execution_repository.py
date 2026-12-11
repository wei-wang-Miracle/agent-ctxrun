"""
模块定位：persistence 适配器契约测试。
核心职责：验证 A1 执行账本的创建幂等、归属隔离与终态提交行为。
设计边界：使用临时 SQLite 文件验证 SQL 行为，不依赖外部 PostgreSQL 服务。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text

from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
from application.ports.execution_repository import (
    CommitStatus,
    CommitStepCommand,
    CreateExecutionCommand,
    StageSnapshot,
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
    """验证旧版历史库升级至 v13 时保留租约并增加介入账本结构。"""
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
        assert latest_version == 14
        migrated_columns = {col["name"] for col in inspect(engine).get_columns("exec_executions")}
        assert {
            "context_execution_ids_json",
            "coordination_phase",
            "completion_scope",
            "superseded_by_execution_id",
            "barrier_by_execution_id",
            "barrier_expires_at",
            "handover_command_json",
            "source_snapshot_id",
            "latest_snapshot_id",
            "cumulative_context_json",
            "input_files_json",
            "verification_rule",
            "verification_json",
        } <= migrated_columns
        assert inspect(engine).has_table("exec_stage_snapshots")
        assert inspect(engine).has_table("exec_artifacts")
        assert inspect(engine).has_table("exec_checkpoints")
        assert not inspect(engine).has_table("exec_file_jobs")
        assert not inspect(engine).has_table("exec_file_graph_checkpoints")
    finally:
        repository.close()


def test_v13_to_v14_migration_preserves_artifacts_inputs_checkpoints_and_drops_legacy_tables(tmp_path) -> None:
    """v13 -> v14 迁移完整保留输入附件、核验规则、恢复现场、图检查点与产物记录，并删除旧表。"""
    import json
    from sqlalchemy import create_engine, inspect, text

    engine = create_engine(f"sqlite:///{tmp_path / 'v13_to_v14.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE sys_schema_migrations (version INTEGER PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"))
        conn.execute(text("INSERT INTO sys_schema_migrations (version, applied_at) VALUES (13, '2026-01-01T00:00:00Z')"))
        conn.execute(text(
            "CREATE TABLE exec_executions ("
            "execution_id VARCHAR(64) PRIMARY KEY, user_id VARCHAR(255) NOT NULL, state VARCHAR(16) NOT NULL, "
            "outcome VARCHAR(16), epoch INTEGER NOT NULL, pending_control VARCHAR(16), "
            "lease_holder VARCHAR(64), lease_expires_at FLOAT(53), dependencies_json JSON, "
            "context_execution_ids_json JSON, coordination_phase VARCHAR(32) NOT NULL DEFAULT 'none', "
            "completion_scope VARCHAR(32) NOT NULL DEFAULT 'goal_delivery', superseded_by_execution_id VARCHAR(64), "
            "barrier_by_execution_id VARCHAR(64), barrier_expires_at FLOAT(53), handover_command_json JSON, "
            "source_snapshot_id VARCHAR(64), latest_snapshot_id VARCHAR(64), cumulative_context_json JSON, "
            "authorized_tools_json JSON, skill_bindings_json JSON, pause_reason TEXT, "
            "intent_version INTEGER NOT NULL, used_model_steps INTEGER NOT NULL, max_model_steps INTEGER NOT NULL, "
            "goal TEXT NOT NULL, system_prompt TEXT, final_answer TEXT, failure_reason TEXT, "
            "created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL)"
        ))
        conn.execute(text(
            "INSERT INTO exec_executions ("
            "execution_id, user_id, state, outcome, epoch, intent_version, used_model_steps, max_model_steps, goal, created_at, updated_at"
            ") VALUES ('e1', 'alice', 'ended', 'complete', 1, 0, 2, 10, 'goal', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        ))
        conn.execute(text(
            "CREATE TABLE exec_file_jobs ("
            "execution_id VARCHAR(64) PRIMARY KEY, input_file_ids JSON NOT NULL, "
            "recovery_record JSON, artifact_manifest JSON)"
        ))
        conn.execute(
            text("INSERT INTO exec_file_jobs VALUES (:eid, :inp, :rec, :man)"),
            {
                "eid": "e1",
                "inp": json.dumps({"inputs": [{"object_key": "inputs/a.csv", "filename": "a.csv"}], "rule": "r1"}),
                "rec": json.dumps({"workspace": {"key": "ws/e1.tar"}}),
                "man": json.dumps({
                    "object_key": "e1/sha1", "filename": "out.md", "size": 42,
                    "sha256": "sha1", "rule": "general.file_execution.v1", "inputs": ["h1"], "checks": [],
                }),
            },
        )
        conn.execute(text(
            "CREATE TABLE exec_file_graph_checkpoints (execution_id VARCHAR(64) PRIMARY KEY, snapshot JSON NOT NULL)"
        ))
        conn.execute(
            text("INSERT INTO exec_file_graph_checkpoints VALUES ('e1', :snap)"),
            {"snap": json.dumps({"version": 2, "checkpoint": {"id": "cp-1"}})},
        )

    repository = SqlAlchemyExecutionRepository(engine)
    repository.create_schema()
    try:
        assert not inspect(engine).has_table("exec_file_jobs")
        assert not inspect(engine).has_table("exec_file_graph_checkpoints")
        snap = asyncio.run(repository.get_execution("e1", "alice"))
        assert snap is not None
        assert snap.input_files == ({"object_key": "inputs/a.csv", "filename": "a.csv"},)
        assert snap.verification_rule == "r1"
        assert snap.verification is not None and snap.verification["artifact_version"] == "sha1"
        arts = asyncio.run(repository.list_artifacts("e1"))
        assert len(arts) == 1 and arts[0]["artifact_id"] == "result" and arts[0]["filename"] == "out.md"
        cp = asyncio.run(repository.get_file_graph_checkpoint("e1"))
        assert cp == {"version": 2, "checkpoint": {"id": "cp-1"}}
    finally:
        repository.close()


def test_context_execution_can_be_running_without_changing_dependency_contract(tmp_path) -> None:
    """关联上下文允许运行中前序，历史 dependencies 仍只接受 ended。"""
    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'context.db'}")
    repository.start()
    try:
        async def scenario() -> None:
            await repository.create_execution(
                CreateExecutionCommand("prior", "alice", "prior-request", "p", "long task", 20)
            )
            prior_lease = await repository.claim_execution("prior", "worker", 45)
            assert prior_lease is not None

            follow_up = await repository.create_execution(
                CreateExecutionCommand(
                    "follow-up", "alice", "follow-up-request", "f", "continue", 20,
                    context_execution_ids=("prior",),
                )
            )
            assert follow_up.execution.context_execution_ids == ("prior",)
            assert follow_up.execution.coordination_phase == "pending_intent"
            linked = await repository.get_context_executions("alice", ("prior",))
            assert linked is not None and linked[0].barrier_by_execution_id == "follow-up"

            with pytest.raises(RequestConflictError, match="依赖执行不可用"):
                await repository.create_execution(
                    CreateExecutionCommand(
                        "legacy-dependent", "alice", "legacy-request", "l", "legacy", 2,
                        dependencies=("prior",),
                    )
                )

        asyncio.run(scenario())
    finally:
        repository.close()


def test_barrier_blocks_dispatch_but_allows_inflight_result_and_recovery(tmp_path) -> None:
    """后继屏障阻止新工具派发，但不阻断已开始工具的真实结果与恢复记录。"""
    from adapters.persistence.execution_repository import _CheckpointRow, _ToolActionRow

    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'barrier.db'}")
    repository.start()
    try:
        async def scenario() -> None:
            await repository.create_execution(
                CreateExecutionCommand("prior", "alice", "prior-request", "p", "long task", 20)
            )
            prior = await repository.claim_execution("prior", "worker", 45)
            assert prior is not None
            assert await repository.begin_tool_action(prior, "write-1", "bash")
            await repository.create_execution(
                CreateExecutionCommand(
                    "follow-up", "alice", "follow-up-request", "f", "summarize", 5,
                    context_execution_ids=("prior",),
                )
            )

            assert not await repository.begin_tool_action(prior, "write-2", "bash")
            await repository.finish_tool_action(prior, "write-1", 0)
            assert await repository.save_file_recovery(prior, {"workspace": {"key": "work/prior.tar.gz"}})
            with repository._sessions() as session:
                action = session.get(_ToolActionRow, "write-1")
                assert action.status == "checkpointed" and action.exit_code == 0
                recovery = session.get(_CheckpointRow, "prior")
                assert recovery.recovery_record["workspace"]["key"] == "work/prior.tar.gz"

        asyncio.run(scenario())
    finally:
        repository.close()


def test_stage_snapshot_commit_binds_successor_and_protects_objects(tmp_path) -> None:
    """阶段快照、前序接棒收口、后继绑定与 GC 引用在同一事务提交。"""
    from adapters.persistence.execution_repository import _ObjectUpload

    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'snapshot.db'}")
    repository.start()

    class Store:
        def __init__(self) -> None:
            self.removed = []

        def remove_object(self, key: str) -> None:
            self.removed.append(key)

    try:
        async def scenario() -> None:
            await repository.create_execution(
                CreateExecutionCommand("prior", "alice", "prior-request", "p", "long task", 20)
            )
            prior = await repository.claim_execution("prior", "worker", 45)
            assert prior is not None
            await repository.create_execution(
                CreateExecutionCommand(
                    "successor", "alice", "successor-request", "s", "continue", 20,
                    context_execution_ids=("prior",),
                )
            )
            snapshot = StageSnapshot(
                snapshot_id="snap_1",
                execution_id="prior",
                epoch=prior.epoch,
                intent_version=prior.intent_version,
                trigger_reason="intervention_takeover",
                input_files=({"object_key": "inputs/a.txt"},),
                workspace_object_key="work/prior.tar.gz",
                workspace_sha256="abc",
                workspace_size_bytes=12,
                stage_artifacts=({"object_key": "artifacts/report.txt"},),
                progress={"completed_summary": "done so far"},
                created_at=datetime.now(timezone.utc),
            )
            assert not await repository.commit_stage_snapshot_and_handover(
                snapshot,
                ExecutionState.ENDED,
                ExecutionOutcome.INCOMPLETE,
                "successor",
                expected_intent_version=999,
            )

            rejected_source = await repository.get_execution("prior", "alice")
            rejected_successor = await repository.get_execution("successor", "alice")
            assert await repository.get_stage_snapshot("snap_1") is None
            assert await repository.list_stage_snapshots("prior") == ()
            assert rejected_source.state is ExecutionState.RUNNING
            assert rejected_source.latest_snapshot_id is None
            assert rejected_source.superseded_by_execution_id is None
            assert rejected_successor.source_snapshot_id is None

            assert await repository.commit_stage_snapshot_and_handover(
                snapshot,
                ExecutionState.ENDED,
                ExecutionOutcome.INCOMPLETE,
                "successor",
                expected_intent_version=prior.intent_version,
            )

            saved = await repository.get_stage_snapshot("snap_1")
            assert saved is not None and saved.snapshot_id == snapshot.snapshot_id
            assert saved.input_files == snapshot.input_files
            assert saved.stage_artifacts == snapshot.stage_artifacts
            assert saved.progress == snapshot.progress
            assert len(await repository.list_stage_snapshots("prior")) == 1
            prior_after = await repository.get_execution("prior", "alice")
            successor = await repository.get_execution("successor", "alice")
            assert prior_after.latest_snapshot_id == "snap_1"
            assert prior_after.superseded_by_execution_id == "successor"
            assert prior_after.state is ExecutionState.ENDED
            assert prior_after.outcome is ExecutionOutcome.INCOMPLETE
            assert successor.source_snapshot_id == "snap_1"

        asyncio.run(scenario())
        with repository._write_transaction() as session:
            session.add_all([
                _ObjectUpload(upload_id=f"protect-{index}", object_key=key, stopped_at=1)
                for index, key in enumerate(("inputs/a.txt", "work/prior.tar.gz", "artifacts/report.txt"))
            ])
            session.add(_ObjectUpload(upload_id="orphan", object_key="orphan", stopped_at=1))
        store = Store()
        assert repository.collect_unreferenced_objects(store) == 1
        assert store.removed == ["orphan"]
        assert repository.list_referenced_object_keys() >= {
            "inputs/a.txt", "work/prior.tar.gz", "artifacts/report.txt",
        }
    finally:
        repository.close()


def test_stage_snapshot_without_target_state_keeps_source_running_and_releases_barrier(tmp_path) -> None:
    """只读阶段快照保持前序 running，并解除等待本次介入的屏障。"""
    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'read-only-stage.db'}")
    repository.start()
    try:
        async def scenario() -> None:
            await repository.create_execution(
                CreateExecutionCommand("prior", "alice", "prior-request", "p", "long task", 20)
            )
            prior = await repository.claim_execution("prior", "worker", 45)
            assert prior is not None
            await repository.create_execution(
                CreateExecutionCommand(
                    "follow-up", "alice", "follow-up-request", "f", "report progress", 5,
                    context_execution_ids=("prior",),
                )
            )
            snapshot = StageSnapshot(
                snapshot_id="snap_read_only",
                execution_id="prior",
                epoch=prior.epoch,
                intent_version=prior.intent_version,
                trigger_reason="intervention_stage",
                input_files=(),
                workspace_object_key=None,
                workspace_sha256=None,
                workspace_size_bytes=None,
                stage_artifacts=(),
                progress={"completed_summary": "progress"},
                created_at=datetime.now(timezone.utc),
            )
            assert await repository.commit_stage_snapshot_and_handover(snapshot, None)
            prior_after = await repository.get_execution("prior", "alice")
            assert prior_after.state is ExecutionState.RUNNING
            assert prior_after.barrier_by_execution_id is None
            assert prior_after.latest_snapshot_id == "snap_read_only"

        asyncio.run(scenario())
    finally:
        repository.close()


def test_stage_snapshot_commit_allows_intent_version_change_during_drain(tmp_path) -> None:
    """排空期间控制递增意图版本，不应阻断旧版本现场快照的提交。"""
    from application.ports.execution_repository import ControlAction, ControlCommand

    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'snapshot-intent-version.db'}")
    repository.start()
    try:
        async def scenario() -> None:
            await repository.create_execution(
                CreateExecutionCommand("prior", "alice", "prior-request", "p", "long task", 20)
            )
            prior = await repository.claim_execution("prior", "worker", 45)
            assert prior is not None

            control = await repository.accept_control(
                ControlCommand("prior", "alice", "pause-request", ControlAction.PAUSE)
            )
            assert control is not None and control.intent_version == prior.intent_version + 1

            snapshot = StageSnapshot(
                snapshot_id="snap_old_intent",
                execution_id="prior",
                epoch=prior.epoch,
                intent_version=prior.intent_version,
                trigger_reason="button_control",
                input_files=(),
                workspace_object_key=None,
                workspace_sha256=None,
                workspace_size_bytes=None,
                stage_artifacts=(),
                progress={"completed_summary": "drained"},
                created_at=datetime.now(timezone.utc),
            )

            assert await repository.commit_stage_snapshot_and_handover(
                snapshot,
                ExecutionState.PAUSED,
                expected_intent_version=prior.intent_version,
            )
            saved = await repository.get_stage_snapshot("snap_old_intent")
            current = await repository.get_execution("prior", "alice")
            assert saved is not None and saved.intent_version == prior.intent_version
            assert current.state is ExecutionState.PAUSED

        asyncio.run(scenario())
    finally:
        repository.close()


def test_stage_snapshot_commit_rejects_source_intent_version_drift_without_control(tmp_path) -> None:
    """快照版本必须对应当前前序要求版本，控制排空以外的漂移不得提交。"""
    from adapters.persistence.execution_repository import _ExecutionRow

    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'snapshot-stale-version.db'}")
    repository.start()
    try:
        async def scenario() -> None:
            await repository.create_execution(
                CreateExecutionCommand("prior", "alice", "prior-request", "p", "long task", 20)
            )
            prior = await repository.claim_execution("prior", "worker", 45)
            assert prior is not None
            snapshot = StageSnapshot(
                snapshot_id="snap_stale_version",
                execution_id="prior",
                epoch=prior.epoch,
                intent_version=prior.intent_version,
                trigger_reason="intervention_takeover",
                input_files=(),
                workspace_object_key=None,
                workspace_sha256=None,
                workspace_size_bytes=None,
                stage_artifacts=(),
                progress={},
                created_at=datetime.now(timezone.utc),
            )

            with repository._write_transaction() as session:
                row = session.get(_ExecutionRow, "prior")
                row.intent_version += 1

            assert not await repository.commit_stage_snapshot_and_handover(
                snapshot,
                ExecutionState.ENDED,
                ExecutionOutcome.INCOMPLETE,
                expected_intent_version=prior.intent_version,
            )
            current = await repository.get_execution("prior", "alice")
            assert current.state is ExecutionState.RUNNING
            assert current.latest_snapshot_id is None
            assert await repository.get_stage_snapshot("snap_stale_version") is None

        asyncio.run(scenario())
    finally:
        repository.close()


def test_stage_snapshot_commit_rejects_stale_source_epoch(tmp_path) -> None:
    """快照必须来自当前持有租约的执行代次。"""
    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'snapshot-stale-epoch.db'}")
    repository.start()
    try:
        async def scenario() -> None:
            await repository.create_execution(
                CreateExecutionCommand("prior", "alice", "prior-request", "p", "long task", 20)
            )
            prior = await repository.claim_execution("prior", "worker", 45)
            assert prior is not None
            snapshot = StageSnapshot(
                snapshot_id="snap_stale_epoch",
                execution_id="prior",
                epoch=prior.epoch - 1,
                intent_version=prior.intent_version,
                trigger_reason="intervention_takeover",
                input_files=(),
                workspace_object_key=None,
                workspace_sha256=None,
                workspace_size_bytes=None,
                stage_artifacts=(),
                progress={},
                created_at=datetime.now(timezone.utc),
            )

            assert not await repository.commit_stage_snapshot_and_handover(
                snapshot,
                ExecutionState.ENDED,
                ExecutionOutcome.INCOMPLETE,
            )
            current = await repository.get_execution("prior", "alice")
            assert current.state is ExecutionState.RUNNING
            assert current.latest_snapshot_id is None
            assert await repository.get_stage_snapshot("snap_stale_epoch") is None

        asyncio.run(scenario())
    finally:
        repository.close()
