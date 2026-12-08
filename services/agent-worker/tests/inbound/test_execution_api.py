"""
模块定位：inbound HTTP 场景测试。
核心职责：从实际 ASGI 路由验证创建、状态查询、答复获取及请求幂等。
设计边界：使用临时 SQLite 和固定模型替身，不访问公网或真实模型凭据。
"""

from __future__ import annotations

import asyncio

import httpx
from sqlalchemy import create_engine

from adapters.graph.chat_graph import ChatExecutionGraph
from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
from adapters.runtime.in_process_trigger import InProcessExecutionTrigger
from application.control import ExecutionControl
from application.execution import ExecutionRunner
from application.ports.model import ModelFinishReason, ModelTurnResult
from adapters.inbound.api import create_app


class FixedModel:
    """为 HTTP 场景提供确定性文本响应并计数调用次数。"""
    def __init__(self) -> None:
        """初始化测试替身的响应和调用记录。"""
        self.calls = 0

    async def generate(self, messages, tools=(), max_output_tokens=None):
        """按模型端口契约返回固定答案，避免测试访问外部模型。"""
        self.calls += 1
        return ModelTurnResult("hello from worker", ModelFinishReason.STOP, output_tokens=4)


def test_http_create_poll_answer_and_idempotent_replay(tmp_path) -> None:
    """通过 ASGI 入口验证创建、状态查询、答复交付和幂等重放。"""
    async def scenario() -> None:
        """组合临时数据库、触发器和模型替身执行 HTTP 场景。"""
        repository = SqlAlchemyExecutionRepository(create_engine(f"sqlite:///{tmp_path / 'api.db'}"))
        repository.create_schema()
        model = FixedModel()
        trigger = InProcessExecutionTrigger(ExecutionRunner(repository, ChatExecutionGraph(model)).run)
        app = create_app(ExecutionControl(repository, trigger, max_model_steps=3), trigger=trigger)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"X-User-ID": "alice"}
            created = await client.post(
                "/v1/executions",
                headers=headers,
                json={"request_id": "request-1", "goal": "say hello"},
            )
            execution_id = created.json()["execution_id"]
            await trigger.wait_for_idle()
            queried = await client.get(f"/v1/executions/{execution_id}", headers=headers)
            replay = await client.post(
                "/v1/executions",
                headers=headers,
                json={"request_id": "request-1", "goal": "say hello"},
            )
            other_user = await client.get(
                f"/v1/executions/{execution_id}", headers={"X-User-ID": "bob"}
            )

        assert created.status_code == 202
        assert queried.status_code == 200
        assert queried.json()["state"] == "ended"
        assert queried.json()["outcome"] == "complete"
        assert queried.json()["final_answer"] == "hello from worker"
        assert replay.json()["execution_id"] == execution_id
        assert replay.json()["replayed"] is True
        assert model.calls == 1
        assert other_user.status_code == 404
        await trigger.close()
        repository.close()

    asyncio.run(scenario())


def test_http_rejects_whitespace_only_inputs(tmp_path) -> None:
    """
    功能：验证入站 API 拒绝纯空白的 `X-User-ID`、`request_id` 与 `goal`。
    """
    async def scenario() -> None:
        """向 ASGI 入口发送纯空白字段请求并验证返回 422。"""
        repository = SqlAlchemyExecutionRepository(create_engine(f"sqlite:///{tmp_path / 'blank.db'}"))
        repository.create_schema()
        trigger = InProcessExecutionTrigger(ExecutionRunner(repository, ChatExecutionGraph(FixedModel())).run)
        app = create_app(ExecutionControl(repository, trigger, max_model_steps=1), trigger=trigger)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            blank_user = await client.post(
                "/v1/executions",
                headers={"X-User-ID": "   "},
                json={"request_id": "req-1", "goal": "hello"},
            )
            blank_goal = await client.post(
                "/v1/executions",
                headers={"X-User-ID": "alice"},
                json={"request_id": "req-1", "goal": "   "},
            )
            blank_req_id = await client.post(
                "/v1/executions",
                headers={"X-User-ID": "alice"},
                json={"request_id": "   ", "goal": "hello"},
            )

        assert blank_user.status_code == 422
        assert blank_goal.status_code == 422
        assert blank_req_id.status_code == 422
        await trigger.close()
        repository.close()

    asyncio.run(scenario())
