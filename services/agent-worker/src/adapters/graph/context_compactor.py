"""
模块定位：adapters.graph 层 —— 语义滚动上下文压缩器（Context Compactor）。
核心职责：
    1. 当阶段一入参估算触发高水位（如 72%）时，将待移出活跃区的旧历史原子组与既有 `summary_text`
       交由模型合并重写为固定四段式结构化工作记忆（全局地图与已确认事实 / 已排除路径与避坑 /
       当前进展与未决待办 / 按需回查索引提示）；
    2. 在摘要调用中强制禁用工具（`tools=()`）并设置超时与体积缩减校验，防止摘要调用误发工具或越压越长；
    3. 当模型调用异常、超时、返回空内容、误发工具或摘要未带来净缩减时，安全回退并递增冷却计数，
       交由 `core/context_budget.py` 的严格连续硬安全阀兜底，绝不阻塞主执行链路。
设计边界：不直接读写数据库、沙箱或修改权威 `messages` 账本；不扣减用户业务步数 `used_model_steps`。
协作关系：被 `adapters/graph/unified_graph.py` 在 `step()` 调模型前按需调用，消费 `core/context_budget.py`
          产生的 `CompactionSlice`，返回更新后的 `CompactionState` 与可观测事件载荷。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from application.ports.model import ModelFinishReason, ModelMessage, ModelPort, ModelRole
from core.context_budget import (
    CompactionSlice,
    CompactionState,
    estimate_tokens,
)


DEFAULT_COMPACTION_TIMEOUT_SECONDS = 30.0
DEFAULT_COMPACTION_MAX_OUTPUT_TOKENS = 2_048
_MAX_SLICE_MESSAGE_CHARS = 8_000
_MAX_GOAL_CHARS = 2_000

_COMPACTION_SYSTEM_PROMPT = """你是一个严谨的智能体执行记忆压缩器（Working Memory Compactor）。
你的唯一职责是：将“既有工作记忆摘要（如有）”与“即将移出活跃窗口的早期执行轮次”合并重写为一份紧凑、准确、可回溯的四段式工作记忆，供后续推理无缝接续。

必须严格遵守以下规则：
1. **严格舍弃过程噪音**：删除反复试错、无效报错堆栈、语法微调与重复尝试，只提炼成“已排除路径与避坑记录”。
2. **精确保留硬结论与句柄**：关键数值、制度条款号、状态事实必须准确保留；凡来源于外置文件的事实，只能标注系统给出的短句柄或路径（例如 `[out_02]`、`/work/report.md`），严禁编造或改写 32 位哈希文件名。
3. **禁止回答原任务、禁止调用工具**：不要生成面向终端用户的最终答案，也不要输出工具调用。
4. **必须严格按以下四段 Markdown 标题输出**（每段简洁明了，总长度控制在 1200 字以内）：

## 1. 全局地图与已确认事实
- 记录后续仍需复用的全局目录/元数据（如知识库映射、关键文件结构）及已核实的结论与数值（附出处句柄）。

## 2. 已排除路径与避坑记录
- 简明列出已经验证无关、失败或被证伪的方向/参数，避免后续重复踩坑。

## 3. 当前进展与未决待办
- 说明截至这些轮次为止已完成的工作、仍缺的证据以及下一步待核实事项。

## 4. 按需回查索引提示
- 仅列出后续极可能还需二次精查的关键外置句柄（`out_XX`）及用途提示。"""


@dataclass(frozen=True, slots=True)
class CompactionOutcome:
    """
    功能：封装单次滚动 Compaction 的执行状态、更新后工作记忆状态与可观测指标。
    作用：供 `unified_graph.py` 决定是否继续推进截断点，并向 `exec_events` 发射 `context_compacted` 事件。
    """

    state: CompactionState
    status: str  # "succeeded" | "failed_fallback"
    before_tokens: int
    after_tokens: int
    compacted_group_range: tuple[int, int]
    input_tokens: int | None = None
    output_tokens: int = 0
    error_reason: str = ""


def _truncate_text(text: str, limit: int) -> str:
    """对单条超长历史切片文本做保护性首尾裁剪，防止摘要请求本身超过窗口。"""
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    head = max(200, int(limit * 0.65))
    tail = max(100, limit - head)
    return f"{cleaned[:head]}\n...(已省略 {len(cleaned) - head - tail} 字符)...\n{cleaned[-tail:]}"


def _format_slice_transcript(compaction_slice: CompactionSlice) -> str:
    """把待压缩的原子消息切片渲染为高可读性的纯文本记录，避免工具参数结构体混入干扰。"""
    lines: list[str] = []
    for msg in compaction_slice.messages:
        role_tag = msg.role.upper()
        parts: list[str] = []
        if msg.content.strip():
            parts.append(_truncate_text(msg.content, _MAX_SLICE_MESSAGE_CHARS))
        if msg.tool_calls:
            calls_desc = ", ".join(
                f"{tc.tool_name}({_truncate_text(tc.arguments_json, 600)})"
                for tc in msg.tool_calls
            )
            parts.append(f"[调用工具] {calls_desc}")
        body = "\n".join(parts) if parts else "(空)"
        lines.append(f"[{role_tag} #{msg.index}] {body}")
    return "\n\n".join(lines)


def _build_compaction_messages(
    *,
    goal: str,
    state: CompactionState,
    compaction_slice: CompactionSlice,
) -> list[ModelMessage]:
    """构造无工具依赖的滚动压缩请求消息列表。"""
    sections: list[str] = [f"### 当前任务目标\n{_truncate_text(goal, _MAX_GOAL_CHARS)}"]
    if state.summary_text.strip():
        sections.append(f"### 既有工作记忆摘要（请在此基础上合并重写，勿丢失仍有效的结论）\n{state.summary_text.strip()}")
    if state.active_directives:
        directives_text = "\n".join(f"- {item}" for item in state.active_directives)
        sections.append(f"### 运行期有效约束（系统已独立固定保护，供摘要对齐方向用）\n{directives_text}")
    if state.external_registry:
        reg_lines = "\n".join(
            f"- {rec.handle}: tool={rec.tool_name}, path={rec.path}, format={rec.fmt}, {rec.chars} chars"
            for rec in state.external_registry
        )
        sections.append(f"### 系统持久外置文件句柄对照表（引用时请用 out_XX）\n{reg_lines}")
    sections.append(f"### 新增待压缩执行轮次\n{_format_slice_transcript(compaction_slice)}")

    return [
        ModelMessage(ModelRole.SYSTEM, _COMPACTION_SYSTEM_PROMPT),
        ModelMessage(ModelRole.USER, "\n\n".join(sections)),
    ]


async def compact_context_slice(
    *,
    model: ModelPort,
    state: CompactionState,
    compaction_slice: CompactionSlice,
    current_step: int,
    goal: str,
    max_output_tokens: int,
    timeout_seconds: float = DEFAULT_COMPACTION_TIMEOUT_SECONDS,
) -> CompactionOutcome:
    """
    功能：对超出低水位的连续历史切片执行一次语义滚动压缩，合并更新 `CompactionState.summary_text`。
    作用：作为上下文治理的“语义取舍执行器”——在验证摘要非空、未误发工具且净体积确实下降后
          推进 `compacted_up_to_group`；任何失败或无收益场景均安全回退并触发冷却。
    """
    old_summary_tokens = estimate_tokens(state.summary_text)
    before_tokens = old_summary_tokens + compaction_slice.estimated_tokens
    group_range = (compaction_slice.start_group_index, compaction_slice.end_group_index)

    prompt_messages = _build_compaction_messages(
        goal=goal,
        state=state,
        compaction_slice=compaction_slice,
    )
    budget_output = max(256, min(DEFAULT_COMPACTION_MAX_OUTPUT_TOKENS, max_output_tokens))

    try:
        result = await asyncio.wait_for(
            model.generate(prompt_messages, (), budget_output),
            timeout=timeout_seconds,
        )
    except Exception as error:
        return CompactionOutcome(
            state=state.with_compaction_failure(step_index=current_step),
            status="failed_fallback",
            before_tokens=before_tokens,
            after_tokens=before_tokens,
            compacted_group_range=group_range,
            error_reason=f"摘要模型调用失败：{type(error).__name__}",
        )

    if result.tool_calls or result.finish_reason not in (ModelFinishReason.STOP, ModelFinishReason.LENGTH):
        return CompactionOutcome(
            state=state.with_compaction_failure(step_index=current_step),
            status="failed_fallback",
            before_tokens=before_tokens,
            after_tokens=before_tokens,
            compacted_group_range=group_range,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            error_reason=f"摘要输出状态异常：{result.finish_reason.value}",
        )

    new_summary = result.content.strip()
    if not new_summary:
        return CompactionOutcome(
            state=state.with_compaction_failure(step_index=current_step),
            status="failed_fallback",
            before_tokens=before_tokens,
            after_tokens=before_tokens,
            compacted_group_range=group_range,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            error_reason="摘要输出为空",
        )

    after_tokens = estimate_tokens(new_summary)
    if after_tokens >= before_tokens:
        return CompactionOutcome(
            state=state.with_compaction_failure(step_index=current_step),
            status="failed_fallback",
            before_tokens=before_tokens,
            after_tokens=after_tokens,
            compacted_group_range=group_range,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            error_reason=f"摘要未带来净缩减（压缩前 {before_tokens} → 压缩后 {after_tokens} Tokens）",
        )

    updated = state.with_compaction_success(
        summary_text=new_summary,
        compacted_up_to_group=compaction_slice.end_group_index,
        step_index=current_step,
    )
    return CompactionOutcome(
        state=updated,
        status="succeeded",
        before_tokens=before_tokens,
        after_tokens=after_tokens,
        compacted_group_range=group_range,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
    )
