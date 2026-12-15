"""
模块定位：Skill Hub bootstrap 层 —— 依赖注入与 FastAPI 应用装配根。
核心职责：根据校验后的 `SkillHubSettings` 或测试替身装配仓储、MinIO 存储与业务服务，
          并注册全局领域异常映射与生命周期启停回调。
设计边界：不解析命令行参数，也不实现具体 HTTP 处理细节。
协作关系：承接 `config.py` 输出的 `SkillHubSettings`，装配 `SqlSkillHubRepository`、`MinioObjectStore`、
          `SkillService`、`GroupService` 与 `ToolService`，最终把 FastAPI 实例交给 `cli.py` 启动。
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from capability_hub.adapters.inbound.groups import router as groups_router
from capability_hub.adapters.inbound.skills import router as skills_router
from capability_hub.adapters.inbound.tools import router as tools_router
from capability_hub.adapters.objects.minio_store import MinioObjectStore
from capability_hub.adapters.persistence.repository import SqlSkillHubRepository
from capability_hub.application.group_service import GroupService
from capability_hub.application.ports import ObjectStorePort, SkillHubRepositoryPort
from capability_hub.application.skill_service import SkillService
from capability_hub.application.tool_service import ToolService
from capability_hub.core.domain import SkillDomainError

from .config import CapabilityHubSettings


def create_app(
    *,
    service_token: str,
    repository: SkillHubRepositoryPort,
    object_store: ObjectStorePort,
) -> FastAPI:
    """
    功能：基于显式注入的仓储与对象存储端口构建独立 Skill Hub FastAPI 应用。
    作用：允许单元测试注入 SQLite 与内存对象存储，同时保持生产路由、鉴权与异常响应语义完全一致。
    """
    if not service_token or not service_token.strip():
        raise ValueError("Capability Hub 服务令牌不能为空")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """托管应用级资源并在停机时释放数据库连接池。"""
        app.state.service_token = service_token.strip()
        app.state.skill_service = SkillService(repository=repository, object_store=object_store)
        app.state.group_service = GroupService(repository=repository)
        app.state.tool_service = ToolService(repository=repository)
        try:
            yield
        finally:
            repository.close()

    app = FastAPI(title="ctxrun Capability Hub", version="0.1.0", lifespan=lifespan)

    @app.exception_handler(SkillDomainError)
    async def domain_error_handler(_request: Request, error: SkillDomainError):
        """统一将领域错误转换为带有清晰中文 `detail` 与稳定错误码的 JSON 响应。"""
        return JSONResponse(
            {"detail": error.message, "error_code": error.error_code},
            status_code=error.status_code,
        )

    app.include_router(skills_router)
    app.include_router(groups_router)
    app.include_router(tools_router)
    return app


def create_production_app(settings: CapabilityHubSettings) -> FastAPI:
    """
    功能：按生产配置初始化共享 `ctxrun` PostgreSQL 仓储与共享 `agent-worker` MinIO 存储并创建 FastAPI 应用。
    作用：强制要求生产运行使用 PostgreSQL 方言并确保 MinIO 桶可用，禁止线上误落回 SQLite。
    """
    if not settings.database_dsn.startswith("postgresql"):
        raise ValueError("生产环境 Capability Hub 必须配置 PostgreSQL DSN（postgresql+psycopg://...）")

    repository = SqlSkillHubRepository(settings.database_dsn)
    object_store = MinioObjectStore(
        endpoint=settings.minio_endpoint,
        bucket=settings.minio_bucket,
        access_key=settings.minio_access_key.get_secret_value(),
        secret_key=settings.minio_secret_key.get_secret_key()
        if hasattr(settings.minio_secret_key, "get_secret_key")
        else settings.minio_secret_key.get_secret_value(),
        secure=settings.minio_secure,
        key_prefix=settings.minio_key_prefix,
    )
    object_store.ensure_bucket()
    return create_app(
        service_token=settings.service_token.get_secret_value(),
        repository=repository,
        object_store=object_store,
    )
