"""
模块定位：Gateway application 层 —— 会话与执行协同用例。
核心职责：校验当前用户对会话的归属、在提交前完成 Gateway 侧 `request_id` 去重与冲突拦截，
          并将下游 Worker 的执行进度、答复、产物清单与核验证据同步回本地会话投影。
设计边界：不运行模型或沙箱，不直接操作 SQL/HTTP 细节，也不替 Worker 裁决执行终态。
协作关系：由 `api/routes.py` 调用；左侧通过 `SessionRepositoryPort` 读写独立会话账本（`chat_*` 表），
          右侧通过 `WorkerClientPort` 对接真实或 Mock 的 `agent-worker`（仅未进入 `ended` 时向 Worker 拉取新状态）。
"""

import asyncio
import hashlib
import json
from ports.sessions import SessionRepositoryPort
from ports.worker import WorkerClientPort, WorkerError


class ChatService:
    """执行只通过 Worker 端口推进，会话账本记录可恢复投影。"""

    def __init__(self, repository: SessionRepositoryPort, worker: WorkerClientPort):
        self.repository = repository
        self.worker = worker

    async def submit(self, user_id: str, session_id: str, body: dict) -> dict:
        """同号重放只返回既有执行，同号异内容或跨会话返回冲突。"""
        await asyncio.to_thread(self.repository.detail, user_id, session_id)
        digest = hashlib.sha256(
            json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        existing = await asyncio.to_thread(
            self.repository.by_request, user_id, body["request_id"]
        )
        if existing:
            if (
                existing["request_digest"] != digest
                or existing["session_id"] != session_id
            ):
                raise WorkerError(409, "request_conflict")
            return {
                "execution_id": existing["execution_id"],
                "state": existing["state"],
                "replayed": True,
            }
        attachments = await asyncio.to_thread(
            self.repository.attachment_snapshot, user_id, body["input_file_ids"]
        )
        receipt = await self.worker.create(user_id, body)
        replayed = await asyncio.to_thread(
            self.repository.record,
            user_id,
            session_id,
            body,
            digest,
            receipt,
            tuple(attachments),
        )
        return {**receipt, "replayed": replayed or receipt.get("replayed", False)}

    async def status(self, user_id: str, execution_id: str) -> dict:
        """先校验本地归属，终态缓存避免重复查询和重复助手消息。"""
        current = await asyncio.to_thread(self.repository.get, user_id, execution_id)
        if current["state"] == "ended":
            return current
        result = await self.worker.get(user_id, execution_id)
        synced = await asyncio.to_thread(
            self.repository.synchronize, user_id, execution_id, result
        )
        if synced["state"] != "ended":
            return {
                **synced,
                "pause_reason": result.get("pause_reason"),
                "authorized_tools": result.get("authorized_tools") or [],
                "skills": result.get("skills") or [],
            }
        return synced
