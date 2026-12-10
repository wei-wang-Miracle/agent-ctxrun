"""
模块定位：洋葱架构 application.ports 层 —— Skill Hub 授权加载与版本校验端口。
核心职责：声明从 Skill Hub 按用户身份加载技能包、锁定版本及在恢复期核验版本可用性的抽象契约。
设计边界：不依赖 HTTP 客户端库或 ZIP/MinIO 实现细节，使应用层与核心规则不绑定具体技能仓库部署形态。
协作关系：由 `adapters/skills/skill_hub_client.py` 实现，被 `application/control.py` 与 `application/file_execution.py` 调用。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from core.capabilities import SkillBinding


class SkillUnavailableError(Exception):
    """当请求的 Skill 不存在、调用方无权访问或锁定版本已下线时抛出。"""

    def __init__(
        self,
        message: str,
        *,
        skill_id: str,
        version: str | None = None,
        is_revoked_or_offline: bool = False,
    ) -> None:
        """保存触发阻断的技能标识、版本及是否因下线/撤权受阻。"""
        super().__init__(message)
        self.skill_id = skill_id
        self.version = version
        self.is_revoked_or_offline = is_revoked_or_offline


@dataclass(frozen=True, slots=True)
class LoadedSkillPackage:
    """
    功能：承载已通过鉴权与 SHA-256 校验的只读 Skill 载荷。
    作用：向执行沙箱与模型上下文提供锁定版本元信息、`SKILL.md` 说明及包内全部只读文件。
    """

    binding: SkillBinding
    instruction_md: str
    files: dict[str, bytes]


class SkillRegistryPort(Protocol):
    """Skill Hub 技能目录与授权加载抽象端口。"""

    async def resolve_and_load(
        self,
        *,
        user_id: str,
        skill_id: str,
        version: str | None = None,
    ) -> LoadedSkillPackage:
        """
        功能：按调用方身份解析可用技能版本、核验权限并下载校验完整包内容。
        参数：
            user_id: 可信入口传入的调用方账号。
            skill_id: 目标技能标识。
            version: 可选指定版本；为 None 时由 Skill Hub 选定当前可用最新版本并锁定。
        返回：
            LoadedSkillPackage：包含锁定版本、SHA-256 与安全只读文件映射。
        """
        ...

    async def verify_locked_binding(
        self,
        *,
        user_id: str,
        binding: SkillBinding,
    ) -> bool:
        """
        功能：在暂停恢复或故障接管后，重新向 Skill Hub 核对已锁定版本是否仍可用且未撤权。
        返回：
            bool：仍授权且该版本在线返回 True；已下线或无权返回 False（调用方须暂停并报错，绝不静默换版）。
        """
        ...
