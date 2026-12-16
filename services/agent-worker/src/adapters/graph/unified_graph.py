"""
模块定位：adapters.graph 层 —— 统一模型与工具执行图适配器。
核心职责：在同一执行图内驱动模型直出、C2 外部工具、授权 Skill 与按需延迟启动的沙箱内置工具循环；
          支持长输出续写、断点/暂停/预算耗尽现场保全、窗口预算裁剪与无进展循环熔断。
设计边界：不直接操作 MinIO 或业务数据库，也不自行裁决执行终态。
协作关系：由 `application/agent_execution.py`（`AgentExecutionRunner`）调用，
          通过 `ExecutionGraphResult` 把运行事实交回应用层做独立核验与原子提交。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict
import inspect
import json
import logging
import mimetypes
import posixpath
import re
import time
from typing import TypedDict
from uuid import uuid4

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from adapters.graph.builtin_tools import (
    BUILTIN_TOOLS,
    run_builtin_sandbox_tool,
    validate_tool_batch,
)
from adapters.graph.context_compactor import compact_context_slice
from adapters.graph.tool_output_pipeline import apply_tool_output_pipeline
from application.ports.execution_graph import ExecutionGraphResult
from application.ports.external_tools import ExternalToolRequest, ExternalToolsPort
from application.ports.model import (
    ModelFinishReason,
    ModelMessage,
    ModelRole,
    ToolCallProposal,
    ToolDefinition,
)
from application.ports.skill_registry import LoadedSkillPackage
from application.ports.tool_registry import RegisteredToolSpec
from application.verification import FileTaskPlan
from core.budget import BudgetUsage, StepBudgetPolicy, check_step_dispatch_budget
from core.capabilities import ExternalToolPermission
from core.events import (
    ExecutionEventInput,
    classify_tool_report,
    sanitize_tool_arguments,
    truncate_preview,
)
from core.http_tool_safety import InvalidToolRequestError, render_safe_http_request
from core.context_budget import (
    BudgetMessage,
    BudgetToolCall,
    CONTINUATION_CHUNK_NAME,
    CompactionState,
    ContextBudgetPolicy,
    ContextProjectionPlan,
    DEFAULT_COMPACTION_KEEP_RECENT_RATIO,
    DEFAULT_COMPACTION_TRIGGER_RATIO,
    DEFAULT_HARD_LIMIT_RATIO,
    estimate_tools_schema_tokens,
    plan_context_projection,
    resolve_max_input_tokens,
)
from core.tool_output_budget import (
    DEFAULT_LEAF_EXTERNALIZE_CHARS,
    compute_tool_output_char_limit,
)
from core.loop_guard import LoopAction, LoopProgressGuard

logger = logging.getLogger(__name__)

_MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
_DEFAULT_MAX_INPUT_CHARS = 120_000
_CONTINUATION_CHUNK_NAME = CONTINUATION_CHUNK_NAME
_STAGE_REPORT_GUIDANCE = (
    "多步调用工具时，仅在取得阶段性发现、判断材料是否核心/有效或调整查证方向时，"
    "在调用工具同时附带一句面向业务用户的简短中文阶段汇报（说清「查到了什么 / 怎么判断 / 下一步做什么」，"
    "例如「已找到关键制度《…》，接着核对原文条款」或「当前结果未涵盖所需细则，改查另一知识库」）；"
    "严禁出现工具名、参数、内部字段或技术标识（如 `file_id`、`kind=pdf`、`kind=md`、节点编号、URL 参数或内部路径），"
    "应统一转为自然业务表达（如「PDF 原件」「原文链接」）；翻页核对链接或连续重复读取等琐碎过程无需汇报。"
    "调用工具同轮附带的文字仅作过程进度提示，不会展示在最终答复正文中；"
    "真正面向用户的完整结论（无论长短）必须在不再调用工具的最后一轮直接输出，勿使用「见上方」「已在上方给出」等指代。"
)
_SCRIPT_SUFFIXES = {".py", ".sh", ".bash", ".zsh"}
_SCRATCH_SUFFIXES = {".txt", ".log", ".tmp", ".bak", ".out"}
_REPORT_SUFFIXES = {".md", ".pdf", ".docx", ".pptx", ".html", ".htm", ".xlsx"}
_STAGE_BODY_MARKER_RE = re.compile(r"^(?:#{1,6}\s|[-*_]{3,}\s*$|```|\|)")


def _extract_stage_narration(content: str) -> str:
    """
    功能：从工具调用同轮的模型文本中提取干净的首句阶段汇报。
    作用：防止模型在带 `tool_calls` 的同轮提前输出完整 Markdown 报告时，
          将正文标题或分隔线残片截断写入用户可见的阶段汇报里程碑。
    """
    if not content:
        return ""
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _STAGE_BODY_MARKER_RE.match(line):
            return ""
        # 同行内若拼接了 Markdown 分隔线或二级以上标题，截断在正文边界前
        head = re.split(r"\s+(?:---+|\*\*\*+|#{2,6}\s)", line, maxsplit=1)[0].strip()
        return " ".join(head.split())[:160]
    return ""


def _to_budget_messages(messages: Sequence[ModelMessage]) -> list[BudgetMessage]:
    """将执行图消息序列转换为 `core/context_budget.py` 所需的零框架标准值对象。"""
    budget_messages: list[BudgetMessage] = []
    for idx, msg in enumerate(messages):
        calls = tuple(
            BudgetToolCall(
                call_id=c.call_id,
                tool_name=c.tool_name,
                arguments_json=json.dumps(dict(c.arguments), ensure_ascii=False, sort_keys=True),
            )
            for c in msg.tool_calls
        )
        budget_messages.append(
            BudgetMessage(
                index=idx,
                role=msg.role.value,
                content=msg.content,
                tool_calls=calls,
                tool_call_id=msg.tool_call_id,
                name=msg.name,
            )
        )
    return budget_messages


def _estimate_active_tools_tokens(tools: Sequence[ToolDefinition]) -> int:
    """估算当前轮随模型请求下发的工具 Schema 固定开销。"""
    payloads = [
        (
            t.name,
            t.description,
            json.dumps(dict(t.parameters_schema), ensure_ascii=False, sort_keys=True),
        )
        for t in tools
    ]
    return estimate_tools_schema_tokens(payloads)


def _materialize_projected_messages(
    messages: Sequence[ModelMessage],
    plan: ContextProjectionPlan,
) -> list[ModelMessage]:
    """
    功能：按只读投影计划装配实际送模消息列表（绝不修改原始账本）。
    作用：确保契约锚点与稳定工作记忆/持久句柄块位于前缀，活跃工作区保持连续且末尾消息始终为真实会话轮次。
    """
    projected: list[ModelMessage] = [messages[idx] for idx in plan.anchor_indices]
    if plan.summary_text:
        projected.append(ModelMessage(ModelRole.USER, plan.summary_text))
    projected.extend(messages[idx] for idx in plan.active_indices)
    return projected


def validate_calls(calls, allowed_tools=None):
    """
    功能：整批校验模型提议的工具调用，任一条参数不完整、含未知键、类型不符或未授权即拦截整批。
    作用：落实施工红线“半截工具参数零派发”，同时兼容内置工具的可选参数与扩展工具契约。
    """
    tool_pool = tuple(allowed_tools) if allowed_tools is not None else TOOLS
    validate_tool_batch(tuple(calls), tool_pool)


def tool(name, fields):
    """构造仅接受指定字符串字段的工具 OpenAI/LangChain Schema。"""
    return ToolDefinition(
        name,
        name,
        dict(
            type="object",
            properties={k: {"type": "string"} for k in fields},
            required=fields,
            additionalProperties=False,
        ),
    )


TOOLS = BUILTIN_TOOLS

EXTERNAL_TOOLS = (
    tool("web_search", ["query"]),
    tool("web_read", ["url"]),
    tool("file_download", ["url", "filename"]),
    tool("api_request", ["method", "url", "body"]),
)

_EXTERNAL_TOOL_PERMISSIONS = {
    "web_search": ExternalToolPermission.WEB_SEARCH,
    "web_read": ExternalToolPermission.WEB_READ,
    "file_download": ExternalToolPermission.FILE_DOWNLOAD,
    "api_request": ExternalToolPermission.API_REQUEST,
}


class State(TypedDict, total=False):
    """LangGraph 内部状态：保存消息历史、上下文压缩工作记忆快照与循环收敛标志。"""

    messages: list
    compaction_state: dict
    done: bool


def _pick_work_artifact(
    paths: list[str],
    *,
    final_answer: str = "",
    mtimes: dict[str, float] | None = None,
    fresh_paths: set[str] | None = None,
) -> str | None:
    """
    功能：从 `/work` 产出的文件列表里挑选最可能作为主交付物的文件路径。
    作用：优先忽略 `.py`/`.sh` 临时脚本与前序未修改文件，综合正文点名、报告类后缀（`.md`/`.pdf`/`.xlsx` 等）与修改时间。
    """
    if not paths:
        return None
    answer_text = final_answer or ""

    def _mention_rank(rel_path: str) -> int:
        if not answer_text:
            return 0
        work_token = f"/work/{rel_path}"
        basename = rel_path.rsplit("/", 1)[-1]
        if (
            re.search(rf"(?<![A-Za-z0-9_./-]){re.escape(work_token)}(?![A-Za-z0-9_.-])", answer_text)
            or re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(basename)}(?![A-Za-z0-9_.-])", answer_text)
        ):
            return 1
        return 0

    def _score(item: tuple[int, str]) -> tuple[int, int, int, int, float, int]:
        index, rel_path = item
        suffix = ("." + rel_path.rsplit(".", 1)[-1].lower()) if "." in rel_path else ""
        is_non_script = 0 if suffix in _SCRIPT_SUFFIXES else 1
        is_fresh = 1 if (fresh_paths is None or rel_path in fresh_paths) else 0
        if suffix in _SCRIPT_SUFFIXES:
            deliverable_tier = 0
        elif suffix in _SCRATCH_SUFFIXES:
            deliverable_tier = 1
        elif suffix in _REPORT_SUFFIXES:
            deliverable_tier = 3
        else:
            deliverable_tier = 2
        return (
            is_non_script,
            is_fresh,
            _mention_rank(rel_path),
            deliverable_tier,
            float((mtimes or {}).get(rel_path, 0.0)),
            index,
        )

    return max(enumerate(paths), key=_score)[1]


def _decode_messages(messages):
    """将检查点中的 JSON 消息字典反序列化为领域 `ModelMessage` 列表。"""
    return [
        ModelMessage(
            role=ModelRole(message["role"]),
            content=message["content"],
            tool_calls=tuple(ToolCallProposal(**call) for call in message["tool_calls"]),
            tool_call_id=message["tool_call_id"],
            name=message["name"],
        )
        for message in messages
    ]


def _pad_unanswered_tool_calls(
    messages: list[ModelMessage],
    calls: Sequence[ToolCallProposal],
    start_index: int,
    first_reason: str,
) -> None:
    """
    功能：当一批 `tool_calls` 在中途因缺权暂停或并发中断退出时，为未执行的调用补齐占位 `TOOL` 消息。
    作用：确保恢复会话后 `ASSISTANT(tool_calls)` 与 `TOOL` 回执数量严格配对，不被上游模型 API 拒收。
    """
    for idx in range(start_index, len(calls)):
        text = first_reason if idx == start_index else "1: 因前置工具调用中断，本次尚未执行"
        messages.append(
            ModelMessage(
                ModelRole.TOOL,
                text,
                tool_call_id=calls[idx].call_id,
            )
        )


class GraphCheckpointSaver(InMemorySaver):
    """持久化 LangGraph 已生成的检查点，恢复时由账本校准输入。"""

    def __init__(self, persist, intent_version):
        """绑定异步持久回调与当前要求的意图版本，防止旧意图覆盖检查点。"""
        super().__init__()
        self.persist = persist
        self.intent_version = intent_version

    async def aput(self, config, checkpoint, metadata, new_versions):
        """在内存检查点写入后同步把带版本标记的状态快照落库。"""
        saved = await super().aput(config, checkpoint, metadata, new_versions)
        await self.persist({
            "version": 2,
            "intent_version": self.intent_version,
            "checkpoint": checkpoint,
        })
        return saved


class UnifiedExecutionGraph:
    """
    统一模型与工具执行图适配器（唯一主执行循环）。
    兼容无沙箱纯对话、只读 Skill、C2 外部工具以及延迟拉起隔离沙箱的文件处理/产物交付任务。
    """

    def __init__(
        self,
        session,
        model,
        max_tokens: int,
        *,
        max_input_chars: int = _DEFAULT_MAX_INPUT_CHARS,
        max_input_tokens: int | None = None,
        compaction_enabled: bool = True,
        compaction_trigger_ratio: float = DEFAULT_COMPACTION_TRIGGER_RATIO,
        compaction_keep_recent_ratio: float = DEFAULT_COMPACTION_KEEP_RECENT_RATIO,
        hard_limit_ratio: float = DEFAULT_HARD_LIMIT_RATIO,
        max_stage_artifact_bytes: int = _MAX_ARTIFACT_BYTES,
        tool_output_char_limit: int | None = None,
        leaf_externalize_chars: int = DEFAULT_LEAF_EXTERNALIZE_CHARS,
    ):
        """
        功能：注入可选沙箱工厂（无 `files` 配置时可为 `None`）、模型端口、输出上限与输入上下文预算。
        """
        self.session = session
        self.model = model
        self.max_tokens = max_tokens
        self.max_input_chars = max_input_chars
        self.max_input_tokens = resolve_max_input_tokens(max_input_chars, max_input_tokens)
        self.budget_policy = ContextBudgetPolicy(
            max_input_tokens=self.max_input_tokens,
            compaction_enabled=compaction_enabled,
            compaction_trigger_ratio=compaction_trigger_ratio,
            compaction_keep_recent_ratio=compaction_keep_recent_ratio,
            hard_limit_ratio=hard_limit_ratio,
        )
        self.max_stage_artifact_bytes = max_stage_artifact_bytes
        self.tool_output_char_limit = compute_tool_output_char_limit(
            max_input_chars,
            configured_limit=tool_output_char_limit,
        )
        self.leaf_externalize_chars = leaf_externalize_chars

    async def invoke(
        self,
        execution,
        inputs: Sequence[tuple[str, bytes] | bytes],
        plan: FileTaskPlan,
        record_dispatch: Callable[[int], Awaitable[bool]],
        begin_tool: Callable[[str, str], Awaitable[bool]],
        finish_tool: Callable[[str, int], Awaitable[None]],
        resume: tuple[list[dict], bytes] | None = None,
        save_step: Callable[[list[dict], bytes], Awaitable[bool]] | None = None,
        persist_checkpoint: Callable[[dict], Awaitable[None]] | None = None,
        skill_packages: Sequence[LoadedSkillPackage] = (),
        external_tools: ExternalToolsPort | None = None,
        authorize_external_tool: Callable[[ExternalToolPermission], Awaitable[bool]] | None = None,
        persist_artifacts: bool = True,
        check_interrupt: Callable[[], Awaitable[str | None]] | None = None,
        on_keep_running_snapshot: Callable[[tuple[dict, ...], bytes | None, tuple[dict, ...], bool], Awaitable[None]] | None = None,
        registered_tools: Sequence[RegisteredToolSpec] = (),
        authorize_registered_tool: Callable[[str], Awaitable[tuple[bool, RegisteredToolSpec | None, str]]] | None = None,
        execute_registered_tool: Callable[[RegisteredToolSpec, dict, str], Awaitable[object]] | None = None,
        emit_event: Callable[[ExecutionEventInput], Awaitable[None]] | None = None,
        emit_stream_delta: Callable[[str, int, str], None] | None = None,
        should_stream_model: Callable[[], bool] | None = None,
        resume_compaction_state: dict | None = None,
    ) -> ExecutionGraphResult:
        """
        功能：按统一执行循环推进任务并返回文本答复、可选交付字节、步数与暂停原因。
        """
        used = execution.used_model_steps
        last_report_key: tuple[str, str] | None = None

        async def _emit(
            *,
            step_index: int,
            audience: str,
            event_type: str,
            phase: str,
            status: str,
            title: str,
            detail: str | None = None,
            payload: dict | None = None,
            duration_ms: int | None = None,
        ) -> None:
            """发射脱敏执行轨迹或阶段汇报事件；非核心观测失败不影响主任务推进。"""
            if emit_event is None:
                return
            try:
                await emit_event(
                    ExecutionEventInput(
                        execution_id=execution.execution_id,
                        step_index=step_index,
                        audience=audience,
                        event_type=event_type,
                        phase=phase,
                        status=status,
                        title=title,
                        detail=detail,
                        payload=payload,
                        duration_ms=duration_ms,
                    )
                )
            except Exception:
                logger.warning("写入执行轨迹事件失败，跳过以免影响主循环", exc_info=True)

        async def _emit_report(
            *,
            step_index: int,
            phase: str,
            title: str,
            status: str = "running",
            detail: str | None = None,
            payload: dict | None = None,
            report_kind: str = "activity",
            force: bool = False,
        ) -> None:
            """
            面向用户的阶段汇报发射器：
            - `report_kind="milestone"`：模型结论型阶段汇报与阻塞确认，沉淀为对话区阶段结论列表；
            - `report_kind="activity"`：确定性兜底动作，仅用于运行中顶部实时状态提示，不污染里程碑列表。
            """
            nonlocal last_report_key
            clean_title = title.strip()[:160]
            if not clean_title:
                return
            key = (report_kind, phase, clean_title)
            if not force and last_report_key == key:
                return
            last_report_key = key
            merged_payload = dict(payload or {})
            merged_payload["report_kind"] = report_kind
            await _emit(
                step_index=step_index,
                audience="user_report",
                event_type="stage_report",
                phase=phase,
                status=status,
                title=clean_title,
                detail=detail,
                payload=merged_payload,
            )
        verified_candidate: bytes | None = None
        candidate_filename: str | None = None
        candidate_content_type: str | None = None
        final_answer: str | None = None
        paused_reason: str | None = None
        pending_confirmation: dict | None = None
        handover_messages: tuple[dict, ...] = ()
        handover_archive: bytes | None = None
        handover_overflow = False
        handover_artifacts: tuple[dict, ...] = ()
        delivered_artifacts: tuple[dict, ...] = ()
        declared_artifacts: list[dict[str, str]] | None = None
        handover_requested = False
        failure = "模型预算用尽，尚未完成任务"
        loop_guard = LoopProgressGuard()
        compaction_state = CompactionState.from_dict(resume_compaction_state)

        skill_files: dict[str, bytes] = {}
        for pkg in skill_packages:
            for rel_path, content in pkg.files.items():
                skill_files[f"{pkg.binding.skill_id}/{rel_path}"] = content

        authorized_external_names = frozenset(getattr(execution, "authorized_tools", ()) or ())
        authorized_external_tools = (
            tuple(t for t in EXTERNAL_TOOLS if t.name in authorized_external_names)
            if external_tools is not None
            else ()
        )
        if self.session is None:
            sandbox_tools = ()
        elif persist_artifacts:
            sandbox_tools = TOOLS
        else:
            sandbox_tools = tuple(t for t in TOOLS if t.name != "publish_artifacts")
        active_tools = sandbox_tools + authorized_external_tools
        registered_tool_map: dict[str, RegisteredToolSpec] = {}
        if registered_tools:
            used_names = {t.name for t in active_tools}
            extra_defs: list[ToolDefinition] = []
            for spec in registered_tools:
                exposed_name = spec.name
                if exposed_name in used_names:
                    exposed_name = f"{spec.name}__{spec.tool_id[-6:]}"
                while exposed_name in used_names:
                    exposed_name = f"{exposed_name}_x"
                used_names.add(exposed_name)
                registered_tool_map[exposed_name] = spec
                desc = f"{spec.display_name}：{spec.description}".strip("：")
                if spec.side_effect == "write":
                    desc = f"{desc}（写操作，需人工确认）"
                extra_defs.append(
                    ToolDefinition(
                        name=exposed_name,
                        description=desc,
                        parameters_schema=spec.input_schema or {"type": "object", "properties": {}},
                    )
                )
            active_tools = active_tools + tuple(extra_defs)

        class _LazySandbox:
            """按需延迟启动沙箱控制器：首次触及沙箱工具或文件写/查时才拉起容器并在执行内复用。"""

            def __init__(self) -> None:
                self._ctx = None
                self.instance = None

            async def ensure(self):
                """若沙箱尚未初始化，此刻按配置创建并激活唯一沙箱实例。"""
                if session_factory is None:
                    raise RuntimeError("当前 Worker 未配置沙箱环境，无法执行本地沙箱操作")
                if self.instance is None:
                    factory_sig = inspect.signature(session_factory)
                    self._ctx = (
                        session_factory(inputs, skill_files=skill_files)
                        if "skill_files" in factory_sig.parameters
                        else session_factory(inputs)
                    )
                    self.instance = await self._ctx.__aenter__()
                return self.instance

            async def close(self) -> None:
                """若本次执行曾激活过沙箱，统一释放容器与临时目录。"""
                if self._ctx is not None:
                    ctx = self._ctx
                    self._ctx = None
                    self.instance = None
                    await ctx.__aexit__(None, None, None)

        session_factory = self.session
        lazy_sandbox = _LazySandbox()
        mounted = [
            (
                item[0] if isinstance(item, tuple) and len(item) == 2 else f"{i}.csv",
                item[1] if isinstance(item, tuple) and len(item) == 2 else item,
            )
            for i, item in enumerate(inputs)
        ]

        try:
            policy = StepBudgetPolicy(execution.max_model_steps)
            async def _list_work_mtimes(sandbox_inst) -> tuple[list[str], dict[str, float]]:
                rc_ls, listed = await sandbox_inst.run(
                    "/bin/bash",
                    "-c",
                    "find /work -maxdepth 3 -type f ! -path '*/.*' | sed 's#^/work/##' | sort",
                )
                rel_paths = [
                    line.strip()
                    for line in listed.decode(errors="replace").splitlines()
                    if line.strip()
                ] if rc_ls == 0 else []
                mtimes: dict[str, float] = {}
                if rel_paths:
                    rc_stat, stat_raw = await sandbox_inst.run(
                        "python3",
                        "-c",
                        "import json,os,sys; print(json.dumps({p: os.path.getmtime('/work/'+p) for p in sys.argv[1:] if os.path.exists('/work/'+p)}))",
                        *rel_paths,
                    )
                    if rc_stat == 0:
                        try:
                            parsed_mtimes = json.loads(stat_raw.decode(errors="replace"))
                            if isinstance(parsed_mtimes, dict):
                                mtimes = {
                                    str(k): float(v)
                                    for k, v in parsed_mtimes.items()
                                    if isinstance(v, (int, float))
                                }
                        except Exception:
                            mtimes = {}
                return rel_paths, mtimes

            initial_work_mtimes: dict[str, float] = {}
            try:
                if resume is not None and resume[1]:
                    sandbox = await lazy_sandbox.ensure()
                    await sandbox.restore_workspace(resume[1])
                    mounted = getattr(sandbox, "named_inputs", mounted)
                    _, initial_work_mtimes = await _list_work_mtimes(sandbox)

                async def next_step(
                    messages: list[ModelMessage],
                    done: bool,
                    *,
                    force_persist: bool = False,
                ) -> dict:
                    """
                    功能：按需保存当前消息与工作区快照。
                    作用：在中间步及预算耗尽、提前暂停等未交付退出场景均持久化现场，避免已完成工作与工具历史丢失。
                    """
                    if (not done or force_persist) and save_step is not None:
                        archive = b""
                        if lazy_sandbox.instance is not None:
                            try:
                                archive = await lazy_sandbox.instance.snapshot_workspace()
                            except ValueError:
                                archive = b""
                        saved = await save_step([asdict(message) for message in messages], archive)
                        done = done or (not saved)
                    return {
                        "messages": [asdict(message) for message in messages],
                        "compaction_state": compaction_state.to_dict(),
                        "done": done,
                    }

                async def collect_handover_payload() -> tuple[bytes | None, tuple[dict, ...], bool]:
                    """在热沙箱内导出工作区归档与阶段产物；归档超限时降级跳过归档并标记缺口。"""
                    archive: bytes | None = None
                    overflow = False
                    artifacts: list[dict] = []
                    if lazy_sandbox.instance is not None:
                        try:
                            archive = await lazy_sandbox.instance.snapshot_workspace()
                        except ValueError:
                            archive = None
                            overflow = True
                        rc_ls, listed = await lazy_sandbox.instance.run(
                            "/bin/bash",
                            "-c",
                            "find /work -maxdepth 3 -type f ! -path '*/.*' | sed 's#^/work/##' | sort",
                        )
                        if rc_ls == 0:
                            for rel_path in listed.decode(errors="replace").splitlines():
                                rel_path = rel_path.strip()
                                if not rel_path or rel_path.startswith("/") or ".." in rel_path.split("/"):
                                    continue
                                rc_file, payload = await lazy_sandbox.instance.run(
                                    "/bin/cat", "--", f"/work/{rel_path}"
                                )
                                if rc_file == 0 and len(payload) <= self.max_stage_artifact_bytes:
                                    filename = rel_path.rsplit("/", 1)[-1]
                                    artifacts.append({
                                        "filename": filename,
                                        "path": rel_path,
                                        "content": payload,
                                        "content_type": mimetypes.guess_type(filename)[0] or "application/octet-stream",
                                    })
                    return archive, tuple(artifacts), overflow

                async def wait_for_barrier_or_handover(current_messages: list[ModelMessage]) -> bool:
                    """在派发前处理未决可逆屏障驻留、不停机拍照或停机交接；返回 True 表示应退出图交接。"""
                    nonlocal handover_messages, handover_archive, handover_artifacts, handover_overflow, handover_requested
                    if check_interrupt is None:
                        return False
                    while True:
                        signal = await check_interrupt()
                        if signal is None:
                            return False
                        if signal == "park":
                            await asyncio.sleep(0.05)
                            continue
                        if signal == "keep_running_snapshot":
                            snap_msgs = tuple(asdict(message) for message in current_messages)
                            archive, artifacts, overflow = await collect_handover_payload()
                            if on_keep_running_snapshot is not None:
                                await on_keep_running_snapshot(snap_msgs, archive, artifacts, overflow)
                            continue
                        handover_requested = True
                        handover_messages = tuple(asdict(message) for message in current_messages)
                        handover_archive, handover_artifacts, handover_overflow = await collect_handover_payload()
                        await next_step(current_messages, True, force_persist=True)
                        return True

                async def step(state):
                    """消费一次模型预算，整批校验并执行工具，再按任务模式检查收尾条件。"""
                    nonlocal used, verified_candidate, candidate_filename, candidate_content_type, final_answer, paused_reason, pending_confirmation, failure
                    nonlocal handover_messages, handover_archive, handover_artifacts, handover_overflow, handover_requested
                    nonlocal delivered_artifacts, declared_artifacts, compaction_state
                    messages = _decode_messages(state["messages"])
                    if await wait_for_barrier_or_handover(messages):
                        return {
                            "messages": [asdict(message) for message in messages],
                            "compaction_state": compaction_state.to_dict(),
                            "done": True,
                        }
                    if not check_step_dispatch_budget(policy, BudgetUsage(used)).is_allowed:
                        return await next_step(messages, True, force_persist=True)

                    tools_schema_tokens = _estimate_active_tools_tokens(active_tools)
                    budget_messages = _to_budget_messages(messages)
                    projection_plan = plan_context_projection(
                        budget_messages,
                        state=compaction_state,
                        policy=self.budget_policy,
                        current_step=used + 1,
                        tools_schema_tokens=tools_schema_tokens,
                        can_user_narrow_scope=(plan.verify_candidate is None),
                        continuation_name=_CONTINUATION_CHUNK_NAME,
                    )
                    if projection_plan.compaction_slice is not None:
                        before_compact_total = projection_plan.estimated_total_tokens
                        compact_outcome = await compact_context_slice(
                            model=self.model,
                            state=compaction_state,
                            compaction_slice=projection_plan.compaction_slice,
                            current_step=used + 1,
                            goal=execution.goal,
                            max_output_tokens=self.max_tokens,
                        )
                        compaction_state = compact_outcome.state
                        projection_plan = plan_context_projection(
                            budget_messages,
                            state=compaction_state,
                            policy=self.budget_policy,
                            current_step=used + 1,
                            tools_schema_tokens=tools_schema_tokens,
                            can_user_narrow_scope=(plan.verify_candidate is None),
                            continuation_name=_CONTINUATION_CHUNK_NAME,
                        )
                        await _emit(
                            step_index=used + 1,
                            audience="trace",
                            event_type="context_compacted",
                            phase="working",
                            status="succeeded" if compact_outcome.status == "succeeded" else "info",
                            title=(
                                "触发高水位上下文滚动压缩"
                                if compact_outcome.status == "succeeded"
                                else "上下文压缩失败已降级连续安全阀"
                            ),
                            detail=compact_outcome.error_reason or None,
                            payload={
                                "trigger_reason": "high_watermark",
                                "status": compact_outcome.status,
                                "before_tokens": before_compact_total,
                                "after_tokens": projection_plan.estimated_total_tokens,
                                "slice_before_tokens": compact_outcome.before_tokens,
                                "slice_after_tokens": compact_outcome.after_tokens,
                                "compacted_group_range": list(compact_outcome.compacted_group_range),
                                "kept_recent_groups": max(
                                    0, projection_plan.total_groups - projection_plan.active_group_start
                                ),
                                "summary_chars": len(compaction_state.summary_text),
                                "compaction_input_tokens": compact_outcome.input_tokens,
                                "compaction_output_tokens": compact_outcome.output_tokens,
                            },
                        )

                    if projection_plan.overflow_action == "pause":
                        paused_reason = projection_plan.overflow_reason
                        return await next_step(messages, True, force_persist=True)
                    if projection_plan.overflow_action == "fail":
                        failure = projection_plan.overflow_reason
                        return {
                            "messages": [asdict(message) for message in messages],
                            "compaction_state": compaction_state.to_dict(),
                            "done": True,
                        }
                    if projection_plan.hard_trimmed_messages > 0:
                        await _emit(
                            step_index=used + 1,
                            audience="trace",
                            event_type="context_budget_trimmed",
                            phase="working",
                            status="info",
                            title="触发硬安全阀连续裁剪旧历史",
                            payload={
                                "before_tokens": projection_plan.pre_trim_estimated_tokens,
                                "after_tokens": projection_plan.estimated_total_tokens,
                                "budget_limit_tokens": projection_plan.budget_limit_tokens,
                                "dropped_groups": list(projection_plan.hard_trimmed_groups),
                                "dropped_messages": projection_plan.hard_trimmed_messages,
                                "reason": "hard_limit_safety_trim",
                            },
                        )
                    model_messages = _materialize_projected_messages(messages, projection_plan)

                    if not await record_dispatch(used + 1):
                        if await wait_for_barrier_or_handover(messages):
                            return {
                                "messages": [asdict(message) for message in messages],
                                "compaction_state": compaction_state.to_dict(),
                                "done": True,
                            }
                        if not await record_dispatch(used + 1):
                            handover_requested = True
                            handover_messages = tuple(asdict(message) for message in messages)
                            handover_archive, handover_artifacts, handover_overflow = await collect_handover_payload()
                            await next_step(messages, True, force_persist=True)
                            return {
                                "messages": [asdict(message) for message in messages],
                                "compaction_state": compaction_state.to_dict(),
                                "done": True,
                            }
                    used += 1
                    current_step = used
                    step_started_at = time.monotonic()
                    if current_step == 1 and last_report_key is None:
                        await _emit_report(
                            step_index=current_step,
                            phase="preparing",
                            title="正在理解需求并规划执行",
                        )
                    await _emit(
                        step_index=current_step,
                        audience="trace",
                        event_type="model_step_started",
                        phase="thinking",
                        status="running",
                        title=f"第 {current_step} 步 · 模型推理",
                        payload={
                            "step_index": current_step,
                            "message_count": len(model_messages),
                            "raw_message_count": len(messages),
                            "projected_message_count": len(model_messages),
                            "estimated_input_tokens": projection_plan.estimated_total_tokens,
                            "budget_limit_tokens": projection_plan.budget_limit_tokens,
                            "compaction_count": compaction_state.compaction_count,
                            "tool_count": len(active_tools),
                        },
                    )

                    async def _call_model():
                        stream_fn = getattr(self.model, "generate_stream", None)
                        want_stream = (
                            stream_fn is not None
                            and emit_stream_delta is not None
                            and (should_stream_model is None or should_stream_model())
                        )
                        if want_stream:
                            return await stream_fn(
                                model_messages,
                                active_tools,
                                self.max_tokens,
                                on_text_delta=lambda delta: emit_stream_delta("answer", current_step, delta),
                                on_reasoning_delta=lambda delta: emit_stream_delta("thinking", current_step, delta),
                            )
                        return await self.model.generate(model_messages, active_tools, self.max_tokens)

                    if check_interrupt is None:
                        result = await _call_model()
                    else:
                        model_task = asyncio.create_task(_call_model())
                        interrupted = False
                        try:
                            while not model_task.done():
                                await asyncio.wait({model_task}, timeout=0.05)
                                if model_task.done():
                                    break
                                signal = await check_interrupt()
                                if signal == "keep_running_snapshot" and on_keep_running_snapshot is not None:
                                    snap_msgs = tuple(asdict(message) for message in messages)
                                    archive, artifacts, overflow = await collect_handover_payload()
                                    await on_keep_running_snapshot(snap_msgs, archive, artifacts, overflow)
                                    continue
                                if signal in ("handover", "control"):
                                    interrupted = True
                                    model_task.cancel()
                                    await asyncio.gather(model_task, return_exceptions=True)
                                    handover_requested = True
                                    handover_messages = tuple(asdict(message) for message in messages)
                                    handover_archive, handover_artifacts, handover_overflow = await collect_handover_payload()
                                    await next_step(messages, True, force_persist=True)
                                    return {
                                        "messages": [asdict(message) for message in messages],
                                        "compaction_state": compaction_state.to_dict(),
                                        "done": True,
                                    }
                            result = await model_task
                        finally:
                            if not model_task.done() and not interrupted:
                                model_task.cancel()
                                await asyncio.gather(model_task, return_exceptions=True)

                    model_duration_ms = int((time.monotonic() - step_started_at) * 1000)
                    real_in_tokens = getattr(result, "input_tokens", None)
                    cached_in_tokens = getattr(result, "cached_input_tokens", None)
                    cache_hit_ratio = (
                        round(cached_in_tokens / real_in_tokens, 4)
                        if isinstance(real_in_tokens, int)
                        and real_in_tokens > 0
                        and isinstance(cached_in_tokens, int)
                        else None
                    )
                    compaction_state = compaction_state.with_usage_baseline(
                        real_input_tokens=real_in_tokens,
                        raw_estimated_tokens=projection_plan.raw_estimated_tokens,
                    )
                    thinking_preview, thinking_truncated = truncate_preview(getattr(result, "reasoning", ""), limit=1200)
                    content_preview, content_truncated = truncate_preview(result.content, limit=800)
                    await _emit(
                        step_index=current_step,
                        audience="trace",
                        event_type="model_step_finished",
                        phase="thinking",
                        status="succeeded" if result.finish_reason in (ModelFinishReason.STOP, ModelFinishReason.TOOL_CALLS) else "info",
                        title=f"第 {current_step} 步 · 模型推理完成",
                        detail=(
                            f"提议调用 {len(result.tool_calls)} 个工具"
                            if result.finish_reason == ModelFinishReason.TOOL_CALLS
                            else ("生成答复正文" if result.finish_reason == ModelFinishReason.STOP else f"结束原因：{result.finish_reason.value}")
                        ),
                        payload={
                            "step_index": current_step,
                            "finish_reason": result.finish_reason.value,
                            "input_tokens": real_in_tokens,
                            "cached_input_tokens": cached_in_tokens,
                            "cache_hit_ratio": cache_hit_ratio,
                            "output_tokens": result.output_tokens,
                            "tool_call_count": len(result.tool_calls),
                            "thinking_summary": thinking_preview or None,
                            "thinking_truncated": thinking_truncated,
                            "content_preview": content_preview or None,
                            "content_truncated": content_truncated,
                        },
                        duration_ms=model_duration_ms,
                    )

                    # 1. 模型输出因达到最大长度被截断（finish_reason == length）
                    if result.finish_reason == ModelFinishReason.LENGTH:
                        await _emit(
                            step_index=current_step,
                            audience="trace",
                            event_type="guard_notice",
                            phase="working",
                            status="info",
                            title="输出达到单轮长度上限，自动续写中",
                            payload={"kind": "max_tokens_continuation", "had_tool_calls": bool(result.tool_calls)},
                        )
                        if result.tool_calls:
                            messages.append(
                                ModelMessage(
                                    ModelRole.USER,
                                    "上一轮输出因长度上限被截断，其携带的半截工具调用已全部丢弃且未执行。"
                                    "请重新发出完整参数，或将长写入拆分为多个较小的块逐步写入。",
                                )
                            )
                            exhausted = used >= policy.max_model_steps
                            return await next_step(messages, exhausted, force_persist=exhausted)
                        partial = result.content.strip()
                        if partial:
                            messages.append(
                                ModelMessage(
                                    ModelRole.ASSISTANT,
                                    partial,
                                    name=_CONTINUATION_CHUNK_NAME,
                                )
                            )
                            messages.append(
                                ModelMessage(
                                    ModelRole.USER,
                                    "你的上一轮答复在达到长度限制处被截断，请紧接上文继续补全剩余章节，不要重复已输出部分。",
                                )
                            )
                            exhausted = used >= policy.max_model_steps
                            return await next_step(messages, exhausted, force_persist=exhausted)
                        raise ValueError("模型输出达到长度限制且无有效内容")

                    if result.finish_reason == ModelFinishReason.TOOL_CALLS:
                        calls = result.tool_calls
                        validate_calls(calls, active_tools)
                        messages.append(
                            ModelMessage(ModelRole.ASSISTANT, result.content, calls)
                        )
                        model_narrated = False
                        narration = _extract_stage_narration(result.content)
                        if narration:
                            # 模型主动说出的阶段说明最贴近业务语义，优先作为面向用户的阶段性汇报
                            first_tool = calls[0].tool_name if calls else ""
                            first_kind = (
                                "registered_http"
                                if first_tool in registered_tool_map
                                else ("external" if first_tool in _EXTERNAL_TOOL_PERMISSIONS else "builtin")
                            )
                            first_display = (
                                registered_tool_map[first_tool].display_name
                                if first_tool in registered_tool_map
                                else None
                            )
                            inferred_phase, _ = classify_tool_report(
                                first_tool,
                                tool_kind=first_kind,
                                display_name=first_display,
                            )
                            await _emit_report(
                                step_index=current_step,
                                phase=inferred_phase,
                                title=narration[:160],
                                report_kind="milestone",
                                force=True,
                            )
                            model_narrated = True
                        for idx, c in enumerate(calls):
                            action_id = uuid4().hex
                            tool_started_at = time.monotonic()
                            tool_display_name: str | None = None
                            tool_kind = "builtin"
                            tool_ok = True
                            tool_exit_code: int = 0
                            tool_status_code: int | None = None
                            raw_payload = ""
                            leading_notice = ""
                            tool_source = c.tool_name
                            is_untrusted = False
                            tool_content_type: str | None = None
                            sanitized_args = sanitize_tool_arguments(c.arguments)
                            if c.tool_name in _EXTERNAL_TOOL_PERMISSIONS:
                                tool_kind = "external"
                                tool_phase, fallback_title = classify_tool_report(c.tool_name, tool_kind=tool_kind)
                                perm = _EXTERNAL_TOOL_PERMISSIONS[c.tool_name]
                                has_perm = (
                                    await authorize_external_tool(perm)
                                    if authorize_external_tool is not None
                                    else (perm.value in getattr(execution, "authorized_tools", ()))
                                )
                                if not has_perm:
                                    tool_ok = False
                                    tool_exit_code = 1
                                    raw_payload = (
                                        f"外部工具 {c.tool_name} 未获授权或已被撤回，本次未执行；"
                                        "请改用其他已授权工具，或直接基于已有信息完成回答并向用户说明受限点。"
                                    )
                                elif not await begin_tool(action_id, c.tool_name):
                                    _pad_unanswered_tool_calls(
                                        messages,
                                        calls,
                                        idx,
                                        "1: 工具调用因并发抢占或控制指令终止",
                                    )
                                    return await next_step(messages, True, force_persist=True)
                                else:
                                    if not model_narrated:
                                        await _emit_report(step_index=current_step, phase=tool_phase, title=fallback_title)
                                    await _emit(
                                        step_index=current_step,
                                        audience="trace",
                                        event_type="tool_started",
                                        phase=tool_phase,
                                        status="running",
                                        title=f"调用外部工具 · {c.tool_name}",
                                        payload={
                                            "action_id": action_id,
                                            "tool_name": c.tool_name,
                                            "display_name": c.tool_name,
                                            "tool_kind": tool_kind,
                                            "arguments": sanitized_args,
                                        },
                                    )
                                    ext_res = await external_tools.invoke(
                                        ExternalToolRequest(
                                            tool_name=c.tool_name,
                                            permission=perm,
                                            arguments=dict(c.arguments),
                                            operation_id=action_id,
                                        )
                                    )
                                    tool_ok = bool(ext_res.ok)
                                    tool_exit_code = 0 if tool_ok else 1
                                    await finish_tool(action_id, tool_exit_code)
                                    if ext_res.ok and ext_res.file_bytes is not None:
                                        if self.session is None:
                                            tool_ok = False
                                            tool_exit_code = 1
                                            alt_names = [
                                                name for name in ("web_read", "api_request")
                                                if name in authorized_external_names
                                            ]
                                            alt_hint = (
                                                f"若只需文本内容请改用 {' 或 '.join(alt_names)}。"
                                                if alt_names
                                                else "请改用其他已授权工具或直接向用户说明无法保存。"
                                            )
                                            raw_payload = (
                                                "当前 Worker 未启用沙箱与文件存储，无法落地保存二进制下载文件；"
                                                + alt_hint
                                            )
                                        else:
                                            safe_name = posixpath.basename(
                                                (ext_res.filename or c.arguments.get("filename") or "download.bin").replace("\\", "/")
                                            ) or "download.bin"
                                            sandbox = await lazy_sandbox.ensure()
                                            await sandbox.run(
                                                "/bin/bash",
                                                "-c",
                                                'mkdir -p /work && cat > "/work/$1"',
                                                "write",
                                                safe_name,
                                                data=ext_res.file_bytes,
                                            )
                                            raw_payload = f"已下载文件并保存到 /work/{safe_name}（{len(ext_res.file_bytes)} 字节）"
                                    else:
                                        # 优先取适配器剥离后的纯净原文，未提供时兼容仅返回 payload 的测试替身。
                                        raw_payload = (
                                            ext_res.raw_payload
                                            if getattr(ext_res, "raw_payload", None) is not None
                                            else (ext_res.payload or "")
                                        )
                                        tool_content_type = getattr(ext_res, "content_type", None)
                                        is_untrusted = bool(raw_payload)
                            elif c.tool_name in registered_tool_map:
                                tool_kind = "registered_http"
                                reg_spec = registered_tool_map[c.tool_name]
                                tool_display_name = reg_spec.display_name
                                if authorize_registered_tool is not None:
                                    is_allowed, latest_spec, deny_reason = await authorize_registered_tool(reg_spec.tool_id)
                                else:
                                    is_allowed, latest_spec, deny_reason = (
                                        (f"tool:{reg_spec.tool_id}" in getattr(execution, "authorized_tools", ())),
                                        reg_spec,
                                        f"缺少注册工具权限：{reg_spec.tool_id}",
                                    )
                                if not is_allowed or latest_spec is None:
                                    paused_reason = deny_reason or f"缺少注册工具权限：{reg_spec.tool_id}"
                                    await _emit_report(
                                        step_index=current_step,
                                        phase="paused",
                                        status="paused",
                                        title=paused_reason,
                                        report_kind="milestone",
                                        force=True,
                                    )
                                    _pad_unanswered_tool_calls(
                                        messages,
                                        calls,
                                        idx,
                                        f"1: 执行已暂停，{paused_reason}",
                                    )
                                    return await next_step(messages, True, force_persist=True)
                                tool_display_name = latest_spec.display_name
                                tool_phase, fallback_title = classify_tool_report(
                                    c.tool_name,
                                    tool_kind=tool_kind,
                                    display_name=tool_display_name,
                                    side_effect=latest_spec.side_effect,
                                )
                                if latest_spec.require_confirmation:
                                    try:
                                        preview_req = render_safe_http_request(
                                            method=latest_spec.http_method,
                                            url_template=latest_spec.url_template,
                                            param_bindings=latest_spec.param_bindings,
                                            arguments=dict(c.arguments),
                                            parameters_schema=latest_spec.input_schema,
                                            static_headers=latest_spec.static_headers,
                                            auth_headers=latest_spec.auth_headers,
                                            auth_query=latest_spec.auth_query,
                                        )
                                    except InvalidToolRequestError as req_err:
                                        tool_ok = False
                                        tool_exit_code = 1
                                        raw_payload = f"参数校验失败（{req_err}），请修正参数后重试。"
                                    else:
                                        op_id = f"op_{uuid4().hex}"
                                        pending_confirmation = {
                                            "operation_id": op_id,
                                            "tool_id": latest_spec.tool_id,
                                            "tool_name": c.tool_name,
                                            "display_name": latest_spec.display_name,
                                            "method": preview_req.method,
                                            "preview_url": preview_req.preview_url,
                                            "arguments": dict(c.arguments),
                                            "side_effect": latest_spec.side_effect,
                                            "call_id": c.call_id,
                                            "summary": f"{preview_req.method} {preview_req.preview_url}",
                                        }
                                        paused_reason = f"等待确认写操作：{latest_spec.display_name}（{preview_req.method} {preview_req.preview_url}）"
                                        await _emit(
                                            step_index=current_step,
                                            audience="user_report",
                                            event_type="confirmation_requested",
                                            phase="waiting_confirmation",
                                            status="paused",
                                            title=f"需要你确认写操作：{latest_spec.display_name}",
                                            detail=f"{preview_req.method} {preview_req.preview_url}",
                                            payload={
                                                "operation_id": op_id,
                                                "tool_id": latest_spec.tool_id,
                                                "tool_name": c.tool_name,
                                                "display_name": latest_spec.display_name,
                                                "method": preview_req.method,
                                                "preview_url": preview_req.preview_url,
                                                "arguments": sanitized_args,
                                            },
                                        )
                                        _pad_unanswered_tool_calls(
                                            messages,
                                            calls,
                                            idx,
                                            "1: 等待用户人工确认写操作（paused）",
                                        )
                                        return await next_step(messages, True, force_persist=True)
                                elif execute_registered_tool is None:
                                    tool_ok = False
                                    tool_exit_code = 1
                                    raw_payload = "当前 Worker 未启用 HTTP Tool 执行器。"
                                else:
                                    if not await begin_tool(action_id, c.tool_name):
                                        _pad_unanswered_tool_calls(
                                            messages,
                                            calls,
                                            idx,
                                            "1: 工具调用因并发抢占或控制指令终止",
                                        )
                                        return await next_step(messages, True, force_persist=True)
                                    if not model_narrated:
                                        await _emit_report(step_index=current_step, phase=tool_phase, title=fallback_title)
                                    await _emit(
                                        step_index=current_step,
                                        audience="trace",
                                        event_type="tool_started",
                                        phase=tool_phase,
                                        status="running",
                                        title=f"调用工具 · {tool_display_name}",
                                        payload={
                                            "action_id": action_id,
                                            "tool_id": latest_spec.tool_id,
                                            "tool_name": c.tool_name,
                                            "display_name": tool_display_name,
                                            "tool_kind": tool_kind,
                                            "method": latest_spec.http_method,
                                            "arguments": sanitized_args,
                                        },
                                    )
                                    reg_res = await execute_registered_tool(latest_spec, dict(c.arguments), action_id)
                                    tool_ok = bool(getattr(reg_res, "ok", False))
                                    tool_exit_code = 0 if tool_ok else 1
                                    tool_status_code = getattr(reg_res, "status_code", None)
                                    tool_source = f"tool:{latest_spec.name}"
                                    tool_content_type = getattr(reg_res, "content_type", None)
                                    await finish_tool(action_id, tool_exit_code)
                                    raw_body = getattr(reg_res, "raw_payload", None)
                                    if raw_body is None:
                                        raw_body = getattr(reg_res, "payload", "") or ""
                                    if tool_ok:
                                        raw_payload = raw_body
                                        is_untrusted = bool(raw_payload)
                                    else:
                                        err_msg = getattr(reg_res, "error_message", "") or "调用失败"
                                        err_kind = getattr(reg_res, "error_kind", None)
                                        prefix = f"[{err_kind.value}] " if err_kind is not None else ""
                                        leading_notice = f"{prefix}{err_msg}"
                                        raw_payload = raw_body
                                        is_untrusted = bool(raw_payload)
                            elif c.tool_name == "publish_artifacts":
                                tool_kind = "builtin"
                                tool_phase, fallback_title = classify_tool_report(c.tool_name, tool_kind=tool_kind)
                                if not await begin_tool(action_id, c.tool_name):
                                    _pad_unanswered_tool_calls(
                                        messages,
                                        calls,
                                        idx,
                                        "1: 工具调用因并发抢占或控制指令终止",
                                    )
                                    return await next_step(messages, True, force_persist=True)
                                if not model_narrated:
                                    await _emit_report(step_index=current_step, phase=tool_phase, title=fallback_title)
                                await _emit(
                                    step_index=current_step,
                                    audience="trace",
                                    event_type="tool_started",
                                    phase=tool_phase,
                                    status="running",
                                    title="登记交付产物清单",
                                    payload={
                                        "action_id": action_id,
                                        "tool_name": c.tool_name,
                                        "display_name": "登记交付产物",
                                        "tool_kind": tool_kind,
                                        "arguments": sanitized_args,
                                    },
                                )
                                raw_items = list(c.arguments.get("artifacts") or ())
                                normalized_decl: list[dict[str, str]] = []
                                invalid_reason: str | None = None
                                for item in raw_items:
                                    raw_path = str(item.get("path") or "").strip().replace("\\", "/")
                                    norm_path = posixpath.normpath(raw_path)
                                    if not norm_path.startswith("/work/") or norm_path == "/work/":
                                        invalid_reason = f"交付路径必须位于 /work/ 下：{raw_path}"
                                        break
                                    rel_path = norm_path[len("/work/"):]
                                    if not rel_path or rel_path.startswith("../") or ".." in rel_path.split("/"):
                                        invalid_reason = f"非法交付路径：{raw_path}"
                                        break
                                    normalized_decl.append({
                                        "path": rel_path,
                                        "role": str(item.get("role") or "primary"),
                                        "description": str(item.get("description") or "").strip(),
                                    })
                                if invalid_reason is None and normalized_decl:
                                    if lazy_sandbox.instance is None and self.session is None:
                                        invalid_reason = "当前执行未启用沙箱工作区，无法核验交付文件"
                                    else:
                                        sandbox = await lazy_sandbox.ensure()
                                        for item in normalized_decl:
                                            rc_chk, chk_out = await sandbox.run(
                                                "python3",
                                                "-c",
                                                "import os,sys; p='/work/'+sys.argv[1]; "
                                                "print(os.path.getsize(p) if os.path.isfile(p) else -1)",
                                                item["path"],
                                            )
                                            try:
                                                file_size = int(chk_out.decode(errors="replace").strip()) if rc_chk == 0 else -1
                                            except ValueError:
                                                file_size = -1
                                            if file_size < 0:
                                                invalid_reason = f"文件不存在：/work/{item['path']}"
                                                break
                                            if file_size > self.max_stage_artifact_bytes:
                                                invalid_reason = f"文件超过单文件大小上限：/work/{item['path']}"
                                                break
                                if invalid_reason is not None:
                                    tool_ok = False
                                    tool_exit_code = 1
                                    await finish_tool(action_id, 1)
                                    raw_payload = f"交付声明失败：{invalid_reason}"
                                else:
                                    tool_ok = True
                                    tool_exit_code = 0
                                    declared_artifacts = normalized_decl
                                    await finish_tool(action_id, 0)
                                    p_cnt = sum(1 for i in normalized_decl if i["role"] == "primary")
                                    s_cnt = sum(1 for i in normalized_decl if i["role"] == "supporting")
                                    raw_payload = (
                                        f"已登记交付清单（主产物 {p_cnt} 个，辅助材料 {s_cnt} 个）。"
                                        "注意：调用工具同轮附带的文字仅作过程进度记录，不会展示在最终答复正文中；"
                                        "请在下一轮无工具调用时直接向用户输出完整结论（无论长短），勿使用「已在上方给出」等指代。"
                                    )
                            else:
                                tool_kind = "builtin"
                                tool_phase, fallback_title = classify_tool_report(c.tool_name, tool_kind=tool_kind)
                                tool_started = False

                                async def authorize():
                                    """派发沙箱工具前先过仓储门禁，确保租约与无挂起控制约束有效。"""
                                    nonlocal tool_started
                                    allowed = await begin_tool(action_id, c.tool_name)
                                    if allowed:
                                        tool_started = True
                                    return allowed

                                if not model_narrated:
                                    await _emit_report(step_index=current_step, phase=tool_phase, title=fallback_title)
                                await _emit(
                                    step_index=current_step,
                                    audience="trace",
                                    event_type="tool_started",
                                    phase=tool_phase,
                                    status="running",
                                    title=f"沙箱工具 · {c.tool_name}",
                                    payload={
                                        "action_id": action_id,
                                        "tool_name": c.tool_name,
                                        "display_name": c.tool_name,
                                        "tool_kind": tool_kind,
                                        "arguments": sanitized_args,
                                    },
                                )
                                sandbox = await lazy_sandbox.ensure()
                                try:
                                    reply = await run_builtin_sandbox_tool(sandbox, c, authorize=authorize)
                                except ValueError as tool_error:
                                    tool_ok = False
                                    tool_exit_code = 1
                                    if tool_started:
                                        await finish_tool(action_id, 1)
                                    raw_payload = (
                                        f"工具执行受限（{tool_error}）。"
                                        "请缩小单次输出范围或将完整结果写入 /work/ 后分段读取。"
                                    )
                                else:
                                    if reply is None:
                                        _pad_unanswered_tool_calls(
                                            messages,
                                            calls,
                                            idx,
                                            "1: 工具调用因并发抢占或控制指令终止",
                                        )
                                        return await next_step(messages, True, force_persist=True)
                                    rc, out = reply
                                    tool_ok = rc == 0
                                    tool_exit_code = rc
                                    await finish_tool(action_id, rc)
                                    raw_payload = out.decode(errors="replace")

                            tool_duration_ms = int((time.monotonic() - tool_started_at) * 1000)
                            raw_trace_text = (
                                f"{tool_exit_code}: {leading_notice}\n{raw_payload}".strip()
                                if leading_notice
                                else f"{tool_exit_code}: {raw_payload}"
                            )
                            res_preview, res_truncated = truncate_preview(raw_trace_text)
                            await _emit(
                                step_index=current_step,
                                audience="trace",
                                event_type="tool_finished",
                                phase=tool_phase,
                                status="succeeded" if tool_ok else "failed",
                                title=f"{tool_display_name or c.tool_name} {'完成' if tool_ok else '失败'}",
                                payload={
                                    "action_id": action_id,
                                    "tool_name": c.tool_name,
                                    "display_name": tool_display_name or c.tool_name,
                                    "tool_kind": tool_kind,
                                    "arguments": sanitized_args,
                                    "ok": tool_ok,
                                    "exit_code": tool_exit_code,
                                    "status_code": tool_status_code,
                                    "result_preview": res_preview,
                                    "truncated": res_truncated,
                                },
                                duration_ms=tool_duration_ms,
                            )

                            is_reading_externalized = (
                                c.tool_name == "read"
                                and str(c.arguments.get("path", "")).strip().startswith("/work/.tool_outputs/")
                            )
                            pipeline_result = await apply_tool_output_pipeline(
                                raw_payload,
                                exit_code=tool_exit_code,
                                action_id=action_id,
                                source=tool_source,
                                is_untrusted=is_untrusted,
                                tool_output_char_limit=self.tool_output_char_limit,
                                leaf_externalize_chars=self.leaf_externalize_chars,
                                content_type=tool_content_type,
                                leading_notice=leading_notice,
                                has_sandbox=(self.session is not None),
                                ensure_sandbox=lazy_sandbox.ensure,
                                skip_externalize=is_reading_externalized,
                            )
                            if pipeline_result.written_files:
                                hint_parts = []
                                if pipeline_result.plan.stages_applied:
                                    hint_parts.append("stages=" + ",".join(pipeline_result.plan.stages_applied))
                                summary_hint = ", ".join(hint_parts)
                                for ext_file in pipeline_result.written_files:
                                    compaction_state = compaction_state.with_external_record(
                                        step_index=current_step,
                                        tool_name=c.tool_name,
                                        path=ext_file.path,
                                        fmt=ext_file.fmt,
                                        chars=ext_file.chars,
                                        lines=ext_file.lines,
                                        summary_hint=summary_hint,
                                    )
                            if pipeline_result.plan.was_budgeted:
                                await _emit(
                                    step_index=current_step,
                                    audience="trace",
                                    event_type="tool_output_budgeted",
                                    phase=tool_phase,
                                    status="info",
                                    title=f"工具输出治理 · {tool_display_name or c.tool_name}",
                                    payload={
                                        "action_id": action_id,
                                        "tool_name": c.tool_name,
                                        "detected_format": pipeline_result.plan.detected_format,
                                        "original_chars": pipeline_result.plan.original_chars,
                                        "final_chars": pipeline_result.final_chars,
                                        "compression_ratio": pipeline_result.compression_ratio,
                                        "stages_applied": list(pipeline_result.plan.stages_applied),
                                        "write_fallback": pipeline_result.write_fallback,
                                        "external_files": [
                                            {
                                                "path": f.path,
                                                "format": f.fmt,
                                                "chars": f.chars,
                                                "lines": f.lines,
                                            }
                                            for f in pipeline_result.written_files
                                        ],
                                    },
                                )

                            loop_decision = loop_guard.record(c.tool_name, dict(c.arguments), raw_trace_text)
                            messages.append(
                                ModelMessage(
                                    ModelRole.TOOL,
                                    pipeline_result.message_text,
                                    tool_call_id=c.call_id,
                                )
                            )
                            if loop_decision.action is LoopAction.WARN:
                                await _emit(
                                    step_index=current_step,
                                    audience="trace",
                                    event_type="guard_notice",
                                    phase="working",
                                    status="info",
                                    title="循环守卫告警",
                                    detail=loop_decision.reason,
                                    payload={"kind": "loop_warn", "reason": loop_decision.reason},
                                )
                                messages.append(ModelMessage(ModelRole.USER, loop_decision.reason))
                            elif loop_decision.action is LoopAction.HARD_STOP:
                                await _emit(
                                    step_index=current_step,
                                    audience="trace",
                                    event_type="guard_notice",
                                    phase="failed",
                                    status="failed",
                                    title="触发无进展熔断",
                                    detail=loop_decision.reason,
                                    payload={"kind": "loop_hard_stop", "reason": loop_decision.reason},
                                )
                                failure = loop_decision.reason
                                return await next_step(messages, True, force_persist=True)
                    elif result.finish_reason != ModelFinishReason.STOP:
                        raise ValueError("未取得完整模型回复")

                    # 分支 1：明确要求“CSV 有序追加并保留重复行”的专项核验路径
                    if plan.verify_candidate is not None:
                        assert plan.candidate_path is not None
                        if lazy_sandbox.instance is not None:
                            rc, candidate = await lazy_sandbox.instance.run("/bin/cat", "--", plan.candidate_path)
                            if rc == 0:
                                try:
                                    plan.verify_candidate(candidate)
                                except ValueError as error:
                                    messages.append(ModelMessage(ModelRole.USER, str(error)))
                                else:
                                    verified_candidate = candidate
                                    candidate_filename = plan.candidate_path.rsplit("/", 1)[-1]
                                    candidate_content_type = mimetypes.guess_type(candidate_filename)[0] or "application/octet-stream"
                                    if result.content.strip():
                                        final_answer = result.content.strip()
                            elif result.finish_reason == ModelFinishReason.STOP:
                                messages.append(
                                    ModelMessage(ModelRole.USER, f"缺少 {plan.candidate_path}，请生成文件。")
                                )
                        elif result.finish_reason == ModelFinishReason.STOP:
                            messages.append(
                                ModelMessage(ModelRole.USER, f"缺少 {plan.candidate_path}，请生成文件。")
                            )
                        exhausted = used >= policy.max_model_steps
                        finished = verified_candidate is not None or exhausted
                        return await next_step(
                            messages,
                            finished,
                            force_persist=(exhausted and verified_candidate is None),
                        )

                    # 分支 2：通用文件解析 / 加工 / 外部工具 / 对话统一路径
                    if result.finish_reason == ModelFinishReason.STOP:
                        recovered_chunks = [
                            m.content.strip()
                            for m in messages
                            if m.role is ModelRole.ASSISTANT and m.name == _CONTINUATION_CHUNK_NAME and m.content.strip()
                        ]
                        tail_text = result.content.strip()
                        if recovered_chunks and tail_text:
                            text = "\n".join([*recovered_chunks, tail_text])
                        elif recovered_chunks:
                            text = "\n".join(recovered_chunks)
                        else:
                            text = tail_text
                        if lazy_sandbox.instance is not None and persist_artifacts:
                            collected_delivered: list[dict] = []
                            if declared_artifacts is not None:
                                for item in declared_artifacts:
                                    rc_cat, payload = await lazy_sandbox.instance.run("/bin/cat", "--", f"/work/{item['path']}")
                                    if rc_cat == 0 and len(payload) <= self.max_stage_artifact_bytes:
                                        fname = item["path"].rsplit("/", 1)[-1]
                                        guessed, _ = mimetypes.guess_type(fname)
                                        collected_delivered.append({
                                            "path": item["path"],
                                            "filename": fname,
                                            "content": payload,
                                            "content_type": guessed or "application/octet-stream",
                                            "role": item["role"],
                                            "description": item.get("description") or None,
                                        })
                            else:
                                rel_paths, mtimes = await _list_work_mtimes(lazy_sandbox.instance)
                                fresh_paths = {
                                    p for p in rel_paths
                                    if p not in initial_work_mtimes or mtimes.get(p, 0.0) > initial_work_mtimes[p] + 1e-6
                                }
                                chosen = _pick_work_artifact(
                                    rel_paths,
                                    final_answer=text,
                                    mtimes=mtimes,
                                    fresh_paths=fresh_paths if fresh_paths else None,
                                )
                                candidate_paths: list[tuple[str, str]] = []
                                if chosen is not None:
                                    candidate_paths.append((chosen, "primary"))
                                for p in rel_paths:
                                    if p == chosen or p not in fresh_paths:
                                        continue
                                    suffix = ("." + p.rsplit(".", 1)[-1].lower()) if "." in p else ""
                                    if suffix in _SCRIPT_SUFFIXES or suffix in _SCRATCH_SUFFIXES:
                                        continue
                                    candidate_paths.append((p, "supporting"))
                                for rel_path, role in candidate_paths:
                                    rc_cat, payload = await lazy_sandbox.instance.run("/bin/cat", "--", f"/work/{rel_path}")
                                    if rc_cat == 0 and len(payload) <= self.max_stage_artifact_bytes:
                                        fname = rel_path.rsplit("/", 1)[-1]
                                        guessed, _ = mimetypes.guess_type(fname)
                                        collected_delivered.append({
                                            "path": rel_path,
                                            "filename": fname,
                                            "content": payload,
                                            "content_type": guessed or "application/octet-stream",
                                            "role": role,
                                            "description": None,
                                        })
                            if collected_delivered:
                                delivered_artifacts = tuple(collected_delivered)
                                primary_item = next(
                                    (item for item in collected_delivered if item["role"] == "primary"),
                                    collected_delivered[0],
                                )
                                verified_candidate = primary_item["content"]
                                candidate_filename = primary_item["filename"]
                                candidate_content_type = primary_item["content_type"]

                        if text or verified_candidate is not None:
                            final_answer = text or None
                            return {
                                "messages": [asdict(message) for message in messages],
                                "compaction_state": compaction_state.to_dict(),
                                "done": True,
                            }

                        messages.append(
                            ModelMessage(
                                ModelRole.USER,
                                "请直接给出明确答复，或在必要时使用工具完成任务。",
                            )
                        )

                    exhausted = used >= policy.max_model_steps
                    return await next_step(messages, exhausted, force_persist=exhausted)

                graph = StateGraph(State)
                graph.add_node("step", step)
                graph.add_edge(START, "step")
                graph.add_conditional_edges("step", lambda s: END if s["done"] else "step")

                file_desc = "\n".join(
                    f"- /inputs/{name} ({len(data)} bytes)" for name, data in mounted
                )
                skill_section = ""
                if skill_packages:
                    skill_lines = []
                    for pkg in skill_packages:
                        mount_hint = (
                            f"，只读挂载于 `/skills/{pkg.binding.skill_id}/`"
                            if self.session is not None
                            else ""
                        )
                        skill_lines.append(
                            f"- Skill `{pkg.binding.skill_id}`（锁定版本 `{pkg.binding.version}`{mount_hint}）：\n"
                            f"{pkg.instruction_md[:2000]}"
                        )
                    skill_section = (
                        "\n\n已授权的参考 Skill（只读做法指引，不得覆盖用户原定业务规则或越权）：\n"
                        + "\n".join(skill_lines)
                    )
                if plan.verify_candidate is not None:
                    prompt = (
                        f"{execution.goal}\n"
                        f"已挂载只读输入文件：\n{file_desc}\n"
                        f"{plan.instruction}{skill_section}"
                    )
                elif mounted:
                    prompt = (
                        f"{execution.goal}\n\n"
                        f"已挂载只读输入文件（位于 /inputs/，不可修改）：\n{file_desc}\n"
                        "可用内置工具：ls（列目录）、glob（查文件）、grep（搜文本）、read（读取/按行分段读）、"
                        "write（写入/append追加）、str_replace（精准局部替换）、bash（仅 /work 目录可读写，/inputs 与 /skills 只读，沙箱禁网）、"
                        "publish_artifacts（声明正式交付给用户的文件，区分 primary 主产物与 supporting 辅助材料）。\n"
                        "请根据用户目标实际读取并处理文件：若仅需问答且未在 /work/ 创建新文件，直接输出最终答复即可，无需调用 publish_artifacts；"
                        "若在 /work/ 写入了临时文件但不交付任何文件，可调用 publish_artifacts(artifacts=[]) 清空交付清单；"
                        "若生成了报告或数据文件，请在结束前调用 publish_artifacts 明确区分 primary（主交付产物）与 supporting（可选核验/辅助材料），并在登记成功后的下一轮输出最终答复。\n"
                        "面向用户的最终答复请直接用清晰的业务语言呈现结论，不要暴露 `/work/`、`/inputs/`、`/skills/`、`is_verified`、MD5/SHA256 等内部路径或技术实现细节；"
                        f"交付文件会由系统自动渲染下载卡片，无需在正文中罗列路径。{_STAGE_REPORT_GUIDANCE}{skill_section}"
                    )
                elif self.session is not None:
                    if persist_artifacts:
                        work_hint = "计算脚本或生成交付文件（仅在生成需交付的 `/work/` 文件或需清空临时文件时调用 `publish_artifacts`），可按需调用内置工具"
                        builtin_names = "（`ls`、`glob`、`grep`、`read`、`write`、`str_replace`、`bash`、`publish_artifacts`）。\n"
                    else:
                        work_hint = "计算脚本或执行 Skill 脚本（`/work/` 仅作临时运行目录，请直接以文本答复交付完整结论），可按需调用内置工具"
                        builtin_names = "（`ls`、`glob`、`grep`、`read`、`write`、`str_replace`、`bash`）。\n"
                    prompt = (
                        f"{execution.goal}\n\n"
                        f"如问题可直接作答，请直接给出准确完整的文本回复；如需查询只读 Skill（`/skills/`）、"
                        f"{work_hint}"
                        f"{builtin_names}"
                        "面向用户的最终答复请直接用清晰的业务语言呈现结论，不要暴露 `/work/`、`/inputs/`、`/skills/`、`is_verified`、MD5/SHA256 等内部路径或技术实现细节。"
                        f"{_STAGE_REPORT_GUIDANCE}"
                        f"{skill_section}"
                    )
                else:
                    ext_hint = (
                        "如需查询外部信息或调用外部接口，可按需调用已授权外部工具"
                        f"（{'、'.join(f'`{t.name}`' for t in authorized_external_tools)}）。"
                        if authorized_external_tools
                        else ""
                    )
                    prompt = (
                        f"{execution.goal}\n\n"
                        f"请直接给出准确完整的回复。{ext_hint}"
                        f"{_STAGE_REPORT_GUIDANCE}"
                        f"{skill_section}"
                    )

                messages = []
                if execution.system_prompt:
                    messages.append(ModelMessage(ModelRole.SYSTEM, execution.system_prompt))
                messages.append(ModelMessage(ModelRole.USER, prompt))
                initial = resume[0] if (resume is not None and resume[0]) else [asdict(message) for message in messages]
                saver = None
                config = {"recursion_limit": policy.max_model_steps + 2}
                if persist_checkpoint is not None:
                    saver = GraphCheckpointSaver(persist_checkpoint, execution.intent_version)
                    config["configurable"] = {"thread_id": execution.execution_id}
                await graph.compile(checkpointer=saver).ainvoke(
                    {
                        "messages": initial,
                        "compaction_state": compaction_state.to_dict(),
                    },
                    config,
                )
            finally:
                await lazy_sandbox.close()
        except Exception as error:
            logger.exception(
                "UnifiedExecutionGraph execution failed: execution_id=%s used_model_steps=%s",
                getattr(execution, "execution_id", "unknown"),
                used,
            )
            return ExecutionGraphResult(
                used,
                failure=f"任务执行失败（{type(error).__name__}）",
            )

        return ExecutionGraphResult(
            used,
            candidate=verified_candidate,
            failure=failure,
            final_answer=final_answer,
            candidate_filename=candidate_filename,
            candidate_content_type=candidate_content_type,
            paused_reason=paused_reason,
            pending_confirmation=pending_confirmation,
            handover_requested=handover_requested,
            handover_messages=handover_messages,
            workspace_archive=handover_archive,
            workspace_overflow=handover_overflow,
            stage_artifacts=handover_artifacts,
            delivered_artifacts=delivered_artifacts,
            handover_compaction_state=(
                compaction_state.to_dict()
                if (handover_requested and (compaction_state.summary_text or compaction_state.external_registry))
                else None
            ),
            can_continue_via_dependencies=(
                verified_candidate is None
                and final_answer is None
                and paused_reason is None
                and used >= policy.max_model_steps
            ),
        )
