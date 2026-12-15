"""
模块定位：Skill Hub adapters/inbound —— 群组协作与群组技能共享路由。
核心职责：暴露群组创建、发现、成员管理、入群审批与群组技能授权端点。
设计边界：严格从可信 `X-User-Id` 读取操作者账号，不信任客户端 Body 传入的身份声明。
协作关系：依赖 `auth.py` 提取操作者身份，转交 `app.state.group_service` 执行。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from capability_hub.application.group_service import GroupService
from capability_hub.core.domain import DecisionStatus, GroupRole, GroupVisibility

from .auth import require_caller_user

router = APIRouter(prefix="/groups")


class CreateGroupBody(BaseModel):
    """创建群组请求体。"""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=1000)
    visibility: GroupVisibility = "listed"


class UpdateGroupBody(BaseModel):
    """更新群组信息请求体。"""

    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=1000)
    visibility: GroupVisibility | None = None


class UpsertMemberBody(BaseModel):
    """添加或更新群成员角色请求体。"""

    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(min_length=1, max_length=64)
    role: GroupRole = "member"


class JoinRequestBody(BaseModel):
    """申请加入群组请求体。"""

    model_config = ConfigDict(extra="forbid")
    message: str = Field(default="", max_length=500)


class DecisionBody(BaseModel):
    """审批通过/驳回请求体。"""

    model_config = ConfigDict(extra="forbid")
    status: DecisionStatus


class GrantSkillBody(BaseModel):
    """将指定技能共享给群组。"""

    model_config = ConfigDict(extra="forbid")
    skill_id: str = Field(min_length=1, max_length=64)


def _service(request: Request) -> GroupService:
    return request.app.state.group_service


@router.post("", status_code=201)
def create_group(
    body: CreateGroupBody,
    owner_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """创建团队协作群组。"""
    return service.create_group(
        owner_user_id=owner_user_id,
        name=body.name,
        description=body.description,
        visibility=body.visibility,
    )


@router.get("/my")
def list_my_groups(
    keyword: str | None = Query(default=None),
    user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """查询我创建或加入的群组列表。"""
    return service.list_my_groups(user_id=user_id, keyword=keyword)


@router.get("/discover")
def discover_groups(
    keyword: str | None = Query(default=None),
    user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """发现可申请加入的公开群组。"""
    return service.discover_groups(user_id=user_id, keyword=keyword)


@router.get("/grantable-skills")
def list_grantable_skills(
    group_id: str = Query(min_length=1),
    keyword: str | None = Query(default=None),
    owner_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """查询我名下可授权给指定群组的技能清单。"""
    return service.list_grantable_skills(
        owner_user_id=owner_user_id, group_id=group_id, keyword=keyword
    )


@router.get("/{group_id}")
def get_group(
    group_id: str,
    viewer_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """查看群组详情。"""
    return service.get_group(group_id=group_id, viewer_user_id=viewer_user_id)


@router.patch("/{group_id}")
def update_group(
    group_id: str,
    body: UpdateGroupBody,
    owner_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """群主修改群信息或可见性。"""
    return service.update_group(
        group_id=group_id,
        owner_user_id=owner_user_id,
        name=body.name,
        description=body.description,
        visibility=body.visibility,
    )


@router.delete("/{group_id}")
def delete_group(
    group_id: str,
    owner_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """群主解散群组并清理从属记录。"""
    return service.delete_group(group_id=group_id, owner_user_id=owner_user_id)


@router.get("/{group_id}/members")
def list_members(
    group_id: str,
    viewer_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """群成员查看群内成员名单。"""
    return service.list_members(group_id=group_id, viewer_user_id=viewer_user_id)


@router.put("/{group_id}/members")
def upsert_member(
    group_id: str,
    body: UpsertMemberBody,
    actor_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """群主直接邀请成员或调整角色。"""
    return service.upsert_member(
        group_id=group_id,
        actor_user_id=actor_user_id,
        target_user_id=body.user_id,
        role=body.role,
    )


@router.delete("/{group_id}/members/{member_user_id}")
def remove_member(
    group_id: str,
    member_user_id: str,
    actor_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """群主移出成员或成员主动退群。"""
    return service.remove_member(
        group_id=group_id, actor_user_id=actor_user_id, target_user_id=member_user_id
    )


@router.post("/{group_id}/join-requests", status_code=201)
def create_join_request(
    group_id: str,
    body: JoinRequestBody,
    user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """申请加入公开群组。"""
    return service.create_join_request(group_id=group_id, user_id=user_id, message=body.message)


@router.get("/{group_id}/join-requests")
def list_join_requests(
    group_id: str,
    status: str | None = Query(default=None),
    owner_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """群主查看入群申请列表。"""
    return service.list_join_requests(
        group_id=group_id, owner_user_id=owner_user_id, status=status
    )


@router.post("/{group_id}/join-requests/{request_id}/decision")
def decide_join_request(
    group_id: str,
    request_id: str,
    body: DecisionBody,
    owner_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """群主审批入群申请。"""
    return service.decide_join_request(
        group_id=group_id,
        request_id=request_id,
        owner_user_id=owner_user_id,
        status=body.status,
    )


@router.get("/{group_id}/grants")
def list_group_grants(
    group_id: str,
    status: str | None = Query(default=None),
    viewer_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """群成员查看群组已授权技能清单（群主可按状态查待审批项）。"""
    return service.list_group_grants(
        group_id=group_id, viewer_user_id=viewer_user_id, status=status
    )


@router.post("/{group_id}/grants", status_code=201)
def grant_skill_to_group(
    group_id: str,
    body: GrantSkillBody,
    actor_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """作者向群组发起或直接授予技能下载权限。"""
    return service.grant_skill_to_group(
        group_id=group_id, skill_id=body.skill_id, actor_user_id=actor_user_id
    )


@router.post("/{group_id}/grants/{skill_id}/decision")
def decide_group_grant(
    group_id: str,
    skill_id: str,
    body: DecisionBody,
    owner_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """群主审批群组技能共享申请。"""
    return service.decide_group_grant(
        group_id=group_id,
        skill_id=skill_id,
        owner_user_id=owner_user_id,
        status=body.status,
    )


@router.delete("/{group_id}/grants/{skill_id}")
def revoke_skill_from_group(
    group_id: str,
    skill_id: str,
    actor_user_id: str = Depends(require_caller_user),
    service: GroupService = Depends(_service),
):
    """群主或技能作者撤销群组共享授权。"""
    return service.revoke_skill_from_group(
        group_id=group_id, skill_id=skill_id, actor_user_id=actor_user_id
    )
