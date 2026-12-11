"""
模块定位：adapters.inbound 层 —— 通用文件上传、文件任务解析与固定产物下载接口。
核心职责：
    1. 提供 `/v1/files` 通用小文件上传入口（支持任意格式，按用户隔离内容寻址写入 MinIO 并记录元数据）；
    2. 在 `/v1/executions` 创建执行时校验输入可用性并按 `verification.select_file_rule` 规划通用或专项任务；
    3. 保留 `/v1/file-executions` 显式 CSV 合并入口，并提供通用产物校验与流式下载接口。
设计边界：不运行沙箱或模型，不跳过核心门禁；仅发布已提交清单中的真实产物。
协作关系：与 `api.py` 同属入站适配层，通过 `app.state.resolve_files` / `describe_files` 挂接文件能力，
          向下调用 `ExecutionControl`、`ExecutionRepositoryPort`、`ObjectStorePort` 与 `verification.py`。
"""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import posixpath
import re
import tempfile
from urllib.parse import quote

from fastapi import File, Form, Header, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from application.verification import (
    RULE,
    AppendExpectation,
    digest,
    select_file_rule,
)
from core.execution import ExecutionState, RequestConflictError

_MAX_INPUT_BYTES = 64 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 256 * 1024
_RULE_SAMPLE_BYTES = 32 * 1024
logger = logging.getLogger(__name__)


def _safe_filename(raw_name: str | None, fallback: str = "input.bin") -> str:
    """清理上传文件名中的目录穿越片段，保留基础文件名与扩展名。"""
    base = posixpath.basename((raw_name or "").replace("\\", "/")).strip()
    return base or fallback


def install_files(app, control, repository, store, *, max_input_bytes: int = _MAX_INPUT_BYTES):
    """
    功能：为启用了 `files` 配置的 Worker 注册上传、解析挂载、证据描述与产物下载接口。
    """

    async def _read_sample_for_rule(object_key: str) -> bytes:
        """
        功能：为规则预检按流读取最多 32 KiB 头部样本，避免受理请求时把 64 MiB 大文件整包拉进内存。
        """
        open_stream = getattr(store, "open_read_stream", None)
        if callable(open_stream):
            buf = bytearray()
            async for chunk in open_stream(object_key, chunk_size=_RULE_SAMPLE_BYTES):
                need = _RULE_SAMPLE_BYTES - len(buf)
                buf.extend(chunk[:need])
                if len(buf) >= _RULE_SAMPLE_BYTES:
                    break
            raw_sample = bytes(buf)
            # 若样本在上限处被截断，退回至最后一个完整换行符，防止劈断多字节 UTF-8 或半行 CSV 记录。
            if len(raw_sample) >= _RULE_SAMPLE_BYTES and b"\n" in raw_sample:
                raw_sample = raw_sample[: raw_sample.rfind(b"\n") + 1]
            return raw_sample
        return await store.get_bytes(object_key)

    async def resolve_files(user, file_ids, goal):
        """
        功能：按用户命名空间解析已上传的输入文件，并根据目标规划通用解析或专项核验任务。
        作用：对大文件仅通过头部采样与轻量元信息检查存在性并判定规则，绝不在受理接口把全量文件塞进内存。
        """
        if any(re.fullmatch(r"[0-9a-f]{64}", file_id) is None for file_id in file_ids):
            raise HTTPException(422, "文件标识无效")

        uploaded_meta = await repository.get_uploaded_files(user, list(file_ids))
        user_prefix = "inputs/" + digest(user.encode()) + "/"
        items: list[dict[str, str]] = []
        for index, file_id in enumerate(file_ids):
            meta = uploaded_meta.get(file_id)
            if meta is not None:
                items.append(
                    {
                        "object_key": meta["object_key"],
                        "filename": meta["filename"],
                    }
                )
            else:
                items.append(
                    {
                        "object_key": user_prefix + file_id,
                        "filename": f"input_{index}",
                    }
                )

        try:
            head_fn = getattr(store, "head_object", None)
            if callable(head_fn):
                for item in items:
                    if await head_fn(item["object_key"]) is None:
                        raise FileNotFoundError(item["object_key"])
            payloads = [await _read_sample_for_rule(item["object_key"]) for item in items]
        except Exception:
            raise HTTPException(404, "输入文件不可用") from None

        try:
            rule = select_file_rule(goal, payloads)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return tuple(items), rule

    async def describe_files(execution):
        """
        功能：为执行组装已提交的最终产物或阶段产物清单与服务端核验证据。
        作用：从 exec_artifacts 统一读取主交付、辅助材料与最新阶段快照产物，并从执行快照读取核验证据。
        """
        artifacts: list[dict] = []
        verification = getattr(execution, "verification", None)
        if execution.state in (ExecutionState.PAUSED, ExecutionState.ENDED):
            if hasattr(repository, "list_artifacts"):
                rows = await repository.list_artifacts(execution.execution_id)
                for item in rows:
                    kind = item.get("artifact_kind", "final")
                    if kind == "stage":
                        if not execution.latest_snapshot_id:
                            continue
                        if item.get("snapshot_id") not in (None, execution.latest_snapshot_id):
                            continue
                    art = dict(item)
                    art.setdefault("role", "supporting" if kind == "stage" else "primary")
                    artifacts.append(art)
            if execution.latest_snapshot_id and not any(a.get("artifact_kind") == "stage" for a in artifacts):
                snapshot = await repository.get_stage_snapshot(execution.latest_snapshot_id)
                if snapshot is not None and snapshot.execution_id == execution.execution_id:
                    for index, item in enumerate(snapshot.stage_artifacts):
                        artifact = dict(item)
                        artifact.setdefault("artifact_id", f"stage_{index}")
                        artifact.setdefault("artifact_kind", "stage")
                        artifact.setdefault("role", "supporting")
                        artifacts.append(artifact)
        return artifacts, verification

    app.state.resolve_files = resolve_files
    app.state.describe_files = describe_files

    @app.post("/v1/files", status_code=201)
    async def upload(
        file: UploadFile = File(), user: str = Header(alias="X-User-ID", min_length=1)
    ):
        """
        功能：分块流式上传最大 64 MiB 文件并返回绑定当前用户的内容标识（避免大文件全量占满内存）。
        """
        if not user.strip():
            raise HTTPException(422, "用户不能为空")

        hasher = hashlib.sha256()
        total_size = 0
        limit_mib = max(1, max_input_bytes // (1024 * 1024))
        spool = tempfile.SpooledTemporaryFile(max_size=1024 * 1024)
        try:
            while chunk := await file.read(_UPLOAD_CHUNK_BYTES):
                total_size += len(chunk)
                if total_size > max_input_bytes:
                    raise HTTPException(413, f"单文件上限为 {limit_mib} MiB")
                hasher.update(chunk)
                spool.write(chunk)

            filename = _safe_filename(file.filename)
            guessed, _ = mimetypes.guess_type(filename)
            content_type = file.content_type or guessed or "application/octet-stream"
            file_id = hasher.hexdigest()
            object_key = "inputs/" + digest(user.encode()) + "/" + file_id

            try:
                put_stream = getattr(store, "put_stream", None)
                if callable(put_stream):
                    spool.seek(0)
                    await put_stream(object_key, spool, total_size, file_id, content_type=content_type)
                else:
                    spool.seek(0)
                    await store.put_bytes(object_key, spool.read(), content_type=content_type)
            except Exception as error:
                logger.error("上传写入对象存储失败（%s）", type(error).__name__)
                raise HTTPException(502, "对象存储写入失败，请检查 Bucket 访问权限或连接配置") from None
        finally:
            spool.close()
            await file.close()

        await repository.save_uploaded_file(
            user_id=user,
            file_id=file_id,
            filename=filename,
            content_type=content_type,
            size_bytes=total_size,
            object_key=object_key,
        )
        return dict(
            file_id=file_id,
            object_key=object_key,
            filename=filename,
            size_bytes=total_size,
            sha256=file_id,
            content_type=content_type,
        )

    @app.post("/v1/file-executions", status_code=202)
    async def submit(
        request_id: str = Form(min_length=1, max_length=255),
        rule: str = Form(""),
        files: list[UploadFile] = File(),
        user: str = Header(alias="X-User-ID", min_length=1),
    ):
        """保留显式规则的多 CSV 合并提交入口，供直接表单集成测试调用。"""
        if not user.strip() or not request_id.strip() or not 1 <= len(files) <= 8:
            raise HTTPException(422, "用户、请求标识或文件数量不合法")
        if rule != RULE:
            raise HTTPException(
                422, "需要明确合并规则：按输入顺序追加、保留重复行和一个表头"
            )
        payloads = []
        filenames = []
        for item in files:
            data = await item.read(max_input_bytes + 1)
            if len(data) > max_input_bytes:
                limit_mib = max(1, max_input_bytes // (1024 * 1024))
                raise HTTPException(413, f"单文件上限为 {limit_mib} MiB")
            payloads.append(data)
            filenames.append(_safe_filename(item.filename, "input.csv"))
        try:
            AppendExpectation.prepare(payloads, rule)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        keys = tuple(
            "inputs/" + digest(user.encode()) + "/" + digest(data) for data in payloads
        )
        job_inputs = tuple(
            {"object_key": key, "filename": fname}
            for key, fname in zip(keys, filenames)
        )
        for key, data in zip(keys, payloads):
            await store.put_bytes(key, data, content_type="text/csv")
        try:
            result = await control.create(
                user_id=user,
                request_id=request_id,
                goal="按输入顺序追加 CSV，保留重复行和一个表头",
                file_inputs=job_inputs,
                file_rule=rule,
            )
        except RequestConflictError:
            raise HTTPException(409, "请求标识与既有任务冲突") from None
        return dict(
            execution_id=result.execution.execution_id,
            state=result.execution.state.value,
            replayed=result.is_replayed,
        )

    @app.get("/v1/executions/{execution_id}/artifacts/{artifact_id}/download")
    @app.get("/v1/executions/{execution_id}/artifact")
    async def download(
        execution_id: str,
        artifact_id: str = "result",
        user: str = Header(alias="X-User-ID"),
    ):
        """核对归属与已提交产物清单后，按实际文件名和 MIME 类型流式交付不可变产物。"""
        execution = await control.get(user_id=user, execution_id=execution_id)
        if execution is None:
            raise HTTPException(404, "无可下载产物")
        artifacts, _ = await describe_files(execution)
        evidence = next((item for item in artifacts if item.get("artifact_id") == artifact_id), None)
        if evidence is None or "object_key" not in evidence:
            raise HTTPException(404, "产物不存在")
        filename = evidence.get("filename", "artifact.bin")
        media_type = evidence.get("content_type") or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        expected_size = evidence.get("size_bytes", evidence.get("size"))
        expected_sha256 = evidence.get("sha256")
        if not isinstance(expected_size, int) or not isinstance(expected_sha256, str):
            raise HTTPException(404, "产物不存在")
        ascii_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "artifact"
        headers = {
            "ETag": '"' + expected_sha256 + '"',
            "Content-Disposition": f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(filename)}",
        }
        open_stream = getattr(store, "open_read_stream", None)
        head_fn = getattr(store, "head_object", None)
        if callable(open_stream):
            if callable(head_fn):
                meta = await head_fn(evidence["object_key"])
                if meta is None or meta.size_bytes != expected_size or meta.sha256 != expected_sha256:
                    raise HTTPException(502, "产物校验失败")
            return StreamingResponse(
                open_stream(evidence["object_key"], chunk_size=65536),
                media_type=media_type,
                headers=headers,
            )
        data = await store.get_bytes(evidence["object_key"])
        if len(data) != expected_size or digest(data) != expected_sha256:
            raise HTTPException(502, "产物校验失败")
        return StreamingResponse(
            (data[i : i + 65536] for i in range(0, len(data), 65536)),
            media_type=media_type,
            headers=headers,
        )
