"""
模块定位：Skill Hub application 层 —— 群组协作、成员审批与群组技能授权用例服务。
核心职责：迁移上游 `openJiuwen-ai/skillhub` 的团队协作共享模型，支持创建群组、发现公开群组、
          入群申请与审批、群成员角色管理以及受保护/私有技能面向群组的授权共享。
设计边界：直接复用可信网关传入的 `user_id`；不涉及外部企业组织架构同步。
协作关系：通过 `SkillHubRepositoryPort` 完成短事务落库与群计数重算，由 `adapters/inbound/groups.py` 暴露接口。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from capability_hub.application.ports import SkillHubRepositoryPort
from capability_hub.core.domain import SkillDomainError
from capability_hub.core.rules import validate_user_id


def _utc_now_iso() -> str:
    """生成 UTC ISO 时间戳。"""
    return datetime.now(timezone.utc).isoformat()


class GroupService:
    """
    功能：编排团队群组与群组技能授权的全部业务动作。
    作用：配合 `protected` 技能可见性，实现跨账号、可审批的团队技能共享能力。
    """

    def __init__(self, repository: SkillHubRepositoryPort) -> None:
        self._repo = repository

    def create_group(
        self,
        *,
        owner_user_id: str,
        name: str,
        description: str = "",
        visibility: str = "listed",
    ) -> dict[str, Any]:
        """创建群组并把创建者作为首任群主写入成员表。"""
        cleaned_name = (name or "").strip()
        if not 1 <= len(cleaned_name) <= 128:
            raise SkillDomainError(422, "群组名称须为 1 至 128 个字符")
        if visibility not in {"listed", "private"}:
            raise SkillDomainError(422, "群组可见性仅支持 listed 或 private")
        cleaned_desc = (description or "").strip()[:1000]
        return self._repo.create_group(
            owner_user_id=owner_user_id,
            name=cleaned_name,
            description=cleaned_desc,
            visibility=visibility,
            now_iso=_utc_now_iso(),
        )

    def list_my_groups(self, *, user_id: str, keyword: str | None = None) -> list[dict[str, Any]]:
        """查询当前用户加入或创建的全部群组。"""
        return self._repo.list_my_groups(
            user_id=user_id, keyword=keyword.strip() if keyword else None
        )

    def discover_groups(self, *, user_id: str, keyword: str | None = None) -> list[dict[str, Any]]:
        """浏览平台内可发现的公开群组（visibility=listed）及本人申请状态。"""
        return self._repo.discover_groups(
            user_id=user_id, keyword=keyword.strip() if keyword else None
        )

    def list_grantable_skills(
        self, *, owner_user_id: str, group_id: str, keyword: str | None = None
    ) -> list[dict[str, Any]]:
        """查询本人名下尚未授权或已授权给目标群组的技能清单。"""
        return self._repo.list_grantable_skills(
            owner_user_id=owner_user_id,
            group_id=group_id,
            keyword=keyword.strip() if keyword else None,
        )

    def get_group(self, *, group_id: str, viewer_user_id: str) -> dict[str, Any]:
        """读取群组详情；私有群组对非成员返回 404。"""
        group = self._repo.get_group(group_id=group_id, viewer_user_id=viewer_user_id)
        if group is None:
            raise SkillDomainError(404, "群组不存在")
        return group

    def update_group(
        self,
        *,
        group_id: str,
        owner_user_id: str,
        name: str | None = None,
        description: str | None = None,
        visibility: str | None = None,
    ) -> dict[str, Any]:
        """群主修改群名称、说明或可见性。"""
        updates: dict[str, Any] = {}
        if name is not None:
            cleaned_name = name.strip()
            if not 1 <= len(cleaned_name) <= 128:
                raise SkillDomainError(422, "群组名称须为 1 至 128 个字符")
            updates["name"] = cleaned_name
        if description is not None:
            updates["description"] = description.strip()[:1000]
        if visibility is not None:
            if visibility not in {"listed", "private"}:
                raise SkillDomainError(422, "群组可见性仅支持 listed 或 private")
            updates["visibility"] = visibility
        if not updates:
            raise SkillDomainError(422, "未提供任何群组修改字段")
        return self._repo.update_group(
            group_id=group_id,
            owner_user_id=owner_user_id,
            updates=updates,
            now_iso=_utc_now_iso(),
        )

    def delete_group(self, *, group_id: str, owner_user_id: str) -> dict[str, Any]:
        """群主解散群组并清除相关成员和技能授权记录。"""
        return self._repo.delete_group(group_id=group_id, owner_user_id=owner_user_id)

    def list_members(self, *, group_id: str, viewer_user_id: str) -> list[dict[str, Any]]:
        """群成员查看成员清单。"""
        return self._repo.list_group_members(group_id=group_id, viewer_user_id=viewer_user_id)

    def upsert_member(
        self,
        *,
        group_id: str,
        actor_user_id: str,
        target_user_id: str,
        role: str = "member",
    ) -> dict[str, Any]:
        """群主直接邀请或变更成员角色。"""
        safe_target = validate_user_id(target_user_id, field_name="目标成员账号")
        if role not in {"owner", "member"}:
            raise SkillDomainError(422, "成员角色仅支持 owner 或 member")
        return self._repo.upsert_group_member(
            group_id=group_id,
            actor_user_id=actor_user_id,
            target_user_id=safe_target,
            role=role,
            now_iso=_utc_now_iso(),
        )

    def remove_member(
        self, *, group_id: str, actor_user_id: str, target_user_id: str
    ) -> dict[str, Any]:
        """群主移除指定成员或成员主动退群。"""
        safe_target = validate_user_id(target_user_id, field_name="目标成员账号")
        return self._repo.remove_group_member(
            group_id=group_id,
            actor_user_id=actor_user_id,
            target_user_id=safe_target,
        )

    def create_join_request(
        self, *, group_id: str, user_id: str, message: str = ""
    ) -> dict[str, Any]:
        """申请加入公开群组。"""
        return self._repo.create_join_request(
            group_id=group_id,
            user_id=user_id,
            message=(message or "").strip()[:500],
            now_iso=_utc_now_iso(),
        )

    def list_join_requests(
        self, *, group_id: str, owner_user_id: str, status: str | None = None
    ) -> list[dict[str, Any]]:
        """群主查看入群申请队列。"""
        if status is not None and status not in {"pending", "approved", "rejected"}:
            raise SkillDomainError(422, "申请状态仅支持 pending / approved / rejected")
        return self._repo.list_join_requests(
            group_id=group_id, owner_user_id=owner_user_id, status=status
        )

    def decide_join_request(
        self, *, group_id: str, request_id: str, owner_user_id: str, status: str
    ) -> dict[str, Any]:
        """群主通过或拒绝入群申请。"""
        if status not in {"approved", "rejected"}:
            raise SkillDomainError(422, "审批动作仅支持 approved 或 rejected")
        return self._repo.decide_join_request(
            group_id=group_id,
            request_id=request_id,
            owner_user_id=owner_user_id,
            status=status,
            now_iso=_utc_now_iso(),
        )

    def list_group_grants(
        self, *, group_id: str, viewer_user_id: str, status: str | None = None
    ) -> list[dict[str, Any]]:
        """查询群组已授权技能清单（群主可按状态查待审批项）。"""
        if status is not None and status not in {"pending", "approved", "rejected"}:
            raise SkillDomainError(422, "授权状态仅支持 pending / approved / rejected")
        return self._repo.list_group_grants(
            group_id=group_id, viewer_user_id=viewer_user_id, status=status
        )

    def grant_skill_to_group(
        self, *, group_id: str, skill_id: str, actor_user_id: str
    ) -> dict[str, Any]:
        """技能作者向群组发起或直接生效共享授权。"""
        return self._repo.grant_skill_to_group(
            group_id=group_id,
            skill_id=skill_id,
            actor_user_id=actor_user_id,
            now_iso=_utc_now_iso(),
        )

    def decide_group_grant(
        self, *, group_id: str, skill_id: str, owner_user_id: str, status: str
    ) -> dict[str, Any]:
        """群主审批群组技能共享申请。"""
        if status not in {"approved", "rejected"}:
            raise SkillDomainError(422, "审批动作仅支持 approved 或 rejected")
        return self._repo.decide_group_grant(
            group_id=group_id,
            skill_id=skill_id,
            owner_user_id=owner_user_id,
            status=status,
            now_iso=_utc_now_iso(),
        )

    def revoke_skill_from_group(
        self, *, group_id: str, skill_id: str, actor_user_id: str
    ) -> dict[str, Any]:
        """群主或技能作者撤销群组技能共享。"""
        return self._repo.revoke_skill_from_group(
            group_id=group_id,
            skill_id=skill_id,
            actor_user_id=actor_user_id,
        )
