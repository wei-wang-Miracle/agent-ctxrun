"""
模块定位：洋葱架构 core 层 —— 已注册 HTTP Tool 的权限裁决、URL 模板安全渲染与 SSRF IP/域名校验规则。
核心职责：
    1. 解析 `tool:<tool_id>` 授权令牌并裁决运行时工具是否允许执行；
    2. 严格编码展开 URL 路径占位符、组装 query/header/body，确保模型参数无法篡改 Host/Scheme、注入 CRLF 或覆盖鉴权头，并生成绝不含 `auth_query` 的 `preview_url`；
    3. 校验目标域名与 DNS 解析后的全部 IP，永久阻断云元数据与链路本地地址，按配置白名单控制内网访问。
设计边界：纯标准库规则计算，零外部依赖，不发起网络请求或 DNS 查询。
"""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import re
from typing import Any, Mapping, Sequence
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

REGISTERED_TOOL_PREFIX = "tool:"
_PATH_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")
_ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})

# 无论 allow_private_networks 或 allowed_hosts 如何配置，以下网段永久禁止访问
_ALWAYS_BLOCKED_NETWORKS = (
    ipaddress.ip_network("169.254.0.0/16"),  # IPv4 链路本地 / 云元数据 (169.254.169.254)
    ipaddress.ip_network("0.0.0.0/8"),  # 未指定/本机广播语义
    ipaddress.ip_network("fe80::/10"),  # IPv6 链路本地
    ipaddress.ip_network("::/128"),  # IPv6 未指定地址
)
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


class InvalidToolRequestError(ValueError):
    """Tool 请求模板或运行时参数不合法时抛出。"""


class UnsafeNetworkTargetError(ValueError):
    """目标主机名或解析后的 IP 命中 SSRF 拦截规则时抛出。"""


@dataclass(frozen=True, slots=True)
class RegisteredToolAuthDecision:
    """派发已注册 Tool 前的运行时授权裁决结果。"""

    is_allowed: bool
    code: str
    reason: str = ""


@dataclass(frozen=True, slots=True)
class RenderedHttpRequest:
    """安全渲染后的 HTTP 请求要素；`preview_url` 永远剥离 `auth_query`。"""

    method: str
    url: str
    preview_url: str
    query_params: dict[str, str]
    headers: dict[str, str]
    json_body: dict[str, Any] | None


def parse_registered_tool_token(token: str) -> str | None:
    """解析 `tool:<tool_id>` 令牌；非已注册工具令牌返回 None。"""
    if not isinstance(token, str) or not token.startswith(REGISTERED_TOOL_PREFIX):
        return None
    tool_id = token[len(REGISTERED_TOOL_PREFIX) :].strip()
    return tool_id or None


def check_registered_tool_authorization(
    tool_id: str,
    active_authorized_tools: frozenset[str],
    is_tool_active: bool,
    has_registry_access: bool,
) -> RegisteredToolAuthDecision:
    """在真正派发或恢复前实时核验会话授权、注册中心可见权与工具启用状态。"""
    token = f"{REGISTERED_TOOL_PREFIX}{tool_id}"
    if token not in active_authorized_tools:
        return RegisteredToolAuthDecision(
            is_allowed=False,
            code="not_authorized_in_execution",
            reason=f"当前会话未授权工具 {tool_id}",
        )
    if not has_registry_access:
        return RegisteredToolAuthDecision(
            is_allowed=False,
            code="registry_access_revoked",
            reason=f"调用方已失去工具 {tool_id} 的注册中心调用权",
        )
    if not is_tool_active:
        return RegisteredToolAuthDecision(
            is_allowed=False,
            code="tool_disabled",
            reason=f"工具 {tool_id} 已被停用",
        )
    return RegisteredToolAuthDecision(is_allowed=True, code="allowed")


def _check_no_crlf(label: str, text: str) -> None:
    if any(ch in text for ch in ("\r", "\n", "\x00")):
        raise InvalidToolRequestError(f"{label} 包含非法换行或空字符")


def _coerce_scalar_str(name: str, value: Any) -> str:
    if value is None or isinstance(value, (dict, list, tuple, set)):
        raise InvalidToolRequestError(f"参数 {name} 必须为标量值")
    if isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = str(value)
    _check_no_crlf(f"参数 {name}", text)
    return text


def render_safe_http_request(
    *,
    method: str,
    url_template: str,
    param_bindings: Mapping[str, str | Mapping[str, Any]] | None,
    arguments: Mapping[str, Any] | None,
    parameters_schema: Mapping[str, Any] | None = None,
    static_headers: Mapping[str, str] | None = None,
    auth_headers: Mapping[str, str] | None = None,
    auth_query: Mapping[str, str] | None = None,
) -> RenderedHttpRequest:
    """
    功能：按契约绑定规则安全展开 URL 模板与请求参数。
    安全保证：
        1. 路径占位符严格百分号编码，且展开前后 scheme/netloc 必须完全一致；
        2. 模型传入参数与静态头严禁包含 CRLF 或覆盖 `auth_headers` / `auth_query` / `Host`；
        3. `preview_url` 永远不包含 `auth_query`，供确认弹窗与日志脱敏展示。
    """
    norm_method = str(method or "").strip().upper()
    if norm_method not in _ALLOWED_METHODS:
        raise InvalidToolRequestError(f"不支持的 HTTP 方法: {method}")

    if not isinstance(url_template, str) or not url_template.strip():
        raise InvalidToolRequestError("url_template 不能为空")
    _check_no_crlf("url_template", url_template)

    try:
        base_parsed = urlsplit(url_template.strip())
        _ = base_parsed.port
    except ValueError as exc:
        raise InvalidToolRequestError(f"url_template 非法: {exc}") from exc

    if base_parsed.scheme.lower() not in {"http", "https"} or not base_parsed.netloc or not base_parsed.hostname:
        raise InvalidToolRequestError("url_template 必须包含合法的 http/https scheme 与 host")
    if "{" in base_parsed.netloc or "}" in base_parsed.netloc:
        raise InvalidToolRequestError("url_template 主机段禁止包含占位符")

    args = dict(arguments or {})
    bindings = dict(param_bindings or {})

    # 1. 严格编码展开路径占位符
    def _replace_path(match: re.Match[str]) -> str:
        param_name = match.group(1)
        if param_name not in args or args[param_name] is None:
            raise InvalidToolRequestError(f"缺少必填路径参数: {param_name}")
        encoded = quote(_coerce_scalar_str(param_name, args[param_name]), safe="")
        return encoded

    rendered_path = _PATH_PLACEHOLDER_RE.sub(_replace_path, base_parsed.path)
    if "{" in rendered_path or "}" in rendered_path:
        raise InvalidToolRequestError("url_template 存在未展开的占位符")

    rendered_base_url = urlunsplit(
        (base_parsed.scheme, base_parsed.netloc, rendered_path, base_parsed.query, "")
    )
    final_parsed = urlsplit(rendered_base_url)
    if (
        final_parsed.scheme.lower() != base_parsed.scheme.lower()
        or final_parsed.netloc != base_parsed.netloc
    ):
        raise InvalidToolRequestError("展开后的 URL 发生协议或主机篡改")

    # 2. 组装鉴权与业务请求头（禁止覆盖 auth_headers 或 Host）
    resolved_auth_headers = {str(k): str(v) for k, v in (auth_headers or {}).items()}
    for k, v in resolved_auth_headers.items():
        _check_no_crlf(f"auth_header {k}", k)
        _check_no_crlf(f"auth_header {k}", v)
    auth_header_lower = {k.lower() for k in resolved_auth_headers}

    headers: dict[str, str] = {}
    for k, v in (static_headers or {}).items():
        sk, sv = str(k), str(v)
        _check_no_crlf(f"static_header {sk}", sk)
        _check_no_crlf(f"static_header {sk}", sv)
        if sk.lower() == "host" or sk.lower() in auth_header_lower:
            raise InvalidToolRequestError(f"static_headers 不允许覆盖受保护请求头: {sk}")
        headers[sk] = sv

    # 3. 分类分发参数到 query / header / body（同时支持 skill-hub 字符串契约与字典形态）
    path_placeholders = set(_PATH_PLACEHOLDER_RE.findall(base_parsed.path))
    schema_required = set((parameters_schema or {}).get("required") or ())
    query_params: dict[str, str] = {}
    json_body: dict[str, Any] = {}

    for param_name, spec in bindings.items():
        if isinstance(spec, str):
            location = spec.strip().lower() or "query"
            field_name = param_name
            required = param_name in schema_required
        elif isinstance(spec, Mapping):
            location = str(spec.get("in") or "query").strip().lower()
            field_name = str(spec.get("name") or param_name).strip()
            required = bool(spec.get("required", param_name in schema_required))
        else:
            raise InvalidToolRequestError(f"参数绑定 {param_name} 类型非法")
        has_val = param_name in args and args[param_name] is not None
        if not has_val:
            if required and location != "path":
                raise InvalidToolRequestError(f"缺少必填参数: {param_name}")
            continue
        val = args[param_name]
        if location == "path":
            continue
        if location == "query":
            query_params[field_name] = _coerce_scalar_str(param_name, val)
        elif location == "header":
            _check_no_crlf(f"header {field_name}", field_name)
            if field_name.lower() == "host" or field_name.lower() in auth_header_lower:
                raise InvalidToolRequestError(f"参数禁止覆盖受保护请求头: {field_name}")
            headers[field_name] = _coerce_scalar_str(param_name, val)
        elif location == "body":
            json_body[field_name] = val
        else:
            raise InvalidToolRequestError(f"不支持的参数位置: {location}")

    # 即使未在 bindings 显式声明，也不允许未绑定但企图越权传入的 auth 冲突头；其余未绑定非 path 参数默认按 body(POST/PUT/PATCH) 或 query(GET/DELETE) 处理
    for param_name, val in args.items():
        if param_name in bindings or param_name in path_placeholders or val is None:
            continue
        if param_name.lower() in auth_header_lower:
            raise InvalidToolRequestError(f"参数禁止覆盖受保护请求头: {param_name}")
        if norm_method in {"GET", "DELETE"}:
            query_params[param_name] = _coerce_scalar_str(param_name, val)
        else:
            json_body[param_name] = val

    # 合并 auth_headers（最高优先级）
    headers.update(resolved_auth_headers)

    # 4. 拼接 preview_url（绝不含 auth_query）与最终 url（含 auth_query）
    resolved_auth_query = {str(k): str(v) for k, v in (auth_query or {}).items()}
    for k, v in resolved_auth_query.items():
        _check_no_crlf(f"auth_query {k}", k)
        _check_no_crlf(f"auth_query {k}", v)
        if k in query_params:
            raise InvalidToolRequestError(f"参数禁止覆盖受保护查询参数: {k}")

    base_qs = f"{base_parsed.query}&" if base_parsed.query else ""
    preview_qs = urlencode(query_params)
    preview_query = f"{base_qs}{preview_qs}".strip("&")
    preview_url = urlunsplit(
        (final_parsed.scheme, final_parsed.netloc, final_parsed.path, preview_query, "")
    )

    full_query_params = dict(query_params)
    full_query_params.update(resolved_auth_query)
    full_qs = urlencode(full_query_params)
    full_query = f"{base_qs}{full_qs}".strip("&")
    full_url = urlunsplit(
        (final_parsed.scheme, final_parsed.netloc, final_parsed.path, full_query, "")
    )

    body_out = json_body if json_body else None
    return RenderedHttpRequest(
        method=norm_method,
        url=full_url,
        preview_url=preview_url,
        query_params=query_params,
        headers=headers,
        json_body=body_out,
    )


def _host_matches_pattern(hostname: str, pattern: str) -> bool:
    host = hostname.rstrip(".").lower()
    pat = pattern.strip().rstrip(".").lower()
    if not pat:
        return False
    if pat.startswith("*."):
        suffix = pat[1:]  # ".example.com"
        return host.endswith(suffix) and len(host) > len(suffix)
    return host == pat


def _is_always_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_always_blocked_ip(ip_obj.ipv4_mapped)
    if ip_obj.is_multicast:
        return True
    return any(ip_obj in net for net in _ALWAYS_BLOCKED_NETWORKS)


def _is_private_or_internal_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_private_or_internal_ip(ip_obj.ipv4_mapped)
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        return True
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_target_host_and_ips(
    *,
    hostname: str,
    resolved_ips: Sequence[str],
    allowed_hosts: Sequence[str] = (),
    allow_private_networks: bool = False,
) -> None:
    """
    功能：在真实连接前校验目标主机名与 DNS 解析后的全部 IP。
    规则：
        1. `169.254.0.0/16`、`0.0.0.0/8`、`fe80::/10`、`::/128` 及多播地址永久阻断（任何配置均不可放行）；
        2. 默认拒绝全部私有、回环、保留、CGNAT 地址；
        3. 若 `allow_private_networks=True` 或命中 `allowed_hosts`（精确域名/`*.domain`/IP/CIDR），可放行非永久阻断的私网目标。
    """
    norm_host = str(hostname or "").strip().rstrip(".").lower()
    if not norm_host:
        raise UnsafeNetworkTargetError("目标主机名为空")
    if not resolved_ips:
        raise UnsafeNetworkTargetError(f"未能解析目标主机 {norm_host} 的 IP 地址")

    host_whitelisted = False
    ip_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for entry in allowed_hosts:
        raw_entry = str(entry or "").strip()
        if not raw_entry:
            continue
        try:
            ip_networks.append(ipaddress.ip_network(raw_entry, strict=False))
            continue
        except ValueError:
            pass
        if _host_matches_pattern(norm_host, raw_entry):
            host_whitelisted = True

    for raw_ip in resolved_ips:
        try:
            ip_obj = ipaddress.ip_address(str(raw_ip).strip())
        except ValueError as exc:
            raise UnsafeNetworkTargetError(f"非法解析 IP 地址: {raw_ip}") from exc

        if _is_always_blocked_ip(ip_obj):
            raise UnsafeNetworkTargetError(
                f"目标 IP {ip_obj} 属于永久禁止的链路本地或元数据网段"
            )

        ip_whitelisted = host_whitelisted or any(ip_obj in net for net in ip_networks)
        if _is_private_or_internal_ip(ip_obj) and not (allow_private_networks or ip_whitelisted):
            raise UnsafeNetworkTargetError(
                f"目标 IP {ip_obj}（主机 {norm_host}）属于内网/保留地址且未命中白名单"
            )
