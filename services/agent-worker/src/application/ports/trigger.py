"""
模块定位：洋葱架构 application.ports 层 —— 执行唤醒触发器端口契约。
核心职责：解耦“控制面持久化受理”与“执行面异步启动运行”之间的运行时机制。
设计边界：只定义触发执行的最小异步通知接口；A 阶段由进程内触发器实现，B 阶段可无缝替换为监督器。
"""

from __future__ import annotations

from typing import Protocol


class ExecutionTriggerPort(Protocol):
    """
    功能：定义控制面受理新执行后唤醒后台执行循环的抽象端口。
    作用：确保 HTTP 接口只负责落库受理并立刻返回 `execution_id`，不把耗时执行绑死在请求线程上。
    """

    async def trigger(self, execution_id: str) -> None:
        """
        功能：异步唤醒指定 `execution_id` 对应的执行流程。
        参数：
            execution_id: 已持久化受理的执行唯一标识。
        返回：无返回值；仅负责投递唤醒信号或调度任务。
        """
        ...
