"""
模块定位：Skill Hub application/ports —— 端口导出。
核心职责：汇总对象存储与持久化仓储端口契约，供应用用例与外层适配器解耦依赖。
设计边界：仅声明抽象协议，不包含任何数据库方言或对象存储 SDK 实现。
协作关系：被 `application/*_service.py` 依赖，并由 `adapters/objects/` 与 `adapters/persistence/` 实现。
"""

from .object_store import ObjectStorePort
from .repository import SkillHubRepositoryPort

__all__ = ["ObjectStorePort", "SkillHubRepositoryPort"]
