"""测试 Gateway 轨迹事件查询与 SSE 流式代理的鉴权隔离及透传契约。"""

from __future__ import annotations

import asyncio
import httpx
from fastapi.testclient import TestClient

from adapters.worker_http import HttpWorkerClient
from bootstrap.config import Settings
from bootstrap.gateway import create_app


def _make_gateway_app(tmp_path):
    settings = Settings(
        database_dsn=f"sqlite:///{tmp_path / 'gateway_sse.db'}",
        cookie_secret="test-secret-key-for-events-sse-32chars",
        worker_mode="mock",
    )
    return create_app(settings)


def test_gateway_events_and_sse_stream_mock_flow_and_isolation(tmp_path) -> None:
    app = _make_gateway_app(tmp_path)
    with TestClient(app) as client_a, TestClient(app) as client_b:
        assert client_a.post("/api/auth/dev-login", json={"user_id": "alice"}).status_code == 200
        assert client_b.post("/api/auth/dev-login", json={"user_id": "bob"}).status_code == 200

        session_id = client_a.post("/api/sessions", json={"title": "测试轨迹"}).json()["session_id"]
        created = client_a.post(
            f"/api/sessions/{session_id}/messages",
            json={"request_id": "req-gw-sse-1", "goal": "查询知识库清单"},
        )
        assert created.status_code == 202
        exec_id = created.json()["execution_id"]

        # 跨用户访问 events / stream 必须返回 404
        assert client_b.get(f"/api/executions/{exec_id}/events").status_code == 404
        assert client_b.get(f"/api/executions/{exec_id}/stream").status_code == 404

        # 首次事件查询返回初始阶段汇报
        initial_events = client_a.get(f"/api/executions/{exec_id}/events")
        assert initial_events.status_code == 200
        assert len(initial_events.json()["events"]) >= 1

        # SSE 流透明转发 mock 事件并输出终态 execution_state
        with client_a.stream("GET", f"/api/executions/{exec_id}/stream") as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            body = "".join(resp.iter_text())
        assert "event: trace_event" in body
        assert "event: execution_state" in body
        assert '"state": "ended"' in body


def test_http_worker_client_proxies_events_and_stream_headers() -> None:
    captured: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.method, str(request.url), request.headers.get("Last-Event-ID")))
        if request.url.path.endswith("/events"):
            return httpx.Response(
                200,
                json={"execution_id": "exec_1", "events": [{"seq": 2, "title": "查询中"}], "last_seq": 2},
            )
        if request.url.path.endswith("/stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b'id: 2\nevent: trace_event\ndata: {"seq": 2}\n\n',
            )
        return httpx.Response(404)

    async def scenario() -> None:
        client = HttpWorkerClient(
            "http://worker.test",
            transport=httpx.MockTransport(handler),
        )
        try:
            events = await client.events("alice", "exec_1", after_seq=1, limit=50)
            assert events["last_seq"] == 2
            stream = await client.stream("alice", "exec_1", after_seq=1, last_event_id="1")
            chunks = [chunk async for chunk in stream.chunks]
            assert b"event: trace_event" in b"".join(chunks)
            assert captured[1][2] == "1"
        finally:
            await client.close()

    asyncio.run(scenario())
