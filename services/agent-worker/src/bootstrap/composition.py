"""
模块定位：bootstrap 层 —— 环境初始化与依赖组装根（Composition Root）。
核心职责：读取 `config.py` 产出的已校验 `WorkerSettings`，一次性把“数据库账本、模型客户端、
          并发与预算限制、可选文件沙箱/MinIO 流水线、HTTP 路由”全部接上线，返回可运行的 FastAPI 应用。
设计边界：只负责组件选择、资源初始化和生命周期注入，不承载 `core/` 状态裁决规则；
          所有配置在启动时静态注入，不支持运行期热更新（修改配置后须重启重新组装）。
"""

from fastapi.responses import JSONResponse

from adapters.graph.chat_graph import ChatExecutionGraph
from adapters.inbound.api import create_app
from adapters.models.factory import create_model_adapter
from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
from adapters.runtime.in_process_trigger import InProcessExecutionTrigger
from application.ports.model import ModelPort
from application.control import ExecutionControl
from application.execution import ExecutionRunner
from bootstrap.config import WorkerSettings


def create_application(
    settings: WorkerSettings, *, model_adapter: ModelPort | None = None
):
    """
    功能：根据已校验配置初始化所有运行环境、约束限制与 HTTP 服务实例。
    作用：
        1. 充当整个 Worker 的依赖注入总装配入口；
        2. 在服务开始监听端口前完成数据库建表/版本检查，避免带病启动；
        3. 根据 `settings.files` 是否配置，动态决定是否开启沙箱、MinIO 与文件上传/下载接口；
        4. 通过 `model_adapter` 可选参数允许场景测试注入模型替身，同时复用其余全部真实组件。
    参数：
        settings: 由 `load_config` 解析并校验通过的配置对象。
        model_adapter: 可选的模型端口替身（仅测试或自定义挂载时传入；为 None 时按配置构造真实客户端）。
    返回：
        FastAPI：已完成路由挂载、状态绑定与生命周期钩子配置的 ASGI 应用实例。
    """
    # 第一步：组装业务数据库仓储，启动时建表并检查版本。
    # 原因：数据库是唯一权威账本，若连接失败或库版本高于当前 Worker，必须在接流量前立即失败退出。
    repository = SqlAlchemyExecutionRepository.from_dsn(
        settings.database.dsn.get_secret_value()
    )

    # 第二步：初始化纯文本对话执行链（模型客户端 → LangGraph 单轮图 → 用例执行器）。
    model = model_adapter or create_model_adapter(settings.model)
    graph = ChatExecutionGraph(
        model, max_output_tokens=settings.budget.max_output_tokens
    )
    runner = ExecutionRunner(repository, graph)
    run = runner.run

    # 第三步：按 `settings.files` 开关决定是否初始化文件能力（MinIO 对象存储 + 隔离沙箱 + 独立核验执行器）。
    # 说明：未配置 `files` 时保持 A1 纯对话能力，不注册 `/v1/files` 路由，Gateway 探测后会自动禁用前端上传。
    if settings.files:
        from adapters.graph.file_graph import FileExecutionGraph
        from application.file_execution import FileExecutionRunner
        from adapters.inbound.files import install_files
        from adapters.objects.minio_store import MinioFiles
        from adapters.sandbox.session import SandboxSession

        files = settings.files
        store = MinioFiles(files, repository.protect_object_upload)
        file_graph = FileExecutionGraph(
            lambda inputs: SandboxSession(files.sandbox, inputs, files.image),
            model,
            settings.budget.max_output_tokens,
        )
        file_runner = FileExecutionRunner(repository, store, file_graph)

        async def run(execution_id):
            """根据是否存在文件作业记录，将后台执行分发给纯对话执行器或沙箱文件执行器。"""
            job = await repository.file_job(execution_id)
            if job is None:
                await runner.run(execution_id)
            else:
                async def execute_file(execution):
                    await file_runner.run(execution, job[0], explicit_rule=job[2])

                await runner.run_with_lease(execution_id, execute_file)

    # 第四步：装配进程内并发限制（max_concurrent_executions）与任务步数预算上限（max_model_steps）。
    # 注意：max_model_steps 在创建执行时写入数据库账本，因此调整预算重启后仅对新任务生效。
    trigger = InProcessExecutionTrigger(
        run,
        max_concurrent=settings.worker.max_concurrent_executions,
        list_claimable=repository.list_claimable_executions,
    )
    control = ExecutionControl(
        repository,
        trigger,
        max_model_steps=settings.budget.max_model_steps,
    )

    # 第五步：创建 FastAPI 应用，按需挂载文件路由，并把资源句柄挂到 app.state 供停机 lifespan 统一释放。
    app = create_app(control, trigger=trigger)
    if settings.database.sqlite_user_id is not None:
        owner = settings.database.sqlite_user_id

        @app.middleware("http")
        async def restrict_sqlite_user(request, call_next):
            """同一 SQLite Worker 只受理配置中的用户。"""
            user = request.headers.get("X-User-ID")
            if user is not None and user != owner:
                return JSONResponse({"detail": "资源不存在"}, status_code=404)
            return await call_next(request)

    if settings.files:
        install_files(app, control, repository, store)
    app.state.repository = repository
    app.state.model_adapter = model
    return app


def collect_objects_offline(settings) -> int:
    """使用 Worker 的数据库和 Bucket，在维护停写窗口回收对象。"""
    from adapters.objects.minio_store import MinioFiles

    if settings.files is None:
        raise ValueError("对象回收需要配置 files")
    repository = SqlAlchemyExecutionRepository.from_dsn(
        settings.database.dsn.get_secret_value()
    )
    try:
        repository.start()
        return repository.collect_unreferenced_objects(MinioFiles(settings.files))
    finally:
        repository.close()
