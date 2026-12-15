"""会话账本，SQLite WAL 与 PostgreSQL 使用相同事务规则。"""

import json
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    func,
    insert,
    inspect,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from ports.worker import WorkerError

metadata = MetaData()
sessions = Table(
    "chat_sessions",
    metadata,
    Column("session_id", String, primary_key=True, comment="会话标识"),
    Column("user_id", String, index=True, nullable=False, comment="会话归属"),
    Column("title", Text, nullable=False),
    Column("created_at", String),
    Column("updated_at", String),
    Column("last_seq", Integer, nullable=False, server_default="0"),
    comment="开发态用户会话",
)
messages = Table(
    "chat_messages",
    metadata,
    Column("message_id", String, primary_key=True, comment="每执行每角色唯一消息"),
    Column("session_id", String, index=True),
    Column("user_id", String),
    Column("role", String),
    Column("content", Text),
    Column("execution_id", String),
    Column("attachments_json", Text),
    Column("created_at", String),
    comment="对话消息与附件快照",
)
executions = Table(
    "chat_executions",
    metadata,
    Column("execution_id", String, primary_key=True),
    Column("session_id", String, index=True),
    Column("user_id", String, nullable=False),
    Column("request_id", String, nullable=False),
    Column("goal", Text),
    Column("request_digest", String),
    Column("state", String, comment="Worker 状态投影"),
    Column("outcome", String, nullable=True, comment="运行时为空"),
    Column("used_model_steps", Integer),
    Column("max_model_steps", Integer),
    Column("final_answer", Text),
    Column("failure_reason", Text),
    Column("artifacts_json", Text),
    Column("verification_json", Text),
    Column("is_replayed", Integer),
    Column("session_seq", Integer),
    Column("coordination_phase", String(32), nullable=False, server_default="none"),
    Column("completion_scope", String(32), nullable=False, server_default="goal_delivery"),
    Column("superseded_by_execution_id", String(64)),
    Column("pause_reason", Text),
    Column("pending_confirmation_json", Text),
    Column("created_at", String),
    Column("updated_at", String),
    UniqueConstraint("user_id", "request_id"),
    comment="Worker 执行的本地投影与幂等绑定",
)
dispatches = Table(
    "chat_dispatches",
    metadata,
    Column("user_id", String, primary_key=True),
    Column("request_id", String, primary_key=True),
    Column("session_id", String, index=True, nullable=False),
    Column("session_seq", Integer, nullable=False),
    Column("request_body_json", Text, nullable=False),
    Column("request_digest", String, nullable=False),
    Column("dispatch_state", String(16), nullable=False),
    Column("execution_id", String),
    Column("error_code", Integer),
    Column("error_detail", Text),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    comment="用户消息的可靠 Worker 投递账本",
)
uploads = Table(
    "chat_uploads",
    metadata,
    Column("user_id", String, primary_key=True),
    Column("file_id", String, primary_key=True),
    Column("file_metadata", Text, nullable=False),
    comment="当前用户收到的附件上传回执",
)
migrations = Table(
    "sys_schema_migrations",
    metadata,
    Column("version", Integer, primary_key=True),
    Column("applied_at", String),
    comment="会话账本版本",
)


def now() -> str:
    """使用明确 UTC 时间记录顺序。"""
    return datetime.now(timezone.utc).isoformat()


def projection(row) -> dict:
    """数据库行转为 Web 响应，保留统一字段名。"""
    result = dict(row)
    result["progress"] = {
        "used_model_steps": result.pop("used_model_steps"),
        "max_model_steps": result.pop("max_model_steps"),
    }
    result["artifacts"] = json.loads(result.pop("artifacts_json") or "[]")
    result["verification"] = json.loads(result.pop("verification_json") or "null")
    result["pending_confirmation"] = json.loads(result.pop("pending_confirmation_json", None) or "null")
    result["replayed"] = bool(result.pop("is_replayed"))
    result.pop("request_digest")
    return result


class SessionRepository:
    """所有查询在数据库层带用户过滤，终态和助手消息原子写入。"""

    def __init__(self, dsn: str):
        if dsn.startswith("postgresql://"):
            dsn = dsn.replace("postgresql://", "postgresql+psycopg://", 1)
        self.engine = create_engine(
            dsn,
            connect_args={"check_same_thread": False, "timeout": 15}
            if dsn.startswith("sqlite")
            else {},
        )
        if dsn.startswith("sqlite"):

            @event.listens_for(self.engine, "connect")
            def configure(dbapi, _):
                """每个连接启用 WAL 和忙等待。"""
                dbapi.execute("PRAGMA journal_mode=WAL")
                dbapi.execute("PRAGMA busy_timeout=15000")

        metadata.create_all(self.engine)
        with self.engine.begin() as connection:
            current = connection.execute(select(func.max(migrations.c.version))).scalar()
            if current is None:
                connection.execute(
                    insert(migrations).values(version=1, applied_at=now())
                )
                current = 1
            if current > 3:
                raise ValueError("不支持的 Gateway 数据库版本")
            if current < 2:
                self._migrate_to_v2(connection)
                self._backfill_sequences(connection)
            if current < 3:
                self._migrate_to_v3(connection)

    @staticmethod
    def _migrate_to_v3(connection) -> None:
        """为既有账本补充写操作待确认投影列 pending_confirmation_json。"""
        cols = {item["name"] for item in inspect(connection).get_columns("chat_executions")}
        if "pending_confirmation_json" not in cols:
            connection.exec_driver_sql(
                'ALTER TABLE "chat_executions" ADD COLUMN "pending_confirmation_json" TEXT'
            )
        connection.execute(insert(migrations).values(version=3, applied_at=now()))

    @staticmethod
    def _migrate_to_v2(connection) -> None:
        """为既有账本增加序号、投影字段和可靠投递表。"""
        columns = {
            "chat_sessions": {item["name"] for item in inspect(connection).get_columns("chat_sessions")},
            "chat_executions": {item["name"] for item in inspect(connection).get_columns("chat_executions")},
        }
        additions = {
            "chat_sessions": [
                ("last_seq", "INTEGER NOT NULL DEFAULT 0"),
            ],
            "chat_executions": [
                ("session_seq", "INTEGER"),
                ("coordination_phase", "VARCHAR(32) NOT NULL DEFAULT 'none'"),
                ("completion_scope", "VARCHAR(32) NOT NULL DEFAULT 'goal_delivery'"),
                ("superseded_by_execution_id", "VARCHAR(64)"),
                ("pause_reason", "TEXT"),
            ],
        }
        for table_name, fields in additions.items():
            for name, definition in fields:
                if name not in columns[table_name]:
                    connection.exec_driver_sql(
                        f'ALTER TABLE "{table_name}" ADD COLUMN "{name}" {definition}'
                    )
        connection.execute(insert(migrations).values(version=2, applied_at=now()))

    @staticmethod
    def _backfill_sequences(connection) -> None:
        """为升级前的执行按创建时间补齐序号和会话计数器。"""
        session_rows = connection.execute(select(sessions.c.session_id)).all()
        for (session_id,) in session_rows:
            highest_existing = connection.execute(
                select(func.max(executions.c.session_seq)).where(
                    executions.c.session_id == session_id
                )
            ).scalar() or 0
            rows = connection.execute(
                select(executions.c.execution_id)
                .where(
                    executions.c.session_id == session_id,
                    executions.c.session_seq.is_(None),
                )
                .order_by(executions.c.created_at, executions.c.execution_id)
            ).all()
            for sequence, (execution_id,) in enumerate(
                rows, start=highest_existing + 1
            ):
                connection.execute(
                    update(executions)
                    .where(
                        executions.c.execution_id == execution_id,
                        executions.c.session_seq.is_(None),
                    )
                    .values(session_seq=sequence)
                )
                highest_existing = sequence
            current_last_seq = connection.execute(
                select(sessions.c.last_seq).where(sessions.c.session_id == session_id)
            ).scalar_one()
            connection.execute(
                update(sessions)
                .where(sessions.c.session_id == session_id)
                .values(last_seq=max(highest_existing, current_last_seq))
            )

    def create_session(self, user_id: str, title: str) -> dict:
        """生成独立会话，尚未创建任何 Worker 执行。"""
        row = dict(
            session_id=str(uuid4()),
            user_id=user_id,
            title=title,
            created_at=now(),
            updated_at=now(),
            last_seq=0,
        )
        with self.engine.begin() as connection:
            connection.execute(insert(sessions).values(**row))
        return row

    def list_sessions(self, user_id: str) -> list:
        """只列出当前用户会话。"""
        with self.engine.connect() as connection:
            rows = [
                dict(row)
                for row in connection.execute(
                    select(sessions)
                    .where(sessions.c.user_id == user_id)
                    .order_by(sessions.c.updated_at.desc())
                ).mappings()
            ]
            for row in rows:
                latest = (
                    connection.execute(
                        select(executions.c.state, executions.c.outcome)
                        .where(
                            executions.c.session_id == row["session_id"],
                            executions.c.user_id == user_id,
                        )
                        .order_by(executions.c.session_seq.desc(), executions.c.created_at.desc())
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                row["latest_execution"] = dict(latest) if latest else None
            return rows

    def detail(self, user_id: str, session_id: str) -> dict:
        """会话详情只返回同用户消息和执行。"""
        with self.engine.connect() as connection:
            row = (
                connection.execute(
                    select(sessions).where(
                        sessions.c.session_id == session_id,
                        sessions.c.user_id == user_id,
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise WorkerError(404, "not_found")
            msg = [
                dict(item)
                for item in connection.execute(
                    select(messages)
                    .where(
                        messages.c.session_id == session_id,
                        messages.c.user_id == user_id,
                    )
                    .order_by(messages.c.created_at, messages.c.message_id)
                ).mappings()
            ]
            for item in msg:
                item["attachments"] = json.loads(item.pop("attachments_json"))
            pending_dispatches = [
                self._dispatch_result(item)
                for item in connection.execute(
                    select(dispatches)
                    .where(
                        dispatches.c.session_id == session_id,
                        dispatches.c.user_id == user_id,
                        dispatches.c.dispatch_state == "pending",
                    )
                    .order_by(dispatches.c.session_seq)
                ).mappings()
            ]
            for dispatch in pending_dispatches:
                body = dispatch["worker_body"]
                msg.append(
                    {
                        "message_id": f"pending:{dispatch['request_id']}",
                        "session_id": session_id,
                        "user_id": user_id,
                        "role": "user",
                        "content": body["goal"],
                        "execution_id": None,
                        "attachments": dispatch["attachments"],
                        "request_id": dispatch["request_id"],
                        "dispatch_state": "pending",
                        "session_seq": dispatch["session_seq"],
                    }
                )
            records = [
                projection(item)
                for item in connection.execute(
                    select(executions)
                    .where(
                        executions.c.session_id == session_id,
                        executions.c.user_id == user_id,
                    )
                    .order_by(executions.c.session_seq, executions.c.created_at)
                ).mappings()
            ]
            sequence_by_execution = {
                item["execution_id"]: item.get("session_seq") for item in records
            }
            msg.sort(
                key=lambda item: (
                    item.get("session_seq")
                    or sequence_by_execution.get(item.get("execution_id"))
                    or 2**31,
                    0 if item.get("role") == "user" else 1,
                    item.get("created_at") or "",
                )
            )
            return {**dict(row), "messages": msg, "executions": records}

    def prepare_dispatch(
        self, user_id: str, session_id: str, body: dict, digest: str
    ) -> dict:
        """短事务内分配稳定顺序、绑定上下文并持久化待转发请求。"""
        request_id = body["request_id"]
        with self.engine.begin() as connection:
            session = connection.execute(
                select(sessions).where(
                    sessions.c.session_id == session_id,
                    sessions.c.user_id == user_id,
                )
            ).mappings().first()
            if session is None:
                raise WorkerError(404, "not_found")

            existing = connection.execute(
                select(dispatches).where(
                    dispatches.c.user_id == user_id,
                    dispatches.c.request_id == request_id,
                )
            ).mappings().first()
            if existing:
                if (
                    existing["request_digest"] != digest
                    or existing["session_id"] != session_id
                ):
                    raise WorkerError(409, "request_conflict")
                return self._dispatch_result(existing)

            # Acquire the per-session write lock before checking the idempotency
            # key, so two first-time submissions cannot allocate duplicate seqs.
            session_seq = connection.execute(
                update(sessions)
                .where(
                    sessions.c.session_id == session_id,
                    sessions.c.user_id == user_id,
                )
                .values(last_seq=sessions.c.last_seq + 1, updated_at=now())
                .returning(sessions.c.last_seq)
            ).scalar_one()

            existing = connection.execute(
                select(dispatches).where(
                    dispatches.c.user_id == user_id,
                    dispatches.c.request_id == request_id,
                )
            ).mappings().first()
            if existing:
                if (
                    existing["request_digest"] != digest
                    or existing["session_id"] != session_id
                ):
                    raise WorkerError(409, "request_conflict")
                # Undo the speculative increment within this transaction.
                connection.execute(
                    update(sessions)
                    .where(sessions.c.session_id == session_id)
                    .values(last_seq=sessions.c.last_seq - 1)
                )
                return self._dispatch_result(existing)

            attachment_rows = connection.execute(
                select(uploads.c.file_id, uploads.c.file_metadata).where(
                    uploads.c.user_id == user_id,
                    uploads.c.file_id.in_(body.get("input_file_ids") or [""]),
                )
            ).all()
            attachment_metadata = {row.file_id: json.loads(row.file_metadata) for row in attachment_rows}
            file_ids = body.get("input_file_ids") or []
            if any(file_id not in attachment_metadata for file_id in file_ids):
                raise WorkerError(404, "not_found")
            attachments = [attachment_metadata[file_id] for file_id in file_ids]

            prior_dispatches = [
                dict(row)
                for row in connection.execute(
                    select(
                        dispatches.c.request_id,
                        dispatches.c.session_seq,
                        dispatches.c.dispatch_state,
                        dispatches.c.execution_id,
                    )
                    .where(
                        dispatches.c.user_id == user_id,
                        dispatches.c.session_id == session_id,
                        dispatches.c.session_seq < session_seq,
                    )
                    .order_by(dispatches.c.session_seq)
                ).mappings()
            ]
            prior = [
                dict(row)
                for row in connection.execute(
                    select(
                        executions.c.execution_id,
                        executions.c.outcome,
                        executions.c.completion_scope,
                        executions.c.session_seq,
                    )
                    .where(
                        executions.c.user_id == user_id,
                        executions.c.session_id == session_id,
                    )
                    .order_by(executions.c.session_seq, executions.c.created_at)
                ).mappings()
            ]
            last_goal_completion = max(
                (
                    index
                    for index, item in enumerate(prior)
                    if item["completion_scope"] == "goal_delivery"
                    and item["outcome"] == "complete"
                ),
                default=-1,
            )
            context_start = last_goal_completion if last_goal_completion >= 0 else 0
            context_rows = prior[context_start:]
            context_execution_ids = [
                item["execution_id"] for item in context_rows[-32:]
            ]
            pending_predecessors = [
                item
                for item in prior_dispatches
                if item["dispatch_state"] == "pending"
            ]
            known_execution_ids = set(context_execution_ids)
            context_execution_ids.extend(
                item["execution_id"]
                for item in pending_predecessors
                if item["execution_id"] and item["execution_id"] not in known_execution_ids
            )

            worker_body = dict(body)
            worker_body["context_execution_ids"] = context_execution_ids
            stored_body = json.dumps(
                {
                    "worker_body": worker_body,
                    "attachments": attachments,
                    "pending_predecessor_request_ids": [
                        item["request_id"] for item in pending_predecessors
                    ],
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            timestamp = now()
            connection.execute(
                insert(dispatches).values(
                    user_id=user_id,
                    request_id=request_id,
                    session_id=session_id,
                    session_seq=session_seq,
                    request_body_json=stored_body,
                    request_digest=digest,
                    dispatch_state="pending",
                    created_at=timestamp,
                    updated_at=timestamp,
                )
            )
            return {
                "user_id": user_id,
                "request_id": request_id,
                "session_id": session_id,
                "session_seq": session_seq,
                "request_digest": digest,
                "dispatch_state": "pending",
                "worker_body": worker_body,
                "attachments": attachments,
                "pending_predecessor_request_ids": [
                    item["request_id"] for item in pending_predecessors
                ],
                "replayed": False,
            }

    @staticmethod
    def _dispatch_result(row) -> dict:
        stored = json.loads(row["request_body_json"])
        return {
            **dict(row),
            "worker_body": stored["worker_body"],
            "attachments": stored.get("attachments") or [],
            "pending_predecessor_request_ids": stored.get(
                "pending_predecessor_request_ids", []
            ),
            "replayed": True,
        }

    def dispatch_by_request(self, user_id: str, request_id: str) -> dict | None:
        with self.engine.connect() as connection:
            row = connection.execute(
                select(dispatches).where(
                    dispatches.c.user_id == user_id,
                    dispatches.c.request_id == request_id,
                )
            ).mappings().first()
            return self._dispatch_result(row) if row else None

    def refresh_dispatch_context(self, user_id: str, request_id: str) -> dict | None:
        """投递前用已落账的更早执行刷新上下文。"""
        with self.engine.begin() as connection:
            row = connection.execute(
                select(dispatches).where(
                    dispatches.c.user_id == user_id,
                    dispatches.c.request_id == request_id,
                    dispatches.c.dispatch_state == "pending",
                )
            ).mappings().first()
            if row is None:
                return None

            prior = [
                dict(item)
                for item in connection.execute(
                    select(
                        executions.c.execution_id,
                        executions.c.outcome,
                        executions.c.completion_scope,
                        executions.c.session_seq,
                    )
                    .where(
                        executions.c.user_id == user_id,
                        executions.c.session_id == row["session_id"],
                        executions.c.session_seq < row["session_seq"],
                    )
                    .order_by(executions.c.session_seq, executions.c.created_at)
                ).mappings()
            ]
            last_goal_completion = max(
                (
                    index
                    for index, item in enumerate(prior)
                    if item["completion_scope"] == "goal_delivery"
                    and item["outcome"] == "complete"
                ),
                default=-1,
            )
            context_start = last_goal_completion if last_goal_completion >= 0 else 0
            context_execution_ids = [
                item["execution_id"] for item in prior[context_start:][-32:]
            ]
            stored = json.loads(row["request_body_json"])
            stored["worker_body"]["context_execution_ids"] = context_execution_ids
            connection.execute(
                update(dispatches)
                .where(
                    dispatches.c.user_id == user_id,
                    dispatches.c.request_id == request_id,
                    dispatches.c.dispatch_state == "pending",
                )
                .values(request_body_json=json.dumps(
                    stored, ensure_ascii=False, sort_keys=True
                ), updated_at=now())
            )
            refreshed = dict(row)
            refreshed["request_body_json"] = json.dumps(
                stored, ensure_ascii=False, sort_keys=True
            )
            return self._dispatch_result(refreshed)

    def pending_dispatches(self, user_id: str | None = None, session_id: str | None = None) -> list[dict]:
        query = select(dispatches).where(dispatches.c.dispatch_state == "pending")
        if user_id is not None:
            query = query.where(dispatches.c.user_id == user_id)
        if session_id is not None:
            query = query.where(dispatches.c.session_id == session_id)
        with self.engine.connect() as connection:
            rows = connection.execute(query.order_by(dispatches.c.session_id, dispatches.c.session_seq)).mappings()
            return [self._dispatch_result(row) for row in rows]

    def mark_dispatch_failed(self, user_id: str, request_id: str, error: WorkerError) -> None:
        with self.engine.begin() as connection:
            connection.execute(
                update(dispatches)
                .where(
                    dispatches.c.user_id == user_id,
                    dispatches.c.request_id == request_id,
                    dispatches.c.dispatch_state == "pending",
                )
                .values(
                    dispatch_state="failed",
                    error_code=error.status,
                    error_detail=error.code,
                    updated_at=now(),
                )
            )

    def finish_dispatch(
        self,
        user_id: str,
        request_id: str,
        receipt: dict,
        attachments: tuple[dict, ...],
        session_id: str,
        session_seq: int,
        body: dict,
        digest: str,
    ) -> None:
        """原子登记 Worker 回执、执行投影、用户消息和账本终态。"""
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        insert_for_engine = sqlite_insert if self.engine.dialect.name == "sqlite" else pg_insert
        timestamp = now()
        execution_values = {
            "execution_id": receipt["execution_id"],
            "session_id": session_id,
            "user_id": user_id,
            "request_id": request_id,
            "goal": body["goal"],
            "request_digest": digest,
            "state": receipt.get("state", "running"),
            "outcome": receipt.get("outcome"),
            "used_model_steps": (receipt.get("progress") or {}).get("used_model_steps", 0),
            "max_model_steps": (receipt.get("progress") or {}).get("max_model_steps", 0),
            "final_answer": receipt.get("final_answer"),
            "failure_reason": receipt.get("failure_reason"),
            "artifacts_json": json.dumps(receipt.get("artifacts") or []),
            "verification_json": json.dumps(receipt.get("verification")),
            "is_replayed": int(receipt.get("replayed", False)),
            "session_seq": session_seq,
            "coordination_phase": receipt.get("coordination_phase", "none"),
            "completion_scope": receipt.get("completion_scope", "goal_delivery"),
            "superseded_by_execution_id": receipt.get("superseded_by_execution_id"),
            "pause_reason": receipt.get("pause_reason"),
            "pending_confirmation_json": json.dumps(receipt.get("pending_confirmation")),
            "created_at": timestamp,
            "updated_at": timestamp,
        }
        with self.engine.begin() as connection:
            dispatch = connection.execute(
                select(dispatches).where(
                    dispatches.c.user_id == user_id,
                    dispatches.c.request_id == request_id,
                )
            ).mappings().one()
            if dispatch["session_id"] != session_id or dispatch["session_seq"] != session_seq:
                raise WorkerError(409, "request_conflict")
            if dispatch["dispatch_state"] == "dispatched":
                if dispatch["execution_id"] != receipt["execution_id"]:
                    raise WorkerError(409, "request_conflict")
                return
            if dispatch["dispatch_state"] != "pending":
                return

            existing_execution = connection.execute(
                select(executions.c.execution_id).where(
                    executions.c.user_id == user_id,
                    executions.c.request_id == request_id,
                )
            ).scalar_one_or_none()
            if existing_execution and existing_execution != receipt["execution_id"]:
                raise WorkerError(409, "request_conflict")
            connection.execute(
                insert_for_engine(executions)
                .values(**execution_values)
                .on_conflict_do_update(
                    index_elements=["execution_id"],
                    set_={
                        key: value
                        for key, value in execution_values.items()
                        if key not in {"execution_id", "created_at", "used_model_steps", "max_model_steps"}
                    },
                )
            )
            connection.execute(
                insert_for_engine(messages)
                .values(
                    message_id="user:" + receipt["execution_id"],
                    session_id=session_id,
                    user_id=user_id,
                    role="user",
                    content=body["goal"],
                    execution_id=receipt["execution_id"],
                    attachments_json=json.dumps(attachments),
                    created_at=timestamp,
                )
                .on_conflict_do_nothing()
            )
            connection.execute(
                update(dispatches)
                .where(
                    dispatches.c.user_id == user_id,
                    dispatches.c.request_id == request_id,
                    dispatches.c.dispatch_state == "pending",
                )
                .values(
                    dispatch_state="dispatched",
                    execution_id=receipt["execution_id"],
                    error_code=None,
                    error_detail=None,
                    updated_at=timestamp,
                )
            )
            connection.execute(
                update(sessions)
                .where(
                    sessions.c.session_id == session_id,
                    sessions.c.user_id == user_id,
                )
                .values(updated_at=timestamp)
            )

    def by_request(self, user_id: str, request_id: str):
        """返回去重绑定供调用上游前检查。"""
        with self.engine.connect() as connection:
            row = (
                connection.execute(
                    select(executions).where(
                        executions.c.user_id == user_id,
                        executions.c.request_id == request_id,
                    )
                )
                .mappings()
                .first()
            )
            return dict(row) if row else None

    def get(self, user_id: str, execution_id: str) -> dict:
        """执行状态先进行本地归属检查。"""
        with self.engine.connect() as connection:
            row = (
                connection.execute(
                    select(executions).where(
                        executions.c.user_id == user_id,
                        executions.c.execution_id == execution_id,
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise WorkerError(404, "not_found")
            return projection(row)

    def save_upload(self, user_id: str, file: dict) -> None:
        """保存上传回执供会话受理时读取。"""
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        insert_upload = (
            sqlite_insert if self.engine.dialect.name == "sqlite" else pg_insert
        )
        values = json.dumps(file)
        statement = insert_upload(uploads).values(
            user_id=user_id, file_id=file["file_id"], file_metadata=values
        )
        with self.engine.begin() as connection:
            connection.execute(
                statement.on_conflict_do_update(
                    index_elements=["user_id", "file_id"],
                    set_={"file_metadata": values},
                )
            )

    def attachment_snapshot(self, user_id: str, file_ids: list[str]) -> list[dict]:
        """按提交顺序读取本人附件，未知标识返回 404。"""
        if not file_ids:
            return []
        with self.engine.connect() as connection:
            rows = dict(
                connection.execute(
                    select(uploads.c.file_id, uploads.c.file_metadata).where(
                        uploads.c.user_id == user_id, uploads.c.file_id.in_(file_ids)
                    )
                ).all()
            )
        if any(file_id not in rows for file_id in file_ids):
            raise WorkerError(404, "not_found")
        return [json.loads(rows[file_id]) for file_id in file_ids]

    def record(
        self,
        user_id: str,
        session_id: str,
        body: dict,
        digest: str,
        receipt: dict,
        attachments: tuple[dict, ...] = (),
    ) -> bool:
        """一次事务绑定执行并插入用户消息，竞态依赖唯一约束判定。"""
        execution_id = receipt["execution_id"]
        try:
            with self.engine.begin() as connection:
                sequence = connection.execute(
                    update(sessions)
                    .where(
                        sessions.c.session_id == session_id,
                        sessions.c.user_id == user_id,
                    )
                    .values(last_seq=sessions.c.last_seq + 1, updated_at=now())
                    .returning(sessions.c.last_seq)
                ).scalar_one_or_none()
                if sequence is None:
                    raise WorkerError(404, "not_found")
                connection.execute(
                    insert(executions).values(
                        execution_id=execution_id,
                        session_id=session_id,
                        user_id=user_id,
                        request_id=body["request_id"],
                        goal=body["goal"],
                        request_digest=digest,
                        state="running",
                        outcome=None,
                        used_model_steps=0,
                        max_model_steps=0,
                        final_answer=None,
                        failure_reason=None,
                        artifacts_json="[]",
                        verification_json="null",
                        is_replayed=int(receipt.get("replayed", False)),
                        session_seq=sequence,
                        created_at=now(),
                        updated_at=now(),
                    )
                )
                connection.execute(
                    insert(messages).values(
                        message_id="user:" + execution_id,
                        session_id=session_id,
                        user_id=user_id,
                        role="user",
                        content=body["goal"],
                        execution_id=execution_id,
                        attachments_json=json.dumps(attachments),
                        created_at=now(),
                    )
                )
                connection.execute(
                    update(sessions)
                    .where(
                        sessions.c.session_id == session_id,
                        sessions.c.user_id == user_id,
                    )
                    .values(updated_at=now())
                )
            return False
        except IntegrityError:
            existing = self.by_request(user_id, body["request_id"])
            if (
                existing is None
                or existing["request_digest"] != digest
                or existing["session_id"] != session_id
            ):
                raise WorkerError(409, "request_conflict") from None
            return True

    def synchronize(self, user_id: str, execution_id: str, result: dict) -> dict:
        """只更新运行中的投影，终态助手消息与状态同事务。"""
        with self.engine.begin() as connection:
            progress = result.get("progress") or {}
            changed = connection.execute(
                update(executions)
                .where(
                    executions.c.execution_id == execution_id,
                    executions.c.user_id == user_id,
                    executions.c.state != "ended",
                )
                .values(
                    state=result["state"],
                    outcome=result.get("outcome"),
                    used_model_steps=progress.get("used_model_steps", 0),
                    max_model_steps=progress.get("max_model_steps", 0),
                    final_answer=result.get("final_answer"),
                    failure_reason=result.get("failure_reason"),
                    artifacts_json=json.dumps(result.get("artifacts") or []),
                    verification_json=json.dumps(result.get("verification")),
                    coordination_phase=result.get("coordination_phase", "none"),
                    completion_scope=result.get("completion_scope", "goal_delivery"),
                    superseded_by_execution_id=result.get("superseded_by_execution_id"),
                    pause_reason=result.get("pause_reason"),
                    pending_confirmation_json=json.dumps(result.get("pending_confirmation")),
                    updated_at=now(),
                )
            ).rowcount
            if changed and result["state"] == "ended":
                row = (
                    connection.execute(
                        select(executions).where(
                            executions.c.execution_id == execution_id,
                            executions.c.user_id == user_id,
                        )
                    )
                    .mappings()
                    .one()
                )
                connection.execute(
                    insert(messages).values(
                        message_id="assistant:" + execution_id,
                        session_id=row["session_id"],
                        user_id=user_id,
                        role="assistant",
                        content=result.get("final_answer")
                        or result.get("failure_reason")
                        or "执行已结束",
                        execution_id=execution_id,
                        attachments_json="[]",
                        created_at=now(),
                    )
                )
                connection.execute(
                    update(sessions)
                    .where(
                        sessions.c.session_id == row["session_id"],
                        sessions.c.user_id == user_id,
                    )
                    .values(updated_at=now())
                )
        return self.get(user_id, execution_id)

    def close(self):
        """释放数据库连接池。"""
        self.engine.dispose()
