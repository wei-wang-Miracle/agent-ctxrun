"""
模块定位：Skill Hub core 层 —— 权限裁决、命名/版本校验与热度评分纯规则。
核心职责：集中实现上游 `openJiuwen-ai/skillhub` 迁移过来的权限判断、加权对数热度公式及输入规范校验。
设计边界：纯无状态计算，不访问数据库、文件或环境变量。
协作关系：被 `application/skill_service.py`、`application/group_service.py` 和 `application/package_inspector.py` 调用。
"""

from __future__ import annotations

import math
import re
from typing import Iterable

from .domain import AccessDecision, SkillDomainError

# 与上游规范一致：账号、Slug 名称、严格 SemVer x.y.z 模式
USER_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
SKILL_SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SEMVER_PATTERN = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")

# 迁移自 upstream marketplace/plugins_market/services/hot_score.py 的近期热度窗口与对数权重
RECENT_DOWNLOAD_WINDOW_DAYS = 7
W_RECENT_DOWNLOAD = 100.0
W_TOTAL_DOWNLOAD = 10.0
W_VIEW = 5.0
W_SOCIAL = 2.0


def validate_user_id(user_id: str, *, field_name: str = "用户账号") -> str:
    """
    功能：校验账号标识格式是否符合网关透传与持久化约束。
    作用：阻止空白、路径字符或超长账号进入数据库和授权名单。
    """
    cleaned = (user_id or "").strip()
    if not USER_ID_PATTERN.fullmatch(cleaned):
        raise SkillDomainError(
            422,
            f"{field_name}仅允许 1-64 位字母、数字、下划线或连字符",
            error_code="INVALID_USER_ID",
        )
    return cleaned


def validate_skill_slug(name: str) -> str:
    """
    功能：校验 SKILL.md 声明的技能名称格式。
    作用：保持技能名可安全用于文件名、URL 路径与沙箱目录映射。
    """
    cleaned = (name or "").strip()
    if not cleaned or len(cleaned) > 64 or not SKILL_SLUG_PATTERN.fullmatch(cleaned):
        raise SkillDomainError(
            422,
            "技能名称须为 1-64 位小写字母、数字或连字符（如 pdf-reader）",
            error_code="INVALID_SKILL_NAME",
        )
    return cleaned


def validate_semver(version: str) -> str:
    """
    功能：校验技能发布版本号必须为标准 `x.y.z` 语义化版本。
    作用：与不可变版本存储与前端排序展示契约对齐，拒绝模糊版本字符串或前导 `v`。
    """
    cleaned = (version or "").strip()
    if not SEMVER_PATTERN.fullmatch(cleaned):
        raise SkillDomainError(
            422,
            "版本号须采用标准 x.y.z 格式（例如 1.0.0）",
            error_code="INVALID_VERSION",
        )
    return cleaned


def normalize_tags(raw_tags: Iterable[str] | str | None, *, max_count: int = 8) -> list[str]:
    """
    功能：清洗并去重技能标签集合，支持列表或中英文逗号分隔字符串。
    作用：保证入库 JSON 标签列表简洁可控，避免重复空标签与超长噪声标签。
    """
    if raw_tags is None:
        return []
    if isinstance(raw_tags, str):
        candidates = re.split(r"[,，]", raw_tags)
    else:
        candidates = [str(item) for item in raw_tags]

    seen: set[str] = set()
    cleaned: list[str] = []
    for item in candidates:
        tag = item.strip()
        if not tag or len(tag) > 32:
            continue
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(tag)
        if len(cleaned) >= max_count:
            break
    return cleaned


def evaluate_skill_access(
    *,
    owner_user_id: str,
    visibility: str,
    viewer_user_id: str,
    has_direct_grant: bool,
    has_group_grant: bool,
) -> AccessDecision:
    """
    功能：统一裁决当前用户对某项技能的可见性、管理权与下载权。
    作用：保证列表过滤、详情页预览、文件树访问与 ZIP 下载采用完全一致的权限语义，
          杜绝各接口各自写一套判断导致 `private` 或 `protected` 越权漏水。
    """
    if viewer_user_id == owner_user_id:
        return AccessDecision(
            visible=True,
            manageable=True,
            can_download=True,
            access_source="owner",
        )

    if visibility == "public":
        return AccessDecision(
            visible=True,
            manageable=False,
            can_download=True,
            access_source="public",
        )

    if visibility == "protected":
        if has_direct_grant:
            return AccessDecision(
                visible=True,
                manageable=False,
                can_download=True,
                access_source="direct_grant",
            )
        if has_group_grant:
            return AccessDecision(
                visible=True,
                manageable=False,
                can_download=True,
                access_source="group",
            )
        return AccessDecision(
            visible=True,
            manageable=False,
            can_download=False,
            access_source=None,
        )

    # 私有技能对非作者彻底不可见，外部统一呈现为未找到（404）
    return AccessDecision(
        visible=False,
        manageable=False,
        can_download=False,
        access_source=None,
    )


def compute_hot_score(
    *,
    recent_downloads: int,
    install_count: int,
    view_count: int,
    like_count: int,
    star_count: int,
) -> float:
    """
    功能：按加权对数公式计算技能综合热度分（hot_score）。
    作用：直接延续 upstream `hot_score.py` 的数学设计，近期 7 天下载权重最高以体现趋势，
          对数压缩防止头部老技能永久垄断排序。
    """
    return round(
        W_RECENT_DOWNLOAD * math.log10(1 + max(0, recent_downloads))
        + W_TOTAL_DOWNLOAD * math.log10(1 + max(0, install_count))
        + W_VIEW * math.log10(1 + max(0, view_count))
        + W_SOCIAL * math.log10(1 + max(0, like_count) + max(0, star_count)),
        2,
    )
