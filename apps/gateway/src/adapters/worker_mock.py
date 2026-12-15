"""纯内存 A 阶段替身，CSV 产物和核验均处理真实字节。"""

import csv
from datetime import datetime, timezone
import hashlib
import io
import json
from uuid import uuid4

from ports.worker import Download, EventStream, WorkerError

csv.field_size_limit(2 * 1024 * 1024)


def parse_csv(data: bytes) -> list[list[str]]:
    """以逻辑记录读取 CSV，拒绝空表头或列宽不一致。"""
    try:
        rows = list(
            csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        )
    except (UnicodeError, csv.Error):
        raise WorkerError(422, "invalid_csv") from None
    if not rows or not rows[0] or any(len(row) != len(rows[0]) for row in rows):
        raise WorkerError(422, "invalid_csv")
    return rows


class MockPhaseAWorkerClient:
    """首轮查询保持运行，次轮独立验证后发布结果。"""

    def __init__(self):
        self.files = {}
        self.executions = {}
        self.requests = {}

    async def status(self) -> dict:
        """替身明确标注自身模式。"""
        return {
            "mode": "mock",
            "connected": True,
            "capabilities": {"chat": True, "files": True, "verification": True},
        }

    async def upload(self, user_id: str, filename: str, data: bytes | object) -> dict:
        """固定上传快照并绑定用户（支持任意 <= 64 MiB 的通用文件）。"""
        if not isinstance(data, (bytes, bytearray)):
            data.seek(0)
            data = data.read()
        if len(data) > 64 * 1024 * 1024:
            raise WorkerError(413, "file_too_large")
        digest = hashlib.sha256(data).hexdigest()
        info = {
            "file_id": digest,
            "filename": filename,
            "size_bytes": len(data),
            "sha256": digest,
            "object_key": f"mock/inputs/{hashlib.sha256(user_id.encode()).hexdigest()}/{digest}",
        }
        self.files[user_id, digest] = (data, info)
        return info

    async def create(self, user_id: str, body: dict) -> dict:
        """同一用户请求号只绑定一种完整输入。"""
        digest = hashlib.sha256(
            json.dumps(
                {name: value for name, value in body.items() if name != "context_execution_ids"},
                sort_keys=True,
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        key = (user_id, body["request_id"])
        if key in self.requests:
            existing, execution_id = self.requests[key]
            if existing != digest:
                raise WorkerError(409, "request_conflict")
            return {
                "execution_id": execution_id,
                "state": self.executions[execution_id]["result"]["state"],
                "replayed": True,
            }
        inputs = []
        for file_id in body.get("input_file_ids", []):
            if (user_id, file_id) not in self.files:
                raise WorkerError(404, "not_found")
            inputs.append(self.files[user_id, file_id])
        execution_id = str(uuid4())
        now = datetime.now(timezone.utc).isoformat()
        result = {
            "execution_id": execution_id,
            "request_id": body["request_id"],
            "state": "running",
            "outcome": None,
            "progress": {"used_model_steps": 0, "max_model_steps": 8},
            "final_answer": None,
            "failure_reason": None,
            "artifacts": [],
            "verification": None,
            "current_report": {
                "phase": "preparing",
                "title": "正在理解需求并规划执行",
                "detail": None,
                "step_index": 0,
                "started_at": now,
            },
        }
        self.executions[execution_id] = {
            "user_id": user_id,
            "body": body,
            "inputs": inputs,
            "polls": 0,
            "result": result,
            "events": [
                {
                    "seq": 1,
                    "execution_id": execution_id,
                    "step_index": 1,
                    "audience": "user_report",
                    "event_type": "stage_report",
                    "phase": "preparing",
                    "status": "running",
                    "title": "正在理解需求并规划执行",
                    "detail": None,
                    "payload": {},
                    "duration_ms": None,
                    "created_at": now,
                }
            ],
        }
        self.requests[key] = (digest, execution_id)
        return {"execution_id": execution_id, "state": "running", "replayed": False}

    def owned(self, user_id: str, execution_id: str) -> dict:
        """所有执行入口统一隐藏其他用户资源。"""
        record = self.executions.get(execution_id)
        if not record or record["user_id"] != user_id:
            raise WorkerError(404, "not_found")
        return record

    async def get(self, user_id: str, execution_id: str) -> dict:
        """每次运行中查询推进一轮，终态固定。"""
        record = self.owned(user_id, execution_id)
        result = record["result"]
        if result["state"] == "ended":
            return result
        record["polls"] += 1
        result["progress"]["used_model_steps"] = min(record["polls"], 2)
        if record["polls"] == 1:
            return result
        result.update(
            state="ended",
            outcome="complete",
            final_answer="Mock A-Stage 已完成。收到目标：" + record["body"]["goal"],
            current_report={
                "phase": "done",
                "title": "已完成任务并整理答复",
                "detail": None,
                "step_index": result["progress"]["used_model_steps"],
                "started_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        events = record.setdefault("events", [])
        if not any(ev.get("event_type") == "execution_ended" for ev in events):
            next_seq = (events[-1]["seq"] if events else 0) + 1
            events.append(
                {
                    "seq": next_seq,
                    "execution_id": execution_id,
                    "step_index": result["progress"]["used_model_steps"],
                    "audience": "user_report",
                    "event_type": "execution_ended",
                    "phase": "done",
                    "status": "succeeded",
                    "title": "已完成任务并整理答复",
                    "detail": None,
                    "payload": {"outcome": "complete"},
                    "duration_ms": 120,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            )
        if record["inputs"]:
            goal = record["body"]["goal"]
            if any(k in goal for k in ("追加", "合并", "模拟假核验")) and not any(
                k in goal for k in ("解析", "分析", "统计", "总结", "对比", "差异")
            ):
                self.finish_csv(record)
            else:
                self.finish_general_files(record)
        return result

    async def control(self, user_id: str, execution_id: str, body: dict) -> dict:
        record = self.owned(user_id, execution_id)
        result = record["result"]
        action = body.get("action")
        if action == "pause" and result["state"] == "running":
            result.update(state="paused", pause_reason="用户请求暂停")
        elif action == "cancel" and result["state"] != "ended":
            result.update(state="ended", outcome="canceled", final_answer="已取消")
        elif action == "resume" and result["state"] == "paused":
            confirm_op = body.get("confirm_operation_id")
            confirm_decision = body.get("confirm_decision")
            pending_conf = result.get("pending_confirmation")
            if pending_conf is not None and not confirm_op:
                raise WorkerError(409, "confirmation_required")
            if confirm_op is not None:
                if pending_conf is None or pending_conf.get("operation_id") != confirm_op:
                    raise WorkerError(409, "confirmation_mismatch")
                result["pending_confirmation"] = None
                if confirm_decision == "reject":
                    result.update(state="ended", outcome="complete", pause_reason=None, final_answer="已拒绝写操作（Mock 模式）")
                else:
                    result.update(state="running", pause_reason=None)
            else:
                result.update(state="running", pause_reason=None)
        else:
            raise WorkerError(409, "control_conflict")
        return {"execution_id": execution_id, "accepted": True, "request_id": body["request_id"]}

    async def test_run_tool(self, user_id: str, tool_id: str, body: dict) -> dict:
        """Mock 模式试调返回脱敏演练结果。"""
        return {
            "tool_id": tool_id,
            "ok": True,
            "status_code": 200,
            "elapsed_ms": 12,
            "preview_url": f"https://mock.example.com/tools/{tool_id}",
            "payload": f"[Mock 试调] 已收到参数：{body.get('arguments') or {}}",
            "raw_bytes_len": 32,
            "truncated": False,
            "error_kind": None,
            "error_message": "",
        }

    def finish_general_files(self, record: dict):
        """模拟通用文件解析与总结问答（不强制要求合并成 CSV）。"""
        result = record["result"]
        summaries = []
        for data, info in record["inputs"]:
            name = info["filename"]
            try:
                text = data.decode("utf-8-sig")
                line_count = len(text.splitlines())
                summaries.append(f"`{name}`（{len(data)} B，共 {line_count} 行）")
            except UnicodeError:
                summaries.append(f"`{name}`（二进制文件，{len(data)} B）")
        result["verification"] = {
            "rule": "general.file_analysis.v1",
            "inputs": [info for _, info in record["inputs"]],
            "checks": [
                {
                    "name": "answer_present",
                    "passed": True,
                    "detail": f"已完成 {len(record['inputs'])} 个输入文件的解析与问答",
                }
            ],
        }
        result["final_answer"] = (
            f"Mock A-Stage 已读取并解析上传文件：{'、'.join(summaries)}。"
            f"针对目标「{record['body']['goal']}」已完成内容汇总。"
        )

    def finish_csv(self, record: dict):
        """独立解析候选，假核验演练的 exit 0 无法替代逐记录比对。"""
        result = record["result"]
        goal = record["body"]["goal"]
        rows = [parse_csv(data) for data, _ in record["inputs"]]
        expected = [rows[0][0]] + [row for table in rows for row in table[1:]]
        explicit = "追加" in goal and "保留重复" in goal
        false_check = "模拟假核验" in goal
        candidate = expected[:-1] if false_check and len(expected) > 1 else expected
        output = io.StringIO(newline="")
        csv.writer(output, lineterminator="\n").writerows(candidate)
        data = output.getvalue().encode()
        digest = hashlib.sha256(data).hexdigest()
        checks = [
            {
                "name": "明确追加规则",
                "passed": explicit,
                "expected": "按输入顺序追加、保留重复",
                "actual": goal,
            },
            {
                "name": "表头一致",
                "passed": all(table[0] == rows[0][0] for table in rows),
                "expected": rows[0][0],
                "actual": [table[0] for table in rows],
            },
            {
                "name": "记录顺序与重复",
                "passed": parse_csv(data) == expected and not false_check,
                "expected": len(expected) - 1,
                "actual": len(candidate) - 1,
            },
        ]
        result["verification"] = {
            "rule_version": "csv.append.ordered.keep_duplicates.v1",
            "records": len(candidate) - 1,
            "input_versions": [info["sha256"] for _, info in record["inputs"]],
            "inputs": [info for _, info in record["inputs"]],
            "checks": checks,
        }
        if not all(check["passed"] for check in checks):
            result.update(
                outcome="failed",
                final_answer=None,
                failure_reason="服务侧独立核验拦截："
                + (
                    "沙箱 exit 0，候选遗漏记录"
                    if false_check
                    else "缺少明确追加规则或输入表头不一致"
                ),
            )
            return
        result["verification"]["artifact_version"] = digest
        result["artifacts"] = [
            {
                "artifact_id": "result",
                "filename": "result.csv",
                "size_bytes": len(data),
                "sha256": digest,
                "object_key": f"mock/artifacts/{digest}",
                "artifact_kind": "final",
                "role": "primary",
                "is_verified": True,
                "description": "合并结果文件",
            }
        ]
        result["final_answer"] = (
            f"已按输入顺序追加 {len(rows)} 份 CSV，保留 {len(expected) - 1} 条记录和重复行。"
        )
        record["artifact"] = data

    async def download(
        self, user_id: str, execution_id: str, artifact_id: str
    ) -> Download:
        """只有已完成且核验通过的产物可下载。"""
        record = self.owned(user_id, execution_id)
        if artifact_id != "result" or "artifact" not in record:
            raise WorkerError(404, "not_found")

        async def chunks():
            """分块发送已发布快照。"""
            data = record["artifact"]
            for offset in range(0, len(data), 65536):
                yield data[offset : offset + 65536]

        return Download(chunks())

    async def events(
        self, user_id: str, execution_id: str, *, after_seq: int = 0, limit: int = 500
    ) -> dict:
        """返回模拟执行的阶段汇报与轨迹事件。"""
        record = self.owned(user_id, execution_id)
        rows = [item for item in record.get("events", []) if item["seq"] > after_seq][:limit]
        last_seq = rows[-1]["seq"] if rows else after_seq
        return {"execution_id": execution_id, "events": rows, "last_seq": last_seq}

    async def stream(
        self,
        user_id: str,
        execution_id: str,
        *,
        after_seq: int = 0,
        last_event_id: str | None = None,
    ) -> EventStream:
        """模拟 SSE 推送：先补发事件并推进模拟执行状态，终态后收尾。"""
        self.owned(user_id, execution_id)
        cursor = after_seq
        if last_event_id and last_event_id.strip().isdigit():
            cursor = max(cursor, int(last_event_id.strip()))

        async def chunks():
            current = await self.get(user_id, execution_id)
            if current["state"] == "running":
                current = await self.get(user_id, execution_id)
            page = await self.events(user_id, execution_id, after_seq=cursor)
            for ev in page["events"]:
                yield (
                    f"id: {ev['seq']}\nevent: trace_event\n"
                    f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                ).encode("utf-8")
            state_payload = {
                "execution_id": execution_id,
                "state": current["state"],
                "outcome": current["outcome"],
                "used_model_steps": current["progress"]["used_model_steps"],
                "max_model_steps": current["progress"]["max_model_steps"],
                "current_report": current.get("current_report"),
                "pause_reason": current.get("pause_reason"),
                "failure_reason": current.get("failure_reason"),
            }
            yield (
                f"event: execution_state\n"
                f"data: {json.dumps(state_payload, ensure_ascii=False)}\n\n"
            ).encode("utf-8")

        return EventStream(chunks())

    async def close(self):
        """替身没有外部连接。"""
