"""
模块定位：Skill Hub application/ports —— 持久化仓储端口协议。
核心职责：定义技能、版本、互动、下载流水、个人授权与群组协作的完整仓储接口契约。
设计边界：屏蔽 PostgreSQL 与 SQLite 的事务锁和方言差异，所有方法返回值均使用纯 Python 结构。
协作关系：由 `adapters/persistence/repository.py` 实现，被 `skill_service.py` 与 `group_service.py` 编排调用。
"""

from __future__ import annotations

from typing import Any, Callable, Protocol

from capability_hub.core.tool_rules import ValidatedToolSpec


class SkillHubRepositoryPort(Protocol):
    """
    功能：Skill Hub 事实账本持久化仓储契约。
    作用：保证业务服务层只依赖确定接口与字段命名，从而可无缝切换内存替身、SQLite 与生产 PostgreSQL。
    """

    def ping(self) -> bool:
        """探活数据库连接。"""

    def close(self) -> None:
        """释放连接池资源。"""

    # ---- 技能与版本 ----

    def get_skill_by_owner_name(self, owner_user_id: str, name: str) -> dict[str, Any] | None:
        """按作者与技能 slug 查询已有技能主记录。"""

    def get_skill_version_by_owner_name(
        self, owner_user_id: str, name: str, version: str
    ) -> dict[str, Any] | None:
        """按作者、技能名与语义版本号查询具体版本及关联技能记录。"""

    def upsert_skill_publish(
        self,
        *,
        owner_user_id: str,
        name: str,
        version: str,
        display_name: str,
        short_desc: str,
        category_id: str,
        category_name: str,
        tags: list[str],
        visibility: str,
        description: str,
        changelog: str,
        skill_markdown: str,
        readme_markdown: str,
        object_key: str,
        sha256: str,
        size_bytes: int,
        has_icon: bool,
        icon_object_key: str | None,
        file_count: int,
        force: bool,
        now_iso: str,
        now_ms: int,
    ) -> dict[str, Any]:
        """在事务内发布技能或追加/覆盖版本，并重新收敛最新版本号。"""

    def list_skills(
        self,
        *,
        viewer_user_id: str,
        scope: str,
        group_id: str | None,
        category_id: str | None,
        visibility: str | None,
        search_keyword: str | None,
        tags: list[str],
        tags_match: str,
        order_by: str,
        desc: bool,
        page: int,
        page_size: int,
    ) -> dict[str, Any]:
        """按当前用户视角过滤可见范围，支持分类、标签、关键字、排序与分页。"""

    def list_categories_with_counts(self, *, viewer_user_id: str) -> list[dict[str, Any]]:
        """统计当前用户可见技能在各受控分类下的数量。"""

    def list_tags(self, *, viewer_user_id: str, keyword: str | None, limit: int) -> list[dict[str, Any]]:
        """聚合当前用户可见技能下的标签使用频次。"""

    def get_skill_detail(self, *, skill_id: str, viewer_user_id: str) -> dict[str, Any] | None:
        """查询技能详情、版本列表与当前用户的权限和互动状态。"""

    def update_skill_metadata(
        self,
        *,
        skill_id: str,
        owner_user_id: str,
        updates: dict[str, Any],
        now_iso: str,
    ) -> dict[str, Any]:
        """仅作者可更新展示名、摘要、分类、标签与可见性。"""

    def set_version_availability(
        self,
        *,
        skill_id: str,
        version: str,
        owner_user_id: str,
        is_available: bool,
        now_iso: str,
    ) -> dict[str, Any]:
        """仅作者可上下线指定版本并同步重算 `public_latest_version`。"""

    def delete_skill_or_version(
        self,
        *,
        skill_id: str,
        version: str,
        owner_user_id: str,
        now_iso: str,
    ) -> dict[str, Any]:
        """删除指定版本或在 `version == 'all'` 时清理整个技能及其关联从表记录。"""

    def get_version_for_access(
        self, *, skill_id: str, version: str, viewer_user_id: str
    ) -> dict[str, Any] | None:
        """读取指定版本及其权限判定所需的直授/群组授权上下文。"""

    def record_download_and_recompute_hot(
        self, *, skill_id: str, version: str, user_id: str, now_iso: str, cutoff_iso: str
    ) -> None:
        """记录下载流水、递增下载数并按近期窗口即时刷新热度分。"""

    def record_view_and_recompute_hot(
        self, *, skill_id: str, viewer_user_id: str, cutoff_iso: str
    ) -> dict[str, Any] | None:
        """对可见技能累加浏览数并刷新热度分；不可见则返回 None。"""

    def toggle_interaction(
        self, *, skill_id: str, user_id: str, action_type: str, now_iso: str, cutoff_iso: str
    ) -> dict[str, Any]:
        """切换点赞或收藏状态并事务重算汇总计数与热度分。"""

    # ---- 个人直授 ----

    def list_user_grants(self, *, skill_id: str, owner_user_id: str) -> list[str]:
        """查询技能的个人直授账号名单。"""

    def put_user_grant(
        self, *, skill_id: str, owner_user_id: str, grantee_user_id: str, now_iso: str
    ) -> dict[str, Any]:
        """幂等授予单个账号对技能的下载权限。"""

    def delete_user_grant(
        self, *, skill_id: str, owner_user_id: str, grantee_user_id: str
    ) -> dict[str, Any]:
        """幂等撤销单个账号对技能的下载权限。"""

    # ---- 群组协作 ----

    def create_group(
        self, *, owner_user_id: str, name: str, description: str, visibility: str, now_iso: str
    ) -> dict[str, Any]:
        """创建群组并将创建人自动设为 `owner` 成员。"""

    def list_my_groups(self, *, user_id: str, keyword: str | None) -> list[dict[str, Any]]:
        """查询我创建的或已加入的群组列表。"""

    def discover_groups(self, *, user_id: str, keyword: str | None) -> list[dict[str, Any]]:
        """发现所有 `listed` 群组及当前用户的成员/申请状态。"""

    def list_grantable_skills(
        self, *, owner_user_id: str, group_id: str, keyword: str | None
    ) -> list[dict[str, Any]]:
        """查询作者名下可授权给指定群组的技能及其当前授权状态。"""

    def get_group(self, *, group_id: str, viewer_user_id: str) -> dict[str, Any] | None:
        """按群可见性与成员身份查询群详情。"""

    def update_group(
        self, *, group_id: str, owner_user_id: str, updates: dict[str, Any], now_iso: str
    ) -> dict[str, Any]:
        """群主更新群名称、简介或可见性。"""

    def delete_group(self, *, group_id: str, owner_user_id: str) -> dict[str, Any]:
        """群主解散群组并显式清理成员、入群申请和群组授权记录。"""

    def list_group_members(self, *, group_id: str, viewer_user_id: str) -> list[dict[str, Any]]:
        """群成员查看群成员清单。"""

    def upsert_group_member(
        self,
        *,
        group_id: str,
        actor_user_id: str,
        target_user_id: str,
        role: str,
        now_iso: str,
    ) -> dict[str, Any]:
        """群主添加或调整成员角色，同时收敛其待审入群申请。"""

    def remove_group_member(
        self, *, group_id: str, actor_user_id: str, target_user_id: str
    ) -> dict[str, Any]:
        """群主移出成员或成员主动退群，保护最后一名群主不被误删。"""

    def create_join_request(
        self, *, group_id: str, user_id: str, message: str, now_iso: str
    ) -> dict[str, Any]:
        """非成员提交加入公开群组的申请。"""

    def list_join_requests(
        self, *, group_id: str, owner_user_id: str, status: str | None
    ) -> list[dict[str, Any]]:
        """群主查看入群申请列表。"""

    def decide_join_request(
        self,
        *,
        group_id: str,
        request_id: str,
        owner_user_id: str,
        status: str,
        now_iso: str,
    ) -> dict[str, Any]:
        """群主审批入群申请；通过时自动写入群成员并刷新成员计数。"""

    def list_group_grants(
        self, *, group_id: str, viewer_user_id: str, status: str | None
    ) -> list[dict[str, Any]]:
        """群成员查看群内已通过的授权技能，群主可查看待审批请求。"""

    def grant_skill_to_group(
        self, *, group_id: str, skill_id: str, actor_user_id: str, now_iso: str
    ) -> dict[str, Any]:
        """作者将名下技能授权给群组；若作者同时为群主则直接 `approved`，否则为 `pending`。"""

    def decide_group_grant(
        self,
        *,
        group_id: str,
        skill_id: str,
        owner_user_id: str,
        status: str,
        now_iso: str,
    ) -> dict[str, Any]:
        """群主审批群组技能授权请求并重算群技能数量。"""

    def revoke_skill_from_group(
        self, *, group_id: str, skill_id: str, actor_user_id: str
    ) -> dict[str, Any]:
        """群主或技能作者撤销群组对指定技能的授权并重算计数。"""

    # ---- HTTP API Tool 注册与授权（v2） ----

    def create_tool(
        self,
        *,
        owner_user_id: str,
        spec: ValidatedToolSpec,
        now_iso: str,
    ) -> dict[str, Any]:
        """注册新 HTTP API Tool 并返回脱敏详情。"""

    def list_tools(
        self,
        *,
        viewer_user_id: str,
        scope: str,
        category_id: str | None,
        tag: str | None,
        visibility: str | None,
        status: str | None,
        side_effect: str | None,
        group_id: str | None,
        search_keyword: str | None,
        page: int,
        page_size: int,
    ) -> dict[str, Any]:
        """按范围、分类、标签、可见性、状态、读写属性与关键字分页检索当前用户可见 Tool（强制脱敏）。"""

    def list_tool_categories_with_counts(self, *, viewer_user_id: str) -> list[dict[str, Any]]:
        """返回当前用户可见 Tool 的动态分类聚合列表与计数。"""

    def get_tool(self, *, tool_id: str, viewer_user_id: str) -> dict[str, Any] | None:
        """查询单个 Tool 脱敏详情；私有且非作者返回 None。"""

    def update_tool(
        self,
        *,
        tool_id: str,
        actor_user_id: str,
        merge_and_validate: Callable[[dict[str, Any]], ValidatedToolSpec],
        now_iso: str,
    ) -> dict[str, Any]:
        """事务内锁定作者 Tool 记录、合并局部变更并落盘，返回脱敏详情。"""

    def delete_tool(self, *, tool_id: str, actor_user_id: str) -> dict[str, Any]:
        """事务内先显式删除 `tool_user_grants` 与 `tool_group_grants`，再删除 `tool_assets`。"""

    def get_tool_for_runtime(self, *, tool_id: str, viewer_user_id: str) -> dict[str, Any] | None:
        """查询运行时拉取所需的 Tool 完整记录与调用权上下文。"""

    def list_tool_user_grants(self, *, tool_id: str, owner_user_id: str) -> list[dict[str, Any]]:
        """仅作者查询 Tool 的个人直授账号明细列表。"""

    def put_tool_user_grant(
        self,
        *,
        tool_id: str,
        owner_user_id: str,
        grantee_user_id: str,
        now_iso: str,
    ) -> dict[str, Any]:
        """仅作者向受保护 Tool 幂等授予个人调用权。"""

    def delete_tool_user_grant(
        self,
        *,
        tool_id: str,
        owner_user_id: str,
        grantee_user_id: str,
    ) -> dict[str, Any]:
        """仅作者幂等撤销个人调用权。"""

    def list_group_tool_grants(
        self, *, group_id: str, viewer_user_id: str, status: str | None
    ) -> list[dict[str, Any]]:
        """群成员查看群组授权 Tool 列表（群主可按状态筛选待审批项）。"""

    def grant_tool_to_group(
        self,
        *,
        group_id: str,
        tool_id: str,
        actor_user_id: str,
        now_iso: str,
    ) -> dict[str, Any]:
        """Tool 作者向群组发起或直接生效 Tool 共享授权。"""

    def decide_group_tool_grant(
        self,
        *,
        group_id: str,
        tool_id: str,
        owner_user_id: str,
        status: str,
        now_iso: str,
    ) -> dict[str, Any]:
        """群主审批群组 Tool 授权申请。"""

    def revoke_tool_from_group(
        self, *, group_id: str, tool_id: str, actor_user_id: str
    ) -> dict[str, Any]:
        """群主或 Tool 作者撤销群组对指定 Tool 的授权。"""
