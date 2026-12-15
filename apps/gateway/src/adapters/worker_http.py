"""经公开 HTTP 契约访问 Worker，禁用宿主代理继承。"""

import mimetypes
from typing import BinaryIO

import httpx
from ports.worker import Download, EventStream, WorkerError


class HttpWorkerClient:
    """上游错误映射和响应归一化，不访问 Worker 数据库。"""

    def __init__(self, base_url: str, token: str | None = None, transport=None):
        self.client = httpx.AsyncClient(
            base_url=base_url, trust_env=False, timeout=30, transport=transport
        )
        self.token = token

    def headers(self, user_id: str) -> dict:
        """只使用应用层已验证身份注入可信头。"""
        headers = {"X-User-ID": user_id}
        if self.token:
            headers["X-Gateway-Token"] = self.token
        return headers

    async def request(self, method: str, path: str, user_id: str, **kwargs) -> dict:
        """保留上游业务状态码，将传输失败收敛为 502。"""
        try:
            response = await self.client.request(
                method, path, headers=self.headers(user_id), **kwargs
            )
        except httpx.RequestError:
            raise WorkerError(502, "worker_unreachable") from None
        if response.status_code >= 400:
            default_code = {
                404: "not_found",
                409: "request_conflict",
                422: "invalid_request",
                501: "worker_capability_unavailable",
            }.get(response.status_code, "worker_error")
            detail_msg = default_code
            try:
                err_body = response.json()
                if isinstance(err_body, dict) and isinstance(err_body.get("detail"), str) and err_body["detail"].strip():
                    detail_msg = err_body["detail"].strip()
            except ValueError:
                pass
            raise WorkerError(
                response.status_code
                if response.status_code in {404, 405, 409, 413, 422, 501}
                else 502,
                detail_msg,
            )
        try:
            return response.json()
        except ValueError:
            raise WorkerError(502, "invalid_worker_response") from None

    async def status(self) -> dict:
        """通过 OpenAPI 探测文件能力，适配 A1 无文件入口。"""
        try:
            document = await self.request("GET", "/openapi.json", "gateway-probe")
            files = "/v1/files" in document.get("paths", {})
            return {
                "mode": "real",
                "connected": True,
                "capabilities": {"chat": True, "files": files, "verification": files},
            }
        except WorkerError:
            return {
                "mode": "real",
                "connected": False,
                "capabilities": {"chat": False, "files": False, "verification": False},
            }

    async def create(self, user_id: str, body: dict) -> dict:
        """无扩展字段时仅发基础三字段；存在附件或阶段 C 参数时按需透传给 Worker。"""
        payload = {
            key: body[key]
            for key in ("request_id", "goal", "system_prompt")
            if key in body
        }
        for key in ("input_file_ids", "dependencies", "authorized_tools", "skills", "context_execution_ids"):
            if body.get(key):
                payload[key] = body[key]
        return await self.request("POST", "/v1/executions", user_id, json=payload)

    async def get(self, user_id: str, execution_id: str) -> dict:
        """缺省扩展字段归一化。"""
        result = await self.request("GET", f"/v1/executions/{execution_id}", user_id)
        return {
            **result,
            "artifacts": result.get("artifacts") or [],
            "verification": result.get("verification"),
            "pause_reason": result.get("pause_reason"),
            "authorized_tools": result.get("authorized_tools") or [],
            "skills": result.get("skills") or [],
            "coordination_phase": result.get("coordination_phase", "none"),
            "completion_scope": result.get("completion_scope", "goal_delivery"),
            "superseded_by_execution_id": result.get("superseded_by_execution_id"),
            "pending_confirmation": result.get("pending_confirmation"),
            "current_report": result.get("current_report"),
        }

    async def events(
        self, user_id: str, execution_id: str, *, after_seq: int = 0, limit: int = 500
    ) -> dict:
        """查询 Worker 持久化的阶段汇报与执行轨迹事件。"""
        result = await self.request(
            "GET",
            f"/v1/executions/{execution_id}/events",
            user_id,
            params={"after_seq": after_seq, "limit": limit},
        )
        return {
            "execution_id": result.get("execution_id", execution_id),
            "events": result.get("events") or [],
            "last_seq": int(result.get("last_seq", after_seq)),
        }

    async def stream(
        self,
        user_id: str,
        execution_id: str,
        *,
        after_seq: int = 0,
        last_event_id: str | None = None,
    ) -> EventStream:
        """建立到 Worker SSE 端点的无读超时长连接，逐块透传给浏览器并在断开时释放。"""
        headers = self.headers(user_id)
        headers["Accept"] = "text/event-stream"
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        request = self.client.build_request(
            "GET",
            f"/v1/executions/{execution_id}/stream",
            params={"after_seq": after_seq},
            headers=headers,
            timeout=httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0),
        )
        try:
            response = await self.client.send(request, stream=True)
        except httpx.HTTPError:
            raise WorkerError(502, "worker_unreachable") from None
        if response.status_code >= 400:
            await response.aread()
            await response.aclose()
            raise WorkerError(response.status_code, "stream_unavailable")

        async def chunks():
            try:
                async for chunk in response.aiter_bytes():
                    if chunk:
                        yield chunk
            finally:
                await response.aclose()

        return EventStream(chunks())

    async def control(self, user_id: str, execution_id: str, body: dict) -> dict:
        return await self.request(
            "POST", f"/v1/executions/{execution_id}/controls", user_id, json=body
        )

    async def test_run_tool(self, user_id: str, tool_id: str, body: dict) -> dict:
        return await self.request(
            "POST", f"/v1/tools/{tool_id}/test-run", user_id, json=body
        )

    async def upload(self, user_id: str, filename: str, data: bytes | BinaryIO) -> dict:
        """A1 未提供文件能力时返回明确状态，支持流式 Multipart 转发最大 64 MiB 文件。"""
        status = await self.status()
        if not status["capabilities"]["files"]:
            raise WorkerError(
                501 if status["connected"] else 502,
                "worker_capability_unavailable"
                if status["connected"]
                else "worker_unreachable",
            )
        guessed_type, _ = mimetypes.guess_type(filename)
        if not isinstance(data, (bytes, bytearray)) and hasattr(data, "seek"):
            data.seek(0)
        try:
            return await self.request(
                "POST",
                "/v1/files",
                user_id,
                files={"file": (filename, data, guessed_type or "application/octet-stream")},
                timeout=120,
            )
        except WorkerError as error:
            if error.status in {404, 405, 501}:
                raise WorkerError(501, "worker_capability_unavailable") from None
            raise

    async def download(
        self, user_id: str, execution_id: str, artifact_id: str
    ) -> Download:
        """保持流式读取，迭代结束或浏览器断开时关闭上游连接。"""
        request = self.client.build_request(
            "GET",
            f"/v1/executions/{execution_id}/artifacts/{artifact_id}/download",
            headers=self.headers(user_id),
        )
        try:
            response = await self.client.send(request, stream=True)
        except httpx.RequestError:
            raise WorkerError(502, "worker_unreachable") from None
        if response.status_code != 200:
            await response.aclose()
            raise WorkerError(
                404 if response.status_code == 404 else 502, "artifact_unavailable"
            )

        async def chunks():
            """响应生命周期随下载迭代器释放。"""
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            finally:
                await response.aclose()

        return Download(
            chunks(), response.headers.get("content-type", "application/octet-stream")
        )

    async def close(self):
        """关闭连接池。"""
        await self.client.aclose()
