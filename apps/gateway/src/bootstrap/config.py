"""
模块定位：Gateway bootstrap 层 —— 配置加载与环境变量解析器。
核心职责：解析网关 YAML（默认 `gateway.example.yaml`），校验白名单字段与 `version: 1`，
          并按 `*_env` 变量名读取 Cookie 签名密钥、独立数据库 DSN 与可选服务间令牌。
设计边界：只负责配置校验与模型构造，不创建数据库连接或 HTTP 客户端；具体环境初始化由 `gateway.py` 完成。
"""

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, SecretStr
from typing import Literal


class Settings(BaseModel):
    """
    功能：表示通过校验后的 Gateway 不可变运行时配置模型。
    作用：统一承载监听地址、Cookie 签名密钥、独立数据库 DSN 及下游 Worker 模式（`mock` / `real`），
          敏感字段使用 `SecretStr` 防止意外进入日志或错误堆栈。
    """

    model_config = ConfigDict(extra="forbid")
    database_dsn: str = "sqlite:///gateway.db"
    cookie_secret: SecretStr
    cookie_secure: bool = False
    worker_mode: Literal["real", "mock"] = "mock"
    worker_base_url: str = "http://127.0.0.1:8101"
    gateway_token: SecretStr | None = None
    host: str = "127.0.0.1"
    port: int = 8100


def load_settings(path: str) -> Settings:
    """
    功能：读取网关 YAML 并结合环境变量构造 `Settings` 实例。
    作用：在初始化数据库和 HTTP 服务前拦截版本错误、未知字段以及缺失的 `GATEWAY_COOKIE_SECRET`；
          `database.dsn_env` 对应变量未设置时默认回落到本地独立 `sqlite:///gateway.db`。
    参数：
        path: 网关配置文件路径。
    返回：
        Settings：已完成验证与密钥封装的运行时配置对象。
    """
    # 第一步：解析 YAML 并校验顶层与子段允许字段，防止拼写错误静默失效。
    data = yaml.safe_load(Path(path).read_text())
    allowed = {
        "version",
        "host",
        "port",
        "cookie_secret_env",
        "cookie_secure",
        "database",
        "worker",
    }
    if set(data) - allowed or data.get("version") != 1:
        raise ValueError("网关配置版本或字段无效")
    worker = data.get("worker", {})
    if set(worker) - {"mode", "base_url", "gateway_token_env"}:
        raise ValueError("Worker 配置字段无效")
    database = data.get("database", {})
    if set(database) - {"dsn_env"}:
        raise ValueError("数据库配置字段无效")

    # 第二步：仅通过环境变量名读取运行凭据，Cookie 签名密钥必须显式提供。
    return Settings(
        cookie_secret=os.environ[
            data.get("cookie_secret_env", "GATEWAY_COOKIE_SECRET")
        ],
        database_dsn=os.environ.get(
            database.get("dsn_env", "GATEWAY_DATABASE_DSN"), "sqlite:///gateway.db"
        ),
        cookie_secure=data.get("cookie_secure", False),
        worker_mode=worker.get("mode", "mock"),
        worker_base_url=worker.get("base_url", "http://127.0.0.1:8101"),
        gateway_token=os.environ.get(
            worker.get("gateway_token_env", "GATEWAY_WORKER_TOKEN")
        ),
        host=data.get("host", "127.0.0.1"),
        port=data.get("port", 8100),
    )
