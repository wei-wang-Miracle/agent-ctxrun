from __future__ import annotations

import asyncio

from adapters.runtime.in_process_trigger import InProcessExecutionTrigger


def test_queued_execution_rechecks_phase_before_entering_slot() -> None:
    """排队期间转为 executing 的执行应等业务槽位，不占用协调槽位。"""
    async def scenario() -> None:
        phases = {
            "business": "executing",
            "owner": "pending_intent",
            "queued": "pending_intent",
            "other-coordination": "pending_intent",
        }
        business_started = asyncio.Event()
        owner_started = asyncio.Event()
        release_business = asyncio.Event()
        release_owner = asyncio.Event()
        other_coordination_started = asyncio.Event()
        queued_started = asyncio.Event()
        release_queued = asyncio.Event()

        async def get_phase(execution_id: str) -> str:
            return phases[execution_id]

        async def handler(execution_id: str) -> None:
            if execution_id == "business":
                business_started.set()
                await release_business.wait()
            elif execution_id == "owner":
                owner_started.set()
                await release_owner.wait()
            elif execution_id == "queued":
                queued_started.set()
                await release_queued.wait()
            elif execution_id == "other-coordination":
                other_coordination_started.set()

        trigger = InProcessExecutionTrigger(
            handler,
            max_concurrent=1,
            max_concurrent_coordination=1,
            get_coordination_phase=get_phase,
        )
        try:
            await trigger.trigger("business")
            await asyncio.wait_for(business_started.wait(), timeout=1)
            await trigger.trigger("owner")
            await asyncio.wait_for(owner_started.wait(), timeout=1)
            await trigger.trigger("queued")
            await asyncio.sleep(0)

            phases["queued"] = "executing"
            release_owner.set()
            await asyncio.sleep(0.05)
            await trigger.trigger("other-coordination")

            await asyncio.wait_for(other_coordination_started.wait(), timeout=0.5)
            assert not queued_started.is_set()

            release_business.set()
            await asyncio.wait_for(queued_started.wait(), timeout=0.5)
        finally:
            release_business.set()
            release_owner.set()
            release_queued.set()
            await trigger.close()

    asyncio.run(scenario())
