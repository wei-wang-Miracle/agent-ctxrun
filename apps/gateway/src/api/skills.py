"""
模块定位：Gateway API 层 —— 独立 Capability Hub 反向代理路由。
核心职责：校验浏览器 HttpOnly 会话 Cookie 后，向可信独立 `services/capability-hub` 服务转发 `/api/skills*`、`/api/groups*` 与 `/api/tools*` 请求，
          完整保留 Query 参数、Multipart 流式体、`X-Checksum-SHA256` 与下载响应头。
设计边界：不自行读写 `skill_*` / `tool_*` 数据库或 MinIO 桶，不信任浏览器手写的 `X-User-Id` 请求头。
协作关系：依赖 `api/auth.py` 的 `identity`，优先通过 `CAPABILITY_HUB_URL` 与 `CAPABILITY_HUB_TOKEN` 对接独立 Capability Hub（兼容回退旧 `SKILL_HUB_*`）。
"""

from __future__ import annotations

import os
import re

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from api.auth import identity

router = APIRouter()

_SAFE_SUBPATH_RE = re.compile(r"^(?:/[a-zA-Z0-9._-]+)*$")
_MAX_GATEWAY_SKILL_BODY = 17 * 1024 * 1024
_SAFE_RESPONSE_HEADERS = {"content-type", "content-disposition", "x-skill-sha256", "cache-control"}


async def _forward_capability_hub(
    prefix: str, path: str, request: Request, owner: str
) -> Response:
    """
    功能：将已验签用户的技能/群组/工具 HTTP 请求安全转发至下游独立 Capability Hub。
    作用：统一剥离浏览器不可信身份头、强制带入 Cookie 验签用户与服务令牌，并原样透传 Query 与下载头。
    """
    if ".." in path or not _SAFE_SUBPATH_RE.fullmatch(path):
        raise HTTPException(404, "技能服务路径不存在")

    base = os.getenv("CAPABILITY_HUB_URL") or os.getenv("SKILL_HUB_URL")
    token = os.getenv("CAPABILITY_HUB_TOKEN") or os.getenv("SKILL_HUB_TOKEN")
    if not base or not token:
        raise HTTPException(503, "未配置独立 Capability Hub 服务地址或令牌")

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > _MAX_GATEWAY_SKILL_BODY:
            raise HTTPException(413, "请求体不能超过 16 MiB")

    headers = {
        "Authorization": f"Bearer {token}",
        "X-User-Id": owner,
    }
    if content_type := request.headers.get("content-type"):
        headers["Content-Type"] = content_type
    if checksum := request.headers.get("x-checksum-sha256"):
        headers["X-Checksum-SHA256"] = checksum

    target_url = f"{base.rstrip('/')}/{prefix}{path}"
    if request.url.query:
        target_url += f"?{request.url.query}"

    try:
        async with httpx.AsyncClient(timeout=60.0, trust_env=False) as client:
            result = await client.request(
                request.method,
                target_url,
                content=bytes(body),
                headers=headers,
            )
    except httpx.RequestError as error:
        raise HTTPException(502, "Capability Hub 服务暂不可用") from error

    forwarded_headers = {
        name: value
        for name, value in result.headers.items()
        if name.lower() in _SAFE_RESPONSE_HEADERS
    }
    return Response(result.content, status_code=result.status_code, headers=forwarded_headers)


@router.api_route(
    "/api/skills{path:path}",
    methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
)
async def proxy_skills(path: str, request: Request, owner: str = Depends(identity)) -> Response:
    """转发技能目录、发布、预览、互动、个人直授与下载请求。"""
    return await _forward_capability_hub("skills", path, request, owner)


@router.api_route(
    "/api/groups{path:path}",
    methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
)
async def proxy_groups(path: str, request: Request, owner: str = Depends(identity)) -> Response:
    """转发团队群组协作、入群审批与群组技能/工具授权请求。"""
    return await _forward_capability_hub("groups", path, request, owner)


@router.api_route(
    "/api/tools{path:path}",
    methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
)
async def proxy_tools(path: str, request: Request, owner: str = Depends(identity)) -> Response:
    """转发已注册 HTTP Tool 的 CRUD、授权与启停请求至 Capability Hub（test-run 由 routes.py 优先拦截至 Worker）。"""
    # 严禁浏览器通过 Gateway 访问仅面向 Worker 的 /runtime-spec 明文凭据端点
    segments = [seg.lower() for seg in path.split("/") if seg]
    if "runtime-spec" in segments:
        raise HTTPException(404, "工具服务路径不存在")
    return await _forward_capability_hub("tools", path, request, owner)
