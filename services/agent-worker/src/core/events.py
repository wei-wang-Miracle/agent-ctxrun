"""
模块定位：core 层执行事件与阶段性汇报规则（Execution Events）。
核心职责：定义持久化执行轨迹事件值对象、面向用户的业务阶段语义映射、以及工具入参/出参的脱敏与截断规则。
设计边界：仅依赖 Python 标准库，不依赖数据库、LangGraph 或 HTTP 框架，确保安全脱敏与汇报分类规则可脱离外部设施独立单测。
协作关系：被 `adapters/persistence/execution_repository.py`、`adapters/graph/unified_graph.py`、`application/agent_execution.py` 与 `adapters/inbound/api.py` 复用。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# 严禁进入轨迹账本或透传给前端的敏感键名特征（全部小写子串匹配）
_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "authorization",
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "cookie",
    "credential",
)

# 业务工具入参单值与输出预览默认截断阈值，防止大报文撑爆 SQLite/PG 与前端渲染
DEFAULT_ARG_VALUE_CHAR_LIMIT = 300
DEFAULT_RESULT_PREVIEW_CHAR_LIMIT = 2000


@dataclass(frozen=True, slots=True)
class ExecutionEventInput:
    """
    功能：描述待写入轨迹账本的一条原始执行事件输入。
    作用：统一区分面向用户的阶段性汇报（`user_report`）与面向内核检查台的细粒度轨迹（`trace`）。
    """

    execution_id: str
    step_index: int
    audience: str  # "user_report" | "trace"
    event_type: str
    phase: str
    status: str  # "running" | "succeeded" | "failed" | "paused" | "info"
    title: str
    detail: str | None = None
    payload: Mapping[str, Any] | None = None
    duration_ms: int | None = None


@dataclass(frozen=True, slots=True)
class ExecutionEvent:
    """
    功能：表示已分配单调序号并持久化落库的不可变执行事件。
    作用：作为 REST 历史回放与 SSE `Last-Event-ID` 断点续传的唯一权威事件模型。
    """

    seq: int
    execution_id: str
    step_index: int
    audience: str
    event_type: str
    phase: str
    status: str
    title: str
    detail: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    duration_ms: int | None = None
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """转换为跨服务 HTTP/SSE 传输的标准字典结构。"""
        return {
            "seq": self.seq,
            "execution_id": self.execution_id,
            "step_index": self.step_index,
            "audience": self.audience,
            "event_type": self.event_type,
            "phase": self.phase,
            "status": self.status,
            "title": self.title,
            "detail": self.detail,
            "payload": dict(self.payload),
            "duration_ms": self.duration_ms,
            "created_at": self.created_at,
        }


def is_sensitive_key(key: str) -> bool:
    """判断参数键名是否疑似携带鉴权或密钥信息。"""
    lowered = key.strip().lower()
    return any(token in lowered for token in _SENSITIVE_KEY_TOKENS)


def sanitize_value(
    value: Any,
    *,
    max_str_len: int = DEFAULT_ARG_VALUE_CHAR_LIMIT,
    depth: int = 0,
) -> Any:
    """
    功能：递归脱敏并裁剪工具业务参数，确保轨迹账本安全且体积可控。
    作用：守住凭据绝不落账本与前端的红线，同时防止写入整份大文件正文导致数据库膨胀。
    """
    if depth >= 4:
        return "[嵌套过深已省略]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) <= max_str_len:
            return value
        return f"{value[:max_str_len]}…（共 {len(value)} 字符）"
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        items = list(value.items())
        for key, item in items[:24]:
            key_str = str(key)
            if is_sensitive_key(key_str):
                sanitized[key_str] = "****"
            else:
                sanitized[key_str] = sanitize_value(item, max_str_len=max_str_len, depth=depth + 1)
        if len(items) > 24:
            sanitized["__omitted_keys__"] = len(items) - 24
        return sanitized
    if isinstance(value, (list, tuple)):
        limited = [sanitize_value(item, max_str_len=max_str_len, depth=depth + 1) for item in value[:16]]
        if len(value) > 16:
            limited.append(f"…（其余 {len(value) - 16} 项已省略）")
        return limited
    text = str(value)
    return text if len(text) <= max_str_len else f"{text[:max_str_len]}…"


def sanitize_tool_arguments(arguments: Mapping[str, Any] | None) -> dict[str, Any]:
    """对模型传入的工具业务参数做统一脱敏和长度裁剪。"""
    if not arguments:
        return {}
    result = sanitize_value(arguments)
    return result if isinstance(result, dict) else {}


def truncate_preview(
    text: str | None,
    *,
    limit: int = DEFAULT_RESULT_PREVIEW_CHAR_LIMIT,
) -> tuple[str, bool]:
    """
    功能：生成面向检查台展示的截断文本预览。
    返回：`(预览文本, 是否发生截断)`。
    """
    raw = (text or "").strip()
    if len(raw) <= limit:
        return raw, False
    return raw[:limit].rstrip() + f"\n…（已截断，总长 {len(raw)} 字符）", True


def classify_tool_report(
    tool_name: str,
    *,
    tool_kind: str,
    display_name: str | None = None,
    side_effect: str | None = None,
) -> tuple[str, str]:
    """
    功能：将底层工具调用映射为面向用户的 `(业务阶段, 自然语言阶段汇报标题)`。
    作用：确保对话主区展示的是“正在做什么业务”，而不是暴露生硬的内部工具名或参数。
    """
    label = (display_name or "").strip()
    if tool_kind == "registered_http":
        human_name = label or tool_name
        if side_effect == "write":
            return "working", f"正在执行「{human_name}」"
        return "fetching", f"正在查询「{human_name}」"

    if tool_kind == "external":
        mapping = {
            "web_search": ("fetching", "正在检索外部信息"),
            "web_read": ("fetching", "正在读取参考网页内容"),
            "api_request": ("fetching", "正在调用外部接口获取数据"),
            "file_download": ("fetching", "正在下载参考文件"),
        }
        return mapping.get(tool_name, ("fetching", f"正在获取外部数据（{label or tool_name}）"))

    if tool_name == "publish_artifacts":
        return "verifying", "正在整理并登记交付产物"

    if tool_name in {"read", "glob", "grep"}:
        return "working", "正在查阅并分析工作区资料"

    if tool_name in {"write", "edit", "bash"}:
        return "working", "正在工作区处理数据与整理结果"

    return "working", f"正在处理任务（{label or tool_name}）"


def build_current_report(event: ExecutionEvent) -> dict[str, Any]:
    """根据最新一条面向用户的事件生成 `current_report` 摘要对象。"""
    return {
        "phase": event.phase,
        "title": event.title,
        "detail": event.detail,
        "step_index": event.step_index,
        "started_at": event.created_at or datetime.now(timezone.utc).isoformat(),
    }
