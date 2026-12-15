"""Gateway HTTP 验收，验证签名身份、会话隔离与幂等的真实入口。"""

from fastapi.testclient import TestClient
from bootstrap.config import Settings
from bootstrap.gateway import create_app


def settings(tmp_path):
    """每个测试独占会话数据库与签名密钥。"""
    return Settings(
        database_dsn=f"sqlite:///{tmp_path}/gateway.db",
        cookie_secret="test-only-signing-secret-32-characters",
        worker_mode="mock",
    )


def login(client, user):
    """使用公开开发登录入口建立签名 Cookie。"""
    assert client.post("/api/auth/dev-login", json={"user_id": user}).status_code == 200


def test_chat_idempotency_and_user_isolation(tmp_path):
    """重放不生成重复消息，另一用户无法访问会话或执行。"""
    with TestClient(create_app(settings(tmp_path))) as client:
        assert client.get("/api/auth/me").status_code == 401
        login(client, "alice")
        session = client.post("/api/sessions", json={"title": "测试"}).json()[
            "session_id"
        ]
        url = f"/api/sessions/{session}/messages"
        body = {"request_id": "same", "goal": "你好"}
        first = client.post(url, json=body)
        assert first.status_code == 202, first.text
        execution_id = first.json()["execution_id"]
        replay = client.post(url, json=body)
        assert replay.json()["replayed"] is True
        assert client.post(url, json={**body, "goal": "另一个目标"}).status_code == 409
        path = f"/api/executions/{execution_id}"
        assert client.get(path).json()["state"] == "running"
        assert client.get(path).json()["outcome"] == "complete"
        assert client.get(path).json()["outcome"] == "complete"
        detail = client.get(f"/api/sessions/{session}").json()
        assert len(detail["executions"]) == 1
        assert [message["role"] for message in detail["messages"]] == [
            "user",
            "assistant",
        ]
        login(client, "bob")
        assert client.get("/api/sessions").json() == []
        assert client.get(f"/api/sessions/{session}").status_code == 404
        assert client.get(path, headers={"X-User-ID": "alice"}).status_code == 404
        assert client.get(path + "/artifacts/result/download").status_code == 404


def test_startup_recovers_persisted_pending_dispatch(tmp_path):
    from adapters.persistence.repository import SessionRepository
    import hashlib
    import json

    database_dsn = f"sqlite:///{tmp_path}/gateway.db"
    repository = SessionRepository(database_dsn)
    session_id = repository.create_session("alice", "恢复投递")["session_id"]
    body = {"request_id": "pending", "goal": "继续上次的任务", "input_file_ids": []}
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    repository.prepare_dispatch("alice", session_id, body, digest)
    repository.close()

    with TestClient(create_app(settings(tmp_path))) as client:
        login(client, "alice")
        assert client.get("/api/system/status").status_code == 200
        detail = client.get("/api/sessions/" + session_id).json()
        assert detail["session_id"] == session_id
        assert detail["executions"][0]["state"] == "running"


def test_mock_csv_artifact_and_ambiguity(tmp_path):
    """CSV 按逻辑记录追加，运行中禁止下载，产物与服务侧摘要一致。"""
    import hashlib

    with TestClient(create_app(settings(tmp_path))) as client:
        login(client, "alice")
        session = client.post("/api/sessions", json={}).json()["session_id"]
        inputs = [b'id,text\n1,a\n2,"b\nc"\n1,a\n', b"id,text\n3,d\n4,e\n"]
        files = [
            client.post(
                "/api/files", files={"file": ("input.csv", data, "text/csv")}
            ).json()
            for data in inputs
        ]
        url = f"/api/sessions/{session}/messages"
        body = dict(
            request_id="csv",
            goal="按输入顺序追加 CSV，保留重复行和一个表头",
            input_file_ids=[file["file_id"] for file in files],
        )
        receipt = client.post(url, json=body)
        assert receipt.status_code == 202, receipt.text
        path = "/api/executions/" + receipt.json()["execution_id"]
        assert client.get(path + "/artifacts/result/download").status_code == 404
        assert client.get(path).json()["state"] == "running"
        result = client.get(path).json()
        assert result["outcome"] == "complete"
        assert result["verification"]["records"] == 5
        data = client.get(path + "/artifacts/result/download").content
        assert hashlib.sha256(data).hexdigest() == result["artifacts"][0]["sha256"]
        for index, goal in enumerate(["合并它们", "模拟假核验"]):
            failed = client.post(
                url, json={**body, "request_id": str(index), "goal": goal}
            ).json()
            failed_path = "/api/executions/" + failed["execution_id"]
            client.get(failed_path)
            status = client.get(failed_path).json()
            assert status["outcome"] == "failed"
            assert any(
                not check["passed"] for check in status["verification"]["checks"]
            )


def test_signed_cookie_and_cross_session_conflict(tmp_path):
    """伪造 Cookie 失败，同号跨会话不绑定第二个会话。"""
    with TestClient(create_app(settings(tmp_path))) as client:
        login(client, "alice")
        cookie = client.cookies.get("ctxrun_session")
        client.cookies.set(
            "ctxrun_session", cookie[:-1] + ("a" if cookie[-1] != "a" else "b")
        )
        assert client.get("/api/auth/me").status_code == 401
        client.cookies.clear()
        login(client, "alice")
        first = client.post("/api/sessions", json={}).json()["session_id"]
        second = client.post("/api/sessions", json={}).json()["session_id"]
        body = {"request_id": "same", "goal": "你好"}
        assert (
            client.post(f"/api/sessions/{first}/messages", json=body).status_code == 202
        )
        assert (
            client.post(f"/api/sessions/{second}/messages", json=body).status_code
            == 409
        )
        assert client.get(f"/api/sessions/{second}").json()["messages"] == []
        client.post("/api/auth/logout")
        assert client.get("/api/auth/me").status_code == 401


def test_file_ownership_and_limits(tmp_path):
    """上传和提交都经真实 HTTP 入口检查大小和归属。"""
    with TestClient(create_app(settings(tmp_path))) as client:
        login(client, "alice")
        file_id = client.post(
            "/api/files", files={"file": ("a.csv", b"id\n1\n")}
        ).json()["file_id"]
        # 阶段 C 开放 64 MiB 大文件：超过旧 256 KiB 的文件（如 512 KiB）现应上传成功
        medium_up = client.post(
            "/api/files", files={"file": ("medium.csv", b"x" * (512 * 1024))}
        )
        assert medium_up.status_code == 201
        assert medium_up.json()["size_bytes"] == 512 * 1024
        # 超出当前配置上限时仍拦截返回 413 file_too_large
        prev_limit = getattr(client.app.state, "max_upload_bytes", 64 * 1024 * 1024)
        client.app.state.max_upload_bytes = 1024
        try:
            too_large = client.post(
                "/api/files", files={"file": ("too_big.csv", b"x" * 1025)}
            )
            assert too_large.status_code == 413
            assert too_large.json()["detail"] == "file_too_large"
        finally:
            client.app.state.max_upload_bytes = prev_limit
        json_up = client.post(
            "/api/files", files={"file": ("notes.json", b'{"ok": true}')}
        )
        assert json_up.status_code == 201
        session_a = client.post("/api/sessions", json={}).json()["session_id"]
        submit_general = client.post(
            f"/api/sessions/{session_a}/messages",
            json={
                "request_id": "gen-1",
                "goal": "请解析这个 JSON 文件",
                "input_file_ids": [json_up.json()["file_id"]],
            },
        )
        assert submit_general.status_code == 202
        renamed = client.post(
            "/api/files", files={"file": ("renamed.json", b'{"ok": true}')}
        )
        assert renamed.status_code == 201
        assert renamed.json()["file_id"] == json_up.json()["file_id"]
        detail = client.get(f"/api/sessions/{session_a}").json()
        assert detail["messages"][0]["attachments"] == [json_up.json()]
        exec_id_a = submit_general.json()["execution_id"]
        client.get(f"/api/executions/{exec_id_a}")
        general_done = client.get(f"/api/executions/{exec_id_a}").json()
        assert general_done["outcome"] == "complete"
        assert "notes.json" in (general_done["final_answer"] or "")
        login(client, "bob")
        session = client.post("/api/sessions", json={}).json()["session_id"]
        assert (
            client.post(
                f"/api/sessions/{session}/messages",
                json={
                    "request_id": "stolen",
                    "goal": "追加保留重复",
                    "input_file_ids": [file_id],
                },
            ).status_code
            == 404
        )


def test_skill_and_group_proxy_forwards_query_headers_and_identity(tmp_path, monkeypatch):
    """验证技能与群组代理严格取 Cookie 身份、透传 Query/校验和/下载头并绕过代理变量。"""
    import httpx
    from api import skills

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["x_user_id"] = request.headers.get("x-user-id")
        captured["authorization"] = request.headers.get("authorization")
        captured["checksum"] = request.headers.get("x-checksum-sha256")
        if request.url.path == "/groups/my":
            return httpx.Response(200, json=[{"group_id": "g1", "name": "核心组"}])
        return httpx.Response(
            200,
            content=b"zip-bytes",
            headers={
                "Content-Type": "application/zip",
                "Content-Disposition": 'attachment; filename="demo-1.0.0.zip"',
                "X-Skill-Sha256": "abc123",
            },
        )

    real_client = httpx.AsyncClient

    def mock_client(**kwargs):
        assert kwargs["trust_env"] is False
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:1")
    monkeypatch.delenv("SKILL_HUB_URL", raising=False)
    monkeypatch.delenv("SKILL_HUB_TOKEN", raising=False)
    monkeypatch.setenv("CAPABILITY_HUB_URL", "http://capability-hub.local:8012")
    monkeypatch.setenv("CAPABILITY_HUB_TOKEN", "hub-secret")
    monkeypatch.setattr(skills.httpx, "AsyncClient", mock_client)

    with TestClient(create_app(settings(tmp_path))) as client:
        assert client.get("/api/skills").status_code == 401
        login(client, "alice")

        # 伪造的 X-User-Id 请求头会被忽略，始终透传 Cookie 中的 alice，并完整保留 Query 参数
        dl = client.get(
            "/api/skills/s1/versions/1.0.0/download?source=web",
            headers={"X-User-Id": "evil-bob", "X-Checksum-SHA256": "deadbeef"},
        )
        assert dl.status_code == 200
        assert dl.content == b"zip-bytes"
        assert dl.headers["x-skill-sha256"] == "abc123"
        assert captured["x_user_id"] == "alice"
        assert captured["authorization"] == "Bearer hub-secret"
        assert captured["checksum"] == "deadbeef"
        assert captured["url"] == "http://capability-hub.local:8012/skills/s1/versions/1.0.0/download?source=web"

        grp = client.get("/api/groups/my?keyword=ai")
        assert grp.status_code == 200
        assert grp.json() == [{"group_id": "g1", "name": "核心组"}]
        assert captured["url"] == "http://capability-hub.local:8012/groups/my?keyword=ai"


def test_capability_hub_proxy_falls_back_to_legacy_skill_hub_env(tmp_path, monkeypatch):
    """未配置 CAPABILITY_HUB_* 时，代理仍兼容回退读取旧 SKILL_HUB_URL / SKILL_HUB_TOKEN。"""
    import httpx
    from api import skills

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json=[])

    real_client = httpx.AsyncClient

    def mock_client(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.delenv("CAPABILITY_HUB_URL", raising=False)
    monkeypatch.delenv("CAPABILITY_HUB_TOKEN", raising=False)
    monkeypatch.setenv("SKILL_HUB_URL", "http://legacy-skill-hub.local:8012")
    monkeypatch.setenv("SKILL_HUB_TOKEN", "legacy-secret")
    monkeypatch.setattr(skills.httpx, "AsyncClient", mock_client)

    with TestClient(create_app(settings(tmp_path))) as client:
        login(client, "alice")
        resp = client.get("/api/groups/my")
        assert resp.status_code == 200
        assert captured["url"] == "http://legacy-skill-hub.local:8012/groups/my"
        assert captured["authorization"] == "Bearer legacy-secret"


def test_session_message_accepts_phase_c_params_and_syncs_paused_to_ended(tmp_path):
    """Gateway 入口接受 dependencies/authorized_tools/skills 透传，并支持 paused 状态同步到 ended。"""
    import json
    import httpx
    from adapters.worker_http import HttpWorkerClient

    posted_bodies = []
    poll_count = 0

    def handle(request):
        nonlocal poll_count
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json={"paths": {"/v1/executions": {}, "/v1/files": {}}})
        if request.method == "POST" and request.url.path == "/v1/executions":
            posted_bodies.append(json.loads(request.content))
            return httpx.Response(202, json={"execution_id": "exec-p1", "state": "running", "replayed": False})
        if request.method == "GET" and request.url.path == "/v1/executions/exec-p1":
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(
                    200,
                    json={
                        "execution_id": "exec-p1",
                        "state": "paused",
                        "outcome": None,
                        "progress": {"used_model_steps": 1, "max_model_steps": 4},
                        "final_answer": None,
                        "failure_reason": None,
                        "pause_reason": "缺少外部工具权限：web_read",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "execution_id": "exec-p1",
                    "state": "ended",
                    "outcome": "incomplete",
                    "progress": {"used_model_steps": 4, "max_model_steps": 4},
                    "final_answer": None,
                    "failure_reason": "预算用尽，保留阶段分片",
                },
            )
        raise AssertionError(f"unexpected {request.method} {request.url}")

    cfg = settings(tmp_path)
    app = create_app(cfg)
    worker_client = HttpWorkerClient("http://worker", transport=httpx.MockTransport(handle))

    with TestClient(app) as client:
        app.state.worker = worker_client
        app.state.service.worker = worker_client
        login(client, "alice")
        sid = client.post("/api/sessions", json={"title": "阶段C参数"}).json()["session_id"]
        sub = client.post(
            f"/api/sessions/{sid}/messages",
            json={
                "request_id": "req-phase-c",
                "goal": "联网查证并接力",
                "dependencies": ["exec-prev-1"],
                "authorized_tools": ["web_search"],
                "skills": [{"skill_id": "skill-a", "version": "1.0.0"}],
            },
        )
        assert sub.status_code == 202
        assert posted_bodies[0]["dependencies"] == ["exec-prev-1"]
        assert posted_bodies[0]["authorized_tools"] == ["web_search"]
        assert posted_bodies[0]["skills"] == [{"skill_id": "skill-a", "version": "1.0.0"}]

        paused = client.get("/api/executions/exec-p1").json()
        assert paused["state"] == "paused"
        assert paused["pause_reason"] == "缺少外部工具权限：web_read"

        ended = client.get("/api/executions/exec-p1").json()
        assert ended["state"] == "ended"
        assert ended["outcome"] == "incomplete"
