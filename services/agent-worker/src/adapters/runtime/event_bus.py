"""
模块定位：adapters.runtime 层 —— 进程内执行事件总线。
核心职责：为 SSE 订阅连接提供轻量、非阻塞的进程内广播队列，将已落库事件与瞬时模型增量毫秒级推送给前端。
设计边界：不负责持久化、不阻塞 Worker 主执行循环；队列背压时优先丢弃可丢的瞬时文本增量，保障关键轨迹与终态帧送达。
协作关系：在 `bootstrap/composition.py` 中创建并同时注入 `AgentExecutionRunner` 与 `adapters/inbound/api.py`。
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from application.ports.execution_events import ExecutionEventBusPort, ExecutionStreamFrame

# 单个 SSE 订阅者最大内存缓冲帧数；超限时优先丢弃瞬时 delta，避免慢客户端拖垮 Worker 内存
_SUBSCRIBER_QUEUE_MAXSIZE = 256


class InProcessExecutionEventBus(ExecutionEventBusPort):
    """基于 `asyncio.Queue` 的进程内非阻塞发布/订阅总线。"""

    def __init__(self, *, max_queue_size: int = _SUBSCRIBER_QUEUE_MAXSIZE) -> None:
        self._max_queue_size = max_queue_size
        self._subscribers: dict[str, set[asyncio.Queue[ExecutionStreamFrame]]] = defaultdict(set)

    def has_subscribers(self, execution_id: str) -> bool:
        """当前是否有客户端在线监听该执行的 SSE 流。"""
        return bool(self._subscribers.get(execution_id))

    def publish(self, execution_id: str, frame: ExecutionStreamFrame) -> None:
        """非阻塞广播事件帧；若某慢订阅者队列已满，瞬时增量直接跳过，关键事件腾挪最旧元素后写入。"""
        queues = self._subscribers.get(execution_id)
        if not queues:
            return
        is_ephemeral = frame.event in {"answer_delta", "thinking_delta"}
        for queue in tuple(queues):
            try:
                queue.put_nowait(frame)
            except asyncio.QueueFull:
                if is_ephemeral:
                    continue
                # 关键事件（持久化轨迹或终态通知）不可静默丢失：弹出最旧一帧为其腾位
                try:
                    queue.get_nowait()
                    queue.put_nowait(frame)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    continue

    @asynccontextmanager
    async def subscribe(self, execution_id: str) -> AsyncIterator[asyncio.Queue[ExecutionStreamFrame]]:
        """注册订阅队列并在连接断开或异常退出时自动注销，防止内存泄漏。"""
        queue: asyncio.Queue[ExecutionStreamFrame] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers[execution_id].add(queue)
        try:
            yield queue
        finally:
            subscribers = self._subscribers.get(execution_id)
            if subscribers is not None:
                subscribers.discard(queue)
                if not subscribers:
                    self._subscribers.pop(execution_id, None)
