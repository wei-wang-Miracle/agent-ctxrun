"""
模块定位：tests.adapters —— 语义滚动压缩器（`context_compactor.py`）、`UnifiedExecutionGraph` 与恢复/接力集成测试。
覆盖契约：验证 `compact_context_slice` 的正常压缩、禁工具/异常/无净缩减降级冷却，
          以及执行图端到端的 `context_compacted`、`context_budget_trimmed`、Token 基线校准与断点/交接恢复。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json

from adapters.graph.context_compactor import compact_context_slice
from adapters.graph.unified_graph import UnifiedExecutionGraph
from application.agent_execution import AgentExecutionRunner, _format_handover_progress
from application.ports.execution_repository import ExecutionSnapshot
from application.ports.model import (
    ModelFinishReason,
    ModelMessage,
    ModelTurnResult,
    ToolCallProposal,
)
from application.verification import prepare_file_task
from core.context_budget import BudgetMessage, CompactionSlice, CompactionState
from core.events import ExecutionEventInput
from core.execution import ExecutionOutcome, ExecutionState


def test_compact_context_slice_enforces_no_tools_and_fallbacks_on_bad_outputs() -> None:
    """验证摘要调用强制不传 tools，并在异常/误发工具/无净缩减时安全递增失败冷却计数。"""
    slice_obj = CompactionSlice(
        start_group_index=1,
        end_group_index=3,
        messages=(
            BudgetMessage(1, "assistant", "试错检索"),
            BudgetMessage(2, "tool", "大量无关试错数据 " * 60),
        ),
        estimated_tokens=600,
    )
    base_state = CompactionState().with_external_record(
        step_index=2,
        tool_name="knowledge_retrieval",
        path="/work/.tool_outputs/a1.json",
        fmt="json",
        chars=15000,
        lines=1,
    )

    class GoodCompactorModel:
        def __init__(self) -> None:
            self.received_tools = None

        async def generate(self, messages, tools, max_output_tokens):
            self.received_tools = tools
            return ModelTurnResult(
                content="## 1. 全局地图与已确认事实\n- 关键检索文件 [out_01]\n## 2. 已排除路径与避坑记录\n- 排除无关库\n## 3. 当前进展与未决待办\n- 待核对条款\n## 4. 按需回查索引提示\n- [out_01]",
                finish_reason=ModelFinishReason.STOP,
                input_tokens=500,
                output_tokens=80,
            )

    good_model = GoodCompactorModel()
    ok = asyncio.run(
        compact_context_slice(
            model=good_model,
            state=base_state,
            compaction_slice=slice_obj,
            current_step=4,
            goal="梳理规则",
            max_output_tokens=4000,
        )
    )
    assert good_model.received_tools == ()
    assert ok.status == "succeeded"
    assert ok.state.compaction_count == 1
    assert ok.state.compacted_up_to_group == 3
    assert ok.after_tokens < ok.before_tokens

    class ToolCallingBadModel:
        async def generate(self, messages, tools, max_output_tokens):
            return ModelTurnResult(
                content="不应执行",
                finish_reason=ModelFinishReason.TOOL_CALLS,
                tool_calls=(ToolCallProposal("bad", "bash", {"command": "ls"}, True),),
            )

    bad_tool = asyncio.run(
        compact_context_slice(
            model=ToolCallingBadModel(),
            state=base_state,
            compaction_slice=slice_obj,
            current_step=4,
            goal="梳理规则",
            max_output_tokens=4000,
        )
    )
    assert bad_tool.status == "failed_fallback"
    assert bad_tool.state.consecutive_failures == 1

    class BloatedBadModel:
        async def generate(self, messages, tools, max_output_tokens):
            return ModelTurnResult(
                content="膨胀无效摘要 " * 400,
                finish_reason=ModelFinishReason.STOP,
            )

    no_gain = asyncio.run(
        compact_context_slice(
            model=BloatedBadModel(),
            state=bad_tool.state,
            compaction_slice=slice_obj,
            current_step=5,
            goal="梳理规则",
            max_output_tokens=4000,
        )
    )
    assert no_gain.status == "failed_fallback"
    assert "未带来净缩减" in no_gain.error_reason
    assert no_gain.state.consecutive_failures == 2


def test_unified_graph_runs_compaction_persists_checkpoint_and_recovers() -> None:
    """
    验证 UnifiedExecutionGraph 完整闭环：
    1. 撞击高水位时触发语义 Compaction 并发射 context_compacted；
    2. model_step_started / model_step_finished 记录 Token 与缓存命中率；
    3. checkpoint 完整保存原始 messages 与 compaction_state，且恢复传入时直接复用不重复压缩。
    """
    emitted: list[ExecutionEventInput] = []
    saved_checkpoints: list[dict] = []

    class MultiStepCompactingModel:
        def __init__(self) -> None:
            self.main_calls = 0
            self.compact_calls = 0
            self.seen_projected_counts: list[int] = []

        async def generate(self, messages, tools, max_output_tokens):
            if tools == () and messages and "Working Memory Compactor" in messages[0].content:
                self.compact_calls += 1
                return ModelTurnResult(
                    content="## 1. 全局地图与已确认事实\n- 前序轮次已完成初查\n## 2. 已排除路径与避坑记录\n- 无\n## 3. 当前进展与未决待办\n- 继续汇总\n## 4. 按需回查索引提示\n- 无",
                    finish_reason=ModelFinishReason.STOP,
                    input_tokens=420,
                    output_tokens=60,
                )
            self.main_calls += 1
            self.seen_projected_counts.append(len(messages))
            if self.main_calls <= 4:
                return ModelTurnResult(
                    finish_reason=ModelFinishReason.TOOL_CALLS,
                    content="",
                    tool_calls=(
                        ToolCallProposal(
                            f"c{self.main_calls}",
                            "write",
                            {"path": f"/work/step_{self.main_calls}.txt", "content": "监管条款分析正文 " * 70},
                            True,
                        ),
                    ),
                    input_tokens=2000 + self.main_calls * 550,
                    cached_input_tokens=1600,
                    output_tokens=50,
                )
            return ModelTurnResult(
                finish_reason=ModelFinishReason.STOP,
                content="全部汇总完成",
                input_tokens=2200,
                cached_input_tokens=1900,
                output_tokens=30,
            )

    class FakeSandbox:
        def __init__(self, inputs, **kw):
            self.named_inputs = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def snapshot_workspace(self):
            return b"ws"

        async def restore_workspace(self, data):
            return None

        async def run(self, *args, data=b"", authorize=None):
            if authorize is not None:
                await authorize()
            if "find /work" in " ".join(args):
                return 0, b""
            return 0, b""

    async def scenario() -> None:
        model = MultiStepCompactingModel()
        # 8 个内置工具约 1705 tokens + prompt 约 450 tokens，每步写入约 560 tokens；
        # 设置 max_input_tokens=4200（72% 高水位=3024，28% 尾段=1176），第 4 步前必然触发 1 次 Compaction
        graph = UnifiedExecutionGraph(
            FakeSandbox,
            model,
            500,
            max_input_tokens=4200,
            compaction_enabled=True,
            compaction_trigger_ratio=0.72,
            compaction_keep_recent_ratio=0.28,
            hard_limit_ratio=0.92,
        )
        snap = ExecutionSnapshot("exec-cmp-e2e", "alice", ExecutionState.RUNNING, None, 1, 0, 0, 8, "梳理制度")
        plan = prepare_file_task([], None)

        async def ok_dispatch(u):
            return True

        async def ok_tool(a, t):
            return True

        async def ok_finish(a, rc):
            return None

        async def persist_cp(cp: dict) -> None:
            saved_checkpoints.append(cp)

        async def emit_ev(ev: ExecutionEventInput) -> None:
            emitted.append(ev)

        res = await graph.invoke(
            snap,
            [],
            plan,
            ok_dispatch,
            ok_tool,
            ok_finish,
            persist_checkpoint=persist_cp,
            emit_event=emit_ev,
        )
        assert res.final_answer == "全部汇总完成"
        assert model.compact_calls == 1
        assert model.main_calls == 5

        compact_events = [e for e in emitted if e.event_type == "context_compacted"]
        assert len(compact_events) == 1
        assert compact_events[0].payload["status"] == "succeeded"
        assert compact_events[0].payload["compacted_group_range"] == [1, 3]

        finished_events = [e for e in emitted if e.event_type == "model_step_finished"]
        assert finished_events[-1].payload["input_tokens"] == 2200
        assert finished_events[-1].payload["cached_input_tokens"] == 1900
        assert finished_events[-1].payload["cache_hit_ratio"] == round(1900 / 2200, 4)

        assert saved_checkpoints
        last_channels = saved_checkpoints[-1]["checkpoint"]["channel_values"]
        assert len(last_channels["messages"]) == 1 + 4 * 2  # 原始账本完整保留 9 条
        assert last_channels["compaction_state"]["compaction_count"] == 1

        # 模拟断点恢复：传入恢复后的 messages 与 compaction_state，模型可直接继续收尾且不重复触发压缩
        class ResumeModel:
            def __init__(self) -> None:
                self.saw_summary = False
                self.compact_called = False

            async def generate(self, messages, tools, max_output_tokens):
                if tools == () and messages and "Working Memory Compactor" in messages[0].content:
                    self.compact_called = True
                self.saw_summary = any("前序轮次已完成初查" in m.content for m in messages)
                return ModelTurnResult(finish_reason=ModelFinishReason.STOP, content="恢复后完成")

        resume_model = ResumeModel()
        graph2 = UnifiedExecutionGraph(
            FakeSandbox,
            resume_model,
            500,
            max_input_tokens=4200,
            compaction_enabled=True,
        )
        res2 = await graph2.invoke(
            ExecutionSnapshot("exec-cmp-e2e", "alice", ExecutionState.RUNNING, None, 1, 0, 4, 8, "梳理制度"),
            [],
            plan,
            ok_dispatch,
            ok_tool,
            ok_finish,
            resume=(last_channels["messages"], b"ws"),
            resume_compaction_state=last_channels["compaction_state"],
        )
        assert res2.final_answer == "恢复后完成"
        assert resume_model.saw_summary is True
        assert resume_model.compact_called is False

    asyncio.run(scenario())


def test_format_handover_progress_includes_compaction_summary_and_registry() -> None:
    """验证单向接力进度格式化兼容前序 Compaction 摘要与外置文件句柄。"""
    text = _format_handover_progress(
        {
            "compaction_summary": "## 1. 全局地图与已确认事实\n- 已锁定核心文件 [out_01]",
            "compaction_external_registry": [
                {"handle": "out_01", "tool_name": "knowledge_retrieval", "path": "/work/.tool_outputs/k1.json"}
            ],
            "handover_messages": [
                {"role": "assistant", "content": "准备输出报告", "tool_calls": []},
            ],
        }
    )
    assert "[前序工作记忆摘要]" in text
    assert "out_01" in text
    assert "/work/.tool_outputs/k1.json" in text
    assert "准备输出报告" in text


def test_unified_graph_falls_back_to_contiguous_hard_trim_on_compactor_error() -> None:
    """验证摘要模型异常或失败冷却后，执行图自动降级为严格连续硬安全阀并发射 context_budget_trimmed。"""
    emitted: list[ExecutionEventInput] = []

    class FailingCompactorModel:
        def __init__(self) -> None:
            self.main_calls = 0
            self.compact_calls = 0

        async def generate(self, messages, tools, max_output_tokens):
            if tools == () and messages and "Working Memory Compactor" in messages[0].content:
                self.compact_calls += 1
                raise RuntimeError("compactor timeout")
            self.main_calls += 1
            if self.main_calls <= 4:
                return ModelTurnResult(
                    finish_reason=ModelFinishReason.TOOL_CALLS,
                    content="",
                    tool_calls=(
                        ToolCallProposal(
                            f"c{self.main_calls}",
                            "write",
                            {"path": f"/work/f{self.main_calls}.txt", "content": "连续裁剪正文 " * 70},
                            True,
                        ),
                    ),
                )
            return ModelTurnResult(finish_reason=ModelFinishReason.STOP, content="降级完成")

    class FakeSandbox:
        def __init__(self, inputs, **kw):
            self.named_inputs = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def snapshot_workspace(self):
            return b""

        async def run(self, *args, data=b"", authorize=None):
            if authorize is not None:
                await authorize()
            if "find /work" in " ".join(args):
                return 0, b""
            return 0, b""

    async def scenario() -> None:
        model = FailingCompactorModel()
        graph = UnifiedExecutionGraph(
            FakeSandbox,
            model,
            500,
            max_input_tokens=3600,
            compaction_enabled=True,
            compaction_trigger_ratio=0.72,
            compaction_keep_recent_ratio=0.28,
            hard_limit_ratio=0.92,
        )
        snap = ExecutionSnapshot("exec-fallback-1", "alice", ExecutionState.RUNNING, None, 1, 0, 0, 8, "降级测试")
        plan = prepare_file_task([], None)

        async def ok_dispatch(u):
            return True

        async def ok_tool(a, t):
            return True

        async def ok_finish(a, rc):
            return None

        async def emit_ev(ev: ExecutionEventInput) -> None:
            emitted.append(ev)

        res = await graph.invoke(snap, [], plan, ok_dispatch, ok_tool, ok_finish, emit_event=emit_ev)
        assert res.final_answer == "降级完成"
        assert model.compact_calls >= 1
        failed_compact = [e for e in emitted if e.event_type == "context_compacted" and e.payload.get("status") == "failed_fallback"]
        assert len(failed_compact) >= 1
        trimmed_events = [e for e in emitted if e.event_type == "context_budget_trimmed"]
        assert len(trimmed_events) >= 1
        assert trimmed_events[-1].payload["dropped_messages"] > 0

    asyncio.run(scenario())


def test_agent_execution_runner_restores_compaction_state_from_checkpoint(tmp_path) -> None:
    """验证 AgentExecutionRunner 在断点恢复时从真实持久化 checkpoint 提取 compaction_state 并透传给执行图。"""
    from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
    from application.ports.execution_graph import ExecutionGraphResult
    from application.ports.execution_repository import CreateExecutionCommand

    repo = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'runner_cmp.db'}")
    repo.create_schema()

    saved_compaction = {
        "version": 1,
        "summary_text": "恢复的摘要",
        "compacted_up_to_group": 2,
        "compaction_count": 1,
        "last_compacted_step": 1,
        "consecutive_failures": 0,
        "external_registry": [],
        "active_directives": [],
        "last_real_input_tokens": None,
        "last_raw_estimated_tokens": None,
    }

    class FirstPauseGraph:
        async def invoke(
            self,
            execution,
            inputs,
            plan,
            record_dispatch,
            begin_tool,
            finish_tool,
            resume=None,
            save_step=None,
            persist_checkpoint=None,
            **kwargs,
        ):
            msgs = [{"role": "user", "content": "继续处理", "tool_calls": [], "tool_call_id": None, "name": None}]
            await record_dispatch(1)
            if save_step is not None:
                await save_step(msgs, b"")
            if persist_checkpoint is not None:
                await persist_checkpoint(
                    {
                        "version": 2,
                        "intent_version": execution.intent_version,
                        "checkpoint": {
                            "channel_values": {
                                "messages": msgs,
                                "compaction_state": saved_compaction,
                                "done": False,
                            }
                        },
                    }
                )
            return ExecutionGraphResult(used_model_steps=1, paused_reason="模拟人工介入暂停")

    captured_resume_state: list[dict | None] = []

    class RecordingResumeGraph:
        async def invoke(
            self,
            execution,
            inputs,
            plan,
            record_dispatch,
            begin_tool,
            finish_tool,
            resume=None,
            save_step=None,
            persist_checkpoint=None,
            **kwargs,
        ):
            captured_resume_state.append(kwargs.get("resume_compaction_state"))
            return ExecutionGraphResult(used_model_steps=execution.used_model_steps + 1, final_answer="已恢复完成")

    async def scenario() -> None:
        await repo.create_execution(
            CreateExecutionCommand(
                execution_id="exec-cmp-rec",
                user_id="alice",
                request_id="req-cmp-rec",
                payload_digest="digest-cmp-1",
                goal="继续处理",
                max_model_steps=5,
            )
        )
        claimed1 = await repo.claim_execution("exec-cmp-rec", "worker-1", 60.0)
        assert claimed1 is not None
        await AgentExecutionRunner(repo, FirstPauseGraph()).run(claimed1, ())
        await repo.release_execution("exec-cmp-rec", "worker-1", claimed1.epoch)

        paused = await repo.get_execution("exec-cmp-rec", "alice")
        assert paused.state is ExecutionState.PAUSED
        from application.ports.execution_repository import ControlAction, ControlCommand

        await repo.accept_control(ControlCommand("exec-cmp-rec", "alice", "req-resume-1", ControlAction.RESUME))

        claimed2 = await repo.claim_execution("exec-cmp-rec", "worker-2", 60.0)
        assert claimed2 is not None
        await AgentExecutionRunner(repo, RecordingResumeGraph()).run(claimed2, ())
        assert captured_resume_state == [saved_compaction]

        ended = await repo.get_execution("exec-cmp-rec", "alice")
        assert ended.state is ExecutionState.ENDED
        assert ended.outcome is ExecutionOutcome.COMPLETE
        assert ended.final_answer == "已恢复完成"

    asyncio.run(scenario())

