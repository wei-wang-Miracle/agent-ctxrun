"""
模块定位：adapters.inbound 层 —— 执行服务 REST/JSON API。
核心职责：提供执行创建、状态/进度查询、纯文本答复读取和运行中控制指令入口。
设计边界：用户身份由受信入口注入的请求头提供；生产反向代理必须认证并覆盖该头。
"""

from __future__ import annotations
import asyncio
from contextlib import asynccontextmanager
import json
from typing import Any, AsyncIterator, Literal
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from adapters.runtime.event_bus import InProcessExecutionEventBus
from application.control import ExecutionControl
from application.ports.execution_events import ExecutionEventBusPort, ExecutionStreamFrame
from application.ports.execution_repository import ControlAction, ControlCommand, ControlReceipt
from application.ports.tool_registry import ToolUnavailableError
from application.ports.trigger import ExecutionTriggerPort
from core.events import ExecutionEventInput
from core.execution import ExecutionTerminalError, RequestConflictError


class SkillRefBody(BaseModel):
    """创建执行时开放并请求锁定的 Skill 引用 DTO。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    skill_id: str = Field(min_length=1, max_length=128)
    version: str | None = Field(default=None, min_length=1, max_length=32)


class CreateExecutionBody(BaseModel):
    """
    功能：执行创建请求 DTO（兼容纯文本、文件、依赖接力与 Skill/权限授权）。
    作用：校验入站字段类型、长度与非空白约束，拒绝未知扩展字段。
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    request_id: str = Field(min_length=1, max_length=255)
    goal: str = Field(min_length=1)
    system_prompt: str | None = None
    input_file_ids: list[str] = Field(default_factory=list, max_length=8)
    dependencies: list[str] = Field(default_factory=list, max_length=16)
    authorized_tools: list[str] = Field(default_factory=list, max_length=16)
    skills: list[SkillRefBody] = Field(default_factory=list, max_length=8)
    context_execution_ids: list[str] = Field(default_factory=list, max_length=32)

    @field_validator("request_id", "goal")
    @classmethod
    def reject_blank_text(cls, value: str) -> str:
        """
        功能：拒绝纯空白字符串作为 `request_id` 或 `goal`。
        参数：
            value: 原始请求字符串。
        返回：
            str：校验通过的原字符串（不静默篡改用户输入内容）。
        """
        if not value.strip():
            raise ValueError("字段不能为空白字符串")
        return value


class ControlBody(BaseModel):
    """
    功能：运行中执行控制指令请求 DTO。
    作用：校验控制动作、`request_id` 非空白、补充/纠偏文本的存在性约束，以及可选的授权与附件更新。
    """

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=255, pattern=r"\S")
    action: ControlAction
    text: str | None = Field(default=None, max_length=65536, pattern=r"\S")
    grant_tools: list[str] = Field(default_factory=list, max_length=16)
    revoke_tools: list[str] = Field(default_factory=list, max_length=16)
    file_ids: list[str] = Field(default_factory=list, max_length=8)
    skill_version_overrides: dict[str, str] = Field(default_factory=dict)
    confirm_operation_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"\S")
    confirm_decision: Literal["approve", "reject"] | None = None

    @model_validator(mode="after")
    def validate_action_text(self):
        """校验 `supplement`/`correct` 必须带文本，且写确认字段须成对提供。"""
        if self.action.requires_text != (self.text is not None):
            raise ValueError("补充和纠偏必须提供 text，其他控制指令无需文本")
        if (self.confirm_operation_id is None) != (self.confirm_decision is None):
            raise ValueError("confirm_operation_id 与 confirm_decision 必须成对提供")
        if self.confirm_operation_id is not None and self.action != ControlAction.RESUME:
            raise ValueError("提交写操作确认决定时 action 必须为 resume")
        return self



class CreateExecutionResponse(BaseModel):
    """创建或重放请求的受理回执 DTO。"""
    execution_id: str
    state: str
    replayed: bool


class ExecutionResponse(BaseModel):
    """执行状态、预算进度与可用纯文本答复 DTO。"""
    execution_id: str
    state: str
    outcome: str | None
    progress: dict[str, int]
    final_answer: str | None
    failure_reason: str | None
    artifacts: list[dict] = Field(default_factory=list)
    verification: dict | None = None
    pause_reason: str | None = None
    authorized_tools: list[str] = Field(default_factory=list)
    skills: list[dict[str, str]] = Field(default_factory=list)
    coordination_phase: str = "none"
    completion_scope: str = "goal_delivery"
    superseded_by_execution_id: str | None = None
    pending_confirmation: dict[str, Any] | None = None
    current_report: dict[str, Any] | None = None


class ExecutionEventsResponse(BaseModel):
    """单次执行的持久化阶段汇报与轨迹事件分页响应。"""

    execution_id: str
    events: list[dict[str, Any]] = Field(default_factory=list)
    last_seq: int = 0


class ToolTestRunBody(BaseModel):
    """在线试调已注册 HTTP Tool 的请求体 DTO。"""

    model_config = ConfigDict(extra="forbid")

    arguments: dict[str, Any] = Field(default_factory=dict)


def create_app(
    control: ExecutionControl,
    *,
    trigger: ExecutionTriggerPort,
    event_bus: ExecutionEventBusPort | None = None,
) -> FastAPI:
    """创建可注入控制用例与实时事件总线的 FastAPI 应用，供生产组装和 HTTP 场景测试复用。"""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        """服务关闭时等待执行并释放运行组件。"""
        repository = getattr(application.state, "repository", None)
        close_model = getattr(getattr(application.state, "model_adapter", None), "close", None)
        try:
            if repository is not None:
                repository.start()
            start = getattr(trigger, "start", None)
            if start is not None:
                await start()
            try:
                yield
            finally:
                close = getattr(trigger, "close", None)
                if close is not None:
                    await close()
        finally:
            try:
                if close_model is not None:
                    await close_model()
            finally:
                if repository is not None:
                    repository.close()

    app = FastAPI(title="Agent Worker", version="1", lifespan=lifespan)
    app.state.control = control
    app.state.trigger = trigger
    app.state.event_bus = event_bus or InProcessExecutionEventBus()

    def _resolve_repository():
        """优先从 app.state 获取仓储，测试直接调 create_app 时回退读取 control.repository。"""
        return getattr(app.state, "repository", None) or getattr(control, "repository", None)

    def _require_user_id(raw_user_id: str) -> str:
        """
        功能：校验 `X-User-ID` 请求头非空白。
        参数：
            raw_user_id: 受信入口注入的用户标识请求头。
        返回：
            str：通过校验的用户标识。
        """
        if not raw_user_id.strip():
            raise HTTPException(status_code=422, detail="X-User-ID 不能为空白字符串")
        return raw_user_id

    @app.post("/v1/executions", response_model=CreateExecutionResponse, status_code=202)
    async def create_execution(
        body: CreateExecutionBody,
        x_user_id: str = Header(alias="X-User-ID", min_length=1),
    ) -> CreateExecutionResponse:
        """创建执行，冲突 request_id 映射为 HTTP 409。"""
        user_id = _require_user_id(x_user_id)
        file_inputs = ()
        file_rule = None
        if body.input_file_ids:
            resolver = getattr(app.state, "resolve_files", None)
            if resolver is None:
                raise HTTPException(501, "当前 Worker 未启用文件能力")
            file_inputs, file_rule = await resolver(user_id, body.input_file_ids, body.goal)
        try:
            result = await control.create(
                user_id=user_id,
                request_id=body.request_id,
                goal=body.goal,
                system_prompt=body.system_prompt,
                file_inputs=file_inputs,
                file_rule=file_rule,
                dependencies=tuple(body.dependencies),
                authorized_tools=tuple(body.authorized_tools),
                skills=tuple(item.model_dump(exclude_none=True) for item in body.skills),
                context_execution_ids=tuple(body.context_execution_ids),
            )
        except RequestConflictError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        return CreateExecutionResponse(
            execution_id=result.execution.execution_id,
            state=result.execution.state.value,
            replayed=result.is_replayed,
        )

    @app.get("/v1/executions/{execution_id}", response_model=ExecutionResponse)
    async def get_execution(
        execution_id: str,
        x_user_id: str = Header(alias="X-User-ID", min_length=1),
    ) -> ExecutionResponse:
        """按用户归属查询状态，越权和不存在统一映射为 HTTP 404。"""
        user_id = _require_user_id(x_user_id)
        execution = await control.get(user_id=user_id, execution_id=execution_id)
        if execution is None:
            raise HTTPException(status_code=404, detail="执行不存在")
        artifacts, verification = [], None
        describe_files = getattr(app.state, "describe_files", None)
        if describe_files is not None:
            artifacts, verification = await describe_files(execution)
        current_report = None
        repo = _resolve_repository()
        get_report = getattr(repo, "get_latest_user_report", None)
        if get_report is not None:
            current_report = await get_report(execution.execution_id)
        return ExecutionResponse(
            artifacts=artifacts, verification=verification,
            execution_id=execution.execution_id,
            state=execution.state.value,
            outcome=execution.outcome.value if execution.outcome else None,
            progress={
                "used_model_steps": execution.used_model_steps,
                "max_model_steps": execution.max_model_steps,
            },
            final_answer=execution.final_answer,
            failure_reason=execution.failure_reason,
            pause_reason=execution.pause_reason,
            authorized_tools=list(execution.authorized_tools),
            skills=[dict(item) for item in execution.skill_bindings],
            coordination_phase=execution.coordination_phase,
            completion_scope=execution.completion_scope,
            superseded_by_execution_id=execution.superseded_by_execution_id,
            pending_confirmation=execution.pending_confirmation,
            current_report=current_report,
        )

    @app.get("/v1/executions/{execution_id}/events", response_model=ExecutionEventsResponse)
    async def list_execution_events(
        execution_id: str,
        after_seq: int = Query(default=0, ge=0),
        limit: int = Query(default=500, ge=1, le=1000),
        x_user_id: str = Header(alias="X-User-ID", min_length=1),
    ) -> ExecutionEventsResponse:
        """按归属校验后返回 `after_seq` 之后的持久化阶段汇报与轨迹事件。"""
        user_id = _require_user_id(x_user_id)
        execution = await control.get(user_id=user_id, execution_id=execution_id)
        if execution is None:
            raise HTTPException(status_code=404, detail="执行不存在")
        repo = _resolve_repository()
        list_fn = getattr(repo, "list_events", None)
        if list_fn is None:
            return ExecutionEventsResponse(execution_id=execution_id, events=[], last_seq=after_seq)
        events = await list_fn(execution_id, after_seq=after_seq, limit=limit)
        serialized = [item.to_dict() for item in events]
        last_seq = serialized[-1]["seq"] if serialized else after_seq
        return ExecutionEventsResponse(execution_id=execution_id, events=serialized, last_seq=last_seq)

    @app.get("/v1/executions/{execution_id}/stream")
    async def stream_execution_events(
        execution_id: str,
        after_seq: int = Query(default=0, ge=0),
        x_user_id: str = Header(alias="X-User-ID", min_length=1),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        """
        功能：SSE 实时执行事件流端点（支持 `after_seq` 与 `Last-Event-ID` 断点续传）。
        作用：作为与 `exec_events` 账本一致的低延迟通知通道，不替代 REST 作为状态权威来源。
        """
        user_id = _require_user_id(x_user_id)
        execution = await control.get(user_id=user_id, execution_id=execution_id)
        if execution is None:
            raise HTTPException(status_code=404, detail="执行不存在")

        cursor = after_seq
        if last_event_id and last_event_id.strip().isdigit():
            cursor = max(cursor, int(last_event_id.strip()))

        repo = _resolve_repository()
        list_fn = getattr(repo, "list_events", None)
        get_report_fn = getattr(repo, "get_latest_user_report", None)
        bus: ExecutionEventBusPort = app.state.event_bus

        def _format_sse(frame: ExecutionStreamFrame) -> str:
            lines: list[str] = []
            if frame.event_id is not None:
                lines.append(f"id: {frame.event_id}")
            lines.append(f"event: {frame.event}")
            lines.append(f"data: {json.dumps(frame.data, ensure_ascii=False)}")
            return "\n".join(lines) + "\n\n"

        async def _generator() -> AsyncIterator[str]:
            seen_seq = cursor
            # 先挂订阅再补查数据库，确保订阅与回放交界处不漏发事件，再按 seq 去重。
            async with bus.subscribe(execution_id) as queue:
                if list_fn is not None:
                    backlog = await list_fn(execution_id, after_seq=seen_seq, limit=1000)
                    for item in backlog:
                        if item.seq <= seen_seq:
                            continue
                        seen_seq = item.seq
                        yield _format_sse(
                            ExecutionStreamFrame(
                                event="trace_event",
                                data=item.to_dict(),
                                event_id=item.seq,
                            )
                        )
                latest = await control.get(user_id=user_id, execution_id=execution_id)
                if latest is None:
                    return
                latest_report = await get_report_fn(execution_id) if get_report_fn is not None else None
                yield _format_sse(
                    ExecutionStreamFrame(
                        event="execution_state",
                        data={
                            "execution_id": latest.execution_id,
                            "state": latest.state.value,
                            "outcome": latest.outcome.value if latest.outcome else None,
                            "used_model_steps": latest.used_model_steps,
                            "max_model_steps": latest.max_model_steps,
                            "current_report": latest_report,
                            "pause_reason": latest.pause_reason,
                            "failure_reason": latest.failure_reason,
                        },
                    )
                )
                if latest.state.value == "ended":
                    return

                while True:
                    try:
                        frame = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        # 定时保活并复查权威账本状态，防止多进程切换或终态信号错过导致长连接挂死。
                        current = await control.get(user_id=user_id, execution_id=execution_id)
                        if current is None:
                            return
                        if list_fn is not None:
                            missed = await list_fn(execution_id, after_seq=seen_seq, limit=200)
                            for item in missed:
                                if item.seq <= seen_seq:
                                    continue
                                seen_seq = item.seq
                                yield _format_sse(
                                    ExecutionStreamFrame(
                                        event="trace_event",
                                        data=item.to_dict(),
                                        event_id=item.seq,
                                    )
                                )
                        if current.state.value == "ended":
                            latest_report = await get_report_fn(execution_id) if get_report_fn is not None else None
                            yield _format_sse(
                                ExecutionStreamFrame(
                                    event="execution_state",
                                    data={
                                        "execution_id": current.execution_id,
                                        "state": current.state.value,
                                        "outcome": current.outcome.value if current.outcome else None,
                                        "used_model_steps": current.used_model_steps,
                                        "max_model_steps": current.max_model_steps,
                                        "current_report": latest_report,
                                        "pause_reason": current.pause_reason,
                                        "failure_reason": current.failure_reason,
                                    },
                                )
                            )
                            return
                        yield ": keepalive\n\n"
                        continue

                    if frame.event == "trace_event" and frame.event_id is not None:
                        if frame.event_id <= seen_seq:
                            continue
                        seen_seq = frame.event_id
                    yield _format_sse(frame)
                    if frame.event == "execution_state" and frame.data.get("state") == "ended":
                        return

        return StreamingResponse(
            _generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/v1/executions/{execution_id}/controls", status_code=202)
    async def submit_control(
        execution_id: str,
        body: ControlBody,
        x_user_id: str = Header(alias="X-User-ID", min_length=1),
    ) -> ControlReceipt:
        """按用户归属受理控制指令（暂停、恢复、取消、补充或纠偏），冲突或终态映射为 HTTP 409。"""
        user_id = _require_user_id(x_user_id)
        file_inputs = ()
        if body.file_ids:
            resolver = getattr(app.state, "resolve_files", None)
            if resolver is None:
                raise HTTPException(501, "当前 Worker 未启用文件能力")
            file_inputs, _ = await resolver(user_id, body.file_ids, "")
        try:
            receipt = await control.accept_control(
                ControlCommand(
                    execution_id,
                    user_id,
                    body.request_id,
                    body.action,
                    body.text,
                    grant_tools=tuple(body.grant_tools),
                    revoke_tools=tuple(body.revoke_tools),
                    file_inputs=file_inputs,
                    skill_version_overrides=tuple(body.skill_version_overrides.items()),
                    confirm_operation_id=body.confirm_operation_id,
                    confirm_decision=body.confirm_decision,
                )
            )
        except (ExecutionTerminalError, RequestConflictError) as error:
            raise HTTPException(409, str(error)) from None
        if receipt is None:
            raise HTTPException(404, "执行不存在")
        repo = _resolve_repository()
        append_fn = getattr(repo, "append_event", None)
        if append_fn is not None and not getattr(receipt, "replayed", False):
            is_confirm = bool(body.confirm_operation_id and body.confirm_decision)
            action_labels = {
                "pause": "已收到暂停指令",
                "resume": "已恢复执行",
                "cancel": "已收到取消指令",
                "correct": "已收到纠偏指令",
                "supplement": "已收到补充要求",
            }
            if is_confirm:
                title = "你已批准写操作，继续执行" if body.confirm_decision == "approve" else "你已拒绝写操作"
                event_type = "confirmation_resolved"
                phase = "working" if body.confirm_decision == "approve" else "paused"
            else:
                title = action_labels.get(body.action.value, f"收到控制指令：{body.action.value}")
                event_type = "control_applied"
                phase = "paused" if body.action == ControlAction.PAUSE else ("failed" if body.action == ControlAction.CANCEL else "working")
            saved = await append_fn(
                ExecutionEventInput(
                    execution_id=execution_id,
                    step_index=0,
                    audience="user_report",
                    event_type=event_type,
                    phase=phase,
                    status="paused" if body.action == ControlAction.PAUSE else "info",
                    title=title,
                    detail=(body.text or "").strip()[:160] or None,
                    payload={
                        "action": body.action.value,
                        "intent_version": receipt.intent_version,
                        "confirm_operation_id": body.confirm_operation_id,
                        "confirm_decision": body.confirm_decision,
                    },
                )
            )
            app.state.event_bus.publish(
                execution_id,
                ExecutionStreamFrame(
                    event="trace_event",
                    data=saved.to_dict(),
                    event_id=saved.seq,
                ),
            )
            latest = await control.get(user_id=user_id, execution_id=execution_id)
            if latest is not None:
                app.state.event_bus.publish(
                    execution_id,
                    ExecutionStreamFrame(
                        event="execution_state",
                        data={
                            "execution_id": latest.execution_id,
                            "state": latest.state.value,
                            "outcome": latest.outcome.value if latest.outcome else None,
                            "used_model_steps": latest.used_model_steps,
                            "max_model_steps": latest.max_model_steps,
                            "current_report": {
                                "phase": saved.phase,
                                "title": saved.title,
                                "detail": saved.detail,
                                "step_index": saved.step_index,
                                "started_at": saved.created_at,
                            },
                            "pause_reason": latest.pause_reason,
                            "failure_reason": latest.failure_reason,
                        },
                    ),
                )
        return receipt

    @app.get("/v1/executions/{execution_id}/controls/{request_id}")
    async def get_control(
        execution_id: str,
        request_id: str,
        x_user_id: str = Header(alias="X-User-ID", min_length=1),
    ) -> ControlReceipt:
        """按用户归属查询控制请求受理与生效状态，越权或不存在映射为 HTTP 404。"""
        receipt = await control.get_control(execution_id, _require_user_id(x_user_id), request_id)
        if receipt is None:
            raise HTTPException(404, "控制指令不存在")
        return receipt

    @app.post("/v1/tools/{tool_id}/test-run")
    async def test_run_registered_tool(
        tool_id: str,
        body: ToolTestRunBody,
        x_user_id: str = Header(alias="X-User-ID", min_length=1),
    ) -> dict[str, Any]:
        """按用户身份实时校验已注册 Tool 权限并走统一 SSRF 执行器完成在线试调（返回严格脱敏）。"""
        user_id = _require_user_id(x_user_id)
        tool_registry = getattr(app.state, "tool_registry", None)
        http_tool_executor = getattr(app.state, "http_tool_executor", None)
        if tool_registry is None or http_tool_executor is None:
            raise HTTPException(status_code=503, detail="当前 Worker 未配置 Tool Registry")
        try:
            spec = await tool_registry.load_runtime_tool(user_id=user_id, tool_id=tool_id)
        except ToolUnavailableError as exc:
            status = exc.status_code if exc.status_code in (403, 404, 410) else 403
            raise HTTPException(status_code=status, detail=str(exc)) from exc

        res = await http_tool_executor.execute(
            spec,
            body.arguments,
            operation_id=f"test_{uuid4().hex}",
        )
        return {
            "tool_id": spec.tool_id,
            "ok": res.ok,
            "status_code": res.status_code,
            "elapsed_ms": res.elapsed_ms,
            "preview_url": res.preview_url,
            "payload": res.payload,
            "raw_bytes_len": res.raw_bytes_len,
            "truncated": res.truncated,
            "error_kind": res.error_kind.value if res.error_kind else None,
            "error_message": res.error_message,
        }

    return app
