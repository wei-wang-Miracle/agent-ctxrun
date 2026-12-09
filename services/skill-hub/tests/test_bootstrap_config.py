"""
模块定位：Skill Hub 配置解析与引导模板测试。
核心职责：确保 `config/skill-hub.example.yaml` 始终可被 `load_settings` 正常解析，并校验缺少或非法配置报错。
"""

from pathlib import Path

import pytest

from skill_hub.bootstrap.config import load_settings


def test_example_yaml_loads_and_validates(monkeypatch):
    """验证默认示例配置文件可与环境变量正常组合生成配置对象。"""
    monkeypatch.setenv("SKILL_HUB_TOKEN", "cfg-token")
    monkeypatch.setenv("SKILL_HUB_DATABASE_DSN", "postgresql+psycopg://ctxrun:123456@127.0.0.1:5432/ctxrun")
    monkeypatch.setenv("SKILL_HUB_MINIO_ENDPOINT", "127.0.0.1:9000")
    monkeypatch.setenv("SKILL_HUB_MINIO_ACCESS_KEY", "minioadmin")
    monkeypatch.setenv("SKILL_HUB_MINIO_SECRET_KEY", "minioadmin")

    cfg_path = Path(__file__).resolve().parents[1] / "config" / "skill-hub.example.yaml"
    settings = load_settings(str(cfg_path))
    assert settings.port == 8012
    assert settings.minio_bucket == "agent-worker"
    assert settings.minio_key_prefix == "skill-hub/"
    assert settings.service_token.get_secret_value() == "cfg-token"


def test_rejects_unknown_yaml_key(tmp_path, monkeypatch):
    """验证存在未识别 YAML 配置键时启动阶段直接拒绝。"""
    monkeypatch.setenv("SKILL_HUB_TOKEN", "cfg-token")
    monkeypatch.setenv("SKILL_HUB_MINIO_ACCESS_KEY", "minioadmin")
    monkeypatch.setenv("SKILL_HUB_MINIO_SECRET_KEY", "minioadmin")
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 1\nunknown_field: true\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_settings(str(bad))
