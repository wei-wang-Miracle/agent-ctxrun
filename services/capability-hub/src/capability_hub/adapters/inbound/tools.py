"""
模块定位：Skill Hub adapters/inbound —— HTTP API Tool 注册中心、运行时拉取与授权路由。
核心职责：解析 `/tools*` 与 `/groups/{group_id}/tool-grants*` 的 HTTP Query/JSON 参数并转交 `ToolService`，
          确保所有面向用户的响应严格脱敏，仅受控 `/runtime-spec` 在权限与 `active` 校验后输出明文凭据。
设计边界：不在路由层直接拼接 SQL 或写死权限判断，所有领域规则均沉淀在 `ToolService` 与 `core/tool_rules.py`。
协作关系：依赖 `auth.py` 提供的 `require_hub_user`，调用 `app.state.tool_service`。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from capability_hub.application.tool_service import ToolService
from capability_hub.core.domain import DEFAULT_CATEGORY_ID, DecisionStatus, ToolScope

from .auth import require_hub_user

router = APIRouter()


class ToolCreateBody(BaseModel):
    """注册新 HTTP API Tool 请求体。"""

    model_config = ConfigDict(extra="forbid")
    name: str
    display_name: str
    description: str
    category_id: str = DEFAULT_CATEGORY_ID
    tags: list[str] | str = Field(default_factory=list)
    visibility: str = "private"
    status: str = "active"
    http_method: str
    url_template: str
    parameters_schema_json: dict[str, Any]
    param_bindings_json: dict[str, Any]
    static_headers_json: dict[str, Any] = Field(default_factory=dict)
    auth_headers_json: dict[str, Any] = Field(default_factory=dict)
    auth_query_json: dict[str, Any] = Field(default_factory=dict)
    side_effect: str = "read"
    require_confirmation: bool | None = None
    idempotent: bool = False
    timeout_seconds: float | int = 15.0
    max_response_bytes: int = 1048576


class ToolPatchBody(BaseModel):
    """局部更新 HTTP API Tool 请求体（未传字段保持原值，鉴权 KV 支持增量覆盖与键级删除）。"""

    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    display_name: str | None = None
    description: str | None = None
    category_id: str | None = None
    tags: list[str] | str | None = None
    visibility: str | None = None
    status: str | None = None
    http_method: str | None = None
    url_template: str | None = None
    parameters_schema_json: dict[str, Any] | None = None
    param_bindings_json: dict[str, Any] | None = None
    static_headers_json: dict[str, Any] | None = None
    auth_headers_json: dict[str, Any] | None = None
    auth_query_json: dict[str, Any] | None = None
    remove_auth_header_keys: list[str] | None = None
    remove_auth_query_keys: list[str] | None = None
    side_effect: str | None = None
    require_confirmation: bool | None = None
    idempotent: bool | None = None
    timeout_seconds: float | int | None = None
    max_response_bytes: int | None = None


class GrantToolToGroupBody(BaseModel):
    """将指定 Tool 授权给群组的请求体。"""

    model_config = ConfigDict(extra="forbid")
    tool_id: str = Field(min_length=1, max_length=64)


class ToolGroupGrantDecisionBody(BaseModel):
    """群主审批群组 Tool 授权申请请求体。"""

    model_config = ConfigDict(extra="forbid")
    status: DecisionStatus


def _service(request: Request) -> ToolService:
    return request.app.state.tool_service


@router.get("/tools")
def list_tools(
    scope: ToolScope = Query(default="all"),
    category_id: str | None = Query(default=None),
    tag: str | None = Query(default=None),
    visibility: str | None = Query(default=None),
    status: str | None = Query(default=None),
    side_effect: str | None = Query(default=None),
    group_id: str | None = Query(default=None),
    search_keyword: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    viewer_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """分页检索当前用户可见 Tool 列表（强制脱敏返回）。"""
    return service.list_tools(
        viewer_user_id=viewer_user_id,
        scope=scope,
        category_id=category_id,
        tag=tag,
        visibility=visibility,
        status=status,
        side_effect=side_effect,
        group_id=group_id,
        search_keyword=search_keyword,
        page=page,
        page_size=page_size,
    )


@router.get("/tools/categories")
def list_tool_categories(
    viewer_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """返回当前用户可见 Tool 的动态分类聚合清单（含自定义分类，不含他人私有分类）。"""
    return service.list_categories(viewer_user_id=viewer_user_id)


@router.post("/tools", status_code=201)
def create_tool(
    body: ToolCreateBody,
    owner_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """注册新 HTTP API Tool 并返回脱敏详情。"""
    return service.create_tool(
        owner_user_id=owner_user_id,
        payload=body.model_dump(),
    )


@router.get("/tools/{tool_id}")
def get_tool(
    tool_id: str,
    viewer_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """获取单个 Tool 详情（强制脱敏，含当前用户 `can_invoke` 标记）。"""
    return service.get_tool(tool_id=tool_id, viewer_user_id=viewer_user_id)


@router.patch("/tools/{tool_id}")
def patch_tool(
    tool_id: str,
    body: ToolPatchBody,
    owner_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """仅作者修改定义、启停状态或增量更新鉴权 KV（未传键保留原值）。"""
    # 仅导出显式传入的字段集合，确保未传字段不会覆盖已有明文凭据或原始定义
    patch_payload = body.model_dump(include=body.model_fields_set)
    return service.update_tool(
        tool_id=tool_id,
        owner_user_id=owner_user_id,
        patch=patch_payload,
    )


@router.delete("/tools/{tool_id}")
def delete_tool(
    tool_id: str,
    owner_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """仅作者删除 Tool（事务内先显式删除个人与群组授权表再删主表）。"""
    return service.delete_tool(tool_id=tool_id, owner_user_id=owner_user_id)


@router.get("/tools/{tool_id}/runtime-spec")
def get_tool_runtime_spec(
    tool_id: str,
    viewer_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """仅供 Worker 调用的受控端点：校验调用权与 active 状态后返回完整运行时定义（含明文鉴权 KV）。"""
    return service.get_runtime_spec(tool_id=tool_id, viewer_user_id=viewer_user_id)


@router.get("/tools/{tool_id}/grants")
def list_tool_user_grants(
    tool_id: str,
    owner_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """仅作者查看受保护 Tool 的个人直授用户明细列表。"""
    return service.list_user_grants(tool_id=tool_id, owner_user_id=owner_user_id)


@router.put("/tools/{tool_id}/grants/{grantee_user_id}")
def grant_tool_to_user(
    tool_id: str,
    grantee_user_id: str,
    owner_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """仅作者对受保护 Tool 幂等授予个人调用权。"""
    return service.grant_user(
        tool_id=tool_id,
        owner_user_id=owner_user_id,
        grantee_user_id=grantee_user_id,
    )


@router.delete("/tools/{tool_id}/grants/{grantee_user_id}")
def revoke_tool_from_user(
    tool_id: str,
    grantee_user_id: str,
    owner_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """仅作者幂等撤销个人调用权。"""
    return service.revoke_user(
        tool_id=tool_id,
        owner_user_id=owner_user_id,
        grantee_user_id=grantee_user_id,
    )


@router.get("/groups/{group_id}/tool-grants")
def list_group_tool_grants(
    group_id: str,
    status: str | None = Query(default=None),
    viewer_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """群成员查看群组已授权 Tool 列表（群主可按状态筛选待审批申请）。"""
    return service.list_group_grants(
        group_id=group_id,
        viewer_user_id=viewer_user_id,
        status=status,
    )


@router.post("/groups/{group_id}/tool-grants", status_code=201)
def grant_tool_to_group(
    group_id: str,
    body: GrantToolToGroupBody,
    actor_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """Tool 作者向群组发起或直接生效 Tool 共享授权。"""
    return service.grant_group(
        group_id=group_id,
        tool_id=body.tool_id,
        actor_user_id=actor_user_id,
    )


@router.post("/groups/{group_id}/tool-grants/{tool_id}/decision")
def decide_group_tool_grant(
    group_id: str,
    tool_id: str,
    body: ToolGroupGrantDecisionBody,
    owner_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """仅群主审批群组 Tool 授权申请。"""
    return service.decide_group_grant(
        group_id=group_id,
        tool_id=tool_id,
        owner_user_id=owner_user_id,
        status=body.status,
    )


@router.delete("/groups/{group_id}/tool-grants/{tool_id}")
def revoke_tool_from_group(
    group_id: str,
    tool_id: str,
    actor_user_id: str = Depends(require_hub_user),
    service: ToolService = Depends(_service),
):
    """群主或 Tool 作者撤销群组 Tool 授权。"""
    return service.revoke_group_grant(
        group_id=group_id,
        tool_id=tool_id,
        actor_user_id=actor_user_id,
    )
