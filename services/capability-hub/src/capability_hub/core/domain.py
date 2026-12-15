"""
模块定位：Skill Hub core 层 —— 领域值对象、枚举与受控业务异常定义。
核心职责：统一全服务可见性、排序方式、查询范围、群组角色与状态枚举，并承载带 HTTP 状态映射的领域异常。
设计边界：不包含任何 SQLAlchemy ORM、FastAPI HTTPException 或对象存储依赖，保持纯值语义。
协作关系：被 `core/rules.py`、`application/` 用例和 `adapters/` 共享使用。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Visibility = Literal["public", "protected", "private"]
ToolStatus = Literal["active", "disabled"]
ToolHttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
ToolParamBindingLocation = Literal["path", "query", "header", "body"]
ToolSideEffect = Literal["read", "write"]
ToolScope = Literal["all", "mine", "group", "usable"]
GroupVisibility = Literal["listed", "private"]
GroupRole = Literal["owner", "member"]
DecisionStatus = Literal["approved", "rejected"]
CatalogScope = Literal["market", "mine", "starred", "liked", "group"]
SortField = Literal[
    "hot_score",
    "update_time",
    "install_count",
    "like_count",
    "star_count",
    "create_time",
]
TagsMatch = Literal["all", "any"]
InteractionAction = Literal["like", "star"]

DEFAULT_CATEGORY_ID = "general"


class SkillDomainError(ValueError):
    """
    功能：表示违反 Skill Hub 业务契约的领域错误。
    作用：让应用层与核心规则能够以结构化 HTTP 状态码、稳定错误码与简体中文提示向外汇报，
          同时避免把 FastAPI 的 `HTTPException` 渗透进核心层。
    """

    def __init__(self, status_code: int, message: str, *, error_code: str = "SKILL_HUB_ERROR") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.error_code = error_code


@dataclass(frozen=True)
class AccessDecision:
    """
    功能：承载某用户对指定技能的可见性与下载裁决结果。
    作用：把“能否在列表中看见”与“能否下载/预览包体”明确拆开，防止 `protected` 与 `private` 语义混为一谈。
    """

    visible: bool
    manageable: bool
    can_download: bool
    access_source: str | None
