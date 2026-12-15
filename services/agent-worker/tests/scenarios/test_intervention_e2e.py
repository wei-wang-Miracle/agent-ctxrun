"""
模块定位：scenarios 层 —— 导向完成介入与单向接力端到端场景测试。
核心职责：使用临时 SQLite、内存对象存储与模拟沙箱/模型，真实跑通 A1/A2/A3/A4/A5/A8/A10/A13 及 P1-3/P1-6 闭环。
"""

from __future__ import annotations

import asyncio
import io
import json
import tarfile

import httpx
from sqlalchemy import create_engine

from adapters.graph.unified_graph import UnifiedExecutionGraph
from adapters.inbound.api import create_app
from adapters.inbound.files import install_files
from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository, _ToolActionRow
from adapters.runtime.in_process_trigger import InProcessExecutionTrigger
from application.agent_execution import AgentExecutionRunner
from application.control import ExecutionControl
from application.ports.model import ModelFinishReason, ModelTurnResult, ToolCallProposal
from application.verification import digest
from core.execution import ExecutionOutcome, ExecutionState


class MemoryStore:
    """支持字节读写与前缀键的内存对象存储替身。"""

    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.types: dict[str, str] = {}

    async def put_bytes(self, object_key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self.data[object_key] = data
        self.types[object_key] = content_type

    async def get_bytes(self, object_key: str) -> bytes:
        return self.data[object_key]


class InMemorySandbox:
    """模拟最小 `/inputs`、`/work` 与 `tar` 打包/解包的隔离沙箱替身。"""

    def __init__(self, inputs, *, skill_files=None, max_workspace_archive_bytes: int = 64 * 1024 * 1024, work_files: dict[str, bytes] | None = None, slow_tool_event: asyncio.Event | None = None, slow_tool_release: asyncio.Event | None = None) -> None:
        self.named_inputs = [
            (item[0], item[1]) if isinstance(item, tuple) else (f"{idx}.bin", item)
            for idx, item in enumerate(inputs)
        ]
        self.max_workspace_archive_bytes = max_workspace_archive_bytes
        self.work: dict[str, bytes] = work_files if work_files is not None else {}
        self.slow_tool_event = slow_tool_event
        self.slow_tool_release = slow_tool_release

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def run(self, *args, data=b"", authorize=None, max_output_bytes=2 * 1024 * 1024):
        if authorize is not None and not await authorize():
            return None
        cmd = args[0] if args else ""
        if cmd == "/bin/bash" and len(args) >= 3 and "find /work" in args[2]:
            listed = "\n".join(sorted(self.work.keys())).encode()
            return 0, listed
        if cmd == "/bin/cat" and len(args) >= 3:
            rel = args[2].removeprefix("/work/")
            if rel in self.work:
                return 0, self.work[rel]
            return 1, b""
        if cmd == "/bin/bash" and len(args) >= 3:
            script = args[2]
            if self.slow_tool_event is not None and "slow" in script:
                self.slow_tool_event.set()
                if self.slow_tool_release is not None:
                    await self.slow_tool_release.wait()
                self.work["progress.txt"] = b"step1-done\n"
                return 0, b"slow-finished"
            if "write_stage" in script:
                self.work["stage_notes.md"] = b"# Stage Notes\n- parsed 100 rows\n"
                return 0, b"wrote stage_notes.md"
            if "finish_all" in script:
                has_stage = any(name.startswith("stage_") for name, _ in self.named_inputs)
                has_orig = any(name == "logs.txt" for name, _ in self.named_inputs)
                has_work = "stage_notes.md" in self.work
                self.work["final_report.md"] = (
                    f"orig={has_orig};stage={has_stage};work={has_work}".encode()
                )
                return 0, b"wrote final_report.md"
        return 0, b"ok"

    async def snapshot_workspace(self) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, payload in self.work.items():
                info = tarfile.TarInfo(name=name)
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
        archive = buf.getvalue()
        if len(archive) > self.max_workspace_archive_bytes:
            raise ValueError("工作目录快照超限")
        return archive

    async def restore_workspace(self, archive: bytes) -> None:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
            for member in tar.getmembers():
                if member.isfile():
                    f = tar.extractfile(member)
                    if f is not None:
                        self.work[member.name.lstrip("./")] = f.read()


def _build_worker(tmp_path, model, *, store=None, sandbox_factory=None, drain_timeout=0.5, yield_slot=True):
    repository = SqlAlchemyExecutionRepository(create_engine(f"sqlite:///{tmp_path / 'e2e.db'}"))
    repository.create_schema()
    graph = UnifiedExecutionGraph(sandbox_factory, model, 500)
    runner = AgentExecutionRunner(
        repository,
        graph,
        store=store,
        model=model,
        drain_timeout_seconds=drain_timeout,
        yield_to_execution_slot=yield_slot,
    )

    async def get_phase(execution_id: str):
        row = await repository.get_execution_for_worker(execution_id)
        return row.coordination_phase if row else None

    trigger = InProcessExecutionTrigger(
        runner.run_execution,
        max_concurrent=2,
        max_concurrent_coordination=4,
        get_coordination_phase=get_phase,
    )
    control = ExecutionControl(repository, trigger, max_model_steps=8)
    app = create_app(control, trigger=trigger)
    if store is not None:
        install_files(app, control, repository, store)
    return repository, trigger, app


def test_a1_a3_a4_stage_delivery_takeover_and_late_control_conflict(tmp_path) -> None:
    """A1/A3/A4：运行中阶段交付(E1->paused, E2->stage_delivery) → 继续单向接棒(E1->ended/incomplete, E3继承完成) → 迟到/controls返回409。"""
    async def scenario() -> None:
        store = MemoryStore()
        shared_work: dict[str, bytes] = {}
        e1_step1_done = asyncio.Event()
        e1_step2_entered = asyncio.Event()

        class ScenarioModel:
            async def generate(self, messages, tools=(), max_output_tokens=None):
                last = messages[-1].content if messages else ""
                if "将用户本条消息分类为对关联前序执行的处理动作" in last:
                    if "阶段性交付" in last:
                        return ModelTurnResult('{"action":"stage_pause"}', ModelFinishReason.STOP, output_tokens=4)
                    return ModelTurnResult('{"action":"independent"}', ModelFinishReason.STOP, output_tokens=4)
                if "阶段性交付" in last:
                    return ModelTurnResult("阶段总结：已生成 stage_notes.md，尚待完成最终汇总。", ModelFinishReason.STOP, output_tokens=8)
                if any("本次追加要求" in m.content or "继续" in m.content for m in messages):
                    if not any(m.role.value == "tool" for m in messages):
                        return ModelTurnResult("", ModelFinishReason.TOOL_CALLS, (ToolCallProposal("c3", "bash", {"command": "finish_all"}),), output_tokens=4)
                    return ModelTurnResult("最终交付完成，产物为 final_report.md", ModelFinishReason.STOP, output_tokens=6)
                # E1 原任务：第1步写阶段文件，第2步阻塞等待介入信号
                tool_count = sum(1 for m in messages if m.role.value == "tool")
                if tool_count == 0:
                    return ModelTurnResult("", ModelFinishReason.TOOL_CALLS, (ToolCallProposal("c1", "bash", {"command": "write_stage"}),), output_tokens=4)
                e1_step1_done.set()
                e1_step2_entered.set()
                await asyncio.Future()

        repository, trigger, app = _build_worker(
            tmp_path,
            ScenarioModel(),
            store=store,
            sandbox_factory=lambda inputs, **kw: InMemorySandbox(inputs, work_files=dict(shared_work)),
        )
        headers = {"X-User-ID": "alice"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as client:
            up = await client.post("/v1/files", files={"file": ("logs.txt", b"line1\nline2\n", "text/plain")})
            file_id = up.json()["file_id"]
            r1 = await client.post("/v1/executions", json={"request_id": "req-1", "goal": "分析日志", "input_file_ids": [file_id]})
            e1_id = r1.json()["execution_id"]
            await asyncio.wait_for(e1_step2_entered.wait(), timeout=2)

            # A1: 发阶段性交付
            r2 = await client.post("/v1/executions", json={"request_id": "req-2", "goal": "进行阶段性交付", "context_execution_ids": [e1_id]})
            e2_id = r2.json()["execution_id"]
            await asyncio.wait_for(trigger.wait_for_idle(), timeout=3)

            e1_after_stage = (await client.get(f"/v1/executions/{e1_id}")).json()
            e2_after_stage = (await client.get(f"/v1/executions/{e2_id}")).json()
            assert e1_after_stage["state"] == "paused"
            assert any(a["filename"] == "stage_notes.md" for a in e1_after_stage["artifacts"])
            assert e2_after_stage["state"] == "ended"
            assert e2_after_stage["outcome"] == "complete"
            assert e2_after_stage["completion_scope"] == "stage_delivery"

            # 阶段产物可下载
            dl_stage = await client.get(f"/v1/executions/{e1_id}/artifacts/stage_0/download")
            assert dl_stage.status_code == 200
            assert b"Stage Notes" in dl_stage.content

            # A3: 发「继续」单向接棒
            r3 = await client.post("/v1/executions", json={"request_id": "req-3", "goal": "继续", "context_execution_ids": [e1_id, e2_id]})
            e3_id = r3.json()["execution_id"]
            await asyncio.wait_for(trigger.wait_for_idle(), timeout=3)

            e1_final = (await client.get(f"/v1/executions/{e1_id}")).json()
            e3_final = (await client.get(f"/v1/executions/{e3_id}")).json()
            assert e1_final["state"] == "ended"
            assert e1_final["outcome"] == "incomplete"
            assert e1_final["superseded_by_execution_id"] == e3_id
            assert e3_final["state"] == "ended"
            assert e3_final["outcome"] == "complete"
            assert e3_final["completion_scope"] == "goal_delivery"
            dl_final = await client.get(f"/v1/executions/{e3_id}/artifacts/result/download")
            assert dl_final.status_code == 200
            assert dl_final.content == b"orig=True;stage=True;work=True"

            # A4: 对已接棒 E1 发迟到 /controls 返回 409
            late_ctrl = await client.post(f"/v1/executions/{e1_id}/controls", json={"request_id": "late-1", "action": "resume"})
            assert late_ctrl.status_code == 409

        await trigger.close()
        repository.close()

    asyncio.run(scenario())


def test_a5_keep_running_snapshot_and_a13_independent_warm_park(tmp_path) -> None:
    """A5 & A13：运行中发无关新任务或不停机阶段汇报，E1 热驻留无损继续完成。"""
    async def scenario() -> None:
        store = MemoryStore()
        e1_step2_waiting = asyncio.Event()
        allow_e1_finish = asyncio.Event()

        class ScenarioModel:
            async def generate(self, messages, tools=(), max_output_tokens=None):
                last = messages[-1].content if messages else ""
                if "将用户本条消息分类为对关联前序执行的处理动作" in last:
                    if "不用停" in last:
                        return ModelTurnResult('{"action":"stage_continue"}', ModelFinishReason.STOP, output_tokens=4)
                    return ModelTurnResult('{"action":"independent"}', ModelFinishReason.STOP, output_tokens=4)
                if "无关新问题" in last:
                    return ModelTurnResult("独立任务完成", ModelFinishReason.STOP, output_tokens=4)
                if "不用停" in last:
                    return ModelTurnResult("不停机阶段汇报完成", ModelFinishReason.STOP, output_tokens=4)
                tool_count = sum(1 for m in messages if m.role.value == "tool")
                if tool_count == 0:
                    return ModelTurnResult("", ModelFinishReason.TOOL_CALLS, (ToolCallProposal("c1", "bash", {"command": "write_stage"}),), output_tokens=4)
                if not allow_e1_finish.is_set():
                    e1_step2_waiting.set()
                    await allow_e1_finish.wait()
                return ModelTurnResult("E1 最终完整完成", ModelFinishReason.STOP, output_tokens=6)

        repository, trigger, app = _build_worker(
            tmp_path,
            ScenarioModel(),
            store=store,
            sandbox_factory=lambda inputs, **kw: InMemorySandbox(inputs),
        )
        headers = {"X-User-ID": "alice"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as client:
            r1 = await client.post("/v1/executions", json={"request_id": "e1", "goal": "长耗时主任务"})
            e1_id = r1.json()["execution_id"]
            await asyncio.wait_for(e1_step2_waiting.wait(), timeout=2)

            # A13: 无关新任务
            r2 = await client.post("/v1/executions", json={"request_id": "e2", "goal": "无关新问题", "context_execution_ids": [e1_id]})
            e2_id = r2.json()["execution_id"]
            # 等待 E2 完结，同时 E1 未被停机取消
            for _ in range(40):
                s2 = (await client.get(f"/v1/executions/{e2_id}")).json()
                if s2["state"] == "ended":
                    break
                await asyncio.sleep(0.05)
            assert s2["outcome"] == "complete"
            s1_mid = (await client.get(f"/v1/executions/{e1_id}")).json()
            assert s1_mid["state"] == "running"

            # A5: 不停机阶段汇报
            r3 = await client.post("/v1/executions", json={"request_id": "e3", "goal": "不用停，出个阶段报告", "context_execution_ids": [e1_id]})
            e3_id = r3.json()["execution_id"]
            for _ in range(40):
                s3 = (await client.get(f"/v1/executions/{e3_id}")).json()
                if s3["state"] == "ended":
                    break
                await asyncio.sleep(0.05)
            assert s3["outcome"] == "complete"
            assert s3["completion_scope"] == "stage_delivery"

            allow_e1_finish.set()
            await asyncio.wait_for(trigger.wait_for_idle(), timeout=3)
            s1_end = (await client.get(f"/v1/executions/{e1_id}")).json()
            assert s1_end["state"] == "ended"
            assert s1_end["outcome"] == "complete"
            assert s1_end["final_answer"] == "E1 最终完整完成"

        await trigger.close()
        repository.close()

    asyncio.run(scenario())


def test_a8_inflight_tool_finishes_within_drain_without_unknown(tmp_path) -> None:
    """A8：工具执行期间收到按钮暂停，宽限期内自然返回后保留真实退出码且不标为 unknown。"""
    async def scenario() -> None:
        store = MemoryStore()
        slow_started = asyncio.Event()
        slow_release = asyncio.Event()

        class ToolModel:
            async def generate(self, messages, tools=(), max_output_tokens=None):
                return ModelTurnResult("", ModelFinishReason.TOOL_CALLS, (ToolCallProposal("c1", "bash", {"command": "slow"}),), output_tokens=4)

        repository, trigger, app = _build_worker(
            tmp_path,
            ToolModel(),
            store=store,
            sandbox_factory=lambda inputs, **kw: InMemorySandbox(inputs, slow_tool_event=slow_started, slow_tool_release=slow_release),
            drain_timeout=1.5,
        )
        headers = {"X-User-ID": "alice"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as client:
            r1 = await client.post("/v1/executions", json={"request_id": "e1", "goal": "跑慢工具"})
            e1_id = r1.json()["execution_id"]
            await asyncio.wait_for(slow_started.wait(), timeout=2)

            ctrl = await client.post(f"/v1/executions/{e1_id}/controls", json={"request_id": "p1", "action": "pause"})
            assert ctrl.status_code == 202
            await asyncio.sleep(0.05)
            slow_release.set()
            await asyncio.wait_for(trigger.wait_for_idle(), timeout=3)

            e1 = (await client.get(f"/v1/executions/{e1_id}")).json()
            assert e1["state"] == "paused"
            assert not await repository.has_unknown_tool_actions(e1_id)
            with repository._sessions() as session:
                rows = session.query(_ToolActionRow).filter_by(execution_id=e1_id).all()
                assert len(rows) == 1
                assert rows[0].status in {"finished", "checkpointed"}
                assert rows[0].exit_code == 0

        await trigger.close()
        repository.close()

    asyncio.run(scenario())


def test_a10_cancel_coordinating_execution_releases_barrier_and_p1_skill_short_circuit(tmp_path) -> None:
    """A10 & P1-3：协调期取消自动解障；锁定 Skill 下线暂停后发继续零步数保持 paused；历史缺外部工具权限暂停可恢复不死锁。"""
    async def scenario() -> None:
        model_calls = 0

        class ResumableIntentModel:
            async def generate(self, messages, tools=(), max_output_tokens=None):
                nonlocal model_calls
                if messages and "分类为对关联前序执行的处理动作" in (messages[-1].content or ""):
                    await asyncio.Future()
                model_calls += 1
                # 仅在恢复旧外部工具缺权执行时被调用，确认无 web_search 也能收口
                assert "web_search" not in {t.name for t in tools}
                return ModelTurnResult("已根据已有信息直接回答", ModelFinishReason.STOP, output_tokens=6)

        repository, trigger, app = _build_worker(tmp_path, ResumableIntentModel(), store=MemoryStore(), drain_timeout=0.5)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers={"X-User-ID": "alice"}) as client:
            # 构造一个因锁定 Skill 下线暂停的前序 E1
            await repository.create_execution(
                __import__("application.ports.execution_repository", fromlist=["CreateExecutionCommand"]).CreateExecutionCommand(
                    "e_skill", "alice", "req-skill", "d1", "查天气", 5,
                )
            )
            leased = await repository.claim_execution("e_skill", "w1", 45)
            await repository.pause_execution(
                execution_id="e_skill", expected_epoch=leased.epoch, expected_intent_version=leased.intent_version,
                used_model_steps=1, reason="已锁定的 Skill `s1@1.0.0` 已下线或被撤权，请恢复授权或显式指定切换版本",
            )
            # P1-3: 发「继续」且未解决 Skill 阻塞 -> 零步数保持 e_skill 为 paused
            cont = await client.post("/v1/executions", json={"request_id": "req-cont", "goal": "继续", "context_execution_ids": ["e_skill"]})
            await asyncio.wait_for(trigger.wait_for_idle(), timeout=2)
            cont_data = (await client.get(f"/v1/executions/{cont.json()['execution_id']}")).json()
            assert cont_data["outcome"] == "complete"
            assert cont_data["completion_scope"] == "control_action"
            assert cont_data["progress"]["used_model_steps"] == 0
            assert "s1@1.0.0" in (cont_data["final_answer"] or "")
            assert (await client.get("/v1/executions/e_skill")).json()["state"] == "paused"
            assert model_calls == 0

            # 历史因“缺少外部工具权限：web_search”暂停的执行：点击“继续”(resume) 不死锁，正常恢复完成
            await repository.create_execution(
                __import__("application.ports.execution_repository", fromlist=["CreateExecutionCommand"]).CreateExecutionCommand(
                    "e_legacy_perm", "alice", "req-legacy", "d1", "查天气", 5,
                )
            )
            leased_legacy = await repository.claim_execution("e_legacy_perm", "w1", 45)
            await repository.pause_execution(
                execution_id="e_legacy_perm", expected_epoch=leased_legacy.epoch, expected_intent_version=leased_legacy.intent_version,
                used_model_steps=1, reason="缺少外部工具权限：web_search",
            )
            await repository.release_execution("e_legacy_perm", "w1", leased_legacy.epoch)
            resume_resp = await client.post("/v1/executions/e_legacy_perm/controls", json={"request_id": "r-legacy", "action": "resume"})
            assert resume_resp.status_code == 202
            await asyncio.wait_for(trigger.wait_for_idle(), timeout=2)
            legacy_data = (await client.get("/v1/executions/e_legacy_perm")).json()
            assert legacy_data["state"] == "ended"
            assert legacy_data["outcome"] == "complete"
            assert legacy_data["pause_reason"] is None
            assert model_calls == 1

            # A10: 协调期取消自动解障
            await repository.create_execution(
                __import__("application.ports.execution_repository", fromlist=["CreateExecutionCommand"]).CreateExecutionCommand(
                    "e_running", "alice", "req-run", "d2", "长任务", 5,
                )
            )
            e2_resp = await client.post("/v1/executions", json={"request_id": "req-e2", "goal": "请把前面改一下", "context_execution_ids": ["e_running"]})
            e2_id = e2_resp.json()["execution_id"]
            await asyncio.sleep(0.05)
            assert (await repository.get_execution("e_running", "alice")).barrier_by_execution_id == e2_id
            cancel_resp = await client.post(f"/v1/executions/{e2_id}/controls", json={"request_id": "c-e2", "action": "cancel"})
            assert cancel_resp.status_code == 202
            await asyncio.wait_for(trigger.wait_for_idle(), timeout=2)
            assert (await repository.get_execution("e_running", "alice")).barrier_by_execution_id is None

        await trigger.close()
        repository.close()

    asyncio.run(scenario())


def test_p1_workspace_overflow_degrades_gracefully(tmp_path) -> None:
    """P1-6：工作区归档超限时降级跳过全量归档并标记 has_unconfirmed_gap=True，不阻断交接。"""
    async def scenario() -> None:
        store = MemoryStore()
        waiting = asyncio.Event()

        class WaitModel:
            async def generate(self, messages, tools=(), max_output_tokens=None):
                if not any(m.role.value == "tool" for m in messages):
                    return ModelTurnResult("", ModelFinishReason.TOOL_CALLS, (ToolCallProposal("c1", "bash", {"command": "noop"}),), output_tokens=4)
                waiting.set()
                await asyncio.Future()

        repository, trigger, app = _build_worker(
            tmp_path,
            WaitModel(),
            store=store,
            sandbox_factory=lambda inputs, **kw: InMemorySandbox(
                inputs, max_workspace_archive_bytes=5, work_files={"big.txt": b"0123456789" * 10}
            ),
            drain_timeout=0.5,
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers={"X-User-ID": "alice"}) as client:
            r1 = await client.post("/v1/executions", json={"request_id": "big-1", "goal": "生成大文件"})
            e1_id = r1.json()["execution_id"]
            await asyncio.wait_for(waiting.wait(), timeout=2)
            await client.post("/v1/executions", json={"request_id": "big-p", "goal": "暂停", "context_execution_ids": [e1_id]})
            await asyncio.wait_for(trigger.wait_for_idle(), timeout=2)

            e1 = await repository.get_execution(e1_id, "alice")
            assert e1.state is ExecutionState.PAUSED
            snap = await repository.get_stage_snapshot(e1.latest_snapshot_id)
            assert snap is not None
            assert snap.workspace_object_key is None
            assert snap.progress["has_unconfirmed_gap"] is True
            assert len(snap.stage_artifacts) == 1

        await trigger.close()
        repository.close()

    asyncio.run(scenario())


def test_stage_snapshot_handover_messages_inherited_by_successor(tmp_path) -> None:
    """阶段快照保存的 handover_messages 必须注入后续 stage_delivery 与接棒执行，避免从零重算。"""
    async def scenario() -> None:
        store = MemoryStore()
        e1_waiting = asyncio.Event()
        seen_stage_prompt: list[str] = []

        class InheritModel:
            async def generate(self, messages, tools=(), max_output_tokens=None):
                last = messages[-1].content if messages else ""
                if "将用户本条消息分类为对关联前序执行的处理动作" in last:
                    return ModelTurnResult('{"action":"stage_pause"}', ModelFinishReason.STOP, output_tokens=4)
                if "阶段性结果" in last:
                    seen_stage_prompt.append(last)
                    return ModelTurnResult("汇总已有阶段结论：共165914行。", ModelFinishReason.STOP, output_tokens=8)
                tool_count = sum(1 for m in messages if m.role.value == "tool")
                if tool_count == 0:
                    return ModelTurnResult(
                        "",
                        ModelFinishReason.TOOL_CALLS,
                        (ToolCallProposal("c1", "bash", {"command": "write_stage"}),),
                        output_tokens=4,
                    )
                e1_waiting.set()
                await asyncio.Future()

        repository, trigger, app = _build_worker(
            tmp_path,
            InheritModel(),
            store=store,
            sandbox_factory=lambda inputs, **kw: InMemorySandbox(inputs),
        )
        headers = {"X-User-ID": "alice"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as client:
            r1 = await client.post("/v1/executions", json={"request_id": "inh-1", "goal": "分析表格行数"})
            e1_id = r1.json()["execution_id"]
            await asyncio.wait_for(e1_waiting.wait(), timeout=2)

            r2 = await client.post(
                "/v1/executions",
                json={"request_id": "inh-2", "goal": "把分析到的阶段性结果给我一下", "context_execution_ids": [e1_id]},
            )
            e2_id = r2.json()["execution_id"]
            await asyncio.wait_for(trigger.wait_for_idle(), timeout=3)

            e2 = (await client.get(f"/v1/executions/{e2_id}")).json()
            assert e2["state"] == "ended"
            assert e2["outcome"] == "complete"
            assert e2["completion_scope"] == "stage_delivery"
            assert seen_stage_prompt
            assert "前序执行已完成的阶段分析轨迹" in seen_stage_prompt[0]
            assert "write_stage" in seen_stage_prompt[0]
            assert "wrote stage_notes.md" in seen_stage_prompt[0]

        await trigger.close()
        repository.close()

    asyncio.run(scenario())
