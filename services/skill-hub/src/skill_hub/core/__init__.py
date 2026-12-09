"""
模块定位：Skill Hub core 层包导出。
核心职责：暴露纯内存领域模型、分类字典、权限裁决与热度计算规则，确保上层无歧义复用。
设计边界：严格只依赖 Python 标准库，严禁导入 FastAPI、SQLAlchemy、PyYAML 或 MinIO SDK。
协作关系：被 `application/` 与 `adapters/` 引用；不逆向依赖任何外层模块。
"""

from .categories import SKILL_CATEGORIES, category_label, normalize_category_id
from .domain import (
    DEFAULT_CATEGORY_ID,
    SkillDomainError,
    Visibility,
)
from .rules import (
    RECENT_DOWNLOAD_WINDOW_DAYS,
    compute_hot_score,
    evaluate_skill_access,
    normalize_tags,
    validate_semver,
    validate_skill_slug,
    validate_user_id,
)

__all__ = [
    "DEFAULT_CATEGORY_ID",
    "RECENT_DOWNLOAD_WINDOW_DAYS",
    "SKILL_CATEGORIES",
    "SkillDomainError",
    "Visibility",
    "category_label",
    "compute_hot_score",
    "evaluate_skill_access",
    "normalize_category_id",
    "normalize_tags",
    "validate_semver",
    "validate_skill_slug",
    "validate_user_id",
]
