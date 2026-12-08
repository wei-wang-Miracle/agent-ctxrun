"""
模块定位：adapters.runtime 层 —— 进程内执行触发器。
核心职责：接收已持久化执行标识并异步调度执行回调，支持关闭时等待在途任务。
设计边界：仅保证当前进程内调度；进程崩溃恢复与多进程接管属于 B 阶段。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable


logger = logging.getLogger(__name__)


class InProcessExecutionTrigger:
    """在同一进程中异步启动任务并跟踪其生命周期。"""

    def __init__(self, handler: Callable[[str], Awaitable[None]], *, max_concurrent: int = 2) -> None:
        """注入任务回调并配置当前进程的并发闸门。"""
        self._handler = handler
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._tasks: set[asyncio.Task[None]] = set()
        self._scheduled: set[str] = set()

    async def trigger(self, execution_id: str) -> None:
        """把已受理执行放入当前进程的受限并发调度。"""
        if execution_id in self._scheduled:
            return
        self._scheduled.add(execution_id)
        async def run() -> None:
            """在并发名额内运行回调并避免异常文本泄露到日志。"""
            async with self._semaphore:
                try:
                    await self._handler(execution_id)
                except Exception as error:
                    # 外部驱动异常可能携带连接信息；只记录异常类型，不转储异常文本或请求内容。
                    logger.error("后台执行回调异常（%s）", type(error).__name__)

        task = asyncio.create_task(run(), name=f"execution:{execution_id}")
        self._tasks.add(task)

        def forget_finished(completed: asyncio.Task[None]) -> None:
            """任务结束后释放去重集合中的进程内临时记录。"""
            self._tasks.discard(completed)
            self._scheduled.discard(execution_id)

        task.add_done_callback(forget_finished)

    async def wait_for_idle(self) -> None:
        """等待当前已调度任务全部结束，供测试和优雅关闭使用。"""
        while self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)

    async def close(self) -> None:
        """等待在途任务收尾，不在 A1 中引入重启恢复语义。"""
        await self.wait_for_idle()
