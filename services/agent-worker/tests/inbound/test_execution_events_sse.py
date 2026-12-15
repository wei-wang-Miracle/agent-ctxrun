"""测试 Worker 执行事件持久化账本、阶段汇报、流式 delta 与 SSE 断点续传。"""

from __future__ import annotations

import asyncio
import json

from fastapi.testclient import TestClient

from adapters.graph.unified_graph import UnifiedExecutionGraph
from adapters.inbound.api import create_app
from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
from adapters.runtime.event_bus import InProcessExecutionEventBus
from adapters.runtime.in_process_trigger import InProcessExecutionTrigger
from application.agent_execution import AgentExecutionRunner
from application.control import ExecutionControl
from application.ports.model import ModelFinishReason, ModelTurnResult


class StreamingReportModel:
    """支持流式 reasoning 与正文 delta 的测试模型。"""

    async def generate(self, messages, tools=(), max_output_tokens=None) -> ModelTurnResult:
        return ModelTurnResult(
            content="当前账号可用知识库共 2 个。",
            finish_reason=ModelFinishReason.STOP,
            output_tokens=18,
            reasoning="先核对账号权限并组织表格输出",
        )

    async def generate_stream(
        self,
        messages,
        tools=(),
        max_output_tokens=None,
        *,
        on_text_delta=None,
        on_reasoning_delta=None,
    ) -> ModelTurnResult:
        if on_reasoning_delta:
            on_reasoning_delta("正在梳理可用知识库...")
        await asyncio.sleep(0.01)
        if on_text_delta:
            on_text_delta("当前账号可用知识库")
            on_text_delta("共 2 个。")
        return ModelTurnResult(
            content="当前账号可用知识库共 2 个。",
            finish_reason=ModelFinishReason.STOP,
            output_tokens=18,
            reasoning="正在梳理可用知识库...",
        )


def _build_test_app(tmp_path):
    repo = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'worker_events.db'}")
    repo.create_schema()
    bus = InProcessExecutionEventBus()
    model = StreamingReportModel()
    graph = UnifiedExecutionGraph(None, model, 256)
    runner = AgentExecutionRunner(repo, graph, model=model, event_bus=bus)
    trigger = InProcessExecutionTrigger(runner.run_execution)
    control = ExecutionControl(repo, trigger, max_model_steps=5)
    app = create_app(control, trigger=trigger, event_bus=bus)
    app.state.repository = repo
    return app


def test_events_rest_and_sse_replay_with_isolation(tmp_path) -> None:
    app = _build_test_app(tmp_path)
    with TestClient(app) as client:
        headers = {"X-User-ID": "alice"}
        created = client.post(
            "/v1/executions",
            headers=headers,
            json={"request_id": "req-events-1", "goal": "查一下有哪些知识库"},
        )
        assert created.status_code == 202
        exec_id = created.json()["execution_id"]

        # 轮询等待执行结束
        final = None
        for _ in range(50):
            resp = client.get(f"/v1/executions/{exec_id}", headers=headers)
            assert resp.status_code == 200
            final = resp.json()
            if final["state"] == "ended":
                break
        assert final is not None and final["state"] == "ended"
        assert final["outcome"] == "complete"
        assert final["current_report"] is not None
        assert final["current_report"]["phase"] == "done"

        # 1. REST 全量与增量事件查询
        page = client.get(f"/v1/executions/{exec_id}/events", headers=headers)
        assert page.status_code == 200
        body = page.json()
        events = body["events"]
        assert len(events) >= 3
        seqs = [item["seq"] for item in events]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
        event_types = [item["event_type"] for item in events]
        assert "stage_report" in event_types
        assert "model_step_finished" in event_types
        assert "execution_ended" in event_types

        # 校验 after_seq 增量游标
        delta_page = client.get(
            f"/v1/executions/{exec_id}/events",
            params={"after_seq": seqs[-2]},
            headers=headers,
        )
        assert delta_page.status_code == 200
        assert [item["seq"] for item in delta_page.json()["events"]] == [seqs[-1]]

        # 2. 跨用户归属硬隔离
        other_events = client.get(f"/v1/executions/{exec_id}/events", headers={"X-User-ID": "bob"})
        assert other_events.status_code == 404
        other_stream = client.get(f"/v1/executions/{exec_id}/stream", headers={"X-User-ID": "bob"})
        assert other_stream.status_code == 404

        # 3. SSE 断点续传：传入 Last-Event-ID 后仅补发后续事件 + 终态 execution_state 并自动关闭
        with client.stream(
            "GET",
            f"/v1/executions/{exec_id}/stream",
            headers={**headers, "Last-Event-ID": str(seqs[-2])},
        ) as stream_resp:
            assert stream_resp.status_code == 200
            assert "text/event-stream" in stream_resp.headers["content-type"]
            raw = "".join(stream_resp.iter_text())

        blocks = [block.strip() for block in raw.split("\n\n") if block.strip()]
        parsed = []
        for block in blocks:
            ev_name = ""
            ev_id = None
            data_str = ""
            for line in block.splitlines():
                if line.startswith("event:"):
                    ev_name = line[6:].strip()
                elif line.startswith("id:"):
                    ev_id = int(line[3:].strip())
                elif line.startswith("data:"):
                    data_str = line[5:].strip()
            if ev_name:
                parsed.append((ev_name, ev_id, json.loads(data_str)))

        trace_frames = [item for item in parsed if item[0] == "trace_event"]
        assert [item[1] for item in trace_frames] == [seqs[-1]]
        state_frames = [item for item in parsed if item[0] == "execution_state"]
        assert len(state_frames) >= 1
        assert state_frames[-1][2]["state"] == "ended"
        assert state_frames[-1][2]["outcome"] == "complete"


def test_live_sse_subscriber_receives_thinking_and_answer_deltas(tmp_path) -> None:
    """验证存在在线 SSE 订阅者时，模型流式分片实时以 thinking_delta 与 answer_delta 推送。"""
    repo = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'live_stream.db'}")
    repo.create_schema()
    bus = InProcessExecutionEventBus()
    model = StreamingReportModel()
    graph = UnifiedExecutionGraph(None, model, 256)
    runner = AgentExecutionRunner(repo, graph, model=model, event_bus=bus)

    async def scenario() -> None:
        from application.ports.execution_repository import CreateExecutionCommand

        await repo.create_execution(
            CreateExecutionCommand("exec_live_1", "alice", "req-live-1", "d1", "列出可用知识库", 5)
        )
        received: list[tuple[str, dict]] = []
        async with bus.subscribe("exec_live_1") as queue:
            assert bus.has_subscribers("exec_live_1") is True
            run_task = asyncio.create_task(runner.run_execution("exec_live_1"))
            while True:
                frame = await asyncio.wait_for(queue.get(), timeout=5.0)
                received.append((frame.event, frame.data))
                if frame.event == "execution_state" and frame.data.get("state") == "ended":
                    break
            await run_task

        event_names = [name for name, _ in received]
        assert "thinking_delta" in event_names
        assert "answer_delta" in event_names
        assert "trace_event" in event_names
        combined_answer = "".join(data["delta"] for name, data in received if name == "answer_delta")
        assert combined_answer == "当前账号可用知识库共 2 个。"

    try:
        asyncio.run(scenario())
    finally:
        repo.close()
