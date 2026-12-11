"""组合根的配置接线测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from pydantic import SecretStr

import bootstrap.composition as composition
from bootstrap.config import DatabaseConfig, FileConfig, ModelConfig, WorkerConfig, WorkerSettings


def test_composition_wires_configured_slots_and_coordination_phase_reader(monkeypatch) -> None:
    """验证组合根把业务/协调并发配置和账本阶段读取器接入触发器。"""
    class Repository:
        @classmethod
        def from_dsn(cls, _dsn):
            return cls()

        async def get_execution_for_worker(self, _execution_id):
            return SimpleNamespace(coordination_phase="pending_intent")

        async def list_claimable_executions(self):
            return []

    class Runner:
        def __init__(self, *_args, **_kwargs):
            pass

        async def run_execution(self, _execution_id):
            pass

    monkeypatch.setattr(composition.SqlAlchemyExecutionRepository, "from_dsn", Repository.from_dsn)
    monkeypatch.setattr(composition, "AgentExecutionRunner", Runner)

    settings = WorkerSettings(
        version=1,
        worker=WorkerConfig(
            max_concurrent_executions=2,
            max_concurrent_coordinations=7,
        ),
        database=DatabaseConfig(
            dsn_env="DATABASE_DSN",
            dsn=SecretStr("postgresql+asyncpg://db"),
        ),
        model=ModelConfig(
            adapter="openai_compatible",
            provider="deepseek",
            name="deepseek-chat",
            api_key_env="DEEPSEEK_KEY",
            api_key=SecretStr("key"),
            base_url="https://api.deepseek.com",
        ),
    )

    app = composition.create_application(settings, model_adapter=object())
    trigger = app.state.trigger

    assert trigger._semaphore._value == 2
    assert trigger._coordination_semaphore._value == 7
    assert asyncio.run(trigger._get_coordination_phase("exec-1")) == "pending_intent"


def test_composition_passes_workspace_archive_limit_to_sandbox(monkeypatch) -> None:
    """文件配置中的快照上限应沿组合根传到每个沙箱会话。"""
    import sys
    from types import ModuleType

    instances = {}

    class Repository:
        @classmethod
        def from_dsn(cls, _dsn):
            return cls()

        def protect_object_upload(self, *_args, **_kwargs):
            pass

        async def get_execution_for_worker(self, _execution_id):
            return None

        async def list_claimable_executions(self):
            return []

    class Runner:
        def __init__(self, *_args, **kwargs):
            instances["runner_kwargs"] = kwargs

        async def run_execution(self, _execution_id):
            pass

    class Graph:
        def __init__(self, session_factory, *_args, **kwargs):
            self.session_factory = session_factory
            self.max_stage_artifact_bytes = kwargs.get("max_stage_artifact_bytes")
            instances["graph"] = self

    class SandboxSession:
        def __init__(self, *_args, **kwargs):
            instances["sandbox_kwargs"] = kwargs

    def create_app(_control, *, trigger):
        return SimpleNamespace(state=SimpleNamespace(trigger=trigger))

    minio_module = ModuleType("adapters.objects.minio_store")
    minio_module.MinioFiles = lambda *_args, **_kwargs: object()
    files_module = ModuleType("adapters.inbound.files")
    files_module.install_files = lambda *_args, **_kwargs: None
    monkeypatch.setitem(sys.modules, "adapters.objects.minio_store", minio_module)
    monkeypatch.setitem(sys.modules, "adapters.inbound.files", files_module)
    monkeypatch.setattr(composition.SqlAlchemyExecutionRepository, "from_dsn", Repository.from_dsn)
    monkeypatch.setattr(composition, "AgentExecutionRunner", Runner)
    monkeypatch.setattr(composition, "UnifiedExecutionGraph", Graph)
    monkeypatch.setattr(composition, "create_app", create_app)
    monkeypatch.setattr("adapters.sandbox.session.SandboxSession", SandboxSession)

    injected_model = object()
    archive_limit = 3 * 1024 * 1024
    stage_artifact_limit = 128 * 1024
    settings = WorkerSettings(
        version=1,
        worker=WorkerConfig(max_concurrent_executions=1),
        database=DatabaseConfig(
            dsn_env="DATABASE_DSN",
            dsn=SecretStr("postgresql+asyncpg://db"),
        ),
        model=ModelConfig(
            adapter="openai_compatible",
            provider="deepseek",
            name="deepseek-chat",
            api_key_env="DEEPSEEK_KEY",
            api_key=SecretStr("key"),
            base_url="https://api.deepseek.com",
        ),
        files=FileConfig(
            endpoint="http://minio",
            bucket="files",
            access_key_env="MINIO_ACCESS_KEY",
            secret_key_env="MINIO_SECRET_KEY",
            access_key=SecretStr("access"),
            secret_key=SecretStr("secret"),
            max_workspace_archive_bytes=archive_limit,
            max_stage_artifact_bytes=stage_artifact_limit,
        ),
    )

    composition.create_application(settings, model_adapter=injected_model)
    instances["graph"].session_factory([], skill_files=None)

    assert instances["sandbox_kwargs"]["max_workspace_archive_bytes"] == archive_limit
    assert instances["graph"].max_stage_artifact_bytes == stage_artifact_limit
    assert instances["runner_kwargs"]["max_stage_artifact_bytes"] == stage_artifact_limit
    assert instances["runner_kwargs"]["model"] is injected_model
