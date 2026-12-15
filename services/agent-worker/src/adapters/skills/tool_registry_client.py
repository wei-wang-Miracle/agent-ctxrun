"""
模块定位：adapters.skills 层 —— Skill Hub 已注册 HTTP Tool 运行时规格客户端。
核心职责：通过 Skill Hub `GET /tools/{tool_id}/runtime-spec` 按 `X-User-Id` 实时校验调用方权限与启用状态，
          并拉取包含明文 `auth_headers`/`auth_query` 的运行时规格供内存执行期使用。
设计边界：严禁将 `service_token`、`auth_headers`、`auth_query` 写入日志、异常信息或持久化存储。
"""

from __future__ import annotations

from typing import Any

import httpx

from application.ports.tool_registry import RegisteredToolSpec, ToolUnavailableError


class HttpToolRegistryClient:
    """对接 `services/capability-hub` `/tools/{tool_id}/runtime-spec` 的 HTTP 客户端。"""

    def __init__(
        self,
        *,
        base_url: str,
        service_token: str,
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._service_token = service_token
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    def _headers(self, user_id: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._service_token}",
            "X-User-Id": user_id,
        }

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base_url,
            timeout=self._timeout_seconds,
            transport=self._transport,
            trust_env=False,
        )

    @staticmethod
    def _parse_spec(data: dict[str, Any]) -> RegisteredToolSpec:
        raw_schema = (
            data.get("parameters_schema_json")
            if data.get("parameters_schema_json") is not None
            else (data.get("input_schema_json") or data.get("input_schema") or {})
        )
        raw_bindings = (
            data.get("param_bindings_json")
            if data.get("param_bindings_json") is not None
            else (data.get("param_bindings") or {})
        )
        raw_static_headers = (
            data.get("static_headers_json")
            if data.get("static_headers_json") is not None
            else (data.get("headers_json") or data.get("static_headers") or {})
        )
        raw_auth_headers = (
            data.get("auth_headers_json")
            if data.get("auth_headers_json") is not None
            else (data.get("auth_headers") or {})
        )
        raw_auth_query = (
            data.get("auth_query_json")
            if data.get("auth_query_json") is not None
            else (data.get("auth_query") or {})
        )
        return RegisteredToolSpec(
            tool_id=str(data["tool_id"]),
            name=str(data["name"]),
            display_name=str(data.get("display_name") or data["name"]),
            description=str(data.get("description") or ""),
            status="disabled" if data.get("status") == "disabled" else "active",
            http_method=str(data["http_method"]).upper(),
            url_template=str(data["url_template"]),
            input_schema=dict(raw_schema),
            param_bindings=dict(raw_bindings),
            static_headers={str(k): str(v) for k, v in raw_static_headers.items()},
            auth_headers={str(k): str(v) for k, v in raw_auth_headers.items()},
            auth_query={str(k): str(v) for k, v in raw_auth_query.items()},
            side_effect="write" if data.get("side_effect") == "write" else "read",
            idempotent=bool(data.get("idempotent", False)),
            require_confirmation=bool(data.get("require_confirmation", False)),
            timeout_seconds=float(data.get("timeout_seconds") or 10.0),
            max_response_bytes=int(data.get("max_response_bytes") or 65536),
        )

    async def load_runtime_tool(
        self,
        *,
        user_id: str,
        tool_id: str,
    ) -> RegisteredToolSpec:
        async with self._new_client() as client:
            resp = await client.get(
                f"/tools/{tool_id}/runtime-spec",
                headers=self._headers(user_id),
            )
            if resp.status_code in (401, 403, 404, 410):
                reason = (
                    f"Tool {tool_id} 已停用"
                    if resp.status_code == 410
                    else f"Tool {tool_id} 不存在或用户无调用权"
                )
                raise ToolUnavailableError(
                    reason,
                    tool_id=tool_id,
                    is_revoked_or_offline=True,
                    status_code=resp.status_code,
                )
            resp.raise_for_status()
            return self._parse_spec(resp.json())

    async def list_runtime_tools(
        self,
        *,
        user_id: str,
        tool_ids: list[str],
    ) -> dict[str, RegisteredToolSpec]:
        result: dict[str, RegisteredToolSpec] = {}
        seen: set[str] = set()
        async with self._new_client() as client:
            for tid in tool_ids:
                if not tid or tid in seen:
                    continue
                seen.add(tid)
                resp = await client.get(
                    f"/tools/{tid}/runtime-spec",
                    headers=self._headers(user_id),
                )
                if resp.status_code in (401, 403, 404, 410):
                    reason = (
                        f"Tool {tid} 已停用"
                        if resp.status_code == 410
                        else f"Tool {tid} 不存在或用户无调用权"
                    )
                    raise ToolUnavailableError(
                        reason,
                        tool_id=tid,
                        is_revoked_or_offline=True,
                        status_code=resp.status_code,
                    )
                resp.raise_for_status()
                result[tid] = self._parse_spec(resp.json())
        return result
