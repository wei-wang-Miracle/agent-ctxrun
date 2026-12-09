"""
模块定位：Skill Hub application 层包导出。
核心职责：暴露技能服务、群组协作服务与技能包解析能力，供入站 HTTP 适配器统一调用。
设计边界：不包含任何 Web 框架（FastAPI）或数据库方言（SQLAlchemy）细节。
协作关系：依赖 `core/` 与 `application/ports/`，由 `bootstrap/composition.py` 注入具体适配器。
"""

from .group_service import GroupService
from .package_inspector import MAX_PACKAGE_BYTES, inspect_archive_files, inspect_skill_package
from .skill_service import SkillService

__all__ = [
    "GroupService",
    "MAX_PACKAGE_BYTES",
    "SkillService",
    "inspect_archive_files",
    "inspect_skill_package",
]
