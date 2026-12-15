"""
模块定位：Skill Hub adapters 层 —— SQLAlchemy 持久化仓储（PostgreSQL / SQLite 双兼容）。
核心职责：实现 `SkillHubRepositoryPort`，维护全部 `skill_*` 与 `tool_*`（v2）职能域表结构、
          版本迁移账本以及短事务读写。
设计边界：
    1. 严格使用 `skill_*` / `tool_*` 职能域表名前缀，与同一 PostgreSQL 库中的 `exec_*` / `chat_*` 表互不冲突；
    2. 全表禁止 `ON DELETE CASCADE`，所有删表/删组/删工具清理全部在事务内显式按从属顺序完成；
    3. 严禁在写事务中触发 MinIO 网络请求或包体解压；`tool_assets` 凭据仅用于受控存储与 `runtime-spec`，公共端强制脱敏。
协作关系：被 `bootstrap/composition.py` 实例化并注入 `SkillService`、`GroupService` 与 `ToolService`。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Engine,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    and_,
    create_engine,
    delete,
    func,
    inspect,
    or_,
    select,
    text,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool

from capability_hub.core.categories import category_label
from capability_hub.core.domain import DEFAULT_CATEGORY_ID, SkillDomainError
from capability_hub.core.rules import compute_hot_score, evaluate_skill_access
from capability_hub.core.tool_rules import ValidatedToolSpec, evaluate_tool_access, mask_auth_kv

SKILL_SCHEMA_VERSION = 3

metadata = MetaData()

skill_schema_migrations = Table(
    "skill_schema_migrations",
    metadata,
    Column("version", Integer, primary_key=True, comment="已应用的 Skill Hub 结构迁移版本号"),
    Column("applied_at", String(64), nullable=False, comment="UTC 迁移完成时间戳"),
    comment="Skill Hub 数据库结构迁移版本账本。",
)

skill_assets = Table(
    "skill_assets",
    metadata,
    Column("skill_id", String(64), primary_key=True, comment="技能唯一标识（UUID hex）"),
    Column("owner_user_id", String(64), nullable=False, comment="技能归属作者 user_id（同一数据库用户隔离主轴）"),
    Column("name", String(64), nullable=False, comment="SKILL.md 声明的规范化 slug 名称"),
    Column("display_name", String(128), nullable=False, comment="展示标题"),
    Column("short_desc", String(1024), nullable=False, comment="列表卡片简短摘要"),
    Column("category_id", String(64), nullable=False, comment="受控分类标识"),
    Column("category_name", String(64), nullable=False, comment="受控分类展示名"),
    Column("tags_json", JSON, nullable=False, comment="规范化标签列表 JSON"),
    Column("visibility", String(16), nullable=False, comment="可见性：public / protected / private"),
    Column("latest_version", String(32), nullable=True, comment="作者可见的最新语义版本号"),
    Column("public_latest_version", String(32), nullable=True, comment="当前最新可用（is_available=true）语义版本号"),
    Column("view_count", Integer, nullable=False, default=0, comment="累计浏览次数"),
    Column("install_count", Integer, nullable=False, default=0, comment="累计成功下载安装次数"),
    Column("like_count", Integer, nullable=False, default=0, comment="累计点赞次数"),
    Column("star_count", Integer, nullable=False, default=0, comment="累计收藏次数"),
    Column("hot_score", Float, nullable=False, default=0.0, comment="综合热度对数评分，用于热门排序"),
    Column("is_official", Boolean, nullable=False, default=False, comment="是否官方认证技能标记"),
    Column("created_at", String(64), nullable=False, comment="UTC 创建时间"),
    Column("updated_at", String(64), nullable=False, comment="UTC 最近更新时间"),
    Column("updated_ms", BigInteger, nullable=False, comment="最近更新毫秒时间戳"),
    UniqueConstraint("owner_user_id", "name", name="uk_skill_assets_owner_name"),
    Index("idx_skill_assets_visibility_hot", "visibility", "hot_score"),
    Index("idx_skill_assets_category", "category_id"),
    Index("idx_skill_assets_owner", "owner_user_id"),
    comment="Skill 技能主目录表：按 (owner_user_id, name) 唯一标识，汇总权限与热度统计。",
)

skill_asset_versions = Table(
    "skill_asset_versions",
    metadata,
    Column("version_id", String(64), primary_key=True, comment="版本唯一标识"),
    Column("skill_id", String(64), ForeignKey("skill_assets.skill_id"), nullable=False, comment="所属技能 ID（禁止级联删除）"),
    Column("version", String(32), nullable=False, comment="不可变语义化版本号 x.y.z"),
    Column("description", String(1024), nullable=False, comment="该版本 SKILL.md 声明描述"),
    Column("changelog", Text, nullable=False, comment="版本更新说明"),
    Column("skill_markdown", Text, nullable=False, comment="该版本 SKILL.md 原文，供详情页直接渲染"),
    Column("readme_markdown", Text, nullable=False, comment="该版本 README.md 原文（若有）"),
    Column("object_key", String(256), nullable=False, comment="MinIO 不可变包体相对键（如 packages/<sha256>.zip）"),
    Column("sha256", String(64), nullable=False, comment="ZIP 包体 SHA-256 完整性摘要"),
    Column("size_bytes", Integer, nullable=False, comment="ZIP 包体精确字节长度"),
    Column("has_icon", Boolean, nullable=False, default=False, comment="是否包含已校验的 PNG 图标"),
    Column("icon_object_key", String(256), nullable=True, comment="图标 MinIO 相对键"),
    Column("file_count", Integer, nullable=False, default=1, comment="ZIP 包内文件总数"),
    Column("is_available", Boolean, nullable=False, default=True, comment="版本是否在线允许下载；下线仅阻断下载不删包"),
    Column("created_at", String(64), nullable=False, comment="UTC 发布时间"),
    UniqueConstraint("skill_id", "version", name="uk_skill_asset_versions_skill_ver"),
    Index("idx_skill_asset_versions_skill", "skill_id"),
    comment="Skill 不可变版本账本：绑定内容摘要、包大小、在线状态与文档快照。",
)

skill_interactions = Table(
    "skill_interactions",
    metadata,
    Column("skill_id", String(64), ForeignKey("skill_assets.skill_id"), primary_key=True, comment="目标技能 ID"),
    Column("user_id", String(64), primary_key=True, comment="互动用户账号"),
    Column("is_liked", Boolean, nullable=False, default=False, comment="是否已点赞"),
    Column("is_starred", Boolean, nullable=False, default=False, comment="是否已收藏"),
    Column("updated_at", String(64), nullable=False, comment="最近互动时间"),
    Index("idx_skill_interactions_user", "user_id"),
    comment="用户对技能的点赞与收藏状态表，保证同一用户幂等切换且计数精确可重算。",
)

skill_fetch_records = Table(
    "skill_fetch_records",
    metadata,
    Column("fetch_id", String(64), primary_key=True, comment="下载流水唯一标识"),
    Column("skill_id", String(64), ForeignKey("skill_assets.skill_id"), nullable=False, comment="被下载技能 ID"),
    Column("version", String(32), nullable=False, comment="被下载具体版本"),
    Column("user_id", String(64), nullable=False, comment="触发下载的已鉴权账号"),
    Column("created_at", String(64), nullable=False, comment="UTC 下载完成时间，供 7 天热度窗口聚合"),
    Index("idx_skill_fetch_skill_time", "skill_id", "created_at"),
    comment="技能校验下载成功流水表：支撑审计核查与 7 天滑动窗口热度计算。",
)

skill_user_grants = Table(
    "skill_user_grants",
    metadata,
    Column("skill_id", String(64), ForeignKey("skill_assets.skill_id"), primary_key=True, comment="受控技能 ID"),
    Column("grantee_user_id", String(64), primary_key=True, comment="获授下载权的个人账号"),
    Column("granted_by_user_id", String(64), nullable=False, comment="执行授权的作者账号"),
    Column("created_at", String(64), nullable=False, comment="授权时间"),
    comment="受保护（protected）技能的个人账号直授白名单。",
)

skill_groups = Table(
    "skill_groups",
    metadata,
    Column("group_id", String(64), primary_key=True, comment="群组唯一标识"),
    Column("name", String(128), nullable=False, comment="群组名称"),
    Column("description", Text, nullable=False, comment="群组用途说明"),
    Column("owner_user_id", String(64), nullable=False, comment="群组创建者账号"),
    Column("visibility", String(16), nullable=False, default="listed", comment="群组可见性：listed / private"),
    Column("member_count", Integer, nullable=False, default=1, comment="群成员冗余计数（短事务同步维护）"),
    Column("skill_count", Integer, nullable=False, default=0, comment="已生效群组授权技能数"),
    Column("created_at", String(64), nullable=False, comment="UTC 创建时间"),
    Column("updated_at", String(64), nullable=False, comment="UTC 更新时间"),
    Index("idx_skill_groups_visibility", "visibility"),
    comment="团队协作群组主表：支撑组内共享受保护技能。",
)

skill_group_members = Table(
    "skill_group_members",
    metadata,
    Column("group_id", String(64), ForeignKey("skill_groups.group_id"), primary_key=True, comment="所属群组 ID"),
    Column("user_id", String(64), primary_key=True, comment="成员账号"),
    Column("role", String(16), nullable=False, default="member", comment="成员角色：owner / member"),
    Column("created_at", String(64), nullable=False, comment="入群时间"),
    Column("updated_at", String(64), nullable=False, comment="角色更新时间"),
    Index("idx_skill_group_members_user", "user_id"),
    comment="群组成员表：用于快速判定某用户所属群组集合及群主管理权限。",
)

skill_group_join_requests = Table(
    "skill_group_join_requests",
    metadata,
    Column("request_id", String(64), primary_key=True, comment="入群申请唯一标识"),
    Column("group_id", String(64), ForeignKey("skill_groups.group_id"), nullable=False, comment="目标群组 ID"),
    Column("user_id", String(64), nullable=False, comment="申请人账号"),
    Column("message", Text, nullable=False, comment="申请附言"),
    Column("status", String(16), nullable=False, default="pending", comment="审批状态：pending / approved / rejected"),
    Column("operator_user_id", String(64), nullable=True, comment="审批群主账号"),
    Column("created_at", String(64), nullable=False, comment="申请时间"),
    Column("updated_at", String(64), nullable=False, comment="审批时间"),
    Index("idx_skill_join_req_group_status", "group_id", "status"),
    Index("idx_skill_join_req_user", "user_id"),
    comment="公开群组入群申请记录表。",
)

skill_group_grants = Table(
    "skill_group_grants",
    metadata,
    Column("group_id", String(64), ForeignKey("skill_groups.group_id"), primary_key=True, comment="目标群组 ID"),
    Column("skill_id", String(64), ForeignKey("skill_assets.skill_id"), primary_key=True, comment="被授权技能 ID"),
    Column("status", String(16), nullable=False, default="pending", comment="授权状态：pending / approved / rejected"),
    Column("requested_by_user_id", String(64), nullable=False, comment="发起授权的技能作者账号"),
    Column("operator_user_id", String(64), nullable=True, comment="审批群主账号"),
    Column("created_at", String(64), nullable=False, comment="发起时间"),
    Column("updated_at", String(64), nullable=False, comment="审批更新时间"),
    Index("idx_skill_group_grants_skill", "skill_id"),
    comment="群组技能授权关系表：当 status='approved' 时，群组成员均可下载对应 protected 技能。",
)

tool_assets = Table(
    "tool_assets",
    metadata,
    Column("tool_id", String(64), primary_key=True, comment="Tool 唯一标识（tool_<uuid4_hex[:16]>）"),
    Column("owner_user_id", String(64), nullable=False, comment="Tool 归属作者 user_id"),
    Column("name", String(64), nullable=False, comment="规范化工具标识 slug，与 owner_user_id 联合唯一"),
    Column("display_name", String(128), nullable=False, comment="展示标题"),
    Column("description", Text, nullable=False, comment="供模型阅读的工具用途与使用说明"),
    Column("category_id", String(64), nullable=False, default=DEFAULT_CATEGORY_ID, comment="Tool 分类标识（支持预设与自定义分类）"),
    Column("tags_json", JSON, nullable=False, default=list, comment="Tool 细粒度标签列表"),
    Column("visibility", String(16), nullable=False, default="private", comment="可见性：public / protected / private"),
    Column("status", String(16), nullable=False, default="active", comment="二分类启停状态：active / disabled"),
    Column("http_method", String(10), nullable=False, comment="HTTP 方法：GET / POST / PUT / PATCH / DELETE"),
    Column("url_template", String(1024), nullable=False, comment="带 {param} 路径占位符的目标 URL 模板"),
    Column("parameters_schema_json", JSON, nullable=False, comment="OpenAPI 子集兼容参数 JSON Schema"),
    Column("param_bindings_json", JSON, nullable=False, comment="参数位置绑定映射（path/query/header/body）"),
    Column("static_headers_json", JSON, nullable=False, comment="非敏感固定请求头 KV"),
    Column("auth_headers_json", JSON, nullable=False, comment="鉴权请求头 KV（受限明文，公共接口强制脱敏）"),
    Column("auth_query_json", JSON, nullable=False, comment="鉴权查询参数 KV（受限明文，公共接口强制脱敏）"),
    Column("side_effect", String(16), nullable=False, default="read", comment="读写属性：read / write"),
    Column("require_confirmation", Boolean, nullable=False, default=False, comment="执行前是否需人工确认"),
    Column("idempotent", Boolean, nullable=False, default=False, comment="远端接口是否具备幂等保证"),
    Column("timeout_seconds", Float, nullable=False, default=15.0, comment="单次请求超时秒数上限"),
    Column("max_response_bytes", Integer, nullable=False, default=1048576, comment="单次响应最大读取字节数"),
    Column("created_at", String(64), nullable=False, comment="UTC 创建时间"),
    Column("updated_at", String(64), nullable=False, comment="UTC 最近更新时间"),
    UniqueConstraint("owner_user_id", "name", name="uk_tool_assets_owner_name"),
    Index("idx_tool_assets_owner", "owner_user_id"),
    Index("idx_tool_assets_category", "category_id"),
    Index("idx_tool_assets_visibility_status", "visibility", "status"),
    comment="HTTP API Tool 注册主表：采用 active/disabled 二分类生命周期，不维护版本表。",
)

tool_user_grants = Table(
    "tool_user_grants",
    metadata,
    Column("tool_id", String(64), ForeignKey("tool_assets.tool_id"), primary_key=True, comment="受控 Tool ID（禁止级联删除）"),
    Column("grantee_user_id", String(64), primary_key=True, comment="获授调用权的个人账号"),
    Column("granted_by_user_id", String(64), nullable=False, comment="执行授权的作者账号"),
    Column("created_at", String(64), nullable=False, comment="UTC 授权时间"),
    comment="受保护（protected）Tool 的个人账号直授白名单。",
)

tool_group_grants = Table(
    "tool_group_grants",
    metadata,
    Column("tool_id", String(64), ForeignKey("tool_assets.tool_id"), primary_key=True, comment="目标 Tool ID（禁止级联删除）"),
    Column("group_id", String(64), ForeignKey("skill_groups.group_id"), primary_key=True, comment="目标群组 ID（禁止级联删除）"),
    Column("status", String(16), nullable=False, default="pending", comment="授权状态：approved / pending / rejected"),
    Column("requested_by_user_id", String(64), nullable=False, comment="发起授权的 Tool 作者账号"),
    Column("decided_by_user_id", String(64), nullable=True, comment="审批群主账号"),
    Column("created_at", String(64), nullable=False, comment="UTC 发起时间"),
    Column("updated_at", String(64), nullable=False, comment="UTC 审批更新时间"),
    Index("idx_tool_group_grants_group_status", "group_id", "status"),
    comment="群组 Tool 授权关系表：当 status='approved' 时，群组成员均可调用对应 protected Tool。",
)


def _semver_key(version: str) -> tuple[int, int, int]:
    """将标准 `x.y.z` 语义版本号转为整数三元组，避免 `1.10.0 < 1.2.0` 的字典序错误。"""
    parts = version.split(".")
    try:
        return int(parts[0]), int(parts[1]), int(parts[2])
    except (IndexError, ValueError):
        return 0, 0, 0


def build_engine(database_dsn: str) -> Engine:
    """
    功能：根据 DSN 构造适配 PostgreSQL 或单测 SQLite 的 SQLAlchemy Engine。
    作用：保证本地独立开发与 pytest 内存库使用一致的模型定义和连接健壮性。
    """
    if database_dsn.startswith("sqlite"):
        kwargs: dict[str, Any] = {"connect_args": {"check_same_thread": False}}
        if database_dsn in {"sqlite://", "sqlite:///:memory:"}:
            kwargs["poolclass"] = StaticPool
        return create_engine(database_dsn, **kwargs)
    return create_engine(database_dsn, pool_pre_ping=True)


class SqlSkillHubRepository:
    """
    功能：基于 SQLAlchemy Core 实现的 Skill Hub 账本仓储。
    作用：确保所有权限过滤、版本指针维护、计数统计与群组审批均在短事务内一致落库。
    """

    def __init__(self, database_dsn: str) -> None:
        self._engine = build_engine(database_dsn)
        self.ensure_schema()

    def ensure_schema(self) -> None:
        """创建缺失表、按需增量补齐既有表新增列，并在迁移账本中登记至当前版本。"""
        metadata.create_all(self._engine)
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._engine.begin() as conn:
            # v2→v3 增量升级：既有数据库已有 tool_assets 表时补齐 category_id 与 tags_json 列（PG/SQLite 兼容）
            inspector = inspect(conn)
            if inspector.has_table("tool_assets"):
                existing_cols = {col["name"] for col in inspector.get_columns("tool_assets")}
                if "category_id" not in existing_cols:
                    conn.execute(
                        text(
                            "ALTER TABLE tool_assets "
                            f"ADD COLUMN category_id VARCHAR(64) NOT NULL DEFAULT '{DEFAULT_CATEGORY_ID}'"
                        )
                    )
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS idx_tool_assets_category ON tool_assets (category_id)"
                        )
                    )
                if "tags_json" not in existing_cols:
                    default_expr = "'[]'::json" if self._engine.dialect.name == "postgresql" else "'[]'"
                    conn.execute(
                        text(
                            f"ALTER TABLE tool_assets ADD COLUMN tags_json JSON NOT NULL DEFAULT {default_expr}"
                        )
                    )

            applied = set(conn.scalars(select(skill_schema_migrations.c.version)).all())
            for ver in range(1, SKILL_SCHEMA_VERSION + 1):
                if ver not in applied:
                    conn.execute(
                        skill_schema_migrations.insert().values(
                            version=ver,
                            applied_at=now_iso,
                        )
                    )

    def ping(self) -> bool:
        """探活数据库连接是否可用。"""
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    def close(self) -> None:
        """释放底层数据库连接池。"""
        self._engine.dispose()

    # =========================================================================
    # 内部权限条件与指针维护工具
    # =========================================================================

    def _has_user_grant_expr(self, viewer_user_id: str):
        return (
            select(skill_user_grants.c.skill_id)
            .where(
                skill_user_grants.c.skill_id == skill_assets.c.skill_id,
                skill_user_grants.c.grantee_user_id == viewer_user_id,
            )
            .exists()
        )

    def _has_group_grant_expr(self, viewer_user_id: str):
        return (
            select(skill_group_grants.c.skill_id)
            .join(
                skill_group_members,
                skill_group_members.c.group_id == skill_group_grants.c.group_id,
            )
            .where(
                skill_group_grants.c.skill_id == skill_assets.c.skill_id,
                skill_group_grants.c.status == "approved",
                skill_group_members.c.user_id == viewer_user_id,
            )
            .exists()
        )

    def _visible_skill_filter(self, viewer_user_id: str):
        return (skill_assets.c.owner_user_id == viewer_user_id) | (
            skill_assets.c.visibility != "private"
        )

    def _assert_skill_owned(self, conn: Any, skill_id: str, owner_user_id: str):
        row = (
            conn.execute(
                select(skill_assets)
                .where(
                    skill_assets.c.skill_id == skill_id,
                    skill_assets.c.owner_user_id == owner_user_id,
                )
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise SkillDomainError(404, "技能不存在或当前账号无管理权限", error_code="SKILL_NOT_FOUND")
        return row

    def _sync_skill_version_pointers(self, conn: Any, skill_id: str, now_iso: str) -> tuple[str | None, str | None]:
        """重算并回写 `latest_version` 与 `public_latest_version`，保持主表与版本表严格一致。"""
        rows = (
            conn.execute(
                select(skill_asset_versions.c.version, skill_asset_versions.c.is_available).where(
                    skill_asset_versions.c.skill_id == skill_id
                )
            )
            .mappings()
            .all()
        )
        all_versions = sorted([r["version"] for r in rows], key=_semver_key, reverse=True)
        available_versions = sorted(
            [r["version"] for r in rows if r["is_available"]], key=_semver_key, reverse=True
        )
        latest = all_versions[0] if all_versions else None
        public_latest = available_versions[0] if available_versions else None
        conn.execute(
            skill_assets.update()
            .where(skill_assets.c.skill_id == skill_id)
            .values(
                latest_version=latest,
                public_latest_version=public_latest,
                updated_at=now_iso,
                updated_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
            )
        )
        return latest, public_latest

    def _recompute_hot_score_tx(self, conn: Any, skill_id: str, cutoff_iso: str) -> float:
        """在当前事务内基于最新统计列与近期下载流水重算单条技能的热度分。"""
        asset = (
            conn.execute(
                select(
                    skill_assets.c.install_count,
                    skill_assets.c.view_count,
                    skill_assets.c.like_count,
                    skill_assets.c.star_count,
                ).where(skill_assets.c.skill_id == skill_id)
            )
            .mappings()
            .one()
        )
        recent_dl = conn.scalar(
            select(func.count())
            .select_from(skill_fetch_records)
            .where(
                skill_fetch_records.c.skill_id == skill_id,
                skill_fetch_records.c.created_at >= cutoff_iso,
            )
        ) or 0
        score = compute_hot_score(
            recent_downloads=int(recent_dl),
            install_count=int(asset["install_count"] or 0),
            view_count=int(asset["view_count"] or 0),
            like_count=int(asset["like_count"] or 0),
            star_count=int(asset["star_count"] or 0),
        )
        conn.execute(
            skill_assets.update().where(skill_assets.c.skill_id == skill_id).values(hot_score=score)
        )
        return score

    # =========================================================================
    # 技能目录、发布、详情、互动与授权
    # =========================================================================

    def get_skill_by_owner_name(self, owner_user_id: str, name: str) -> dict[str, Any] | None:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(skill_assets).where(
                        skill_assets.c.owner_user_id == owner_user_id,
                        skill_assets.c.name == name,
                    )
                )
                .mappings()
                .one_or_none()
            )
            return dict(row) if row else None

    def get_skill_version_by_owner_name(
        self, owner_user_id: str, name: str, version: str
    ) -> dict[str, Any] | None:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(
                        skill_assets,
                        skill_asset_versions.c.version,
                        skill_asset_versions.c.version_id,
                        skill_asset_versions.c.description,
                        skill_asset_versions.c.changelog,
                        skill_asset_versions.c.object_key,
                        skill_asset_versions.c.sha256,
                        skill_asset_versions.c.size_bytes,
                        skill_asset_versions.c.has_icon,
                        skill_asset_versions.c.file_count,
                        skill_asset_versions.c.is_available,
                    )
                    .join(skill_asset_versions, skill_assets.c.skill_id == skill_asset_versions.c.skill_id)
                    .where(
                        skill_assets.c.owner_user_id == owner_user_id,
                        skill_assets.c.name == name,
                        skill_asset_versions.c.version == version,
                    )
                )
                .mappings()
                .one_or_none()
            )
            return self._serialize_publish_receipt(row) if row else None

    def _serialize_publish_receipt(self, row: Any) -> dict[str, Any]:
        return {
            "skill_id": row["skill_id"],
            "owner_user_id": row["owner_user_id"],
            "name": row["name"],
            "display_name": row["display_name"],
            "short_desc": row["short_desc"],
            "category_id": row["category_id"],
            "category_name": row["category_name"],
            "tags": list(row["tags_json"] or []),
            "visibility": row["visibility"],
            "version_id": row["version_id"],
            "version": row["version"],
            "description": row["description"],
            "changelog": row["changelog"],
            "object_key": row["object_key"],
            "sha256": row["sha256"],
            "size_bytes": row["size_bytes"],
            "has_icon": bool(row["has_icon"]),
            "file_count": int(row["file_count"]),
            "is_available": bool(row["is_available"]),
            "manageable": True,
            "downloadable": bool(row["is_available"]),
        }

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
        for attempt in range(2):
            try:
                with self._engine.begin() as conn:
                    asset = (
                        conn.execute(
                            select(skill_assets)
                            .where(
                                skill_assets.c.owner_user_id == owner_user_id,
                                skill_assets.c.name == name,
                            )
                            .with_for_update()
                        )
                        .mappings()
                        .one_or_none()
                    )
                    if asset is None:
                        skill_id = uuid4().hex
                        effective_visibility = visibility
                        conn.execute(
                            skill_assets.insert().values(
                                skill_id=skill_id,
                                owner_user_id=owner_user_id,
                                name=name,
                                display_name=display_name,
                                short_desc=short_desc,
                                category_id=category_id,
                                category_name=category_name,
                                tags_json=tags,
                                visibility=effective_visibility,
                                latest_version=version,
                                public_latest_version=version,
                                view_count=0,
                                install_count=0,
                                like_count=0,
                                star_count=0,
                                hot_score=0.0,
                                is_official=False,
                                created_at=now_iso,
                                updated_at=now_iso,
                                updated_ms=now_ms,
                            )
                        )
                    else:
                        skill_id = asset["skill_id"]
                        effective_visibility = asset["visibility"]
                        existing_ver = (
                            conn.execute(
                                select(skill_asset_versions).where(
                                    skill_asset_versions.c.skill_id == skill_id,
                                    skill_asset_versions.c.version == version,
                                )
                            )
                            .mappings()
                            .one_or_none()
                        )
                        if existing_ver is not None:
                            if existing_ver["sha256"] == sha256 and not force:
                                merged = dict(asset)
                                merged.update(existing_ver)
                                return self._serialize_publish_receipt(merged)
                            if not force:
                                raise SkillDomainError(
                                    409,
                                    f"版本 {version} 已存在且内容不同，请使用新版本号或开启覆盖上传",
                                    error_code="VERSION_CONFLICT",
                                )
                            # 覆盖同一版本元数据与对象引用
                            conn.execute(
                                skill_asset_versions.update()
                                .where(skill_asset_versions.c.version_id == existing_ver["version_id"])
                                .values(
                                    description=description,
                                    changelog=changelog,
                                    skill_markdown=skill_markdown,
                                    readme_markdown=readme_markdown,
                                    object_key=object_key,
                                    sha256=sha256,
                                    size_bytes=size_bytes,
                                    has_icon=has_icon,
                                    icon_object_key=icon_object_key,
                                    file_count=file_count,
                                    is_available=True,
                                    created_at=now_iso,
                                )
                            )
                            # 同步更新主表描述信息（沿用既有可见性，除非显式修改）
                            conn.execute(
                                skill_assets.update()
                                .where(skill_assets.c.skill_id == skill_id)
                                .values(
                                    display_name=display_name,
                                    short_desc=short_desc,
                                    category_id=category_id,
                                    category_name=category_name,
                                    tags_json=tags,
                                    updated_at=now_iso,
                                    updated_ms=now_ms,
                                )
                            )
                            self._sync_skill_version_pointers(conn, skill_id, now_iso)
                            return {
                                "skill_id": skill_id,
                                "owner_user_id": owner_user_id,
                                "name": name,
                                "display_name": display_name,
                                "short_desc": short_desc,
                                "category_id": category_id,
                                "category_name": category_name,
                                "tags": tags,
                                "visibility": effective_visibility,
                                "version_id": existing_ver["version_id"],
                                "version": version,
                                "description": description,
                                "changelog": changelog,
                                "object_key": object_key,
                                "sha256": sha256,
                                "size_bytes": size_bytes,
                                "has_icon": has_icon,
                                "file_count": file_count,
                                "is_available": True,
                                "manageable": True,
                                "downloadable": True,
                            }

                        # 追加新版本时同步刷新最新展示摘要
                        conn.execute(
                            skill_assets.update()
                            .where(skill_assets.c.skill_id == skill_id)
                            .values(
                                display_name=display_name,
                                short_desc=short_desc,
                                category_id=category_id,
                                category_name=category_name,
                                tags_json=tags,
                                updated_at=now_iso,
                                updated_ms=now_ms,
                            )
                        )

                    version_id = uuid4().hex
                    conn.execute(
                        skill_asset_versions.insert().values(
                            version_id=version_id,
                            skill_id=skill_id,
                            version=version,
                            description=description,
                            changelog=changelog,
                            skill_markdown=skill_markdown,
                            readme_markdown=readme_markdown,
                            object_key=object_key,
                            sha256=sha256,
                            size_bytes=size_bytes,
                            has_icon=has_icon,
                            icon_object_key=icon_object_key,
                            file_count=file_count,
                            is_available=True,
                            created_at=now_iso,
                        )
                    )
                    self._sync_skill_version_pointers(conn, skill_id, now_iso)
                    return {
                        "skill_id": skill_id,
                        "owner_user_id": owner_user_id,
                        "name": name,
                        "display_name": display_name,
                        "short_desc": short_desc,
                        "category_id": category_id,
                        "category_name": category_name,
                        "tags": tags,
                        "visibility": effective_visibility,
                        "version_id": version_id,
                        "version": version,
                        "description": description,
                        "changelog": changelog,
                        "object_key": object_key,
                        "sha256": sha256,
                        "size_bytes": size_bytes,
                        "has_icon": has_icon,
                        "file_count": file_count,
                        "is_available": True,
                        "manageable": True,
                        "downloadable": True,
                    }
            except IntegrityError:
                if attempt:
                    raise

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
        with self._engine.connect() as conn:
            # 第一步：按查询范围（市场 / 我的发布 / 我的收藏 / 我的点赞 / 群组授权）收窄可见集
            stmt = select(
                skill_assets,
                self._has_user_grant_expr(viewer_user_id).label("has_user_grant"),
                self._has_group_grant_expr(viewer_user_id).label("has_group_grant"),
            )
            conditions: list[Any] = [self._visible_skill_filter(viewer_user_id)]

            if scope == "mine":
                conditions.append(skill_assets.c.owner_user_id == viewer_user_id)
            elif scope == "starred":
                stmt = stmt.join(
                    skill_interactions,
                    and_(
                        skill_interactions.c.skill_id == skill_assets.c.skill_id,
                        skill_interactions.c.user_id == viewer_user_id,
                        skill_interactions.c.is_starred.is_(True),
                    ),
                )
            elif scope == "liked":
                stmt = stmt.join(
                    skill_interactions,
                    and_(
                        skill_interactions.c.skill_id == skill_assets.c.skill_id,
                        skill_interactions.c.user_id == viewer_user_id,
                        skill_interactions.c.is_liked.is_(True),
                    ),
                )
            elif scope == "group" and group_id:
                group_row = (
                    conn.execute(select(skill_groups).where(skill_groups.c.group_id == group_id))
                    .mappings()
                    .one_or_none()
                )
                is_member = (
                    conn.scalar(
                        select(skill_group_members.c.user_id).where(
                            skill_group_members.c.group_id == group_id,
                            skill_group_members.c.user_id == viewer_user_id,
                        )
                    )
                    is not None
                )
                if group_row is None or (group_row["visibility"] == "private" and not is_member):
                    raise SkillDomainError(404, "群组不存在", error_code="GROUP_NOT_FOUND")
                stmt = stmt.join(
                    skill_group_grants,
                    and_(
                        skill_group_grants.c.skill_id == skill_assets.c.skill_id,
                        skill_group_grants.c.group_id == group_id,
                        skill_group_grants.c.status == "approved",
                    ),
                )

            if category_id:
                conditions.append(skill_assets.c.category_id == category_id)
            if visibility:
                conditions.append(skill_assets.c.visibility == visibility)
            if search_keyword:
                kw = f"%{search_keyword.lower()}%"
                conditions.append(
                    or_(
                        func.lower(skill_assets.c.name).like(kw),
                        func.lower(skill_assets.c.display_name).like(kw),
                        func.lower(skill_assets.c.short_desc).like(kw),
                        func.lower(skill_assets.c.owner_user_id).like(kw),
                    )
                )

            rows = conn.execute(stmt.where(*conditions)).mappings().all()

            # 第二步：在内存对 JSON 标签过滤并计算当前用户互动与版本号列表
            wanted_tags = {t.lower() for t in tags}
            filtered: list[dict[str, Any]] = []
            for row in rows:
                row_tags = [str(t) for t in (row["tags_json"] or [])]
                if wanted_tags:
                    row_tag_lowers = {t.lower() for t in row_tags}
                    if tags_match == "all" and not wanted_tags.issubset(row_tag_lowers):
                        continue
                    if tags_match == "any" and not (wanted_tags & row_tag_lowers):
                        continue
                filtered.append(dict(row))

            # 第三步：批量读取互动与版本摘要，避免循环逐条查询 DB
            skill_ids = [item["skill_id"] for item in filtered]
            interaction_map: dict[str, tuple[bool, bool]] = {}
            versions_map: dict[str, list[dict[str, Any]]] = {sid: [] for sid in skill_ids}
            if skill_ids:
                for irow in (
                    conn.execute(
                        select(skill_interactions).where(
                            skill_interactions.c.user_id == viewer_user_id,
                            skill_interactions.c.skill_id.in_(skill_ids),
                        )
                    )
                    .mappings()
                    .all()
                ):
                    interaction_map[irow["skill_id"]] = (
                        bool(irow["is_liked"]),
                        bool(irow["is_starred"]),
                    )
                for vrow in (
                    conn.execute(
                        select(
                            skill_asset_versions.c.skill_id,
                            skill_asset_versions.c.version,
                            skill_asset_versions.c.is_available,
                            skill_asset_versions.c.sha256,
                            skill_asset_versions.c.size_bytes,
                            skill_asset_versions.c.file_count,
                            skill_asset_versions.c.created_at,
                        ).where(skill_asset_versions.c.skill_id.in_(skill_ids))
                    )
                    .mappings()
                    .all()
                ):
                    versions_map[vrow["skill_id"]].append(dict(vrow))

            # 第四步：执行确定性排序与分页切片
            sort_key_map = {
                "hot_score": lambda x: float(x["hot_score"] or 0.0),
                "update_time": lambda x: int(x["updated_ms"] or 0),
                "create_time": lambda x: str(x["created_at"]),
                "install_count": lambda x: int(x["install_count"] or 0),
                "like_count": lambda x: int(x["like_count"] or 0),
                "star_count": lambda x: int(x["star_count"] or 0),
            }
            filtered.sort(key=sort_key_map[order_by], reverse=desc)

            total = len(filtered)
            start = (page - 1) * page_size
            paged = filtered[start : start + page_size]

            items: list[dict[str, Any]] = []
            for row in paged:
                sid = row["skill_id"]
                decision = evaluate_skill_access(
                    owner_user_id=row["owner_user_id"],
                    visibility=row["visibility"],
                    viewer_user_id=viewer_user_id,
                    has_direct_grant=bool(row["has_user_grant"]),
                    has_group_grant=bool(row["has_group_grant"]),
                )
                vers = sorted(
                    versions_map.get(sid, []),
                    key=lambda v: _semver_key(v["version"]),
                    reverse=True,
                )
                visible_vers = vers if decision.manageable else [v for v in vers if v["is_available"]]
                target_ver = row["latest_version"] if decision.manageable else row["public_latest_version"]
                liked, starred = interaction_map.get(sid, (False, False))
                has_available = any(v["is_available"] for v in vers)
                items.append(
                    {
                        "skill_id": sid,
                        "name": row["name"],
                        "display_name": row["display_name"],
                        "short_desc": row["short_desc"],
                        "owner_user_id": row["owner_user_id"],
                        "category_id": row["category_id"],
                        "category_name": row["category_name"],
                        "tags": list(row["tags_json"] or []),
                        "visibility": row["visibility"],
                        "latest_version": row["latest_version"],
                        "public_latest_version": row["public_latest_version"],
                        "active_version": target_ver or row["latest_version"],
                        "all_versions": [v["version"] for v in visible_vers],
                        "available_versions": [v["version"] for v in vers if v["is_available"]],
                        "view_count": int(row["view_count"] or 0),
                        "install_count": int(row["install_count"] or 0),
                        "like_count": int(row["like_count"] or 0),
                        "star_count": int(row["star_count"] or 0),
                        "hot_score": float(row["hot_score"] or 0.0),
                        "is_official": bool(row["is_official"]),
                        "is_liked": liked,
                        "is_starred": starred,
                        "manageable": decision.manageable,
                        "downloadable": bool(decision.can_download and has_available),
                        "access_source": decision.access_source,
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"],
                    }
                )

            return {
                "items": items,
                "total": total,
                "page": page,
                "page_size": page_size,
            }

    def list_categories_with_counts(self, *, viewer_user_id: str) -> list[dict[str, Any]]:
        """按当前用户可见技能动态聚合分类计数，同时涵盖预设分类与创建者自定义分类。"""
        with self._engine.connect() as conn:
            rows = conn.execute(
                select(skill_assets.c.category_id, func.count().label("cnt"))
                .where(self._visible_skill_filter(viewer_user_id))
                .group_by(skill_assets.c.category_id)
            ).all()
            items = [
                {
                    "category_id": str(cid),
                    "category_name": category_label(str(cid)),
                    "count": int(cnt),
                }
                for cid, cnt in rows
                if int(cnt) > 0
            ]
            items.sort(key=lambda item: (-item["count"], item["category_name"]))
            return items

    def list_tags(self, *, viewer_user_id: str, keyword: str | None, limit: int) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            rows = conn.scalars(
                select(skill_assets.c.tags_json).where(self._visible_skill_filter(viewer_user_id))
            ).all()
        counts: dict[str, tuple[str, int]] = {}
        kw = keyword.lower() if keyword else None
        for tag_list in rows:
            for raw_tag in tag_list or []:
                tag = str(raw_tag).strip()
                if not tag:
                    continue
                if kw and kw not in tag.lower():
                    continue
                key = tag.lower()
                label, prev = counts.get(key, (tag, 0))
                counts[key] = (label, prev + 1)
        ranked = sorted(counts.values(), key=lambda x: (-x[1], x[0].lower()))[:limit]
        return [{"tag": label, "count": cnt} for label, cnt in ranked]

    def get_skill_detail(self, *, skill_id: str, viewer_user_id: str) -> dict[str, Any] | None:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(
                        skill_assets,
                        self._has_user_grant_expr(viewer_user_id).label("has_user_grant"),
                        self._has_group_grant_expr(viewer_user_id).label("has_group_grant"),
                    ).where(
                        skill_assets.c.skill_id == skill_id,
                        self._visible_skill_filter(viewer_user_id),
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None

            decision = evaluate_skill_access(
                owner_user_id=row["owner_user_id"],
                visibility=row["visibility"],
                viewer_user_id=viewer_user_id,
                has_direct_grant=bool(row["has_user_grant"]),
                has_group_grant=bool(row["has_group_grant"]),
            )
            ver_rows = (
                conn.execute(
                    select(skill_asset_versions).where(skill_asset_versions.c.skill_id == skill_id)
                )
                .mappings()
                .all()
            )
            ver_rows_sorted = sorted(ver_rows, key=lambda v: _semver_key(v["version"]), reverse=True)
            interaction = (
                conn.execute(
                    select(skill_interactions).where(
                        skill_interactions.c.skill_id == skill_id,
                        skill_interactions.c.user_id == viewer_user_id,
                    )
                )
                .mappings()
                .one_or_none()
            )
            versions_out = []
            for v in ver_rows_sorted:
                versions_out.append(
                    {
                        "version_id": v["version_id"],
                        "version": v["version"],
                        "description": v["description"],
                        "changelog": v["changelog"],
                        "sha256": v["sha256"],
                        "size_bytes": int(v["size_bytes"]),
                        "has_icon": bool(v["has_icon"]),
                        "file_count": int(v["file_count"]),
                        "is_available": bool(v["is_available"]),
                        "downloadable": bool(decision.can_download and v["is_available"]),
                        "skill_markdown": v["skill_markdown"] if decision.can_download else "",
                        "readme_markdown": v["readme_markdown"] if decision.can_download else "",
                        "created_at": v["created_at"],
                    }
                )

            return {
                "skill_id": row["skill_id"],
                "name": row["name"],
                "display_name": row["display_name"],
                "short_desc": row["short_desc"],
                "owner_user_id": row["owner_user_id"],
                "category_id": row["category_id"],
                "category_name": row["category_name"],
                "tags": list(row["tags_json"] or []),
                "visibility": row["visibility"],
                "latest_version": row["latest_version"],
                "public_latest_version": row["public_latest_version"],
                "view_count": int(row["view_count"] or 0),
                "install_count": int(row["install_count"] or 0),
                "like_count": int(row["like_count"] or 0),
                "star_count": int(row["star_count"] or 0),
                "hot_score": float(row["hot_score"] or 0.0),
                "is_official": bool(row["is_official"]),
                "is_liked": bool(interaction["is_liked"]) if interaction else False,
                "is_starred": bool(interaction["is_starred"]) if interaction else False,
                "manageable": decision.manageable,
                "can_download": decision.can_download,
                "access_source": decision.access_source,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "versions": versions_out,
            }

    def update_skill_metadata(
        self, *, skill_id: str, owner_user_id: str, updates: dict[str, Any], now_iso: str
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            self._assert_skill_owned(conn, skill_id, owner_user_id)
            updates_with_ts = {
                **updates,
                "updated_at": now_iso,
                "updated_ms": int(datetime.now(timezone.utc).timestamp() * 1000),
            }
            conn.execute(
                skill_assets.update().where(skill_assets.c.skill_id == skill_id).values(**updates_with_ts)
            )
            row = (
                conn.execute(select(skill_assets).where(skill_assets.c.skill_id == skill_id))
                .mappings()
                .one()
            )
            return {
                "skill_id": row["skill_id"],
                "display_name": row["display_name"],
                "short_desc": row["short_desc"],
                "category_id": row["category_id"],
                "category_name": row["category_name"],
                "tags": list(row["tags_json"] or []),
                "visibility": row["visibility"],
                "updated_at": row["updated_at"],
            }

    def set_version_availability(
        self,
        *,
        skill_id: str,
        version: str,
        owner_user_id: str,
        is_available: bool,
        now_iso: str,
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            self._assert_skill_owned(conn, skill_id, owner_user_id)
            res = conn.execute(
                skill_asset_versions.update()
                .where(
                    skill_asset_versions.c.skill_id == skill_id,
                    skill_asset_versions.c.version == version,
                )
                .values(is_available=is_available)
            )
            if not res.rowcount:
                raise SkillDomainError(404, "指定版本不存在", error_code="VERSION_NOT_FOUND")
            latest, public_latest = self._sync_skill_version_pointers(conn, skill_id, now_iso)
            return {
                "skill_id": skill_id,
                "version": version,
                "is_available": is_available,
                "latest_version": latest,
                "public_latest_version": public_latest,
            }

    def _delete_skill_tree_tx(self, conn: Any, skill_id: str) -> None:
        """禁止级联删除约束下，按从属依赖顺序显式清理技能全部记录。"""
        affected_groups = list(
            conn.scalars(
                select(skill_group_grants.c.group_id).where(skill_group_grants.c.skill_id == skill_id)
            ).all()
        )
        conn.execute(delete(skill_group_grants).where(skill_group_grants.c.skill_id == skill_id))
        conn.execute(delete(skill_user_grants).where(skill_user_grants.c.skill_id == skill_id))
        conn.execute(delete(skill_interactions).where(skill_interactions.c.skill_id == skill_id))
        conn.execute(delete(skill_fetch_records).where(skill_fetch_records.c.skill_id == skill_id))
        conn.execute(delete(skill_asset_versions).where(skill_asset_versions.c.skill_id == skill_id))
        conn.execute(delete(skill_assets).where(skill_assets.c.skill_id == skill_id))
        for gid in set(affected_groups):
            self._recount_group_skills_tx(conn, gid)

    def delete_skill_or_version(
        self, *, skill_id: str, version: str, owner_user_id: str, now_iso: str
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            self._assert_skill_owned(conn, skill_id, owner_user_id)
            if version == "all":
                self._delete_skill_tree_tx(conn, skill_id)
                return {"skill_id": skill_id, "deleted": "all", "remaining_versions": 0}

            res = conn.execute(
                delete(skill_asset_versions).where(
                    skill_asset_versions.c.skill_id == skill_id,
                    skill_asset_versions.c.version == version,
                )
            )
            if not res.rowcount:
                raise SkillDomainError(404, "指定版本不存在", error_code="VERSION_NOT_FOUND")
            remaining = conn.scalar(
                select(func.count())
                .select_from(skill_asset_versions)
                .where(skill_asset_versions.c.skill_id == skill_id)
            ) or 0
            if remaining == 0:
                self._delete_skill_tree_tx(conn, skill_id)
                return {"skill_id": skill_id, "deleted": "all", "remaining_versions": 0}

            latest, public_latest = self._sync_skill_version_pointers(conn, skill_id, now_iso)
            return {
                "skill_id": skill_id,
                "deleted": version,
                "remaining_versions": int(remaining),
                "latest_version": latest,
                "public_latest_version": public_latest,
            }

    def get_version_for_access(
        self, *, skill_id: str, version: str, viewer_user_id: str
    ) -> dict[str, Any] | None:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(
                        skill_assets.c.skill_id,
                        skill_assets.c.name,
                        skill_assets.c.owner_user_id,
                        skill_assets.c.visibility,
                        skill_asset_versions.c.version,
                        skill_asset_versions.c.object_key,
                        skill_asset_versions.c.sha256,
                        skill_asset_versions.c.size_bytes,
                        skill_asset_versions.c.is_available,
                        self._has_user_grant_expr(viewer_user_id).label("has_user_grant"),
                        self._has_group_grant_expr(viewer_user_id).label("has_group_grant"),
                    )
                    .join(skill_asset_versions, skill_assets.c.skill_id == skill_asset_versions.c.skill_id)
                    .where(
                        skill_assets.c.skill_id == skill_id,
                        skill_asset_versions.c.version == version,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            decision = evaluate_skill_access(
                owner_user_id=row["owner_user_id"],
                visibility=row["visibility"],
                viewer_user_id=viewer_user_id,
                has_direct_grant=bool(row["has_user_grant"]),
                has_group_grant=bool(row["has_group_grant"]),
            )
            return {
                "skill_id": row["skill_id"],
                "name": row["name"],
                "version": row["version"],
                "object_key": row["object_key"],
                "sha256": row["sha256"],
                "size_bytes": int(row["size_bytes"]),
                "is_available": bool(row["is_available"]),
                "visible": decision.visible,
                "can_download": decision.can_download,
            }

    def record_download_and_recompute_hot(
        self, *, skill_id: str, version: str, user_id: str, now_iso: str, cutoff_iso: str
    ) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                skill_fetch_records.insert().values(
                    fetch_id=uuid4().hex,
                    skill_id=skill_id,
                    version=version,
                    user_id=user_id,
                    created_at=now_iso,
                )
            )
            conn.execute(
                skill_assets.update()
                .where(skill_assets.c.skill_id == skill_id)
                .values(install_count=skill_assets.c.install_count + 1)
            )
            self._recompute_hot_score_tx(conn, skill_id, cutoff_iso)

    def record_view_and_recompute_hot(
        self, *, skill_id: str, viewer_user_id: str, cutoff_iso: str
    ) -> dict[str, Any] | None:
        with self._engine.begin() as conn:
            row = (
                conn.execute(
                    select(skill_assets.c.skill_id)
                    .where(
                        skill_assets.c.skill_id == skill_id,
                        self._visible_skill_filter(viewer_user_id),
                    )
                    .with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            conn.execute(
                skill_assets.update()
                .where(skill_assets.c.skill_id == skill_id)
                .values(view_count=skill_assets.c.view_count + 1)
            )
            hot = self._recompute_hot_score_tx(conn, skill_id, cutoff_iso)
            view_count = conn.scalar(
                select(skill_assets.c.view_count).where(skill_assets.c.skill_id == skill_id)
            )
            return {"skill_id": skill_id, "view_count": int(view_count or 0), "hot_score": hot}

    def toggle_interaction(
        self, *, skill_id: str, user_id: str, action_type: str, now_iso: str, cutoff_iso: str
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            asset = (
                conn.execute(
                    select(skill_assets.c.skill_id)
                    .where(
                        skill_assets.c.skill_id == skill_id,
                        self._visible_skill_filter(user_id),
                    )
                    .with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if asset is None:
                raise SkillDomainError(404, "技能不存在", error_code="SKILL_NOT_FOUND")

            existing = (
                conn.execute(
                    select(skill_interactions)
                    .where(
                        skill_interactions.c.skill_id == skill_id,
                        skill_interactions.c.user_id == user_id,
                    )
                    .with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if existing is None:
                is_liked = action_type == "like"
                is_starred = action_type == "star"
                conn.execute(
                    skill_interactions.insert().values(
                        skill_id=skill_id,
                        user_id=user_id,
                        is_liked=is_liked,
                        is_starred=is_starred,
                        updated_at=now_iso,
                    )
                )
            else:
                is_liked = not bool(existing["is_liked"]) if action_type == "like" else bool(existing["is_liked"])
                is_starred = (
                    not bool(existing["is_starred"]) if action_type == "star" else bool(existing["is_starred"])
                )
                conn.execute(
                    skill_interactions.update()
                    .where(
                        skill_interactions.c.skill_id == skill_id,
                        skill_interactions.c.user_id == user_id,
                    )
                    .values(is_liked=is_liked, is_starred=is_starred, updated_at=now_iso)
                )

            like_count = (
                conn.scalar(
                    select(func.count())
                    .select_from(skill_interactions)
                    .where(
                        skill_interactions.c.skill_id == skill_id,
                        skill_interactions.c.is_liked.is_(True),
                    )
                )
                or 0
            )
            star_count = (
                conn.scalar(
                    select(func.count())
                    .select_from(skill_interactions)
                    .where(
                        skill_interactions.c.skill_id == skill_id,
                        skill_interactions.c.is_starred.is_(True),
                    )
                )
                or 0
            )
            conn.execute(
                skill_assets.update()
                .where(skill_assets.c.skill_id == skill_id)
                .values(like_count=int(like_count), star_count=int(star_count))
            )
            hot = self._recompute_hot_score_tx(conn, skill_id, cutoff_iso)
            return {
                "skill_id": skill_id,
                "is_liked": is_liked,
                "is_starred": is_starred,
                "like_count": int(like_count),
                "star_count": int(star_count),
                "hot_score": hot,
            }

    def list_user_grants(self, *, skill_id: str, owner_user_id: str) -> list[str]:
        with self._engine.connect() as conn:
            self._assert_skill_owned(conn, skill_id, owner_user_id)
            return list(
                conn.scalars(
                    select(skill_user_grants.c.grantee_user_id)
                    .where(skill_user_grants.c.skill_id == skill_id)
                    .order_by(skill_user_grants.c.grantee_user_id)
                ).all()
            )

    def put_user_grant(
        self, *, skill_id: str, owner_user_id: str, grantee_user_id: str, now_iso: str
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            self._assert_skill_owned(conn, skill_id, owner_user_id)
            existing = conn.scalar(
                select(skill_user_grants.c.grantee_user_id).where(
                    skill_user_grants.c.skill_id == skill_id,
                    skill_user_grants.c.grantee_user_id == grantee_user_id,
                )
            )
            if existing is None:
                conn.execute(
                    skill_user_grants.insert().values(
                        skill_id=skill_id,
                        grantee_user_id=grantee_user_id,
                        granted_by_user_id=owner_user_id,
                        created_at=now_iso,
                    )
                )
            return {"skill_id": skill_id, "grantee_user_id": grantee_user_id}

    def delete_user_grant(
        self, *, skill_id: str, owner_user_id: str, grantee_user_id: str
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            self._assert_skill_owned(conn, skill_id, owner_user_id)
            conn.execute(
                delete(skill_user_grants).where(
                    skill_user_grants.c.skill_id == skill_id,
                    skill_user_grants.c.grantee_user_id == grantee_user_id,
                )
            )
            return {"skill_id": skill_id, "grantee_user_id": grantee_user_id}

    # =========================================================================
    # 群组协作、成员审批与群组技能共享
    # =========================================================================

    def _recount_group_members_tx(self, conn: Any, group_id: str) -> int:
        cnt = int(
            conn.scalar(
                select(func.count())
                .select_from(skill_group_members)
                .where(skill_group_members.c.group_id == group_id)
            )
            or 0
        )
        conn.execute(
            skill_groups.update().where(skill_groups.c.group_id == group_id).values(member_count=cnt)
        )
        return cnt

    def _recount_group_skills_tx(self, conn: Any, group_id: str) -> int:
        cnt = int(
            conn.scalar(
                select(func.count())
                .select_from(skill_group_grants)
                .where(
                    skill_group_grants.c.group_id == group_id,
                    skill_group_grants.c.status == "approved",
                )
            )
            or 0
        )
        conn.execute(
            skill_groups.update().where(skill_groups.c.group_id == group_id).values(skill_count=cnt)
        )
        return cnt

    def _require_group_owner(self, conn: Any, group_id: str, user_id: str):
        group = (
            conn.execute(
                select(skill_groups).where(skill_groups.c.group_id == group_id).with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        if group is None:
            raise SkillDomainError(404, "群组不存在", error_code="GROUP_NOT_FOUND")
        role = conn.scalar(
            select(skill_group_members.c.role).where(
                skill_group_members.c.group_id == group_id,
                skill_group_members.c.user_id == user_id,
            )
        )
        if role != "owner":
            raise SkillDomainError(403, "仅群组管理员可执行此操作", error_code="GROUP_OWNER_REQUIRED")
        return group

    def create_group(
        self, *, owner_user_id: str, name: str, description: str, visibility: str, now_iso: str
    ) -> dict[str, Any]:
        group_id = uuid4().hex[:24]
        with self._engine.begin() as conn:
            conn.execute(
                skill_groups.insert().values(
                    group_id=group_id,
                    name=name,
                    description=description,
                    owner_user_id=owner_user_id,
                    visibility=visibility,
                    member_count=1,
                    skill_count=0,
                    created_at=now_iso,
                    updated_at=now_iso,
                )
            )
            conn.execute(
                skill_group_members.insert().values(
                    group_id=group_id,
                    user_id=owner_user_id,
                    role="owner",
                    created_at=now_iso,
                    updated_at=now_iso,
                )
            )
        return {
            "group_id": group_id,
            "name": name,
            "description": description,
            "owner_user_id": owner_user_id,
            "visibility": visibility,
            "member_count": 1,
            "skill_count": 0,
            "viewer_role": "owner",
            "join_request_status": None,
            "created_at": now_iso,
            "updated_at": now_iso,
        }

    def list_my_groups(self, *, user_id: str, keyword: str | None) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            stmt = (
                select(skill_groups, skill_group_members.c.role.label("viewer_role"))
                .join(skill_group_members, skill_groups.c.group_id == skill_group_members.c.group_id)
                .where(skill_group_members.c.user_id == user_id)
            )
            if keyword:
                kw = f"%{keyword.lower()}%"
                stmt = stmt.where(
                    or_(
                        func.lower(skill_groups.c.name).like(kw),
                        func.lower(skill_groups.c.description).like(kw),
                    )
                )
            rows = conn.execute(stmt.order_by(skill_groups.c.updated_at.desc())).mappings().all()
            return [
                {
                    "group_id": r["group_id"],
                    "name": r["name"],
                    "description": r["description"],
                    "owner_user_id": r["owner_user_id"],
                    "visibility": r["visibility"],
                    "member_count": int(r["member_count"]),
                    "skill_count": int(r["skill_count"]),
                    "viewer_role": r["viewer_role"],
                    "join_request_status": None,
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ]

    def discover_groups(self, *, user_id: str, keyword: str | None) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            stmt = select(skill_groups).where(skill_groups.c.visibility == "listed")
            if keyword:
                kw = f"%{keyword.lower()}%"
                stmt = stmt.where(
                    or_(
                        func.lower(skill_groups.c.name).like(kw),
                        func.lower(skill_groups.c.description).like(kw),
                    )
                )
            groups_rows = conn.execute(stmt.order_by(skill_groups.c.member_count.desc())).mappings().all()
            gids = [g["group_id"] for g in groups_rows]
            roles: dict[str, str] = {}
            requests: dict[str, str] = {}
            if gids:
                for m in conn.execute(
                    select(skill_group_members.c.group_id, skill_group_members.c.role).where(
                        skill_group_members.c.group_id.in_(gids),
                        skill_group_members.c.user_id == user_id,
                    )
                ):
                    roles[m[0]] = m[1]
                for jr in conn.execute(
                    select(skill_group_join_requests.c.group_id, skill_group_join_requests.c.status)
                    .where(
                        skill_group_join_requests.c.group_id.in_(gids),
                        skill_group_join_requests.c.user_id == user_id,
                    )
                    .order_by(skill_group_join_requests.c.updated_at.asc())
                ):
                    requests[jr[0]] = jr[1]
            return [
                {
                    "group_id": g["group_id"],
                    "name": g["name"],
                    "description": g["description"],
                    "owner_user_id": g["owner_user_id"],
                    "visibility": g["visibility"],
                    "member_count": int(g["member_count"]),
                    "skill_count": int(g["skill_count"]),
                    "viewer_role": roles.get(g["group_id"]),
                    "join_request_status": requests.get(g["group_id"]),
                    "created_at": g["created_at"],
                    "updated_at": g["updated_at"],
                }
                for g in groups_rows
            ]

    def list_grantable_skills(
        self, *, owner_user_id: str, group_id: str, keyword: str | None
    ) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            stmt = select(skill_assets).where(skill_assets.c.owner_user_id == owner_user_id)
            if keyword:
                kw = f"%{keyword.lower()}%"
                stmt = stmt.where(
                    or_(
                        func.lower(skill_assets.c.name).like(kw),
                        func.lower(skill_assets.c.display_name).like(kw),
                    )
                )
            assets = conn.execute(stmt.order_by(skill_assets.c.updated_at.desc())).mappings().all()
            grant_status = {
                row[0]: row[1]
                for row in conn.execute(
                    select(skill_group_grants.c.skill_id, skill_group_grants.c.status).where(
                        skill_group_grants.c.group_id == group_id
                    )
                )
            }
            return [
                {
                    "skill_id": item["skill_id"],
                    "name": item["name"],
                    "display_name": item["display_name"],
                    "visibility": item["visibility"],
                    "latest_version": item["latest_version"],
                    "grant_status": grant_status.get(item["skill_id"]),
                }
                for item in assets
            ]

    def get_group(self, *, group_id: str, viewer_user_id: str) -> dict[str, Any] | None:
        with self._engine.connect() as conn:
            g = (
                conn.execute(select(skill_groups).where(skill_groups.c.group_id == group_id))
                .mappings()
                .one_or_none()
            )
            if g is None:
                return None
            role = conn.scalar(
                select(skill_group_members.c.role).where(
                    skill_group_members.c.group_id == group_id,
                    skill_group_members.c.user_id == viewer_user_id,
                )
            )
            if g["visibility"] == "private" and role is None:
                return None
            req_status = (
                conn.scalars(
                    select(skill_group_join_requests.c.status)
                    .where(
                        skill_group_join_requests.c.group_id == group_id,
                        skill_group_join_requests.c.user_id == viewer_user_id,
                    )
                    .order_by(skill_group_join_requests.c.updated_at.desc())
                ).first()
                if role is None
                else None
            )
            return {
                "group_id": g["group_id"],
                "name": g["name"],
                "description": g["description"],
                "owner_user_id": g["owner_user_id"],
                "visibility": g["visibility"],
                "member_count": int(g["member_count"]),
                "skill_count": int(g["skill_count"]),
                "viewer_role": role,
                "join_request_status": req_status,
                "created_at": g["created_at"],
                "updated_at": g["updated_at"],
            }

    def update_group(
        self, *, group_id: str, owner_user_id: str, updates: dict[str, Any], now_iso: str
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            self._require_group_owner(conn, group_id, owner_user_id)
            conn.execute(
                skill_groups.update()
                .where(skill_groups.c.group_id == group_id)
                .values(**updates, updated_at=now_iso)
            )
        detail = self.get_group(group_id=group_id, viewer_user_id=owner_user_id)
        assert detail is not None
        return detail

    def delete_group(self, *, group_id: str, owner_user_id: str) -> dict[str, Any]:
        with self._engine.begin() as conn:
            self._require_group_owner(conn, group_id, owner_user_id)
            # 严禁外键级联删除：解散群组必须在同事务内先显式清理技能与 Tool 的群组授权从表
            conn.execute(delete(tool_group_grants).where(tool_group_grants.c.group_id == group_id))
            conn.execute(delete(skill_group_grants).where(skill_group_grants.c.group_id == group_id))
            conn.execute(delete(skill_group_join_requests).where(skill_group_join_requests.c.group_id == group_id))
            conn.execute(delete(skill_group_members).where(skill_group_members.c.group_id == group_id))
            conn.execute(delete(skill_groups).where(skill_groups.c.group_id == group_id))
        return {"group_id": group_id, "deleted": True}

    def list_group_members(self, *, group_id: str, viewer_user_id: str) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            is_member = conn.scalar(
                select(skill_group_members.c.user_id).where(
                    skill_group_members.c.group_id == group_id,
                    skill_group_members.c.user_id == viewer_user_id,
                )
            )
            if is_member is None:
                raise SkillDomainError(403, "仅群组成员可查看成员名单", error_code="GROUP_ACCESS_DENIED")
            rows = (
                conn.execute(
                    select(skill_group_members)
                    .where(skill_group_members.c.group_id == group_id)
                    .order_by(skill_group_members.c.role.desc(), skill_group_members.c.created_at)
                )
                .mappings()
                .all()
            )
            return [dict(r) for r in rows]

    def upsert_group_member(
        self,
        *,
        group_id: str,
        actor_user_id: str,
        target_user_id: str,
        role: str,
        now_iso: str,
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            self._require_group_owner(conn, group_id, actor_user_id)
            existing = conn.scalar(
                select(skill_group_members.c.user_id).where(
                    skill_group_members.c.group_id == group_id,
                    skill_group_members.c.user_id == target_user_id,
                )
            )
            if existing is None:
                conn.execute(
                    skill_group_members.insert().values(
                        group_id=group_id,
                        user_id=target_user_id,
                        role=role,
                        created_at=now_iso,
                        updated_at=now_iso,
                    )
                )
            else:
                conn.execute(
                    skill_group_members.update()
                    .where(
                        skill_group_members.c.group_id == group_id,
                        skill_group_members.c.user_id == target_user_id,
                    )
                    .values(role=role, updated_at=now_iso)
                )
            # 若存在该成员尚未处理的入群申请，一并收敛为 approved
            conn.execute(
                skill_group_join_requests.update()
                .where(
                    skill_group_join_requests.c.group_id == group_id,
                    skill_group_join_requests.c.user_id == target_user_id,
                    skill_group_join_requests.c.status == "pending",
                )
                .values(status="approved", operator_user_id=actor_user_id, updated_at=now_iso)
            )
            self._recount_group_members_tx(conn, group_id)
        return {"group_id": group_id, "user_id": target_user_id, "role": role}

    def remove_group_member(
        self, *, group_id: str, actor_user_id: str, target_user_id: str
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            group = (
                conn.execute(
                    select(skill_groups).where(skill_groups.c.group_id == group_id).with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if group is None:
                raise SkillDomainError(404, "群组不存在")
            actor_role = conn.scalar(
                select(skill_group_members.c.role).where(
                    skill_group_members.c.group_id == group_id,
                    skill_group_members.c.user_id == actor_user_id,
                )
            )
            if actor_user_id != target_user_id and actor_role != "owner":
                raise SkillDomainError(403, "仅群主或本人可移除成员")

            target_role = conn.scalar(
                select(skill_group_members.c.role).where(
                    skill_group_members.c.group_id == group_id,
                    skill_group_members.c.user_id == target_user_id,
                )
            )
            if target_role is None:
                return {"group_id": group_id, "user_id": target_user_id, "removed": False}

            if target_role == "owner":
                owner_count = (
                    conn.scalar(
                        select(func.count())
                        .select_from(skill_group_members)
                        .where(
                            skill_group_members.c.group_id == group_id,
                            skill_group_members.c.role == "owner",
                        )
                    )
                    or 0
                )
                if owner_count <= 1:
                    raise SkillDomainError(422, "群组必须至少保留一名群主，不可直接退出或移除最后群主")

            conn.execute(
                delete(skill_group_members).where(
                    skill_group_members.c.group_id == group_id,
                    skill_group_members.c.user_id == target_user_id,
                )
            )
            self._recount_group_members_tx(conn, group_id)
        return {"group_id": group_id, "user_id": target_user_id, "removed": True}

    def create_join_request(
        self, *, group_id: str, user_id: str, message: str, now_iso: str
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            group = (
                conn.execute(select(skill_groups).where(skill_groups.c.group_id == group_id))
                .mappings()
                .one_or_none()
            )
            if group is None or group["visibility"] != "listed":
                raise SkillDomainError(404, "群组不存在或未公开招募成员")
            already_member = conn.scalar(
                select(skill_group_members.c.user_id).where(
                    skill_group_members.c.group_id == group_id,
                    skill_group_members.c.user_id == user_id,
                )
            )
            if already_member is not None:
                raise SkillDomainError(409, "您已是该群组成员")
            pending = (
                conn.execute(
                    select(skill_group_join_requests).where(
                        skill_group_join_requests.c.group_id == group_id,
                        skill_group_join_requests.c.user_id == user_id,
                        skill_group_join_requests.c.status == "pending",
                    )
                )
                .mappings()
                .one_or_none()
            )
            if pending is not None:
                return dict(pending)

            request_id = uuid4().hex[:24]
            row = {
                "request_id": request_id,
                "group_id": group_id,
                "user_id": user_id,
                "message": message,
                "status": "pending",
                "operator_user_id": None,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            conn.execute(skill_group_join_requests.insert().values(**row))
            return row

    def list_join_requests(
        self, *, group_id: str, owner_user_id: str, status: str | None
    ) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            self._require_group_owner(conn, group_id, owner_user_id)
            stmt = select(skill_group_join_requests).where(
                skill_group_join_requests.c.group_id == group_id
            )
            if status:
                stmt = stmt.where(skill_group_join_requests.c.status == status)
            rows = (
                conn.execute(stmt.order_by(skill_group_join_requests.c.created_at.desc()))
                .mappings()
                .all()
            )
            return [dict(r) for r in rows]

    def decide_join_request(
        self,
        *,
        group_id: str,
        request_id: str,
        owner_user_id: str,
        status: str,
        now_iso: str,
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            self._require_group_owner(conn, group_id, owner_user_id)
            req = (
                conn.execute(
                    select(skill_group_join_requests)
                    .where(
                        skill_group_join_requests.c.group_id == group_id,
                        skill_group_join_requests.c.request_id == request_id,
                    )
                    .with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if req is None:
                raise SkillDomainError(404, "入群申请不存在")
            conn.execute(
                skill_group_join_requests.update()
                .where(skill_group_join_requests.c.request_id == request_id)
                .values(status=status, operator_user_id=owner_user_id, updated_at=now_iso)
            )
            if status == "approved":
                member_exists = conn.scalar(
                    select(skill_group_members.c.user_id).where(
                        skill_group_members.c.group_id == group_id,
                        skill_group_members.c.user_id == req["user_id"],
                    )
                )
                if member_exists is None:
                    conn.execute(
                        skill_group_members.insert().values(
                            group_id=group_id,
                            user_id=req["user_id"],
                            role="member",
                            created_at=now_iso,
                            updated_at=now_iso,
                        )
                    )
                self._recount_group_members_tx(conn, group_id)
            return {
                **dict(req),
                "status": status,
                "operator_user_id": owner_user_id,
                "updated_at": now_iso,
            }

    def list_group_grants(
        self, *, group_id: str, viewer_user_id: str, status: str | None
    ) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            group = (
                conn.execute(select(skill_groups).where(skill_groups.c.group_id == group_id))
                .mappings()
                .one_or_none()
            )
            if group is None:
                raise SkillDomainError(404, "群组不存在")
            role = conn.scalar(
                select(skill_group_members.c.role).where(
                    skill_group_members.c.group_id == group_id,
                    skill_group_members.c.user_id == viewer_user_id,
                )
            )
            if group["visibility"] == "private" and role is None:
                raise SkillDomainError(404, "群组不存在")

            target_status = status if (status and role == "owner") else "approved"
            rows = (
                conn.execute(
                    select(
                        skill_group_grants,
                        skill_assets.c.name,
                        skill_assets.c.display_name,
                        skill_assets.c.owner_user_id,
                        skill_assets.c.visibility,
                        skill_assets.c.latest_version,
                    )
                    .join(skill_assets, skill_group_grants.c.skill_id == skill_assets.c.skill_id)
                    .where(
                        skill_group_grants.c.group_id == group_id,
                        skill_group_grants.c.status == target_status,
                    )
                    .order_by(skill_group_grants.c.updated_at.desc())
                )
                .mappings()
                .all()
            )
            return [dict(r) for r in rows]

    def grant_skill_to_group(
        self, *, group_id: str, skill_id: str, actor_user_id: str, now_iso: str
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            group = (
                conn.execute(
                    select(skill_groups).where(skill_groups.c.group_id == group_id).with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if group is None:
                raise SkillDomainError(404, "群组不存在")
            self._assert_skill_owned(conn, skill_id, actor_user_id)
            actor_role = conn.scalar(
                select(skill_group_members.c.role).where(
                    skill_group_members.c.group_id == group_id,
                    skill_group_members.c.user_id == actor_user_id,
                )
            )
            # 群主给自己管理的群组共享名下技能直接生效，无需自审批；非群主提交为待群主审批
            next_status = "approved" if actor_role == "owner" else "pending"
            operator = actor_user_id if next_status == "approved" else None
            existing = (
                conn.execute(
                    select(skill_group_grants).where(
                        skill_group_grants.c.group_id == group_id,
                        skill_group_grants.c.skill_id == skill_id,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if existing is None:
                conn.execute(
                    skill_group_grants.insert().values(
                        group_id=group_id,
                        skill_id=skill_id,
                        status=next_status,
                        requested_by_user_id=actor_user_id,
                        operator_user_id=operator,
                        created_at=now_iso,
                        updated_at=now_iso,
                    )
                )
            else:
                conn.execute(
                    skill_group_grants.update()
                    .where(
                        skill_group_grants.c.group_id == group_id,
                        skill_group_grants.c.skill_id == skill_id,
                    )
                    .values(
                        status=next_status,
                        requested_by_user_id=actor_user_id,
                        operator_user_id=operator,
                        updated_at=now_iso,
                    )
                )
            self._recount_group_skills_tx(conn, group_id)
            return {
                "group_id": group_id,
                "skill_id": skill_id,
                "status": next_status,
                "requested_by_user_id": actor_user_id,
                "operator_user_id": operator,
                "updated_at": now_iso,
            }

    def decide_group_grant(
        self,
        *,
        group_id: str,
        skill_id: str,
        owner_user_id: str,
        status: str,
        now_iso: str,
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            self._require_group_owner(conn, group_id, owner_user_id)
            res = conn.execute(
                skill_group_grants.update()
                .where(
                    skill_group_grants.c.group_id == group_id,
                    skill_group_grants.c.skill_id == skill_id,
                )
                .values(status=status, operator_user_id=owner_user_id, updated_at=now_iso)
            )
            if not res.rowcount:
                raise SkillDomainError(404, "群组技能授权记录不存在")
            self._recount_group_skills_tx(conn, group_id)
            return {
                "group_id": group_id,
                "skill_id": skill_id,
                "status": status,
                "operator_user_id": owner_user_id,
                "updated_at": now_iso,
            }

    def revoke_skill_from_group(
        self, *, group_id: str, skill_id: str, actor_user_id: str
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            group = (
                conn.execute(
                    select(skill_groups).where(skill_groups.c.group_id == group_id).with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if group is None:
                raise SkillDomainError(404, "群组不存在")
            role = conn.scalar(
                select(skill_group_members.c.role).where(
                    skill_group_members.c.group_id == group_id,
                    skill_group_members.c.user_id == actor_user_id,
                )
            )
            skill_owner = conn.scalar(
                select(skill_assets.c.owner_user_id).where(skill_assets.c.skill_id == skill_id)
            )
            if role != "owner" and skill_owner != actor_user_id:
                raise SkillDomainError(403, "仅群主或技能作者可撤销群组共享授权")
            conn.execute(
                delete(skill_group_grants).where(
                    skill_group_grants.c.group_id == group_id,
                    skill_group_grants.c.skill_id == skill_id,
                )
            )
            self._recount_group_skills_tx(conn, group_id)
            return {"group_id": group_id, "skill_id": skill_id, "revoked": True}

    # =========================================================================
    # HTTP API Tool 注册、脱敏查询、个人直授与群组 Tool 授权（v2）
    # =========================================================================

    def _has_tool_user_grant_expr(self, viewer_user_id: str):
        return (
            select(tool_user_grants.c.tool_id)
            .where(
                tool_user_grants.c.tool_id == tool_assets.c.tool_id,
                tool_user_grants.c.grantee_user_id == viewer_user_id,
            )
            .exists()
        )

    def _has_tool_group_grant_expr(self, viewer_user_id: str):
        return (
            select(tool_group_grants.c.tool_id)
            .join(
                skill_group_members,
                skill_group_members.c.group_id == tool_group_grants.c.group_id,
            )
            .where(
                tool_group_grants.c.tool_id == tool_assets.c.tool_id,
                tool_group_grants.c.status == "approved",
                skill_group_members.c.user_id == viewer_user_id,
            )
            .exists()
        )

    def _visible_tool_filter(self, viewer_user_id: str):
        return (tool_assets.c.owner_user_id == viewer_user_id) | (
            tool_assets.c.visibility != "private"
        )

    def _usable_tool_filter(self, viewer_user_id: str):
        return (
            (tool_assets.c.owner_user_id == viewer_user_id)
            | (tool_assets.c.visibility == "public")
            | (
                (tool_assets.c.visibility == "protected")
                & (
                    self._has_tool_user_grant_expr(viewer_user_id)
                    | self._has_tool_group_grant_expr(viewer_user_id)
                )
            )
        )

    def _serialize_masked_tool(self, row: Any, *, can_invoke: bool) -> dict[str, Any]:
        """构建公共端强制脱敏响应结构，列表与详情共用同一序列化契约。"""
        auth_headers = dict(row["auth_headers_json"] or {})
        auth_query = dict(row["auth_query_json"] or {})
        cat_id = str(row["category_id"] or DEFAULT_CATEGORY_ID)
        return {
            "tool_id": row["tool_id"],
            "owner_user_id": row["owner_user_id"],
            "name": row["name"],
            "display_name": row["display_name"],
            "description": row["description"],
            "category_id": cat_id,
            "category_name": category_label(cat_id),
            "tags": list(row["tags_json"] or []),
            "visibility": row["visibility"],
            "status": row["status"],
            "http_method": row["http_method"],
            "url_template": row["url_template"],
            "parameters_schema_json": dict(row["parameters_schema_json"] or {}),
            "param_bindings_json": dict(row["param_bindings_json"] or {}),
            "static_headers_json": dict(row["static_headers_json"] or {}),
            "auth_headers_masked": mask_auth_kv(auth_headers),
            "auth_query_masked": mask_auth_kv(auth_query),
            "auth_header_keys": list(auth_headers.keys()),
            "auth_query_keys": list(auth_query.keys()),
            "side_effect": row["side_effect"],
            "require_confirmation": bool(row["require_confirmation"]),
            "idempotent": bool(row["idempotent"]),
            "timeout_seconds": float(row["timeout_seconds"]),
            "max_response_bytes": int(row["max_response_bytes"]),
            "can_invoke": bool(can_invoke),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _assert_tool_owned(
        self, conn: Any, tool_id: str, actor_user_id: str, *, for_update: bool = False
    ):
        """校验 Tool 作者管理权：不存在或他人私有工具返回 404，他人公开/受保护工具返回 403。"""
        stmt = select(tool_assets).where(tool_assets.c.tool_id == tool_id)
        if for_update:
            stmt = stmt.with_for_update()
        row = conn.execute(stmt).mappings().one_or_none()
        if row is None or (row["visibility"] == "private" and row["owner_user_id"] != actor_user_id):
            raise SkillDomainError(404, "Tool 不存在", error_code="TOOL_NOT_FOUND")
        if row["owner_user_id"] != actor_user_id:
            raise SkillDomainError(403, "仅 Tool 作者可执行此操作", error_code="TOOL_OWNER_REQUIRED")
        return row

    def create_tool(
        self,
        *,
        owner_user_id: str,
        spec: ValidatedToolSpec,
        now_iso: str,
    ) -> dict[str, Any]:
        tool_id = f"tool_{uuid4().hex[:16]}"
        values = {
            "tool_id": tool_id,
            "owner_user_id": owner_user_id,
            "name": spec.name,
            "display_name": spec.display_name,
            "description": spec.description,
            "category_id": spec.category_id,
            "tags_json": spec.tags,
            "visibility": spec.visibility,
            "status": spec.status,
            "http_method": spec.http_method,
            "url_template": spec.url_template,
            "parameters_schema_json": spec.parameters_schema_json,
            "param_bindings_json": spec.param_bindings_json,
            "static_headers_json": spec.static_headers_json,
            "auth_headers_json": spec.auth_headers_json,
            "auth_query_json": spec.auth_query_json,
            "side_effect": spec.side_effect,
            "require_confirmation": spec.require_confirmation,
            "idempotent": spec.idempotent,
            "timeout_seconds": spec.timeout_seconds,
            "max_response_bytes": spec.max_response_bytes,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        try:
            with self._engine.begin() as conn:
                existing = conn.scalar(
                    select(tool_assets.c.tool_id).where(
                        tool_assets.c.owner_user_id == owner_user_id,
                        tool_assets.c.name == spec.name,
                    )
                )
                if existing is not None:
                    raise SkillDomainError(
                        409,
                        f"您名下已存在名为 {spec.name} 的 Tool",
                        error_code="TOOL_NAME_CONFLICT",
                    )
                conn.execute(tool_assets.insert().values(**values))
        except IntegrityError as err:
            raise SkillDomainError(
                409,
                f"您名下已存在名为 {spec.name} 的 Tool",
                error_code="TOOL_NAME_CONFLICT",
            ) from err
        return self._serialize_masked_tool(values, can_invoke=spec.status == "active")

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
        with self._engine.connect() as conn:
            stmt = select(
                tool_assets,
                self._has_tool_user_grant_expr(viewer_user_id).label("has_user_grant"),
                self._has_tool_group_grant_expr(viewer_user_id).label("has_group_grant"),
            )
            conditions: list[Any] = [self._visible_tool_filter(viewer_user_id)]

            if scope == "mine":
                conditions.append(tool_assets.c.owner_user_id == viewer_user_id)
            elif scope == "usable":
                conditions.append(self._usable_tool_filter(viewer_user_id))
            elif scope == "group" and group_id:
                group_row = (
                    conn.execute(select(skill_groups).where(skill_groups.c.group_id == group_id))
                    .mappings()
                    .one_or_none()
                )
                is_member = (
                    conn.scalar(
                        select(skill_group_members.c.user_id).where(
                            skill_group_members.c.group_id == group_id,
                            skill_group_members.c.user_id == viewer_user_id,
                        )
                    )
                    is not None
                )
                if group_row is None or (group_row["visibility"] == "private" and not is_member):
                    raise SkillDomainError(404, "群组不存在", error_code="GROUP_NOT_FOUND")
                stmt = stmt.join(
                    tool_group_grants,
                    and_(
                        tool_group_grants.c.tool_id == tool_assets.c.tool_id,
                        tool_group_grants.c.group_id == group_id,
                        tool_group_grants.c.status == "approved",
                    ),
                )

            if category_id:
                conditions.append(tool_assets.c.category_id == category_id)
            if visibility:
                conditions.append(tool_assets.c.visibility == visibility)
            if status:
                conditions.append(tool_assets.c.status == status)
            if side_effect:
                conditions.append(tool_assets.c.side_effect == side_effect)
            if search_keyword:
                kw = f"%{search_keyword.lower()}%"
                conditions.append(
                    or_(
                        func.lower(tool_assets.c.name).like(kw),
                        func.lower(tool_assets.c.display_name).like(kw),
                        func.lower(tool_assets.c.description).like(kw),
                        func.lower(tool_assets.c.url_template).like(kw),
                    )
                )

            rows = (
                conn.execute(
                    stmt.where(*conditions).order_by(
                        tool_assets.c.updated_at.desc(),
                        tool_assets.c.created_at.desc(),
                        tool_assets.c.tool_id.asc(),
                    )
                )
                .mappings()
                .all()
            )
            if tag:
                rows = [
                    row
                    for row in rows
                    if any(str(item).lower() == tag for item in (row["tags_json"] or []))
                ]
            total = len(rows)
            start = (page - 1) * page_size
            paged = rows[start : start + page_size]

            items: list[dict[str, Any]] = []
            for row in paged:
                decision = evaluate_tool_access(
                    owner_user_id=row["owner_user_id"],
                    visibility=row["visibility"],
                    viewer_user_id=viewer_user_id,
                    has_direct_grant=bool(row["has_user_grant"]),
                    has_group_grant=bool(row["has_group_grant"]),
                )
                items.append(
                    self._serialize_masked_tool(
                        row,
                        can_invoke=bool(decision.can_invoke and row["status"] == "active"),
                    )
                )

            return {
                "items": items,
                "total": total,
                "page": page,
                "page_size": page_size,
            }

    def list_tool_categories_with_counts(self, *, viewer_user_id: str) -> list[dict[str, Any]]:
        """按当前用户可见 Tool 动态聚合分类计数（严格过滤他人私有工具）。"""
        with self._engine.connect() as conn:
            rows = conn.execute(
                select(tool_assets.c.category_id, func.count().label("cnt"))
                .where(self._visible_tool_filter(viewer_user_id))
                .group_by(tool_assets.c.category_id)
            ).all()
            items = [
                {
                    "category_id": str(cid),
                    "category_name": category_label(str(cid)),
                    "count": int(cnt),
                }
                for cid, cnt in rows
                if int(cnt) > 0
            ]
            items.sort(key=lambda item: (-item["count"], item["category_name"]))
            return items

    def get_tool(self, *, tool_id: str, viewer_user_id: str) -> dict[str, Any] | None:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(
                        tool_assets,
                        self._has_tool_user_grant_expr(viewer_user_id).label("has_user_grant"),
                        self._has_tool_group_grant_expr(viewer_user_id).label("has_group_grant"),
                    ).where(
                        tool_assets.c.tool_id == tool_id,
                        self._visible_tool_filter(viewer_user_id),
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            decision = evaluate_tool_access(
                owner_user_id=row["owner_user_id"],
                visibility=row["visibility"],
                viewer_user_id=viewer_user_id,
                has_direct_grant=bool(row["has_user_grant"]),
                has_group_grant=bool(row["has_group_grant"]),
            )
            return self._serialize_masked_tool(
                row,
                can_invoke=bool(decision.can_invoke and row["status"] == "active"),
            )

    def update_tool(
        self,
        *,
        tool_id: str,
        actor_user_id: str,
        merge_and_validate: Callable[[dict[str, Any]], ValidatedToolSpec],
        now_iso: str,
    ) -> dict[str, Any]:
        try:
            with self._engine.begin() as conn:
                existing = self._assert_tool_owned(conn, tool_id, actor_user_id, for_update=True)
                spec = merge_and_validate(dict(existing))
                if spec.name != existing["name"]:
                    dup = conn.scalar(
                        select(tool_assets.c.tool_id).where(
                            tool_assets.c.owner_user_id == existing["owner_user_id"],
                            tool_assets.c.name == spec.name,
                            tool_assets.c.tool_id != tool_id,
                        )
                    )
                    if dup is not None:
                        raise SkillDomainError(
                            409,
                            f"您名下已存在名为 {spec.name} 的 Tool",
                            error_code="TOOL_NAME_CONFLICT",
                        )

                updates = {
                    "name": spec.name,
                    "display_name": spec.display_name,
                    "description": spec.description,
                    "category_id": spec.category_id,
                    "tags_json": spec.tags,
                    "visibility": spec.visibility,
                    "status": spec.status,
                    "http_method": spec.http_method,
                    "url_template": spec.url_template,
                    "parameters_schema_json": spec.parameters_schema_json,
                    "param_bindings_json": spec.param_bindings_json,
                    "static_headers_json": spec.static_headers_json,
                    "auth_headers_json": spec.auth_headers_json,
                    "auth_query_json": spec.auth_query_json,
                    "side_effect": spec.side_effect,
                    "require_confirmation": spec.require_confirmation,
                    "idempotent": spec.idempotent,
                    "timeout_seconds": spec.timeout_seconds,
                    "max_response_bytes": spec.max_response_bytes,
                    "updated_at": now_iso,
                }
                conn.execute(
                    tool_assets.update()
                    .where(tool_assets.c.tool_id == tool_id)
                    .values(**updates)
                )
                merged_row = {**dict(existing), **updates}
                return self._serialize_masked_tool(
                    merged_row,
                    can_invoke=spec.status == "active",
                )
        except IntegrityError as err:
            raise SkillDomainError(
                409,
                "Tool 名称与名下已有 Tool 冲突",
                error_code="TOOL_NAME_CONFLICT",
            ) from err

    def delete_tool(self, *, tool_id: str, actor_user_id: str) -> dict[str, Any]:
        with self._engine.begin() as conn:
            self._assert_tool_owned(conn, tool_id, actor_user_id, for_update=True)
            # 严禁外键级联删除：必须按从属依赖顺序先删个人直授与群组授权，再删 tool_assets 主表
            conn.execute(delete(tool_user_grants).where(tool_user_grants.c.tool_id == tool_id))
            conn.execute(delete(tool_group_grants).where(tool_group_grants.c.tool_id == tool_id))
            conn.execute(delete(tool_assets).where(tool_assets.c.tool_id == tool_id))
        return {"deleted": True, "tool_id": tool_id}

    def get_tool_for_runtime(self, *, tool_id: str, viewer_user_id: str) -> dict[str, Any] | None:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(
                        tool_assets,
                        self._has_tool_user_grant_expr(viewer_user_id).label("has_user_grant"),
                        self._has_tool_group_grant_expr(viewer_user_id).label("has_group_grant"),
                    ).where(tool_assets.c.tool_id == tool_id)
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return None
            decision = evaluate_tool_access(
                owner_user_id=row["owner_user_id"],
                visibility=row["visibility"],
                viewer_user_id=viewer_user_id,
                has_direct_grant=bool(row["has_user_grant"]),
                has_group_grant=bool(row["has_group_grant"]),
            )
            if not decision.visible:
                return None
            return {
                "has_access": decision.can_invoke,
                "status": row["status"],
                "spec": {
                    "tool_id": row["tool_id"],
                    "owner_user_id": row["owner_user_id"],
                    "name": row["name"],
                    "display_name": row["display_name"],
                    "description": row["description"],
                    "status": row["status"],
                    "http_method": row["http_method"],
                    "url_template": row["url_template"],
                    "parameters_schema_json": dict(row["parameters_schema_json"] or {}),
                    "param_bindings_json": dict(row["param_bindings_json"] or {}),
                    "static_headers_json": dict(row["static_headers_json"] or {}),
                    "auth_headers_json": dict(row["auth_headers_json"] or {}),
                    "auth_query_json": dict(row["auth_query_json"] or {}),
                    "side_effect": row["side_effect"],
                    "require_confirmation": bool(row["require_confirmation"]),
                    "idempotent": bool(row["idempotent"]),
                    "timeout_seconds": float(row["timeout_seconds"]),
                    "max_response_bytes": int(row["max_response_bytes"]),
                },
            }

    def list_tool_user_grants(self, *, tool_id: str, owner_user_id: str) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            self._assert_tool_owned(conn, tool_id, owner_user_id)
            rows = (
                conn.execute(
                    select(
                        tool_user_grants.c.grantee_user_id,
                        tool_user_grants.c.granted_by_user_id,
                        tool_user_grants.c.created_at,
                    )
                    .where(tool_user_grants.c.tool_id == tool_id)
                    .order_by(tool_user_grants.c.created_at.asc(), tool_user_grants.c.grantee_user_id.asc())
                )
                .mappings()
                .all()
            )
            return [dict(r) for r in rows]

    def put_tool_user_grant(
        self,
        *,
        tool_id: str,
        owner_user_id: str,
        grantee_user_id: str,
        now_iso: str,
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            tool_row = self._assert_tool_owned(conn, tool_id, owner_user_id, for_update=True)
            if tool_row["visibility"] != "protected":
                raise SkillDomainError(
                    422,
                    "仅 visibility=protected 的 Tool 支持授予个人直授权限",
                    error_code="TOOL_NOT_PROTECTED",
                )
            existing = (
                conn.execute(
                    select(tool_user_grants).where(
                        tool_user_grants.c.tool_id == tool_id,
                        tool_user_grants.c.grantee_user_id == grantee_user_id,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if existing is None:
                conn.execute(
                    tool_user_grants.insert().values(
                        tool_id=tool_id,
                        grantee_user_id=grantee_user_id,
                        granted_by_user_id=owner_user_id,
                        created_at=now_iso,
                    )
                )
                return {
                    "tool_id": tool_id,
                    "grantee_user_id": grantee_user_id,
                    "granted_by_user_id": owner_user_id,
                    "created_at": now_iso,
                }
            return dict(existing)

    def delete_tool_user_grant(
        self,
        *,
        tool_id: str,
        owner_user_id: str,
        grantee_user_id: str,
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            self._assert_tool_owned(conn, tool_id, owner_user_id, for_update=True)
            conn.execute(
                delete(tool_user_grants).where(
                    tool_user_grants.c.tool_id == tool_id,
                    tool_user_grants.c.grantee_user_id == grantee_user_id,
                )
            )
            return {
                "tool_id": tool_id,
                "grantee_user_id": grantee_user_id,
                "revoked": True,
            }

    def list_group_tool_grants(
        self, *, group_id: str, viewer_user_id: str, status: str | None
    ) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            group = (
                conn.execute(select(skill_groups).where(skill_groups.c.group_id == group_id))
                .mappings()
                .one_or_none()
            )
            if group is None:
                raise SkillDomainError(404, "群组不存在", error_code="GROUP_NOT_FOUND")
            role = conn.scalar(
                select(skill_group_members.c.role).where(
                    skill_group_members.c.group_id == group_id,
                    skill_group_members.c.user_id == viewer_user_id,
                )
            )
            if group["visibility"] == "private" and role is None:
                raise SkillDomainError(404, "群组不存在", error_code="GROUP_NOT_FOUND")
            if role is None:
                raise SkillDomainError(403, "仅群组成员可查看群组 Tool 授权列表", error_code="GROUP_ACCESS_DENIED")

            # 非群主仅能查看已批准项，避免越权窥探待审批申请或被拒历史
            target_status = status if (status and role == "owner") else "approved"
            rows = (
                conn.execute(
                    select(
                        tool_group_grants,
                        tool_assets.c.name,
                        tool_assets.c.display_name,
                        tool_assets.c.owner_user_id,
                        tool_assets.c.visibility,
                        tool_assets.c.status.label("tool_status"),
                        tool_assets.c.http_method,
                        tool_assets.c.side_effect,
                    )
                    .join(tool_assets, tool_group_grants.c.tool_id == tool_assets.c.tool_id)
                    .where(
                        tool_group_grants.c.group_id == group_id,
                        tool_group_grants.c.status == target_status,
                        self._visible_tool_filter(viewer_user_id),
                    )
                    .order_by(tool_group_grants.c.updated_at.desc())
                )
                .mappings()
                .all()
            )
            return [dict(r) for r in rows]

    def grant_tool_to_group(
        self,
        *,
        group_id: str,
        tool_id: str,
        actor_user_id: str,
        now_iso: str,
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            group = (
                conn.execute(
                    select(skill_groups).where(skill_groups.c.group_id == group_id).with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if group is None:
                raise SkillDomainError(404, "群组不存在", error_code="GROUP_NOT_FOUND")
            actor_role = conn.scalar(
                select(skill_group_members.c.role).where(
                    skill_group_members.c.group_id == group_id,
                    skill_group_members.c.user_id == actor_user_id,
                )
            )
            if group["visibility"] == "private" and actor_role is None:
                raise SkillDomainError(404, "群组不存在", error_code="GROUP_NOT_FOUND")

            tool_row = self._assert_tool_owned(conn, tool_id, actor_user_id, for_update=True)
            if tool_row["visibility"] == "private":
                raise SkillDomainError(
                    422,
                    "私有 Tool 不可授权给群组，请先将可见性调整为 protected 或 public",
                    error_code="PRIVATE_TOOL_GROUP_FORBIDDEN",
                )

            existing = (
                conn.execute(
                    select(tool_group_grants).where(
                        tool_group_grants.c.group_id == group_id,
                        tool_group_grants.c.tool_id == tool_id,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None and existing["status"] in {"pending", "approved"}:
                raise SkillDomainError(
                    409,
                    "该 Tool 已向目标群组提交过授权申请或已获批准",
                    error_code="TOOL_GROUP_GRANT_CONFLICT",
                )

            # 群主向自己管理的群组授权名下 Tool 直接生效；非群主提交则置为 pending 待群主审批
            next_status = "approved" if actor_role == "owner" else "pending"
            decided_by = actor_user_id if next_status == "approved" else None
            if existing is None:
                conn.execute(
                    tool_group_grants.insert().values(
                        tool_id=tool_id,
                        group_id=group_id,
                        status=next_status,
                        requested_by_user_id=actor_user_id,
                        decided_by_user_id=decided_by,
                        created_at=now_iso,
                        updated_at=now_iso,
                    )
                )
            else:
                conn.execute(
                    tool_group_grants.update()
                    .where(
                        tool_group_grants.c.group_id == group_id,
                        tool_group_grants.c.tool_id == tool_id,
                    )
                    .values(
                        status=next_status,
                        requested_by_user_id=actor_user_id,
                        decided_by_user_id=decided_by,
                        updated_at=now_iso,
                    )
                )
            return {
                "group_id": group_id,
                "tool_id": tool_id,
                "status": next_status,
                "requested_by_user_id": actor_user_id,
                "decided_by_user_id": decided_by,
                "updated_at": now_iso,
            }

    def decide_group_tool_grant(
        self,
        *,
        group_id: str,
        tool_id: str,
        owner_user_id: str,
        status: str,
        now_iso: str,
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            self._require_group_owner(conn, group_id, owner_user_id)
            res = conn.execute(
                tool_group_grants.update()
                .where(
                    tool_group_grants.c.group_id == group_id,
                    tool_group_grants.c.tool_id == tool_id,
                )
                .values(status=status, decided_by_user_id=owner_user_id, updated_at=now_iso)
            )
            if not res.rowcount:
                raise SkillDomainError(404, "群组 Tool 授权申请记录不存在", error_code="TOOL_GROUP_GRANT_NOT_FOUND")
            return {
                "group_id": group_id,
                "tool_id": tool_id,
                "status": status,
                "decided_by_user_id": owner_user_id,
                "updated_at": now_iso,
            }

    def revoke_tool_from_group(
        self, *, group_id: str, tool_id: str, actor_user_id: str
    ) -> dict[str, Any]:
        with self._engine.begin() as conn:
            group = (
                conn.execute(
                    select(skill_groups).where(skill_groups.c.group_id == group_id).with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if group is None:
                raise SkillDomainError(404, "群组不存在", error_code="GROUP_NOT_FOUND")
            role = conn.scalar(
                select(skill_group_members.c.role).where(
                    skill_group_members.c.group_id == group_id,
                    skill_group_members.c.user_id == actor_user_id,
                )
            )
            tool_owner = conn.scalar(
                select(tool_assets.c.owner_user_id).where(tool_assets.c.tool_id == tool_id)
            )
            if role != "owner" and tool_owner != actor_user_id:
                raise SkillDomainError(403, "仅群主或 Tool 作者可撤销群组共享授权", error_code="TOOL_REVOKE_DENIED")
            conn.execute(
                delete(tool_group_grants).where(
                    tool_group_grants.c.group_id == group_id,
                    tool_group_grants.c.tool_id == tool_id,
                )
            )
            return {"group_id": group_id, "tool_id": tool_id, "revoked": True}
