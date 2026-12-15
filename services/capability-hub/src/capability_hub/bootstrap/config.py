"""
模块定位：Capability Hub bootstrap 层 —— 配置加载与环境变量解析器。
核心职责：解析 Capability Hub YAML 配置（默认 `config/capability-hub.example.yaml`），校验白名单字段与 `version: 1`，
          并依据 `*_env` 指针从环境变量安全解包服务令牌、PostgreSQL DSN 与 MinIO 访问凭据。
          为平滑迁移，所有 `CAPABILITY_HUB_*` 环境变量在未设置时均自动回退兼容旧 `SKILL_HUB_*` 变量。
设计边界：只做配置校验与不可变模型构造，不建数据库连接或 MinIO 客户端；敏感字段统一使用 `SecretStr`。
协作关系：被 `cli.py` 调用并将生成的 `CapabilityHubSettings` 交接给 `composition.py` 完成组件装配；
          所有配置仅在启动期加载，不支持运行时热更新（修改配置须重启进程）。
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, SecretStr
import yaml

_LEGACY_ENV_FALLBACKS: dict[str, str] = {
    "CAPABILITY_HUB_TOKEN": "SKILL_HUB_TOKEN",
    "CAPABILITY_HUB_DATABASE_DSN": "SKILL_HUB_DATABASE_DSN",
    "CAPABILITY_HUB_MINIO_ENDPOINT": "SKILL_HUB_MINIO_ENDPOINT",
    "CAPABILITY_HUB_MINIO_BUCKET": "SKILL_HUB_MINIO_BUCKET",
    "CAPABILITY_HUB_MINIO_PREFIX": "SKILL_HUB_MINIO_PREFIX",
    "CAPABILITY_HUB_MINIO_ACCESS_KEY": "SKILL_HUB_MINIO_ACCESS_KEY",
    "CAPABILITY_HUB_MINIO_SECRET_KEY": "SKILL_HUB_MINIO_SECRET_KEY",
    "CAPABILITY_HUB_MINIO_SECURE": "SKILL_HUB_MINIO_SECURE",
    "CAPABILITY_HUB_HOST": "SKILL_HUB_HOST",
    "CAPABILITY_HUB_PORT": "SKILL_HUB_PORT",
}


def _get_env_optional(primary: str, default: str | None = None) -> str | None:
    """优先读取主环境变量；若主变量未设置且存在旧 SKILL_HUB_* 映射则自动回退。"""
    if primary in os.environ:
        return os.environ[primary]
    legacy = _LEGACY_ENV_FALLBACKS.get(primary)
    if legacy and legacy in os.environ:
        return os.environ[legacy]
    return default


def _get_env_required(primary: str) -> str:
    """读取必填环境变量（支持 CAPABILITY_HUB_* -> SKILL_HUB_* 回退），缺失时抛 KeyError。"""
    value = _get_env_optional(primary)
    if value is None:
        raise KeyError(primary)
    return value


class CapabilityHubSettings(BaseModel):
    """
    功能：承载通过校验后的 Capability Hub 不可变运行时配置模型。
    作用：统一保存服务监听地址、共享 PostgreSQL `ctxrun` 库连接串、共享 MinIO `agent-worker` 桶配置及服务间令牌。
    """

    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = 8012
    service_token: SecretStr
    database_dsn: str
    minio_endpoint: str
    minio_bucket: str = "agent-worker"
    minio_key_prefix: str = "capability-hub/"
    minio_access_key: SecretStr
    minio_secret_key: SecretStr
    minio_secure: bool = False


# 兼容历史内部导入别名
SkillHubSettings = CapabilityHubSettings


def load_settings(config_path: str) -> CapabilityHubSettings:
    """
    功能：读取 YAML 配置文件并结合环境变量构造 `CapabilityHubSettings`。
    作用：在服务启动阶段立即拦截版本错误、未知配置键与缺失的环境变量凭据，防止带着半残配置监听端口。
    参数：
        config_path: Capability Hub YAML 配置文件路径。
    返回：
        CapabilityHubSettings：校验完成且对密钥脱敏的不可变配置实例。
    """
    # 第一步：解析 YAML 文件并严格校验顶层与子段白名单，防止字段拼写错误静默退回默认值
    raw = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise ValueError("Capability Hub 配置必须为字典且 version 必须为 1")

    allowed_top = {"version", "host", "port", "auth", "database", "object_store"}
    if set(raw) - allowed_top:
        raise ValueError(f"Capability Hub 配置存在未识别顶层字段：{sorted(set(raw) - allowed_top)}")

    auth = raw.get("auth") or {}
    database = raw.get("database") or {}
    object_store = raw.get("object_store") or {}
    if set(auth) - {"service_token_env"}:
        raise ValueError("auth 配置仅允许 service_token_env")
    if set(database) - {"dsn_env"}:
        raise ValueError("database 配置仅允许 dsn_env")
    if set(object_store) - {
        "endpoint_env",
        "bucket",
        "key_prefix",
        "access_key_env",
        "secret_key_env",
        "secure",
    }:
        raise ValueError("object_store 配置存在未识别字段")

    # 第二步：按 *_env 环境变量名解析敏感凭据，禁止将真实密钥硬编码进 YAML 文件
    token_env = auth.get("service_token_env", "CAPABILITY_HUB_TOKEN")
    dsn_env = database.get("dsn_env", "CAPABILITY_HUB_DATABASE_DSN")
    endpoint_env = object_store.get("endpoint_env", "CAPABILITY_HUB_MINIO_ENDPOINT")
    ak_env = object_store.get("access_key_env", "CAPABILITY_HUB_MINIO_ACCESS_KEY")
    sk_env = object_store.get("secret_key_env", "CAPABILITY_HUB_MINIO_SECRET_KEY")

    token = _get_env_required(token_env).strip()
    if not token:
        raise ValueError(f"环境变量 {token_env} 不能为空")

    dsn = (_get_env_optional(dsn_env, "postgresql+psycopg://ctxrun:123456@127.0.0.1:5432/ctxrun") or "").strip()
    endpoint = (_get_env_optional(endpoint_env, "127.0.0.1:9000") or "").strip()
    access_key = _get_env_required(ak_env).strip()
    secret_key = _get_env_required(sk_env).strip()

    # 若显式设置了环境变量 CAPABILITY_HUB_HOST / CAPABILITY_HUB_PORT 等（兼容旧 SKILL_HUB_*），按环境变量覆盖
    host = _get_env_optional("CAPABILITY_HUB_HOST", str(raw.get("host", "127.0.0.1"))) or "127.0.0.1"
    port = int(_get_env_optional("CAPABILITY_HUB_PORT", str(raw.get("port", 8012))) or 8012)
    bucket = _get_env_optional("CAPABILITY_HUB_MINIO_BUCKET", str(object_store.get("bucket", "agent-worker"))) or "agent-worker"
    prefix = _get_env_optional("CAPABILITY_HUB_MINIO_PREFIX", str(object_store.get("key_prefix", "capability-hub/"))) or "capability-hub/"
    secure_raw = _get_env_optional("CAPABILITY_HUB_MINIO_SECURE")
    secure = (
        secure_raw.lower() == "true"
        if secure_raw is not None
        else bool(object_store.get("secure", False))
    )

    return CapabilityHubSettings(
        host=host,
        port=port,
        service_token=SecretStr(token),
        database_dsn=dsn,
        minio_endpoint=endpoint,
        minio_bucket=bucket,
        minio_key_prefix=prefix,
        minio_access_key=SecretStr(access_key),
        minio_secret_key=SecretStr(secret_key),
        minio_secure=secure,
    )
