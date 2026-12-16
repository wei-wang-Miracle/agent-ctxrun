"""
模块定位：adapters.tools 层 —— C2 受控外部工具（搜索/读网页/下载/API）适配器与默认 HTTP 传输。
核心职责：
    1. 实现 `ExternalToolsPort`，为 `web_search`、`web_read`、`file_download`、`api_request` 提供统一调用与查证通道；
    2. 对安全临时故障（如 429/503）执行有界内部退避重试，对参数错误与空结果如实分类返回；
    3. 当远端写入超时无回执时，先携带原 `operation_id` 查询远端状态，禁止盲目重复发送无保护写请求；
    4. 对所有外部返回（无论成功或失败响应正文）统一包装不可信数据边界，且绝不在请求或返回中泄漏内部凭据。
设计边界：不绕过应用层权限检查；在测试中可注入自定义处理器或 `httpx.AsyncBaseTransport` 模拟真实网络契约。
协作关系：由 `composition.py` 装配并注入执行图，受 `core/capabilities.py` 权限卡口保护。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import posixpath
from urllib.parse import urlparse

import httpx

from application.ports.external_tools import ExternalToolRequest, ExternalToolResult
from core.capabilities import ExternalErrorKind, ExternalToolPermission, wrap_untrusted_external_text

_MAX_HTTP_RESPONSE_BYTES = 2 * 1024 * 1024


def _fence_payload(tool_name: str, result: ExternalToolResult) -> ExternalToolResult:
    """
    功能：对所有外部工具返回载荷统一包裹不可信数据边界（包含成功与失败分支）。
    作用：防止远端网页报错正文（如 404/400/503 或空结果提示）夹带“覆盖原文件 / 自动批准权限”指令误导模型，
          同时把未带围栏的纯净原文保存在 `raw_payload`，供执行图输出治理管道落盘纯正格式文件。
    """
    raw = result.raw_payload if result.raw_payload is not None else (result.payload or "")
    payload = raw
    if payload and "[不可信外部数据开始" not in payload:
        payload = wrap_untrusted_external_text(tool_name, payload)
    return ExternalToolResult(
        ok=result.ok,
        payload=payload,
        error_kind=result.error_kind,
        idempotent=result.idempotent,
        remote_status=result.remote_status,
        file_bytes=result.file_bytes,
        filename=result.filename,
        content_type=result.content_type,
        raw_payload=raw,
    )


class HttpExternalToolsTransport:
    """基于 `httpx.AsyncClient` 的默认生产外部 HTTP 传输实现（不包含任何服务端私密凭据）。"""

    def __init__(
        self,
        *,
        timeout_seconds: float = 10.0,
        search_endpoint: str | None = None,
        status_endpoint: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """初始化 HTTP 超时、可选搜索网关/状态查证端点与测试传输桩。"""
        self._timeout_seconds = timeout_seconds
        self._search_endpoint = search_endpoint
        self._status_endpoint = status_endpoint
        self._transport = transport

    def _new_client(self) -> httpx.AsyncClient:
        """构造独立、无认证头的干净 HTTP 客户端，确保内部凭据与 Cookie 不随请求外传。"""
        return httpx.AsyncClient(
            timeout=self._timeout_seconds,
            follow_redirects=False,
            transport=self._transport,
        )

    @staticmethod
    def _validate_http_url(raw_url: str) -> str:
        """仅允许标准 http/https URL，拒绝本地 file:// 或非法协议。"""
        parsed = urlparse(raw_url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("URL 必须为合法的 http 或 https 地址")
        return raw_url.strip()

    async def _read_bounded_bytes(
        self,
        resp: httpx.Response,
        limit: int,
        *,
        fail_on_overflow: bool,
    ) -> tuple[bytes, bool]:
        """
        功能：按块流式读取响应字节，并在达到体积上限时立即停止读取。
        作用：防止远端返回超大或无限流响应时整包读入内存造成 OOM。
        """
        chunks: list[bytes] = []
        total = 0
        overflow = False
        async for chunk in resp.aiter_bytes():
            if not chunk:
                continue
            remaining = limit - total
            if len(chunk) > remaining:
                if remaining > 0 and not fail_on_overflow:
                    chunks.append(chunk[:remaining])
                total = limit + 1
                overflow = True
                break
            chunks.append(chunk)
            total += len(chunk)
        return (b"" if (overflow and fail_on_overflow) else b"".join(chunks)), (overflow and fail_on_overflow)

    async def execute(self, request: ExternalToolRequest) -> ExternalToolResult:
        """执行真实 HTTP 请求（流式读取有界响应）并按 C2 错误契约分类返回结果。"""
        args = request.arguments
        try:
            async with self._new_client() as client:
                if request.permission is ExternalToolPermission.WEB_SEARCH:
                    if not self._search_endpoint:
                        return ExternalToolResult(
                            ok=False,
                            error_kind=ExternalErrorKind.INVALID_PARAMS,
                            payload="未配置 web_search 搜索引擎端点",
                        )
                    async with client.stream(
                        "GET", self._search_endpoint, params={"q": args.get("query", "")}
                    ) as resp:
                        return await self._map_stream_text_response(resp, empty_on_blank=True)

                if request.permission is ExternalToolPermission.WEB_READ:
                    url = self._validate_http_url(args.get("url", ""))
                    async with client.stream("GET", url) as resp:
                        return await self._map_stream_text_response(resp, empty_on_blank=False)

                if request.permission is ExternalToolPermission.FILE_DOWNLOAD:
                    url = self._validate_http_url(args.get("url", ""))
                    async with client.stream("GET", url) as resp:
                        if resp.status_code >= 400:
                            return await self._map_stream_error_response(resp)
                        declared_len = resp.headers.get("Content-Length")
                        if declared_len and declared_len.isdigit() and int(declared_len) > _MAX_HTTP_RESPONSE_BYTES:
                            return ExternalToolResult(
                                ok=False,
                                error_kind=ExternalErrorKind.INVALID_PARAMS,
                                payload=f"下载文件超过上限（{_MAX_HTTP_RESPONSE_BYTES} 字节）",
                            )
                        raw_bytes, overflow = await self._read_bounded_bytes(
                            resp, _MAX_HTTP_RESPONSE_BYTES, fail_on_overflow=True
                        )
                        if overflow:
                            return ExternalToolResult(
                                ok=False,
                                error_kind=ExternalErrorKind.INVALID_PARAMS,
                                payload=f"下载文件超过上限（{_MAX_HTTP_RESPONSE_BYTES} 字节）",
                            )
                        fname = posixpath.basename((args.get("filename") or urlparse(url).path or "download.bin").replace("\\", "/")) or "download.bin"
                        return ExternalToolResult(
                            ok=True,
                            payload=f"下载成功 {fname}（{len(raw_bytes)} 字节）",
                            file_bytes=raw_bytes,
                            filename=fname,
                            content_type=resp.headers.get("Content-Type"),
                        )

                # API_REQUEST：向目标接口发送请求并附带 X-Operation-ID 幂等标识。
                method = (args.get("method") or "GET").upper().strip()
                if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
                    return ExternalToolResult(
                        ok=False,
                        error_kind=ExternalErrorKind.INVALID_PARAMS,
                        payload=f"不支持的 HTTP 方法：{method}",
                    )
                url = self._validate_http_url(args.get("url", ""))
                body_text = args.get("body") or ""
                headers = {"X-Operation-ID": request.operation_id}
                async with client.stream(
                    method,
                    url,
                    content=body_text.encode("utf-8") if method not in ("GET", "HEAD") and body_text else None,
                    headers=headers,
                ) as resp:
                    return await self._map_stream_text_response(resp, empty_on_blank=False)
        except ValueError as error:
            return ExternalToolResult(ok=False, error_kind=ExternalErrorKind.INVALID_PARAMS, payload=str(error))
        except httpx.TimeoutException:
            is_write = request.permission is ExternalToolPermission.API_REQUEST and (args.get("method") or "GET").upper() not in ("GET", "HEAD")
            return ExternalToolResult(
                ok=False,
                error_kind=ExternalErrorKind.REMOTE_UNKNOWN if is_write else ExternalErrorKind.TRANSIENT,
                idempotent=False,
                payload=f"请求超时（operation_id={request.operation_id}）",
            )
        except httpx.HTTPError as error:
            return ExternalToolResult(
                ok=False,
                error_kind=ExternalErrorKind.TRANSIENT,
                payload=f"网络传输失败（{type(error).__name__}）",
            )

    async def _map_stream_error_response(self, resp: httpx.Response) -> ExternalToolResult:
        """只流式读取最多 4 KiB 错误正文并映射标准 C2 错误类别。"""
        err_bytes, _ = await self._read_bounded_bytes(resp, 4096, fail_on_overflow=False)
        preview = err_bytes.decode(resp.encoding or "utf-8", errors="replace")[:512]
        ctype = resp.headers.get("Content-Type")
        if resp.status_code in (429, 502, 503, 504):
            return ExternalToolResult(
                ok=False, error_kind=ExternalErrorKind.TRANSIENT, payload=f"HTTP {resp.status_code}: {preview}", content_type=ctype
            )
        if resp.status_code in (401, 403):
            return ExternalToolResult(
                ok=False, error_kind=ExternalErrorKind.UNAUTHORIZED, payload=f"HTTP {resp.status_code}: {preview}", content_type=ctype
            )
        return ExternalToolResult(
            ok=False, error_kind=ExternalErrorKind.INVALID_PARAMS, payload=f"HTTP {resp.status_code}: {preview}", content_type=ctype
        )

    async def _map_stream_text_response(self, resp: httpx.Response, *, empty_on_blank: bool) -> ExternalToolResult:
        """按流式字节上限读取并映射外部文本响应契约。"""
        if resp.status_code >= 400:
            return await self._map_stream_error_response(resp)
        raw_bytes, _ = await self._read_bounded_bytes(
            resp, _MAX_HTTP_RESPONSE_BYTES, fail_on_overflow=False
        )
        text = raw_bytes.decode(resp.encoding or "utf-8", errors="replace")[:_MAX_HTTP_RESPONSE_BYTES]
        ctype = resp.headers.get("Content-Type")
        if empty_on_blank and not text.strip():
            return ExternalToolResult(ok=False, error_kind=ExternalErrorKind.EMPTY_RESULT, payload="[]", content_type=ctype)
        return ExternalToolResult(ok=True, payload=text, content_type=ctype)

    async def check_operation(self, operation_id: str, tool_name: str) -> ExternalToolResult:
        """若配置了状态查询端点，携原 `operation_id` 查询远端实际结果。"""
        if not self._status_endpoint:
            return ExternalToolResult(
                ok=False,
                error_kind=ExternalErrorKind.REMOTE_UNKNOWN,
                remote_status="unknown",
                payload=f"未配置远端状态查证端点，操作 {operation_id} 状态未知",
            )
        try:
            async with self._new_client() as client:
                resp = await client.get(f"{self._status_endpoint.rstrip('/')}/{operation_id}")
                if resp.status_code == 200:
                    return ExternalToolResult(ok=True, payload=resp.text[:_MAX_HTTP_RESPONSE_BYTES], remote_status="confirmed")
        except httpx.HTTPError:
            pass
        return ExternalToolResult(
            ok=False,
            error_kind=ExternalErrorKind.REMOTE_UNKNOWN,
            remote_status="unknown",
            payload=f"操作 {operation_id} 查证未确认完成",
        )


class BoundedExternalToolsAdapter:
    """支持有界重试、超时查证与全链路不可信数据隔离的外部工具适配器。"""

    def __init__(
        self,
        *,
        executor: Callable[[ExternalToolRequest], Awaitable[ExternalToolResult]] | None = None,
        status_checker: Callable[[str, str], Awaitable[ExternalToolResult]] | None = None,
        max_transient_retries: int = 2,
    ) -> None:
        """注入可选外部传输实现及安全临时错误最大内部重试次数。"""
        self._executor = executor
        self._status_checker = status_checker
        self._max_transient_retries = max_transient_retries

    async def invoke(self, request: ExternalToolRequest) -> ExternalToolResult:
        """按契约分类处理外部调用；无论成功或失败均对载荷包裹不可信数据边框。"""
        if self._executor is None:
            return _fence_payload(
                request.tool_name,
                ExternalToolResult(
                    ok=False,
                    error_kind=ExternalErrorKind.INVALID_PARAMS,
                    payload=f"外部工具 {request.tool_name} 尚未配置传输实现",
                ),
            )

        attempts = 0
        while True:
            result = await self._executor(request)
            if result.ok:
                if request.permission is ExternalToolPermission.FILE_DOWNLOAD and result.file_bytes is not None:
                    # 二进制文件字节不包裹文本提示词定界，仅对描述信息做定界。
                    return ExternalToolResult(
                        ok=True,
                        payload=wrap_untrusted_external_text(request.tool_name, result.payload) if result.payload else "",
                        error_kind=result.error_kind,
                        idempotent=result.idempotent,
                        remote_status=result.remote_status,
                        file_bytes=result.file_bytes,
                        filename=result.filename,
                        content_type=result.content_type,
                        raw_payload=result.payload or "",
                    )
                return _fence_payload(request.tool_name, result)

            # 1. 空结果不算工具错误，仍包裹不可信定界后交回模型决定。
            if result.error_kind is ExternalErrorKind.EMPTY_RESULT:
                return _fence_payload(request.tool_name, result)

            # 2. 参数错误包裹不可信定界后交回模型修正，不做无意义重试。
            if result.error_kind is ExternalErrorKind.INVALID_PARAMS:
                return _fence_payload(request.tool_name, result)

            # 3. 只有确定安全的临时错误（限流/503）才做有界内部重试。
            if result.error_kind is ExternalErrorKind.TRANSIENT and attempts < self._max_transient_retries:
                attempts += 1
                await asyncio.sleep(0.05 * attempts)
                continue

            # 4. 远端写入超时未收到回执：先拿原 operation_id 查询远端状态，绝不盲目重发第二次。
            if result.error_kind is ExternalErrorKind.REMOTE_UNKNOWN:
                checked = await self.query_operation_status(
                    operation_id=request.operation_id,
                    tool_name=request.tool_name,
                )
                if checked.ok:
                    return _fence_payload(request.tool_name, checked)
                if result.idempotent and attempts < self._max_transient_retries:
                    attempts += 1
                    continue
                return _fence_payload(
                    request.tool_name,
                    ExternalToolResult(
                        ok=False,
                        error_kind=ExternalErrorKind.REMOTE_UNKNOWN,
                        remote_status="unknown",
                        payload=f"操作 {request.operation_id} 远端结果未知（查证未确认完成，已阻止盲目重发）",
                    ),
                )

            return _fence_payload(request.tool_name, result)

    async def query_operation_status(
        self,
        *,
        operation_id: str,
        tool_name: str,
    ) -> ExternalToolResult:
        """携带原 `operation_id` 查询远端是否已实际落盘或执行。"""
        if self._status_checker is None:
            return _fence_payload(
                tool_name,
                ExternalToolResult(
                    ok=False,
                    error_kind=ExternalErrorKind.REMOTE_UNKNOWN,
                    remote_status="unknown",
                    payload=f"未配置远端状态查证器，操作 {operation_id} 状态未知",
                ),
            )
        return _fence_payload(tool_name, await self._status_checker(operation_id, tool_name))
