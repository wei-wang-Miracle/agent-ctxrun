"""
模块定位：Gateway bootstrap 层 —— CLI 入口与环境装配根（同时承担启动参数解析与组件组装）。
核心职责：根据 `config.py` 解析后的 `Settings`，在 ASGI 生命周期内初始化独立会话数据库、
          选择真实/模拟下游 Worker 客户端（`HttpWorkerClient` 或 `MockPhaseAWorkerClient`），并挂载 `/api/*` 路由。
设计边界：不持有 `agent-worker` 数据库连接，也不在此实现业务会话或鉴权规则。
"""

import argparse
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from adapters.persistence.repository import SessionRepository
from adapters.worker_http import HttpWorkerClient
from adapters.worker_mock import MockPhaseAWorkerClient
from api.routes import router
from api.skills import router as skills_router
from application.chat import ChatService
from bootstrap.config import Settings, load_settings
from ports.worker import WorkerError


def create_app(settings: Settings, worker=None) -> FastAPI:
    """
    功能：根据配置初始化 Gateway 的会话数据库、Worker 客户端与应用服务，构造 FastAPI 实例。
    作用：支持通过 `worker` 参数在测试中注入替身客户端，同时复用与生产一致的路由、Cookie 验签与生命周期释放逻辑。
    参数：
        settings: 经过 `load_settings` 校验的网关配置。
        worker: 可选的 `WorkerClientPort` 替身；未传入时按 `settings.worker_mode` 选择 `mock` 或 `real` 实现。
    返回：
        FastAPI：已完成异常映射、路由注册与资源托管的应用实例。
    """

    @asynccontextmanager
    async def lifespan(app):
        """在服务启动时初始化会话账本与下游 Worker 客户端，停机时统一释放连接池。"""
        # 第一步：初始化 Gateway 独立会话库（chat_sessions / chat_messages / chat_executions）。
        app.state.repository = SessionRepository(settings.database_dsn)
        # 第二步：按配置选择真实 HTTP Worker 适配器或内置 Mock 联调替身。
        app.state.worker = worker or (
            MockPhaseAWorkerClient()
            if settings.worker_mode == "mock"
            else HttpWorkerClient(
                settings.worker_base_url,
                settings.gateway_token.get_secret_value()
                if settings.gateway_token
                else None,
            )
        )
        # 第三步：装配应用层会话协调服务并等待 ASGI 生命周期结束。
        app.state.service = ChatService(app.state.repository, app.state.worker)
        try:
            # 启动时补发上次进程中已落账、尚未取得 Worker 回执的消息。
            await app.state.service.recover_pending()
            yield
        finally:
            await app.state.worker.close()
            app.state.repository.close()

    app = FastAPI(title="ctxrun Gateway", lifespan=lifespan)
    app.state.cookie_secret = settings.cookie_secret.get_secret_value().encode()
    app.state.cookie_secure = settings.cookie_secure

    @app.exception_handler(WorkerError)
    async def worker_error(request: Request, error: WorkerError):
        """将下游或网关业务错误统一收敛为只含安全错误码的 JSON 响应。"""
        return JSONResponse({"detail": error.code}, status_code=error.status)

    app.include_router(router)
    app.include_router(skills_router)
    return app


def main():
    """
    功能：Gateway CLI 启动入口。
    作用：解析 `--config` 配置文件路径，加载配置后通过 `uvicorn` 监听服务端口（修改配置需重启生效）。
    """
    parser = argparse.ArgumentParser(prog="ctxrun-gateway", description="启动 Agent ctxrun Gateway 服务")
    parser.add_argument("--config", default="config/gateway.example.yaml", help="Gateway YAML 配置文件路径")
    settings = load_settings(parser.parse_args().config)
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
