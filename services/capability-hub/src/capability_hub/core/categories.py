"""
模块定位：Capability Hub core 层 —— Skill 与 Tool 共享分类目录字典与规范化逻辑。
核心职责：维护推荐预设分类映射表，并支持创建者自定义分类的清洗、校验与展示名转换。
设计边界：不查询数据库；仅做无状态字符串规范化与存量预设键名映射，防止控制字符或保留字污染。
协作关系：被 `application/skill_service.py`、`application/package_inspector.py`、
          `core/tool_rules.py` 与 `adapters/persistence/repository.py` 共享调用。
"""

from __future__ import annotations

import re

from .domain import DEFAULT_CATEGORY_ID, SkillDomainError

MAX_CATEGORY_LENGTH = 32
_CONTROL_CHAR_RE = re.compile(r"[\r\n\x00]")

# 与常见 Agent 能力场景对齐的推荐预设分类（仅作前端推荐起点与存量英文键中文映射，不限制用户自定义）
SKILL_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("software-development", "软件开发"),
    ("data-analysis", "数据分析"),
    ("office-productivity", "文档办公"),
    ("research-knowledge", "研究检索"),
    ("automation-ops", "自动化与运维"),
    (DEFAULT_CATEGORY_ID, "通用能力"),
)

_CATEGORY_MAP: dict[str, str] = dict(SKILL_CATEGORIES)
_LABEL_TO_ID: dict[str, str] = {label: cid for cid, label in SKILL_CATEGORIES}
_LABEL_TO_ID["通用"] = DEFAULT_CATEGORY_ID


def normalize_category_id(raw: str | None) -> str:
    """
    功能：规范化分类标识，支持预设分类与创建者自定义分类。
    作用：空值回落到默认分类 `general`，匹配预设键或预设中文名时归一化为稳定键以兼容存量数据，
          其余合法文本（1-32 字符，不含控制字符与保留字 `all`）保留为自定义分类。
    参数：
        raw: 调用方传入的分类标识或自定义分类名称。
    返回：
        str：规范化后的分类标识。
    异常：
        SkillDomainError(422)：包含控制字符、超出长度限制或使用保留字 `all` 时抛出。
    """
    if not raw:
        return DEFAULT_CATEGORY_ID
    if _CONTROL_CHAR_RE.search(raw):
        raise SkillDomainError(
            422,
            "分类名称不能包含换行或控制字符",
            error_code="INVALID_CATEGORY",
        )
    cleaned = " ".join(raw.strip().split())
    if not cleaned:
        return DEFAULT_CATEGORY_ID
    if cleaned.lower() == "all":
        raise SkillDomainError(
            422,
            '分类名称不能使用保留字 "all"',
            error_code="INVALID_CATEGORY",
        )
    if len(cleaned) > MAX_CATEGORY_LENGTH:
        raise SkillDomainError(
            422,
            f"分类名称长度不能超过 {MAX_CATEGORY_LENGTH} 个字符",
            error_code="INVALID_CATEGORY",
        )
    lowered = cleaned.lower()
    if lowered in _CATEGORY_MAP:
        return lowered
    if cleaned in _LABEL_TO_ID:
        return _LABEL_TO_ID[cleaned]
    return cleaned


def category_label(category_id: str | None) -> str:
    """
    功能：根据分类标识返回展示名称。
    参数：
        category_id: 分类标识（预设英文键或用户自定义名称）。
    返回：
        str：预设英文键返回对应中文名，自定义分类直接返回原值，空值回落为“通用能力”。
    """
    if not category_id or not category_id.strip():
        return _CATEGORY_MAP[DEFAULT_CATEGORY_ID]
    cleaned = " ".join(category_id.strip().split())
    return _CATEGORY_MAP.get(cleaned.lower(), cleaned)
