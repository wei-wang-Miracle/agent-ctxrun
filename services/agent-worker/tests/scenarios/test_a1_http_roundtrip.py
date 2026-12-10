"""
模块定位：A1 端到端运行场景测试。
核心职责：从真实 TCP HTTP 入口贯通配置、OpenAI-compatible 模型协议、执行图、后台触发与业务数据库。
设计边界：模型 HTTP 使用 HTTPX MockTransport，业务数据库使用 SQLite，不连接公网或真实凭据。
"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import httpx
import uvicorn

from adapters.models.factory import create_model_adapter
from bootstrap.composition import create_application
from bootstrap.config import load_config


def _free_port() -> int:
    """申请当前系统可用端口，避免测试与其他本地服务冲突。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_full_a1_flow_over_tcp_with_openai_compatible_mock(tmp_path: Path) -> None:
    """验证实际 TCP API 闭环并检查发往模型端口的 OpenAI-compatible 请求。"""
    captured: list[httpx.Request] = []

    def model_response(request: httpx.Request) -> httpx.Response:
        """记录模型 HTTP 请求并返回符合 Chat Completions 结构的模拟响应。"""
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 1,
                "model": "local-test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "tcp answer"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            },
        )

    model_http = httpx.AsyncClient(transport=httpx.MockTransport(model_response))
    config_path = tmp_path / "worker.yaml"
    config_path.write_text(
        """version: 1
worker: {max_concurrent_executions: 2}
database: {dsn_env: DB_DSN, sqlite_user_id: tcp-user}
model:
  adapter: openai_compatible
  provider: openai_compatible
  base_url: http://private-model.invalid/v1
  name: local-test-model
  api_key_env: MODEL_KEY
budget: {max_model_steps: 3, max_output_tokens: 256}
""",
        encoding="utf-8",
    )
    settings = load_config(
        config_path,
        environ={"DB_DSN": f"sqlite:///{tmp_path / 'worker.db'}", "MODEL_KEY": "local-test-key"},
    )
    app = create_application(settings, model_adapter=create_model_adapter(settings.model, http_async_client=model_http))

    worker_port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=worker_port, log_level="critical", ws="none"))
    worker_thread = threading.Thread(target=server.run, daemon=True)
    worker_thread.start()
    base_url = f"http://127.0.0.1:{worker_port}"
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{base_url}/openapi.json", timeout=0.2, trust_env=False).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.05)
        else:
            raise AssertionError("Agent Worker HTTP 服务未启动")

        headers = {"X-User-ID": "tcp-user"}
        with httpx.Client(base_url=base_url, timeout=3, trust_env=False) as client:
            created = client.post(
                "/v1/executions",
                headers=headers,
                json={"request_id": "tcp-req", "goal": "hello"},
            )
            assert created.status_code == 202
            execution_id = created.json()["execution_id"]

            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                query = client.get(f"/v1/executions/{execution_id}", headers=headers)
                if query.json()["state"] == "ended":
                    break
                time.sleep(0.05)
            assert query.json()["outcome"] == "complete", query.json()
            assert query.json()["final_answer"] == "tcp answer"

            replay = client.post(
                "/v1/executions",
                headers=headers,
                json={"request_id": "tcp-req", "goal": "hello"},
            )
            conflict = client.post(
                "/v1/executions",
                headers=headers,
                json={"request_id": "tcp-req", "goal": "different"},
            )
            assert replay.json()["execution_id"] == execution_id
            assert replay.json()["replayed"] is True
            assert conflict.status_code == 409

        assert len(captured) == 1
        assert captured[0].url.path == "/v1/chat/completions"
        assert captured[0].headers["authorization"] == "Bearer local-test-key"
        last_user = json.loads(captured[0].content)["messages"][-1]
        assert last_user["role"] == "user"
        assert last_user["content"].startswith("hello")
    finally:
        server.should_exit = True
        worker_thread.join(timeout=10)
