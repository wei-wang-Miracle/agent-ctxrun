"""测试纯内核 HTTP Tool 安全规则：URL 模板编码防篡改、鉴权隔离、SSRF IP 校验与权限裁决。"""

from __future__ import annotations

import pytest

from core.http_tool_safety import (
    InvalidToolRequestError,
    UnsafeNetworkTargetError,
    check_registered_tool_authorization,
    parse_registered_tool_token,
    render_safe_http_request,
    validate_target_host_and_ips,
)


def test_render_encodes_path_params_and_blocks_host_tampering() -> None:
    """路径占位符含 ../、@evil.com、?x=1 应被严格编码且不得改变协议与主机。"""
    for malicious in ("../admin", "@evil.com", "123?x=1#frag"):
        rendered = render_safe_http_request(
            method="GET",
            url_template="https://api.example.com/v1/orders/{order_id}/detail",
            param_bindings={"order_id": {"in": "path", "required": True}},
            arguments={"order_id": malicious},
            auth_query={"api_key": "secret-q"},
        )
        assert rendered.preview_url.startswith("https://api.example.com/v1/orders/")
        assert "secret-q" not in rendered.preview_url
        assert "api_key" not in rendered.preview_url
        assert "api_key=secret-q" in rendered.url
        assert "../" not in rendered.preview_url
        assert "?x=1" not in rendered.preview_url


def test_render_blocks_model_overriding_auth_headers_and_crlf() -> None:
    """模型传入 Authorization 试图覆盖 auth_headers 或含 CRLF 均应抛异常，且 preview_url 不含 auth_query。"""
    with pytest.raises(InvalidToolRequestError):
        render_safe_http_request(
            method="POST",
            url_template="https://api.example.com/v1/orders",
            param_bindings={"Authorization": {"in": "header"}},
            arguments={"Authorization": "Bearer evil"},
            auth_headers={"Authorization": "Bearer real-secret"},
        )

    with pytest.raises(InvalidToolRequestError):
        render_safe_http_request(
            method="GET",
            url_template="https://api.example.com/v1/orders",
            param_bindings={"q": {"in": "query"}},
            arguments={"q": "abc\r\nX-Injected: 1"},
        )

    with pytest.raises(InvalidToolRequestError):
        render_safe_http_request(
            method="GET",
            url_template="https://api.example.com/v1/orders",
            param_bindings={"api_key": {"in": "query"}},
            arguments={"api_key": "evil"},
            auth_query={"api_key": "real"},
        )


def test_ssrf_ip_validation_blocks_metadata_always_and_respects_whitelist() -> None:
    """云元数据/链路本地地址即使开私网或加白仍永久拒绝；普通私网需命中白名单或开启私网。"""
    for always_bad in ("169.254.169.254", "fe80::1", "0.0.0.0", "::ffff:169.254.169.254"):
        with pytest.raises(UnsafeNetworkTargetError):
            validate_target_host_and_ips(
                hostname="metadata.local",
                resolved_ips=[always_bad],
                allowed_hosts=["metadata.local", "169.254.0.0/16"],
                allow_private_networks=True,
            )

    for private_ip in ("127.0.0.1", "10.0.0.5", "192.168.1.10", "100.64.0.1"):
        with pytest.raises(UnsafeNetworkTargetError):
            validate_target_host_and_ips(
                hostname="internal.corp.local",
                resolved_ips=[private_ip],
            )
        # 命中 allowed_hosts 或 allow_private_networks=True 时放行
        validate_target_host_and_ips(
            hostname="internal.corp.local",
            resolved_ips=[private_ip],
            allowed_hosts=["*.corp.local"],
            allow_private_networks=False,
        )
        validate_target_host_and_ips(
            hostname="internal.corp.local",
            resolved_ips=[private_ip],
            allow_private_networks=True,
        )

    # 公网 IP 默认放行
    validate_target_host_and_ips(
        hostname="api.example.com",
        resolved_ips=["93.184.216.34"],
    )


def test_registered_tool_authorization_decisions() -> None:
    """验证 parse_registered_tool_token 与四种权限裁决分支。"""
    assert parse_registered_tool_token("tool:tool_123") == "tool_123"
    assert parse_registered_tool_token("web_search") is None

    active_set = frozenset({"tool:tool_123"})
    assert check_registered_tool_authorization("tool_123", active_set, True, True).code == "allowed"
    assert (
        check_registered_tool_authorization("tool_999", active_set, True, True).code
        == "not_authorized_in_execution"
    )
    assert (
        check_registered_tool_authorization("tool_123", active_set, True, False).code
        == "registry_access_revoked"
    )
    assert (
        check_registered_tool_authorization("tool_123", active_set, False, True).code
        == "tool_disabled"
    )


def test_render_supports_skill_hub_string_param_bindings_and_required_schema() -> None:
    """验证 render_safe_http_request 原生支持 skill-hub 字符串形态的 param_bindings_json 与 required 校验。"""
    rendered = render_safe_http_request(
        method="POST",
        url_template="https://api.example.com/v1/orders/{order_id}",
        param_bindings={"order_id": "path", "tag": "query", "amount": "body"},
        parameters_schema={
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "tag": {"type": "string"},
                "amount": {"type": "number"},
            },
            "required": ["order_id", "tag"],
        },
        arguments={"order_id": "ORD 1", "tag": "vip", "amount": 99},
        auth_headers={"Authorization": "Bearer secret"},
        auth_query={"api_key": "q-secret"},
    )
    assert rendered.preview_url == "https://api.example.com/v1/orders/ORD%201?tag=vip"
    assert "api_key=q-secret" in rendered.url
    assert rendered.json_body == {"amount": 99}

    with pytest.raises(InvalidToolRequestError):
        render_safe_http_request(
            method="GET",
            url_template="https://api.example.com/v1/orders/{order_id}",
            param_bindings={"order_id": "path", "tag": "query"},
            parameters_schema={"type": "object", "required": ["order_id", "tag"]},
            arguments={"order_id": "ORD-1"},
        )
