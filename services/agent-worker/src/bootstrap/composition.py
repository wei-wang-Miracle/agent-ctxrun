"""
模块定位：bootstrap 层 —— A1 依赖装配。
核心职责：把已校验配置绑定到模型适配器、PostgreSQL 仓储、执行图、触发器和 HTTP 应用。
设计边界：只负责选择与生命周期连接，不承载业务裁决规则。
"""

from adapters.graph.chat_graph import ChatExecutionGraph
from adapters.inbound.api import create_app
from adapters.models.factory import create_model_adapter
from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
from adapters.runtime.in_process_trigger import InProcessExecutionTrigger
from application.ports.model import ModelPort
from application.control import ExecutionControl
from application.execution import ExecutionRunner
from bootstrap.config import WorkerSettings


def create_application(settings: WorkerSettings, *, model_adapter: ModelPort | None = None):
    """创建完整 A1 服务；数据库初始化失败时在开始监听 HTTP 前失败。"""
    repository = SqlAlchemyExecutionRepository.from_dsn(settings.database.dsn.get_secret_value())
    repository.create_schema()
    model = model_adapter or create_model_adapter(settings.model)
    graph = ChatExecutionGraph(model, max_output_tokens=settings.budget.max_output_tokens)
    runner = ExecutionRunner(repository, graph)
    trigger = InProcessExecutionTrigger(
        runner.run,
        max_concurrent=settings.worker.max_concurrent_executions,
    )
    control = ExecutionControl(
        repository,
        trigger,
        max_model_steps=settings.budget.max_model_steps,
    )
    app = create_app(control, trigger=trigger)
    app.state.repository = repository
    app.state.model_adapter = model
    return app
