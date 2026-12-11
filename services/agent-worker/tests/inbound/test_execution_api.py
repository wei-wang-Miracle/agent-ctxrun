"""
模块定位：inbound HTTP 场景测试。
核心职责：从实际 ASGI 路由验证创建、状态查询、答复获取及请求幂等。
设计边界：使用临时 SQLite 和固定模型替身，不访问公网或真实模型凭据。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import httpx
from sqlalchemy import create_engine

from adapters.graph.unified_graph import UnifiedExecutionGraph
from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
from adapters.runtime.in_process_trigger import InProcessExecutionTrigger
from application.agent_execution import AgentExecutionRunner
from application.control import ExecutionControl
from application.ports.model import ModelFinishReason, ModelTurnResult
from adapters.inbound.api import create_app
from adapters.inbound.files import install_files
from application.ports.execution_repository import ExecutionSnapshot, StageSnapshot
from application.verification import digest
from core.execution import ExecutionOutcome, ExecutionState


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
    """通过 ASGI 入口验证独立执行与带 context_execution_ids 介入执行的创建、查询、答复交付和幂等重放。"""
    class IntentAwareModel:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, messages, tools=(), max_output_tokens=None):
            self.calls += 1
            prompt = messages[-1].content if messages else ""
            if "将用户本条消息分类为对关联前序执行的处理动作" in prompt:
                return ModelTurnResult('{"action":"independent"}', ModelFinishReason.STOP, output_tokens=4)
            return ModelTurnResult("hello from worker", ModelFinishReason.STOP, output_tokens=4)

    async def scenario() -> None:
        """组合临时数据库、触发器和模型替身执行 HTTP 场景。"""
        repository = SqlAlchemyExecutionRepository(create_engine(f"sqlite:///{tmp_path / 'api.db'}"))
        repository.create_schema()
        model = IntentAwareModel()
        trigger = InProcessExecutionTrigger(
            AgentExecutionRunner(repository, UnifiedExecutionGraph(None, model, 500)).run_execution
        )
        app = create_app(ExecutionControl(repository, trigger, max_model_steps=3), trigger=trigger)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"X-User-ID": "alice"}
            previous = await client.post(
                "/v1/executions",
                headers=headers,
                json={"request_id": "previous", "goal": "first task"},
            )
            previous_id = previous.json()["execution_id"]
            await trigger.wait_for_idle()
            created = await client.post(
                "/v1/executions",
                headers=headers,
                json={
                    "request_id": "request-1",
                    "goal": "say hello",
                    "context_execution_ids": [previous_id],
                },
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
        assert queried.json()["coordination_phase"] == "executing"
        assert queried.json()["completion_scope"] == "goal_delivery"
        assert queried.json()["superseded_by_execution_id"] is None
        stored = await repository.get_execution(execution_id, "alice")
        assert stored.context_execution_ids == (previous_id,)
        assert replay.json()["execution_id"] == execution_id
        assert replay.json()["replayed"] is True
        assert model.calls == 3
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
        trigger = InProcessExecutionTrigger(
            AgentExecutionRunner(repository, UnifiedExecutionGraph(None, FixedModel(), 500)).run_execution
        )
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


def test_http_pause_interrupts_model_and_resume_reuses_execution(tmp_path) -> None:
    async def scenario() -> None:
        repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'pause.db'}")
        repository.create_schema()
        started = asyncio.Event()
        stopped = asyncio.Event()

        class Model(FixedModel):
            async def generate(self, messages, tools=(), max_output_tokens=None):
                if not started.is_set():
                    started.set()
                    try:
                        await asyncio.Future()
                    finally:
                        stopped.set()
                return await super().generate(messages, tools, max_output_tokens)

        trigger = InProcessExecutionTrigger(
            AgentExecutionRunner(repository, UnifiedExecutionGraph(None, Model(), 500)).run_execution
        )
        app = create_app(ExecutionControl(repository, trigger, max_model_steps=3), trigger=trigger)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
                headers={"X-User-ID": "alice"},
            ) as client:
                created = await client.post("/v1/executions", json={"request_id": "new", "goal": "hello"})
                path = "/v1/executions/" + created.json()["execution_id"]
                await asyncio.wait_for(started.wait(), timeout=2)
                pause = await client.post(path + "/controls", json={"request_id": "pause", "action": "pause"})
                assert pause.status_code == 202
                assert pause.json()["applied"] is False
                await asyncio.wait_for(trigger.wait_for_idle(), timeout=2)
                assert stopped.is_set()
                paused = (await client.get(path)).json()
                assert paused["state"] == "paused"
                assert paused["progress"]["used_model_steps"] == 1
                assert (await client.get(path + "/controls/pause")).json()["applied"] is True
                resumed = await client.post(path + "/controls", json={"request_id": "resume", "action": "resume"})
                assert resumed.status_code == 202
                assert resumed.json()["applied"] is True
                await asyncio.wait_for(trigger.wait_for_idle(), timeout=2)
                completed = (await client.get(path)).json()
                assert completed["outcome"] == "complete"
                assert completed["progress"]["used_model_steps"] == 2
        finally:
            await trigger.close()
            repository.close()

    asyncio.run(scenario())


def test_http_describes_and_downloads_committed_stage_artifact() -> None:
    async def scenario() -> None:
        execution = ExecutionSnapshot(
            execution_id="exec_stage",
            user_id="alice",
            state=ExecutionState.PAUSED,
            outcome=None,
            epoch=1,
            intent_version=2,
            used_model_steps=4,
            max_model_steps=20,
            goal="prepare report",
            latest_snapshot_id="snapshot_1",
            coordination_phase="completed_control",
            completion_scope="stage_delivery",
        )
        content = b"partial report"
        artifact = {
            "artifact_id": "stage_0",
            "filename": "summary.md",
            "content_type": "text/markdown",
            "object_key": "stage/summary.md",
            "sha256": digest(content),
            "size_bytes": len(content),
            "is_verified": False,
        }
        snapshot = StageSnapshot(
            snapshot_id="snapshot_1",
            execution_id="exec_stage",
            epoch=1,
            intent_version=2,
            trigger_reason="pause",
            input_files=(),
            workspace_object_key=None,
            workspace_sha256=None,
            workspace_size_bytes=None,
            stage_artifacts=(artifact,),
            progress={"used_model_steps": 4},
            created_at=datetime.now(timezone.utc),
        )

        class Control:
            async def get(self, *, user_id, execution_id):
                return execution if user_id == "alice" and execution_id == execution.execution_id else None

        class Repository:
            async def list_artifacts(self, execution_id):
                return []

            async def get_stage_snapshot(self, snapshot_id):
                return snapshot if snapshot_id == snapshot.snapshot_id else None

        class Store:
            async def get_bytes(self, object_key):
                return content if object_key == artifact["object_key"] else b""

        app = create_app(Control(), trigger=object())
        install_files(app, Control(), Repository(), Store())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"X-User-ID": "alice"},
        ) as client:
            status = await client.get("/v1/executions/exec_stage")
            downloaded = await client.get(
                "/v1/executions/exec_stage/artifacts/stage_0/download"
            )
            unauthorized = await client.get(
                "/v1/executions/exec_stage/artifacts/other/download"
            )

        assert status.status_code == 200
        assert status.json()["artifacts"] == [
            {
                **artifact,
                "artifact_kind": "stage",
                "role": "supporting",
            }
        ]
        assert downloaded.status_code == 200
        assert downloaded.content == content
        assert downloaded.headers["etag"] == f'"{digest(content)}"'
        assert unauthorized.status_code == 404

    asyncio.run(scenario())


def test_http_publishes_committed_artifact_manifest_for_noncomplete_terminal() -> None:
    async def scenario() -> None:
        execution = ExecutionSnapshot(
            execution_id="exec_partial_manifest",
            user_id="alice",
            state=ExecutionState.ENDED,
            outcome=ExecutionOutcome.INCOMPLETE,
            epoch=2,
            intent_version=3,
            used_model_steps=5,
            max_model_steps=20,
            goal="continue a delivered result",
            completion_scope="stage_delivery",
        )
        content = b"committed stage result"
        verification = {
            "rule_version": "stage.v1",
            "input_versions": [],
            "checks": [],
        }
        execution = ExecutionSnapshot(
            execution_id="exec_partial_manifest",
            user_id="alice",
            state=ExecutionState.ENDED,
            outcome=ExecutionOutcome.INCOMPLETE,
            epoch=2,
            intent_version=3,
            used_model_steps=5,
            max_model_steps=20,
            goal="continue a delivered result",
            completion_scope="stage_delivery",
            verification=verification,
        )
        committed_artifact = {
            "artifact_id": "result",
            "artifact_kind": "final",
            "role": "primary",
            "object_key": "stage/committed.md",
            "filename": "committed.md",
            "size_bytes": len(content),
            "sha256": digest(content),
            "is_verified": True,
        }

        class Control:
            async def get(self, *, user_id, execution_id):
                return execution if user_id == "alice" else None

        class Repository:
            async def list_artifacts(self, execution_id):
                return [committed_artifact]

        class Store:
            async def get_bytes(self, object_key):
                return content

        app = create_app(Control(), trigger=object())
        install_files(app, Control(), Repository(), Store())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"X-User-ID": "alice"},
        ) as client:
            status = await client.get("/v1/executions/exec_partial_manifest")
            downloaded = await client.get(
                "/v1/executions/exec_partial_manifest/artifacts/result/download"
            )

        assert status.status_code == 200
        assert status.json()["artifacts"] == [
            {
                "artifact_id": "result",
                "filename": "committed.md",
                "object_key": "stage/committed.md",
                "size_bytes": len(content),
                "sha256": digest(content),
                "artifact_kind": "final",
                "role": "primary",
                "is_verified": True,
            }
        ]
        assert downloaded.status_code == 200
        assert downloaded.content == content

    asyncio.run(scenario())


def test_http_publishes_multi_artifacts_primary_and_supporting() -> None:
    """1:N 产物表：同时发布 primary 主产物与 supporting 辅助材料并均可独立下载。"""
    async def scenario() -> None:
        report_bytes = b"# Report\nOK"
        csv_bytes = b"id,val\n1,10\n"
        execution = ExecutionSnapshot(
            execution_id="exec_multi",
            user_id="alice",
            state=ExecutionState.ENDED,
            outcome=ExecutionOutcome.COMPLETE,
            epoch=1,
            intent_version=0,
            used_model_steps=3,
            max_model_steps=10,
            goal="分析并产出报告",
            verification={"rule_version": "general.file_execution.v1", "input_versions": [], "checks": []},
        )
        arts = [
            {
                "artifact_id": "result",
                "artifact_kind": "final",
                "role": "primary",
                "filename": "report.md",
                "object_key": "exec_multi/r",
                "size_bytes": len(report_bytes),
                "sha256": digest(report_bytes),
                "content_type": "text/markdown",
                "is_verified": True,
                "description": "完整结论文档",
            },
            {
                "artifact_id": "artifact_1",
                "artifact_kind": "final",
                "role": "supporting",
                "filename": "data.csv",
                "object_key": "exec_multi/c",
                "size_bytes": len(csv_bytes),
                "sha256": digest(csv_bytes),
                "content_type": "text/csv",
                "is_verified": True,
                "description": "核验用底表",
            },
        ]

        class Control:
            async def get(self, *, user_id, execution_id):
                return execution if user_id == "alice" else None

        class Repository:
            async def list_artifacts(self, execution_id):
                return arts

        class Store:
            async def get_bytes(self, object_key):
                return report_bytes if object_key == "exec_multi/r" else csv_bytes

        app = create_app(Control(), trigger=object())
        install_files(app, Control(), Repository(), Store())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"X-User-ID": "alice"},
        ) as client:
            status = await client.get("/v1/executions/exec_multi")
            dl_primary = await client.get("/v1/executions/exec_multi/artifacts/result/download")
            dl_supporting = await client.get("/v1/executions/exec_multi/artifacts/artifact_1/download")

        assert status.status_code == 200
        body = status.json()
        assert len(body["artifacts"]) == 2
        assert body["artifacts"][0]["role"] == "primary" and body["artifacts"][0]["description"] == "完整结论文档"
        assert body["artifacts"][1]["role"] == "supporting" and body["artifacts"][1]["description"] == "核验用底表"
        assert dl_primary.status_code == 200 and dl_primary.content == report_bytes
        assert dl_supporting.status_code == 200 and dl_supporting.content == csv_bytes

    asyncio.run(scenario())
