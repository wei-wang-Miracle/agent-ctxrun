"""
模块定位：A1 启动配置行为测试。
核心职责：验证 DeepSeek 公域与 OpenAI-compatible 私有部署配置的严格解析及密钥保护。
设计边界：只测试配置加载，不启动数据库、模型或 HTTP 服务。
"""

from __future__ import annotations

import pytest

from bootstrap.config import ConfigError, load_config


def test_loads_deepseek_public_api_and_resolves_key_without_exposing_it(tmp_path) -> None:
    """验证 DeepSeek 公域端点默认值及密钥仅保存在 SecretStr 中。"""
    config_file = tmp_path / "worker.yaml"
    config_file.write_text(
        """version: 1
worker: {max_concurrent_executions: 2}
database: {dsn_env: DATABASE_DSN}
model:
  adapter: openai_compatible
  provider: deepseek
  name: deepseek-flash
  api_key_env: DEEPSEEK_KEY
""",
        encoding="utf-8",
    )

    config = load_config(
        config_file,
        environ={"DATABASE_DSN": "postgresql+asyncpg://db", "DEEPSEEK_KEY": "do-not-print"},
    )

    assert config.model.base_url == "https://api.deepseek.com"
    assert config.model.name == "deepseek-flash"
    assert config.model.api_key.get_secret_value() == "do-not-print"
    assert "do-not-print" not in repr(config)


def test_accepts_custom_openai_compatible_private_endpoint(tmp_path) -> None:
    """验证兼容私有部署可通过配置自定义 API base URL。"""
    config_file = tmp_path / "worker.yaml"
    config_file.write_text(
        """version: 1
worker: {max_concurrent_executions: 1}
database: {dsn_env: DATABASE_DSN}
model:
  adapter: openai_compatible
  provider: openai_compatible
  base_url: http://llm.internal/v1
  name: local-instruct
  api_key_env: PRIVATE_LLM_KEY
""",
        encoding="utf-8",
    )

    config = load_config(
        config_file,
        environ={"DATABASE_DSN": "postgresql+asyncpg://db", "PRIVATE_LLM_KEY": "local-secret"},
    )

    assert config.model.base_url == "http://llm.internal/v1"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("version: 2\n", "version"),
        ("version: 1\nversion: 1\n", "重复"),
        ("version: 1\nworker: {max_concurrent_executions: 1}\ndatabase: {dsn_env: DATABASE_DSN}\nmodel: {adapter: openai_compatible, provider: deepseek, name: test, api_key_env: DEEPSEEK_KEY}\nunknown: true\n", "unknown"),
    ],
)
def test_rejects_unsupported_version_duplicate_or_unknown_fields(tmp_path, body, message) -> None:
    """验证版本、重复键和未知字段均在启动校验阶段被拒绝。"""
    path = tmp_path / "worker.yaml"
    path.write_text(body, encoding="utf-8")

    with pytest.raises(ConfigError, match=message):
        load_config(path, environ={"DATABASE_DSN": "postgres://db", "DEEPSEEK_KEY": "key"})


def test_missing_environment_variable_error_names_variable_but_never_secret(tmp_path) -> None:
    """验证缺少凭据变量时错误只指出变量名而不回显密钥值。"""
    path = tmp_path / "worker.yaml"
    path.write_text(
        """version: 1
worker: {max_concurrent_executions: 1}
database: {dsn_env: DATABASE_DSN}
model:
  adapter: openai_compatible
  provider: deepseek
  name: deepseek-flash
  api_key_env: PRIVATE_KEY
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as error:
        load_config(path, environ={"DATABASE_DSN": "postgresql+asyncpg://db"})

    assert "PRIVATE_KEY" in str(error.value)
    assert "secret" not in str(error.value)


def test_rejects_credentials_written_directly_in_yaml(tmp_path) -> None:
    """验证凭据不能绕过环境变量引用直接写入配置文件。"""
    path = tmp_path / "worker.yaml"
    path.write_text(
        """version: 1
worker: {max_concurrent_executions: 1}
database: {dsn_env: DB_DSN}
model: {adapter: openai_compatible, provider: deepseek, name: test, api_key_env: KEY, api_key: plaintext}
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="不得直接包含凭据") as error:
        load_config(path, environ={"DB_DSN": "postgres://db", "KEY": "environment-secret"})

    assert "plaintext" not in str(error.value)
    assert "environment-secret" not in str(error.value)


def test_rejects_secret_or_url_written_into_env_name_field(tmp_path) -> None:
    """
    功能：验证误把 `sk-...` 密钥或 DSN 填进 `*_env` 字段时报错拦截且不回显原值。
    """
    path = tmp_path / "worker.yaml"
    path.write_text(
        """version: 1
worker: {max_concurrent_executions: 1}
database: {dsn_env: DB_DSN}
model: {adapter: openai_compatible, provider: deepseek, name: deepseek-chat, api_key_env: sk-secret-value-123}
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="api_key_env 必须是合法环境变量名") as error:
        load_config(path, environ={"DB_DSN": "postgres://db"})

    assert "sk-secret-value-123" not in str(error.value)


def test_sandbox_config_loads_independently_without_files_and_rejects_disable_with_files(tmp_path) -> None:
    """验证 `sandbox` 可不依赖 MinIO `files` 独立开启；同时启用 `files` 时不得显式禁用沙箱。"""
    standalone = tmp_path / "standalone.yaml"
    standalone.write_text(
        """version: 1
worker: {max_concurrent_executions: 1}
database: {dsn_env: DB_DSN, sqlite_user_id: local-u}
model: {adapter: openai_compatible, provider: deepseek, name: deepseek-chat, api_key_env: KEY}
sandbox: {enabled: true, provider: docker, image: python:3.12-slim}
""",
        encoding="utf-8",
    )
    cfg = load_config(standalone, environ={"DB_DSN": "sqlite:///a.db", "KEY": "secret"})
    assert cfg.files is None
    assert cfg.sandbox is not None and cfg.sandbox.enabled is True and cfg.sandbox.provider == "docker"

    conflict = tmp_path / "conflict.yaml"
    conflict.write_text(
        """version: 1
worker: {max_concurrent_executions: 1}
database: {dsn_env: DB_DSN, sqlite_user_id: local-u}
model: {adapter: openai_compatible, provider: deepseek, name: deepseek-chat, api_key_env: KEY}
sandbox: {enabled: false}
files:
  sandbox: docker
  endpoint: 127.0.0.1:9000
  bucket: agent-worker
  secure: false
  access_key_env: AK
  secret_key_env: SK
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="配置校验失败"):
        load_config(conflict, environ={"DB_DSN": "sqlite:///b.db", "KEY": "secret", "AK": "ak", "SK": "sk"})

