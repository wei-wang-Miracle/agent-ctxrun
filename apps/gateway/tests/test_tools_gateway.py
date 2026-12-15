"""验证 Gateway 代理 /api/tools*、转发 /api/tools/{id}/test-run 至 Worker，以及透传写确认控制字段。"""

from __future__ import annotations

import httpx
from fastapi.testclient import TestClient

from bootstrap.config import Settings
from bootstrap.gateway import create_app


def _settings(tmp_path) -> Settings:
    return Settings(
        database_dsn=f"sqlite:///{tmp_path}/gateway.db",
        cookie_secret="test-only-signing-secret-32-characters",
        worker_mode="mock",
    )


def _login(client: TestClient, user_id: str = "alice") -> None:
    res = client.post("/api/auth/dev-login", json={"user_id": user_id})
    assert res.status_code == 200


def test_gateway_proxies_tools_crud_with_cookie_user_and_strips_forged_header(tmp_path, monkeypatch) -> None:
    """Cookie 验签后转发 /api/tools* 至 Capability Hub，并剥离客户端伪造的 X-User-Id。"""
    seen: list[tuple[str, str, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, req.headers.get("x-user-id")))
        return httpx.Response(200, json={"items": []})

    monkeypatch.delenv("SKILL_HUB_URL", raising=False)
    monkeypatch.delenv("SKILL_HUB_TOKEN", raising=False)
    monkeypatch.setenv("CAPABILITY_HUB_URL", "http://capability-hub.local")
    monkeypatch.setenv("CAPABILITY_HUB_TOKEN", "hub-svc-token")
    orig_client = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)

    with TestClient(create_app(_settings(tmp_path))) as client:
        assert client.get("/api/tools").status_code == 401
        _login(client, "alice")
        resp = client.get("/api/tools", headers={"X-User-Id": "evil-spoof"})
        assert resp.status_code == 200
        assert seen == [("GET", "/tools", "alice")]

        # 浏览器严禁经由 Gateway 访问 /runtime-spec 明文凭据端点
        blocked = client.get("/api/tools/tool_secret_1/runtime-spec")
        assert blocked.status_code == 404
        assert seen == [("GET", "/tools", "alice")]


def test_gateway_forwards_test_run_to_worker_and_supports_mock_mode(tmp_path) -> None:
    """POST /api/tools/{id}/test-run 走 Worker 适配器而非直接回落到 Capability Hub。"""
    with TestClient(create_app(_settings(tmp_path))) as client:
        _login(client, "alice")
        resp = client.post("/api/tools/tool_demo1/test-run", json={"arguments": {"id": "42"}})
        assert resp.status_code == 200
        body = resp.json()
        assert body["tool_id"] == "tool_demo1"
        assert body["ok"] is True
        assert "42" in body["payload"]


def test_gateway_forwards_authorized_tools_and_confirmation_controls(tmp_path) -> None:
    """会话发消息透传 tool:<tool_id>；控制接口支持 confirm_operation_id + confirm_decision。"""
    with TestClient(create_app(_settings(tmp_path))) as client:
        _login(client, "alice")
        sess = client.post("/api/sessions", json={"title": "tool test"}).json()
        sid = sess["session_id"]
        msg = client.post(
            f"/api/sessions/{sid}/messages",
            json={
                "request_id": "req-g-1",
                "goal": "调用注册工具",
                "authorized_tools": ["tool:tool_demo1"],
            },
        )
        assert msg.status_code == 202
        eid = msg.json()["execution_id"]

        bad = client.post(
            f"/api/executions/{eid}/controls",
            json={
                "request_id": "ctrl-bad",
                "action": "resume",
                "confirm_operation_id": "op_1",
                "confirm_decision": "maybe",
            },
        )
        assert bad.status_code == 422


def test_gateway_persists_pending_confirmation_in_session_detail(tmp_path) -> None:
    """验证 Worker 返回 pending_confirmation 后，Gateway 在 GET /sessions/{id} 投影中持久化透传并在审批后清空。"""
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        _login(client, "alice")
        sid = client.post("/api/sessions", json={"title": "confirm test"}).json()["session_id"]
        msg = client.post(
            f"/api/sessions/{sid}/messages",
            json={"request_id": "req-conf-1", "goal": "执行写工具", "authorized_tools": ["tool:tool_w1"]},
        )
        assert msg.status_code == 202
        eid = msg.json()["execution_id"]

        # 在 Mock Worker 中模拟执行进入 paused 且带 pending_confirmation
        record = app.state.worker.executions[eid]
        record["result"].update(
            state="paused",
            outcome=None,
            pause_reason="等待确认写操作",
            pending_confirmation={
                "operation_id": "op_mock_1",
                "tool_id": "tool_w1",
                "tool_name": "cancel_order",
                "display_name": "取消订单",
                "method": "POST",
                "preview_url": "https://api.example.com/orders/1/cancel",
                "arguments": {"order_id": "1"},
                "side_effect": "write",
                "summary": "POST https://api.example.com/orders/1/cancel",
            },
        )

        # 先同步 GET /executions/{eid}，再校验 GET /sessions/{sid} 投影包含 pending_confirmation
        exec_resp = client.get(f"/api/executions/{eid}")
        assert exec_resp.status_code == 200
        assert exec_resp.json()["pending_confirmation"]["operation_id"] == "op_mock_1"

        sess_detail = client.get(f"/api/sessions/{sid}").json()
        proj = next(e for e in sess_detail["executions"] if e["execution_id"] == eid)
        assert proj["pending_confirmation"]["operation_id"] == "op_mock_1"

        # 拒绝后 pending_confirmation 应被清空
        ctrl = client.post(
            f"/api/executions/{eid}/controls",
            json={
                "request_id": "ctrl-rej-1",
                "action": "resume",
                "confirm_operation_id": "op_mock_1",
                "confirm_decision": "reject",
            },
        )
        assert ctrl.status_code == 202
        after_detail = client.get(f"/api/sessions/{sid}").json()
        after_proj = next(e for e in after_detail["executions"] if e["execution_id"] == eid)
        assert after_proj["pending_confirmation"] is None
