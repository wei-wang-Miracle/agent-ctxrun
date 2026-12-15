"""端到端测试已注册 HTTP Tool（API as Tool）：动态装配、凭据零泄漏、写操作人工确认、防重放、二次复核与 /test-run。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import sqlite3
import time
from typing import Any

from fastapi.testclient import TestClient
import httpx

from adapters.tools.http_tool_executor import HttpRegisteredToolExecutor
from application.ports.model import ModelFinishReason, ModelRole, ModelTurnResult, ToolCallProposal
from application.ports.tool_registry import RegisteredToolSpec, ToolUnavailableError
from bootstrap.composition import create_application
from bootstrap.config import (
    BudgetConfig,
    DatabaseConfig,
    ExternalToolsConfig,
    ModelConfig,
    WorkerConfig,
    WorkerSettings,
)


class _FakeToolRegistry:
    """内存 Tool Registry 桩，支持测试中动态切换 disabled / 撤权。"""

    def __init__(self, specs: dict[str, RegisteredToolSpec]) -> None:
        self.specs = dict(specs)
        self.revoked: set[str] = set()

    async def load_runtime_tool(self, *, user_id: str, tool_id: str) -> RegisteredToolSpec:
        if tool_id in self.revoked:
            raise ToolUnavailableError("访问被撤回", tool_id=tool_id, is_revoked_or_offline=True, status_code=403)
        spec = self.specs.get(tool_id)
        if spec is None:
            raise ToolUnavailableError("工具不存在", tool_id=tool_id, is_revoked_or_offline=True, status_code=404)
        if spec.status == "disabled":
            raise ToolUnavailableError("工具已停用", tool_id=tool_id, is_revoked_or_offline=True, status_code=410)
        return spec

    async def list_runtime_tools(self, *, user_id: str, tool_ids: list[str]) -> dict[str, RegisteredToolSpec]:
        out: dict[str, RegisteredToolSpec] = {}
        for tid in tool_ids:
            out[tid] = await self.load_runtime_tool(user_id=user_id, tool_id=tid)
        return out


class _ScriptedModel:
    """脚本化模型桩：按顺序返回预设的工具调用或文本收尾，并记录每次收到的 tools 与 messages。"""

    def __init__(self, turns: list[ModelTurnResult]) -> None:
        self._turns = list(turns)
        self.seen_tools: list[list[str]] = []
        self.seen_messages: list[list[tuple[str, str]]] = []

    async def generate(self, messages, tools=(), max_output_tokens=None):
        self.seen_tools.append([t.name for t in tools])
        self.seen_messages.append([(m.role.value, m.content or "") for m in messages])
        if self._turns:
            return self._turns.pop(0)
        return ModelTurnResult("默认结束", ModelFinishReason.STOP)


def _make_settings(tmp_path, db_name: str) -> WorkerSettings:
    db_file = tmp_path / db_name
    return WorkerSettings(
        version=1,
        worker=WorkerConfig(max_concurrent_executions=2, drain_timeout_seconds=1.0),
        database=DatabaseConfig(
            dsn_env="TEST_DSN",
            dsn=f"sqlite:///{db_file}",
            sqlite_user_id="alice",
        ),
        model=ModelConfig(
            adapter="openai_compatible",
            provider="openai_compatible",
            base_url="http://mock-model.local",
            name="mock",
            api_key_env="TEST_KEY",
            api_key="dummy-key",
        ),
        external_tools=ExternalToolsConfig(enabled=False, allowed_hosts=[]),
    )


def _wait_state(client: TestClient, execution_id: str, targets: set[str], timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = client.get(f"/v1/executions/{execution_id}", headers={"X-User-ID": "alice"})
        assert resp.status_code == 200
        last = resp.json()
        if last["state"] in targets:
            return last
        time.sleep(0.03)
    raise AssertionError(f"等待状态 {targets} 超时，最后状态: {last}")


def _public_dns(_host: str, _port: int):
    async def _resolve() -> list[str]:
        return ["93.184.216.34"]

    return _resolve()


def test_readonly_registered_tool_e2e_and_secret_non_leakage(tmp_path) -> None:
    """只读注册工具执行成功且库内/消息/响应零凭据泄漏；未授权工具不可见。"""
    read_spec = RegisteredToolSpec(
        tool_id="tool_read01",
        name="get_order",
        display_name="查询订单",
        description="查询订单详情",
        status="active",
        http_method="GET",
        url_template="https://api.example.com/v1/orders/{order_id}",
        input_schema={"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
        param_bindings={"order_id": {"in": "path", "required": True}},
        auth_headers={"Authorization": "Bearer SUPER_SECRET_HEADER_999"},
        auth_query={"api_key": "SUPER_SECRET_QUERY_888"},
        side_effect="read",
        idempotent=True,
        require_confirmation=False,
    )
    unauth_spec = RegisteredToolSpec(
        tool_id="tool_hidden02",
        name="secret_tool",
        display_name="未授权工具",
        description="不应出现",
        status="active",
        http_method="GET",
        url_template="https://api.example.com/secret",
    )
    registry = _FakeToolRegistry({read_spec.tool_id: read_spec, unauth_spec.tool_id: unauth_spec})
    http_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        assert req.headers.get("authorization") == "Bearer SUPER_SECRET_HEADER_999"
        assert "api_key=SUPER_SECRET_QUERY_888" in str(req.url)
        return httpx.Response(200, json={"order_id": "ORD-1", "status": "paid"})

    executor = HttpRegisteredToolExecutor(
        dns_resolver=_public_dns,
        transport=httpx.MockTransport(handler),
    )
    model = _ScriptedModel([
        ModelTurnResult(
            "",
            ModelFinishReason.TOOL_CALLS,
            (ToolCallProposal("call_1", "get_order", {"order_id": "ORD-1"}),),
        ),
        ModelTurnResult("订单 ORD-1 已支付", ModelFinishReason.STOP),
    ])
    settings = _make_settings(tmp_path, "ro.db")
    app = create_application(
        settings,
        model_adapter=model,
        tool_registry=registry,
        http_tool_executor=executor,
    )
    with TestClient(app) as client:
        created = client.post(
            "/v1/executions",
            headers={"X-User-ID": "alice"},
            json={
                "request_id": "req-ro-1",
                "goal": "查询 ORD-1",
                "authorized_tools": ["tool:tool_read01"],
            },
        )
        assert created.status_code == 202
        eid = created.json()["execution_id"]
        done = _wait_state(client, eid, {"ended"})
        assert done["outcome"] == "complete"
        assert "已支付" in (done["final_answer"] or "")
        assert http_calls == 1
        assert "get_order" in model.seen_tools[0]
        assert "secret_tool" not in model.seen_tools[0]

        # 核验返回与 SQLite 全表文本不含凭据明文
        assert "SUPER_SECRET_HEADER_999" not in str(done)
        assert "SUPER_SECRET_QUERY_888" not in str(done)
        conn = sqlite3.connect(str(tmp_path / "ro.db"))
        try:
            for (tbl,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                rows = conn.execute(f"SELECT * FROM {tbl}").fetchall()
                dump = repr(rows)
                assert "SUPER_SECRET_HEADER_999" not in dump
                assert "SUPER_SECRET_QUERY_888" not in dump
        finally:
            conn.close()


def test_write_tool_confirmation_approve_reject_and_replay_guard(tmp_path) -> None:
    """写操作进 paused -> approve 发 1 次请求 -> 重放 409；reject 零请求并告知模型。"""
    write_spec = RegisteredToolSpec(
        tool_id="tool_write01",
        name="cancel_order",
        display_name="取消订单",
        description="取消指定订单",
        status="active",
        http_method="POST",
        url_template="https://api.example.com/v1/orders/{order_id}/cancel",
        input_schema={"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
        param_bindings={"order_id": {"in": "path", "required": True}},
        auth_headers={"Authorization": "Bearer WRITE_HDR_SECRET"},
        auth_query={"token": "WRITE_Q_SECRET"},
        side_effect="write",
        idempotent=False,
        require_confirmation=True,
    )
    registry = _FakeToolRegistry({write_spec.tool_id: write_spec})
    http_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, json={"cancelled": True})

    executor = HttpRegisteredToolExecutor(
        dns_resolver=_public_dns,
        transport=httpx.MockTransport(handler),
    )

    # 场景 A: approve + 重放 409
    model_a = _ScriptedModel([
        ModelTurnResult(
            "",
            ModelFinishReason.TOOL_CALLS,
            (ToolCallProposal("call_w1", "cancel_order", {"order_id": "ORD-9"}),),
        ),
        ModelTurnResult("订单已取消完成", ModelFinishReason.STOP),
    ])
    app_a = create_application(
        _make_settings(tmp_path, "wa.db"),
        model_adapter=model_a,
        tool_registry=registry,
        http_tool_executor=executor,
    )
    with TestClient(app_a) as client:
        eid = client.post(
            "/v1/executions",
            headers={"X-User-ID": "alice"},
            json={"request_id": "req-wa-1", "goal": "取消订单", "authorized_tools": ["tool:tool_write01"]},
        ).json()["execution_id"]
        paused = _wait_state(client, eid, {"paused"})
        conf = paused["pending_confirmation"]
        assert conf is not None
        assert "WRITE_Q_SECRET" not in conf["preview_url"]
        assert "WRITE_HDR_SECRET" not in str(conf)
        assert http_calls == 0

        # 未带 confirm_operation_id 直接 resume 应 409
        bad_resume = client.post(
            f"/v1/executions/{eid}/controls",
            headers={"X-User-ID": "alice"},
            json={"request_id": "ctrl-bad", "action": "resume"},
        )
        assert bad_resume.status_code == 409

        # approve 后精确发 1 次请求
        ok_ctrl = client.post(
            f"/v1/executions/{eid}/controls",
            headers={"X-User-ID": "alice"},
            json={
                "request_id": "ctrl-approve",
                "action": "resume",
                "confirm_operation_id": conf["operation_id"],
                "confirm_decision": "approve",
            },
        )
        assert ok_ctrl.status_code == 202
        ended = _wait_state(client, eid, {"ended"})
        assert ended["outcome"] == "complete"
        assert http_calls == 1

        # 重复提交同 operation_id 返回 409
        replay = client.post(
            f"/v1/executions/{eid}/controls",
            headers={"X-User-ID": "alice"},
            json={
                "request_id": "ctrl-replay",
                "action": "resume",
                "confirm_operation_id": conf["operation_id"],
                "confirm_decision": "approve",
            },
        )
        assert replay.status_code == 409

    # 场景 B: reject -> 零 HTTP 请求
    http_calls = 0
    model_b = _ScriptedModel([
        ModelTurnResult(
            "",
            ModelFinishReason.TOOL_CALLS,
            (ToolCallProposal("call_w2", "cancel_order", {"order_id": "ORD-10"}),),
        ),
        ModelTurnResult("好的，已取消该操作", ModelFinishReason.STOP),
    ])
    app_b = create_application(
        _make_settings(tmp_path, "wb.db"),
        model_adapter=model_b,
        tool_registry=registry,
        http_tool_executor=executor,
    )
    with TestClient(app_b) as client:
        eid = client.post(
            "/v1/executions",
            headers={"X-User-ID": "alice"},
            json={"request_id": "req-wb-1", "goal": "取消 ORD-10", "authorized_tools": ["tool:tool_write01"]},
        ).json()["execution_id"]
        paused = _wait_state(client, eid, {"paused"})
        conf = paused["pending_confirmation"]
        assert conf is not None
        assert (
            client.post(
                f"/v1/executions/{eid}/controls",
                headers={"X-User-ID": "alice"},
                json={
                    "request_id": "ctrl-reject",
                    "action": "resume",
                    "confirm_operation_id": conf["operation_id"],
                    "confirm_decision": "reject",
                },
            ).status_code
            == 202
        )
        ended = _wait_state(client, eid, {"ended"})
        assert ended["outcome"] == "complete"
        assert http_calls == 0


def test_disabled_or_revoked_tool_blocks_even_after_approval(tmp_path) -> None:
    """paused 待确认期间 Tool 置 disabled，批准后二次复核拦停保持 paused 且零 HTTP 请求。"""
    write_spec = RegisteredToolSpec(
        tool_id="tool_dis01",
        name="delete_item",
        display_name="删除条目",
        description="删除",
        status="active",
        http_method="DELETE",
        url_template="https://api.example.com/v1/items/{id}",
        input_schema={"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
        param_bindings={"id": {"in": "path", "required": True}},
        side_effect="write",
        idempotent=False,
        require_confirmation=True,
    )
    registry = _FakeToolRegistry({write_spec.tool_id: write_spec})
    http_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, text="ok")

    executor = HttpRegisteredToolExecutor(dns_resolver=_public_dns, transport=httpx.MockTransport(handler))
    model = _ScriptedModel([
        ModelTurnResult(
            "",
            ModelFinishReason.TOOL_CALLS,
            (ToolCallProposal("call_d1", "delete_item", {"id": "1"}),),
        ),
        ModelTurnResult("不应到达", ModelFinishReason.STOP),
    ])
    app = create_application(
        _make_settings(tmp_path, "dis.db"),
        model_adapter=model,
        tool_registry=registry,
        http_tool_executor=executor,
    )
    with TestClient(app) as client:
        eid = client.post(
            "/v1/executions",
            headers={"X-User-ID": "alice"},
            json={"request_id": "req-dis-1", "goal": "删除 1", "authorized_tools": ["tool:tool_dis01"]},
        ).json()["execution_id"]
        paused = _wait_state(client, eid, {"paused"})
        conf = paused["pending_confirmation"]
        assert conf is not None

        # 暂停期间停用该工具
        registry.specs["tool_dis01"] = replace(write_spec, status="disabled")

        assert (
            client.post(
                f"/v1/executions/{eid}/controls",
                headers={"X-User-ID": "alice"},
                json={
                    "request_id": "ctrl-approve-dis",
                    "action": "resume",
                    "confirm_operation_id": conf["operation_id"],
                    "confirm_decision": "approve",
                },
            ).status_code
            == 202
        )
        time.sleep(0.2)
        after = _wait_state(client, eid, {"paused"})
        assert "停用" in (after["pause_reason"] or "")
        assert http_calls == 0

        # 即使后续重新启用该工具并普通 resume，也不应静默复用已作废的过期批准
        registry.specs["tool_dis01"] = replace(write_spec, status="active")
        assert (
            client.post(
                f"/v1/executions/{eid}/controls",
                headers={"X-User-ID": "alice"},
                json={"request_id": "ctrl-resume-after-reenable", "action": "resume"},
            ).status_code
            == 202
        )
        ended = _wait_state(client, eid, {"ended"})
        assert ended["outcome"] == "complete"
        assert http_calls == 0


def test_same_name_tools_from_different_owners_disambiguated(tmp_path) -> None:
    """同时授权两个同名不同 tool_id 的工具时，确定性消歧并分别路由到各自目标。"""
    t1 = RegisteredToolSpec(
        tool_id="tool_aaa111",
        name="lookup",
        display_name="查询A",
        description="A",
        status="active",
        http_method="GET",
        url_template="https://a.example.com/lookup",
    )
    t2 = RegisteredToolSpec(
        tool_id="tool_bbb222",
        name="lookup",
        display_name="查询B",
        description="B",
        status="active",
        http_method="GET",
        url_template="https://b.example.com/lookup",
    )
    registry = _FakeToolRegistry({t1.tool_id: t1, t2.tool_id: t2})
    hit_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        hit_urls.append(str(req.url))
        return httpx.Response(200, text=f"from {req.url.host}")

    executor = HttpRegisteredToolExecutor(dns_resolver=_public_dns, transport=httpx.MockTransport(handler))
    model = _ScriptedModel([
        ModelTurnResult(
            "",
            ModelFinishReason.TOOL_CALLS,
            (ToolCallProposal("c_both", "lookup__bbb222", {}),),
        ),
        ModelTurnResult("完成", ModelFinishReason.STOP),
    ])
    app = create_application(
        _make_settings(tmp_path, "disamb.db"),
        model_adapter=model,
        tool_registry=registry,
        http_tool_executor=executor,
    )
    with TestClient(app) as client:
        eid = client.post(
            "/v1/executions",
            headers={"X-User-ID": "alice"},
            json={
                "request_id": "req-disamb",
                "goal": "查 B",
                "authorized_tools": ["tool:tool_aaa111", "tool:tool_bbb222"],
            },
        ).json()["execution_id"]
        ended = _wait_state(client, eid, {"ended"})
        assert ended["outcome"] == "complete"
        assert "lookup" in model.seen_tools[0]
        assert "lookup__bbb222" in model.seen_tools[0]
        assert hit_urls == ["https://b.example.com/lookup"]


def test_large_api_response_externalized_and_test_run_endpoint(tmp_path) -> None:
    """超过 12,000 字符响应走头尾预览截断；POST /v1/tools/{id}/test-run 正常返回脱敏试调结果并受 SSRF 拦截。"""
    big_spec = RegisteredToolSpec(
        tool_id="tool_big01",
        name="big_fetch",
        display_name="大数据接口",
        description="返回超长文本",
        status="active",
        http_method="GET",
        url_template="https://api.example.com/big",
        auth_query={"api_key": "BIG_SECRET"},
        max_response_bytes=32768,
    )
    ssrf_spec = RegisteredToolSpec(
        tool_id="tool_ssrf01",
        name="meta_probe",
        display_name="元数据探测",
        description="将被拦截",
        status="active",
        http_method="GET",
        url_template="http://169.254.169.254/latest/meta-data/",
    )
    registry = _FakeToolRegistry({big_spec.tool_id: big_spec, ssrf_spec.tool_id: ssrf_spec})

    async def smart_dns(host: str, _port: int) -> list[str]:
        return ["169.254.169.254"] if "169.254" in host else ["93.184.216.34"]

    executor = HttpRegisteredToolExecutor(
        dns_resolver=smart_dns,
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, text="X" * 16000)),
    )
    model = _ScriptedModel([
        ModelTurnResult("", ModelFinishReason.TOOL_CALLS, (ToolCallProposal("c_big", "big_fetch", {}),)),
        ModelTurnResult("已摘要", ModelFinishReason.STOP),
    ])
    app = create_application(
        _make_settings(tmp_path, "big.db"),
        model_adapter=model,
        tool_registry=registry,
        http_tool_executor=executor,
    )
    with TestClient(app) as client:
        # 1. /test-run 正常脱敏返回
        tr_ok = client.post(
            "/v1/tools/tool_big01/test-run",
            headers={"X-User-ID": "alice"},
            json={"arguments": {}},
        )
        assert tr_ok.status_code == 200
        body = tr_ok.json()
        assert body["ok"] is True
        assert body["status_code"] == 200
        assert "BIG_SECRET" not in body["preview_url"]

        # 2. /test-run SSRF 拦截
        tr_ssrf = client.post(
            "/v1/tools/tool_ssrf01/test-run",
            headers={"X-User-ID": "alice"},
            json={"arguments": {}},
        )
        assert tr_ssrf.status_code == 200
        assert tr_ssrf.json()["ok"] is False
        assert "SSRF" in tr_ssrf.json()["error_message"]

        # 3. 执行图内超 12,000 字符响应被头尾预览截断
        eid = client.post(
            "/v1/executions",
            headers={"X-User-ID": "alice"},
            json={"request_id": "req-big", "goal": "拉取大数据", "authorized_tools": ["tool:tool_big01"]},
        ).json()["execution_id"]
        ended = _wait_state(client, eid, {"ended"})
        assert ended["outcome"] == "complete"
        tool_msgs = [txt for role, txt in model.seen_messages[1] if role == "tool"]
        assert tool_msgs
        assert len(tool_msgs[0]) < 15000


def test_real_skill_hub_contract_roundtrip(tmp_path) -> None:
    """跨服务真实契约联调：真实 Capability Hub create_app <-> HttpToolRegistryClient <-> HttpRegisteredToolExecutor。"""
    import sys
    from pathlib import Path

    hub_src = Path(__file__).resolve().parents[3] / "capability-hub" / "src"
    if str(hub_src) not in sys.path:
        sys.path.insert(0, str(hub_src))

    from adapters.skills.tool_registry_client import HttpToolRegistryClient
    from capability_hub.adapters.persistence.repository import SqlSkillHubRepository
    from capability_hub.bootstrap.composition import create_app as create_hub_app

    class _MemStore:
        def put_bytes(self, key: str, data: bytes) -> None:
            pass

        def get_bytes(self, key: str) -> bytes:
            return b""

        def ping(self) -> bool:
            return True

    hub_repo = SqlSkillHubRepository(f"sqlite:///{tmp_path}/hub.db")
    hub_app = create_hub_app(service_token="cross-svc-tok", repository=hub_repo, object_store=_MemStore())

    with TestClient(hub_app) as hub_client:
        create_resp = hub_client.post(
            "/tools",
            headers={"Authorization": "Bearer cross-svc-tok", "X-User-Id": "alice"},
            json={
                "name": "real_order_query",
                "display_name": "真实契约订单查询",
                "description": "验证跨服务契约字段零漂移",
                "visibility": "private",
                "http_method": "GET",
                "url_template": "https://api.example.com/v1/orders/{order_id}",
                "parameters_schema_json": {
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string"},
                        "region": {"type": "string"},
                    },
                    "required": ["order_id"],
                },
                "param_bindings_json": {"order_id": "path", "region": "query"},
                "static_headers_json": {"Accept": "application/json"},
                "auth_headers_json": {"Authorization": "Bearer REAL_HUB_HDR"},
                "auth_query_json": {"api_key": "REAL_HUB_Q"},
                "side_effect": "read",
                "idempotent": True,
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        tool_id = create_resp.json()["tool_id"]
        assert create_resp.json()["auth_headers_masked"] == {"Authorization": "****"}
        assert "REAL_HUB_HDR" not in create_resp.text
        assert "REAL_HUB_Q" not in create_resp.text

    async def _run_worker_side() -> None:
        reg_client = HttpToolRegistryClient(
            base_url="http://skill-hub.local",
            service_token="cross-svc-tok",
            transport=httpx.ASGITransport(app=hub_app),
        )
        spec = await reg_client.load_runtime_tool(user_id="alice", tool_id=tool_id)
        assert spec.input_schema["required"] == ["order_id"]
        assert spec.param_bindings == {"order_id": "path", "region": "query"}
        assert spec.static_headers == {"Accept": "application/json"}
        assert spec.auth_headers == {"Authorization": "Bearer REAL_HUB_HDR"}
        assert spec.auth_query == {"api_key": "REAL_HUB_Q"}

        seen_req: dict[str, str] = {}

        def upstream(req: httpx.Request) -> httpx.Response:
            seen_req["url"] = str(req.url)
            seen_req["auth"] = req.headers.get("authorization", "")
            seen_req["accept"] = req.headers.get("accept", "")
            return httpx.Response(200, json={"ok": True})

        executor = HttpRegisteredToolExecutor(
            dns_resolver=_public_dns,
            transport=httpx.MockTransport(upstream),
        )
        res = await executor.execute(spec, {"order_id": "ORD-88", "region": "cn"})
        assert res.ok is True
        assert seen_req["auth"] == "Bearer REAL_HUB_HDR"
        assert seen_req["accept"] == "application/json"
        assert "region=cn" in seen_req["url"]
        assert "api_key=REAL_HUB_Q" in seen_req["url"]
        assert "REAL_HUB_Q" not in res.preview_url
        assert res.preview_url == "https://api.example.com/v1/orders/ORD-88?region=cn"

    asyncio.run(_run_worker_side())
    hub_repo.close()
