"""
模块定位：洋葱架构 core 层 —— 模型上下文窗口管理、长工具返回摘要策略与截断保护规则。
核心职责：
    1. 估算单轮请求载荷大小并按优先级保护必保项（最新要求、逐字保留原文、已发动作回执、产物引用）；
    2. 对超长工具返回执行“外置持久化引用 + 紧凑摘要”或“保留尾部退出码的首尾截断”（参考 DeerFlow `ToolOutputBudgetMiddleware`）；
    3. 在 `finish_reason == "length"` 时阻断半截工具调用派发，区分长正文续写与截断失败（参考 DeerFlow `ModelLengthFinishReasonMiddleware`）。
设计边界：纯文本、字符与数据模型计算，不调用具体分词器 SDK、网络或磁盘 I/O。
协作关系：被 `adapters/graph/` 与 `application/` 调用，把预算裁剪策略落实到模型入参与工具回传。
"""

from __future__ import annotations

from dataclasses import dataclass
import re


DEFAULT_TOOL_OUTPUT_CHAR_LIMIT = 12_000
_BASH_EXIT_MARKER_TAIL_RE = re.compile(r"(?:\nExit Code: -?\d+|\n?Command exited with code -?\d+|\n?\d+: .*)\s*$")


@dataclass(frozen=True, slots=True)
class ContextItem:
    """
    功能：描述准备送入模型的一段上下文条目及其不可丢弃等级。
    作用：确保窗口裁剪时只压缩普通历史对话，绝不误删最新要求或逐字保留的原文。
    """

    role: str
    content: str
    pinned: bool = False
    label: str = "history"


@dataclass(frozen=True, slots=True)
class ContextWindowPlan:
    """
    功能：表示上下文预算规划后的保留条目与溢出裁决。
    作用：告知执行层是否可直接调用模型，还是因为必保原文超限需要暂停澄清或直接失败。
    """

    items: tuple[ContextItem, ...]
    dropped_count: int
    overflow_action: str | None = None  # None | "pause" | "fail"
    reason: str = ""


@dataclass(frozen=True, slots=True)
class BudgetedToolOutput:
    """
    功能：表示经过长度治理后的工具返回文本与外置元信息。
    作用：向模型返回紧凑可读的预览和按需回查提示，避免单次大返回撑爆上下文窗口。
    """

    text: str
    was_truncated: bool
    external_path: str | None
    original_chars: int
    original_lines: int


def estimate_chars(text: str) -> int:
    """按字符数快速估算文本对上下文窗口的占用（作为模型无关的确定性下界尺度）。"""
    return len(text)


def fit_context_items(
    items: list[ContextItem],
    *,
    max_input_chars: int,
    can_user_narrow_scope: bool = True,
) -> ContextWindowPlan:
    """
    功能：按预算裁剪上下文条目，严格优先保留 `pinned=True` 的必保内容。
    作用：如果仅裁剪普通历史即可满足预算，返回精简后的条目；若 `pinned=True` 本身已超过窗口，
          根据任务是否可拆分返回 `"pause"`（请用户缩小范围）或 `"fail"`（不可行，绝不伪装成 `incomplete`）。
    """
    if max_input_chars < 1:
        raise ValueError("max_input_chars 必须大于等于 1")

    pinned_items = [item for item in items if item.pinned]
    pinned_chars = sum(estimate_chars(item.content) for item in pinned_items)

    if pinned_chars > max_input_chars:
        action = "pause" if can_user_narrow_scope else "fail"
        return ContextWindowPlan(
            items=tuple(pinned_items),
            dropped_count=len(items) - len(pinned_items),
            overflow_action=action,
            reason=(
                f"本轮必保原文与核心要求合计 {pinned_chars} 字符，已超过窗口预算 {max_input_chars}，"
                + ("请缩小对比范围或拆分后继续" if action == "pause" else "分段回查仍无法在单轮容纳，任务不可行")
            ),
        )

    # 先保住全部 pinned 条目，再从最近的历史条目开始反向填充剩余空间。
    remaining = max_input_chars - pinned_chars
    kept_indices: set[int] = {idx for idx, item in enumerate(items) if item.pinned}
    dropped = 0

    for idx in range(len(items) - 1, -1, -1):
        if idx in kept_indices:
            continue
        cost = estimate_chars(items[idx].content)
        if cost <= remaining:
            kept_indices.add(idx)
            remaining -= cost
        else:
            dropped += 1

    ordered = tuple(item for idx, item in enumerate(items) if idx in kept_indices)
    return ContextWindowPlan(items=ordered, dropped_count=dropped)


def format_tool_output_with_external_ref(
    raw_output: str,
    *,
    char_limit: int = DEFAULT_TOOL_OUTPUT_CHAR_LIMIT,
    external_path: str | None = None,
    head_chars: int = 2000,
    tail_chars: int = 1000,
) -> BudgetedToolOutput:
    """
    功能：处理过长工具输出——优先外置全量内容并生成结构化摘要，否则退回首尾保留截断。
    作用：参考 DeerFlow `ToolOutputBudgetMiddleware` 思路，既避免撑爆模型窗口，又提供可按需回查的路径与范围，
          同时在首尾截断时保留头尾信息（含 bash 返回末尾结果或退出码语义）。
    参数：
        raw_output: 原始工具返回文本。
        char_limit: 触发压缩/外置的字符阈值。
        external_path: 若已成功将完整内容写入外置存储/沙箱文件，传入其路径引用；否则为 None。
        head_chars: 预览保留的头部字符数。
        tail_chars: 预览保留的尾部字符数。
    返回：
        BudgetedToolOutput：替换给模型的紧凑文本与统计元信息。
    """
    total_chars = len(raw_output)
    total_lines = raw_output.count("\n") + (1 if raw_output else 0)
    if total_chars <= char_limit:
        return BudgetedToolOutput(
            text=raw_output,
            was_truncated=False,
            external_path=None,
            original_chars=total_chars,
            original_lines=total_lines,
        )

    head = raw_output[:head_chars]
    tail = raw_output[-tail_chars:] if tail_chars > 0 else ""
    omitted_chars = max(0, total_chars - len(head) - len(tail))

    if external_path:
        summary = (
            f"[工具输出过长已外置] 共 {total_chars} 字符（{total_lines} 行）。\n"
            f"完整脱敏输出已保存至：{external_path}\n"
            f"如需回查细节，请使用 read 读取该文件，或用 bash 执行 `sed -n '起行,止行p' {external_path}` 分段查看。\n"
            f"--- 头部预览 ({len(head)} 字符) ---\n{head}\n"
            f"--- 中间省略 {omitted_chars} 字符 ---\n"
            f"--- 尾部预览 ({len(tail)} 字符) ---\n{tail}"
        )
    else:
        summary = (
            f"[工具输出已执行首尾截断] 共 {total_chars} 字符（{total_lines} 行），中间省略 {omitted_chars} 字符。\n"
            f"{head}\n...\n{tail}"
        )

    return BudgetedToolOutput(
        text=summary,
        was_truncated=True,
        external_path=external_path,
        original_chars=total_chars,
        original_lines=total_lines,
    )
