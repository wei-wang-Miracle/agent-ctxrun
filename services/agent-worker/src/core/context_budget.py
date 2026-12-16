"""
模块定位：洋葱架构 core 层 —— 模型上下文窗口管理、Token 加权估算、四段式只读投影与严格连续安全阀规则。
核心职责：
    1. 兼容保留 `fit_context_items` 与 `format_tool_output_with_external_ref` 基础裁剪/文本截断契约；
    2. 提供零第三方分词器依赖的 CJK/ASCII 加权 Token 估算与真实 `input_tokens` 闭环基线校准；
    3. 维护持久态工作记忆状态（`CompactionState`：滚动摘要、截断点、外置文件短句柄注册表、运行期有效约束）；
    4. 按高/低双水位切分待压缩旧原子组，装配 Cache-Friendly 四段式只读投影，并在极端超限时执行严格连续时间序硬安全阀（绝不挖洞复活）。
设计边界：纯文本、数据模型与算术规则计算，不调用分词器 SDK、大模型、网络或磁盘 I/O，不依赖 LangChain/LangGraph。
协作关系：被 `adapters/graph/context_compactor.py`（语义摘要）、`adapters/graph/tool_output_pipeline.py`（纯文本兜底）与
          `adapters/graph/unified_graph.py`（每轮模型入参投影与双水位控制）调用。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import math
import re
from typing import Any


DEFAULT_TOOL_OUTPUT_CHAR_LIMIT = 12_000
DEFAULT_MAX_INPUT_TOKENS = 96_000
DEFAULT_COMPACTION_TRIGGER_RATIO = 0.72
DEFAULT_COMPACTION_KEEP_RECENT_RATIO = 0.28
DEFAULT_HARD_LIMIT_RATIO = 0.92
CONTINUATION_CHUNK_NAME = "length_continuation_chunk"

_BASH_EXIT_MARKER_TAIL_RE = re.compile(r"(?:\nExit Code: -?\d+|\n?Command exited with code -?\d+|\n?\d+: .*)\s*$")


@dataclass(frozen=True, slots=True)
class ContextItem:
    """
    功能：描述准备送入模型的一段上下文条目及其不可丢弃等级。
    作用：供基础字符级预算裁剪 `fit_context_items` 区分必保原文与普通历史。
    """

    role: str
    content: str
    pinned: bool = False
    label: str = "history"


@dataclass(frozen=True, slots=True)
class ContextWindowPlan:
    """
    功能：表示基础字符预算裁剪后的保留条目与溢出裁决。
    作用：告知调用方是否可直接送模，还是因必保原文超限需要暂停澄清或直接失败。
    """

    items: tuple[ContextItem, ...]
    dropped_count: int
    overflow_action: str | None = None  # None | "pause" | "fail"
    reason: str = ""


@dataclass(frozen=True, slots=True)
class BudgetedToolOutput:
    """
    功能：表示经过长度治理后的纯文本工具返回与外置元信息。
    作用：作为纯文本/无格式兜底分支向模型返回头尾预览和按需回查提示。
    """

    text: str
    was_truncated: bool
    external_path: str | None
    original_chars: int
    original_lines: int


def estimate_chars(text: str) -> int:
    """按字符数快速估算文本长度（供纯文本长度阈值与兼容接口使用）。"""
    return len(text)


def fit_context_items(
    items: list[ContextItem],
    *,
    max_input_chars: int,
    can_user_narrow_scope: bool = True,
) -> ContextWindowPlan:
    """
    功能：按字符预算连续裁剪普通历史条目，严格优先保留 `pinned=True` 的必保内容。
    作用：保持时间顺序连续性——从最新普通历史往前保留，一旦遇到超出剩余预算的条目立即停止
          并淘汰全部更早普通条目，绝不“跳过大块继续塞入更早小块”造成时间线空洞或缓存抖动。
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

    # 先保住全部 pinned 条目，再从最近普通条目开始严格连续向前回溯；遇到超额条目即停止。
    remaining = max_input_chars - pinned_chars
    kept_indices: set[int] = {idx for idx, item in enumerate(items) if item.pinned}
    dropped = 0
    stopped = False

    for idx in range(len(items) - 1, -1, -1):
        if idx in kept_indices:
            continue
        if stopped:
            dropped += 1
            continue
        cost = estimate_chars(items[idx].content)
        if cost <= remaining:
            kept_indices.add(idx)
            remaining -= cost
        else:
            stopped = True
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
    功能：处理过长纯文本工具输出——优先外置全量内容并生成结构化预览，否则退回首尾保留截断。
    作用：在沙箱写盘可用时保存完整原始文本并附 `read`/`sed` 指引；在无沙箱时保留头尾信息与退出码语义。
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


# ==============================================================================
# Token 加权估算、持久态工作记忆与四段式双水位上下文治理（v2）
# ==============================================================================


def resolve_max_input_tokens(max_input_chars: int, configured_tokens: int | None = None) -> int:
    """
    功能：解析阶段一单轮可用输入 Token 上限。
    作用：优先采用显式配置的 `max_input_tokens`；未配置时按 `int(max_input_chars * 0.8)` 从旧配置平滑推导
          （如默认 `120_000` 字符 → `96_000` Tokens），兼顾历史配置文件与小预算测试比例缩放。
    """
    if configured_tokens is not None:
        if configured_tokens < 1:
            raise ValueError("max_input_tokens 必须大于等于 1")
        return configured_tokens
    if max_input_chars < 1:
        raise ValueError("max_input_chars 必须大于等于 1")
    return max(1, int(max_input_chars * 0.8))


def estimate_tokens(text: str) -> int:
    """
    功能：零外部依赖的 CJK/ASCII 保守加权 Token 估算器。
    作用：解决裸字符数对中英文密度差 2~3 倍失真的问题；保守取略高权重（非 ASCII 0.9、ASCII 0.32），
          确保在未收到真实 `usage` 校准前宁可微幅提前压缩，也不低估导致上游 API 超窗报错。
    """
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_chars = len(text) - non_ascii
    return max(1, math.ceil(0.9 * non_ascii + 0.32 * ascii_chars))


def estimate_message_tokens(
    role: str,
    content: str,
    tool_calls: Sequence[tuple[str, str]] = (),
    *,
    name: str | None = None,
) -> int:
    """估算单条消息（含角色头、正文、可选名称与工具调用参数）的近似 Token 占用。"""
    total = 6 + estimate_tokens(role) + estimate_tokens(content)
    if name:
        total += estimate_tokens(name) + 2
    for tool_name, args_json in tool_calls:
        total += 8 + estimate_tokens(tool_name) + estimate_tokens(args_json)
    return total


def estimate_tools_schema_tokens(tools_payloads: Sequence[tuple[str, str, str]]) -> int:
    """估算随请求下发的全部工具 Schema 定义所占用的固定输入 Token 开销。"""
    total = 0
    for name, description, schema_json in tools_payloads:
        total += 12 + estimate_tokens(name) + estimate_tokens(description) + estimate_tokens(schema_json)
    return total


@dataclass(frozen=True, slots=True)
class BudgetToolCall:
    """纯值对象：表示一条用于上下文分组与 Token 估算的工具调用提议。"""

    call_id: str
    tool_name: str
    arguments_json: str = "{}"


@dataclass(frozen=True, slots=True)
class BudgetMessage:
    """
    功能：纯值对象：描述 `core` 层可见的标准化消息视图。
    作用：避免 `core/` 反向依赖 `application.ports.model`，保持洋葱内核零框架/端口入侵。
    """

    index: int
    role: str
    content: str = ""
    tool_calls: tuple[BudgetToolCall, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None


@dataclass(frozen=True, slots=True)
class ExternalOutputRecord:
    """
    功能：记录一条由工具长输出管道确定性落盘的纯净外置文件句柄。
    作用：由运行时代码自动登记短句柄（如 `out_01`），确保即便历史对话被有损压缩，
          模型仍能通过持久注册表精确回查沙箱内的原始数据文件而不产生路径幻觉。
    """

    handle: str
    step_index: int
    tool_name: str
    path: str
    fmt: str
    chars: int
    lines: int
    summary_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        """序列化为 JSON 可持久字典，写入检查点与接力快照。"""
        return {
            "handle": self.handle,
            "step_index": self.step_index,
            "tool_name": self.tool_name,
            "path": self.path,
            "fmt": self.fmt,
            "chars": self.chars,
            "lines": self.lines,
            "summary_hint": self.summary_hint,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ExternalOutputRecord:
        """从持久化字典还原外置句柄记录。"""
        return cls(
            handle=str(raw.get("handle") or ""),
            step_index=int(raw.get("step_index") or 0),
            tool_name=str(raw.get("tool_name") or ""),
            path=str(raw.get("path") or ""),
            fmt=str(raw.get("fmt") or "text"),
            chars=int(raw.get("chars") or 0),
            lines=int(raw.get("lines") or 0),
            summary_hint=str(raw.get("summary_hint") or ""),
        )


@dataclass(frozen=True, slots=True)
class CompactionState:
    """
    功能：描述单次执行期独立的上下文压缩与持久账本投影状态。
    作用：与原始 `messages` 账本分离存储——只记录压缩产物与校准基线，绝不修改或删除原始消息账本，
          从而同时支撑断点恢复、审计排查与 Prompt Cache 前缀稳定。
    """

    version: int = 1
    summary_text: str = ""
    compacted_up_to_group: int = 0
    compaction_count: int = 0
    last_compacted_step: int = 0
    consecutive_failures: int = 0
    external_registry: tuple[ExternalOutputRecord, ...] = ()
    active_directives: tuple[str, ...] = ()
    last_real_input_tokens: int | None = None
    last_raw_estimated_tokens: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """序列化为 JSON 可持久字典，随 `exec_checkpoints` 一并保存。"""
        return {
            "version": self.version,
            "summary_text": self.summary_text,
            "compacted_up_to_group": self.compacted_up_to_group,
            "compaction_count": self.compaction_count,
            "last_compacted_step": self.last_compacted_step,
            "consecutive_failures": self.consecutive_failures,
            "external_registry": [item.to_dict() for item in self.external_registry],
            "active_directives": list(self.active_directives),
            "last_real_input_tokens": self.last_real_input_tokens,
            "last_raw_estimated_tokens": self.last_raw_estimated_tokens,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> CompactionState:
        """从检查点恢复 `CompactionState`；缺省或非法字段时安全回落为空初始态。"""
        if not isinstance(raw, Mapping):
            return cls()
        raw_registry = raw.get("external_registry")
        registry: list[ExternalOutputRecord] = []
        if isinstance(raw_registry, list):
            for item in raw_registry:
                if isinstance(item, Mapping) and item.get("path"):
                    registry.append(ExternalOutputRecord.from_dict(item))
        raw_directives = raw.get("active_directives")
        directives = (
            tuple(str(item) for item in raw_directives if isinstance(item, str) and item.strip())
            if isinstance(raw_directives, list)
            else ()
        )
        real_in = raw.get("last_real_input_tokens")
        raw_est = raw.get("last_raw_estimated_tokens")
        return cls(
            version=int(raw.get("version") or 1),
            summary_text=str(raw.get("summary_text") or ""),
            compacted_up_to_group=max(0, int(raw.get("compacted_up_to_group") or 0)),
            compaction_count=max(0, int(raw.get("compaction_count") or 0)),
            last_compacted_step=max(0, int(raw.get("last_compacted_step") or 0)),
            consecutive_failures=max(0, int(raw.get("consecutive_failures") or 0)),
            external_registry=tuple(registry),
            active_directives=directives,
            last_real_input_tokens=real_in if isinstance(real_in, int) and not isinstance(real_in, bool) else None,
            last_raw_estimated_tokens=raw_est if isinstance(raw_est, int) and not isinstance(raw_est, bool) else None,
        )

    def with_external_record(
        self,
        *,
        step_index: int,
        tool_name: str,
        path: str,
        fmt: str,
        chars: int,
        lines: int,
        summary_hint: str = "",
    ) -> CompactionState:
        """确定性登记一条新增外置文件记录；同路径去重升级信息，新路径按序分配 `out_XX` 短句柄。"""
        for idx, existing in enumerate(self.external_registry):
            if existing.path == path:
                updated = ExternalOutputRecord(
                    handle=existing.handle,
                    step_index=step_index,
                    tool_name=tool_name,
                    path=path,
                    fmt=fmt,
                    chars=chars,
                    lines=lines,
                    summary_hint=summary_hint or existing.summary_hint,
                )
                new_reg = (*self.external_registry[:idx], updated, *self.external_registry[idx + 1 :])
                return CompactionState(
                    version=self.version,
                    summary_text=self.summary_text,
                    compacted_up_to_group=self.compacted_up_to_group,
                    compaction_count=self.compaction_count,
                    last_compacted_step=self.last_compacted_step,
                    consecutive_failures=self.consecutive_failures,
                    external_registry=new_reg,
                    active_directives=self.active_directives,
                    last_real_input_tokens=self.last_real_input_tokens,
                    last_raw_estimated_tokens=self.last_raw_estimated_tokens,
                )
        handle = f"out_{len(self.external_registry) + 1:02d}"
        record = ExternalOutputRecord(
            handle=handle,
            step_index=step_index,
            tool_name=tool_name,
            path=path,
            fmt=fmt,
            chars=chars,
            lines=lines,
            summary_hint=summary_hint,
        )
        return CompactionState(
            version=self.version,
            summary_text=self.summary_text,
            compacted_up_to_group=self.compacted_up_to_group,
            compaction_count=self.compaction_count,
            last_compacted_step=self.last_compacted_step,
            consecutive_failures=self.consecutive_failures,
            external_registry=(*self.external_registry, record),
            active_directives=self.active_directives,
            last_real_input_tokens=self.last_real_input_tokens,
            last_raw_estimated_tokens=self.last_raw_estimated_tokens,
        )

    def with_directive(self, directive: str) -> CompactionState:
        """记录运行期必须永久保留的用户指令/确认回执，防止在历史压缩后丢失。"""
        cleaned = directive.strip()
        if not cleaned or cleaned in self.active_directives:
            return self
        return CompactionState(
            version=self.version,
            summary_text=self.summary_text,
            compacted_up_to_group=self.compacted_up_to_group,
            compaction_count=self.compaction_count,
            last_compacted_step=self.last_compacted_step,
            consecutive_failures=self.consecutive_failures,
            external_registry=self.external_registry,
            active_directives=(*self.active_directives, cleaned),
            last_real_input_tokens=self.last_real_input_tokens,
            last_raw_estimated_tokens=self.last_raw_estimated_tokens,
        )

    def with_usage_baseline(
        self,
        *,
        real_input_tokens: int | None,
        raw_estimated_tokens: int,
    ) -> CompactionState:
        """在模型返回真实 `input_tokens` 后刷新校准基线；无真实读数时保持既有状态不变。"""
        if real_input_tokens is None or real_input_tokens <= 0:
            return self
        return CompactionState(
            version=self.version,
            summary_text=self.summary_text,
            compacted_up_to_group=self.compacted_up_to_group,
            compaction_count=self.compaction_count,
            last_compacted_step=self.last_compacted_step,
            consecutive_failures=self.consecutive_failures,
            external_registry=self.external_registry,
            active_directives=self.active_directives,
            last_real_input_tokens=real_input_tokens,
            last_raw_estimated_tokens=raw_estimated_tokens,
        )

    def with_compaction_success(
        self,
        *,
        summary_text: str,
        compacted_up_to_group: int,
        step_index: int,
    ) -> CompactionState:
        """
        功能：提交一次成功的滚动压缩快照。
        作用：推进截断点、覆盖写工作记忆摘要、清零连续失败计数，并清空旧的 Token 校准基线
              （因为前缀已被结构性重写，须在下一次真实推理后重新建立基线）。
        """
        return CompactionState(
            version=self.version,
            summary_text=summary_text.strip(),
            compacted_up_to_group=compacted_up_to_group,
            compaction_count=self.compaction_count + 1,
            last_compacted_step=step_index,
            consecutive_failures=0,
            external_registry=self.external_registry,
            active_directives=self.active_directives,
            last_real_input_tokens=None,
            last_raw_estimated_tokens=None,
        )

    def with_compaction_failure(self, *, step_index: int) -> CompactionState:
        """记录一次压缩失败或无效回退，递增冷却计数以防止连续步骤重复空耗摘要模型。"""
        return CompactionState(
            version=self.version,
            summary_text=self.summary_text,
            compacted_up_to_group=self.compacted_up_to_group,
            compaction_count=self.compaction_count,
            last_compacted_step=step_index,
            consecutive_failures=self.consecutive_failures + 1,
            external_registry=self.external_registry,
            active_directives=self.active_directives,
            last_real_input_tokens=self.last_real_input_tokens,
            last_raw_estimated_tokens=self.last_raw_estimated_tokens,
        )


@dataclass(frozen=True, slots=True)
class ContextBudgetPolicy:
    """定义双水位滚动压缩与硬安全阀的纯阈值策略。"""

    max_input_tokens: int = DEFAULT_MAX_INPUT_TOKENS
    compaction_enabled: bool = True
    compaction_trigger_ratio: float = DEFAULT_COMPACTION_TRIGGER_RATIO
    compaction_keep_recent_ratio: float = DEFAULT_COMPACTION_KEEP_RECENT_RATIO
    hard_limit_ratio: float = DEFAULT_HARD_LIMIT_RATIO
    min_keep_recent_groups: int = 2
    min_compact_groups: int = 2
    min_steps_between_compactions: int = 2
    max_consecutive_failures: int = 2

    def trigger_tokens(self) -> int:
        return max(1, int(self.max_input_tokens * self.compaction_trigger_ratio))

    def keep_recent_tokens(self) -> int:
        return max(1, int(self.max_input_tokens * self.compaction_keep_recent_ratio))

    def hard_limit_tokens(self) -> int:
        return max(1, int(self.max_input_tokens * self.hard_limit_ratio))


@dataclass(frozen=True, slots=True)
class CompactionSlice:
    """描述撞击高水位时待交由摘要模型合并压缩的一段连续历史原子组。"""

    start_group_index: int
    end_group_index: int
    messages: tuple[BudgetMessage, ...]
    estimated_tokens: int


@dataclass(frozen=True, slots=True)
class ContextProjectionPlan:
    """
    功能：描述每次调模型前的四段式只读上下文投影规划与预算裁决结果。
    作用：统一输出锚定下标、稳定工作记忆/持久账本块（置于第 1 段锚点之后、活跃区之前）、
          活跃区下标、是否需触发 Compaction，以及极端情况下的连续硬淘汰结果或 `pause`/`fail` 终态信号。
    """

    anchor_indices: tuple[int, ...]
    summary_text: str | None
    active_indices: tuple[int, ...]
    raw_estimated_tokens: int
    estimated_total_tokens: int
    budget_limit_tokens: int
    pre_trim_estimated_tokens: int = 0
    compaction_slice: CompactionSlice | None = None
    hard_trimmed_groups: tuple[int, ...] = ()
    hard_trimmed_messages: int = 0
    overflow_action: str | None = None  # None | "pause" | "fail"
    overflow_reason: str = ""
    total_groups: int = 0
    active_group_start: int = 0


def group_messages_atomically(messages: Sequence[BudgetMessage]) -> tuple[tuple[BudgetMessage, ...], ...]:
    """
    功能：将线性消息序列按 `ASSISTANT(tool_calls) + 对应 TOOL 回执` 捆绑为原子组。
    作用：保证无论是滚动压缩切分还是硬安全阀淘汰，都绝不会拆散工具调用与回执配对而触发上游 API 400 错误。
    """
    groups: list[tuple[BudgetMessage, ...]] = []
    idx = 0
    total = len(messages)
    while idx < total:
        msg = messages[idx]
        if msg.role == "assistant" and msg.tool_calls:
            grp = [msg]
            idx += 1
            while idx < total and messages[idx].role == "tool":
                grp.append(messages[idx])
                idx += 1
            groups.append(tuple(grp))
            continue
        groups.append((msg,))
        idx += 1
    return tuple(groups)


def _estimate_group_tokens(group: Sequence[BudgetMessage]) -> int:
    """估算一个原子消息组占用的近似 Token 数。"""
    return sum(
        estimate_message_tokens(
            msg.role,
            msg.content,
            tuple((tc.tool_name, tc.arguments_json) for tc in msg.tool_calls),
            name=msg.name,
        )
        for msg in group
    )


def format_working_memory_block(
    summary_text: str,
    external_registry: Sequence[ExternalOutputRecord],
    active_directives: Sequence[str],
) -> str:
    """
    功能：将工作记忆摘要与已移出活跃区的外置文件句柄表/运行期约束合并为稳定的第 2 段只读记忆块。
    作用：
        1. 放在第 1 段契约锚点之后、活跃工作区之前，保证每次调模型最后一条仍为真实 `TOOL`/`USER` 消息；
        2. 仅收录已不在活跃工作区内的外置句柄，既避免正常轮次重复冗余与打穿 Prompt Cache，
           又确保发生 Compaction 或硬淘汰后全部精确路径 100% 确定性可回溯。
    """
    sections: list[str] = []
    cleaned = summary_text.strip()
    if cleaned:
        sections.append(
            "[工作记忆摘要（以下为前序已完成轮次的有损压缩结论；原始账本与完整外置文件均已完整保留，可按句柄回查）]\n"
            f"{cleaned}"
        )
    if active_directives:
        directive_lines = "\n".join(f"- {item}" for item in active_directives)
        sections.append(f"[运行期有效用户要求与确认记录（必须遵守）]\n{directive_lines}")
    if external_registry:
        reg_lines = []
        for rec in external_registry:
            hint_part = f" | {rec.summary_hint}" if rec.summary_hint else ""
            reg_lines.append(
                f"- {rec.handle} | step={rec.step_index} | tool={rec.tool_name} | "
                f"path={rec.path} | format={rec.fmt} | {rec.chars} chars ({rec.lines} lines){hint_part}"
            )
        sections.append(
            "[持久外置文件注册表（已移出活跃窗口的沙箱纯净数据文件，按需可用 python3/read 精确回查）]\n"
            + "\n".join(reg_lines)
        )
    return "\n\n".join(sections)


def _missing_external_records(
    external_registry: Sequence[ExternalOutputRecord],
    active_groups: Sequence[tuple[BudgetMessage, ...]],
) -> tuple[ExternalOutputRecord, ...]:
    """筛出已不在当前活跃消息组正文里的外置文件记录，确保路径不会随压缩或淘汰丢失。"""
    if not external_registry:
        return ()
    active_text = "\n".join(msg.content for grp in active_groups for msg in grp)
    return tuple(rec for rec in external_registry if rec.path not in active_text)


def plan_context_projection(
    messages: Sequence[BudgetMessage],
    *,
    state: CompactionState,
    policy: ContextBudgetPolicy,
    current_step: int,
    tools_schema_tokens: int = 0,
    can_user_narrow_scope: bool = True,
    continuation_name: str = CONTINUATION_CHUNK_NAME,
) -> ContextProjectionPlan:
    """
    功能：计算单步调模型前的只读上下文投影、双水位 Compaction 切片与严格连续硬安全阀裁决。
    作用：
        1. 分离静态契约锚点、稳定工作记忆/持久句柄块与连续活跃尾段，最大化 Prompt Cache 命中并保持末轮消息语义完整；
        2. 撞击高水位且满足冷却期时，切出超过低水位的连续旧原子组交由 `context_compactor` 合并重写；
        3. 若压缩关闭、失败冷却或仍撞击硬安全阀，则严格从活跃区最老组起连续淘汰，彻底杜绝跳洞与旧组复活。
    """
    groups = group_messages_atomically(messages)
    first_user_idx = next((idx for idx, grp in enumerate(groups) if grp[0].role == "user"), None)
    if first_user_idx is not None:
        anchor_end = first_user_idx + 1
    elif groups and groups[0][0].role == "system":
        anchor_end = 1
    else:
        anchor_end = 0

    anchor_groups = groups[:anchor_end]
    active_start = min(len(groups), max(anchor_end, state.compacted_up_to_group))
    active_groups = groups[active_start:]

    missing_records = _missing_external_records(state.external_registry, active_groups)
    memory_block_raw = format_working_memory_block(state.summary_text, missing_records, state.active_directives)
    memory_block = memory_block_raw if memory_block_raw else None

    anchor_tokens = sum(_estimate_group_tokens(grp) for grp in anchor_groups)
    memory_tokens = estimate_message_tokens("user", memory_block) if memory_block else 0
    active_group_tokens = [_estimate_group_tokens(grp) for grp in active_groups]

    raw_estimated_tokens = tools_schema_tokens + anchor_tokens + memory_tokens + sum(active_group_tokens)

    # 若存在同前缀期的真实上游 input_tokens 读数，用真实偏差校准本步估算（即 last_real + delta）。
    if (
        state.last_real_input_tokens is not None
        and state.last_raw_estimated_tokens is not None
        and state.last_raw_estimated_tokens > 0
    ):
        calibration_offset = state.last_real_input_tokens - state.last_raw_estimated_tokens
    else:
        calibration_offset = 0
    estimated_total_tokens = max(0, raw_estimated_tokens + calibration_offset)

    trigger_tokens = policy.trigger_tokens()
    keep_recent_tokens = policy.keep_recent_tokens()
    hard_limit_tokens = policy.hard_limit_tokens()

    # 第一步：判断是否触发高水位滚动 Compaction（仅切分，不在此处调用模型）。
    compaction_slice: CompactionSlice | None = None
    can_compact = (
        policy.compaction_enabled
        and state.consecutive_failures < policy.max_consecutive_failures
        and (
            state.compaction_count == 0
            or (current_step - state.last_compacted_step) >= policy.min_steps_between_compactions
        )
    )
    if (
        can_compact
        and estimated_total_tokens > trigger_tokens
        and len(active_groups) >= policy.min_keep_recent_groups + policy.min_compact_groups
    ):
        keep_start = len(active_groups)
        kept_tokens = 0
        while keep_start > 0:
            cand_idx = keep_start - 1
            cand_tokens = active_group_tokens[cand_idx]
            kept_count = len(active_groups) - keep_start
            is_cont = active_groups[cand_idx][0].name == continuation_name or (
                cand_idx > 0 and active_groups[cand_idx - 1][0].name == continuation_name
            )
            must_keep = kept_count < policy.min_keep_recent_groups or is_cont
            if not must_keep and (kept_tokens + cand_tokens > keep_recent_tokens):
                break
            kept_tokens += cand_tokens
            keep_start = cand_idx

        if keep_start >= policy.min_compact_groups:
            slice_groups = active_groups[:keep_start]
            slice_msgs = tuple(msg for grp in slice_groups for msg in grp)
            compaction_slice = CompactionSlice(
                start_group_index=active_start,
                end_group_index=active_start + keep_start,
                messages=slice_msgs,
                estimated_tokens=sum(active_group_tokens[:keep_start]),
            )

    # 第二步：硬安全阀检查 —— 仅在当前仍超过 hard_limit_tokens 时执行严格连续淘汰或报错。
    kept_active_start = 0
    hard_trimmed_groups: list[int] = []
    hard_trimmed_messages = 0
    final_memory_block = memory_block
    final_memory_tokens = memory_tokens
    final_raw_tokens = raw_estimated_tokens
    final_estimated_tokens = estimated_total_tokens

    if estimated_total_tokens > hard_limit_tokens:
        # 确定活跃区尾部受保护边界（至少保护最后 1 组及全部紧邻的续写段，防止拆散正在生成的长文本）。
        protected_start = len(active_groups)
        if active_groups:
            protected_start = len(active_groups) - 1
            while protected_start > 0:
                prev_idx = protected_start - 1
                is_cont_pair = active_groups[prev_idx][0].name == continuation_name or (
                    active_groups[protected_start][0].name == continuation_name
                )
                if is_cont_pair:
                    protected_start = prev_idx
                else:
                    break

        protected_missing = _missing_external_records(state.external_registry, active_groups[protected_start:])
        protected_mem_raw = format_working_memory_block(state.summary_text, protected_missing, state.active_directives)
        protected_mem_tokens = estimate_message_tokens("user", protected_mem_raw) if protected_mem_raw else 0
        fixed_raw = tools_schema_tokens + anchor_tokens + protected_mem_tokens + sum(active_group_tokens[protected_start:])
        fixed_total = max(0, fixed_raw + calibration_offset)
        if fixed_total > hard_limit_tokens:
            action = "pause" if can_user_narrow_scope else "fail"
            reason = (
                f"本轮必保契约与最新上下文约 {fixed_total} Tokens，已超过硬安全阀上限 {hard_limit_tokens} Tokens，"
                + ("请缩小任务范围或拆分后继续" if action == "pause" else "分段处理仍无法在单轮容纳，任务不可行")
            )
            return ContextProjectionPlan(
                anchor_indices=tuple(msg.index for grp in anchor_groups for msg in grp),
                summary_text=protected_mem_raw or None,
                active_indices=tuple(msg.index for grp in active_groups[protected_start:] for msg in grp),
                raw_estimated_tokens=fixed_raw,
                estimated_total_tokens=fixed_total,
                budget_limit_tokens=hard_limit_tokens,
                pre_trim_estimated_tokens=estimated_total_tokens,
                compaction_slice=compaction_slice,
                hard_trimmed_groups=(),
                hard_trimmed_messages=0,
                overflow_action=action,
                overflow_reason=reason,
                total_groups=len(groups),
                active_group_start=active_start,
            )

        # 严格从最老的可淘汰活跃组向后连续剔除，直到落入硬安全阀以下；若被淘汰组含外置句柄，自动晋升到第 2 段。
        running_total = estimated_total_tokens
        while kept_active_start < protected_start and running_total > hard_limit_tokens:
            hard_trimmed_groups.append(active_start + kept_active_start)
            hard_trimmed_messages += len(active_groups[kept_active_start])
            kept_active_start += 1
            cur_missing = _missing_external_records(state.external_registry, active_groups[kept_active_start:])
            cur_mem_raw = format_working_memory_block(state.summary_text, cur_missing, state.active_directives)
            cur_mem_tokens = estimate_message_tokens("user", cur_mem_raw) if cur_mem_raw else 0
            final_memory_block = cur_mem_raw or None
            final_memory_tokens = cur_mem_tokens
            final_raw_tokens = (
                tools_schema_tokens + anchor_tokens + final_memory_tokens + sum(active_group_tokens[kept_active_start:])
            )
            running_total = max(0, final_raw_tokens + calibration_offset)
        final_estimated_tokens = running_total

    kept_active_groups = active_groups[kept_active_start:]
    return ContextProjectionPlan(
        anchor_indices=tuple(msg.index for grp in anchor_groups for msg in grp),
        summary_text=final_memory_block,
        active_indices=tuple(msg.index for grp in kept_active_groups for msg in grp),
        raw_estimated_tokens=final_raw_tokens,
        estimated_total_tokens=final_estimated_tokens,
        budget_limit_tokens=hard_limit_tokens,
        pre_trim_estimated_tokens=estimated_total_tokens,
        compaction_slice=compaction_slice,
        hard_trimmed_groups=tuple(hard_trimmed_groups),
        hard_trimmed_messages=hard_trimmed_messages,
        overflow_action=None,
        overflow_reason="",
        total_groups=len(groups),
        active_group_start=active_start,
    )
