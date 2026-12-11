"""
模块定位：application 执行用例行为测试。
核心职责：验证控制面创建后触发一次模型调用并持久化完成答复。
设计边界：使用真实临时 SQL 仓储和模型替身，不访问外部服务。
"""

from __future__ import annotations

import asyncio

from sqlalchemy import create_engine

from adapters.graph.unified_graph import UnifiedExecutionGraph
from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
from adapters.runtime.in_process_trigger import InProcessExecutionTrigger
from application.agent_execution import AgentExecutionRunner
from application.control import ExecutionControl
from application.ports.execution_repository import CommitStepCommand, CreateExecutionCommand
from application.ports.model import ModelFinishReason, ModelTurnResult
from application.ports.execution_repository import ExecutionSnapshot
from core.execution import ExecutionOutcome, ExecutionState


class FixedModel:
    """为 HTTP 场景提供确定性文本响应并计数调用次数。"""
    def __init__(self) -> None:
        """初始化测试替身的响应和调用记录。"""
        self.calls = 0

    async def generate(self, messages, tools=(), max_output_tokens=None):
        """按模型端口契约返回固定答案，避免测试访问外部模型。"""
        self.calls += 1
        assert any("question" in message.content for message in messages)
        return ModelTurnResult("answer", ModelFinishReason.STOP, output_tokens=2)


def test_request_runs_once_and_replay_returns_persisted_answer(tmp_path) -> None:
    """验证首次受理触发一次推理，重放读取原执行结果。"""
    async def scenario() -> None:
        """组合临时数据库、触发器和模型替身执行 HTTP 场景。"""
        repository = SqlAlchemyExecutionRepository(create_engine(f"sqlite:///{tmp_path / 'flow.db'}"))
        repository.create_schema()
        model = FixedModel()
        runner = AgentExecutionRunner(repository, UnifiedExecutionGraph(None, model, 500))
        trigger = InProcessExecutionTrigger(runner.run_execution)
        control = ExecutionControl(repository, trigger, max_model_steps=2)

        first = await control.create(user_id="alice", request_id="req", goal="question")
        await trigger.wait_for_idle()
        replay = await control.create(user_id="alice", request_id="req", goal="question")
        stored = await control.get(user_id="alice", execution_id=first.execution.execution_id)

        assert first.is_replayed is False
        assert replay.is_replayed is True
        assert model.calls == 1
        assert stored.state.value == "ended"
        assert stored.outcome.value == "complete"
        assert stored.final_answer == "answer"
        await trigger.close()
        repository.close()

    asyncio.run(scenario())


def test_context_pause_phrase_routes_to_control_action_without_business_model_step(tmp_path) -> None:
    """纯暂停消息应由上下文协调快筛处理，并以回执完成本次介入。"""
    async def scenario() -> None:
        repository = SqlAlchemyExecutionRepository(create_engine(f"sqlite:///{tmp_path / 'context-pause.db'}"))
        repository.create_schema()
        await repository.create_execution(CreateExecutionCommand(
            "previous", "alice", "previous-req", "previous-digest", "原任务", 8,
        ))
        claimed = await repository.claim_execution("previous", "test-holder", 45)
        assert claimed is not None
        await repository.pause_execution(
            execution_id="previous", expected_epoch=claimed.epoch,
            expected_intent_version=claimed.intent_version, used_model_steps=0, reason="测试暂停",
        )
        previous = await repository.get_execution("previous", "alice")
        model = FixedModel()
        runner = AgentExecutionRunner(repository, UnifiedExecutionGraph(None, model, 500))
        await repository.create_execution(CreateExecutionCommand(
            "intervention", "alice", "req", "digest", "暂停", 2,
            context_execution_ids=("previous",),
        ))
        await runner.run_execution("intervention")
        stored = await repository.get_execution("intervention", "alice")
        assert stored.completion_scope == "control_action"
        assert stored.outcome is ExecutionOutcome.COMPLETE
        assert stored.used_model_steps == 0
        assert model.calls == 0
        assert previous.state is ExecutionState.PAUSED
        repository.close()

    asyncio.run(scenario())


def test_handover_timeout_fails_intervention_and_releases_predecessor_barrier(tmp_path, monkeypatch) -> None:
    """前序 worker 不回执时，协调在排空期限内失败并清除临时屏障。"""
    import application.agent_execution as agent_execution_module

    monkeypatch.setattr(agent_execution_module, "DRAIN_TIMEOUT_SECONDS", 0.02)
    repository = SqlAlchemyExecutionRepository(create_engine(f"sqlite:///{tmp_path / 'handover-timeout.db'}"))
    repository.create_schema()

    async def scenario() -> None:
        await repository.create_execution(
            CreateExecutionCommand("previous", "alice", "previous-req", "previous-digest", "原任务", 8)
        )
        previous_lease = await repository.claim_execution("previous", "stalled-worker", 45)
        assert previous_lease is not None
        await repository.create_execution(CreateExecutionCommand(
            "intervention", "alice", "req", "digest", "暂停", 2,
            context_execution_ids=("previous",),
        ))
        intervention_lease = await repository.claim_execution("intervention", "intervention-worker", 45)
        assert intervention_lease is not None
        assert intervention_lease.coordination_phase == "pending_intent"
        assert intervention_lease.context_execution_ids == ("previous",)
        runner = AgentExecutionRunner(repository, UnifiedExecutionGraph(None, FixedModel(), 500))

        await asyncio.wait_for(runner.run(intervention_lease), timeout=1)

        stored_intervention = await repository.get_execution("intervention", "alice")
        stored_previous = await repository.get_execution("previous", "alice")
        assert stored_intervention.state is ExecutionState.ENDED
        assert stored_intervention.outcome is ExecutionOutcome.FAILED
        assert stored_intervention.failure_reason == "前序未返回可验证的交接快照"
        assert stored_previous.state is ExecutionState.RUNNING
        assert stored_previous.barrier_by_execution_id is None
        assert stored_previous.handover_command is None

    try:
        asyncio.run(scenario())
    finally:
        repository.close()


def test_model_exception_is_recorded_without_leaking_exception_message(tmp_path) -> None:
    """验证供应商异常只以安全摘要进入执行失败事实。"""
    class BrokenModel:
        """模拟会抛出敏感错误文本的上游模型客户端。"""
        async def generate(self, messages, tools=(), max_output_tokens=None):
            """按模型端口契约返回固定答案，避免测试访问外部模型。"""
            raise RuntimeError("upstream error with secret marker")

    async def scenario() -> None:
        """组合临时数据库、触发器和模型替身执行 HTTP 场景。"""
        repository = SqlAlchemyExecutionRepository(create_engine(f"sqlite:///{tmp_path / 'failure.db'}"))
        repository.create_schema()
        runner = AgentExecutionRunner(repository, UnifiedExecutionGraph(None, BrokenModel(), 500))
        trigger = InProcessExecutionTrigger(runner.run_execution)
        control = ExecutionControl(repository, trigger, max_model_steps=1)
        created = await control.create(user_id="alice", request_id="req", goal="question")
        await trigger.wait_for_idle()
        stored = await control.get(user_id="alice", execution_id=created.execution.execution_id)

        assert stored.outcome.value == "failed"
        assert "RuntimeError" in stored.failure_reason
        assert "secret marker" not in stored.failure_reason
        await trigger.close()
        repository.close()

    asyncio.run(scenario())


def test_last_step_completion_and_non_stop_finish_reason(tmp_path) -> None:
    """
    功能：验证统一执行循环接入步数预算边界与长输出截断自动续写/超限失败裁决。
    作用：确保 `max_model_steps=1` 在第一步交付时仍判 `complete`，而持续截断耗尽预算后按 `failed` 退出。
    """
    class TruncatedModel:
        """返回长度截断标记 `LENGTH` 的模型替身。"""

        async def generate(self, messages, tools=(), max_output_tokens=None):
            """返回未完成交付的截断结果。"""
            return ModelTurnResult("partial", ModelFinishReason.LENGTH, output_tokens=16)

    async def scenario() -> None:
        """分别验证单步卡线成功与截断失败两条终态路径。"""
        repo_ok = SqlAlchemyExecutionRepository(create_engine(f"sqlite:///{tmp_path / 'last_step_ok.db'}"))
        repo_ok.create_schema()
        trigger_ok = InProcessExecutionTrigger(
            AgentExecutionRunner(repo_ok, UnifiedExecutionGraph(None, FixedModel(), 500)).run_execution
        )
        control_ok = ExecutionControl(repo_ok, trigger_ok, max_model_steps=1)

        ok_created = await control_ok.create(user_id="alice", request_id="req-ok", goal="question")
        await trigger_ok.wait_for_idle()
        ok_stored = await control_ok.get(user_id="alice", execution_id=ok_created.execution.execution_id)
        assert ok_stored.state.value == "ended"
        assert ok_stored.outcome.value == "complete"
        assert ok_stored.used_model_steps == 1
        await trigger_ok.close()
        repo_ok.close()

        repo_trunc = SqlAlchemyExecutionRepository(create_engine(f"sqlite:///{tmp_path / 'truncated.db'}"))
        repo_trunc.create_schema()
        trigger_trunc = InProcessExecutionTrigger(
            AgentExecutionRunner(repo_trunc, UnifiedExecutionGraph(None, TruncatedModel(), 500)).run_execution
        )
        control_trunc = ExecutionControl(repo_trunc, trigger_trunc, max_model_steps=2)

        trunc_created = await control_trunc.create(user_id="alice", request_id="req-trunc", goal="question")
        await trigger_trunc.wait_for_idle()
        trunc_stored = await control_trunc.get(user_id="alice", execution_id=trunc_created.execution.execution_id)
        assert trunc_stored.state.value == "ended"
        assert trunc_stored.outcome.value == "failed"
        assert trunc_stored.used_model_steps == 2
        assert "预算用尽" in (trunc_stored.failure_reason or "")
        await trigger_trunc.close()
        repo_trunc.close()

    asyncio.run(scenario())


def test_lost_lease_cancels_blocked_model(tmp_path, monkeypatch) -> None:
    import application.execution as execution_module

    monkeypatch.setattr(execution_module, "HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(execution_module, "LEASE_SECONDS", 1)
    repository = SqlAlchemyExecutionRepository(create_engine(f"sqlite:///{tmp_path / 'flow.db'}"))
    repository.create_schema()

    async def scenario() -> None:
        cancelled = asyncio.Event()
        model_started = asyncio.Event()

        class BlockedModel:
            async def generate(self, messages, tools=(), max_output_tokens=None):
                model_started.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()

        async def reject_renewal(execution_id, holder, epoch, ttl):
            await asyncio.wait_for(model_started.wait(), timeout=1)
            return False

        monkeypatch.setattr(repository, "renew_execution", reject_renewal)
        runner = AgentExecutionRunner(repository, UnifiedExecutionGraph(None, BlockedModel(), 500))
        await repository.create_execution(
            CreateExecutionCommand("blocked", "alice", "req", "digest", "question", 2)
        )
        await asyncio.wait_for(runner.run_execution("blocked"), timeout=2)
        assert cancelled.is_set()
        stored = await repository.get_execution("blocked", "alice")
        assert stored.outcome is None

    asyncio.run(scenario())
    repository.close()


def test_start_recovers_expired_execution_without_notification(tmp_path) -> None:
    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'restart.db'}")
    repository.create_schema()

    async def scenario() -> None:
        await repository.create_execution(
            CreateExecutionCommand("restart", "alice", "req", "digest", "question", 2)
        )
        expired = await repository.claim_execution("restart", "previous-worker", 0)
        model = FixedModel()
        runner = AgentExecutionRunner(repository, UnifiedExecutionGraph(None, model, 500))
        finished = asyncio.Event()

        async def execute(execution_id: str) -> None:
            await runner.run_execution(execution_id)
            finished.set()

        trigger = InProcessExecutionTrigger(
            execute, list_claimable=repository.list_claimable_executions
        )
        await trigger.start()
        try:
            await asyncio.wait_for(finished.wait(), timeout=2)
            stored = await repository.get_execution("restart", "alice")
            assert stored.epoch == expired.epoch + 1
            assert stored.final_answer == "answer"
            assert model.calls == 1
        finally:
            await trigger.close()

    try:
        asyncio.run(scenario())
    finally:
        repository.close()


def test_in_process_trigger_reschedules_immediately_when_triggered_during_run() -> None:
    """验证执行仍在运行时收到新的 trigger 通知（如控制指令唤醒），本轮结束会立即补跑而非干等补扫。"""
    async def scenario() -> None:
        first_started = asyncio.Event()
        allow_first_finish = asyncio.Event()
        second_finished = asyncio.Event()
        runs: list[str] = []

        async def handler(execution_id: str) -> None:
            runs.append(execution_id)
            if len(runs) == 1:
                first_started.set()
                await allow_first_finish.wait()
                return
            second_finished.set()

        trigger = InProcessExecutionTrigger(handler)
        try:
            await trigger.trigger("exec-reschedule")
            await asyncio.wait_for(first_started.wait(), timeout=1.0)
            # 在第一轮执行尚未退出（仍在 _scheduled 中）时模拟 accept_control 再次触发。
            await trigger.trigger("exec-reschedule")
            allow_first_finish.set()
            await asyncio.wait_for(second_finished.wait(), timeout=0.5)
            await trigger.wait_for_idle()
            assert runs == ["exec-reschedule", "exec-reschedule"]
        finally:
            await trigger.close()

    asyncio.run(scenario())


def test_coordination_trigger_has_independent_capacity_from_execution_slots() -> None:
    """所有协调阶段均使用独立槽位，在业务执行槽位占满时仍可推进。"""
    async def scenario() -> None:
        execution_started = asyncio.Event()
        release_execution = asyncio.Event()
        coordination_phases = {
            "pending": "pending_intent",
            "handover": "waiting_handover",
            "control": "completed_control",
        }
        coordination_started: set[str] = set()
        all_coordination_started = asyncio.Event()

        async def handler(execution_id: str) -> None:
            if execution_id == "business":
                execution_started.set()
                await release_execution.wait()
            else:
                coordination_started.add(execution_id)
                if len(coordination_started) == len(coordination_phases):
                    all_coordination_started.set()

        async def get_coordination_phase(execution_id: str) -> str:
            return coordination_phases.get(execution_id, "executing")

        trigger = InProcessExecutionTrigger(
            handler,
            max_concurrent=1,
            max_concurrent_coordination=1,
            get_coordination_phase=get_coordination_phase,
        )
        try:
            await trigger.trigger("business")
            await asyncio.wait_for(execution_started.wait(), timeout=1.0)
            for execution_id in coordination_phases:
                await trigger.trigger(execution_id)
            await asyncio.wait_for(all_coordination_started.wait(), timeout=0.5)
            assert coordination_started == set(coordination_phases)
        finally:
            release_execution.set()
            await trigger.close()

    asyncio.run(scenario())


def test_coordination_phase_transition_reschedules_into_execution_slot() -> None:
    """协调阶段结束并持久化进入 executing 后，触发器重新领取业务执行槽位。"""
    async def scenario() -> None:
        phase = "pending_intent"
        phases_seen: list[str] = []
        execution_finished = asyncio.Event()

        async def get_coordination_phase(execution_id: str) -> str:
            return phase

        async def handler(execution_id: str) -> None:
            nonlocal phase
            phases_seen.append(phase)
            if phase == "pending_intent":
                phase = "executing"
            else:
                execution_finished.set()

        trigger = InProcessExecutionTrigger(
            handler,
            get_coordination_phase=get_coordination_phase,
        )
        try:
            await trigger.trigger("intervention")
            await asyncio.wait_for(execution_finished.wait(), timeout=1.0)
            await trigger.wait_for_idle()
            assert phases_seen == ["pending_intent", "executing"]
        finally:
            await trigger.close()

    asyncio.run(scenario())
