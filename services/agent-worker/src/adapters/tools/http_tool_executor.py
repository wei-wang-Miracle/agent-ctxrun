"""
模块定位：adapters.tools 层 —— 带 SSRF 校验、重定向拦截与流式字节限额的 HTTP 注册工具执行器。
核心职责：
    1. 调用 `core.http_tool_safety` 安全渲染模板并解析 DNS 后校验全部 IP（永久拦截元数据/链路本地地址）；
    2. 禁用重定向跟随（`follow_redirects=False`），流式读取响应并强制执行 `max_response_bytes` 上限；
    3. 非幂等写操作超时绝不重试，返回 `ExternalErrorKind.REMOTE_UNKNOWN`；
    4. 对返回文本包裹 `wrap_untrusted_external_text` 定界，绝不把 `auth_headers`/`auth_query` 暴露到返回或错误文本中。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import ipaddress
import socket
import time
from typing import Any, Awaitable, Callable, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

import httpx

from application.ports.tool_registry import RegisteredToolSpec
from core.capabilities import ExternalErrorKind, wrap_untrusted_external_text
from core.http_tool_safety import (
    InvalidToolRequestError,
    UnsafeNetworkTargetError,
    render_safe_http_request,
    validate_target_host_and_ips,
)

DnsResolver = Callable[[str, int], Awaitable[list[str]]]


@dataclass(frozen=True, slots=True)
class HttpToolExecutionResult:
    """单次已注册 HTTP Tool 执行结果（已脱敏，不含任何鉴权凭据）。"""

    ok: bool
    status_code: int | None
    elapsed_ms: int
    payload: str
    raw_bytes_len: int
    truncated: bool
    preview_url: str
    error_kind: ExternalErrorKind | None = None
    error_message: str = ""
    # 未包裹安全围栏的纯净 HTTP 响应文本与 Content-Type，供执行图输出管道按真实格式治理与落盘。
    raw_payload: str | None = None
    content_type: str | None = None


async def _default_dns_resolver(hostname: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0])
        # 去除 IPv6 scope id（如 fe80::1%en0）再交由 ipaddress 严格校验
        if "%" in ip_str:
            ip_str = ip_str.split("%", 1)[0]
        if ip_str not in seen:
            seen.add(ip_str)
            ips.append(ip_str)
    return ips


def pin_request_to_ip(url: str, hostname: str, pinned_ip: str) -> tuple[str, str, bytes | None]:
    """
    功能：将目标 URL 钉死到已通过 SSRF 校验的解析 IP，消除真实建连时的 DNS Rebinding（TOCTOU）窗口。
    返回：`(pinned_url, host_header, sni_hostname_bytes)`；HTTPS 场景下返回原始域名的 ASCII SNI 字节。
    """
    parsed = urlsplit(url)
    ip_obj = ipaddress.ip_address(pinned_ip)
    ip_host = f"[{ip_obj.compressed}]" if ip_obj.version == 6 else ip_obj.compressed
    pinned_netloc = f"{ip_host}:{parsed.port}" if parsed.port is not None else ip_host
    pinned_url = urlunsplit((parsed.scheme, pinned_netloc, parsed.path, parsed.query, ""))
    host_header = parsed.netloc
    sni_bytes = hostname.encode("ascii") if parsed.scheme.lower() == "https" else None
    return pinned_url, host_header, sni_bytes


class HttpRegisteredToolExecutor:
    """安全执行已注册 HTTP API Tool 的适配器。"""

    def __init__(
        self,
        *,
        allowed_hosts: Sequence[str] = (),
        allow_private_networks: bool = False,
        max_transient_retries: int = 1,
        dns_resolver: DnsResolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._allowed_hosts = tuple(allowed_hosts)
        self._allow_private_networks = bool(allow_private_networks)
        self._max_transient_retries = max(0, int(max_transient_retries))
        self._dns_resolver = dns_resolver or _default_dns_resolver
        self._transport = transport

    async def execute(
        self,
        spec: RegisteredToolSpec,
        arguments: Mapping[str, Any] | None = None,
        *,
        operation_id: str | None = None,
    ) -> HttpToolExecutionResult:
        """按安全边界渲染、校验 DNS/IP 并执行 HTTP 调用。"""
        start = time.monotonic()
        try:
            rendered = render_safe_http_request(
                method=spec.http_method,
                url_template=spec.url_template,
                param_bindings=spec.param_bindings,
                arguments=arguments,
                parameters_schema=spec.input_schema,
                static_headers=spec.static_headers,
                auth_headers=spec.auth_headers,
                auth_query=spec.auth_query,
            )
        except InvalidToolRequestError as exc:
            return HttpToolExecutionResult(
                ok=False,
                status_code=None,
                elapsed_ms=int((time.monotonic() - start) * 1000),
                payload="",
                raw_bytes_len=0,
                truncated=False,
                preview_url=spec.url_template,
                error_kind=ExternalErrorKind.INVALID_PARAMS,
                error_message=str(exc),
            )

        parsed = urlsplit(rendered.preview_url)
        hostname = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)

        try:
            resolved_ips = await self._dns_resolver(hostname, port)
            validate_target_host_and_ips(
                hostname=hostname,
                resolved_ips=resolved_ips,
                allowed_hosts=self._allowed_hosts,
                allow_private_networks=self._allow_private_networks,
            )
        except (OSError, UnsafeNetworkTargetError) as exc:
            return HttpToolExecutionResult(
                ok=False,
                status_code=None,
                elapsed_ms=int((time.monotonic() - start) * 1000),
                payload="",
                raw_bytes_len=0,
                truncated=False,
                preview_url=rendered.preview_url,
                error_kind=ExternalErrorKind.UNAUTHORIZED,
                error_message=f"SSRF 安全策略拦截: {exc}",
            )

        req_headers = dict(rendered.headers)
        if operation_id and "Idempotency-Key" not in req_headers:
            req_headers["Idempotency-Key"] = operation_id

        # 真实网络传输时钉死已校验 IP 并保留 Host 与 TLS SNI，防止 DNS Rebinding（TOCTOU）
        request_url = rendered.url
        request_extensions: dict[str, Any] = {}
        if self._transport is None:
            request_url, host_header, sni_bytes = pin_request_to_ip(
                rendered.url, hostname, resolved_ips[0]
            )
            req_headers["Host"] = host_header
            if sni_bytes is not None:
                request_extensions["sni_hostname"] = sni_bytes.decode("ascii")

        # 写操作非幂等严禁重试；仅只读或显式幂等允许瞬时故障重试
        can_retry = spec.side_effect == "read" or spec.idempotent
        max_attempts = 1 + (self._max_transient_retries if can_retry else 0)

        for attempt in range(1, max_attempts + 1):
            try:
                async with httpx.AsyncClient(
                    follow_redirects=False,
                    timeout=spec.timeout_seconds,
                    transport=self._transport,
                    trust_env=False,
                ) as client:
                    req = client.build_request(
                        method=rendered.method,
                        url=request_url,
                        headers=req_headers,
                        json=rendered.json_body,
                        extensions=request_extensions or None,
                    )
                    async with client.stream(
                        method=req.method,
                        url=req.url,
                        headers=req.headers,
                        content=req.content,
                        extensions=req.extensions,
                    ) as resp:
                        if 300 <= resp.status_code < 400:
                            return HttpToolExecutionResult(
                                ok=False,
                                status_code=resp.status_code,
                                elapsed_ms=int((time.monotonic() - start) * 1000),
                                payload="",
                                raw_bytes_len=0,
                                truncated=False,
                                preview_url=rendered.preview_url,
                                error_kind=ExternalErrorKind.UNAUTHORIZED,
                                error_message=f"安全策略禁止跟随 HTTP 重定向（状态码 {resp.status_code}）",
                            )

                        chunks: list[bytes] = []
                        total_bytes = 0
                        truncated = False
                        max_bytes = max(1024, int(spec.max_response_bytes))
                        async for chunk in resp.aiter_bytes():
                            if not chunk:
                                continue
                            remaining = max_bytes - total_bytes
                            if remaining <= 0:
                                truncated = True
                                break
                            if len(chunk) > remaining:
                                chunks.append(chunk[:remaining])
                                total_bytes += remaining
                                truncated = True
                                break
                            chunks.append(chunk)
                            total_bytes += len(chunk)

                        raw_text = b"".join(chunks).decode("utf-8", errors="replace")
                        wrapped = wrap_untrusted_external_text(f"tool:{spec.name}", raw_text)
                        ctype = resp.headers.get("Content-Type")
                        elapsed_ms = int((time.monotonic() - start) * 1000)

                        if 200 <= resp.status_code < 300:
                            return HttpToolExecutionResult(
                                ok=True,
                                status_code=resp.status_code,
                                elapsed_ms=elapsed_ms,
                                payload=wrapped,
                                raw_bytes_len=total_bytes,
                                truncated=truncated,
                                preview_url=rendered.preview_url,
                                raw_payload=raw_text,
                                content_type=ctype,
                            )

                        if resp.status_code in (401, 403):
                            kind = ExternalErrorKind.UNAUTHORIZED
                        elif resp.status_code in (408, 429) or resp.status_code >= 500:
                            kind = (
                                ExternalErrorKind.REMOTE_UNKNOWN
                                if (spec.side_effect == "write" and not spec.idempotent)
                                else ExternalErrorKind.TRANSIENT
                            )
                        else:
                            kind = ExternalErrorKind.INVALID_PARAMS

                        if kind == ExternalErrorKind.TRANSIENT and attempt < max_attempts:
                            continue

                        return HttpToolExecutionResult(
                            ok=False,
                            status_code=resp.status_code,
                            elapsed_ms=elapsed_ms,
                            payload=wrapped,
                            raw_bytes_len=total_bytes,
                            truncated=truncated,
                            preview_url=rendered.preview_url,
                            error_kind=kind,
                            error_message=f"上游接口返回状态码 {resp.status_code}",
                            raw_payload=raw_text,
                            content_type=ctype,
                        )

            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if can_retry and attempt < max_attempts:
                    continue
                is_write_unknown = spec.side_effect == "write" and not spec.idempotent
                return HttpToolExecutionResult(
                    ok=False,
                    status_code=None,
                    elapsed_ms=int((time.monotonic() - start) * 1000),
                    payload="",
                    raw_bytes_len=0,
                    truncated=False,
                    preview_url=rendered.preview_url,
                    error_kind=(
                        ExternalErrorKind.REMOTE_UNKNOWN
                        if is_write_unknown
                        else ExternalErrorKind.TRANSIENT
                    ),
                    error_message=(
                        f"写操作请求超时或连接中断，远端状态未知（未重试）: {type(exc).__name__}"
                        if is_write_unknown
                        else f"HTTP 请求失败: {type(exc).__name__}"
                    ),
                )

        # 理论不可达，兜底返回
        return HttpToolExecutionResult(
            ok=False,
            status_code=None,
            elapsed_ms=int((time.monotonic() - start) * 1000),
            payload="",
            raw_bytes_len=0,
            truncated=False,
            preview_url=rendered.preview_url,
            error_kind=ExternalErrorKind.TRANSIENT,
            error_message="HTTP 请求未完成",
        )
