"""
模块定位：bootstrap CLI 启动验收测试。
核心职责：验证必需凭据缺失时服务在 HTTP 受理前退出，并且错误不回显凭据。
设计边界：不启动数据库、模型或网络监听。
"""

from __future__ import annotations

import pytest

from bootstrap import cli


def test_missing_api_key_stops_before_application_creation_without_leaking_secret_name_value(
    tmp_path, monkeypatch, capsys
) -> None:
    """验证缺少模型密钥时服务装配不会开始且诊断不泄漏配置值。"""
    config_path = tmp_path / "worker.yaml"
    config_path.write_text(
        """version: 1
worker: {max_concurrent_executions: 1}
database: {dsn_env: TEST_DB_DSN}
model: {adapter: openai_compatible, provider: deepseek, name: deepseek-flash, api_key_env: TEST_MODEL_KEY}
""",
        encoding="utf-8",
    )
    monkeypatch.setattr("sys.argv", ["agent-worker", "--config", str(config_path)])
    monkeypatch.setenv("TEST_DB_DSN", "postgresql://db")
    monkeypatch.delenv("TEST_MODEL_KEY", raising=False)

    def should_not_create_application(*_args, **_kwargs):
        """此替身用于证明缺失凭据时不会进入应用装配。"""
        raise AssertionError("缺少模型凭据时不应创建应用")

    monkeypatch.setattr(cli, "create_application", should_not_create_application)
    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    output = capsys.readouterr().err
    assert exit_info.value.code == 2
    assert "TEST_MODEL_KEY" in output
    assert "postgresql://db" not in output


def test_empty_config_env_falls_back_to_default_worker_yaml(tmp_path, monkeypatch, capsys) -> None:
    """
    功能：验证 `AGENT_WORKER_CONFIG_PATH` 为空字符串时回退到 `worker.yaml`，而非误解析当前目录 `.`。
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["agent-worker"])
    monkeypatch.setenv("AGENT_WORKER_CONFIG_PATH", "")

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    output = capsys.readouterr().err
    assert exit_info.value.code == 2
    assert "worker.yaml" in output
