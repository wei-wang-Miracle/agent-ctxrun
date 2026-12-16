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


def test_loads_intervention_limits_and_derives_coordination_capacity(tmp_path) -> None:
    """验证介入时限、归档上限和协调并发默认值/显式值进入强类型配置。"""
    config_file = tmp_path / "worker.yaml"
    config_file.write_text(
        """version: 1
worker:
  max_concurrent_executions: 3
  drain_timeout_seconds: 8.5
  intent_timeout_seconds: 12
database: {dsn_env: DATABASE_DSN}
model:
  adapter: openai_compatible
  provider: deepseek
  name: deepseek-chat
  api_key_env: DEEPSEEK_KEY
files:
  sandbox: docker
  endpoint: minio:9000
  bucket: worker
  access_key_env: MINIO_ACCESS_KEY
  secret_key_env: MINIO_SECRET_KEY
  max_workspace_archive_bytes: 33554432
  max_stage_artifact_bytes: 8388608
""",
        encoding="utf-8",
    )

    config = load_config(
        config_file,
        environ={
            "DATABASE_DSN": "postgresql+asyncpg://db",
            "DEEPSEEK_KEY": "key",
            "MINIO_ACCESS_KEY": "ak",
            "MINIO_SECRET_KEY": "sk",
        },
    )

    assert config.worker.max_concurrent_coordinations == 6
    assert config.worker.drain_timeout_seconds == 8.5
    assert config.worker.intent_timeout_seconds == 12
    assert config.files is not None
    assert config.files.max_workspace_archive_bytes == 33554432
    assert config.files.max_stage_artifact_bytes == 8388608


def test_coordination_capacity_can_be_configured_and_is_at_least_four_by_default() -> None:
    """验证协调槽可覆盖默认值，且较小业务并发仍至少有四个协调槽。"""
    from bootstrap.config import WorkerConfig

    assert WorkerConfig(max_concurrent_executions=1).max_concurrent_coordinations == 4
    assert WorkerConfig(max_concurrent_executions=8).max_concurrent_coordinations == 16
    assert WorkerConfig(
        max_concurrent_executions=8,
        max_concurrent_coordinations=5,
    ).max_concurrent_coordinations == 5


@pytest.mark.parametrize(
    "values",
    [
        {"max_concurrent_executions": 0},
        {"max_concurrent_coordinations": 0},
        {"drain_timeout_seconds": 0},
        {"intent_timeout_seconds": -1},
    ],
)
def test_rejects_non_positive_intervention_limits(values) -> None:
    """验证业务/协调槽与介入时限均拒绝非正配置值。"""
    from pydantic import ValidationError

    from bootstrap.config import WorkerConfig

    with pytest.raises(ValidationError):
        WorkerConfig(**values)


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


def test_capability_hub_config_loads_and_supports_legacy_skill_hub_compat(tmp_path) -> None:
    """验证 YAML 优先读取 capability_hub，兼容旧 skill_hub 回退，且两者同时存在时报错。"""
    from pydantic import SecretStr

    from bootstrap.config import (
        CapabilityHubConfig,
        DatabaseConfig,
        ModelConfig,
        SkillHubConfig,
        WorkerConfig,
        WorkerSettings,
    )

    assert SkillHubConfig is CapabilityHubConfig

    new_cfg_path = tmp_path / "new_hub.yaml"
    new_cfg_path.write_text(
        """version: 1
worker: {max_concurrent_executions: 1}
database: {dsn_env: DB_DSN, sqlite_user_id: local-u}
model: {adapter: openai_compatible, provider: deepseek, name: deepseek-chat, api_key_env: KEY}
capability_hub:
  base_url: http://127.0.0.1:8012
  token_env: CAPABILITY_HUB_TOKEN
  timeout_seconds: 12.5
""",
        encoding="utf-8",
    )
    new_cfg = load_config(
        new_cfg_path,
        environ={"DB_DSN": "sqlite:///new.db", "KEY": "secret", "CAPABILITY_HUB_TOKEN": "cap-tok"},
    )
    assert new_cfg.capability_hub is not None
    assert new_cfg.capability_hub.base_url == "http://127.0.0.1:8012"
    assert new_cfg.capability_hub.token.get_secret_value() == "cap-tok"
    assert new_cfg.capability_hub.timeout_seconds == 12.5
    assert new_cfg.skill_hub is new_cfg.capability_hub

    legacy_cfg_path = tmp_path / "legacy_hub.yaml"
    legacy_cfg_path.write_text(
        """version: 1
worker: {max_concurrent_executions: 1}
database: {dsn_env: DB_DSN, sqlite_user_id: local-u}
model: {adapter: openai_compatible, provider: deepseek, name: deepseek-chat, api_key_env: KEY}
skill_hub:
  base_url: http://127.0.0.1:8012
  token_env: SKILL_HUB_TOKEN
""",
        encoding="utf-8",
    )
    legacy_cfg = load_config(
        legacy_cfg_path,
        environ={"DB_DSN": "sqlite:///old.db", "KEY": "secret", "SKILL_HUB_TOKEN": "old-tok"},
    )
    assert legacy_cfg.capability_hub is not None
    assert legacy_cfg.capability_hub.token.get_secret_value() == "old-tok"
    assert legacy_cfg.skill_hub is legacy_cfg.capability_hub

    both_cfg_path = tmp_path / "both_hub.yaml"
    both_cfg_path.write_text(
        """version: 1
worker: {max_concurrent_executions: 1}
database: {dsn_env: DB_DSN, sqlite_user_id: local-u}
model: {adapter: openai_compatible, provider: deepseek, name: deepseek-chat, api_key_env: KEY}
capability_hub: {base_url: http://127.0.0.1:8012, token_env: CAPABILITY_HUB_TOKEN}
skill_hub: {base_url: http://127.0.0.1:8012, token_env: SKILL_HUB_TOKEN}
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="只保留 capability_hub"):
        load_config(
            both_cfg_path,
            environ={
                "DB_DSN": "sqlite:///both.db",
                "KEY": "secret",
                "CAPABILITY_HUB_TOKEN": "cap-tok",
                "SKILL_HUB_TOKEN": "old-tok",
            },
        )

    # 直接以旧参数名 skill_hub 构造 WorkerSettings 也保持向后兼容
    direct = WorkerSettings(
        version=1,
        worker=WorkerConfig(max_concurrent_executions=1),
        database=DatabaseConfig(dsn_env="DB_DSN", dsn=SecretStr("sqlite:///d.db"), sqlite_user_id="u"),
        model=ModelConfig(
            adapter="openai_compatible",
            provider="deepseek",
            name="deepseek-chat",
            api_key_env="KEY",
            api_key=SecretStr("secret"),
            base_url="https://api.deepseek.com",
        ),
        skill_hub=SkillHubConfig(
            base_url="http://127.0.0.1:8012",
            token_env="SKILL_HUB_TOKEN",
            token=SecretStr("direct-tok"),
        ),
    )
    assert direct.capability_hub is not None
    assert direct.capability_hub.token.get_secret_value() == "direct-tok"
    assert direct.skill_hub is direct.capability_hub


def test_budget_config_supports_token_watermarks_and_rejects_inverted_ratios(tmp_path) -> None:
    """验证 BudgetConfig 支持 Token 双水位配置且拦截倒置的水位比例。"""
    from bootstrap.config import BudgetConfig

    cfg_path = tmp_path / "budget_watermarks.yaml"
    cfg_path.write_text(
        """version: 1
worker: {max_concurrent_executions: 1}
database: {dsn_env: DB_DSN, sqlite_user_id: local-u}
model: {adapter: openai_compatible, provider: deepseek, name: deepseek-chat, api_key_env: KEY}
budget:
  max_model_steps: 20
  max_input_tokens: 96000
  compaction_enabled: true
  compaction_trigger_ratio: 0.72
  compaction_keep_recent_ratio: 0.28
  hard_limit_ratio: 0.92
""",
        encoding="utf-8",
    )
    loaded = load_config(cfg_path, environ={"DB_DSN": "sqlite:///b.db", "KEY": "secret"})
    assert loaded.budget.max_input_tokens == 96000
    assert loaded.budget.compaction_trigger_ratio == 0.72

    bad_path = tmp_path / "bad_budget.yaml"
    bad_path.write_text(
        """version: 1
worker: {max_concurrent_executions: 1}
database: {dsn_env: DB_DSN, sqlite_user_id: local-u}
model: {adapter: openai_compatible, provider: deepseek, name: deepseek-chat, api_key_env: KEY}
budget:
  compaction_keep_recent_ratio: 0.80
  compaction_trigger_ratio: 0.72
  hard_limit_ratio: 0.92
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="budget"):
        load_config(bad_path, environ={"DB_DSN": "postgres://db", "KEY": "secret"})

    with pytest.raises(ValueError, match="水位比例"):
        BudgetConfig(
            compaction_keep_recent_ratio=0.80,
            compaction_trigger_ratio=0.72,
            hard_limit_ratio=0.92,
        )
