"""真实适配器使用 HTTP 传输替身验证 A1 契约和资源释放。"""

import asyncio
import json

import httpx
import pytest
from adapters.worker_http import HttpWorkerClient
from ports.worker import WorkerError


def test_a1_fields_normalization_and_unavailable_upload():
    """无附件严格只发三字段，旧响应缺省扩展安全归一化。"""
    calls = []

    def handle(request):
        calls.append(request)
        if request.url.path == "/openapi.json":
            return httpx.Response(200, json={"paths": {"/v1/executions": {}}})
        if request.method == "POST":
            assert json.loads(request.content) == {
                "request_id": "one",
                "goal": "你好",
                "system_prompt": None,
            }
            assert request.headers["X-User-ID"] == "alice"
            assert request.headers["X-Gateway-Token"] == "test-service-token"
            return httpx.Response(
                202, json={"execution_id": "e", "state": "running", "replayed": False}
            )
        return httpx.Response(
            200, json={"execution_id": "e", "state": "ended", "outcome": "complete"}
        )

    async def scenario():
        worker = HttpWorkerClient(
            "http://worker", "test-service-token", httpx.MockTransport(handle)
        )
        await worker.create(
            "alice",
            {
                "request_id": "one",
                "goal": "你好",
                "system_prompt": None,
                "input_file_ids": [],
            },
        )
        result = await worker.get("alice", "e")
        assert result["artifacts"] == [] and result["verification"] is None
        with pytest.raises(WorkerError) as error:
            await worker.upload("alice", "x.csv", b"a\n1\n")
        assert error.value.status == 501
        await worker.close()

    asyncio.run(scenario())
    assert all(request.url.path != "/v1/files" for request in calls)


@pytest.mark.parametrize("status", [404, 409, 422])
def test_upstream_business_errors(status):
    """上游确定的业务状态透传。"""

    async def scenario():
        worker = HttpWorkerClient(
            "http://worker",
            transport=httpx.MockTransport(lambda _: httpx.Response(status)),
        )
        with pytest.raises(WorkerError) as error:
            await worker.get("alice", "e")
        assert error.value.status == status
        await worker.close()

    asyncio.run(scenario())


def test_unreachable_and_stream_close():
    """不可达返回 502，流在消费完成时关闭。"""

    class Bytes(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b"a\n"
            yield b"1\n"

        async def aclose(self):
            self.closed = True

    stream = Bytes()

    async def scenario():
        def unreachable(request):
            raise httpx.ConnectError("unreachable", request=request)

        worker = HttpWorkerClient(
            "http://worker", transport=httpx.MockTransport(unreachable)
        )
        with pytest.raises(WorkerError) as error:
            await worker.get("alice", "e")
        assert (error.value.status, error.value.code) == (502, "worker_unreachable")
        assert not (await worker.status())["connected"]
        await worker.close()
        worker = HttpWorkerClient(
            "http://worker",
            transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=stream)),
        )
        result = await worker.download("alice", "e", "result")
        assert b"".join([chunk async for chunk in result.chunks]) == b"a\n1\n"
        assert stream.closed
        await worker.close()

    asyncio.run(scenario())


def test_preserves_upstream_422_detail_message():
    """上游返回中文 422 detail 时保留原文，不覆盖为泛化的 invalid_request。"""

    async def scenario():
        worker = HttpWorkerClient(
            "http://worker",
            transport=httpx.MockTransport(
                lambda _: httpx.Response(422, json={"detail": "检测到多表合并但缺少明确规则"})
            ),
        )
        with pytest.raises(WorkerError) as error:
            await worker.create("alice", {"request_id": "r1", "goal": "合并它们"})
        assert (error.value.status, error.value.code) == (422, "检测到多表合并但缺少明确规则")
        await worker.close()

    asyncio.run(scenario())


def test_forwards_phase_c_fields_when_present():
    """传入 dependencies、authorized_tools 与 skills 时完整透传给 Worker `/v1/executions`。"""
    seen_payloads = []

    def handle(request):
        if request.method == "POST":
            seen_payloads.append(json.loads(request.content))
            return httpx.Response(
                202, json={"execution_id": "e-c", "state": "running", "replayed": False}
            )
        return httpx.Response(200, json={"execution_id": "e-c", "state": "ended", "outcome": "complete"})

    async def scenario():
        worker = HttpWorkerClient(
            "http://worker", "tok", httpx.MockTransport(handle)
        )
        await worker.create(
            "alice",
            {
                "request_id": "req-c",
                "goal": "接力对账",
                "system_prompt": None,
                "input_file_ids": [],
                "dependencies": ["exec-prev"],
                "authorized_tools": ["web_search"],
                "skills": [{"skill_id": "verify", "version": "1.0.0"}],
            },
        )
        await worker.close()

    asyncio.run(scenario())
    assert seen_payloads == [
        {
            "request_id": "req-c",
            "goal": "接力对账",
            "system_prompt": None,
            "dependencies": ["exec-prev"],
            "authorized_tools": ["web_search"],
            "skills": [{"skill_id": "verify", "version": "1.0.0"}],
        }
    ]
