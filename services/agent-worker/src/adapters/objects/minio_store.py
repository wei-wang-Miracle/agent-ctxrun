"""服务侧内容寻址对象存储，上传后回读校验固定版本。"""

import asyncio
from contextlib import nullcontext
import io

from application.ports.object_store import StoredObjectRef
from application.verification import digest

MAX_OBJECT_BYTES = 2 * 1024 * 1024


class MinioFiles:
    """实现 ObjectStorePort 的受限小文件内容寻址读写。"""
    def __init__(self, config, protect_upload=None):
        """在服务侧解包经配置解析器校验的凭据。"""
        from minio import Minio

        self.bucket = config.bucket
        self.protect_upload = protect_upload or (lambda key: nullcontext())
        self.client = Minio(
            config.endpoint,
            access_key=config.access_key.get_secret_value(),
            secret_key=config.secret_key.get_secret_value(),
            secure=config.secure,
        )

    async def get_bytes(self, object_key: str) -> bytes:
        """读取固定对象并核对对象键中的摘要。"""
        def read():
            """在线程池执行 SDK 阻塞读取并确保归还连接。"""
            response = self.client.get_object(self.bucket, object_key)
            try:
                data = response.read(MAX_OBJECT_BYTES + 1)
                if len(data) > MAX_OBJECT_BYTES:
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

    async def put_bytes(
        self, object_key: str, payload: bytes, content_type="text/csv"
    ) -> StoredObjectRef:
        if len(payload) > MAX_OBJECT_BYTES or object_key.rsplit("/", 1)[-1] != digest(
            payload
        ):
            raise ValueError("对象键必须绑定大小限制内的内容摘要")
        def write():
            with self.protect_upload(object_key):
                self.client.put_object(
                    self.bucket, object_key, io.BytesIO(payload), len(payload),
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
        if await self.get_bytes(object_key) != payload:
            raise ValueError("对象回读核对失败")
        return StoredObjectRef(object_key, len(payload), digest(payload), content_type)

    async def open_read_stream(self, object_key: str, chunk_size=65536):
        """核对小文件完整性后按块交付同一份固定字节。"""
        data = await self.get_bytes(object_key)
        for offset in range(0, len(data), chunk_size):
            yield data[offset : offset + chunk_size]

    async def head_object(self, object_key: str) -> StoredObjectRef | None:
        """查询经过摘要核对的元信息，不存在时返回空。"""
        from minio.error import S3Error

        try:
            data = await self.get_bytes(object_key)
        except S3Error as error:
            if error.code == "NoSuchKey":
                return None
            raise
        return StoredObjectRef(object_key, len(data), digest(data), "application/octet-stream")
