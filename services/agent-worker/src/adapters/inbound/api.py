"""
模块定位：adapters.inbound 层 —— 执行服务 REST/JSON API。
核心职责：提供执行创建、状态/进度查询、纯文本答复读取和运行中控制指令入口。
设计边界：用户身份由受信入口注入的请求头提供；生产反向代理必须认证并覆盖该头。
"""

from __future__ import annotations
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from application.control import ExecutionControl
from application.ports.execution_repository import ControlAction, ControlCommand, ControlReceipt
from application.ports.trigger import ExecutionTriggerPort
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

    @model_validator(mode="after")
    def validate_action_text(self):
        """校验 `supplement`/`correct` 必须带文本且其余动作不得携带文本。"""
        if self.action.requires_text != (self.text is not None):
            raise ValueError("补充和纠偏必须提供 text，其他控制指令无需文本")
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


def create_app(control: ExecutionControl, *, trigger: ExecutionTriggerPort) -> FastAPI:
    """创建可注入控制用例的 FastAPI 应用，供生产组装和 HTTP 场景测试复用。"""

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
                )
            )
        except (ExecutionTerminalError, RequestConflictError) as error:
            raise HTTPException(409, str(error)) from None
        if receipt is None:
            raise HTTPException(404, "执行不存在")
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

    return app
