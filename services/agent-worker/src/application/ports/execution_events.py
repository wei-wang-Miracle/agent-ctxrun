"""
模块定位：application.ports 层 —— 执行事件实时广播端口契约。
核心职责：定义 Worker 进程内实时事件总线的抽象接口与流式帧类型，隔离 SSE 推送细节与应用执行逻辑。
设计边界：事件总线仅承担“低延迟通知”职责，绝不作为状态或交付物的权威来源；断线后一律以业务数据库账本为准恢复。
协作关系：由 `application/agent_execution.py` 写入事件与瞬时流增量，由 `adapters/inbound/api.py` 的 SSE 端点订阅消费，由 `adapters/runtime/event_bus.py` 提供默认进程内实现。
"""

from __future__ import annotations

import asyncio
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class ExecutionStreamFrame:
    """
    功能：描述通过 SSE 实时通道推送给订阅方的单帧消息。
    作用：明确区分带 `seq` 的权威持久化事件帧（`trace_event`）、不落库的瞬时增量帧（`thinking_delta`/`answer_delta`）与状态同步帧（`execution_state`）。
    """

    event: str  # "trace_event" | "thinking_delta" | "answer_delta" | "execution_state"
    data: dict[str, Any]
    event_id: int | None = None


class ExecutionEventBusPort(Protocol):
    """进程内执行事件发布/订阅端口。"""

    def publish(self, execution_id: str, frame: ExecutionStreamFrame) -> None:
        """向指定执行的所有在线订阅者非阻塞投递一帧实时消息。"""
        ...

    def has_subscribers(self, execution_id: str) -> bool:
        """判断当前是否存在正在监听该执行实时流的在线订阅者。"""
        ...

    def subscribe(self, execution_id: str) -> AbstractAsyncContextManager[asyncio.Queue[ExecutionStreamFrame]]:
        """订阅指定执行的实时事件流，退出上下文时自动回收订阅队列。"""
        ...
