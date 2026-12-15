"""
模块定位：Skill Hub adapters/inbound —— 技能目录、发布、预览、互动与直授路由。
核心职责：解析 HTTP Query/Form/JSON 参数并转交 `SkillService`，同时映射下载流响应与标准安全头。
设计边界：不在路由函数里拼接 SQL 或直接读写 MinIO，所有业务规则均沉淀在 `SkillService`。
协作关系：依赖 `auth.py` 提供 `user_id`，调用 `app.state.skill_service`。
"""

from __future__ import annotations

from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Header, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from capability_hub.application.package_inspector import MAX_PACKAGE_BYTES
from capability_hub.application.skill_service import SkillService
from capability_hub.core.domain import (
    CatalogScope,
    InteractionAction,
    SkillDomainError,
    SortField,
    TagsMatch,
    Visibility,
)

from .auth import require_caller_user

router = APIRouter()


class SkillMetadataPatch(BaseModel):
    """更新技能展示信息、分类、标签或整包可见性。"""

    model_config = ConfigDict(extra="forbid")
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    short_desc: str | None = Field(default=None, min_length=1, max_length=1024)
    category_id: str | None = Field(default=None, max_length=64)
    tags: list[str] | str | None = None
    visibility: Visibility | None = None


class VersionAvailabilityPatch(BaseModel):
    """上下线指定不可变版本。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    is_available: bool


class InteractionPayload(BaseModel):
    """点赞或收藏动作请求体。"""

    model_config = ConfigDict(extra="forbid")
    action_type: InteractionAction


def _service(request: Request) -> SkillService:
    return request.app.state.skill_service


@router.get("/health")
def health(request: Request):
    """返回服务数据库与 MinIO 对象存储健康状态（无身份限制）。"""
    return _service(request).health()


@router.get("/skills")
def list_skills(
    scope: CatalogScope = Query(default="market"),
    group_id: str | None = Query(default=None),
    category_id: str | None = Query(default=None),
    visibility: str | None = Query(default=None),
    search_keyword: str | None = Query(default=None),
    tags: str | None = Query(default=None),
    tags_match: TagsMatch = Query(default="all"),
    order_by: SortField = Query(default="hot_score"),
    desc: bool = Query(default=True),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
    viewer_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """分页检索市场、个人、收藏、点赞或群组授权技能目录。"""
    return service.list_skills(
        viewer_user_id=viewer_user_id,
        scope=scope,
        group_id=group_id,
        category_id=category_id,
        visibility=visibility,
        search_keyword=search_keyword,
        tags=tags,
        tags_match=tags_match,
        order_by=order_by,
        desc=desc,
        page=page,
        page_size=page_size,
    )


@router.get("/skills/categories")
def list_categories(
    viewer_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """返回受控分类清单与当前登录账号可见技能统计数。"""
    return service.list_categories(viewer_user_id=viewer_user_id)


@router.get("/skills/tags")
def list_tags(
    keyword: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    viewer_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """返回当前可见技能下的高频标签集合。"""
    return service.list_tags(viewer_user_id=viewer_user_id, keyword=keyword, limit=limit)


@router.post("/skills", status_code=201)
def publish_skill(
    version: Annotated[str, Form(max_length=32)],
    file: Annotated[UploadFile, File()],
    visibility: Annotated[Visibility, Form()] = "public",
    display_name: Annotated[str | None, Form()] = None,
    short_desc: Annotated[str | None, Form()] = None,
    category_id: Annotated[str | None, Form()] = None,
    tags: Annotated[str | None, Form()] = None,
    changelog: Annotated[str | None, Form()] = None,
    force: Annotated[bool, Form()] = False,
    x_checksum_sha256: Annotated[str | None, Header(alias="X-Checksum-SHA256")] = None,
    owner_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """上传并校验技能 ZIP 包，完成后登记新版本并推送最新摘要。"""
    raw_bytes = file.file.read(MAX_PACKAGE_BYTES + 1)
    if len(raw_bytes) > MAX_PACKAGE_BYTES:
        raise SkillDomainError(413, "技能包不能超过 16 MiB", error_code="PACKAGE_TOO_LARGE")
    return service.publish_skill(
        owner_user_id=owner_user_id,
        raw_bytes=raw_bytes,
        version=version,
        visibility=visibility,
        display_name=display_name,
        short_desc=short_desc,
        category_id=category_id,
        tags=tags,
        changelog=changelog,
        expected_sha256=x_checksum_sha256,
        force=force,
    )


@router.get("/skills/{skill_id}")
def get_skill_detail(
    skill_id: str,
    viewer_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """读取单个技能全量详情、版本清单与文档快照。"""
    return service.get_skill_detail(skill_id=skill_id, viewer_user_id=viewer_user_id)


@router.patch("/skills/{skill_id}")
def patch_skill_metadata(
    skill_id: str,
    body: SkillMetadataPatch,
    owner_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """仅作者可更新技能元信息及全局可见性。"""
    return service.update_skill_metadata(
        skill_id=skill_id,
        owner_user_id=owner_user_id,
        display_name=body.display_name,
        short_desc=body.short_desc,
        category_id=body.category_id,
        tags=body.tags,
        visibility=body.visibility,
    )


@router.get("/skills/{skill_id}/versions/{version}/files")
def get_version_files(
    skill_id: str,
    version: str,
    path: str | None = Query(default=None),
    viewer_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """在线获取 ZIP 包内目录文件清单与指定文本文件内容。"""
    return service.get_version_files(
        skill_id=skill_id,
        version=version,
        viewer_user_id=viewer_user_id,
        target_path=path,
    )


@router.patch("/skills/{skill_id}/versions/{version}")
def patch_version_availability(
    skill_id: str,
    version: str,
    body: VersionAvailabilityPatch,
    owner_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """仅作者可下线或重新上线指定版本。"""
    return service.set_version_availability(
        skill_id=skill_id,
        version=version,
        owner_user_id=owner_user_id,
        is_available=body.is_available,
    )


@router.delete("/skills/{skill_id}/versions/{version}")
def delete_version_or_skill(
    skill_id: str,
    version: str,
    owner_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """删除单个版本，或在 `version=all` 时清除整个技能记录。"""
    return service.delete_version_or_skill(
        skill_id=skill_id, version=version, owner_user_id=owner_user_id
    )


@router.get("/skills/{skill_id}/versions/{version}/download")
def download_version(
    skill_id: str,
    version: str,
    viewer_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """核验权限与包摘要后流式下发 ZIP 包。"""
    result = service.download_version(
        skill_id=skill_id, version=version, viewer_user_id=viewer_user_id
    )
    filename = result["filename"]
    encoded = quote(filename)
    return Response(
        result["raw"],
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"; filename*=UTF-8\'\'{encoded}',
            "X-Skill-Sha256": result["sha256"],
            "Cache-Control": "private, no-store",
        },
    )


@router.post("/skills/{skill_id}/view")
def record_view(
    skill_id: str,
    viewer_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """记录详情页有效浏览次数并更新热度。"""
    return service.record_view(skill_id=skill_id, viewer_user_id=viewer_user_id)


@router.post("/skills/{skill_id}/interact")
def toggle_interaction(
    skill_id: str,
    body: InteractionPayload,
    viewer_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """切换点赞或收藏状态并返回最新汇总数。"""
    return service.toggle_interaction(
        skill_id=skill_id,
        viewer_user_id=viewer_user_id,
        action_type=body.action_type,
    )


@router.get("/skills/{skill_id}/grants")
def list_user_grants(
    skill_id: str,
    owner_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """作者查看受保护技能的个人直授账号清单。"""
    return service.list_user_grants(skill_id=skill_id, owner_user_id=owner_user_id)


@router.put("/skills/{skill_id}/grants/{grantee_user_id}")
def grant_user(
    skill_id: str,
    grantee_user_id: str,
    owner_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """作者幂等授予个人账号下载权。"""
    return service.put_user_grant(
        skill_id=skill_id, owner_user_id=owner_user_id, grantee_user_id=grantee_user_id
    )


@router.delete("/skills/{skill_id}/grants/{grantee_user_id}")
def revoke_user(
    skill_id: str,
    grantee_user_id: str,
    owner_user_id: str = Depends(require_caller_user),
    service: SkillService = Depends(_service),
):
    """作者幂等撤销个人账号下载权。"""
    return service.delete_user_grant(
        skill_id=skill_id, owner_user_id=owner_user_id, grantee_user_id=grantee_user_id
    )
