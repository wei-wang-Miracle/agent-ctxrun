"""协作式排空期间保留租约，并等待在途工作自然收束。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import time

import pytest

from application import execution as execution_module
from application.execution import _supervise
from application.ports.execution_repository import ControlAction, ExecutionSnapshot
from core.execution import ExecutionState


def _execution(**changes) -> ExecutionSnapshot:
    snapshot = ExecutionSnapshot(
        execution_id="exec-drain",
        user_id="alice",
        state=ExecutionState.RUNNING,
        outcome=None,
        epoch=1,
        intent_version=1,
        used_model_steps=0,
        max_model_steps=5,
        goal="test",
    )
    return replace(snapshot, **changes)


class _Repository:
    def __init__(self, current: ExecutionSnapshot) -> None:
        self.current = current
        self.renewals = 0
        self.applied_controls = 0

    async def renew_execution(self, execution_id, holder, epoch, ttl):
        self.renewals += 1
        return True

    async def get_execution_for_worker(self, execution_id):
        return self.current

    async def apply_control(self, execution_id, epoch):
        self.applied_controls += 1
        return True


@pytest.mark.parametrize(
    "signal",
    [
        {"pending_control": ControlAction.PAUSE},
        {"handover_command": {"action": "handover", "target_execution_id": "exec-next"}},
    ],
    ids=["control", "handover"],
)
def test_supervisor_drains_work_and_renews_lease(signal, monkeypatch) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(execution_module, "HEARTBEAT_SECONDS", 0.02)
        monkeypatch.setattr(execution_module, "CONTROL_POLL_SECONDS", 0.005)
        monkeypatch.setattr(execution_module, "DRAIN_TIMEOUT_SECONDS", 0.2, raising=False)
        repository = _Repository(_execution(**signal))
        work_finished = asyncio.Event()
        work_cancelled = asyncio.Event()

        async def execute(_):
            try:
                await asyncio.sleep(0.07)
                work_finished.set()
            except asyncio.CancelledError:
                work_cancelled.set()
                raise

        await _supervise(
            repository,
            "holder",
            _execution(),
            execute,
            asyncio.get_running_loop().time() + 1,
        )

        assert work_finished.is_set()
        assert not work_cancelled.is_set()
        assert repository.renewals >= 1
        assert repository.applied_controls == (1 if "pending_control" in signal else 0)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "signal",
    [
        {"pending_control": ControlAction.CANCEL},
        {"handover_command": {"action": "handover", "target_execution_id": "exec-next"}},
    ],
    ids=["control", "handover"],
)
def test_supervisor_cancels_only_after_drain_timeout(signal, monkeypatch) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(execution_module, "HEARTBEAT_SECONDS", 0.02)
        monkeypatch.setattr(execution_module, "CONTROL_POLL_SECONDS", 0.005)
        monkeypatch.setattr(execution_module, "DRAIN_TIMEOUT_SECONDS", 0.06, raising=False)
        repository = _Repository(_execution(**signal))
        started_at = time.monotonic()
        canceled_after: list[float] = []

        async def execute(_):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                canceled_after.append(time.monotonic() - started_at)
                raise

        await _supervise(
            repository,
            "holder",
            _execution(),
            execute,
            asyncio.get_running_loop().time() + 1,
        )

        assert len(canceled_after) == 1
        assert canceled_after[0] >= 0.05
        assert canceled_after[0] < 0.3
        assert repository.applied_controls == (1 if "pending_control" in signal else 0)

    asyncio.run(scenario())
