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
    insert,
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
    Column("created_at", String),
    Column("updated_at", String),
    UniqueConstraint("user_id", "request_id"),
    comment="Worker 执行的本地投影与幂等绑定",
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
    result["artifacts"] = json.loads(result.pop("artifacts_json"))
    result["verification"] = json.loads(result.pop("verification_json"))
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
            if not connection.execute(select(migrations.c.version)).first():
                connection.execute(
                    insert(migrations).values(version=1, applied_at=now())
                )
            elif connection.execute(select(migrations.c.version)).scalar() != 1:
                raise ValueError("不支持的 Gateway 数据库版本")

    def create_session(self, user_id: str, title: str) -> dict:
        """生成独立会话，尚未创建任何 Worker 执行。"""
        row = dict(
            session_id=str(uuid4()),
            user_id=user_id,
            title=title,
            created_at=now(),
            updated_at=now(),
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
                        .order_by(executions.c.created_at.desc())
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
            records = [
                projection(item)
                for item in connection.execute(
                    select(executions)
                    .where(
                        executions.c.session_id == session_id,
                        executions.c.user_id == user_id,
                    )
                    .order_by(executions.c.created_at)
                ).mappings()
            ]
            return {**dict(row), "messages": msg, "executions": records}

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
                    executions.c.state == "running",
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
