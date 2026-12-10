"""
模块定位：洋葱架构 core 层 —— 无进展循环检测守卫（参考 DeerFlow `LoopDetectionMiddleware`）。
核心职责：
    1. 按 `(tool_name, args_digest, result_fingerprint)` 滑动窗口检测工具调用是否原地踏步；
    2. 区分“覆盖范围在向前推进的多批处理（正常推进）”与“参数结果反复雷同的无进展死循环”；
    3. 收到有效纠偏改变做法时支持重置单步无进展计数，同时绝不清零全局步数预算。
设计边界：纯内存状态跟踪器，不接触数据库、模型客户端或沙箱进程。
协作关系：被 `adapters/graph/` 与 `application/` 在每次工具批处理后调用。
"""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass
from enum import StrEnum
import hashlib
import json
from typing import Any


class LoopAction(StrEnum):
    """无进展循环检测器的处置动作。"""

    ALLOW = "allow"
    WARN = "warn"
    HARD_STOP = "hard_stop"


@dataclass(frozen=True, slots=True)
class LoopDecision:
    """单次记录动作与结果指纹后的循环守卫裁决。"""

    action: LoopAction
    repeat_count: int
    reason: str = ""


def fingerprint_tool_step(tool_name: str, arguments: dict[str, Any], result_text: str) -> str:
    """
    功能：生成单个工具调用“动作+参数+结果”的稳定指纹。
    作用：当多批处理每次处理不同切片或得到新结果时，指纹必然不同，不会被误判为死循环；
          只有工具、参数和返回结果完全重复时才会命中同一指纹。
    """
    canonical = json.dumps(
        {"tool": tool_name, "arguments": arguments, "result": result_text},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class LoopProgressGuard:
    """
    功能：基于滑动窗口的工具调用无进展检测器。
    作用：在合理多批处理下允许上百次不同范围的同类工具调用，而在持续原地踏步时及时警告并硬拦截。
    """

    def __init__(
        self,
        *,
        window_size: int = 12,
        warn_threshold: int = 3,
        hard_limit: int = 5,
    ) -> None:
        """初始化滑动窗口容量与警告/硬停阈值。"""
        if warn_threshold < 2 or hard_limit <= warn_threshold:
            raise ValueError("须满足 2 <= warn_threshold < hard_limit")
        self._window: deque[str] = deque(maxlen=window_size)
        self._warn_threshold = warn_threshold
        self._hard_limit = hard_limit

    def record(self, tool_name: str, arguments: dict[str, Any], result_text: str) -> LoopDecision:
        """记录一次工具执行指纹并返回放行、警告或强制终止裁决。"""
        fp = fingerprint_tool_step(tool_name, arguments, result_text)
        self._window.append(fp)
        count = Counter(self._window)[fp]
        if count >= self._hard_limit:
            return LoopDecision(
                action=LoopAction.HARD_STOP,
                repeat_count=count,
                reason=f"工具 {tool_name} 使用相同参数与相同结果连续无进展重复 {count} 次，触发无进展硬终止",
            )
        if count >= self._warn_threshold:
            return LoopDecision(
                action=LoopAction.WARN,
                repeat_count=count,
                reason=f"检测到工具 {tool_name} 参数与结果连续重复 {count} 次，请调整参数、切换思路或直接收尾",
            )
        return LoopDecision(action=LoopAction.ALLOW, repeat_count=count)

    def reset_for_correction(self) -> None:
        """收到有效纠偏改变处理方式时重置无进展窗口计数（不重置全局模型步数预算）。"""
        self._window.clear()
