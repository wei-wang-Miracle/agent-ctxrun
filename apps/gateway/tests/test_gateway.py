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
        assert (
            client.post(
                "/api/files", files={"file": ("large.csv", b"x" * (256 * 1024 + 1))}
            ).status_code
            == 413
        )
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
