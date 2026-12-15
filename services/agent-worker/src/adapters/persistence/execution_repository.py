"""
模块定位：adapters.persistence 层 —— SQLAlchemy 执行账本适配器。
核心职责：以短事务持久化执行快照与幂等回执，并按归属读取和条件提交终态。
设计边界：ORM 与数据库错误不越过仓储端口；同步驱动调用放在线程池，不阻塞异步入口。
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import json
from pathlib import Path
from threading import Lock
from typing import Any, BinaryIO
from uuid import uuid4

from sqlalchemy import JSON, Boolean, Float, func, inspect, or_, text, DateTime, Integer, String, Text, UniqueConstraint, create_engine, delete, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from application.ports.execution_repository import (
    CommitOutcome,
    CommitStatus,
    CommitStepCommand,
    ControlAction,
    ControlCommand,
    ControlReceipt,
    CreateExecutionCommand,
    CreateExecutionResult,
    ExecutionSnapshot,
    StageSnapshot,
)
from core.events import ExecutionEvent, ExecutionEventInput, build_current_report
from core.execution import (
    ExecutionOutcome,
    ExecutionState,
    ExecutionTerminalError,
    RequestConflictError,
    RequestReceipt,
    evaluate_request_deduplication,
    validate_state_outcome_invariant,
)


class _Base(DeclarativeBase):
    """SQLAlchemy 元数据基类，仅用于登记适配器内部的数据库表结构。"""


class _ArtifactRow(_Base):
    """统一保存执行正式交付产物与阶段产物元数据（1:N）。"""

    __tablename__ = "exec_artifacts"
    __table_args__ = {"comment": "执行产物账本：统一记录每次执行交付的主产物、辅助材料与阶段产物。"}

    execution_id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="所属执行的稳定唯一标识。")
    artifact_id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="该执行内的产物标识（如 result、artifact_1、stage_0）。")
    snapshot_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True, comment="阶段产物所属快照标识；正式产物为空。")
    artifact_kind: Mapped[str] = mapped_column(String(16), nullable=False, comment="产物阶段类型：final 或 stage。")
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="primary", server_default="primary", comment="展示角色：primary（主交付）或 supporting（辅助材料）。")
    filename: Mapped[str] = mapped_column(String(255), nullable=False, comment="交付文件名。")
    path: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="沙箱工作区内的相对路径。")
    content_type: Mapped[str] = mapped_column(String(128), nullable=False, default="application/octet-stream", comment="MIME 类型。")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, comment="文件字节数。")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, comment="内容 SHA-256 摘要。")
    object_key: Mapped[str] = mapped_column(String(512), nullable=False, comment="MinIO 对象键。")
    is_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, comment="是否已通过服务侧独立核验。")
    description: Mapped[str | None] = mapped_column(Text, nullable=True, comment="面向用户的简短产物说明。")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="展示排序序号。")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, comment="产物登记时间。")


class _CheckpointRow(_Base):
    """保存执行运行期图状态快照与步骤恢复现场，终态清理。"""

    __tablename__ = "exec_checkpoints"
    __table_args__ = {"comment": "执行检查点表：统一保存可断点续跑的图状态快照与恢复记录。"}

    execution_id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="所属执行的唯一标识。")
    graph_snapshot: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True, comment="图状态机最新检查点快照。")
    recovery_record: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True, comment="文件步骤阶段恢复记录，进入非 incomplete 终态时清空。")


class _UploadedFileRow(_Base):
    """保存已上传输入文件的归属用户、内容标识与原始文件名元信息。"""

    __tablename__ = "exec_file_uploads"
    __table_args__ = {"comment": "执行输入文件元数据：关联用户与 SHA-256 内容标识的原始文件名和类型。"}

    user_id: Mapped[str] = mapped_column(String(255), primary_key=True, comment="上传归属用户标识。")
    file_id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="文件内容 SHA-256 标识。")
    filename: Mapped[str] = mapped_column(String(255), nullable=False, comment="调用方上传时的原始文件名。")
    content_type: Mapped[str] = mapped_column(String(128), nullable=False, comment="文件 MIME 类型。")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, comment="文件字节大小。")
    object_key: Mapped[str] = mapped_column(String(512), nullable=False, comment="MinIO 不可变输入对象键。")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, comment="上传时间。")


class _ObjectUpload(_Base):
    """保存每次上传的保护及已确认停写时间，进程崩溃时保留保护。"""

    __tablename__ = "exec_object_upload_protections"
    __table_args__ = {"comment": "对象上传保护账本：记录写操作保护窗口，防止离线回收误删在途对象。"}

    upload_id: Mapped[str] = mapped_column(String(32), primary_key=True, comment="单次上传保护的唯一标识。")
    object_key: Mapped[str] = mapped_column(String(512), index=True, comment="受保护的 MinIO 对象键。")
    stopped_at: Mapped[float | None] = mapped_column(Float, nullable=True, comment="上传写请求退出时的单调时间戳；仍在写入时为空。")


class _ExecutionRow(_Base):
    """保存一次执行的当前权威状态与纯文本交付结果。"""

    __tablename__ = "exec_executions"
    __table_args__ = {"comment": "执行主账本：保存状态、预算、当前要求及最终文本答复。"}

    execution_id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="执行任务稳定唯一标识。")
    user_id: Mapped[str] = mapped_column(String(255), comment="可信入口提供的归属用户标识，用于查询隔离。")
    state: Mapped[str] = mapped_column(String(16), nullable=False, comment="执行生命周期状态，仅 running、paused 或 ended。")
    outcome: Mapped[str | None] = mapped_column(String(16), comment="终态结果；执行未结束时为空。")
    epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="当前执行代次，供条件提交防止过期写入。")
    pending_control: Mapped[str | None] = mapped_column(String(16), comment="待在执行检查点落地的挂起控制动作。")
    lease_holder: Mapped[str | None] = mapped_column(String(64), comment="当前持有执行租约的 Worker 实例标识。")
    lease_expires_at: Mapped[float | None] = mapped_column(Float(53), comment="当前执行租约过期的数据库时间戳。")
    dependencies_json: Mapped[list[str] | None] = mapped_column(JSON, nullable=True, comment="创建时验证通过的前序依赖执行标识列表。")
    context_execution_ids_json: Mapped[list[str] | None] = mapped_column(JSON, nullable=True, comment="调用方传入的有序关联前序执行列表。")
    coordination_phase: Mapped[str] = mapped_column(String(32), nullable=False, default="none", server_default="none", comment="执行内部协调阶段。")
    completion_scope: Mapped[str] = mapped_column(String(32), nullable=False, default="goal_delivery", server_default="goal_delivery", comment="本执行承诺完成的范围。")
    superseded_by_execution_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="接棒收口本执行的后继执行标识。")
    barrier_by_execution_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="当前暂时阻断本执行派发的后继执行标识。")
    barrier_expires_at: Mapped[float | None] = mapped_column(Float(53), nullable=True, comment="可逆派发屏障到期时间。")
    handover_command_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True, comment="前序执行在安全停点应执行的交接命令。")
    source_snapshot_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="本执行实际绑定消费的来源阶段快照。")
    latest_snapshot_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="本执行最近提交的阶段快照。")
    cumulative_context_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True, comment="跨轮接力累计的目标、附件与待办上下文。")
    authorized_tools_json: Mapped[list[str] | None] = mapped_column(JSON, nullable=True, comment="当前仍然有效的外部工具授权清单。")
    skill_bindings_json: Mapped[list[dict[str, str]] | None] = mapped_column(JSON, nullable=True, comment="当前锁定版本与摘要的 Skill 绑定列表。")
    pause_reason: Mapped[str | None] = mapped_column(Text, nullable=True, comment="执行进入 paused 状态时向调用方说明的阻塞原因。")
    pending_confirmation_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True, comment="写操作等待人工确认的脱敏摘要（不含凭据）。")
    confirmed_operations_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True, comment="已消费的写操作确认记录（防重放与传递审批结果）。")
    input_files_json: Mapped[list[dict[str, str]] | None] = mapped_column(JSON(none_as_null=True), nullable=True, comment="本次执行的有序输入附件引用。")
    verification_rule: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="本次执行绑定的专项核验规则。")
    verification_json: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True, comment="服务侧独立核验证据与规则摘要。")
    intent_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="当前有效要求版本。")
    used_model_steps: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="已消耗模型步数。")
    max_model_steps: Mapped[int] = mapped_column(Integer, nullable=False, comment="创建时固定的最大模型步数预算。")
    goal: Mapped[str] = mapped_column(Text, nullable=False, comment="调用方提交的执行目标。")
    system_prompt: Mapped[str | None] = mapped_column(Text, comment="调用方可选的系统提示词。")
    final_answer: Mapped[str | None] = mapped_column(Text, comment="成功完成时交付给调用方的文本答复。")
    failure_reason: Mapped[str | None] = mapped_column(Text, comment="失败终态的安全原因摘要，不存模型异常原文。")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, comment="执行受理时间。")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, comment="最近一次业务状态提交时间。")


class _ToolActionRow(_Base):
    """保存沙箱或工具动作的一次性执行结果，避免故障接管后重复执行。"""

    __tablename__ = "exec_tool_actions"
    __table_args__ = {"comment": "工具动作账本：按动作标识记录单次工具调用的执行状态与退出码。"}

    action_id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="幂等工具动作唯一标识。")
    execution_id: Mapped[str] = mapped_column(String(64), index=True, comment="所属执行的唯一标识。")
    epoch: Mapped[int] = mapped_column(comment="发起该工具动作时的执行代次。")
    intent_version: Mapped[int] = mapped_column(comment="发起该工具动作时对应的要求版本。")
    tool: Mapped[str] = mapped_column(String(128), comment="工具名称（含已注册工具及同名消歧后缀）。")
    status: Mapped[str] = mapped_column(String(16), comment="动作执行状态。")
    exit_code: Mapped[int | None] = mapped_column(comment="工具进程的退出码，适用时记录。")


class _ControlRow(_Base):
    """保存单次执行的幂等控制请求及生效顺序。"""

    __tablename__ = "exec_controls"
    __table_args__ = (
        UniqueConstraint("execution_id", "intent_version"),
        {"comment": "执行控制指令账本：按请求标识去重并串行编号生效意图版本。"},
    )

    execution_id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="目标执行的唯一标识。")
    request_id: Mapped[str] = mapped_column(String(255), primary_key=True, comment="调用方提交的幂等控制请求标识。")
    intent_version: Mapped[int] = mapped_column(Integer, comment="本次控制推进后对应的要求版本号。")
    action: Mapped[str] = mapped_column(String(16), comment="控制动作类型，如 cancel、pause、resume、supplement、correct。")
    applied: Mapped[bool] = mapped_column(comment="该控制指令是否已实际生效或由检查点消费。")
    text: Mapped[str | None] = mapped_column(Text, comment="补充或纠偏控制指令携带的用户文本。")
    grant_tools_json: Mapped[list[str] | None] = mapped_column(JSON, nullable=True, comment="本次控制请求新增授予的外部工具权限列表。")
    revoke_tools_json: Mapped[list[str] | None] = mapped_column(JSON, nullable=True, comment="本次控制请求撤销的外部工具权限列表。")
    file_inputs_json: Mapped[list[dict[str, str]] | None] = mapped_column(JSON, nullable=True, comment="本次控制请求补充挂载的本地文件输入列表。")
    skill_overrides_json: Mapped[list[dict[str, str]] | None] = mapped_column(JSON, nullable=True, comment="调用方显式指定切换版本的 Skill 覆盖列表。")
    confirm_operation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="本次控制请求确认或拒绝的写操作标识。")
    confirm_decision: Mapped[str | None] = mapped_column(String(16), nullable=True, comment="写操作确认决定（approve 或 reject）。")


class _BatchShardRow(_Base):
    """保存 C1 大文件分批处理每批新增产出的不可变分片引用与覆盖范围。"""

    __tablename__ = "exec_batch_shards"
    __table_args__ = {"comment": "批量分片账本：按批次记录新增 MinIO 分片对象键、记录覆盖范围与核验结果，支持冷恢复复用。"}

    execution_id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="所属执行的唯一标识。")
    batch_index: Mapped[int] = mapped_column(Integer, primary_key=True, comment="从 0 开始的批次序号。")
    input_version: Mapped[str] = mapped_column(String(128), nullable=False, comment="该分片依据的输入版本摘要。")
    rule_version: Mapped[str] = mapped_column(String(128), nullable=False, comment="该分片依据的处理规则版本。")
    start_record: Mapped[int] = mapped_column(Integer, nullable=False, comment="该分片覆盖的起始记录序号（含）。")
    end_record: Mapped[int] = mapped_column(Integer, nullable=False, comment="该分片覆盖的结束记录序号（含）。")
    is_cumulative: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, comment="是否为从头累计产物（False 表示单批增量）。")
    object_key: Mapped[str] = mapped_column(String(512), nullable=False, comment="MinIO 中存储该分片的不可变对象键。")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, comment="分片字节的 SHA-256 摘要。")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, comment="分片字节大小。")
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, comment="该分片是否已通过服务侧独立核验。")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, comment="分片登记时间。")


class _StageSnapshotRow(_Base):
    """保存可跨执行继承的不可变阶段现场与产物清单。"""

    __tablename__ = "exec_stage_snapshots"
    __table_args__ = {"comment": "阶段快照账本：保存工作区归档、阶段产物和现场进展摘要。"}

    snapshot_id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="阶段快照稳定唯一标识。")
    execution_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True, comment="产出该快照的来源执行标识。")
    epoch: Mapped[int] = mapped_column(Integer, nullable=False, comment="固化快照时的执行代次。")
    intent_version: Mapped[int] = mapped_column(Integer, nullable=False, comment="固化快照时的要求版本。")
    trigger_reason: Mapped[str] = mapped_column(String(32), nullable=False, comment="阶段快照固化原因。")
    input_files_json: Mapped[list[dict]] = mapped_column(JSON, nullable=False, comment="继承及自有的原始输入附件清单。")
    workspace_object_key: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="工作区归档对象键。")
    workspace_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True, comment="工作区归档 SHA-256。")
    workspace_size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="工作区归档字节数。")
    stage_artifacts_json: Mapped[list[dict]] = mapped_column(JSON, nullable=False, comment="可独立展示和下载的阶段产物清单。")
    progress_json: Mapped[dict] = mapped_column(JSON, nullable=False, comment="阶段进展、待办及不确定动作摘要。")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, comment="快照提交时间。")


class _ExecutionEventRow(_Base):
    """只追加保存执行阶段汇报与内核轨迹事件，供历史回放与 SSE 断点续传。"""

    __tablename__ = "exec_events"
    __table_args__ = {"comment": "执行事件轨迹账本：按单执行单调序号保存脱敏阶段汇报与步骤明细。"}

    execution_id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="所属执行的稳定唯一标识。")
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, comment="单次执行内严格递增的事件序号。")
    step_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="所属模型步序号。")
    audience: Mapped[str] = mapped_column(String(16), nullable=False, comment="受众分类：user_report 或 trace。")
    event_type: Mapped[str] = mapped_column(String(32), nullable=False, comment="结构化事件类型。")
    phase: Mapped[str] = mapped_column(String(32), nullable=False, comment="面向用户的业务阶段标识。")
    status: Mapped[str] = mapped_column(String(16), nullable=False, comment="事件状态：running/succeeded/failed/paused/info。")
    title: Mapped[str] = mapped_column(String(255), nullable=False, comment="简明可读事件标题。")
    detail: Mapped[str | None] = mapped_column(Text, nullable=True, comment="可选补充说明文本。")
    payload_json: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True, comment="脱敏后的结构化事件明细，严禁包含凭据。")
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="动作耗时（毫秒）。")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, comment="事件落库时间（UTC）。")


class _SchemaMigrationRow(_Base):
    """记录已应用的 A1 账本结构版本。"""

    __tablename__ = "sys_schema_migrations"
    __table_args__ = {"comment": "数据库结构迁移版本账本。"}

    version: Mapped[int] = mapped_column(Integer, primary_key=True, comment="最后已成功应用的迁移版本。")
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, comment="迁移应用完成时间。")


class _RequestReceiptRow(_Base):
    """保存创建请求的幂等回执与内容摘要。"""

    __tablename__ = "exec_request_receipts"
    __table_args__ = (
        UniqueConstraint("user_id", "request_id", name="uq_receipt_user_request"),
        {"comment": "请求回执账本：唯一约束保证同一用户请求只受理一次。"},
    )

    receipt_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="请求去重回执的内部唯一标识。")
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, comment="请求归属用户。")
    request_id: Mapped[str] = mapped_column(String(255), nullable=False, comment="调用方提供的幂等请求标识。")
    execution_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="首次受理时绑定的执行标识。")
    payload_digest: Mapped[str] = mapped_column(String(64), nullable=False, comment="规范化请求载荷摘要，用于检测同号异容。")
    receipt_payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, comment="首次受理时返回的稳定回执载荷。")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, comment="回执首次保存时间。")


class SqlAlchemyExecutionRepository:
    """执行仓储端口的 SQLAlchemy 实现。"""

    def __init__(self, engine: Engine) -> None:
        """绑定同步数据库引擎，并为每次短事务创建独立 Session。"""
        self._engine = engine
        self._sessions = sessionmaker(engine, expire_on_commit=False)
        self._write_lock = Lock() if engine.dialect.name == "sqlite" else nullcontext()
        self._sqlite_lock_file: BinaryIO | None = None

    @classmethod
    def from_dsn(cls, dsn: str) -> SqlAlchemyExecutionRepository:
        """从 SQLAlchemy DSN 创建引擎；PostgreSQL 使用 psycopg 3 驱动。"""
        normalized = dsn.replace("postgresql+asyncpg://", "postgresql+psycopg://", 1)
        if normalized.startswith("postgresql://"):
            normalized = normalized.replace("postgresql://", "postgresql+psycopg://", 1)
        return cls(create_engine(normalized, pool_pre_ping=True))

    def start(self) -> None:
        """在接收请求前取得 SQLite 进程锁并初始化业务库。"""
        if self._engine.dialect.name == "sqlite":
            self._lock_sqlite_file()
        try:
            self.create_schema()
        except BaseException:
            self.close()
            raise

    def _lock_sqlite_file(self) -> None:
        import fcntl

        database = self._engine.url.database
        if not database or database == ":memory:" or self._engine.url.query.get("uri"):
            raise RuntimeError("SQLite Worker 需要一个本地持久数据库文件")
        lock_file = open(str(Path(database).resolve()) + ".worker.lock", "ab")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            lock_file.close()
            if isinstance(error, BlockingIOError):
                raise RuntimeError("该 SQLite 数据库已有 Worker 持有进程锁") from None
            raise
        self._sqlite_lock_file = lock_file
        try:
            with self._engine.connect() as connection:
                if connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() != "wal":
                    raise RuntimeError("SQLite 数据库未能开启 WAL")
        except BaseException:
            self.close()
            raise

    @contextmanager
    def _write_transaction(self):
        with self._write_lock, self._sessions.begin() as session:
            yield session

    def create_schema(self) -> None:
        """
        功能：按版本表应用当前最小 schema migration，供服务启动前检查数据库。
        作用：校验数据库结构版本不高于当前 Worker，并在空库时初始化最小业务表。
        """
        try:
            with self._engine.begin() as connection:
                if connection.dialect.name == "postgresql":
                    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('agent-worker-schema'))"))
                _SchemaMigrationRow.__table__.create(connection, checkfirst=True)
                version = connection.scalar(
                    select(_SchemaMigrationRow.version).order_by(_SchemaMigrationRow.version.desc()).limit(1)
                )
                if version is not None and version > 16:
                    raise RuntimeError("数据库结构版本高于当前 Worker 支持版本")
                if version is None:
                    _Base.metadata.create_all(connection, checkfirst=True)
                    connection.execute(
                        _SchemaMigrationRow.__table__.insert().values(
                            version=1,
                            applied_at=datetime.now(timezone.utc),
                        )
                    )
                if version is None or version < 2:
                    if version is not None:
                        connection.execute(text(
                            "CREATE TABLE IF NOT EXISTS exec_file_jobs ("
                            "execution_id VARCHAR(64) PRIMARY KEY, "
                            "input_file_ids JSON NOT NULL, "
                            "recovery_record JSON, "
                            "artifact_manifest JSON)"
                        ))
                    connection.execute(
                        _SchemaMigrationRow.__table__.insert().values(
                            version=2, applied_at=datetime.now(timezone.utc),
                        )
                    )
                if version is None or version < 3:
                    _UploadedFileRow.__table__.create(connection, checkfirst=True)
                    connection.execute(
                        _SchemaMigrationRow.__table__.insert().values(
                            version=3, applied_at=datetime.now(timezone.utc),
                        )
                    )
                if version is None or version < 4:
                    if version is not None:
                        connection.execute(text("ALTER TABLE exec_executions ADD COLUMN lease_holder VARCHAR(64)"))
                        connection.execute(text("ALTER TABLE exec_executions ADD COLUMN lease_until FLOAT(53)"))
                    connection.execute(
                        _SchemaMigrationRow.__table__.insert().values(
                            version=4, applied_at=datetime.now(timezone.utc),
                        )
                    )
                if version is None or version < 5:
                    if version is not None:
                        connection.execute(text("ALTER TABLE exec_executions ADD COLUMN pending_control VARCHAR(16)"))
                    _ControlRow.__table__.create(connection, checkfirst=True)
                    connection.execute(
                        _SchemaMigrationRow.__table__.insert().values(
                            version=5, applied_at=datetime.now(timezone.utc),
                        )
                    )
                if version is None or version < 6:
                    _ToolActionRow.__table__.create(connection, checkfirst=True)
                    connection.execute(
                        _SchemaMigrationRow.__table__.insert().values(
                            version=6, applied_at=datetime.now(timezone.utc),
                        )
                    )
                if version is None or version < 7:
                    if version in (5, 6):
                        connection.execute(text("ALTER TABLE exec_controls ADD COLUMN text TEXT"))
                    connection.execute(
                        _SchemaMigrationRow.__table__.insert().values(
                            version=7, applied_at=datetime.now(timezone.utc),
                        )
                    )
                if version is None or version < 8:
                    if version is not None and version >= 2:
                        connection.execute(text("ALTER TABLE exec_file_jobs ADD COLUMN recovery_record JSON"))
                    connection.execute(
                        _SchemaMigrationRow.__table__.insert().values(
                            version=8, applied_at=datetime.now(timezone.utc),
                        )
                    )
                if version is None or version < 9:
                    if version is not None:
                        connection.execute(text(
                            "CREATE TABLE IF NOT EXISTS exec_file_graph_checkpoints ("
                            "execution_id VARCHAR(64) PRIMARY KEY, "
                            "snapshot JSON NOT NULL)"
                        ))
                    connection.execute(_SchemaMigrationRow.__table__.insert().values(
                        version=9, applied_at=datetime.now(timezone.utc),
                    ))
                if version is None or version < 10:
                    _ObjectUpload.__table__.create(connection, checkfirst=True)
                    connection.execute(_SchemaMigrationRow.__table__.insert().values(
                        version=10, applied_at=datetime.now(timezone.utc),
                    ))
                if version is None or version < 11:
                    # 统一将历史租约到期列名迁为规范字典中的 lease_expires_at（空库建表已直接使用新列名）。
                    if version is not None and 4 <= version < 11:
                        connection.execute(
                            text("ALTER TABLE exec_executions RENAME COLUMN lease_until TO lease_expires_at")
                        )
                    connection.execute(_SchemaMigrationRow.__table__.insert().values(
                        version=11, applied_at=datetime.now(timezone.utc),
                    ))
                if version is None or version < 12:
                    # 阶段 C 结构升级：增加依赖/授权/Skill绑定/暂停原因列及批量分片表。
                    if version is not None:
                        db_inspector = inspect(connection)
                        exec_cols = {col["name"] for col in db_inspector.get_columns("exec_executions")}
                        if "dependencies_json" not in exec_cols:
                            connection.execute(text("ALTER TABLE exec_executions ADD COLUMN dependencies_json JSON"))
                        if "authorized_tools_json" not in exec_cols:
                            connection.execute(text("ALTER TABLE exec_executions ADD COLUMN authorized_tools_json JSON"))
                        if "skill_bindings_json" not in exec_cols:
                            connection.execute(text("ALTER TABLE exec_executions ADD COLUMN skill_bindings_json JSON"))
                        if "pause_reason" not in exec_cols:
                            connection.execute(text("ALTER TABLE exec_executions ADD COLUMN pause_reason TEXT"))
                        if db_inspector.has_table("exec_controls"):
                            ctrl_cols = {col["name"] for col in db_inspector.get_columns("exec_controls")}
                            if "grant_tools_json" not in ctrl_cols:
                                connection.execute(text("ALTER TABLE exec_controls ADD COLUMN grant_tools_json JSON"))
                            if "revoke_tools_json" not in ctrl_cols:
                                connection.execute(text("ALTER TABLE exec_controls ADD COLUMN revoke_tools_json JSON"))
                            if "file_inputs_json" not in ctrl_cols:
                                connection.execute(text("ALTER TABLE exec_controls ADD COLUMN file_inputs_json JSON"))
                            if "skill_overrides_json" not in ctrl_cols:
                                connection.execute(text("ALTER TABLE exec_controls ADD COLUMN skill_overrides_json JSON"))
                    _BatchShardRow.__table__.create(connection, checkfirst=True)
                    connection.execute(_SchemaMigrationRow.__table__.insert().values(
                        version=12, applied_at=datetime.now(timezone.utc),
                    ))
                if version is None or version < 13:
                    # 用户消息介入与阶段接力结构升级。逐列检查使迁移可在部分完成后安全重试。
                    if version is not None:
                        db_inspector = inspect(connection)
                        exec_cols = {col["name"] for col in db_inspector.get_columns("exec_executions")}
                        intervention_columns = (
                            ("context_execution_ids_json", "JSON"),
                            ("coordination_phase", "VARCHAR(32) NOT NULL DEFAULT 'none'"),
                            ("completion_scope", "VARCHAR(32) NOT NULL DEFAULT 'goal_delivery'"),
                            ("superseded_by_execution_id", "VARCHAR(64)"),
                            ("barrier_by_execution_id", "VARCHAR(64)"),
                            ("barrier_expires_at", "FLOAT(53)"),
                            ("handover_command_json", "JSON"),
                            ("source_snapshot_id", "VARCHAR(64)"),
                            ("latest_snapshot_id", "VARCHAR(64)"),
                            ("cumulative_context_json", "JSON"),
                        )
                        for column_name, column_type in intervention_columns:
                            if column_name not in exec_cols:
                                connection.execute(text(
                                    f"ALTER TABLE exec_executions ADD COLUMN {column_name} {column_type}"
                                ))
                    _StageSnapshotRow.__table__.create(connection, checkfirst=True)
                    connection.execute(_SchemaMigrationRow.__table__.insert().values(
                        version=13, applied_at=datetime.now(timezone.utc),
                    ))
                if version is None or version < 14:
                    if version is not None:
                        self._migrate_to_v14(connection)
                    connection.execute(_SchemaMigrationRow.__table__.insert().values(
                        version=14, applied_at=datetime.now(timezone.utc),
                    ))
                if version is None or version < 15:
                    if version is not None:
                        self._migrate_to_v15(connection)
                    connection.execute(_SchemaMigrationRow.__table__.insert().values(
                        version=15, applied_at=datetime.now(timezone.utc),
                    ))
                if version is None or version < 16:
                    if version is not None:
                        self._migrate_to_v16(connection)
                    connection.execute(_SchemaMigrationRow.__table__.insert().values(
                        version=16, applied_at=datetime.now(timezone.utc),
                    ))
        except IntegrityError:
            # 并发启动初始化空库时，可能被另一实例抢先写入版本号；回读确认版本兼容即可。
            with self._engine.connect() as connection:
                version = connection.scalar(
                    select(_SchemaMigrationRow.version).order_by(_SchemaMigrationRow.version.desc()).limit(1)
                )
                if version is None:
                    raise
                if version > 16:
                    raise RuntimeError("数据库结构版本高于当前 Worker 支持版本") from None

    @staticmethod
    def _parse_json_value(value: Any) -> Any:
        if isinstance(value, str):
            return json.loads(value)
        return value

    def _migrate_to_v16(self, connection) -> None:
        """为存量库幂等创建执行事件轨迹表 exec_events。"""
        _ExecutionEventRow.__table__.create(connection, checkfirst=True)

    def _migrate_to_v15(self, connection) -> None:
        """为 exec_executions 与 exec_controls 增量补充写操作确认（pending_confirmation）相关列。"""
        db_inspector = inspect(connection)
        exec_cols = {col["name"] for col in db_inspector.get_columns("exec_executions")}
        for column_name, column_type in (
            ("pending_confirmation_json", "JSON"),
            ("confirmed_operations_json", "JSON"),
        ):
            if column_name not in exec_cols:
                connection.execute(text(f"ALTER TABLE exec_executions ADD COLUMN {column_name} {column_type}"))

        if db_inspector.has_table("exec_controls"):
            ctrl_cols = {col["name"] for col in db_inspector.get_columns("exec_controls")}
            for column_name, column_type in (
                ("confirm_operation_id", "VARCHAR(64)"),
                ("confirm_decision", "VARCHAR(16)"),
            ):
                if column_name not in ctrl_cols:
                    connection.execute(text(f"ALTER TABLE exec_controls ADD COLUMN {column_name} {column_type}"))
        if connection.dialect.name == "postgresql" and db_inspector.has_table("exec_tool_actions"):
            connection.execute(text("ALTER TABLE exec_tool_actions ALTER COLUMN tool TYPE VARCHAR(128)"))

    def _migrate_to_v14(self, connection) -> None:
        """将旧版 exec_file_jobs 与 exec_file_graph_checkpoints 数据迁移至 exec_artifacts / exec_checkpoints / exec_executions 并清理旧表。"""
        db_inspector = inspect(connection)
        exec_cols = {col["name"] for col in db_inspector.get_columns("exec_executions")}
        for column_name, column_type in (
            ("input_files_json", "JSON"),
            ("verification_rule", "VARCHAR(128)"),
            ("verification_json", "JSON"),
        ):
            if column_name not in exec_cols:
                connection.execute(text(f"ALTER TABLE exec_executions ADD COLUMN {column_name} {column_type}"))

        _ArtifactRow.__table__.create(connection, checkfirst=True)
        _CheckpointRow.__table__.create(connection, checkfirst=True)
        now = datetime.now(timezone.utc)

        if db_inspector.has_table("exec_file_jobs"):
            rows = connection.execute(
                text("SELECT execution_id, input_file_ids, recovery_record, artifact_manifest FROM exec_file_jobs")
            ).fetchall()
            for eid, raw_inputs, raw_recovery, raw_manifest in rows:
                inputs_obj = self._parse_json_value(raw_inputs) or {}
                recovery_obj = self._parse_json_value(raw_recovery)
                manifest_obj = self._parse_json_value(raw_manifest)
                input_list = inputs_obj.get("inputs") or []
                rule = inputs_obj.get("rule")
                verification_obj = None
                if isinstance(manifest_obj, dict) and ("checks" in manifest_obj or "rule" in manifest_obj):
                    verification_obj = {
                        "rule_version": manifest_obj.get("rule", "general.file_analysis.v1"),
                        "input_versions": manifest_obj.get("inputs", []),
                        "checks": manifest_obj.get("checks", []),
                    }
                    if manifest_obj.get("sha256"):
                        verification_obj["artifact_version"] = manifest_obj["sha256"]
                    if manifest_obj.get("records") is not None:
                        verification_obj["records"] = manifest_obj["records"]

                connection.execute(
                    update(_ExecutionRow)
                    .where(_ExecutionRow.execution_id == eid)
                    .values(
                        input_files_json=input_list if input_list else None,
                        verification_rule=rule,
                        verification_json=verification_obj,
                    )
                )
                if recovery_obj is not None:
                    existing_cp = connection.execute(
                        select(_CheckpointRow.execution_id).where(_CheckpointRow.execution_id == eid)
                    ).first()
                    if existing_cp is None:
                        connection.execute(
                            _CheckpointRow.__table__.insert().values(
                                execution_id=eid, recovery_record=recovery_obj,
                            )
                        )
                    else:
                        connection.execute(
                            update(_CheckpointRow)
                            .where(_CheckpointRow.execution_id == eid)
                            .values(recovery_record=recovery_obj)
                        )
                if isinstance(manifest_obj, dict) and manifest_obj.get("object_key"):
                    connection.execute(
                        _ArtifactRow.__table__.insert().values(
                            execution_id=eid,
                            artifact_id="result",
                            snapshot_id=None,
                            artifact_kind="final",
                            role=manifest_obj.get("role", "primary"),
                            filename=manifest_obj.get("filename", "result.csv"),
                            path=manifest_obj.get("path"),
                            content_type=manifest_obj.get("content_type", "application/octet-stream"),
                            size_bytes=int(manifest_obj.get("size_bytes", manifest_obj.get("size", 0))),
                            sha256=manifest_obj.get("sha256", ""),
                            object_key=manifest_obj["object_key"],
                            is_verified=bool(manifest_obj.get("is_verified", True)),
                            description=manifest_obj.get("description"),
                            sort_order=0,
                            created_at=now,
                        )
                    )

        if db_inspector.has_table("exec_file_graph_checkpoints"):
            cp_rows = connection.execute(
                text("SELECT execution_id, snapshot FROM exec_file_graph_checkpoints")
            ).fetchall()
            for eid, raw_snap in cp_rows:
                snap_obj = self._parse_json_value(raw_snap)
                existing_cp = connection.execute(
                    select(_CheckpointRow.execution_id).where(_CheckpointRow.execution_id == eid)
                ).first()
                if existing_cp is None:
                    connection.execute(
                        _CheckpointRow.__table__.insert().values(
                            execution_id=eid, graph_snapshot=snap_obj,
                        )
                    )
                else:
                    connection.execute(
                        update(_CheckpointRow)
                        .where(_CheckpointRow.execution_id == eid)
                        .values(graph_snapshot=snap_obj)
                    )

        if db_inspector.has_table("exec_stage_snapshots"):
            latest_snap_rows = connection.execute(
                select(_ExecutionRow.execution_id, _ExecutionRow.latest_snapshot_id)
                .where(_ExecutionRow.latest_snapshot_id.is_not(None))
            ).fetchall()
            latest_map = {snap_id: eid for eid, snap_id in latest_snap_rows if snap_id}
            if latest_map:
                snap_rows = connection.execute(
                    select(
                        _StageSnapshotRow.snapshot_id,
                        _StageSnapshotRow.execution_id,
                        _StageSnapshotRow.stage_artifacts_json,
                        _StageSnapshotRow.created_at,
                    ).where(_StageSnapshotRow.snapshot_id.in_(list(latest_map.keys())))
                ).fetchall()
                for snap_id, eid, raw_arts, snap_created in snap_rows:
                    arts = self._parse_json_value(raw_arts) or []
                    for idx, item in enumerate(arts):
                        if not isinstance(item, dict) or not item.get("object_key"):
                            continue
                        connection.execute(
                            _ArtifactRow.__table__.insert().values(
                                execution_id=eid,
                                artifact_id=f"stage_{idx}",
                                snapshot_id=snap_id,
                                artifact_kind="stage",
                                role=item.get("role", "supporting"),
                                filename=item.get("filename", f"stage_{idx}.bin"),
                                path=item.get("path"),
                                content_type=item.get("content_type", "application/octet-stream"),
                                size_bytes=int(item.get("size_bytes", item.get("size", 0))),
                                sha256=item.get("sha256", ""),
                                object_key=item["object_key"],
                                is_verified=bool(item.get("is_verified", False)),
                                description=item.get("description"),
                                sort_order=1000 + idx,
                                created_at=snap_created or now,
                            )
                        )

        connection.execute(text("DROP TABLE IF EXISTS exec_file_jobs"))
        connection.execute(text("DROP TABLE IF EXISTS exec_file_graph_checkpoints"))

    @contextmanager
    def protect_object_upload(self, object_key: str):
        """写请求开始前登记保护，SDK 调用退出后记录停写时间。"""
        upload_id = uuid4().hex
        with self._write_transaction() as session:
            session.add(_ObjectUpload(upload_id=upload_id, object_key=object_key))
        try:
            yield
        finally:
            with self._write_transaction() as session:
                session.execute(update(_ObjectUpload).where(
                    _ObjectUpload.upload_id == upload_id,
                ).values(stopped_at=self._database_seconds()))

    @staticmethod
    def _recovery_keys(record: dict | None) -> set[str]:
        """提取恢复记录中仍可读取的对象键。"""
        if not record:
            return set()
        keys = {
            record[field]["key"]
            for field in ("workspace", "candidate_object")
            if field in record and isinstance(record[field], dict) and record[field].get("key")
        }
        for item in record.get("delivered_objects") or ():
            if isinstance(item, dict) and item.get("key"):
                keys.add(item["key"])
        return keys

    @staticmethod
    def _confirm_object_references(session, keys) -> None:
        """引用与已停写保护在同一事务交接，并保留其他在途上传。"""
        if keys:
            session.execute(delete(_ObjectUpload).where(
                _ObjectUpload.object_key.in_(keys),
                _ObjectUpload.stopped_at.is_not(None),
            ))

    def _retire_recovery_objects(self, session, before, after=None) -> None:
        """从引用失效之日起重新计算保留期，与业务更新共用事务。"""
        for object_key in self._recovery_keys(before) - self._recovery_keys(after):
            session.add(_ObjectUpload(
                upload_id=uuid4().hex,
                object_key=object_key,
                stopped_at=session.scalar(select(self._database_seconds())),
            ))

    def collect_unreferenced_objects(self, store) -> int:
        """在全部 Worker 停写后清理超过七天的已登记对象。"""
        with self._write_transaction() as session:
            # 维护命令的前置条件是写入端已退出，崩溃留下的保护从此刻起重新计时。
            session.execute(update(_ObjectUpload).where(
                _ObjectUpload.stopped_at.is_(None)
            ).values(stopped_at=self._database_seconds()))
            cutoff = session.scalar(select(self._database_seconds())) - 7 * 86400
            references = set(session.scalars(select(_UploadedFileRow.object_key)))
            references.update(session.scalars(select(_BatchShardRow.object_key)))
            for raw_inputs in session.scalars(
                select(_ExecutionRow.input_files_json).where(_ExecutionRow.input_files_json.is_not(None))
            ):
                references.update(item["object_key"] for item in raw_inputs if isinstance(item, dict) and item.get("object_key"))
            for cp in session.scalars(select(_CheckpointRow)):
                references.update(self._recovery_keys(cp.recovery_record))
            references.update(session.scalars(select(_ArtifactRow.object_key)))
            references.update(self._stage_snapshot_object_keys(session))
            candidates = list(session.scalars(
                select(_ObjectUpload.object_key)
                .group_by(_ObjectUpload.object_key)
                .having(
                    func.count() == func.count(_ObjectUpload.stopped_at),
                    func.max(_ObjectUpload.stopped_at) <= cutoff,
                )
            ))
        removed = 0
        for key in candidates:
            if key in references:
                continue
            store.remove_object(key)
            with self._write_transaction() as session:
                session.query(_ObjectUpload).filter_by(object_key=key).delete()
            removed += 1
        return removed

    @staticmethod
    def _stage_snapshot_object_keys(session) -> set[str]:
        references = set(session.scalars(select(_StageSnapshotRow.workspace_object_key).where(
            _StageSnapshotRow.workspace_object_key.is_not(None),
        )))
        for input_files, stage_artifacts in session.execute(
            select(_StageSnapshotRow.input_files_json, _StageSnapshotRow.stage_artifacts_json)
        ):
            references.update(item["object_key"] for item in input_files if item.get("object_key"))
            references.update(item["object_key"] for item in stage_artifacts if item.get("object_key"))
        return references

    def list_referenced_object_keys(self) -> set[str]:
        """返回执行账本当前引用的全部对象键，供离线 MinIO 对账回收使用。"""
        with self._sessions() as session:
            references = set(session.scalars(select(_UploadedFileRow.object_key)))
            references.update(session.scalars(select(_BatchShardRow.object_key)))
            for raw_inputs in session.scalars(
                select(_ExecutionRow.input_files_json).where(_ExecutionRow.input_files_json.is_not(None))
            ):
                references.update(item["object_key"] for item in raw_inputs if isinstance(item, dict) and item.get("object_key"))
            for cp in session.scalars(select(_CheckpointRow)):
                references.update(self._recovery_keys(cp.recovery_record))
            references.update(session.scalars(select(_ArtifactRow.object_key)))
            references.update(self._stage_snapshot_object_keys(session))
            return references

    async def create_execution(self, command: CreateExecutionCommand) -> CreateExecutionResult:
        """将同步 SQLAlchemy 事务放在线程池中完成请求幂等创建。"""
        return await asyncio.to_thread(self._create_execution, command)

    async def get_execution(self, execution_id: str, user_id: str) -> ExecutionSnapshot | None:
        """按执行标识和用户归属查询，越权与不存在均返回空。"""
        return await asyncio.to_thread(self._get_execution, execution_id, user_id)

    async def get_context_executions(
        self, user_id: str, execution_ids: tuple[str, ...]
    ) -> tuple[ExecutionSnapshot, ...] | None:
        return await asyncio.to_thread(self._get_context_executions, user_id, execution_ids)

    def _get_context_executions(self, user_id: str, execution_ids: tuple[str, ...]):
        if not execution_ids:
            return ()
        if len(set(execution_ids)) != len(execution_ids):
            return None
        with self._sessions() as session:
            rows = {
                row.execution_id: row
                for row in session.scalars(select(_ExecutionRow).where(
                    _ExecutionRow.execution_id.in_(execution_ids),
                    _ExecutionRow.user_id == user_id,
                ))
            }
            if len(rows) != len(execution_ids):
                return None
            return tuple(_snapshot(rows[execution_id]) for execution_id in execution_ids)

    async def set_coordination_decision(
        self,
        execution_id: str,
        expected_epoch: int,
        expected_intent_version: int,
        expected_predecessors: tuple[tuple[str, str, str | None, int], ...],
        coordination_phase: str,
        completion_scope: str,
        handover_command: dict | None,
        cumulative_context: dict,
        target_snapshot_id: str | None,
    ) -> bool:
        return await asyncio.to_thread(
            self._set_coordination_decision,
            execution_id,
            expected_epoch,
            expected_intent_version,
            expected_predecessors,
            coordination_phase,
            completion_scope,
            handover_command,
            cumulative_context,
            target_snapshot_id,
        )

    def _set_coordination_decision(
        self, execution_id, expected_epoch, expected_intent_version,
        expected_predecessors, coordination_phase, completion_scope,
        handover_command, cumulative_context, target_snapshot_id,
    ) -> bool:
        with self._write_transaction() as session:
            target_id = handover_command.get("target_execution_id") if handover_command else None
            if handover_command is not None and target_id is None:
                return False
            if handover_command is not None and target_id not in {item[0] for item in expected_predecessors}:
                return False
            current = session.execute(update(_ExecutionRow).where(
                _ExecutionRow.execution_id == execution_id,
                _ExecutionRow.state == ExecutionState.RUNNING.value,
                _ExecutionRow.epoch == expected_epoch,
                _ExecutionRow.intent_version == expected_intent_version,
                _ExecutionRow.lease_expires_at > self._database_seconds(),
            ).values(intent_version=_ExecutionRow.intent_version).returning(_ExecutionRow)).scalar_one_or_none()
            if current is None:
                return False

            allowed_context_ids = set(current.context_execution_ids_json or ())
            if target_snapshot_id is not None:
                snapshot_row = session.get(_StageSnapshotRow, target_snapshot_id)
                if snapshot_row is None or snapshot_row.execution_id not in allowed_context_ids:
                    return False
                if target_id is not None and snapshot_row.execution_id != target_id:
                    return False

            predecessor_ids = [item[0] for item in expected_predecessors]
            rows = {
                row.execution_id: row
                for row in session.scalars(select(_ExecutionRow).where(
                    _ExecutionRow.execution_id.in_(predecessor_ids),
                ))
            } if predecessor_ids else {}
            for predecessor_id, state, outcome, intent_version in expected_predecessors:
                row = rows.get(predecessor_id)
                if (
                    row is None
                    or row.user_id != current.user_id
                    or predecessor_id not in allowed_context_ids
                    or (row.state, row.outcome, row.intent_version) != (state, outcome, intent_version)
                ):
                    return False

            # `handover_command_json` 仅用于向被介入的前序下发交接指令，绝不写到发起方自身。
            current.coordination_phase = coordination_phase
            current.completion_scope = completion_scope
            current.cumulative_context_json = cumulative_context
            current.updated_at = datetime.now(timezone.utc)

            self._release_owned_barriers(session, execution_id)
            resolved_snapshot_id = target_snapshot_id
            if handover_command is not None:
                target = rows[target_id]
                target_command = {**handover_command, "by_execution_id": execution_id}
                if target.state == ExecutionState.RUNNING.value:
                    target.barrier_by_execution_id = execution_id
                    target.barrier_expires_at = self._database_seconds() + 45
                    target.handover_command_json = target_command
                elif target.state == ExecutionState.PAUSED.value:
                    desired = handover_command.get("target_state")
                    resolved_snapshot_id = target_snapshot_id or target.latest_snapshot_id
                    if desired == "ended_incomplete":
                        target.state = ExecutionState.ENDED.value
                        target.outcome = ExecutionOutcome.INCOMPLETE.value
                        target.superseded_by_execution_id = execution_id
                        target.updated_at = datetime.now(timezone.utc)
                    elif desired == "ended_canceled":
                        target.state = ExecutionState.ENDED.value
                        target.outcome = ExecutionOutcome.CANCELED.value
                        target.updated_at = datetime.now(timezone.utc)
                        self._clear_file_recovery(session, target.execution_id)
                if resolved_snapshot_id is not None:
                    current.source_snapshot_id = resolved_snapshot_id
            elif resolved_snapshot_id is not None:
                current.source_snapshot_id = resolved_snapshot_id
            return True

    async def commit_stage_snapshot_and_handover(
        self,
        snapshot: StageSnapshot,
        target_state: ExecutionState | None,
        target_outcome: ExecutionOutcome | None = None,
        successor_execution_id: str | None = None,
        expected_intent_version: int | None = None,
    ) -> bool:
        return await asyncio.to_thread(
            self._commit_stage_snapshot_and_handover,
            snapshot,
            target_state,
            target_outcome,
            successor_execution_id,
            expected_intent_version,
        )

    async def get_stage_snapshot(self, snapshot_id: str) -> StageSnapshot | None:
        return await asyncio.to_thread(self._get_stage_snapshot, snapshot_id)

    def _get_stage_snapshot(self, snapshot_id: str) -> StageSnapshot | None:
        with self._sessions() as session:
            row = session.get(_StageSnapshotRow, snapshot_id)
            return _stage_snapshot(row) if row is not None else None

    async def list_stage_snapshots(self, execution_id: str) -> tuple[StageSnapshot, ...]:
        return await asyncio.to_thread(self._list_stage_snapshots, execution_id)

    def _list_stage_snapshots(self, execution_id: str) -> tuple[StageSnapshot, ...]:
        with self._sessions() as session:
            rows = session.scalars(select(_StageSnapshotRow).where(
                _StageSnapshotRow.execution_id == execution_id,
            ).order_by(_StageSnapshotRow.created_at.asc(), _StageSnapshotRow.snapshot_id.asc())).all()
            return tuple(_stage_snapshot(row) for row in rows)

    def _commit_stage_snapshot_and_handover(
        self, snapshot, target_state, target_outcome, successor_execution_id, expected_intent_version
    ) -> bool:
        intent_version = (
            snapshot.intent_version
            if expected_intent_version is None
            else expected_intent_version
        )
        if snapshot.intent_version != intent_version:
            return False

        with self._write_transaction() as session:
            source = session.execute(update(_ExecutionRow).where(
                _ExecutionRow.execution_id == snapshot.execution_id,
                _ExecutionRow.epoch == snapshot.epoch,
                _ExecutionRow.state == ExecutionState.RUNNING.value,
                _ExecutionRow.lease_expires_at > self._database_seconds(),
            ).values(epoch=_ExecutionRow.epoch).returning(_ExecutionRow)).scalar_one_or_none()
            if source is None:
                return False
            if source.intent_version != snapshot.intent_version and not (
                source.pending_control is not None
                and source.intent_version == snapshot.intent_version + 1
            ):
                return False
            if target_state is not None:
                validate_state_outcome_invariant(target_state, target_outcome)
                if target_state is ExecutionState.RUNNING and target_outcome is not None:
                    return False
            elif target_outcome is not None:
                return False
            if successor_execution_id is not None:
                successor = session.get(_ExecutionRow, successor_execution_id)
                if (
                    successor is None
                    or successor.user_id != source.user_id
                    or snapshot.execution_id not in (successor.context_execution_ids_json or ())
                ):
                    return False

            session.add(_StageSnapshotRow(
                snapshot_id=snapshot.snapshot_id,
                execution_id=snapshot.execution_id,
                epoch=snapshot.epoch,
                intent_version=snapshot.intent_version,
                trigger_reason=snapshot.trigger_reason,
                input_files_json=list(snapshot.input_files),
                workspace_object_key=snapshot.workspace_object_key,
                workspace_sha256=snapshot.workspace_sha256,
                workspace_size_bytes=snapshot.workspace_size_bytes,
                stage_artifacts_json=list(snapshot.stage_artifacts),
                progress_json=snapshot.progress,
                created_at=snapshot.created_at,
            ))
            source.latest_snapshot_id = snapshot.snapshot_id
            source.updated_at = datetime.now(timezone.utc)
            session.execute(
                delete(_ArtifactRow).where(
                    _ArtifactRow.execution_id == snapshot.execution_id,
                    _ArtifactRow.artifact_kind == "stage",
                )
            )
            for idx, item in enumerate(snapshot.stage_artifacts):
                if not isinstance(item, dict) or not item.get("object_key"):
                    continue
                session.add(
                    _ArtifactRow(
                        execution_id=snapshot.execution_id,
                        artifact_id=str(item.get("artifact_id") or f"stage_{idx}"),
                        snapshot_id=snapshot.snapshot_id,
                        artifact_kind="stage",
                        role=str(item.get("role") or "supporting"),
                        filename=str(item.get("filename") or f"stage_{idx}.bin"),
                        path=item.get("path"),
                        content_type=str(item.get("content_type") or "application/octet-stream"),
                        size_bytes=int(item.get("size_bytes", item.get("size", 0))),
                        sha256=str(item.get("sha256") or ""),
                        object_key=str(item["object_key"]),
                        is_verified=bool(item.get("is_verified", False)),
                        description=item.get("description"),
                        sort_order=1000 + idx,
                        created_at=snapshot.created_at,
                    )
                )
            keys = [item["object_key"] for item in snapshot.input_files if item.get("object_key")]
            keys.extend(item["object_key"] for item in snapshot.stage_artifacts if item.get("object_key"))
            if snapshot.workspace_object_key:
                keys.append(snapshot.workspace_object_key)
            self._confirm_object_references(session, keys)

            if target_state is not None:
                source.state = target_state.value
                source.outcome = target_outcome.value if target_outcome else None
                source.lease_holder = None
                source.lease_expires_at = None
                source.updated_at = datetime.now(timezone.utc)
                session.execute(update(_ToolActionRow).where(
                    _ToolActionRow.execution_id == snapshot.execution_id,
                    _ToolActionRow.epoch == snapshot.epoch,
                    _ToolActionRow.status == "started",
                ).values(status="unknown"))
                if target_state is ExecutionState.ENDED and target_outcome is not ExecutionOutcome.INCOMPLETE:
                    self._clear_file_recovery(session, snapshot.execution_id)
                if target_state is ExecutionState.ENDED:
                    self._release_owned_barriers(session, snapshot.execution_id)
            if successor_execution_id is not None:
                successor.source_snapshot_id = snapshot.snapshot_id
                if target_state is ExecutionState.ENDED and target_outcome is ExecutionOutcome.INCOMPLETE:
                    source.superseded_by_execution_id = successor_execution_id
            if not (target_state is None and source.pending_control is not None):
                source.barrier_by_execution_id = None
                source.barrier_expires_at = None
                source.handover_command_json = None
            return True

    async def get_execution_for_worker(self, execution_id: str) -> ExecutionSnapshot | None:
        """供内部执行回调按稳定标识读取待处理执行。"""
        return await asyncio.to_thread(self._get_execution_for_worker, execution_id)

    async def get_request_receipt(self, user_id: str, request_id: str) -> RequestReceipt | None:
        """读取指定用户与请求标识绑定的既有受理回执。"""
        return await asyncio.to_thread(self._get_receipt, user_id, request_id)

    async def commit_execution_step(self, command: CommitStepCommand) -> CommitOutcome:
        """在短事务中按执行代次和要求版本原子提交进度或终态。"""
        return await asyncio.to_thread(self._commit_execution_step, command)

    async def list_artifacts(self, execution_id: str) -> list[dict]:
        """按展示顺序返回某次执行已登记的全部产物元数据。"""
        def read() -> list[dict]:
            with self._sessions() as session:
                rows = session.scalars(
                    select(_ArtifactRow)
                    .where(_ArtifactRow.execution_id == execution_id)
                    .order_by(_ArtifactRow.sort_order.asc(), _ArtifactRow.artifact_id.asc())
                ).all()
                return [
                    {
                        "artifact_id": r.artifact_id,
                        "snapshot_id": r.snapshot_id,
                        "artifact_kind": r.artifact_kind,
                        "role": r.role,
                        "filename": r.filename,
                        "path": r.path,
                        "content_type": r.content_type,
                        "size_bytes": r.size_bytes,
                        "sha256": r.sha256,
                        "object_key": r.object_key,
                        "is_verified": r.is_verified,
                        "description": r.description,
                    }
                    for r in rows
                ]
        return await asyncio.to_thread(read)

    async def save_uploaded_file(
        self,
        user_id: str,
        file_id: str,
        filename: str,
        content_type: str,
        size_bytes: int,
        object_key: str,
    ) -> None:
        """
        功能：保存或更新用户已上传输入文件的原始文件名与类型元信息。
        """
        def write() -> None:
            now = datetime.now(timezone.utc)
            with self._write_transaction() as session:
                self._confirm_object_references(session, [object_key])
                existing = session.get(_UploadedFileRow, (user_id, file_id))
                if existing is None:
                    session.add(
                        _UploadedFileRow(
                            user_id=user_id,
                            file_id=file_id,
                            filename=filename,
                            content_type=content_type,
                            size_bytes=size_bytes,
                            object_key=object_key,
                            created_at=now,
                        )
                    )
                else:
                    existing.filename = filename
                    existing.content_type = content_type
                    existing.size_bytes = size_bytes
                    existing.object_key = object_key

        await asyncio.to_thread(write)

    async def get_uploaded_files(
        self, user_id: str, file_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """
        功能：按归属用户批量查询已上传输入文件元信息。
        """
        def read() -> dict[str, dict[str, Any]]:
            if not file_ids:
                return {}
            with self._sessions() as session:
                rows = session.scalars(
                    select(_UploadedFileRow).where(
                        _UploadedFileRow.user_id == user_id,
                        _UploadedFileRow.file_id.in_(file_ids),
                    )
                ).all()
                return {
                    row.file_id: {
                        "file_id": row.file_id,
                        "filename": row.filename,
                        "content_type": row.content_type,
                        "size_bytes": row.size_bytes,
                        "object_key": row.object_key,
                    }
                    for row in rows
                }

        return await asyncio.to_thread(read)

    def close(self) -> None:
        """释放数据库引擎连接池。"""
        with self._write_lock:
            self._engine.dispose()
            if self._sqlite_lock_file is not None:
                self._sqlite_lock_file.close()
                self._sqlite_lock_file = None

    def _create_execution(self, command: CreateExecutionCommand) -> CreateExecutionResult:
        """原子写入执行与回执；并发唯一冲突后读取胜者回执。"""
        existing = self._get_receipt(command.user_id, command.request_id)
        if existing:
            return self._deduplicated(command, existing)

        now = datetime.now(timezone.utc)
        receipt_payload = {"execution_id": command.execution_id, "state": ExecutionState.RUNNING.value}
        try:
            with self._write_transaction() as session:
                if command.dependencies:
                    # 创建前在同一个事务中整体核验所有依赖：存在、归属当前用户、已进入 ended。
                    # 任一项不满足均统一报“依赖不可用”，避免泄露他人执行是否存在。
                    unique_deps = tuple(dict.fromkeys(command.dependencies))
                    dep_rows = list(
                        session.scalars(
                            select(_ExecutionRow).where(
                                _ExecutionRow.execution_id.in_(unique_deps),
                                _ExecutionRow.user_id == command.user_id,
                            )
                        )
                    )
                    if len(dep_rows) != len(unique_deps) or any(
                        dep.state != ExecutionState.ENDED.value for dep in dep_rows
                    ):
                        raise RequestConflictError("依赖执行不可用")

                unique_context_ids = tuple(dict.fromkeys(command.context_execution_ids))
                context_rows = {}
                if unique_context_ids:
                    context_rows = {
                        dep.execution_id: dep
                        for dep in session.scalars(select(_ExecutionRow).where(
                            _ExecutionRow.execution_id.in_(unique_context_ids),
                            _ExecutionRow.user_id == command.user_id,
                        ))
                    }
                    if len(context_rows) != len(unique_context_ids):
                        raise RequestConflictError("关联前序执行不可用")

                row = _ExecutionRow(
                    execution_id=command.execution_id,
                    user_id=command.user_id,
                    state=ExecutionState.RUNNING.value,
                    outcome=None,
                    epoch=0,
                    intent_version=0,
                    used_model_steps=0,
                    max_model_steps=command.max_model_steps,
                    goal=command.goal,
                    system_prompt=command.system_prompt,
                    dependencies_json=list(command.dependencies) if command.dependencies else None,
                    context_execution_ids_json=list(unique_context_ids) if unique_context_ids else None,
                    coordination_phase="pending_intent" if unique_context_ids else "none",
                    authorized_tools_json=list(command.authorized_tools) if command.authorized_tools else None,
                    skill_bindings_json=list(command.skill_bindings) if command.skill_bindings else None,
                    input_files_json=list(command.file_inputs) if command.file_inputs else None,
                    verification_rule=command.file_rule,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                for predecessor in context_rows.values():
                    if predecessor.state == ExecutionState.RUNNING.value:
                        predecessor.barrier_by_execution_id = command.execution_id
                        predecessor.barrier_expires_at = self._database_seconds() + 45
                if command.file_inputs:
                    self._confirm_object_references(
                        session, [item["object_key"] for item in command.file_inputs],
                    )
                session.add(
                    _RequestReceiptRow(
                        user_id=command.user_id,
                        request_id=command.request_id,
                        execution_id=command.execution_id,
                        payload_digest=command.payload_digest,
                        receipt_payload=receipt_payload,
                        created_at=now,
                    )
                )
                session.flush()
                snapshot = _snapshot(row)
                receipt = RequestReceipt(
                    command.user_id,
                    command.request_id,
                    command.execution_id,
                    command.payload_digest,
                    receipt_payload,
                )
            return CreateExecutionResult(receipt, snapshot, False)
        except IntegrityError:
            # 并发首次提交中，唯一索引决定胜者；回滚后读取胜者回执并走同一领域裁决。
            existing = self._get_receipt(command.user_id, command.request_id)
            if existing is None:
                raise
            return self._deduplicated(command, existing)

    def _deduplicated(self, command: CreateExecutionCommand, existing: RequestReceipt) -> CreateExecutionResult:
        """复用领域去重裁决，确保同号异容不被仓储细节绕过。"""
        decision = evaluate_request_deduplication(
            user_id=command.user_id,
            request_id=command.request_id,
            payload_digest=command.payload_digest,
            existing_receipt=existing,
        )
        decision.raise_if_conflict()
        # 命中回执的目标标识来自回执，不来自本次重试载荷。
        execution = self._get_execution(existing.execution_id, command.user_id)
        if execution is None:
            raise RuntimeError("请求回执引用的执行记录不存在")
        return CreateExecutionResult(existing, execution, True)

    def _get_execution(self, execution_id: str, user_id: str) -> ExecutionSnapshot | None:
        """执行调用方范围内的归属过滤查询。"""
        with self._sessions() as session:
            row = session.scalar(
                select(_ExecutionRow).where(
                    _ExecutionRow.execution_id == execution_id,
                    _ExecutionRow.user_id == user_id,
                )
            )
            return _snapshot(row) if row else None

    def _get_execution_for_worker(self, execution_id: str) -> ExecutionSnapshot | None:
        """执行可信后台范围内的不带用户过滤读取。"""
        with self._sessions() as session:
            row = session.get(_ExecutionRow, execution_id)
            return _snapshot(row) if row else None

    def _get_receipt(self, user_id: str, request_id: str) -> RequestReceipt | None:
        """按唯一键读取首个受理回执。"""
        with self._sessions() as session:
            row = session.scalar(
                select(_RequestReceiptRow).where(
                    _RequestReceiptRow.user_id == user_id,
                    _RequestReceiptRow.request_id == request_id,
                )
            )
            if row is None:
                return None
            return RequestReceipt(
                row.user_id,
                row.request_id,
                row.execution_id,
                row.payload_digest,
                row.receipt_payload,
            )

    async def get_file_graph_checkpoint(self, execution_id: str) -> dict | None:
        return await asyncio.to_thread(self._get_file_graph_checkpoint, execution_id)

    def _get_file_graph_checkpoint(self, execution_id: str) -> dict | None:
        with self._sessions() as session:
            row = session.get(_CheckpointRow, execution_id)
            return row.graph_snapshot if row is not None else None

    async def save_file_graph_checkpoint(self, execution: ExecutionSnapshot, snapshot: dict) -> None:
        await asyncio.to_thread(self._save_file_graph_checkpoint, execution, snapshot)

    def _save_file_graph_checkpoint(self, execution: ExecutionSnapshot, snapshot: dict) -> None:
        with self._write_transaction() as session:
            if self._lock_business_dispatch(session, execution):
                row = session.get(_CheckpointRow, execution.execution_id)
                if row is None:
                    session.add(_CheckpointRow(execution_id=execution.execution_id, graph_snapshot=snapshot))
                else:
                    row.graph_snapshot = snapshot

    async def get_file_recovery(self, execution: ExecutionSnapshot) -> dict | None:
        return await asyncio.to_thread(self._get_file_recovery, execution)

    def _get_file_recovery(self, execution: ExecutionSnapshot) -> dict | None:
        with self._sessions() as session:
            return session.scalar(
                select(_CheckpointRow.recovery_record)
                .join(_ExecutionRow, _ExecutionRow.execution_id == _CheckpointRow.execution_id)
                .where(
                    _ExecutionRow.execution_id == execution.execution_id,
                    _ExecutionRow.epoch == execution.epoch,
                    _ExecutionRow.intent_version == execution.intent_version,
                )
            )

    async def save_file_recovery(self, execution: ExecutionSnapshot, record: dict) -> bool:
        return await asyncio.to_thread(self._save_file_recovery, execution, record)

    def _save_file_recovery(self, execution: ExecutionSnapshot, record: dict) -> bool:
        with self._write_transaction() as session:
            if not self._lock_inflight_authority(session, execution):
                return False
            cp = session.get(_CheckpointRow, execution.execution_id)
            if cp is None:
                cp = _CheckpointRow(execution_id=execution.execution_id)
                session.add(cp)
                session.flush()
            self._retire_recovery_objects(session, cp.recovery_record, record)
            cp.recovery_record = record
            self._confirm_object_references(session, self._recovery_keys(record))
            session.execute(
                update(_ToolActionRow)
                .where(
                    _ToolActionRow.execution_id == execution.execution_id,
                    _ToolActionRow.epoch == execution.epoch,
                    _ToolActionRow.status == "finished",
                )
                .values(status="checkpointed")
            )
            return True

    def _clear_file_recovery(self, session, execution_id: str) -> None:
        cp = session.get(_CheckpointRow, execution_id)
        if cp is not None:
            self._retire_recovery_objects(session, cp.recovery_record)
            cp.recovery_record = None

    async def has_unknown_tool_actions(self, execution_id: str) -> bool:
        return await asyncio.to_thread(self._has_unknown_tool_actions, execution_id)

    def _has_unknown_tool_actions(self, execution_id: str) -> bool:
        with self._sessions() as session:
            return bool(session.scalar(select(self._unknown_tool_exists(execution_id))))

    def _unknown_tool_exists(self, execution_id: str):
        return select(_ToolActionRow.action_id).where(
            _ToolActionRow.execution_id == execution_id,
            _ToolActionRow.status == "unknown",
        ).exists()

    async def requires_previous_workspace(self, execution: ExecutionSnapshot) -> bool:
        return await asyncio.to_thread(self._requires_previous_workspace, execution)

    def _requires_previous_workspace(self, execution: ExecutionSnapshot) -> bool:
        with self._sessions() as session:
            record = session.scalar(select(_CheckpointRow.recovery_record).where(
                _CheckpointRow.execution_id == execution.execution_id
            ))
            return bool(session.scalar(select(
                self._previous_writes_exist(execution, include_checkpointed=record is None)
            )))

    @staticmethod
    def _previous_writes_exist(execution: ExecutionSnapshot, *, include_checkpointed=False):
        return select(_ToolActionRow.action_id).where(
            _ToolActionRow.execution_id == execution.execution_id,
            _ToolActionRow.epoch < execution.epoch,
            _ToolActionRow.status.in_(("finished", "checkpointed") if include_checkpointed else ("finished",)),
            _ToolActionRow.tool.in_(("write", "bash", "str_replace", "file_download")),
        ).exists()

    async def begin_tool_action(self, execution: ExecutionSnapshot, action_id: str, tool: str) -> bool:
        return await asyncio.to_thread(self._begin_tool_action, execution, action_id, tool)

    def _begin_tool_action(self, execution: ExecutionSnapshot, action_id: str, tool: str) -> bool:
        with self._write_transaction() as session:
            if not self._lock_business_dispatch(session, execution):
                return False
            if session.scalar(select(
                self._unknown_tool_exists(execution.execution_id) | self._previous_writes_exist(execution)
            )):
                return False
            session.add(_ToolActionRow(
                action_id=action_id,
                execution_id=execution.execution_id,
                epoch=execution.epoch,
                intent_version=execution.intent_version,
                tool=tool,
                status="started",
            ))
            return True

    async def finish_tool_action(self, execution: ExecutionSnapshot, action_id: str, exit_code: int) -> None:
        await asyncio.to_thread(self._finish_tool_action, execution, action_id, exit_code)

    def _finish_tool_action(self, execution: ExecutionSnapshot, action_id: str, exit_code: int) -> None:
        with self._write_transaction() as session:
            if self._lock_inflight_authority(session, execution):
                session.execute(
                    update(_ToolActionRow)
                    .where(
                        _ToolActionRow.action_id == action_id,
                        _ToolActionRow.execution_id == execution.execution_id,
                        _ToolActionRow.epoch == execution.epoch,
                        _ToolActionRow.status == "started",
                    )
                    .values(status="finished", exit_code=exit_code)
                )

    def _lock_business_dispatch(self, session, execution: ExecutionSnapshot) -> bool:
        result = session.execute(
            update(_ExecutionRow)
            .where(
                _ExecutionRow.execution_id == execution.execution_id,
                _ExecutionRow.epoch == execution.epoch,
                _ExecutionRow.intent_version == execution.intent_version,
                _ExecutionRow.state == ExecutionState.RUNNING,
                _ExecutionRow.pending_control.is_(None),
                or_(
                    _ExecutionRow.barrier_by_execution_id.is_(None),
                    _ExecutionRow.barrier_expires_at <= self._database_seconds(),
                ),
                _ExecutionRow.handover_command_json.is_(None),
                _ExecutionRow.lease_expires_at > self._database_seconds(),
            )
            .values(intent_version=_ExecutionRow.intent_version)
        )
        return result.rowcount == 1

    def _lock_inflight_authority(self, session, execution: ExecutionSnapshot) -> bool:
        result = session.execute(
            update(_ExecutionRow)
            .where(
                _ExecutionRow.execution_id == execution.execution_id,
                _ExecutionRow.epoch == execution.epoch,
                _ExecutionRow.state == ExecutionState.RUNNING,
                _ExecutionRow.lease_expires_at > self._database_seconds(),
            )
            .values(epoch=_ExecutionRow.epoch)
        )
        return result.rowcount == 1

    async def accept_control(self, command: ControlCommand) -> ControlReceipt | None:
        return await asyncio.to_thread(self._accept_control, command)

    def _accept_control(self, command: ControlCommand) -> ControlReceipt | None:
        with self._write_transaction() as session:
            # 与执行提交争用同一行，SQLite 在读取回执之前先取得写锁。
            execution = session.scalars(
                update(_ExecutionRow)
                .where(
                    _ExecutionRow.execution_id == command.execution_id,
                    _ExecutionRow.user_id == command.user_id,
                )
                .values(intent_version=_ExecutionRow.intent_version)
                .returning(_ExecutionRow)
            ).one_or_none()
            if execution is None:
                return None
            receipt = session.get(_ControlRow, (command.execution_id, command.request_id))
            if receipt is not None:
                expected_overrides = [
                    {"skill_id": k, "version": v}
                    for k, v in command.skill_version_overrides
                ]
                if (
                    receipt.action != command.action
                    or receipt.text != command.text
                    or (receipt.grant_tools_json or []) != list(command.grant_tools)
                    or (receipt.revoke_tools_json or []) != list(command.revoke_tools)
                    or (receipt.file_inputs_json or []) != list(command.file_inputs)
                    or (receipt.skill_overrides_json or []) != expected_overrides
                    or receipt.confirm_operation_id != command.confirm_operation_id
                    or receipt.confirm_decision != command.confirm_decision
                ):
                    raise RequestConflictError("同一请求标识已用于不同指令")
                return _control_receipt(receipt)
            if command.action.requires_text != (command.text is not None) or (command.text is not None and not command.text.strip()):
                raise RequestConflictError("控制指令与文本载荷不匹配")
            if execution.state == ExecutionState.ENDED:
                raise ExecutionTerminalError(f"执行已结束（{execution.outcome}）")
            if execution.pending_control is not None:
                raise RequestConflictError("已有待生效的控制指令")
            if execution.handover_command_json is not None:
                raise RequestConflictError("已有待生效的交接控制指令")
            paused = execution.state == ExecutionState.PAUSED
            if command.action == ControlAction.RESUME and not paused:
                raise RequestConflictError("只有暂停的执行可以恢复")
            if command.action == ControlAction.PAUSE and paused:
                raise RequestConflictError("执行已暂停")

            pending_conf = dict(execution.pending_confirmation_json) if execution.pending_confirmation_json else None
            confirmed_ops = dict(execution.confirmed_operations_json or {})
            if command.confirm_operation_id is not None:
                op_id = command.confirm_operation_id
                if op_id in confirmed_ops:
                    raise RequestConflictError("该写操作已完成确认，禁止重复提交")
                if not paused or pending_conf is None or pending_conf.get("operation_id") != op_id:
                    raise RequestConflictError("待确认操作不匹配或已过期")
                confirmed_ops[op_id] = {
                    "decision": "approved" if command.confirm_decision == "approve" else "rejected",
                    "tool_id": pending_conf.get("tool_id"),
                    "tool_name": pending_conf.get("tool_name"),
                    "arguments": dict(pending_conf.get("arguments") or {}),
                    "call_id": pending_conf.get("call_id"),
                    "handled": False,
                }
                execution.confirmed_operations_json = confirmed_ops
                execution.pending_confirmation_json = None
                execution.pause_reason = None
            elif paused and command.action == ControlAction.RESUME and pending_conf is not None:
                raise RequestConflictError("当前存在待确认的写操作，请提供 confirm_operation_id 与 confirm_decision")

            execution.intent_version += 1
            execution.updated_at = datetime.now(timezone.utc)
            if paused:
                self._apply_control_action(execution, command.action, command.text)
                self._apply_capability_updates(
                    session,
                    execution,
                    grant_tools=command.grant_tools,
                    revoke_tools=command.revoke_tools,
                    file_inputs=command.file_inputs,
                    skill_overrides=command.skill_version_overrides,
                )
                if command.action == ControlAction.RESUME or command.action.requires_text or command.grant_tools or command.file_inputs or command.skill_version_overrides:
                    execution.pause_reason = None
                if command.action.requires_text or command.action == ControlAction.CANCEL or command.skill_version_overrides:
                    self._clear_file_recovery(session, command.execution_id)
                if execution.state == ExecutionState.ENDED:
                    self._release_owned_barriers(session, command.execution_id)
            else:
                execution.pending_control = command.action

            receipt = _ControlRow(
                execution_id=command.execution_id,
                request_id=command.request_id,
                intent_version=execution.intent_version,
                action=command.action,
                applied=paused,
                text=command.text,
                grant_tools_json=list(command.grant_tools) if command.grant_tools else None,
                revoke_tools_json=list(command.revoke_tools) if command.revoke_tools else None,
                file_inputs_json=list(command.file_inputs) if command.file_inputs else None,
                skill_overrides_json=[{"skill_id": k, "version": v} for k, v in command.skill_version_overrides] if command.skill_version_overrides else None,
                confirm_operation_id=command.confirm_operation_id,
                confirm_decision=command.confirm_decision,
            )
            session.add(receipt)
            return _control_receipt(receipt)

    async def get_control(self, execution_id: str, user_id: str, request_id: str) -> ControlReceipt | None:
        return await asyncio.to_thread(self._get_control, execution_id, user_id, request_id)

    def _get_control(self, execution_id: str, user_id: str, request_id: str) -> ControlReceipt | None:
        with self._sessions() as session:
            receipt = session.scalar(
                select(_ControlRow)
                .join(_ExecutionRow, _ExecutionRow.execution_id == _ControlRow.execution_id)
                .where(
                    _ControlRow.execution_id == execution_id,
                    _ControlRow.request_id == request_id,
                    _ExecutionRow.user_id == user_id,
                )
            )
            return _control_receipt(receipt) if receipt is not None else None

    async def apply_control(self, execution_id: str, epoch: int) -> bool:
        return await asyncio.to_thread(self._apply_control, execution_id, epoch)

    def _apply_control(self, execution_id: str, epoch: int) -> bool:
        with self._write_transaction() as session:
            execution = session.scalars(
                update(_ExecutionRow)
                .where(
                    _ExecutionRow.execution_id == execution_id,
                    _ExecutionRow.epoch == epoch,
                    _ExecutionRow.state == ExecutionState.RUNNING,
                    _ExecutionRow.lease_expires_at > self._database_seconds(),
                    _ExecutionRow.pending_control.is_not(None),
                )
                .values(intent_version=_ExecutionRow.intent_version)
                .returning(_ExecutionRow)
            ).one_or_none()
            if execution is None:
                return False
            receipt = session.scalar(
                select(_ControlRow).where(
                    _ControlRow.execution_id == execution_id,
                    _ControlRow.intent_version == execution.intent_version,
                )
            )
            self._mark_tools_unknown(session, execution_id)
            action = ControlAction(receipt.action)
            self._apply_control_action(execution, action, receipt.text)
            self._apply_capability_updates(
                session,
                execution,
                grant_tools=tuple(receipt.grant_tools_json or ()),
                revoke_tools=tuple(receipt.revoke_tools_json or ()),
                file_inputs=tuple(receipt.file_inputs_json or ()),
                skill_overrides=tuple((item["skill_id"], item["version"]) for item in (receipt.skill_overrides_json or ())),
            )
            if action == ControlAction.RESUME or action.requires_text or receipt.grant_tools_json or receipt.file_inputs_json or receipt.skill_overrides_json:
                execution.pause_reason = None
            if action.requires_text or action == ControlAction.CANCEL or receipt.skill_overrides_json:
                self._clear_file_recovery(session, execution_id)
            execution.updated_at = datetime.now(timezone.utc)
            execution.pending_control = None
            execution.lease_expires_at = None
            execution.lease_holder = None
            receipt.applied = True
            if execution.state == ExecutionState.ENDED:
                self._release_owned_barriers(session, execution_id)
            return True

    @staticmethod
    def _apply_control_action(execution: _ExecutionRow, action: ControlAction, intent_text: str | None) -> None:
        if action == ControlAction.PAUSE:
            execution.state = ExecutionState.PAUSED
        elif action == ControlAction.RESUME:
            execution.state = ExecutionState.RUNNING
        elif action == ControlAction.CANCEL:
            execution.state = ExecutionState.ENDED
            execution.outcome = ExecutionOutcome.CANCELED
        else:
            assert intent_text is not None
            if action == ControlAction.CORRECT:
                execution.goal = intent_text
            else:
                execution.goal += "\n\n" + intent_text

    def _apply_capability_updates(
        self,
        session,
        execution: _ExecutionRow,
        *,
        grant_tools: tuple[str, ...],
        revoke_tools: tuple[str, ...],
        file_inputs: tuple[dict[str, str], ...],
        skill_overrides: tuple[tuple[str, str], ...],
    ) -> None:
        """应用控制指令附带的授权变更、附加文件或显式 Skill 版本切换。"""
        if grant_tools or revoke_tools:
            current = list(execution.authorized_tools_json or ())
            for tool in grant_tools:
                if tool not in current:
                    current.append(tool)
            if revoke_tools:
                revoked = set(revoke_tools)
                current = [tool for tool in current if tool not in revoked]
            execution.authorized_tools_json = current
        if skill_overrides:
            override_map = dict(skill_overrides)
            bindings = []
            for item in (execution.skill_bindings_json or ()):
                updated = dict(item)
                if updated["skill_id"] in override_map:
                    updated["version"] = override_map[updated["skill_id"]]
                    updated["sha256"] = ""
                bindings.append(updated)
            execution.skill_bindings_json = bindings
        if file_inputs:
            existing_inputs = list(execution.input_files_json or ())
            existing_keys = {item["object_key"] for item in existing_inputs}
            for item in file_inputs:
                if item["object_key"] not in existing_keys:
                    existing_inputs.append(dict(item))
            execution.input_files_json = existing_inputs
            self._confirm_object_references(session, [item["object_key"] for item in file_inputs])

    @staticmethod
    def _release_owned_barriers(session, execution_id: str) -> None:
        """清除本执行作为发起方挂载在前序执行上的临时屏障与交接指令，防止自身终结后锁死前序。"""
        session.execute(
            update(_ExecutionRow)
            .where(_ExecutionRow.barrier_by_execution_id == execution_id)
            .values(
                barrier_by_execution_id=None,
                barrier_expires_at=None,
                handover_command_json=None,
            )
        )

    def _database_seconds(self):
        if self._engine.dialect.name == "postgresql":
            return func.extract("epoch", func.clock_timestamp())
        return (func.julianday("now") - 2440587.5) * 86400

    def _mark_tools_unknown(self, session, execution_id: str) -> None:
        session.execute(
            update(_ToolActionRow)
            .where(_ToolActionRow.execution_id == execution_id, _ToolActionRow.status == "started")
            .values(status="unknown")
        )

    async def list_claimable_executions(self) -> list[str]:
        return await asyncio.to_thread(self._list_claimable_executions)

    def _list_claimable_executions(self) -> list[str]:
        with self._sessions() as session:
            return list(session.scalars(
                select(_ExecutionRow.execution_id)
                .where(
                    _ExecutionRow.state == ExecutionState.RUNNING.value,
                    self._lease_available(),
                )
                .order_by(_ExecutionRow.created_at, _ExecutionRow.execution_id)
            ))

    def _lease_available(self):
        return or_(
            _ExecutionRow.lease_expires_at.is_(None),
            _ExecutionRow.lease_expires_at <= self._database_seconds(),
        )

    async def release_execution(self, execution_id: str, holder: str, epoch: int) -> None:
        await asyncio.to_thread(self._release_execution, execution_id, holder, epoch)

    def _release_execution(self, execution_id: str, holder: str, epoch: int) -> None:
        with self._write_transaction() as session:
            session.execute(
                update(_ExecutionRow)
                .where(
                    _ExecutionRow.execution_id == execution_id,
                    _ExecutionRow.epoch == epoch,
                    _ExecutionRow.lease_holder == holder,
                )
                .values(lease_holder=None, lease_expires_at=None)
            )

    async def claim_execution(self, execution_id: str, holder: str, ttl: int) -> ExecutionSnapshot | None:
        return await asyncio.to_thread(self._claim_execution, execution_id, holder, ttl)

    def _claim_execution(self, execution_id: str, holder: str, ttl: int) -> ExecutionSnapshot | None:
        with self._write_transaction() as session:
            row = session.scalars(
                update(_ExecutionRow)
                .where(
                    _ExecutionRow.execution_id == execution_id,
                    _ExecutionRow.state == ExecutionState.RUNNING.value,
                    self._lease_available(),
                )
                .values(
                    epoch=_ExecutionRow.epoch + 1,
                    lease_holder=holder,
                    lease_expires_at=self._database_seconds() + ttl,
                )
                .returning(_ExecutionRow)
            ).one_or_none()
            if row is None:
                return None
            self._mark_tools_unknown(session, execution_id)
            return _snapshot(row)

    async def renew_execution(self, execution_id: str, holder: str, epoch: int, ttl: int) -> bool:
        return await asyncio.to_thread(self._renew_execution, execution_id, holder, epoch, ttl)

    def _renew_execution(self, execution_id: str, holder: str, epoch: int, ttl: int) -> bool:
        with self._write_transaction() as session:
            now = self._database_seconds()
            result = session.execute(
                update(_ExecutionRow)
                .where(
                    _ExecutionRow.execution_id == execution_id,
                    _ExecutionRow.state == ExecutionState.RUNNING.value,
                    _ExecutionRow.epoch == epoch,
                    _ExecutionRow.lease_holder == holder,
                    _ExecutionRow.lease_expires_at > self._database_seconds(),
                )
                .values(lease_expires_at=now + ttl)
            )
            if result.rowcount == 1:
                session.execute(update(_ExecutionRow).where(
                    _ExecutionRow.barrier_by_execution_id == execution_id,
                    _ExecutionRow.barrier_expires_at > now,
                ).values(barrier_expires_at=now + ttl))
            return result.rowcount == 1

    def _commit_execution_step(self, command: CommitStepCommand) -> CommitOutcome:
        """在数据库条件更新中落实状态、epoch 和意图版本门禁。"""
        validate_state_outcome_invariant(command.next_state, command.outcome)
        with self._write_transaction() as session:
            result = session.execute(
                update(_ExecutionRow)
                .where(
                    _ExecutionRow.execution_id == command.execution_id,
                    _ExecutionRow.state == ExecutionState.RUNNING.value,
                    _ExecutionRow.epoch == command.expected_epoch,
                    _ExecutionRow.lease_expires_at > self._database_seconds(),
                    _ExecutionRow.intent_version == command.expected_intent_version,
                    _ExecutionRow.pending_control.is_(None),
                    or_(
                        _ExecutionRow.barrier_by_execution_id.is_(None),
                        _ExecutionRow.barrier_expires_at <= self._database_seconds(),
                    ),
                    _ExecutionRow.handover_command_json.is_(None),
                )
                .values(
                    state=command.next_state.value,
                    outcome=command.outcome.value if command.outcome else None,
                    used_model_steps=command.used_model_steps,
                    final_answer=command.final_answer,
                    failure_reason=command.failure_reason,
                    updated_at=datetime.now(timezone.utc),
                )
            )
            row = session.get(_ExecutionRow, command.execution_id)
            if result.rowcount == 1:
                if command.next_state is ExecutionState.ENDED and command.outcome is not ExecutionOutcome.INCOMPLETE:
                    self._clear_file_recovery(session, command.execution_id)
                if command.next_state is ExecutionState.ENDED:
                    self._release_owned_barriers(session, command.execution_id)
                verification = command.verification
                if verification is None and isinstance(command.artifact, dict) and (
                    "checks" in command.artifact or "rule" in command.artifact
                ):
                    verification = {
                        "rule_version": command.artifact.get("rule", "general.file_analysis.v1"),
                        "input_versions": command.artifact.get("inputs", []),
                        "checks": command.artifact.get("checks", []),
                    }
                    if command.artifact.get("sha256"):
                        verification["artifact_version"] = command.artifact["sha256"]
                    if command.artifact.get("records") is not None:
                        verification["records"] = command.artifact["records"]
                if verification is not None:
                    row.verification_json = verification
                final_items = list(command.artifacts)
                if not final_items and isinstance(command.artifact, dict) and command.artifact.get("object_key"):
                    final_items = [command.artifact]
                if final_items:
                    session.execute(
                        delete(_ArtifactRow).where(
                            _ArtifactRow.execution_id == command.execution_id,
                            _ArtifactRow.artifact_kind == "final",
                        )
                    )
                    now_ts = datetime.now(timezone.utc)
                    confirm_keys: list[str] = []
                    for idx, item in enumerate(final_items):
                        if not item.get("object_key"):
                            continue
                        confirm_keys.append(item["object_key"])
                        session.add(
                            _ArtifactRow(
                                execution_id=command.execution_id,
                                artifact_id=str(item.get("artifact_id") or ("result" if idx == 0 else f"artifact_{idx}")),
                                snapshot_id=None,
                                artifact_kind="final",
                                role=str(item.get("role") or "primary"),
                                filename=str(item.get("filename") or "result.bin"),
                                path=item.get("path"),
                                content_type=str(item.get("content_type") or "application/octet-stream"),
                                size_bytes=int(item.get("size_bytes", item.get("size", 0))),
                                sha256=str(item.get("sha256") or ""),
                                object_key=str(item["object_key"]),
                                is_verified=bool(item.get("is_verified", True)),
                                description=item.get("description"),
                                sort_order=int(item.get("sort_order", idx)),
                                created_at=now_ts,
                            )
                        )
                    self._confirm_object_references(session, confirm_keys)
                return CommitOutcome(CommitStatus.COMMITTED, _snapshot(row))
            if row is None:
                return CommitOutcome(CommitStatus.STALE_EPOCH)
            if row.state == ExecutionState.ENDED.value:
                return CommitOutcome(CommitStatus.ALREADY_ENDED, _snapshot(row))
            if row.epoch != command.expected_epoch or row.lease_expires_at is None or row.lease_expires_at <= session.scalar(select(self._database_seconds())):
                return CommitOutcome(CommitStatus.STALE_EPOCH, _snapshot(row))
            return CommitOutcome(CommitStatus.INTENT_PREEMPTED, _snapshot(row))

    async def pause_execution(
        self,
        *,
        execution_id: str,
        expected_epoch: int,
        expected_intent_version: int,
        used_model_steps: int,
        reason: str,
        pending_confirmation: dict[str, Any] | None = None,
    ) -> CommitOutcome:
        """在租约与意图版本有效的前提下原子将执行置为 `paused` 并记录阻断原因。"""
        return await asyncio.to_thread(
            self._pause_execution,
            execution_id,
            expected_epoch,
            expected_intent_version,
            used_model_steps,
            reason,
            pending_confirmation,
        )

    def _pause_execution(
        self,
        execution_id: str,
        expected_epoch: int,
        expected_intent_version: int,
        used_model_steps: int,
        reason: str,
        pending_confirmation: dict[str, Any] | None = None,
    ) -> CommitOutcome:
        with self._write_transaction() as session:
            result = session.execute(
                update(_ExecutionRow)
                .where(
                    _ExecutionRow.execution_id == execution_id,
                    _ExecutionRow.state == ExecutionState.RUNNING.value,
                    _ExecutionRow.epoch == expected_epoch,
                    _ExecutionRow.lease_expires_at > self._database_seconds(),
                    _ExecutionRow.intent_version == expected_intent_version,
                    _ExecutionRow.pending_control.is_(None),
                    or_(
                        _ExecutionRow.barrier_by_execution_id.is_(None),
                        _ExecutionRow.barrier_expires_at <= self._database_seconds(),
                    ),
                    _ExecutionRow.handover_command_json.is_(None),
                )
                .values(
                    state=ExecutionState.PAUSED.value,
                    pause_reason=reason,
                    pending_confirmation_json=pending_confirmation,
                    used_model_steps=used_model_steps,
                    lease_holder=None,
                    lease_expires_at=None,
                    updated_at=datetime.now(timezone.utc),
                )
            )
            row = session.get(_ExecutionRow, execution_id)
            if result.rowcount == 1:
                return CommitOutcome(CommitStatus.COMMITTED, _snapshot(row))
            if row is None:
                return CommitOutcome(CommitStatus.STALE_EPOCH)
            if row.state == ExecutionState.ENDED.value:
                return CommitOutcome(CommitStatus.ALREADY_ENDED, _snapshot(row))
            if row.epoch != expected_epoch or row.lease_expires_at is None or row.lease_expires_at <= session.scalar(select(self._database_seconds())):
                return CommitOutcome(CommitStatus.STALE_EPOCH, _snapshot(row))
            return CommitOutcome(CommitStatus.INTENT_PREEMPTED, _snapshot(row))

    async def mark_confirmation_handled(
        self,
        *,
        execution_id: str,
        operation_id: str,
        handled_status: str,
    ) -> None:
        await asyncio.to_thread(self._mark_confirmation_handled, execution_id, operation_id, handled_status)

    def _mark_confirmation_handled(
        self,
        execution_id: str,
        operation_id: str,
        handled_status: str,
    ) -> None:
        with self._write_transaction() as session:
            row = session.get(_ExecutionRow, execution_id)
            if row is None:
                return
            ops = dict(row.confirmed_operations_json or {})
            entry = dict(ops.get(operation_id) or {})
            entry["handled"] = True
            entry["handled_status"] = handled_status
            ops[operation_id] = entry
            row.confirmed_operations_json = ops
            row.updated_at = datetime.now(timezone.utc)

    async def resolve_dependencies(
        self,
        user_id: str,
        dependency_ids: tuple[str, ...],
    ) -> list[ExecutionSnapshot]:
        """按归属用户读取并校验所有依赖执行（均须存在、归本人且已结束）。"""
        return await asyncio.to_thread(self._resolve_dependencies, user_id, dependency_ids)

    def _resolve_dependencies(self, user_id: str, dependency_ids: tuple[str, ...]) -> list[ExecutionSnapshot]:
        if not dependency_ids:
            return []
        unique_deps = tuple(dict.fromkeys(dependency_ids))
        with self._sessions() as session:
            rows = list(
                session.scalars(
                    select(_ExecutionRow).where(
                        _ExecutionRow.execution_id.in_(unique_deps),
                        _ExecutionRow.user_id == user_id,
                    )
                )
            )
            if len(rows) != len(unique_deps) or any(row.state != ExecutionState.ENDED.value for row in rows):
                raise RequestConflictError("依赖执行不可用")
            by_id = {row.execution_id: _snapshot(row) for row in rows}
            return [by_id[dep_id] for dep_id in unique_deps]

    async def save_batch_shard(self, shard: dict) -> None:
        """持久化单批新增分片记录（幂等覆盖同批次序号），同步确认其对象引用不被 GC 误删。"""
        await asyncio.to_thread(self._save_batch_shard, shard)

    def _save_batch_shard(self, shard: dict) -> None:
        now = datetime.now(timezone.utc)
        with self._write_transaction() as session:
            row = session.get(_BatchShardRow, (shard["execution_id"], shard["batch_index"]))
            if row is None:
                row = _BatchShardRow(
                    execution_id=shard["execution_id"],
                    batch_index=shard["batch_index"],
                    input_version=shard["input_version"],
                    rule_version=shard["rule_version"],
                    start_record=shard["start_record"],
                    end_record=shard["end_record"],
                    is_cumulative=bool(shard.get("is_cumulative", False)),
                    object_key=shard["object_key"],
                    sha256=shard["sha256"],
                    size_bytes=shard["size_bytes"],
                    verified=bool(shard.get("verified", True)),
                    created_at=now,
                )
                session.add(row)
            else:
                row.input_version = shard["input_version"]
                row.rule_version = shard["rule_version"]
                row.start_record = shard["start_record"]
                row.end_record = shard["end_record"]
                row.is_cumulative = bool(shard.get("is_cumulative", False))
                row.object_key = shard["object_key"]
                row.sha256 = shard["sha256"]
                row.size_bytes = shard["size_bytes"]
                row.verified = bool(shard.get("verified", True))
            self._confirm_object_references(session, [shard["object_key"]])

    async def list_batch_shards(self, execution_id: str) -> list[dict]:
        """按批次序号升序返回已确认的分片元数据列表。"""
        return await asyncio.to_thread(self._list_batch_shards, execution_id)

    def _list_batch_shards(self, execution_id: str) -> list[dict]:
        with self._sessions() as session:
            rows = session.scalars(
                select(_BatchShardRow)
                .where(_BatchShardRow.execution_id == execution_id)
                .order_by(_BatchShardRow.batch_index.asc())
            )
            return [
                {
                    "execution_id": r.execution_id,
                    "batch_index": r.batch_index,
                    "input_version": r.input_version,
                    "rule_version": r.rule_version,
                    "start_record": r.start_record,
                    "end_record": r.end_record,
                    "is_cumulative": r.is_cumulative,
                    "object_key": r.object_key,
                    "sha256": r.sha256,
                    "size_bytes": r.size_bytes,
                    "verified": r.verified,
                }
                for r in rows
            ]

    async def append_event(self, event: ExecutionEventInput) -> ExecutionEvent:
        """在短事务内为单次执行分配递增序号并追加持久化事件。"""
        return await asyncio.to_thread(self._append_event, event)

    def _append_event(self, event: ExecutionEventInput) -> ExecutionEvent:
        now = datetime.now(timezone.utc)
        with self._write_transaction():
            with self._sessions() as session:
                max_seq = session.scalar(
                    select(func.max(_ExecutionEventRow.seq)).where(
                        _ExecutionEventRow.execution_id == event.execution_id
                    )
                )
                next_seq = int(max_seq or 0) + 1
                row = _ExecutionEventRow(
                    execution_id=event.execution_id,
                    seq=next_seq,
                    step_index=max(0, int(event.step_index)),
                    audience=event.audience,
                    event_type=event.event_type,
                    phase=event.phase,
                    status=event.status,
                    title=event.title[:255],
                    detail=event.detail,
                    payload_json=dict(event.payload) if event.payload else None,
                    duration_ms=event.duration_ms,
                    created_at=now,
                )
                session.add(row)
                session.commit()
                return _event_from_row(row)

    async def list_events(
        self,
        execution_id: str,
        *,
        after_seq: int = 0,
        limit: int = 500,
    ) -> tuple[ExecutionEvent, ...]:
        """按序号升序读取 `after_seq` 之后的持久化执行事件。"""
        return await asyncio.to_thread(self._list_events, execution_id, after_seq, limit)

    def _list_events(
        self,
        execution_id: str,
        after_seq: int,
        limit: int,
    ) -> tuple[ExecutionEvent, ...]:
        bounded = max(1, min(int(limit), 1000))
        with self._sessions() as session:
            rows = session.scalars(
                select(_ExecutionEventRow)
                .where(
                    _ExecutionEventRow.execution_id == execution_id,
                    _ExecutionEventRow.seq > max(0, int(after_seq)),
                )
                .order_by(_ExecutionEventRow.seq.asc())
                .limit(bounded)
            ).all()
            return tuple(_event_from_row(row) for row in rows)

    async def get_latest_user_report(self, execution_id: str) -> dict[str, Any] | None:
        """读取最新一条面向用户的阶段性汇报并构建快照摘要。"""
        return await asyncio.to_thread(self._get_latest_user_report, execution_id)

    def _get_latest_user_report(self, execution_id: str) -> dict[str, Any] | None:
        with self._sessions() as session:
            row = session.scalar(
                select(_ExecutionEventRow)
                .where(
                    _ExecutionEventRow.execution_id == execution_id,
                    _ExecutionEventRow.audience == "user_report",
                )
                .order_by(_ExecutionEventRow.seq.desc())
                .limit(1)
            )
            if row is None:
                return None
            return build_current_report(_event_from_row(row))


def _event_from_row(row: _ExecutionEventRow) -> ExecutionEvent:
    """将 ORM 事件行转换为不可变领域事件值对象。"""
    created = row.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return ExecutionEvent(
        seq=int(row.seq),
        execution_id=row.execution_id,
        step_index=int(row.step_index),
        audience=row.audience,
        event_type=row.event_type,
        phase=row.phase,
        status=row.status,
        title=row.title,
        detail=row.detail,
        payload=dict(row.payload_json or {}),
        duration_ms=row.duration_ms,
        created_at=created.isoformat(),
    )


def _snapshot(row: _ExecutionRow) -> ExecutionSnapshot:
    """将 ORM 行映射为不泄漏数据库类型的端口快照。"""
    return ExecutionSnapshot(
        execution_id=row.execution_id,
        user_id=row.user_id,
        state=ExecutionState(row.state),
        outcome=ExecutionOutcome(row.outcome) if row.outcome else None,
        epoch=row.epoch,
        intent_version=row.intent_version,
        used_model_steps=row.used_model_steps,
        max_model_steps=row.max_model_steps,
        goal=row.goal,
        system_prompt=row.system_prompt,
        final_answer=row.final_answer,
        failure_reason=row.failure_reason,
        pending_control=ControlAction(row.pending_control) if row.pending_control else None,
        dependencies=tuple(row.dependencies_json or ()),
        authorized_tools=tuple(row.authorized_tools_json or ()),
        skill_bindings=tuple(row.skill_bindings_json or ()),
        pause_reason=row.pause_reason,
        context_execution_ids=tuple(row.context_execution_ids_json or ()),
        coordination_phase=row.coordination_phase,
        completion_scope=row.completion_scope,
        superseded_by_execution_id=row.superseded_by_execution_id,
        barrier_by_execution_id=row.barrier_by_execution_id,
        barrier_expires_at=row.barrier_expires_at,
        handover_command=row.handover_command_json,
        source_snapshot_id=row.source_snapshot_id,
        latest_snapshot_id=row.latest_snapshot_id,
        cumulative_context=row.cumulative_context_json,
        input_files=tuple(dict(item) for item in (row.input_files_json or ())),
        verification_rule=row.verification_rule,
        verification=row.verification_json,
        pending_confirmation=dict(row.pending_confirmation_json) if row.pending_confirmation_json else None,
        confirmed_operations={
            str(k): dict(v) for k, v in (row.confirmed_operations_json or {}).items()
        },
    )


def _stage_snapshot(row: _StageSnapshotRow) -> StageSnapshot:
    return StageSnapshot(
        snapshot_id=row.snapshot_id,
        execution_id=row.execution_id,
        epoch=row.epoch,
        intent_version=row.intent_version,
        trigger_reason=row.trigger_reason,
        input_files=tuple(row.input_files_json),
        workspace_object_key=row.workspace_object_key,
        workspace_sha256=row.workspace_sha256,
        workspace_size_bytes=row.workspace_size_bytes,
        stage_artifacts=tuple(row.stage_artifacts_json),
        progress=row.progress_json,
        created_at=row.created_at,
    )


def _control_receipt(row: _ControlRow) -> ControlReceipt:
    """将控制行 ORM 对象转换为应用层控制回执。"""
    return ControlReceipt(row.request_id, ControlAction(row.action), row.intent_version, row.applied)
