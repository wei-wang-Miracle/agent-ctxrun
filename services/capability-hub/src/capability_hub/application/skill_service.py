"""
模块定位：Skill Hub application 层 —— 技能目录、发布、预览、互动、授权与分发用例服务。
核心职责：协调技能包安全解析、MinIO 对象读写、PostgreSQL 账本事务以及基于统一权限裁决的目录与下载控制。
设计边界：所有对象存储网络 I/O（上传与读回）严格在数据库事务之外完成，防止长耗时 IO 锁死数据库。
协作关系：调用 `package_inspector.py` 与 `core/rules.py`，通过 `SkillHubRepositoryPort` 与 `ObjectStorePort` 落盘，
          由 `adapters/inbound/skills.py` 驱动。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import re
from typing import Any

from capability_hub.application.package_inspector import (
    MAX_PACKAGE_BYTES,
    inspect_archive_files,
    inspect_skill_package,
)
from capability_hub.application.ports import ObjectStorePort, SkillHubRepositoryPort
from capability_hub.core.categories import category_label, normalize_category_id
from capability_hub.core.domain import SkillDomainError
from capability_hub.core.rules import (
    RECENT_DOWNLOAD_WINDOW_DAYS,
    normalize_tags,
    validate_semver,
    validate_user_id,
)

_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_VALID_VISIBILITIES = frozenset({"public", "protected", "private"})
_VALID_SCOPES = frozenset({"market", "mine", "starred", "liked", "group"})
_VALID_SORT_FIELDS = frozenset(
    {"hot_score", "update_time", "install_count", "like_count", "star_count", "create_time"}
)


def _utc_now() -> tuple[str, int]:
    """生成统一 UTC ISO 时间戳及毫秒时间戳，保证账本与前端排序一致。"""
    now = datetime.now(timezone.utc)
    return now.isoformat(), int(now.timestamp() * 1000)


def _recent_cutoff_iso() -> str:
    """计算近 7 天热度窗口起点（UTC ISO）。"""
    cutoff = datetime.now(timezone.utc) - timedelta(days=RECENT_DOWNLOAD_WINDOW_DAYS)
    return cutoff.isoformat()


class SkillService:
    """
    功能：编排独立 Skill Hub 的全生命周期用例。
    作用：确保所有目录查询、文件预览、下载授权与计数更新都经过同一套权限、完整性与一致性门禁。
    """

    def __init__(self, repository: SkillHubRepositoryPort, object_store: ObjectStorePort) -> None:
        self._repo = repository
        self._store = object_store

    def health(self) -> dict[str, Any]:
        """检查数据库与对象存储探活状态。"""
        db_ok = self._repo.ping()
        storage_ok = self._store.ping()
        return {
            "status": "ok" if (db_ok and storage_ok) else "degraded",
            "database": db_ok,
            "object_store": storage_ok,
        }

    def list_skills(
        self,
        *,
        viewer_user_id: str,
        scope: str = "market",
        group_id: str | None = None,
        category_id: str | None = None,
        visibility: str | None = None,
        search_keyword: str | None = None,
        tags: str | None = None,
        tags_match: str = "all",
        order_by: str = "hot_score",
        desc: bool = True,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        """按市场、个人、收藏、点赞或群组视角分页检索可见技能。"""
        if scope not in _VALID_SCOPES:
            raise SkillDomainError(422, f"不支持的目录范围：{scope}")
        if order_by not in _VALID_SORT_FIELDS:
            raise SkillDomainError(422, f"不支持的排序字段：{order_by}")
        if tags_match not in {"all", "any"}:
            raise SkillDomainError(422, "tags_match 仅支持 all 或 any")
        if visibility is not None and visibility != "" and visibility not in _VALID_VISIBILITIES:
            raise SkillDomainError(422, f"不支持的可见性过滤值：{visibility}")
        if scope == "group" and not (group_id and group_id.strip()):
            raise SkillDomainError(422, "按群组浏览技能时必须提供 group_id")

        safe_page = max(1, page)
        safe_page_size = min(50, max(1, page_size))
        normalized_category = (
            normalize_category_id(category_id)
            if (category_id and category_id.strip() and category_id.strip().lower() != "all")
            else None
        )
        tag_list = normalize_tags(tags, max_count=12)

        return self._repo.list_skills(
            viewer_user_id=viewer_user_id,
            scope=scope,
            group_id=group_id.strip() if group_id else None,
            category_id=normalized_category,
            visibility=visibility.strip() if visibility else None,
            search_keyword=search_keyword.strip() if search_keyword else None,
            tags=tag_list,
            tags_match=tags_match,
            order_by=order_by,
            desc=desc,
            page=safe_page,
            page_size=safe_page_size,
        )

    def list_categories(self, *, viewer_user_id: str) -> list[dict[str, Any]]:
        """返回受控分类字典与当前用户可见数量统计。"""
        return self._repo.list_categories_with_counts(viewer_user_id=viewer_user_id)

    def list_tags(self, *, viewer_user_id: str, keyword: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """返回当前用户可见技能的聚合标签云。"""
        safe_limit = min(100, max(1, limit))
        return self._repo.list_tags(
            viewer_user_id=viewer_user_id,
            keyword=keyword.strip() if keyword else None,
            limit=safe_limit,
        )

    def publish_skill(
        self,
        *,
        owner_user_id: str,
        raw_bytes: bytes,
        version: str,
        visibility: str = "public",
        display_name: str | None = None,
        short_desc: str | None = None,
        category_id: str | None = None,
        tags: str | None = None,
        changelog: str | None = None,
        expected_sha256: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """
        功能：发布技能或追加新版本。
        作用：执行三段式安全发布——先验包与摘要，再将固定字节写入 MinIO（不持数据库锁），最后事务入账。
        """
        # 第一步：校验输入参数、可选客户端摘要以及 ZIP 包结构与 YAML frontmatter
        safe_version = validate_semver(version)
        if visibility not in _VALID_VISIBILITIES:
            raise SkillDomainError(422, f"不支持的可见性：{visibility}")
        if len(raw_bytes) > MAX_PACKAGE_BYTES:
            raise SkillDomainError(413, "技能包不能超过 16 MiB", error_code="PACKAGE_TOO_LARGE")

        digest = sha256(raw_bytes).hexdigest()
        if expected_sha256 is not None and expected_sha256.strip():
            expected_clean = expected_sha256.strip().lower()
            if not _SHA256_PATTERN.fullmatch(expected_clean) or expected_clean != digest:
                raise SkillDomainError(
                    422,
                    "X-Checksum-SHA256 与上传文件实际摘要不一致",
                    error_code="CHECKSUM_MISMATCH",
                )

        inspected = inspect_skill_package(raw_bytes)
        final_display_name = (display_name or "").strip()[:128] or inspected.name
        final_short_desc = (short_desc or "").strip()[:1024] or inspected.description
        final_category_id = (
            normalize_category_id(category_id) if (category_id and category_id.strip()) else inspected.category_id
        )
        final_category_name = category_label(final_category_id)
        final_tags = normalize_tags(tags) if (tags is not None and tags.strip()) else inspected.tags
        final_changelog = (changelog or "").strip()[:4000]

        # 第二步：提前检查同作者同名同版本是否已存在，避免相同内容重复写 MinIO 或无意义上传后才报 409
        existing_version = self._repo.get_skill_version_by_owner_name(owner_user_id, inspected.name, safe_version)
        if existing_version is not None:
            if existing_version["sha256"] == digest and not force:
                return existing_version
            if not force:
                raise SkillDomainError(
                    409,
                    f"版本 {safe_version} 已存在且内容不同，请使用新版本号或开启覆盖上传",
                    error_code="VERSION_CONFLICT",
                )

        # 第三步：将不可变归档字节与可选图标写入 MinIO（完全位于数据库事务外）
        object_key = f"packages/{digest}.zip"
        self._store.put_bytes(object_key, raw_bytes, content_type="application/zip")

        icon_object_key: str | None = None
        if inspected.icon_bytes:
            icon_digest = sha256(inspected.icon_bytes).hexdigest()
            icon_object_key = f"packages/icons/{icon_digest}.png"
            self._store.put_bytes(icon_object_key, inspected.icon_bytes, content_type="image/png")

        # 第四步：短事务内原子写入主表与版本表，后续版本沿用已有可见性
        now_iso, now_ms = _utc_now()
        return self._repo.upsert_skill_publish(
            owner_user_id=owner_user_id,
            name=inspected.name,
            version=safe_version,
            display_name=final_display_name,
            short_desc=final_short_desc,
            category_id=final_category_id,
            category_name=final_category_name,
            tags=final_tags,
            visibility=visibility,
            description=inspected.description,
            changelog=final_changelog,
            skill_markdown=inspected.skill_markdown,
            readme_markdown=inspected.readme_markdown,
            object_key=object_key,
            sha256=digest,
            size_bytes=len(raw_bytes),
            has_icon=inspected.icon_bytes is not None,
            icon_object_key=icon_object_key,
            file_count=inspected.file_count,
            force=force,
            now_iso=now_iso,
            now_ms=now_ms,
        )

    def get_skill_detail(self, *, skill_id: str, viewer_user_id: str) -> dict[str, Any]:
        """查询技能详情；私有技能对非作者统一返回 404。"""
        detail = self._repo.get_skill_detail(skill_id=skill_id, viewer_user_id=viewer_user_id)
        if detail is None:
            raise SkillDomainError(404, "技能不存在", error_code="SKILL_NOT_FOUND")
        return detail

    def update_skill_metadata(
        self,
        *,
        skill_id: str,
        owner_user_id: str,
        display_name: str | None = None,
        short_desc: str | None = None,
        category_id: str | None = None,
        tags: list[str] | str | None = None,
        visibility: str | None = None,
    ) -> dict[str, Any]:
        """仅作者可更新技能展示名称、摘要、分类、标签与可见范围。"""
        updates: dict[str, Any] = {}
        if display_name is not None:
            cleaned_name = display_name.strip()
            if not 1 <= len(cleaned_name) <= 128:
                raise SkillDomainError(422, "展示名称须为 1 至 128 个字符")
            updates["display_name"] = cleaned_name
        if short_desc is not None:
            cleaned_desc = short_desc.strip()
            if not 1 <= len(cleaned_desc) <= 1024:
                raise SkillDomainError(422, "简介描述须为 1 至 1024 个字符")
            updates["short_desc"] = cleaned_desc
        if category_id is not None:
            norm_cat = normalize_category_id(category_id)
            updates["category_id"] = norm_cat
            updates["category_name"] = category_label(norm_cat)
        if tags is not None:
            updates["tags_json"] = normalize_tags(tags)
        if visibility is not None:
            if visibility not in _VALID_VISIBILITIES:
                raise SkillDomainError(422, f"不支持的可见性：{visibility}")
            updates["visibility"] = visibility

        if not updates:
            raise SkillDomainError(422, "未提供任何需要更新的字段")

        now_iso, _ = _utc_now()
        return self._repo.update_skill_metadata(
            skill_id=skill_id,
            owner_user_id=owner_user_id,
            updates=updates,
            now_iso=now_iso,
        )

    def get_version_files(
        self,
        *,
        skill_id: str,
        version: str,
        viewer_user_id: str,
        target_path: str | None = None,
    ) -> dict[str, Any]:
        """
        功能：在线浏览指定技能版本包内的文件目录树与单文本文件内容。
        作用：必须先通过与下载一致的可见性/授权/上下线检查并核对 SHA-256，防止未授权用户窥探受保护或已下线源码。
        """
        record = self._assert_version_accessible(
            skill_id=skill_id, version=version, viewer_user_id=viewer_user_id
        )
        raw = self._read_verified_archive(record)
        tree_result = inspect_archive_files(raw, target_path=target_path)
        return {
            "skill_id": skill_id,
            "version": version,
            **tree_result,
        }

    def set_version_availability(
        self,
        *,
        skill_id: str,
        version: str,
        owner_user_id: str,
        is_available: bool,
    ) -> dict[str, Any]:
        """仅作者可下线或重新上线指定版本。"""
        now_iso, _ = _utc_now()
        return self._repo.set_version_availability(
            skill_id=skill_id,
            version=version,
            owner_user_id=owner_user_id,
            is_available=is_available,
            now_iso=now_iso,
        )

    def delete_version_or_skill(
        self, *, skill_id: str, version: str, owner_user_id: str
    ) -> dict[str, Any]:
        """删除单个版本，或在 `version == 'all'` 时删除技能主记录及其全部从表。"""
        cleaned = version.strip()
        if cleaned != "all":
            cleaned = validate_semver(cleaned)
        now_iso, _ = _utc_now()
        return self._repo.delete_skill_or_version(
            skill_id=skill_id,
            version=cleaned,
            owner_user_id=owner_user_id,
            now_iso=now_iso,
        )

    def download_version(
        self, *, skill_id: str, version: str, viewer_user_id: str
    ) -> dict[str, Any]:
        """
        功能：按当前授权状态读取指定版本 ZIP，完成完整性校验并记录下载流水。
        返回：
            dict: 包含 `raw`、`filename` 与 `sha256`。
        """
        record = self._assert_version_accessible(
            skill_id=skill_id, version=version, viewer_user_id=viewer_user_id
        )
        raw = self._read_verified_archive(record)

        # 下载验证成功后再写入 fetch 流水并刷新近期热度，保证失败下载不虚增安装数
        now_iso, _ = _utc_now()
        self._repo.record_download_and_recompute_hot(
            skill_id=skill_id,
            version=version,
            user_id=viewer_user_id,
            now_iso=now_iso,
            cutoff_iso=_recent_cutoff_iso(),
        )
        return {
            "raw": raw,
            "filename": f"{record['name']}-{record['version']}.zip",
            "sha256": record["sha256"],
        }

    def record_view(self, *, skill_id: str, viewer_user_id: str) -> dict[str, Any]:
        """记录有效浏览，私有技能不可见时返回 404。"""
        res = self._repo.record_view_and_recompute_hot(
            skill_id=skill_id,
            viewer_user_id=viewer_user_id,
            cutoff_iso=_recent_cutoff_iso(),
        )
        if res is None:
            raise SkillDomainError(404, "技能不存在", error_code="SKILL_NOT_FOUND")
        return res

    def toggle_interaction(
        self, *, skill_id: str, viewer_user_id: str, action_type: str
    ) -> dict[str, Any]:
        """切换点赞（like）或收藏（star）并回算互动统计与热度。"""
        if action_type not in {"like", "star"}:
            raise SkillDomainError(422, "action_type 仅支持 like 或 star")
        now_iso, _ = _utc_now()
        return self._repo.toggle_interaction(
            skill_id=skill_id,
            user_id=viewer_user_id,
            action_type=action_type,
            now_iso=now_iso,
            cutoff_iso=_recent_cutoff_iso(),
        )

    def list_user_grants(self, *, skill_id: str, owner_user_id: str) -> list[str]:
        """查询个人直授名单（仅作者）。"""
        return self._repo.list_user_grants(skill_id=skill_id, owner_user_id=owner_user_id)

    def put_user_grant(
        self, *, skill_id: str, owner_user_id: str, grantee_user_id: str
    ) -> dict[str, Any]:
        """授予其他账号下载权，禁止作者给自己重复授权。"""
        safe_grantee = validate_user_id(grantee_user_id, field_name="被授权账号")
        if safe_grantee == owner_user_id:
            raise SkillDomainError(422, "作者默认拥有全部权限，无需向自己授权")
        now_iso, _ = _utc_now()
        return self._repo.put_user_grant(
            skill_id=skill_id,
            owner_user_id=owner_user_id,
            grantee_user_id=safe_grantee,
            now_iso=now_iso,
        )

    def delete_user_grant(
        self, *, skill_id: str, owner_user_id: str, grantee_user_id: str
    ) -> dict[str, Any]:
        """撤销个人直授权限。"""
        safe_grantee = validate_user_id(grantee_user_id, field_name="被撤销账号")
        if safe_grantee == owner_user_id:
            raise SkillDomainError(422, "不能撤销作者自身权限")
        return self._repo.delete_user_grant(
            skill_id=skill_id,
            owner_user_id=owner_user_id,
            grantee_user_id=safe_grantee,
        )

    def _assert_version_accessible(
        self, *, skill_id: str, version: str, viewer_user_id: str
    ) -> dict[str, Any]:
        """统一校验可见性（404）、下载授权（403）与版本上线状态（410）。"""
        record = self._repo.get_version_for_access(
            skill_id=skill_id, version=version, viewer_user_id=viewer_user_id
        )
        if record is None or not record["visible"]:
            raise SkillDomainError(404, "版本不存在", error_code="VERSION_NOT_FOUND")
        if not record["can_download"]:
            raise SkillDomainError(403, "作者尚未授予访问或下载权限", error_code="ACCESS_DENIED")
        if not record["is_available"]:
            raise SkillDomainError(410, "该版本已下线", error_code="VERSION_OFFLINE")
        return record

    def _read_verified_archive(self, record: dict[str, Any]) -> bytes:
        """从对象存储读取包体并校验字节长度与 SHA-256 摘要完全一致。"""
        raw = self._store.get_bytes(record["object_key"], max_bytes=MAX_PACKAGE_BYTES)
        if len(raw) != record["size_bytes"] or sha256(raw).hexdigest() != record["sha256"]:
            raise SkillDomainError(502, "技能包完整性校验失败", error_code="INTEGRITY_MISMATCH")
        return raw
