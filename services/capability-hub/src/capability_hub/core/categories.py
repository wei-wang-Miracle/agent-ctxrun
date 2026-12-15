"""
模块定位：Skill Hub core 层 —— 技能分类目录字典与规范化逻辑。
核心职责：维护面向工程实践的高内聚 Skill 分类清单，并提供安全回退映射。
设计边界：不查询数据库；分类字典作为稳定受控参考表，避免自由输入导致分类碎片化。
协作关系：被 `application/skill_service.py` 在发布、更新与聚合分类计数时调用。
"""

from __future__ import annotations

from .domain import DEFAULT_CATEGORY_ID

# 与常见 Agent Skill 使用场景对齐的受控分类表（键为稳定标识，值为简体中文展示名）
SKILL_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("software-development", "软件开发"),
    ("data-analysis", "数据分析"),
    ("office-productivity", "文档办公"),
    ("research-knowledge", "研究检索"),
    ("automation-ops", "自动化与运维"),
    (DEFAULT_CATEGORY_ID, "通用能力"),
)

_CATEGORY_MAP: dict[str, str] = dict(SKILL_CATEGORIES)


def normalize_category_id(raw: str | None) -> str:
    """
    功能：将可选分类标识规范化为受控分类键。
    作用：前端未填或传入未识别的旧分类时，统一收敛到通用分类 `general`，避免脏数据落库。
    参数：
        raw: 调用方传入的分类标识，可能为空或含空白字符。
    返回：
        str：受控分类标识。
    """
    if not raw:
        return DEFAULT_CATEGORY_ID
    candidate = raw.strip().lower()
    if candidate in _CATEGORY_MAP:
        return candidate
    return DEFAULT_CATEGORY_ID


def category_label(category_id: str | None) -> str:
    """
    功能：根据分类标识返回对应的简体中文展示名称。
    参数：
        category_id: 受控分类标识。
    返回：
        str：中文分类名，未知时回退为“通用能力”。
    """
    normalized = normalize_category_id(category_id)
    return _CATEGORY_MAP[normalized]
