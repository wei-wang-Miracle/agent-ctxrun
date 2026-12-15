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
from collections import defaultdict
from ports.sessions import SessionRepositoryPort
from ports.worker import WorkerClientPort, WorkerError


class ChatService:
    """执行只通过 Worker 端口推进，会话账本记录可恢复投影。"""

    def __init__(self, repository: SessionRepositoryPort, worker: WorkerClientPort):
        self.repository = repository
        self.worker = worker
        self._dispatch_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def submit(self, user_id: str, session_id: str, body: dict) -> dict:
        """先持久化可靠投递，再按原 request_id 幂等转发 Worker。"""
        digest = hashlib.sha256(
            json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        dispatch = await asyncio.to_thread(
            self.repository.prepare_dispatch, user_id, session_id, body, digest
        )
        if dispatch["dispatch_state"] == "dispatched":
            existing = await asyncio.to_thread(
                self.repository.by_request, user_id, body["request_id"]
            )
            return {
                "execution_id": existing["execution_id"],
                "state": existing["state"],
                "replayed": True,
            }
        if dispatch["dispatch_state"] == "failed":
            raise WorkerError(dispatch["error_code"] or 409, dispatch["error_detail"] or "worker_rejected")
        async with self._dispatch_locks[session_id]:
            current = await asyncio.to_thread(
                self.repository.dispatch_by_request, user_id, body["request_id"]
            )
            if current and current["dispatch_state"] == "dispatched":
                existing = await asyncio.to_thread(
                    self.repository.by_request, user_id, body["request_id"]
                )
                return {
                    "execution_id": existing["execution_id"],
                    "state": existing["state"],
                    "replayed": True,
                }
            if current:
                current["pending_predecessor_request_ids"] = (
                    dispatch.get("pending_predecessor_request_ids") or []
                )
                current["replayed"] = dispatch["replayed"]
                dispatch = current
            return await self._deliver_dispatch(user_id, dispatch)

    async def _deliver_dispatch(self, user_id: str, dispatch: dict) -> dict:
        """补发已落账请求，并原子写入 Worker 回执与会话投影。"""
        predecessor_ids = dispatch.get("pending_predecessor_request_ids") or []
        replayed = dispatch["replayed"]
        refreshed = await asyncio.to_thread(
            self.repository.refresh_dispatch_context,
            user_id,
            dispatch["request_id"],
        )
        if refreshed is None:
            current = await asyncio.to_thread(
                self.repository.dispatch_by_request,
                user_id,
                dispatch["request_id"],
            )
            if current and current["dispatch_state"] == "dispatched":
                existing = await asyncio.to_thread(
                    self.repository.by_request, user_id, dispatch["request_id"]
                )
                return {
                    "execution_id": existing["execution_id"],
                    "state": existing["state"],
                    "replayed": True,
                }
            return {"execution_id": None, "state": "pending", "replayed": True}
        refreshed["pending_predecessor_request_ids"] = predecessor_ids
        refreshed["replayed"] = replayed
        dispatch = refreshed
        if predecessor_ids:
            pending = await asyncio.to_thread(
                self.repository.pending_dispatches,
                user_id,
                dispatch["session_id"],
            )
            predecessors = {
                item["request_id"]: item
                for item in pending
                if item["request_id"] in predecessor_ids
            }
            for request_id in predecessor_ids:
                predecessor = predecessors.get(request_id)
                if predecessor is None:
                    continue
                try:
                    await self._deliver_dispatch(user_id, predecessor)
                except WorkerError:
                    return {
                        "execution_id": None,
                        "state": "pending",
                        "replayed": True,
                    }
            refreshed = await asyncio.to_thread(
                self.repository.refresh_dispatch_context,
                user_id,
                dispatch["request_id"],
            )
            if refreshed is None:
                return {"execution_id": None, "state": "pending", "replayed": True}
            refreshed["replayed"] = replayed
            dispatch = refreshed
        try:
            receipt = await self.worker.create(user_id, dispatch["worker_body"])
        except WorkerError as error:
            if 400 <= error.status < 500:
                await asyncio.to_thread(
                    self.repository.mark_dispatch_failed,
                    user_id,
                    dispatch["request_id"],
                    error,
                )
            raise
        await asyncio.to_thread(
            self.repository.finish_dispatch,
            user_id,
            dispatch["request_id"],
            receipt,
            tuple(dispatch["attachments"]),
            dispatch["session_id"],
            dispatch["session_seq"],
            dispatch["worker_body"],
            dispatch["request_digest"],
        )
        return {**receipt, "replayed": dispatch["replayed"] or receipt.get("replayed", False)}

    async def recover_pending(self, user_id: str | None = None, session_id: str | None = None) -> None:
        """按账本顺序恢复未完成投递，Worker request_id 保证重复调用幂等。"""
        pending = await asyncio.to_thread(
            self.repository.pending_dispatches, user_id, session_id
        )
        for dispatch in pending:
            async with self._dispatch_locks[dispatch["session_id"]]:
                current = await asyncio.to_thread(
                    self.repository.pending_dispatches,
                    dispatch["user_id"],
                    dispatch["session_id"],
                )
                for current_dispatch in current:
                    try:
                        await self._deliver_dispatch(
                            current_dispatch["user_id"], current_dispatch
                        )
                    except WorkerError:
                        break

    async def control(self, user_id: str, execution_id: str, body: dict) -> dict:
        """校验本地归属后代理确定性执行控制，并即时同步状态。"""
        await asyncio.to_thread(self.repository.get, user_id, execution_id)
        receipt = await self.worker.control(user_id, execution_id, body)
        result = await self.worker.get(user_id, execution_id)
        await asyncio.to_thread(
            self.repository.synchronize, user_id, execution_id, result
        )
        return receipt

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
                "pending_confirmation": result.get("pending_confirmation"),
                "current_report": result.get("current_report"),
            }
        return synced

    async def events(
        self, user_id: str, execution_id: str, *, after_seq: int = 0, limit: int = 500
    ) -> dict:
        """先校验本地归属，再从 Worker 读取该执行的持久化阶段汇报与轨迹事件。"""
        await asyncio.to_thread(self.repository.get, user_id, execution_id)
        events_fn = getattr(self.worker, "events", None)
        if events_fn is None:
            return {"execution_id": execution_id, "events": [], "last_seq": after_seq}
        return await events_fn(user_id, execution_id, after_seq=after_seq, limit=limit)

    async def stream(
        self,
        user_id: str,
        execution_id: str,
        *,
        after_seq: int = 0,
        last_event_id: str | None = None,
    ):
        """先校验本地归属，再透明代理 Worker SSE 实时事件流。"""
        await asyncio.to_thread(self.repository.get, user_id, execution_id)
        stream_fn = getattr(self.worker, "stream", None)
        if stream_fn is None:
            raise WorkerError(501, "worker_stream_unavailable")
        return await stream_fn(
            user_id, execution_id, after_seq=after_seq, last_event_id=last_event_id
        )

    async def download(self, user_id: str, execution_id: str, artifact_id: str):
        """仅代理本地或最新同步已发布的最终或阶段产物。"""
        current = await asyncio.to_thread(self.repository.get, user_id, execution_id)
        matched = next(
            (item for item in current.get("artifacts", []) if item.get("artifact_id") == artifact_id),
            None,
        )
        if matched is None and (current["state"] == "paused" or artifact_id.startswith("stage_")) and current["state"] != "ended":
            current = await self.status(user_id, execution_id)
            matched = next(
                (item for item in current.get("artifacts", []) if item.get("artifact_id") == artifact_id),
                None,
            )
        if current["state"] not in {"paused", "ended"} or matched is None:
            raise WorkerError(404, "artifact_unavailable")
        return matched, await self.worker.download(user_id, execution_id, artifact_id)
