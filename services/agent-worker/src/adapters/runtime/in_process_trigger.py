"""
模块定位：adapters.runtime 层 —— 进程内执行触发器。
核心职责：接收已持久化执行标识并异步调度执行回调，支持关闭时等待在途任务。
设计边界：按业务账本补扫待领取执行，领取和续租由执行用例负责。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable


logger = logging.getLogger(__name__)

_COORDINATION_PHASES = frozenset(
    {"pending_intent", "waiting_handover", "completed_control"}
)


class InProcessExecutionTrigger:
    """在同一进程中异步启动任务并跟踪其生命周期。"""

    def __init__(self, handler: Callable[[str], Awaitable[None]], *,
        max_concurrent: int = 2,
        max_concurrent_coordination: int = 1,
        get_coordination_phase: Callable[[str], Awaitable[str | None]] | None = None,
        list_claimable: Callable[[], Awaitable[list[str]]] | None = None,
    ) -> None:
        """注入任务回调、协调阶段读取器与相互独立的业务/协调并发闸门。"""
        self._handler = handler
        self._get_coordination_phase = get_coordination_phase
        self._list_claimable = list_claimable
        self._recovery: asyncio.Task[None] | None = None
        self._closing = False
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._coordination_semaphore = asyncio.Semaphore(max_concurrent_coordination)
        self._tasks: set[asyncio.Task[None]] = set()
        self._scheduled: set[str] = set()
        # 记录任务仍在运行期间新到达的触发请求，待本轮结束后立即补派一次而不等轮询。
        self._reschedule: set[str] = set()

    async def start(self) -> None:
        """启动后台待领取扫描协程，兜底接管租约过期或异常中断的任务。"""
        if self._list_claimable is not None and self._recovery is None:
            self._recovery = asyncio.create_task(self._recover(self._list_claimable))

    async def _recover(self, list_claimable: Callable[[], Awaitable[list[str]]]) -> None:
        """周期扫描账本中可领取的执行并重新投入进程内调度。"""
        while True:
            try:
                for execution_id in await list_claimable():
                    await self.trigger(execution_id)
            except Exception as error:
                logger.warning("扫描待领取执行失败（%s）", type(error).__name__)
            await asyncio.sleep(2)

    async def trigger(self, execution_id: str) -> None:
        """把已受理执行放入当前进程的受限并发调度。"""
        if self._closing:
            return
        if execution_id in self._scheduled:
            # 同一执行已在队列或运行中，记录重调度标记以便结束时立刻重查最新控制状态。
            self._reschedule.add(execution_id)
            return
        self._schedule(execution_id)

    def _schedule(self, execution_id: str) -> None:
        """在当前事件循环创建受并发闸门约束的执行协程并登记完成回调。"""
        self._scheduled.add(execution_id)

        async def run() -> None:
            """在并发名额内运行回调并避免异常文本泄露到日志。"""
            # 即将读取最新账本前清除排队期间合并的重复触发标记。
            self._reschedule.discard(execution_id)
            phase = None
            while True:
                if self._get_coordination_phase is not None:
                    try:
                        phase = await self._get_coordination_phase(execution_id)
                    except Exception as error:
                        logger.warning("读取执行协调阶段失败（%s）", type(error).__name__)
                        return
                semaphore = (
                    self._coordination_semaphore
                    if phase in _COORDINATION_PHASES
                    else self._semaphore
                )
                await semaphore.acquire()
                if self._get_coordination_phase is None:
                    break
                try:
                    current_phase = await self._get_coordination_phase(execution_id)
                except Exception as error:
                    semaphore.release()
                    logger.warning("读取执行协调阶段失败（%s）", type(error).__name__)
                    return
                if (current_phase in _COORDINATION_PHASES) != (phase in _COORDINATION_PHASES):
                    semaphore.release()
                    continue
                phase = current_phase
                break

            try:
                await self._handler(execution_id)
                if phase in _COORDINATION_PHASES:
                    current_phase = await self._get_coordination_phase(execution_id)
                    if current_phase == "executing" and not self._closing:
                        self._reschedule.add(execution_id)
            except Exception as error:
                # 外部驱动异常可能携带连接信息；只记录异常类型，不转储异常文本或请求内容。
                logger.error("后台执行回调异常（%s）", type(error).__name__)
            finally:
                semaphore.release()

        task = asyncio.create_task(run(), name=f"execution:{execution_id}")
        self._tasks.add(task)

        def forget_finished(completed: asyncio.Task[None]) -> None:
            """任务结束后释放去重集合，并在存在新唤醒标记时立即补派下一轮。"""
            self._tasks.discard(completed)
            self._scheduled.discard(execution_id)
            if execution_id in self._reschedule and not self._closing:
                self._reschedule.discard(execution_id)
                self._schedule(execution_id)

        task.add_done_callback(forget_finished)

    async def wait_for_idle(self) -> None:
        """等待当前已调度任务全部结束，供测试和优雅关闭使用。"""
        while self._tasks:
            pending = tuple(task for task in self._tasks if not task.done())
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            else:
                # 若任务已结束但完成回调尚在就绪队列等待执行，则让出一次事件循环让回调完成清理或补派。
                await asyncio.sleep(0)

    async def close(self) -> None:
        """停止扫描及派发，等待取消在途执行后释放资源。"""
        self._closing = True
        self._reschedule.clear()
        if self._recovery is not None:
            self._recovery.cancel()
            await asyncio.gather(self._recovery, return_exceptions=True)
        for task in self._tasks:
            task.cancel()
        await self.wait_for_idle()
