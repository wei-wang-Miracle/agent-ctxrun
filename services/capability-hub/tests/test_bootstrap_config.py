"""
模块定位：Capability Hub 配置解析与引导模板测试。
核心职责：确保 `config/capability-hub.example.yaml` 始终可被 `load_settings` 正常解析，
          验证新 `CAPABILITY_HUB_*` 与旧 `SKILL_HUB_*` 环境变量平滑回退兼容，并校验非法配置报错。
"""

from pathlib import Path

import pytest

from capability_hub.bootstrap.config import load_settings


def test_example_yaml_loads_and_validates(monkeypatch):
    """验证默认示例配置文件可与 CAPABILITY_HUB_* 环境变量正常组合生成配置对象。"""
    for key in (
        "SKILL_HUB_TOKEN",
        "SKILL_HUB_DATABASE_DSN",
        "SKILL_HUB_MINIO_ENDPOINT",
        "SKILL_HUB_MINIO_ACCESS_KEY",
        "SKILL_HUB_MINIO_SECRET_KEY",
        "SKILL_HUB_MINIO_PREFIX",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CAPABILITY_HUB_TOKEN", "cfg-token")
    monkeypatch.setenv("CAPABILITY_HUB_DATABASE_DSN", "postgresql+psycopg://ctxrun:123456@127.0.0.1:5432/ctxrun")
    monkeypatch.setenv("CAPABILITY_HUB_MINIO_ENDPOINT", "127.0.0.1:9000")
    monkeypatch.setenv("CAPABILITY_HUB_MINIO_ACCESS_KEY", "minioadmin")
    monkeypatch.setenv("CAPABILITY_HUB_MINIO_SECRET_KEY", "minioadmin")

    cfg_path = Path(__file__).resolve().parents[1] / "config" / "capability-hub.example.yaml"
    settings = load_settings(str(cfg_path))
    assert settings.port == 8012
    assert settings.minio_bucket == "agent-worker"
    assert settings.minio_key_prefix == "capability-hub/"
    assert settings.service_token.get_secret_value() == "cfg-token"


def test_legacy_skill_hub_env_fallback(monkeypatch):
    """验证未设置 CAPABILITY_HUB_* 时自动回退兼容旧 SKILL_HUB_* 环境变量。"""
    for key in (
        "CAPABILITY_HUB_TOKEN",
        "CAPABILITY_HUB_DATABASE_DSN",
        "CAPABILITY_HUB_MINIO_ENDPOINT",
        "CAPABILITY_HUB_MINIO_ACCESS_KEY",
        "CAPABILITY_HUB_MINIO_SECRET_KEY",
        "CAPABILITY_HUB_PORT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SKILL_HUB_TOKEN", "legacy-token")
    monkeypatch.setenv("SKILL_HUB_DATABASE_DSN", "postgresql+psycopg://ctxrun:123456@127.0.0.1:5432/ctxrun")
    monkeypatch.setenv("SKILL_HUB_MINIO_ENDPOINT", "127.0.0.1:9000")
    monkeypatch.setenv("SKILL_HUB_MINIO_ACCESS_KEY", "minioadmin")
    monkeypatch.setenv("SKILL_HUB_MINIO_SECRET_KEY", "minioadmin")
    monkeypatch.setenv("SKILL_HUB_PORT", "8099")

    cfg_path = Path(__file__).resolve().parents[1] / "config" / "capability-hub.example.yaml"
    settings = load_settings(str(cfg_path))
    assert settings.port == 8099
    assert settings.service_token.get_secret_value() == "legacy-token"


def test_rejects_unknown_yaml_key(tmp_path, monkeypatch):
    """验证存在未识别 YAML 配置键时启动阶段直接拒绝。"""
    monkeypatch.setenv("CAPABILITY_HUB_TOKEN", "cfg-token")
    monkeypatch.setenv("CAPABILITY_HUB_MINIO_ACCESS_KEY", "minioadmin")
    monkeypatch.setenv("CAPABILITY_HUB_MINIO_SECRET_KEY", "minioadmin")
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 1\nunknown_field: true\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_settings(str(bad))
