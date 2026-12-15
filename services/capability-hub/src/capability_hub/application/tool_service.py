"""
模块定位：Skill Hub application 层 —— HTTP API Tool 注册、启停、脱敏详情、直授与群组授权用例服务。
核心职责：编排 Tool 的创建、条件检索、局部更新（保留未传明文凭据）、显式从表清理删除、
          Worker 运行时定义拉取（含 404/403/410 裁决）以及个人与群组授权审批流。
设计边界：不直接操作 SQLAlchemy 会话或 FastAPI HTTP 请求对象；凭据脱敏与一致性规则委托 `core/tool_rules.py`。
协作关系：通过 `SkillHubRepositoryPort` 完成短事务读写，由 `adapters/inbound/tools.py` 对外暴露路由。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from capability_hub.application.ports import SkillHubRepositoryPort
from capability_hub.core.categories import normalize_category_id
from capability_hub.core.domain import DEFAULT_CATEGORY_ID, SkillDomainError
from capability_hub.core.rules import validate_user_id
from capability_hub.core.tool_rules import (
    VALID_SIDE_EFFECTS,
    VALID_TOOL_STATUSES,
    VALID_TOOL_VISIBILITIES,
    ValidatedToolSpec,
    merge_auth_kv,
    validate_tool_definition,
)

_VALID_TOOL_SCOPES = frozenset({"all", "mine", "group", "usable"})
_VALID_GRANT_STATUSES = frozenset({"pending", "approved", "rejected"})
_NON_NULL_PATCH_FIELDS = frozenset(
    {
        "name",
        "display_name",
        "description",
        "category_id",
        "tags",
        "visibility",
        "status",
        "http_method",
        "url_template",
        "parameters_schema_json",
        "param_bindings_json",
        "static_headers_json",
        "auth_headers_json",
        "auth_query_json",
        "remove_auth_header_keys",
        "remove_auth_query_keys",
        "side_effect",
        "require_confirmation",
        "idempotent",
        "timeout_seconds",
        "max_response_bytes",
    }
)
_COPYABLE_SPEC_FIELDS = (
    "name",
    "display_name",
    "description",
    "visibility",
    "status",
    "http_method",
    "url_template",
    "parameters_schema_json",
    "param_bindings_json",
    "static_headers_json",
    "side_effect",
    "require_confirmation",
    "idempotent",
    "timeout_seconds",
    "max_response_bytes",
)


def _utc_now_iso() -> str:
    """生成统一 UTC ISO 时间戳。"""
    return datetime.now(timezone.utc).isoformat()


class ToolService:
    """
    功能：编排 HTTP API Tool 注册中心的全生命周期用例。
    作用：确保所有注册/更新定义通过统一契约校验、公共接口强制脱敏、凭据局部更新不丢失，
          以及 `runtime-spec` 拉取严格按 404 → 403 → 410 顺序门禁。
    """

    def __init__(self, repository: SkillHubRepositoryPort) -> None:
        self._repo = repository

    def create_tool(self, *, owner_user_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """校验 HTTP API Tool 定义并在数据库中落盘，返回强制脱敏后的详情对象。"""
        spec = validate_tool_definition(payload)
        return self._repo.create_tool(
            owner_user_id=owner_user_id,
            spec=spec,
            now_iso=_utc_now_iso(),
        )

    def list_tools(
        self,
        *,
        viewer_user_id: str,
        scope: str = "all",
        category_id: str | None = None,
        tag: str | None = None,
        visibility: str | None = None,
        status: str | None = None,
        side_effect: str | None = None,
        group_id: str | None = None,
        search_keyword: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        """按范围、分类、标签、可见性、状态、读写属性与关键词分页检索当前用户可见 Tool（强制脱敏）。"""
        if scope not in _VALID_TOOL_SCOPES:
            raise SkillDomainError(422, f"不支持的 Tool 查询范围：{scope}", error_code="INVALID_SCOPE")

        clean_category_id = (
            normalize_category_id(category_id)
            if (category_id and category_id.strip() and category_id.strip().lower() != "all")
            else None
        )
        clean_tag = tag.strip().lower() if (tag and tag.strip()) else None

        clean_visibility = visibility.strip() if (visibility and visibility.strip()) else None
        if clean_visibility is not None and clean_visibility not in VALID_TOOL_VISIBILITIES:
            raise SkillDomainError(422, f"不支持的可见性过滤：{clean_visibility}", error_code="INVALID_VISIBILITY")

        clean_status = status.strip() if status and status.strip() else None
        if clean_status is not None and clean_status not in VALID_TOOL_STATUSES:
            raise SkillDomainError(422, f"不支持的 Tool 状态过滤：{clean_status}", error_code="INVALID_TOOL_STATUS")

        clean_side_effect = side_effect.strip() if side_effect and side_effect.strip() else None
        if clean_side_effect is not None and clean_side_effect not in VALID_SIDE_EFFECTS:
            raise SkillDomainError(
                422,
                f"不支持的读写属性过滤：{clean_side_effect}",
                error_code="INVALID_SIDE_EFFECT",
            )

        clean_group_id = group_id.strip() if group_id and group_id.strip() else None
        if scope == "group" and clean_group_id is None:
            raise SkillDomainError(422, "按群组浏览 Tool 时必须提供 group_id", error_code="GROUP_ID_REQUIRED")

        safe_page = max(1, page)
        safe_page_size = min(100, max(1, page_size))
        return self._repo.list_tools(
            viewer_user_id=viewer_user_id,
            scope=scope,
            category_id=clean_category_id,
            tag=clean_tag,
            visibility=clean_visibility,
            status=clean_status,
            side_effect=clean_side_effect,
            group_id=clean_group_id,
            search_keyword=search_keyword.strip() if search_keyword and search_keyword.strip() else None,
            page=safe_page,
            page_size=safe_page_size,
        )

    def list_categories(self, *, viewer_user_id: str) -> list[dict[str, Any]]:
        """返回当前用户可见 Tool 的动态分类聚合目录（严格隔离他人私有工具分类）。"""
        return self._repo.list_tool_categories_with_counts(viewer_user_id=viewer_user_id)

    def get_tool(self, *, tool_id: str, viewer_user_id: str) -> dict[str, Any]:
        """获取单个 Tool 脱敏详情；不存在或他人私有工具返回 404。"""
        detail = self._repo.get_tool(tool_id=tool_id, viewer_user_id=viewer_user_id)
        if detail is None:
            raise SkillDomainError(404, "Tool 不存在", error_code="TOOL_NOT_FOUND")
        return detail

    def update_tool(
        self, *, tool_id: str, owner_user_id: str, patch: dict[str, Any]
    ) -> dict[str, Any]:
        """
        功能：局部更新 Tool 定义、启停状态或增量修改/删除鉴权键值对。
        作用：未传入的 `auth_headers_json` / `auth_query_json` 严格保留原值；仅对值为 `null` 或列入
              `remove_auth_*_keys` 的键执行清除，值为空字符串则立即返回 422。
        """
        if not patch:
            raise SkillDomainError(422, "未提供任何需要更新的字段", error_code="EMPTY_PATCH")

        for key in _NON_NULL_PATCH_FIELDS:
            if key in patch and patch[key] is None:
                raise SkillDomainError(422, f"字段 {key} 不能为 null", error_code="INVALID_NULL_FIELD")

        def _merge_and_validate(existing: dict[str, Any]) -> ValidatedToolSpec:
            merged: dict[str, Any] = {field: existing[field] for field in _COPYABLE_SPEC_FIELDS}
            for field in _COPYABLE_SPEC_FIELDS:
                if field in patch:
                    merged[field] = patch[field]

            # 分类与标签在持久化表中对应 category_id / tags_json，PATCH 时按显式传入覆写、未传保留原值
            merged["category_id"] = (
                patch["category_id"]
                if "category_id" in patch
                else (existing.get("category_id") or DEFAULT_CATEGORY_ID)
            )
            merged["tags"] = (
                patch["tags"]
                if "tags" in patch
                else list(existing.get("tags_json") or [])
            )

            # 关键安全边界：仅当客户端显式传入变更字典或删除键列表时才重算对应鉴权 KV，否则原样保留库中凭据
            if "auth_headers_json" in patch or "remove_auth_header_keys" in patch:
                merged["auth_headers_json"] = merge_auth_kv(
                    existing.get("auth_headers_json"),
                    patch.get("auth_headers_json"),
                    patch.get("remove_auth_header_keys"),
                    field_label="auth_headers_json",
                    case_insensitive_keys=True,
                    forbid_crlf=True,
                )
            else:
                merged["auth_headers_json"] = dict(existing.get("auth_headers_json") or {})

            if "auth_query_json" in patch or "remove_auth_query_keys" in patch:
                merged["auth_query_json"] = merge_auth_kv(
                    existing.get("auth_query_json"),
                    patch.get("auth_query_json"),
                    patch.get("remove_auth_query_keys"),
                    field_label="auth_query_json",
                    case_insensitive_keys=False,
                    forbid_crlf=False,
                )
            else:
                merged["auth_query_json"] = dict(existing.get("auth_query_json") or {})

            return validate_tool_definition(merged)

        return self._repo.update_tool(
            tool_id=tool_id,
            actor_user_id=owner_user_id,
            merge_and_validate=_merge_and_validate,
            now_iso=_utc_now_iso(),
        )

    def delete_tool(self, *, tool_id: str, owner_user_id: str) -> dict[str, Any]:
        """仅作者可删除 Tool，短事务内先显式清除关联授权表再删除主表。"""
        return self._repo.delete_tool(tool_id=tool_id, actor_user_id=owner_user_id)

    def get_runtime_spec(self, *, tool_id: str, viewer_user_id: str) -> dict[str, Any]:
        """
        功能：面向 Worker 的受控运行时定义拉取。
        作用：严格按 404（不存在/他人私有）→ 403（无调用权）→ 410（已停用）顺序校验后，
              返回含完整 `auth_headers_json` 与 `auth_query_json` 的运行时定义。
        """
        record = self._repo.get_tool_for_runtime(tool_id=tool_id, viewer_user_id=viewer_user_id)
        if record is None:
            raise SkillDomainError(404, "Tool 不存在", error_code="TOOL_NOT_FOUND")
        if not record["has_access"]:
            raise SkillDomainError(
                403,
                "当前账号尚未获得该 Tool 的调用授权",
                error_code="TOOL_ACCESS_DENIED",
            )
        if record["status"] != "active":
            raise SkillDomainError(410, "该 Tool 当前已停用", error_code="TOOL_DISABLED")
        return record["spec"]

    def list_user_grants(self, *, tool_id: str, owner_user_id: str) -> dict[str, Any]:
        """仅作者查询个人直授用户清单。"""
        items = self._repo.list_tool_user_grants(tool_id=tool_id, owner_user_id=owner_user_id)
        return {"items": items}

    def grant_user(
        self, *, tool_id: str, owner_user_id: str, grantee_user_id: str
    ) -> dict[str, Any]:
        """仅作者对 `visibility == "protected"` 的 Tool 幂等授予个人调用权。"""
        safe_grantee = validate_user_id(grantee_user_id, field_name="被授权账号")
        if safe_grantee == owner_user_id:
            raise SkillDomainError(422, "作者默认拥有全部权限，无需向自己授权", error_code="SELF_GRANT_INVALID")
        return self._repo.put_tool_user_grant(
            tool_id=tool_id,
            owner_user_id=owner_user_id,
            grantee_user_id=safe_grantee,
            now_iso=_utc_now_iso(),
        )

    def revoke_user(
        self, *, tool_id: str, owner_user_id: str, grantee_user_id: str
    ) -> dict[str, Any]:
        """仅作者幂等撤销个人调用权。"""
        safe_grantee = validate_user_id(grantee_user_id, field_name="被撤销账号")
        if safe_grantee == owner_user_id:
            raise SkillDomainError(422, "不能撤销作者自身权限", error_code="SELF_REVOKE_INVALID")
        return self._repo.delete_tool_user_grant(
            tool_id=tool_id,
            owner_user_id=owner_user_id,
            grantee_user_id=safe_grantee,
        )

    def list_group_grants(
        self, *, group_id: str, viewer_user_id: str, status: str | None = None
    ) -> list[dict[str, Any]]:
        """群成员查看群组已批准的 Tool 列表（群主可按状态筛选待审批项）。"""
        clean_status = status.strip() if status and status.strip() else None
        if clean_status is not None and clean_status not in _VALID_GRANT_STATUSES:
            raise SkillDomainError(422, "授权状态仅支持 pending / approved / rejected", error_code="INVALID_GRANT_STATUS")
        return self._repo.list_group_tool_grants(
            group_id=group_id,
            viewer_user_id=viewer_user_id,
            status=clean_status,
        )

    def grant_group(
        self, *, group_id: str, tool_id: str, actor_user_id: str
    ) -> dict[str, Any]:
        """Tool 作者将非私有 Tool 授权给群组（群主直通 approved，非群主进 pending）。"""
        clean_tool_id = (tool_id or "").strip()
        if not clean_tool_id:
            raise SkillDomainError(422, "tool_id 不能为空", error_code="INVALID_TOOL_ID")
        return self._repo.grant_tool_to_group(
            group_id=group_id,
            tool_id=clean_tool_id,
            actor_user_id=actor_user_id,
            now_iso=_utc_now_iso(),
        )

    def decide_group_grant(
        self, *, group_id: str, tool_id: str, owner_user_id: str, status: str
    ) -> dict[str, Any]:
        """群主审批群组 Tool 授权申请。"""
        if status not in {"approved", "rejected"}:
            raise SkillDomainError(422, "审批动作仅支持 approved 或 rejected", error_code="INVALID_DECISION_STATUS")
        return self._repo.decide_group_tool_grant(
            group_id=group_id,
            tool_id=tool_id,
            owner_user_id=owner_user_id,
            status=status,
            now_iso=_utc_now_iso(),
        )

    def revoke_group_grant(
        self, *, group_id: str, tool_id: str, actor_user_id: str
    ) -> dict[str, Any]:
        """群主或 Tool 作者撤销群组 Tool 授权。"""
        return self._repo.revoke_tool_from_group(
            group_id=group_id,
            tool_id=tool_id,
            actor_user_id=actor_user_id,
        )
