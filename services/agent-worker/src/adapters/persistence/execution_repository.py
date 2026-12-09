"""
模块定位：adapters.persistence 层 —— SQLAlchemy 执行账本适配器。
核心职责：以短事务持久化执行快照与幂等回执，并按归属读取和条件提交终态。
设计边界：ORM 与数据库错误不越过仓储端口；同步驱动调用放在线程池，不阻塞异步入口。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, DateTime, Integer, String, Text, UniqueConstraint, create_engine, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from application.ports.execution_repository import (
    CommitOutcome,
    CommitStatus,
    CommitStepCommand,
    CreateExecutionCommand,
    CreateExecutionResult,
    ExecutionSnapshot,
)
from core.execution import (
    ExecutionOutcome,
    ExecutionState,
    RequestConflictError,
    RequestReceipt,
    evaluate_request_deduplication,
    validate_state_outcome_invariant,
)


class _Base(DeclarativeBase):
    """SQLAlchemy 元数据基类，仅用于登记适配器内部的数据库表结构。"""


class _FileJob(_Base):
    """保存执行任务引用的输入文件与已提交产物清单。"""

    __tablename__ = "exec_file_jobs"
    __table_args__ = {"comment": "执行文件任务：保存输入文件标识和通过条件提交的产物清单。"}

    execution_id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="所属执行的稳定唯一标识。")
    input_file_ids: Mapped[dict] = mapped_column(JSON, nullable=False, comment="本次执行的有序输入引用及核验规则。")
    artifact_manifest: Mapped[dict | None] = mapped_column(JSON, nullable=True, comment="执行成功后正式提交的产物清单。")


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


class _ExecutionRow(_Base):
    """保存一次执行的当前权威状态与纯文本交付结果。"""

    __tablename__ = "exec_executions"
    __table_args__ = {"comment": "执行主账本：保存状态、预算、当前要求及最终文本答复。"}

    execution_id: Mapped[str] = mapped_column(String(64), primary_key=True, comment="执行任务稳定唯一标识。")
    user_id: Mapped[str] = mapped_column(String(255), comment="可信入口提供的归属用户标识，用于查询隔离。")
    state: Mapped[str] = mapped_column(String(16), nullable=False, comment="执行存活状态，仅 running 或 ended。")
    outcome: Mapped[str | None] = mapped_column(String(16), comment="终态结果；执行未结束时为空。")
    epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="当前执行代次，供条件提交防止过期写入。")
    intent_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="当前有效要求版本。")
    used_model_steps: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="已消耗模型步数。")
    max_model_steps: Mapped[int] = mapped_column(Integer, nullable=False, comment="创建时固定的最大模型步数预算。")
    goal: Mapped[str] = mapped_column(Text, nullable=False, comment="调用方提交的执行目标。")
    system_prompt: Mapped[str | None] = mapped_column(Text, comment="调用方可选的系统提示词。")
    final_answer: Mapped[str | None] = mapped_column(Text, comment="成功完成时交付给调用方的文本答复。")
    failure_reason: Mapped[str | None] = mapped_column(Text, comment="失败终态的安全原因摘要，不存模型异常原文。")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, comment="执行受理时间。")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, comment="最近一次业务状态提交时间。")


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

    @classmethod
    def from_dsn(cls, dsn: str) -> SqlAlchemyExecutionRepository:
        """从 SQLAlchemy DSN 创建引擎；PostgreSQL 使用 psycopg 3 驱动。"""
        normalized = dsn.replace("postgresql+asyncpg://", "postgresql+psycopg://", 1)
        if normalized.startswith("postgresql://"):
            normalized = normalized.replace("postgresql://", "postgresql+psycopg://", 1)
        return cls(create_engine(normalized, pool_pre_ping=True))

    def create_schema(self) -> None:
        """
        功能：按版本表应用当前最小 schema migration，供服务启动前检查数据库。
        作用：校验数据库结构版本不高于当前 Worker，并在空库时初始化最小业务表。
        """
        try:
            with self._engine.begin() as connection:
                _SchemaMigrationRow.__table__.create(connection, checkfirst=True)
                version = connection.scalar(
                    select(_SchemaMigrationRow.version).order_by(_SchemaMigrationRow.version.desc()).limit(1)
                )
                if version is not None and version > 3:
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
                    _FileJob.__table__.create(connection, checkfirst=True)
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
        except IntegrityError:
            # 并发启动初始化空库时，可能被另一实例抢先写入版本号；回读确认版本兼容即可。
            with self._engine.connect() as connection:
                version = connection.scalar(
                    select(_SchemaMigrationRow.version).order_by(_SchemaMigrationRow.version.desc()).limit(1)
                )
                if version is None:
                    raise
                if version > 3:
                    raise RuntimeError("数据库结构版本高于当前 Worker 支持版本") from None

    async def create_execution(self, command: CreateExecutionCommand) -> CreateExecutionResult:
        """将同步 SQLAlchemy 事务放在线程池中完成请求幂等创建。"""
        return await asyncio.to_thread(self._create_execution, command)

    async def get_execution(self, execution_id: str, user_id: str) -> ExecutionSnapshot | None:
        """按执行标识和用户归属查询，越权与不存在均返回空。"""
        return await asyncio.to_thread(self._get_execution, execution_id, user_id)

    async def get_execution_for_worker(self, execution_id: str) -> ExecutionSnapshot | None:
        """供内部执行回调按稳定标识读取待处理执行。"""
        return await asyncio.to_thread(self._get_execution_for_worker, execution_id)

    async def get_request_receipt(self, user_id: str, request_id: str) -> RequestReceipt | None:
        """读取指定用户与请求标识绑定的既有受理回执。"""
        return await asyncio.to_thread(self._get_receipt, user_id, request_id)

    async def commit_execution_step(self, command: CommitStepCommand) -> CommitOutcome:
        """在短事务中按执行代次和要求版本原子提交进度或终态。"""
        return await asyncio.to_thread(self._commit_execution_step, command)

    async def file_job(self, execution_id):
        def read():
            with self._sessions() as session:
                job = session.get(_FileJob, execution_id)
                if job is None:
                    return None
                stored = job.input_file_ids
                return stored["inputs"], job.artifact_manifest, stored["rule"]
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
            with self._sessions.begin() as session:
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
        self._engine.dispose()

    def _create_execution(self, command: CreateExecutionCommand) -> CreateExecutionResult:
        """原子写入执行与回执；并发唯一冲突后读取胜者回执。"""
        existing = self._get_receipt(command.user_id, command.request_id)
        if existing:
            return self._deduplicated(command, existing)

        now = datetime.now(timezone.utc)
        receipt_payload = {"execution_id": command.execution_id, "state": ExecutionState.RUNNING.value}
        try:
            with self._sessions.begin() as session:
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
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                if command.file_inputs:
                    session.add(_FileJob(execution_id=command.execution_id, input_file_ids={"inputs": list(command.file_inputs), "rule": command.file_rule}))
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

    def _commit_execution_step(self, command: CommitStepCommand) -> CommitOutcome:
        """在数据库条件更新中落实状态、epoch 和意图版本门禁。"""
        validate_state_outcome_invariant(command.next_state, command.outcome)
        with self._sessions.begin() as session:
            result = session.execute(
                update(_ExecutionRow)
                .where(
                    _ExecutionRow.execution_id == command.execution_id,
                    _ExecutionRow.state == ExecutionState.RUNNING.value,
                    _ExecutionRow.epoch == command.expected_epoch,
                    _ExecutionRow.intent_version == command.expected_intent_version,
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
                if command.artifact is not None:
                    session.get(_FileJob, command.execution_id).artifact_manifest = command.artifact
                return CommitOutcome(CommitStatus.COMMITTED, _snapshot(row))
            if row is None:
                return CommitOutcome(CommitStatus.STALE_EPOCH)
            if row.state == ExecutionState.ENDED.value:
                return CommitOutcome(CommitStatus.ALREADY_ENDED, _snapshot(row))
            if row.epoch != command.expected_epoch:
                return CommitOutcome(CommitStatus.STALE_EPOCH, _snapshot(row))
            return CommitOutcome(CommitStatus.INTENT_PREEMPTED, _snapshot(row))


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
    )
