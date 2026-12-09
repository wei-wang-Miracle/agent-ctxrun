"""
模块定位：adapters.inbound 层 —— 通用文件上传、文件任务解析与固定产物下载接口。
核心职责：
    1. 提供 `/v1/files` 通用小文件上传入口（支持任意格式，按用户隔离内容寻址写入 MinIO 并记录元数据）；
    2. 在 `/v1/executions` 创建执行时校验输入可用性并按 `verification.select_file_rule` 规划通用或专项任务；
    3. 保留 `/v1/file-executions` 显式 CSV 合并入口，并提供通用产物校验与流式下载接口。
设计边界：不运行沙箱或模型，不跳过核心门禁；仅在执行已 `complete` 且存在真实产物时开放下载。
协作关系：与 `api.py` 同属入站适配层，通过 `app.state.resolve_files` / `describe_files` 挂接文件能力，
          向下调用 `ExecutionControl`、`ExecutionRepositoryPort`、`ObjectStorePort` 与 `verification.py`。
"""

from __future__ import annotations

import mimetypes
import posixpath
import re
from urllib.parse import quote

from fastapi import File, Form, Header, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from application.verification import (
    RULE,
    AppendExpectation,
    digest,
    select_file_rule,
)
from core.execution import ExecutionOutcome, RequestConflictError

_MAX_INPUT_BYTES = 256 * 1024


def _safe_filename(raw_name: str | None, fallback: str = "input.bin") -> str:
    """清理上传文件名中的目录穿越片段，保留基础文件名与扩展名。"""
    base = posixpath.basename((raw_name or "").replace("\\", "/")).strip()
    return base or fallback


def install_files(app, control, repository, store):
    """
    功能：为启用了 `files` 配置的 Worker 注册上传、解析挂载、证据描述与产物下载接口。
    """

    async def resolve_files(user, file_ids, goal):
        """
        功能：按用户命名空间解析已上传的输入文件，并根据目标规划通用解析或专项核验任务。
        作用：放行普通文件解析、统计、格式转换与问答，同时仅拦截真正缺少规则的歧义多表合并请求。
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
            payloads = [await store.get_bytes(item["object_key"]) for item in items]
        except Exception:
            raise HTTPException(404, "输入文件不可用") from None

        try:
            rule = select_file_rule(goal, payloads)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return tuple(items), rule

    async def describe_files(execution):
        """
        功能：为已完成执行组装可交付产物清单与服务端核验证据。
        作用：同时支持有文件产出的任务（CSV 合并或通用文件加工）与纯文本分析型文件任务。
        """
        if execution.outcome != ExecutionOutcome.COMPLETE:
            return [], None
        job = await repository.file_job(execution.execution_id)
        if not job or not job[1]:
            return [], None
        evidence = job[1]

        # 分支 1：存在可下载物理产物（CSV 专项合并产物或通用加工输出文件）
        if "object_key" in evidence:
            filename = evidence.get("filename", "result.csv")
            artifact = dict(
                artifact_id="result",
                filename=filename,
                object_key=evidence["object_key"],
                size_bytes=evidence["size"],
                sha256=evidence["sha256"],
            )
            verification = dict(
                rule_version=evidence["rule"],
                input_versions=evidence["inputs"],
                artifact_version=evidence["sha256"],
                checks=evidence["checks"],
            )
            return [artifact], verification

        # 分支 2：通用文件分析/统计/问答任务（无文件产物，仅文本答复与核验证据）
        verification = dict(
            rule_version=evidence.get("rule", "general.file_analysis.v1"),
            input_versions=evidence.get("inputs", []),
            checks=evidence["checks"],
        )
        return [], verification

    app.state.resolve_files = resolve_files
    app.state.describe_files = describe_files

    @app.post("/v1/files", status_code=201)
    async def upload(
        file: UploadFile = File(), user: str = Header(alias="X-User-ID", min_length=1)
    ):
        """
        功能：上传任意受限小文件（<= 256 KiB）并返回绑定当前用户的内容标识。
        """
        if not user.strip():
            raise HTTPException(422, "用户不能为空")
        data = await file.read(_MAX_INPUT_BYTES + 1)
        if len(data) > _MAX_INPUT_BYTES:
            raise HTTPException(413, "单文件上限为 256 KiB")

        filename = _safe_filename(file.filename)
        guessed, _ = mimetypes.guess_type(filename)
        content_type = file.content_type or guessed or "application/octet-stream"
        file_id = digest(data)
        object_key = "inputs/" + digest(user.encode()) + "/" + file_id

        await store.put_bytes(object_key, data, content_type=content_type)
        await repository.save_uploaded_file(
            user_id=user,
            file_id=file_id,
            filename=filename,
            content_type=content_type,
            size_bytes=len(data),
            object_key=object_key,
        )
        return dict(
            file_id=file_id,
            object_key=object_key,
            filename=filename,
            size_bytes=len(data),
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
            data = await item.read(_MAX_INPUT_BYTES + 1)
            if len(data) > _MAX_INPUT_BYTES:
                raise HTTPException(413, "单文件上限为 256 KiB")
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
        """核对归属与终态后，按实际文件名和 MIME 类型流式交付已锁定的不可变产物。"""
        execution = await control.get(user_id=user, execution_id=execution_id)
        if execution is None or execution.outcome != ExecutionOutcome.COMPLETE:
            raise HTTPException(404, "无可下载产物")
        job = await repository.file_job(execution_id)
        if not job or not job[1] or "object_key" not in job[1]:
            raise HTTPException(404, "无可下载产物")
        evidence = job[1]
        if artifact_id not in {"result", evidence.get("sha256"), evidence.get("filename")}:
            raise HTTPException(404, "产物不存在")
        data = await store.get_bytes(evidence["object_key"])
        if len(data) != evidence["size"] or digest(data) != evidence["sha256"]:
            raise HTTPException(502, "产物校验失败")
        filename = evidence.get("filename", "result.csv")
        media_type = evidence.get("content_type", "text/csv")
        ascii_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "artifact"
        return StreamingResponse(
            (data[i : i + 65536] for i in range(0, len(data), 65536)),
            media_type=media_type,
            headers={
                "ETag": '"' + evidence["sha256"] + '"',
                "Content-Disposition": f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(filename)}",
            },
        )
