"""浏览器入口 DTO、签名身份与流式代理路由。"""

import asyncio
import re
import tempfile
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Header, Query, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from api.auth import COOKIE, LIFETIME, identity, sign
from ports.worker import WorkerError

router = APIRouter(prefix="/api")
User = Annotated[str, Depends(identity)]


class LoginBody(BaseModel):
    """开发身份名称，不接受身份头作为替代入口。"""

    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")


class SessionBody(BaseModel):
    """新会话标题。"""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="新任务", min_length=1, max_length=200)


class SkillRefBody(BaseModel):
    """创建执行时开放并请求锁定的 Skill 引用。"""

    model_config = ConfigDict(extra="forbid")
    skill_id: str = Field(min_length=1, max_length=128)
    version: str | None = Field(default=None, min_length=1, max_length=32)


class MessageBody(BaseModel):
    """一次执行的稳定输入，附件及阶段 C 授权参数共同参与幂等判定。"""

    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1, max_length=128)
    goal: str = Field(min_length=1, max_length=32000)
    system_prompt: str | None = Field(default=None, max_length=32000)
    input_file_ids: list[str] = Field(default_factory=list, max_length=8)
    dependencies: list[str] = Field(default_factory=list, max_length=16)
    authorized_tools: list[str] = Field(default_factory=list, max_length=16)
    skills: list[SkillRefBody] = Field(default_factory=list, max_length=8)


class ControlBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1, max_length=128)
    action: str = Field(pattern=r"^(pause|resume|cancel|supplement|correct)$")
    text: str | None = Field(default=None, max_length=65536)
    grant_tools: list[str] = Field(default_factory=list, max_length=16)
    revoke_tools: list[str] = Field(default_factory=list, max_length=16)
    confirm_operation_id: str | None = Field(default=None, min_length=1, max_length=64)
    confirm_decision: str | None = Field(default=None, pattern=r"^(approve|reject)$")


class ToolTestRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    arguments: dict = Field(default_factory=dict)


@router.get("/system/status")
async def system_status(request: Request):
    """公开联通状态与能力，响应不包含配置密钥。"""
    return await request.app.state.worker.status()


@router.post("/auth/dev-login")
async def login(body: LoginBody, response: Response, request: Request):
    """签发开发态用户 Cookie。"""
    response.set_cookie(
        COOKIE,
        sign(body.user_id, request.app.state.cookie_secret),
        httponly=True,
        samesite="lax",
        secure=request.app.state.cookie_secure,
        max_age=LIFETIME,
    )
    return {"user_id": body.user_id}


@router.get("/auth/me")
async def me(user_id: User):
    """返回验签后的当前用户。"""
    return {"user_id": user_id}


@router.post("/auth/logout")
async def logout(response: Response):
    """删除开发登录 Cookie。"""
    response.delete_cookie(COOKIE)
    return {"ok": True}


@router.get("/sessions")
async def list_sessions(request: Request, user_id: User):
    """查询当前用户会话列表。"""
    return await asyncio.to_thread(request.app.state.repository.list_sessions, user_id)


@router.post("/sessions", status_code=201)
async def create_session(body: SessionBody, request: Request, user_id: User):
    """创建独立于 Worker 执行的会话。"""
    return await asyncio.to_thread(
        request.app.state.repository.create_session, user_id, body.title
    )


@router.get("/sessions/{session_id}")
async def detail(session_id: str, request: Request, user_id: User):
    """会话详情中的执行状态是最近一次同步投影。"""
    await request.app.state.service.recover_pending(user_id, session_id)
    return await asyncio.to_thread(
        request.app.state.repository.detail, user_id, session_id
    )


@router.post("/sessions/{session_id}/messages", status_code=202)
async def submit(session_id: str, body: MessageBody, request: Request, user_id: User):
    """向 Worker 提交用户目标。"""
    return await request.app.state.service.submit(
        user_id, session_id, body.model_dump()
    )


@router.get("/executions/{execution_id}")
async def execution(execution_id: str, request: Request, user_id: User):
    """实时同步运行中执行，终态读取本地账本。"""
    return await request.app.state.service.status(user_id, execution_id)


@router.get("/executions/{execution_id}/events")
async def execution_events(
    execution_id: str,
    request: Request,
    user_id: User,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=500, ge=1, le=1000),
):
    """校验归属后代理查询 Worker 的阶段性汇报与执行轨迹事件。"""
    return await request.app.state.service.events(
        user_id, execution_id, after_seq=after_seq, limit=limit
    )


@router.get("/executions/{execution_id}/stream")
async def execution_stream(
    execution_id: str,
    request: Request,
    user_id: User,
    after_seq: int = Query(default=0, ge=0),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
):
    """校验归属后透明透传 Worker SSE 实时事件流。"""
    stream = await request.app.state.service.stream(
        user_id, execution_id, after_seq=after_seq, last_event_id=last_event_id
    )
    return StreamingResponse(
        stream.chunks,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/executions/{execution_id}/controls", status_code=202)
async def control(execution_id: str, body: ControlBody, request: Request, user_id: User):
    payload = {
        k: v
        for k, v in body.model_dump().items()
        if v is not None and not (k in ("grant_tools", "revoke_tools") and v == [])
    }
    return await request.app.state.service.control(
        user_id, execution_id, payload
    )


@router.post("/tools/{tool_id}/test-run")
async def test_run_tool(tool_id: str, body: ToolTestRunBody, request: Request, user_id: User):
    """在线试调已注册 Tool：经由 Worker 适配器执行，绝不直落 Capability Hub。"""
    return await request.app.state.worker.test_run_tool(user_id, tool_id, body.model_dump())


_MAX_UPLOAD_BYTES = 64 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 256 * 1024


@router.post("/files", status_code=201)
async def upload(request: Request, user_id: User, file: UploadFile = File()):
    """分块读取并流式转发给 Worker（默认单文件上限 64 MiB）。"""
    max_bytes = getattr(request.app.state, "max_upload_bytes", _MAX_UPLOAD_BYTES)
    total = 0
    spool = tempfile.SpooledTemporaryFile(max_size=1024 * 1024)
    try:
        while chunk := await file.read(_UPLOAD_CHUNK_BYTES):
            total += len(chunk)
            if total > max_bytes:
                raise WorkerError(413, "file_too_large")
            spool.write(chunk)
        spool.seek(0)
        uploaded = await request.app.state.worker.upload(
            user_id, file.filename or "input.csv", spool
        )
    finally:
        spool.close()
        await file.close()
    await asyncio.to_thread(request.app.state.repository.save_upload, user_id, uploaded)
    return uploaded


@router.get("/executions/{execution_id}/artifacts/{artifact_id}/download")
async def download(
    execution_id: str, artifact_id: str, request: Request, user_id: User
):
    """仅代理本地已发布的终态或阶段产物，并保持流式读取。"""
    matched, stream = await request.app.state.service.download(
        user_id, execution_id, artifact_id
    )
    filename = matched.get("filename") or "result.csv"
    ascii_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "artifact"
    return StreamingResponse(
        stream.chunks,
        media_type=stream.content_type,
        headers={
            "Content-Disposition": f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(filename)}"
        },
    )
