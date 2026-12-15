"""
模块定位：adapters.skills 层 —— Skill Hub HTTP 授权加载适配器。
核心职责：通过 Skill Hub REST API 按调用方身份校验授权、锁定技能版本、安全校验与解压 ZIP 包，
          并在暂停恢复或接管重启时重新核对原锁定版本是否仍然在线且有效。
设计边界：不自己直连 Skill Hub 数据库或 MinIO 桶，不把 `service_token` 写入日志或返回给模型。
协作关系：实现 `application.ports.skill_registry.SkillRegistryPort`，由 `composition.py` 装配并注入 `ExecutionControl` 与执行器。
"""

from __future__ import annotations

import hashlib
import io
import posixpath
import zipfile
from typing import Any

import httpx

from application.ports.skill_registry import LoadedSkillPackage, SkillUnavailableError
from core.capabilities import SkillBinding

_MAX_UNPACKED_BYTES = 32 * 1024 * 1024
_MAX_SKILL_FILES = 512


class HttpSkillHubClient:
    """对接 `services/capability-hub` 的 HTTP 技能注册表适配器。"""

    def __init__(
        self,
        *,
        base_url: str,
        service_token: str,
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """初始化 Skill Hub 地址、共享服务令牌（不外泄）及可选测试传输桩。"""
        self._base_url = base_url.rstrip("/")
        self._service_token = service_token
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    def _headers(self, user_id: str) -> dict[str, str]:
        """构造转发可信用户身份的服务间鉴权请求头。"""
        return {
            "Authorization": f"Bearer {self._service_token}",
            "X-User-Id": user_id,
        }

    def _new_client(self) -> httpx.AsyncClient:
        """按配置构造短生命周期异步 HTTP 客户端（支持 ASGI TestClient 传输注入）。"""
        return httpx.AsyncClient(
            base_url=self._base_url,
            timeout=self._timeout_seconds,
            transport=self._transport,
        )

    async def resolve_and_load(
        self,
        *,
        user_id: str,
        skill_id: str,
        version: str | None = None,
    ) -> LoadedSkillPackage:
        """按调用方身份解析可用版本、校验 SHA-256 并安全解压只读 Skill 包。"""
        async with self._new_client() as client:
            detail_resp = await client.get(f"/skills/{skill_id}", headers=self._headers(user_id))
            if detail_resp.status_code in (401, 403, 404):
                raise SkillUnavailableError(
                    f"Skill {skill_id} 不存在或当前用户无访问授权",
                    skill_id=skill_id,
                    version=version,
                    is_revoked_or_offline=True,
                )
            detail_resp.raise_for_status()
            detail = detail_resp.json()

            target_version, expected_sha, display_name = self._pick_version(
                detail, skill_id=skill_id, requested_version=version
            )

            download_resp = await client.get(
                f"/skills/{skill_id}/versions/{target_version}/download",
                headers=self._headers(user_id),
            )
            if download_resp.status_code in (401, 403, 404, 410):
                raise SkillUnavailableError(
                    f"Skill {skill_id}@{target_version} 已下线或无下载授权",
                    skill_id=skill_id,
                    version=target_version,
                    is_revoked_or_offline=True,
                )
            download_resp.raise_for_status()

        raw_zip = download_resp.content
        actual_sha = hashlib.sha256(raw_zip).hexdigest()
        header_sha = download_resp.headers.get("X-Skill-Sha256")
        if header_sha and header_sha != actual_sha:
            raise SkillUnavailableError(
                f"Skill {skill_id}@{target_version} 包摘要校验失败",
                skill_id=skill_id,
                version=target_version,
            )
        if expected_sha and expected_sha != actual_sha:
            raise SkillUnavailableError(
                f"Skill {skill_id}@{target_version} 与目录登记摘要不一致",
                skill_id=skill_id,
                version=target_version,
            )

        files = _safe_unpack_zip(raw_zip, skill_id=skill_id, version=target_version)
        instruction_md = ""
        for rel_path, content in files.items():
            if rel_path.lower() == "skill.md" or rel_path.lower().endswith("/skill.md"):
                instruction_md = content.decode("utf-8", errors="replace")
                break

        binding = SkillBinding(
            skill_id=skill_id,
            version=target_version,
            sha256=actual_sha,
            display_name=display_name,
        )
        return LoadedSkillPackage(binding=binding, instruction_md=instruction_md, files=files)

    async def verify_locked_binding(
        self,
        *,
        user_id: str,
        binding: SkillBinding,
    ) -> bool:
        """恢复期重新核对已锁定的 Skill 版本是否仍在线且对当前用户保持授权。"""
        async with self._new_client() as client:
            detail_resp = await client.get(
                f"/skills/{binding.skill_id}",
                headers=self._headers(user_id),
            )
            if detail_resp.status_code in (401, 403, 404):
                return False
            detail_resp.raise_for_status()
            detail = detail_resp.json()

        versions = detail.get("versions") or []
        for item in versions:
            if item.get("version") == binding.version:
                if not item.get("is_available", True):
                    return False
                item_sha = item.get("sha256") or item.get("package_sha256")
                if item_sha and binding.sha256 and item_sha != binding.sha256:
                    return False
                return True
        return False

    def _pick_version(
        self,
        detail: dict[str, Any],
        *,
        skill_id: str,
        requested_version: str | None,
    ) -> tuple[str, str | None, str]:
        """从 Skill Hub 详情载荷中定位严格匹配且处于在线状态的不可变版本。"""
        display_name = str(detail.get("display_name") or detail.get("name") or skill_id)
        versions = detail.get("versions") or []
        latest = detail.get("latest_version")

        if requested_version is not None:
            for item in versions:
                if item.get("version") == requested_version:
                    if not item.get("is_available", True):
                        raise SkillUnavailableError(
                            f"Skill {skill_id}@{requested_version} 已下线",
                            skill_id=skill_id,
                            version=requested_version,
                            is_revoked_or_offline=True,
                        )
                    return (
                        requested_version,
                        item.get("sha256") or item.get("package_sha256"),
                        display_name,
                    )
            raise SkillUnavailableError(
                f"Skill {skill_id} 不存在版本 {requested_version}",
                skill_id=skill_id,
                version=requested_version,
                is_revoked_or_offline=True,
            )

        # 未显式指定版本时，优先选取 latest_version（若在线），否则选取列表中的首个在线版本。
        if latest:
            for item in versions:
                if item.get("version") == latest and item.get("is_available", True):
                    return (
                        str(latest),
                        item.get("sha256") or item.get("package_sha256"),
                        display_name,
                    )
        for item in versions:
            if item.get("is_available", True) and item.get("version"):
                return (
                    str(item["version"]),
                    item.get("sha256") or item.get("package_sha256"),
                    display_name,
                )

        raise SkillUnavailableError(
            f"Skill {skill_id} 当前没有任何可用版本",
            skill_id=skill_id,
            version=None,
            is_revoked_or_offline=True,
        )


def _safe_unpack_zip(raw_zip: bytes, *, skill_id: str, version: str) -> dict[str, bytes]:
    """防路径穿越与防炸弹安全解压 Skill ZIP 包，剥离公共顶层目录前缀后返回相对文件映射。"""
    files: dict[str, bytes] = {}
    total_bytes = 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            infos = zf.infolist()
            if len(infos) > _MAX_SKILL_FILES:
                raise SkillUnavailableError(
                    f"Skill {skill_id}@{version} 文件数量超过上限",
                    skill_id=skill_id,
                    version=version,
                )
            for info in infos:
                if info.is_dir():
                    continue
                normalized = posixpath.normpath(info.filename.replace("\\", "/")).lstrip("/")
                if not normalized or normalized.startswith("../") or normalized == ".." or "/../" in f"/{normalized}":
                    raise SkillUnavailableError(
                        f"Skill {skill_id}@{version} 包含非法相对路径",
                        skill_id=skill_id,
                        version=version,
                    )
                data = zf.read(info)
                total_bytes += len(data)
                if total_bytes > _MAX_UNPACKED_BYTES:
                    raise SkillUnavailableError(
                        f"Skill {skill_id}@{version} 解压体积超过安全上限",
                        skill_id=skill_id,
                        version=version,
                    )
                files[normalized] = data
    except zipfile.BadZipFile as error:
        raise SkillUnavailableError(
            f"Skill {skill_id}@{version} ZIP 格式无效",
            skill_id=skill_id,
            version=version,
        ) from error
    return files
