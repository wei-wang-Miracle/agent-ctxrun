"""
模块定位：adapters.objects 层 —— MinIO 内容寻址对象存储适配器。
核心职责：支持最大 64 MiB 的流式/字节写入、流式分块校验读取及元信息探测，并在写入前登记 7 天上传保护窗口。
设计边界：不在 Worker 上下文或日志中暴露 MinIO 密钥，所有对象键末段必须绑定完整内容的 SHA-256 摘要。
协作关系：实现 `application/ports/object_store.py`，由 `bootstrap/composition.py` 注入运行链路与离线 GC。
"""

import asyncio
from contextlib import nullcontext
import hashlib
import io
from typing import BinaryIO

from application.ports.object_store import StoredObjectRef
from application.verification import digest

MAX_OBJECT_BYTES = 64 * 1024 * 1024
_STREAM_CHUNK_BYTES = 65536


class MinioFiles:
    """实现 ObjectStorePort 的受限大小内容寻址流式读写适配器（默认上限 64 MiB）。"""

    def __init__(self, config, protect_upload=None):
        """在服务侧解包经配置解析器校验的凭据。"""
        from minio import Minio

        self.bucket = config.bucket
        self.max_object_bytes = getattr(config, "max_input_bytes", MAX_OBJECT_BYTES)
        self.protect_upload = protect_upload or (lambda key: nullcontext())
        self.client = Minio(
            config.endpoint,
            access_key=config.access_key.get_secret_value(),
            secret_key=config.secret_key.get_secret_value(),
            secure=config.secure,
        )

    @staticmethod
    def _iter_response_chunks(response, chunk_size: int):
        """兼容真实 MinIO urllib3 响应的 `stream()` 与测试桩 `BytesIO.read()` 分块读取。"""
        stream_fn = getattr(response, "stream", None)
        if callable(stream_fn):
            yield from stream_fn(chunk_size)
            return
        while chunk := response.read(chunk_size):
            yield chunk

    async def _verify_stream_checksum(self, object_key: str, expected_sha256: str) -> int:
        """在线程池中分块回读 MinIO 对象并验证字节长度和 SHA-256，避免全量读入内存。"""
        def verify() -> int:
            response = self.client.get_object(self.bucket, object_key)
            hasher = hashlib.sha256()
            total = 0
            try:
                for chunk in self._iter_response_chunks(response, _STREAM_CHUNK_BYTES):
                    total += len(chunk)
                    if total > self.max_object_bytes:
                        raise ValueError("存储对象超过大小限制")
                    hasher.update(chunk)
                if hasher.hexdigest() != expected_sha256:
                    raise ValueError("存储对象摘要不一致")
                return total
            finally:
                response.close()
                response.release_conn()

        return await asyncio.to_thread(verify)

    async def get_bytes(self, object_key: str) -> bytes:
        """读取固定对象并核对对象键中的摘要。"""
        def read():
            """在线程池执行 SDK 阻塞读取并确保归还连接。"""
            response = self.client.get_object(self.bucket, object_key)
            try:
                data = response.read(self.max_object_bytes + 1)
                if len(data) > self.max_object_bytes:
                    raise ValueError("存储对象超过大小限制")
                if digest(data) != object_key.rsplit("/", 1)[-1]:
                    raise ValueError("存储对象摘要不一致")
                return data
            finally:
                response.close()
                response.release_conn()

        return await asyncio.to_thread(read)

    def remove_object(self, object_key: str) -> None:
        """由停写窗口中的维护命令删除无引用对象。"""
        self.client.remove_object(self.bucket, object_key)

    async def put_stream(
        self,
        object_key: str,
        stream: BinaryIO,
        size_bytes: int,
        expected_sha256: str,
        content_type: str = "application/octet-stream",
    ) -> StoredObjectRef:
        """
        功能：以定长文件流写入 MinIO 并流式回读校验摘要，降低大文件上传期间的内存峰值。
        """
        if size_bytes > self.max_object_bytes or object_key.rsplit("/", 1)[-1] != expected_sha256:
            raise ValueError("对象键必须绑定大小限制内的内容摘要")

        def write() -> None:
            stream.seek(0)
            with self.protect_upload(object_key):
                self.client.put_object(
                    self.bucket,
                    object_key,
                    stream,
                    size_bytes,
                    content_type=content_type,
                )

        upload = asyncio.create_task(asyncio.to_thread(write))
        try:
            await asyncio.shield(upload)
        except asyncio.CancelledError:
            # 取消协程不能停止 SDK 线程。等写入结束后才能确认停写。
            while not upload.done():
                try:
                    await asyncio.shield(upload)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not upload.cancelled():
                upload.exception()
            raise

        verified_size = await self._verify_stream_checksum(object_key, expected_sha256)
        if verified_size != size_bytes:
            raise ValueError("对象回读核对长度不一致")
        return StoredObjectRef(object_key, size_bytes, expected_sha256, content_type)

    async def put_bytes(
        self, object_key: str, payload: bytes, content_type="text/csv"
    ) -> StoredObjectRef:
        """上传不可变内存字节并核对摘要与回读一致性。"""
        expected = digest(payload)
        if len(payload) > self.max_object_bytes or object_key.rsplit("/", 1)[-1] != expected:
            raise ValueError("对象键必须绑定大小限制内的内容摘要")
        return await self.put_stream(
            object_key,
            io.BytesIO(payload),
            len(payload),
            expected,
            content_type=content_type,
        )

    async def open_read_stream(self, object_key: str, chunk_size: int = _STREAM_CHUNK_BYTES):
        """分块流式读取对象并在流末核对整体 SHA-256 完整性（兼容测试内存响应桩）。"""
        expected = object_key.rsplit("/", 1)[-1]

        def open_stream():
            return self.client.get_object(self.bucket, object_key)

        response = await asyncio.to_thread(open_stream)
        hasher = hashlib.sha256()
        total = 0
        try:
            while True:
                def next_chunk() -> bytes:
                    return response.read(chunk_size)

                chunk = await asyncio.to_thread(next_chunk)
                if not chunk:
                    break
                total += len(chunk)
                if total > self.max_object_bytes:
                    raise ValueError("存储对象超过大小限制")
                hasher.update(chunk)
                yield chunk
            if hasher.hexdigest() != expected:
                raise ValueError("存储对象摘要不一致")
        finally:
            await asyncio.to_thread(lambda: (response.close(), response.release_conn()))

    async def head_object(self, object_key: str) -> StoredObjectRef | None:
        """优先通过 MinIO `stat_object` 零字节开销探测对象元信息，缺失时安全降级回读校验。"""
        from minio.error import S3Error

        stat_fn = getattr(self.client, "stat_object", None)
        if callable(stat_fn):
            def stat():
                try:
                    info = stat_fn(self.bucket, object_key)
                    return StoredObjectRef(
                        object_key,
                        int(info.size),
                        object_key.rsplit("/", 1)[-1],
                        getattr(info, "content_type", None) or "application/octet-stream",
                    )
                except S3Error as error:
                    if error.code == "NoSuchKey":
                        return None
                    raise

            return await asyncio.to_thread(stat)

        try:
            data = await self.get_bytes(object_key)
        except S3Error as error:
            if error.code == "NoSuchKey":
                return None
            raise
        return StoredObjectRef(object_key, len(data), digest(data), "application/octet-stream")
