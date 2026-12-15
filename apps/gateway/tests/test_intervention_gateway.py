"""导向完成介入的 Gateway 受理与投递契约。"""

import asyncio
import hashlib
import json
from threading import Event

import pytest

from adapters.persistence.repository import SessionRepository
from application.chat import ChatService
from ports.worker import WorkerError


class RecordingWorker:
    def __init__(self, repository=None, fail_first=False):
        self.repository = repository
        self.fail_first = fail_first
        self.calls = []

    async def create(self, user_id, body):
        self.calls.append((user_id, body))
        if self.repository:
            pending = self.repository.dispatch_by_request(user_id, body["request_id"])
            assert pending["dispatch_state"] == "pending"
        if self.fail_first and len(self.calls) == 1:
            raise WorkerError(502, "worker_unreachable")
        return {"execution_id": "exec_" + body["request_id"], "state": "running", "replayed": len(self.calls) > 1}

    async def get(self, user_id, execution_id):
        return {"execution_id": execution_id, "state": "running", "outcome": None}

    async def control(self, user_id, execution_id, body):
        return {"execution_id": execution_id, "accepted": True}

    async def status(self):
        return {"connected": True}

    async def upload(self, user_id, filename, data):
        raise NotImplementedError

    async def download(self, user_id, execution_id, artifact_id):
        raise NotImplementedError

    async def close(self):
        return None


class OrderedBlockingWorker(RecordingWorker):
    def __init__(self):
        super().__init__()
        self.first_started = Event()
        self.release_first = Event()

    async def create(self, user_id, body):
        if body["request_id"] == "first":
            self.first_started.set()
            await asyncio.to_thread(self.release_first.wait, 5)
        return await super().create(user_id, body)


class RetryPredecessorWorker(RecordingWorker):
    def __init__(self):
        super().__init__()
        self.predecessor_failures_remaining = 2

    async def create(self, user_id, body):
        if body["request_id"] == "first" and self.predecessor_failures_remaining:
            self.calls.append((user_id, body))
            self.predecessor_failures_remaining -= 1
            raise WorkerError(502, "worker_unreachable")
        return await super().create(user_id, body)


class AcceptedThenLostReceiptWorker(RecordingWorker):
    """模拟 Worker 已提交执行记录，但 Gateway 未收到首次回执。"""

    def __init__(self):
        super().__init__()
        self.accepted_by_request = {}
        self.lose_first_receipt = True

    async def create(self, user_id, body):
        self.calls.append((user_id, body))
        request_id = body["request_id"]
        execution_id = self.accepted_by_request.setdefault(
            request_id, "exec_" + request_id
        )
        if self.lose_first_receipt:
            self.lose_first_receipt = False
            raise WorkerError(502, "worker_unreachable")
        return {
            "execution_id": execution_id,
            "state": "running",
            "replayed": True,
        }


class RecoveringWorker(RecordingWorker):
    def __init__(self):
        super().__init__()
        self.available = False

    async def create(self, user_id, body):
        if not self.available:
            raise WorkerError(502, "worker_unreachable")
        return await super().create(user_id, body)


def test_submit_persists_dispatch_before_worker_and_retries_pending_request(tmp_path):
    repository = SessionRepository(f"sqlite:///{tmp_path}/gateway.db")
    user_id = "alice"
    session_id = repository.create_session(user_id, "导向完成")['session_id']
    worker = RecordingWorker(repository, fail_first=True)
    service = ChatService(repository, worker)
    body = {"request_id": "retry-1", "goal": "继续分析", "input_file_ids": []}

    async def submit_twice():
        with pytest.raises(WorkerError) as error:
            await service.submit(user_id, session_id, body)
        assert error.value.status == 502
        pending = repository.dispatch_by_request(user_id, body["request_id"])
        assert pending["dispatch_state"] == "pending"
        pending_detail = repository.detail(user_id, session_id)
        assert pending_detail["messages"] == [
            {
                "message_id": "pending:retry-1",
                "session_id": session_id,
                "user_id": user_id,
                "role": "user",
                "content": "继续分析",
                "execution_id": None,
                "attachments": [],
                "request_id": "retry-1",
                "dispatch_state": "pending",
                "session_seq": 1,
            }
        ]
        receipt = await service.submit(user_id, session_id, body)
        assert receipt["execution_id"] == "exec_retry-1"
        assert repository.dispatch_by_request(user_id, body["request_id"])["dispatch_state"] == "dispatched"

    asyncio.run(submit_twice())
    assert len(worker.calls) == 2
    assert worker.calls[0][1]["context_execution_ids"] == []
    detail = repository.detail(user_id, session_id)
    assert detail["executions"][0]["session_seq"] == 1
    assert [message["role"] for message in detail["messages"]] == ["user"]
    repository.close()


def test_context_execution_ids_follow_latest_goal_completion_boundary(tmp_path):
    repository = SessionRepository(f"sqlite:///{tmp_path}/gateway.db")
    user_id = "alice"
    session_id = repository.create_session(user_id, "上下文边界")['session_id']

    def accept(request_id, goal):
        body = {"request_id": request_id, "goal": goal}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        return repository.prepare_dispatch(user_id, session_id, body, digest)

    def complete(dispatch, scope):
        body = dispatch["worker_body"]
        receipt = {"execution_id": "exec_" + body["request_id"], "state": "running", "replayed": False}
        repository.finish_dispatch(
            user_id,
            dispatch["request_id"],
            receipt,
            tuple(dispatch["attachments"]),
            session_id,
            dispatch["session_seq"],
            body,
            dispatch["request_digest"],
        )
        repository.synchronize(
            user_id,
            receipt["execution_id"],
            {
                "state": "ended",
                "outcome": "complete",
                "completion_scope": scope,
                "progress": {},
                "final_answer": "已交付",
                "artifacts": [],
            },
        )

    first = accept("goal-1", "分析目标")
    complete(first, "goal_delivery")
    stage = accept("stage-1", "总结阶段")
    assert stage["worker_body"]["context_execution_ids"] == ["exec_goal-1"]
    complete(stage, "stage_delivery")
    continuation = accept("continue-1", "继续")
    assert continuation["worker_body"]["context_execution_ids"] == ["exec_goal-1", "exec_stage-1"]
    complete(continuation, "goal_delivery")
    next_goal = accept("next-1", "新目标")
    assert next_goal["worker_body"]["context_execution_ids"] == ["exec_continue-1"]
    assert [
        row["session_seq"] for row in repository.detail(user_id, session_id)["executions"]
    ] == [1, 2, 3]
    repository.close()


def test_context_execution_ids_are_limited_to_latest_32_candidates(tmp_path):
    repository = SessionRepository(f"sqlite:///{tmp_path}/context-limit.db")
    user_id = "alice"
    session_id = repository.create_session(user_id, "上下文上限")["session_id"]

    for index in range(33):
        request_id = f"prior-{index}"
        body = {"request_id": request_id, "goal": f"前序任务 {index}"}
        digest = hashlib.sha256(
            json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        dispatch = repository.prepare_dispatch(user_id, session_id, body, digest)
        execution_id = f"exec-{index}"
        repository.finish_dispatch(
            user_id,
            request_id,
            {"execution_id": execution_id, "state": "running"},
            tuple(dispatch["attachments"]),
            session_id,
            dispatch["session_seq"],
            body,
            digest,
        )

    body = {"request_id": "current", "goal": "继续当前任务"}
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    dispatch = repository.prepare_dispatch(user_id, session_id, body, digest)
    refreshed = repository.refresh_dispatch_context(user_id, "current")

    expected_context = [f"exec-{index}" for index in range(1, 33)]
    assert dispatch["worker_body"]["context_execution_ids"] == expected_context
    assert refreshed["worker_body"]["context_execution_ids"] == expected_context
    repository.close()


def test_later_dispatch_waits_for_earlier_pending_and_inherits_its_execution(tmp_path):
    repository = SessionRepository(f"sqlite:///{tmp_path}/ordered.db")
    user_id = "alice"
    session_id = repository.create_session(user_id, "连续投递")["session_id"]
    worker = OrderedBlockingWorker()
    service = ChatService(repository, worker)
    first_body = {"request_id": "first", "goal": "开始目标", "input_file_ids": []}
    second_body = {"request_id": "second", "goal": "继续目标", "input_file_ids": []}

    async def submit_concurrently():
        first = asyncio.create_task(service.submit(user_id, session_id, first_body))
        started = await asyncio.to_thread(worker.first_started.wait, 2)
        assert started
        second = asyncio.create_task(service.submit(user_id, session_id, second_body))
        await asyncio.sleep(0.05)
        calls_before_release = [body["request_id"] for _, body in worker.calls]
        worker.release_first.set()
        first_receipt, second_receipt = await asyncio.gather(first, second)
        return calls_before_release, first_receipt, second_receipt

    calls_before_release, first_receipt, second_receipt = asyncio.run(submit_concurrently())
    assert calls_before_release == []
    assert [body["request_id"] for _, body in worker.calls] == ["first", "second"]
    assert worker.calls[1][1]["context_execution_ids"] == [first_receipt["execution_id"]]
    assert first_receipt["execution_id"] == "exec_first"
    assert second_receipt["execution_id"] == "exec_second"
    assert first_receipt["replayed"] is False
    assert [
        row["session_seq"] for row in repository.detail(user_id, session_id)["executions"]
    ] == [1, 2]
    repository.close()


def test_later_dispatch_refreshes_context_after_retrying_pending_predecessor(tmp_path):
    repository = SessionRepository(f"sqlite:///{tmp_path}/ordered-retry.db")
    user_id = "alice"
    session_id = repository.create_session(user_id, "连续投递重试")["session_id"]
    worker = OrderedBlockingWorker()
    worker.fail_first = True
    service = ChatService(repository, worker)
    first_body = {"request_id": "first", "goal": "开始目标", "input_file_ids": []}
    second_body = {"request_id": "second", "goal": "继续目标", "input_file_ids": []}

    async def submit_concurrently():
        first = asyncio.create_task(service.submit(user_id, session_id, first_body))
        started = await asyncio.to_thread(worker.first_started.wait, 2)
        assert started
        second = asyncio.create_task(service.submit(user_id, session_id, second_body))
        await asyncio.sleep(0.05)
        worker.release_first.set()
        first_result, second_result = await asyncio.gather(
            first, second, return_exceptions=True
        )
        return first_result, second_result

    first_result, second_result = asyncio.run(submit_concurrently())
    assert isinstance(first_result, WorkerError)
    assert second_result["execution_id"] == "exec_second"
    assert [body["request_id"] for _, body in worker.calls] == [
        "first", "first", "second"
    ]
    assert worker.calls[2][1]["context_execution_ids"] == ["exec_first"]
    assert repository.dispatch_by_request(user_id, "first")["dispatch_state"] == "dispatched"
    repository.close()


def test_recovery_preserves_pending_predecessors_and_dispatches_in_sequence(tmp_path):
    repository = SessionRepository(f"sqlite:///{tmp_path}/recovery-order.db")
    user_id = "alice"
    session_id = repository.create_session(user_id, "恢复投递顺序")["session_id"]
    worker = RetryPredecessorWorker()
    service = ChatService(repository, worker)
    first_body = {"request_id": "first", "goal": "开始目标", "input_file_ids": []}
    second_body = {"request_id": "second", "goal": "继续目标", "input_file_ids": []}

    async def leave_both_pending():
        with pytest.raises(WorkerError):
            await service.submit(user_id, session_id, first_body)
        pending_result = await service.submit(user_id, session_id, second_body)
        assert pending_result == {"execution_id": None, "state": "pending", "replayed": True}

    asyncio.run(leave_both_pending())
    saved_second = repository.dispatch_by_request(user_id, "second")
    assert saved_second["pending_predecessor_request_ids"] == ["first"]
    assert [body["request_id"] for _, body in worker.calls] == ["first", "first"]

    asyncio.run(ChatService(repository, worker).recover_pending(user_id, session_id))

    assert [body["request_id"] for _, body in worker.calls] == [
        "first", "first", "first", "second"
    ]
    assert worker.calls[-1][1]["context_execution_ids"] == ["exec_first"]
    assert repository.dispatch_by_request(user_id, "first")["dispatch_state"] == "dispatched"
    assert repository.dispatch_by_request(user_id, "second")["dispatch_state"] == "dispatched"
    repository.close()


def test_recovery_after_lost_worker_receipt_reuses_execution_and_projects_once(tmp_path):
    repository_dsn = f"sqlite:///{tmp_path}/lost-receipt.db"
    repository = SessionRepository(repository_dsn)
    user_id = "alice"
    session_id = repository.create_session(user_id, "回执丢失恢复")["session_id"]
    worker = AcceptedThenLostReceiptWorker()
    body = {"request_id": "ambiguous-ack", "goal": "继续任务", "input_file_ids": []}

    async def submit_before_restart():
        with pytest.raises(WorkerError):
            await ChatService(repository, worker).submit(user_id, session_id, body)

    asyncio.run(submit_before_restart())
    assert repository.dispatch_by_request(user_id, body["request_id"])["dispatch_state"] == "pending"
    assert worker.accepted_by_request[body["request_id"]] == "exec_ambiguous-ack"

    repository.close()
    recovered_repository = SessionRepository(repository_dsn)

    asyncio.run(ChatService(recovered_repository, worker).recover_pending(user_id, session_id))

    saved = recovered_repository.dispatch_by_request(user_id, body["request_id"])
    detail = recovered_repository.detail(user_id, session_id)
    assert saved["dispatch_state"] == "dispatched"
    assert saved["execution_id"] == "exec_ambiguous-ack"
    assert [row["execution_id"] for row in detail["executions"]] == ["exec_ambiguous-ack"]
    assert [message["role"] for message in detail["messages"]] == ["user"]
    assert len(worker.calls) == 2
    assert worker.calls[0][1]["request_id"] == worker.calls[1][1]["request_id"]
    recovered_repository.close()


def test_concurrent_same_request_allocates_one_sequence_and_one_execution(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    repository = SessionRepository(f"sqlite:///{tmp_path}/concurrent.db")
    user_id = "alice"
    session_id = repository.create_session(user_id, "并发提交")["session_id"]
    body = {"request_id": "same", "goal": "继续", "input_file_ids": []}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _: repository.prepare_dispatch(user_id, session_id, body, digest),
            range(8),
        ))

    assert {result["session_seq"] for result in results} == {1}
    pending_messages = repository.detail(user_id, session_id)["messages"]
    assert len(pending_messages) == 1
    assert pending_messages[0]["dispatch_state"] == "pending"
    assert pending_messages[0]["session_seq"] == 1
    assert repository.detail(user_id, session_id)["executions"] == []

    dispatch = results[0]
    receipt = {"execution_id": "exec-one", "state": "running"}
    repository.finish_dispatch(
        user_id, body["request_id"], receipt, (), session_id,
        dispatch["session_seq"], dispatch["worker_body"], digest,
    )
    repository.synchronize(user_id, "exec-one", {
        "state": "running", "progress": {"used_model_steps": 8, "max_model_steps": 10},
        "artifacts": [],
    })
    replayed_receipt = {"execution_id": "exec-one", "state": "running", "progress": {"used_model_steps": 0, "max_model_steps": 10}}
    repository.finish_dispatch(
        user_id, body["request_id"], replayed_receipt, (), session_id,
        dispatch["session_seq"], dispatch["worker_body"], digest,
    )
    projection = repository.get(user_id, "exec-one")
    assert projection["progress"]["used_model_steps"] == 8
    assert len(repository.detail(user_id, session_id)["messages"]) == 1
    repository.close()


def test_v1_migration_backfills_legacy_execution_sequences(tmp_path):
    from sqlalchemy import create_engine, text

    database_path = tmp_path / "legacy.db"
    engine = create_engine(f"sqlite:///{database_path}")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE sys_schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT)")
        connection.exec_driver_sql("INSERT INTO sys_schema_migrations VALUES (1, 'old')")
        connection.exec_driver_sql("CREATE TABLE chat_sessions (session_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL, created_at TEXT, updated_at TEXT)")
        connection.exec_driver_sql("CREATE TABLE chat_messages (message_id TEXT PRIMARY KEY, session_id TEXT, user_id TEXT, role TEXT, content TEXT, execution_id TEXT, attachments_json TEXT, created_at TEXT)")
        connection.exec_driver_sql("CREATE TABLE chat_executions (execution_id TEXT PRIMARY KEY, session_id TEXT, user_id TEXT NOT NULL, request_id TEXT NOT NULL, goal TEXT, request_digest TEXT, state TEXT, outcome TEXT, used_model_steps INTEGER, max_model_steps INTEGER, final_answer TEXT, failure_reason TEXT, artifacts_json TEXT, verification_json TEXT, is_replayed INTEGER, created_at TEXT, updated_at TEXT, UNIQUE(user_id, request_id))")
        connection.exec_driver_sql("CREATE TABLE chat_uploads (user_id TEXT NOT NULL, file_id TEXT NOT NULL, file_metadata TEXT NOT NULL, PRIMARY KEY(user_id, file_id))")
        connection.exec_driver_sql("INSERT INTO chat_sessions VALUES ('s1', 'alice', 'legacy', '1', '1')")
        connection.exec_driver_sql("INSERT INTO chat_executions (execution_id, session_id, user_id, request_id, goal, state, created_at) VALUES ('e2', 's1', 'alice', 'r2', 'two', 'ended', '2025-02'), ('e1', 's1', 'alice', 'r1', 'one', 'ended', '2025-01')")
    engine.dispose()

    repository = SessionRepository(f"sqlite:///{database_path}")
    detail = repository.detail("alice", "s1")
    assert [(row["execution_id"], row["session_seq"]) for row in detail["executions"]] == [("e1", 1), ("e2", 2)]
    assert repository.create_session("alice", "new") ["last_seq"] == 0
    with repository.engine.connect() as connection:
        assert connection.execute(text("SELECT MAX(version) FROM sys_schema_migrations")).scalar_one() == 3
    repository.close()


def test_session_detail_retries_pending_dispatch_and_replaces_placeholder(tmp_path):
    from fastapi.testclient import TestClient
    from bootstrap.config import Settings
    from bootstrap.gateway import create_app

    database_dsn = f"sqlite:///{tmp_path}/detail-recovery.db"
    repository = SessionRepository(database_dsn)
    session_id = repository.create_session("alice", "恢复中") ["session_id"]
    body = {"request_id": "detail-retry", "goal": "继续任务", "input_file_ids": []}
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    repository.prepare_dispatch("alice", session_id, body, digest)
    repository.close()

    worker = RecoveringWorker()
    settings = Settings(
        database_dsn=database_dsn,
        cookie_secret="test-only-signing-secret-32-characters",
        worker_mode="mock",
    )
    with TestClient(create_app(settings, worker)) as client:
        client.post("/api/auth/dev-login", json={"user_id": "alice"})
        url = f"/api/sessions/{session_id}"
        pending = client.get(url).json()
        assert pending["messages"][0]["dispatch_state"] == "pending"
        assert pending["messages"][0]["content"] == "继续任务"
        assert pending["executions"] == []

        worker.available = True
        recovered = client.get(url).json()
        assert recovered["messages"][0]["execution_id"] == "exec_detail-retry"
        assert recovered["messages"][0]["content"] == "继续任务"
        assert "dispatch_state" not in recovered["messages"][0]
        assert [row["execution_id"] for row in recovered["executions"]] == [
            "exec_detail-retry"
        ]


def test_download_syncs_stage_artifact_when_local_projection_is_stale(tmp_path):
    from ports.worker import Download

    class StageSyncWorker(RecordingWorker):
        async def get(self, user_id, execution_id):
            return {
                "execution_id": execution_id,
                "state": "paused",
                "outcome": None,
                "progress": {"used_model_steps": 2, "max_model_steps": 8},
                "artifacts": [
                    {
                        "artifact_id": "stage_0",
                        "filename": "notes.md",
                        "object_key": "stage/notes.md",
                        "sha256": "a" * 64,
                        "size_bytes": 11,
                        "artifact_kind": "stage",
                        "is_verified": False,
                    }
                ],
            }

        async def download(self, user_id, execution_id, artifact_id):
            async def chunks():
                yield b"stage-notes"

            return Download(chunks(), "text/markdown")

    repository = SessionRepository(f"sqlite:///{tmp_path}/stage-download.db")
    user_id = "alice"
    session_id = repository.create_session(user_id, "阶段下载同步")["session_id"]
    service = ChatService(repository, StageSyncWorker())

    async def run_flow():
        created = await service.submit(user_id, session_id, {"request_id": "r-stage", "goal": "分析", "input_file_ids": []})
        matched, stream = await service.download(user_id, created["execution_id"], "stage_0")
        body = b"".join([chunk async for chunk in stream.chunks])
        return matched, body

    matched, body = asyncio.run(run_flow())
    assert matched["filename"] == "notes.md"
    assert body == b"stage-notes"
    repository.close()
