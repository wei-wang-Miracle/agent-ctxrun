"""
模块定位：bootstrap 层 —— 环境初始化与依赖组装根（Composition Root）。
核心职责：读取 `config.py` 产出的已校验 `WorkerSettings`，一次性把“数据库账本、模型客户端、
          Skill Hub / 外部工具、可选 MinIO 与沙箱工厂、统一执行循环与 HTTP 路由”全部接上线，
          返回可运行的 FastAPI 应用。
设计边界：只负责组件选择、资源初始化和生命周期注入，不承载 `core/` 状态裁决规则；
          无论是否配置 `files`，统一使用 `AgentExecutionRunner` + `UnifiedExecutionGraph` 唯一执行循环。
"""

from fastapi.responses import JSONResponse

from adapters.graph.unified_graph import UnifiedExecutionGraph
from adapters.inbound.api import create_app
from adapters.models.factory import create_model_adapter
from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
from adapters.runtime.event_bus import InProcessExecutionEventBus
from adapters.runtime.in_process_trigger import InProcessExecutionTrigger
from adapters.tools.http_tool_executor import HttpRegisteredToolExecutor
from application.agent_execution import AgentExecutionRunner
from application.control import ExecutionControl
from application.ports.external_tools import ExternalToolsPort
from application.ports.model import ModelPort
from application.ports.skill_registry import SkillRegistryPort
from application.ports.tool_registry import ToolRegistryPort
from bootstrap.config import SandboxConfig, WorkerSettings


def create_application(
    settings: WorkerSettings,
    *,
    model_adapter: ModelPort | None = None,
    skill_registry: SkillRegistryPort | None = None,
    external_tools: ExternalToolsPort | None = None,
    tool_registry: ToolRegistryPort | None = None,
    http_tool_executor: HttpRegisteredToolExecutor | None = None,
):
    """
    功能：根据已校验配置初始化所有运行环境、约束限制与 HTTP 服务实例。
    作用：
        1. 充当整个 Worker 的依赖注入总装配入口；
        2. 无论是否启用 `files`，统一经 `AgentExecutionRunner` + `UnifiedExecutionGraph` 执行；
        3. 根据 `settings.files` 动态决定是否启用沙箱工具、MinIO 对象存储与 `/v1/files` 接口；
        4. 按 `settings.capability_hub` 与 `settings.external_tools` 在全配置组合下装配扩展能力。
    """
    # 第一步：组装业务数据库仓储，启动时建表并检查版本。
    repository = SqlAlchemyExecutionRepository.from_dsn(
        settings.database.dsn.get_secret_value()
    )
    model = model_adapter or create_model_adapter(settings.model)

    # 第二步：按 `settings.capability_hub` 配置或测试注入，初始化 C2 Capability Hub（Skill + Tool Registry）客户端。
    resolved_skill_registry = skill_registry
    if resolved_skill_registry is None and settings.capability_hub is not None:
        from adapters.skills.skill_hub_client import HttpSkillHubClient

        resolved_skill_registry = HttpSkillHubClient(
            base_url=settings.capability_hub.base_url,
            service_token=settings.capability_hub.token.get_secret_value(),
            timeout_seconds=settings.capability_hub.timeout_seconds,
        )

    resolved_tool_registry = tool_registry
    if resolved_tool_registry is None and settings.capability_hub is not None:
        from adapters.skills.tool_registry_client import HttpToolRegistryClient

        resolved_tool_registry = HttpToolRegistryClient(
            base_url=settings.capability_hub.base_url,
            service_token=settings.capability_hub.token.get_secret_value(),
            timeout_seconds=settings.capability_hub.timeout_seconds,
        )

    ext_cfg = settings.external_tools
    resolved_http_tool_executor = http_tool_executor
    if resolved_http_tool_executor is None:
        resolved_http_tool_executor = HttpRegisteredToolExecutor(
            allowed_hosts=ext_cfg.allowed_hosts if ext_cfg else (),
            allow_private_networks=ext_cfg.allow_private_networks if ext_cfg else False,
            max_transient_retries=ext_cfg.max_transient_retries if ext_cfg else 1,
        )

    # 第三步：按 `settings.external_tools` 或测试注入，初始化受权限门禁保护的 C2 外部工具适配器。
    resolved_external_tools = external_tools
    if (
        resolved_external_tools is None
        and settings.external_tools is not None
        and settings.external_tools.enabled
    ):
        from adapters.tools.external_tools import BoundedExternalToolsAdapter, HttpExternalToolsTransport

        ext_cfg = settings.external_tools
        transport = HttpExternalToolsTransport(
            timeout_seconds=ext_cfg.timeout_seconds,
            search_endpoint=ext_cfg.search_endpoint,
            status_endpoint=ext_cfg.status_endpoint,
        )
        resolved_external_tools = BoundedExternalToolsAdapter(
            executor=transport.execute,
            status_checker=transport.check_operation,
            max_transient_retries=ext_cfg.max_transient_retries,
        )

    # 第四步：将隔离沙箱（Sandbox）与 MinIO 对象存储（files）解耦组装；
    # 即使未配置 `files`，只要显式配置了 `sandbox` 或启用了 Skill 注册表，也必须装配沙箱以保证授权 Skill 完整可执行。
    store = None
    if settings.files:
        from adapters.inbound.files import install_files
        from adapters.objects.minio_store import MinioFiles

        store = MinioFiles(settings.files, repository.protect_object_upload)

    if settings.sandbox is not None:
        resolved_sandbox = settings.sandbox if settings.sandbox.enabled else None
    elif settings.files is not None:
        resolved_sandbox = SandboxConfig(provider=settings.files.sandbox, image=settings.files.image)
    elif resolved_skill_registry is not None:
        resolved_sandbox = SandboxConfig()
    else:
        resolved_sandbox = None

    session_factory = None
    if resolved_sandbox is not None:
        from adapters.sandbox.session import SandboxSession

        def create_sandbox_session(inputs, *, skill_files=None):
            """按已校验的文件配置为工作区快照设置归档上限。"""
            options = {"skill_files": skill_files}
            if settings.files is not None:
                options["max_workspace_archive_bytes"] = (
                    settings.files.max_workspace_archive_bytes
                )
            return SandboxSession(
                resolved_sandbox.provider,
                inputs,
                resolved_sandbox.image,
                **options,
            )

        session_factory = create_sandbox_session

    unified_graph = UnifiedExecutionGraph(
        session_factory,
        model,
        settings.budget.max_output_tokens,
        max_input_chars=settings.budget.max_input_chars,
        max_input_tokens=settings.budget.max_input_tokens,
        compaction_enabled=settings.budget.compaction_enabled,
        compaction_trigger_ratio=settings.budget.compaction_trigger_ratio,
        compaction_keep_recent_ratio=settings.budget.compaction_keep_recent_ratio,
        hard_limit_ratio=settings.budget.hard_limit_ratio,
        max_stage_artifact_bytes=(
            settings.files.max_stage_artifact_bytes if settings.files else None
        ),
        tool_output_char_limit=settings.budget.tool_output_char_limit,
        leaf_externalize_chars=settings.budget.leaf_externalize_chars,
    )
    event_bus = InProcessExecutionEventBus()
    runner = AgentExecutionRunner(
        repository,
        unified_graph,
        store=store,
        model=model,
        intent_timeout_seconds=settings.worker.intent_timeout_seconds,
        drain_timeout_seconds=settings.worker.drain_timeout_seconds,
        yield_to_execution_slot=True,
        max_stage_artifact_bytes=(
            settings.files.max_stage_artifact_bytes if settings.files else None
        ),
        skill_registry=resolved_skill_registry,
        external_tools=resolved_external_tools,
        tool_registry=resolved_tool_registry,
        http_tool_executor=resolved_http_tool_executor,
        event_bus=event_bus,
    )

    async def get_coordination_phase(execution_id: str) -> str | None:
        """读取账本协调阶段，供触发器选择独立协调并发槽。"""
        execution = await repository.get_execution_for_worker(execution_id)
        return execution.coordination_phase if execution is not None else None

    # 第五步：装配独立协调/业务并发限制与步数预算上限。
    trigger = InProcessExecutionTrigger(
        runner.run_execution,
        max_concurrent=settings.worker.max_concurrent_executions,
        max_concurrent_coordination=settings.worker.max_concurrent_coordinations,
        get_coordination_phase=get_coordination_phase,
        list_claimable=repository.list_claimable_executions,
    )
    control = ExecutionControl(
        repository,
        trigger,
        max_model_steps=settings.budget.max_model_steps,
        skill_registry=resolved_skill_registry,
    )

    # 第六步：创建 FastAPI 应用，按需挂载文件路由，并把资源句柄挂到 app.state 供停机 lifespan 统一释放。
    app = create_app(control, trigger=trigger)
    app.state.event_bus = event_bus
    if settings.database.sqlite_user_id is not None:
        owner = settings.database.sqlite_user_id

        @app.middleware("http")
        async def restrict_sqlite_user(request, call_next):
            """同一 SQLite Worker 只受理配置中的用户。"""
            user = request.headers.get("X-User-ID")
            if user is not None and user != owner:
                return JSONResponse({"detail": "资源不存在"}, status_code=404)
            return await call_next(request)

    if settings.files and store is not None:
        install_files(app, control, repository, store, max_input_bytes=settings.files.max_input_bytes)
    app.state.repository = repository
    app.state.model_adapter = model
    app.state.tool_registry = resolved_tool_registry
    app.state.http_tool_executor = resolved_http_tool_executor
    return app


def collect_objects_offline(settings) -> int:
    """运行 MinIO 对账回收：扫描数据库未终结或终态仍引用的对象，清理已过期孤立文件。"""
    if not settings.files:
        return 0
    import asyncio
    from adapters.objects.minio_store import MinioFiles

    repository = SqlAlchemyExecutionRepository.from_dsn(
        settings.database.dsn.get_secret_value()
    )
    store = MinioFiles(settings.files)
    try:
        references = repository.list_referenced_object_keys()
        return asyncio.run(store.collect_garbage(references))
    finally:
        repository.close()
