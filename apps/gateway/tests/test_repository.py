"""短事务并发测试，同时支持显式启用的独立 PostgreSQL 库。"""

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from adapters.persistence.repository import SessionRepository


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_concurrent_receipts_and_terminal_messages(tmp_path, backend):
    """重复受理及终态同步各自只写入一条用户和助手消息。"""
    dsn = f"sqlite:///{tmp_path}/gateway.db"
    if backend == "postgres":
        dsn = os.environ.get("GATEWAY_TEST_POSTGRES_DSN")
        if not dsn:
            pytest.skip("需要独立 Gateway PostgreSQL 测试库")
    repo = SessionRepository(dsn)
    user = "test-" + uuid4().hex
    session = repo.create_session(user, "并发测试")["session_id"]
    body = {"request_id": "same", "goal": "你好"}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    receipt = {"execution_id": str(uuid4()), "state": "running"}
    with ThreadPoolExecutor(max_workers=6) as pool:
        replays = list(
            pool.map(
                lambda _: repo.record(user, session, body, digest, receipt), range(12)
            )
        )
    assert replays.count(False) == 1
    result = {
        "state": "ended",
        "outcome": "complete",
        "final_answer": "已完成",
        "progress": {"used_model_steps": 1, "max_model_steps": 8},
    }
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(
            pool.map(
                lambda _: repo.synchronize(user, receipt["execution_id"], result),
                range(12),
            )
        )
    detail = repo.detail(user, session)
    assert len(detail["executions"]) == 1
    assert [message["role"] for message in detail["messages"]] == ["user", "assistant"]
    repo.close()
