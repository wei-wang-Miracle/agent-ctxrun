"""
模块定位：tests.scenarios —— 统一模型与工具执行循环、按需延迟启动沙箱集成验收测试。
核心职责：
    1. 验证无附件直答走统一执行循环时，第一轮直接收敛且零次启动沙箱；
    2. 验证无附件请求在模型按需调用工具或 Skill 时，延迟创建并复用同一个沙箱，
       并在写出 `/work/` 产物后自动登记、校验且开放 HTTP `/artifacts/{id}/download` 下载；
    3. 验证真实 Docker 沙箱下按需延迟启动与资源释放闭环。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import time

from fastapi.testclient import TestClient
import pytest

from adapters.graph.unified_graph import UnifiedExecutionGraph
from adapters.inbound.files import install_files
from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
from adapters.runtime.in_process_trigger import InProcessExecutionTrigger
from adapters.sandbox.session import SandboxSession
from application.agent_execution import AgentExecutionRunner
from application.control import ExecutionControl
from application.ports.model import ModelFinishReason, ModelTurnResult, ToolCallProposal
from core.execution import ExecutionOutcome, ExecutionState


class _MemoryStore:
    """记录对象存储读写并在测试内校验下载内容的内存存储桩。"""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def put_bytes(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
        self.objects[key] = data

    async def get_bytes(self, key: str) -> bytes:
        return self.objects[key]

    async def open_read_stream(self, key: str, chunk_size: int = 65536):
        data = self.objects[key]
        for start in range(0, len(data), chunk_size):
            yield data[start : start + chunk_size]


def test_unified_loop_zero_sandbox_on_direct_answer_and_lazy_sandbox_on_tool_use(tmp_path: Path) -> None:
    """同一统一执行图：直答零容器开销；无附件调工具时延迟启动单沙箱并交付可下载产物。"""
    db_path = tmp_path / "unified.db"
    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{db_path}")
    store = _MemoryStore()

    sandbox_creations: list[str] = []

    class TrackingSandbox:
        """只在真正用到沙箱时才进入 __aenter__，用于证明直答场景零沙箱启动。"""

        def __init__(self, inputs, *, skill_files=None) -> None:
            self.named_inputs = []
            self.files: dict[str, bytes] = {}

        async def __aenter__(self):
            sandbox_creations.append("entered")
            return self

        async def __aexit__(self, *_):
            return None

        async def snapshot_workspace(self) -> bytes:
            return b"fake-tar"

        async def run(self, *args, data=b"", authorize=None):
            if authorize is not None and not await authorize():
                return None
            if "write" in args:
                target = args[-1]
                self.files[target] = self.files.get(target, b"") + data if ">>" in " ".join(args) else data
                return 0, b""
            if args and args[0] == "python3":
                # 兼容 read(start_line, end_line)
                return 0, b"1 | hello unified"
            if "find /work" in " ".join(args):
                listed = "\n".join(p.removeprefix("/work/") for p in self.files if p.startswith("/work/"))
                return 0, listed.encode("utf-8")
            if args and args[0] == "/bin/cat":
                path = args[-1]
                if path in self.files:
                    return 0, self.files[path]
                return 1, b""
            return 0, b""

    class UnifiedModel:
        async def generate(self, messages, tools, max_output_tokens):
            prompt = messages[-1].content
            # 确保统一循环即便无附件也会向模型提供 7 个内置工具
            tool_names = {t.name for t in tools}
            assert {"ls", "glob", "grep", "read", "write", "str_replace", "bash"} <= tool_names

            if "直接回答" in prompt:
                return ModelTurnResult(finish_reason=ModelFinishReason.STOP, content="我是直接文字答复")

            if any(m.role.value == "tool" for m in messages):
                return ModelTurnResult(finish_reason=ModelFinishReason.STOP, content="已生成交付文件 out.md")

            return ModelTurnResult(
                finish_reason=ModelFinishReason.TOOL_CALLS,
                content="",
                tool_calls=(
                    ToolCallProposal("w1", "write", {"path": "/work/out.md", "content": "hello unified\n"}, True),
                ),
            )

    model = UnifiedModel()
    unified_graph = UnifiedExecutionGraph(TrackingSandbox, model, 500)
    runner = AgentExecutionRunner(repository, unified_graph, store=store)
    trigger = InProcessExecutionTrigger(runner.run_execution, max_concurrent=2, list_claimable=repository.list_claimable_executions)
    control = ExecutionControl(repository, trigger, max_model_steps=4)

    from adapters.inbound.api import create_app

    app = create_app(control, trigger=trigger)
    install_files(app, control, repository, store)
    app.state.repository = repository

    with TestClient(app) as client:
        headers = {"X-User-ID": "alice"}

        # 1. 无附件直答：零容器启动，直接 complete
        r1 = client.post("/v1/executions", headers=headers, json={"request_id": "u-direct", "goal": "请直接回答：1+1等于几"})
        assert r1.status_code == 202
        eid1 = r1.json()["execution_id"]
        for _ in range(40):
            s1 = client.get(f"/v1/executions/{eid1}", headers=headers).json()
            if s1["state"] == "ended":
                break
            time.sleep(0.02)
        assert s1["outcome"] == "complete"
        assert s1["final_answer"] == "我是直接文字答复"
        assert sandbox_creations == []
        assert asyncio.run(repository.list_artifacts(eid1)) == []

        # 2. 无附件但按需调用沙箱工具：延迟启动 1 次沙箱，写出产物并开放 HTTP 下载
        r2 = client.post("/v1/executions", headers=headers, json={"request_id": "u-tool", "goal": "无附件生成一份报告文件"})
        assert r2.status_code == 202
        eid2 = r2.json()["execution_id"]
        for _ in range(40):
            s2 = client.get(f"/v1/executions/{eid2}", headers=headers).json()
            if s2["state"] == "ended":
                break
            time.sleep(0.02)
        assert s2["outcome"] == "complete"
        assert len(sandbox_creations) == 1
        assert len(s2["artifacts"]) == 1
        assert s2["artifacts"][0]["filename"] == "out.md"

        dl = client.get(f"/v1/executions/{eid2}/artifacts/result/download", headers=headers)
        assert dl.status_code == 200
        assert dl.content == b"hello unified\n"


def test_dispatch_barrier_returns_frozen_handover_state_without_another_model_call() -> None:
    """派发屏障应返回已完成工具的现场，且不得开始下一轮模型调用。"""
    from application.ports.execution_repository import ExecutionSnapshot
    from application.verification import prepare_file_task

    class HandoverSandbox:
        def __init__(self, inputs, *, skill_files=None):
            self.named_inputs = []
            self.files: dict[str, bytes] = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def snapshot_workspace(self) -> bytes:
            return b"workspace-archive"

        async def run(self, *args, data=b"", authorize=None):
            if authorize is not None and not await authorize():
                return None
            if args and args[0] == "/bin/bash" and len(args) > 3 and args[3] == "write":
                self.files[args[4]] = data
                return 0, b""
            if "find /work" in " ".join(args):
                return 0, b"summary.md\n"
            if args and args[0] == "/bin/cat":
                return (0, self.files[args[-1]]) if args[-1] in self.files else (1, b"")
            return 0, b""

    class OneToolModel:
        def __init__(self):
            self.calls = 0

        async def generate(self, messages, tools, max_output_tokens):
            self.calls += 1
            return ModelTurnResult(
                content="",
                finish_reason=ModelFinishReason.TOOL_CALLS,
                tool_calls=(ToolCallProposal("call-1", "write", {"path": "/work/summary.md", "content": "partial result"}, True),),
            )

    model = OneToolModel()
    finished: list[int] = []
    dispatches = 0

    async def allow_first_dispatch(used_steps):
        nonlocal dispatches
        dispatches += 1
        return dispatches == 1

    async def begin_tool(action_id, name):
        return True

    async def finish_tool(action_id, exit_code):
        finished.append(exit_code)

    graph = UnifiedExecutionGraph(HandoverSandbox, model, 500, max_stage_artifact_bytes=5)
    execution = ExecutionSnapshot("exec-handover", "alice", ExecutionState.RUNNING, None, 1, 0, 0, 5, "生成阶段报告")
    result = asyncio.run(
        graph.invoke(execution, [], prepare_file_task([], None), allow_first_dispatch, begin_tool, finish_tool)
    )

    assert result.handover_requested is True
    assert result.used_model_steps == 1
    assert model.calls == 1
    assert finished == [0]
    assert result.workspace_archive == b"workspace-archive"
    assert result.handover_messages
    assert result.stage_artifacts == ()


@pytest.mark.skipif(not os.getenv("RUN_SANDBOX_TESTS"), reason="需要真实 Docker 沙箱")
def test_unified_loop_lazy_real_docker_sandbox_without_initial_attachments(tmp_path: Path) -> None:
    """真实 Docker 沙箱：无初始附件时，按需延迟拉起容器并用内置工具生成、修改并读取交付文件。"""
    provider = os.getenv("TEST_SANDBOX", "docker")
    creations: list[int] = []

    def lazy_factory(inputs, *, skill_files=None):
        creations.append(1)
        return SandboxSession(provider, inputs, skill_files=skill_files)

    class WriteThenReplaceModel:
        def __init__(self) -> None:
            self.step = 0

        async def generate(self, messages, tools, max_output_tokens):
            self.step += 1
            if self.step == 1:
                return ModelTurnResult(
                    finish_reason=ModelFinishReason.TOOL_CALLS,
                    content="",
                    tool_calls=(ToolCallProposal("1", "write", {"path": "/work/calc.txt", "content": "result=PENDING\n"}, True),),
                )
            if self.step == 2:
                return ModelTurnResult(
                    finish_reason=ModelFinishReason.TOOL_CALLS,
                    content="",
                    tool_calls=(ToolCallProposal("2", "str_replace", {"path": "/work/calc.txt", "old_str": "PENDING", "new_str": "42"}, True),),
                )
            return ModelTurnResult(finish_reason=ModelFinishReason.STOP, content="已完成无附件沙箱计算并生成 calc.txt")

    from application.ports.execution_repository import ExecutionSnapshot
    from application.verification import prepare_file_task

    graph = UnifiedExecutionGraph(lazy_factory, WriteThenReplaceModel(), 500)
    snap = ExecutionSnapshot("exec-docker-lazy", "alice", ExecutionState.RUNNING, None, 1, 0, 0, 5, "计算结果并输出")
    plan = prepare_file_task([], None)

    async def ok_dispatch(used):
        return True

    async def ok_begin(aid, name):
        return True

    async def ok_finish(aid, rc):
        return None

    res = asyncio.run(graph.invoke(snap, [], plan, ok_dispatch, ok_begin, ok_finish))
    assert len(creations) == 1
    assert res.candidate_filename == "calc.txt"
    assert res.candidate == b"result=42\n"


def test_pick_work_artifact_prefers_named_report_and_mtime_over_intermediate_txt() -> None:
    """当 `/work` 同时存在中间 `.txt`（字母序靠后）与正式 `.md` 报告时，应选出真正的交付报告。"""
    from adapters.graph.unified_graph import _pick_work_artifact

    # 字母序上 tree.txt > trace-analysis.md，不能再靠 sort()[-1] 盲选
    assert (
        _pick_work_artifact(
            ["trace-analysis.md", "tree.txt"],
            final_answer="分析已完成，完整报告已写入 **/work/trace-analysis.md**。",
        )
        == "trace-analysis.md"
    )
    # 即使最终答复未点名文件，也优先结构化报告与较新文件，不被早期 tree.txt 覆盖
    assert (
        _pick_work_artifact(
            ["trace-analysis.md", "tree.txt"],
            final_answer="已完成分析，请查收附件。",
            mtimes={"tree.txt": 100.0, "trace-analysis.md": 200.0},
        )
        == "trace-analysis.md"
    )
    # 若用户明确产出并在答复点名 .txt，仍尊重最终答复点名而非盲目压制
    assert (
        _pick_work_artifact(
            ["helper.py", "summary.txt", "debug.json"],
            final_answer="结论已导出到 /work/summary.txt。",
        )
        == "summary.txt"
    )

