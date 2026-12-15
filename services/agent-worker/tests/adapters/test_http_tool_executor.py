"""测试 HttpToolRegistryClient 与 HttpRegisteredToolExecutor：DNS/SSRF 拦截、禁重定向、流式限额与写超时不重试。"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from adapters.skills.tool_registry_client import HttpToolRegistryClient
from adapters.tools.http_tool_executor import HttpRegisteredToolExecutor, pin_request_to_ip
from application.ports.tool_registry import RegisteredToolSpec, ToolUnavailableError
from core.capabilities import ExternalErrorKind


def _sample_spec(**overrides) -> RegisteredToolSpec:
    base = dict(
        tool_id="tool_abc123",
        name="query_order",
        display_name="查询订单",
        description="按订单号查询状态",
        status="active",
        http_method="GET",
        url_template="https://api.example.com/v1/orders/{order_id}",
        param_bindings={"order_id": {"in": "path", "required": True}},
        static_headers={"X-Client": "ctxrun"},
        auth_headers={"Authorization": "Bearer secret-header-token"},
        auth_query={"api_key": "secret-query-token"},
        side_effect="read",
        idempotent=True,
        require_confirmation=False,
        timeout_seconds=5.0,
        max_response_bytes=4096,
    )
    base.update(overrides)
    return RegisteredToolSpec(**base)


def test_executor_resolves_dns_and_blocks_private_or_metadata_ip() -> None:
    """注入 dns_resolver 返回内网/元数据 IP 时，零请求发出并拦截。"""
    async def _run() -> None:
        called = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal called
            called += 1
            return httpx.Response(200, text="should not reach")

        for bad_ip in ("127.0.0.1", "169.254.169.254"):
            async def fake_dns(_host: str, _port: int, ip: str = bad_ip) -> list[str]:
                return [ip]

            executor = HttpRegisteredToolExecutor(
                dns_resolver=fake_dns,
                transport=httpx.MockTransport(handler),
            )
            res = await executor.execute(_sample_spec(), {"order_id": "1001"})
            assert res.ok is False
            assert res.error_kind == ExternalErrorKind.UNAUTHORIZED
            assert "SSRF" in res.error_message
            assert "secret-query-token" not in res.preview_url
            assert called == 0

    asyncio.run(_run())


def test_executor_blocks_302_redirect_and_bounds_response_size() -> None:
    """302 重定向不跟随；超 max_response_bytes 流式截断；返回带不可信边界且不含凭据。"""
    async def _run() -> None:
        async def public_dns(_host: str, _port: int) -> list[str]:
            return ["93.184.216.34"]

        # 1. 302 重定向阻断
        redirect_exec = HttpRegisteredToolExecutor(
            dns_resolver=public_dns,
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(302, headers={"Location": "http://127.0.0.1/internal"})
            ),
        )
        r_redir = await redirect_exec.execute(_sample_spec(), {"order_id": "1001"})
        assert r_redir.ok is False
        assert r_redir.status_code == 302
        assert r_redir.error_kind == ExternalErrorKind.UNAUTHORIZED

        # 2. 流式截断 + 不可信定界 + 零凭据泄漏
        big_body = b"A" * 5000
        captured_headers: dict[str, str] = {}
        captured_url = ""

        def big_handler(req: httpx.Request) -> httpx.Response:
            nonlocal captured_url
            captured_url = str(req.url)
            captured_headers.update(dict(req.headers))
            return httpx.Response(200, content=big_body)

        big_exec = HttpRegisteredToolExecutor(
            dns_resolver=public_dns,
            transport=httpx.MockTransport(big_handler),
        )
        res = await big_exec.execute(_sample_spec(max_response_bytes=1024), {"order_id": "1001"})
        assert res.ok is True
        assert res.status_code == 200
        assert res.truncated is True
        assert res.raw_bytes_len == 1024
        assert "不可信外部数据开始" in res.payload
        assert "secret-header-token" not in res.payload
        assert "secret-query-token" not in res.payload
        assert "secret-query-token" not in res.preview_url
        assert captured_headers.get("authorization") == "Bearer secret-header-token"
        assert "api_key=secret-query-token" in captured_url

    asyncio.run(_run())


def test_executor_write_timeout_returns_remote_unknown_without_retry() -> None:
    """非幂等写操作超时仅发 1 次请求并返回 REMOTE_UNKNOWN。"""
    async def _run() -> None:
        attempts = 0

        def timeout_handler(req: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            raise httpx.ReadTimeout("upstream slow", request=req)

        async def public_dns(_host: str, _port: int) -> list[str]:
            return ["93.184.216.34"]

        executor = HttpRegisteredToolExecutor(
            max_transient_retries=3,
            dns_resolver=public_dns,
            transport=httpx.MockTransport(timeout_handler),
        )
        write_spec = _sample_spec(
            http_method="POST",
            side_effect="write",
            idempotent=False,
            require_confirmation=True,
        )
        res = await executor.execute(write_spec, {"order_id": "1001"}, operation_id="op_1")
        assert attempts == 1
        assert res.ok is False
        assert res.error_kind == ExternalErrorKind.REMOTE_UNKNOWN

    asyncio.run(_run())


def test_tool_registry_client_maps_403_404_410() -> None:
    """核验 HttpToolRegistryClient 对 200 与 403/404/410 的映射。"""
    async def _run() -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            tid = req.url.path.split("/")[2]
            if tid == "ok":
                return httpx.Response(
                    200,
                    json={
                        "tool_id": "ok",
                        "name": "order_tool",
                        "display_name": "订单工具",
                        "description": "查订单",
                        "status": "active",
                        "http_method": "GET",
                        "url_template": "https://api.example.com/orders/{order_id}",
                        "parameters_schema_json": {
                            "type": "object",
                            "properties": {"order_id": {"type": "string"}},
                            "required": ["order_id"],
                        },
                        "param_bindings_json": {"order_id": "path"},
                        "static_headers_json": {"Accept": "application/json"},
                        "auth_headers_json": {"Authorization": "Bearer abc"},
                        "auth_query_json": {"k": "v"},
                        "side_effect": "read",
                        "idempotent": True,
                        "require_confirmation": False,
                        "timeout_seconds": 8.0,
                        "max_response_bytes": 8192,
                    },
                )
            if tid == "forbidden":
                return httpx.Response(403, json={"detail": "denied"})
            if tid == "disabled":
                return httpx.Response(410, json={"detail": "disabled"})
            return httpx.Response(404, json={"detail": "missing"})

        client = HttpToolRegistryClient(
            base_url="http://skill-hub.local",
            service_token="svc-tok",
            transport=httpx.MockTransport(handler),
        )
        spec = await client.load_runtime_tool(user_id="alice", tool_id="ok")
        assert spec.tool_id == "ok"
        assert spec.input_schema["required"] == ["order_id"]
        assert spec.param_bindings == {"order_id": "path"}
        assert spec.static_headers == {"Accept": "application/json"}
        assert spec.auth_headers["Authorization"] == "Bearer abc"
        assert spec.auth_query == {"k": "v"}

        for bad_id, expected_code in (("forbidden", 403), ("missing", 404), ("disabled", 410)):
            with pytest.raises(ToolUnavailableError) as exc_info:
                await client.load_runtime_tool(user_id="alice", tool_id=bad_id)
            assert exc_info.value.status_code == expected_code
            assert exc_info.value.is_revoked_or_offline is True

    asyncio.run(_run())


def test_pin_request_to_ip_preserves_host_port_and_sni() -> None:
    """验证真实建连前钉死 IPv4/IPv6 与保留 Host 头及 HTTPS SNI，防止 DNS Rebinding。"""
    u4, h4, sni4 = pin_request_to_ip(
        "https://api.example.com:8443/v1/orders?x=1", "api.example.com", "93.184.216.34"
    )
    assert u4 == "https://93.184.216.34:8443/v1/orders?x=1"
    assert h4 == "api.example.com:8443"
    assert sni4 == b"api.example.com"

    u6, h6, sni6 = pin_request_to_ip(
        "http://api.example.com/v1/ping", "api.example.com", "2606:2800:220:1:248:1893:25c8:1946"
    )
    assert u6 == "http://[2606:2800:220:1:248:1893:25c8:1946]/v1/ping"
    assert h6 == "api.example.com"
    assert sni6 is None
