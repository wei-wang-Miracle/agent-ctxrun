"""对象存储适配器契约测试，真实 MinIO 通过独立测试环境变量显式启用。"""

import asyncio
import io
import os
from uuid import uuid4

import pytest
from bootstrap.config import FileConfig
from application.verification import digest
from adapters.objects.minio_store import MinioFiles


def test_minio_sdk_contract_and_corruption(monkeypatch):
    """保留 SDK 调用形态，验证回读、大小限制和被修改对象的拦截。"""

    class Response(io.BytesIO):
        """模拟 SDK 响应的连接释放契约。"""

        def release_conn(self):
            """测试流无需连接池资源。"""

    class Client:
        """只替换传输，执行真实适配器的内容寻址校验。"""

        data = {}

        def __init__(self, *args, **kwargs):
            """接收 SDK 工厂参数。"""

        def put_object(self, bucket, key, stream, size, **kwargs):
            """保存确定版本。"""
            self.data[key] = stream.read(size)

        def get_object(self, bucket, key):
            """返回独立流。"""
            return Response(self.data[key])

    monkeypatch.setattr("minio.Minio", Client)
    config = FileConfig(
        endpoint="test",
        bucket="test",
        access_key_env="A",
        secret_key_env="B",
        access_key="test",
        secret_key="test",
    )

    async def scenario():
        """验证正常对象、流式读取及篡改后拒绝读取。"""
        store = MinioFiles(config)
        data = b"a\n1\n"
        key = "test/" + digest(data)
        reference = await store.put_bytes(key, data)
        assert reference.sha256 == digest(data)
        assert (
            b"".join([chunk async for chunk in store.open_read_stream(key, 2)]) == data
        )
        store.client.data[key] = b"tampered"
        with pytest.raises(ValueError, match="摘要"):
            await store.get_bytes(key)
        with pytest.raises(ValueError, match="对象键"):
            await store.put_bytes(key, b"different")

    asyncio.run(scenario())


@pytest.mark.skipif(
    not os.getenv("TEST_MINIO_ENDPOINT"), reason="需要独立 MinIO 测试端点与 Bucket"
)
def test_live_minio_roundtrip():
    """在真实 MinIO 上验证写后回读、流式读取、元信息和篡改拦截。"""
    config = FileConfig(
        endpoint=os.environ["TEST_MINIO_ENDPOINT"],
        bucket=os.environ["TEST_MINIO_BUCKET"],
        secure=False,
        access_key_env="TEST_MINIO_ACCESS_KEY",
        secret_key_env="TEST_MINIO_SECRET_KEY",
        access_key=os.environ["TEST_MINIO_ACCESS_KEY"],
        secret_key=os.environ["TEST_MINIO_SECRET_KEY"],
    )

    async def scenario():
        """测试仅清理本次创建的对象。"""
        store = MinioFiles(config)
        payload = b"id,text\n1,a\n"
        key = "acceptance/" + uuid4().hex + "/" + digest(payload)
        try:
            reference = await store.put_bytes(key, payload)
            assert await store.get_bytes(key) == payload
            assert (await store.head_object(key)).sha256 == reference.sha256
            assert (
                b"".join([chunk async for chunk in store.open_read_stream(key, 3)])
                == payload
            )
            await asyncio.to_thread(
                store.client.put_object, config.bucket, key, io.BytesIO(b"changed"), 7
            )
            with pytest.raises(ValueError, match="摘要"):
                await store.get_bytes(key)
        finally:
            await asyncio.to_thread(store.client.remove_object, config.bucket, key)

    asyncio.run(scenario())


def test_cancelled_upload_waits_for_writer_to_stop(monkeypatch):
    from threading import Event

    entered, release = Event(), Event()

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def put_object(self, *args, **kwargs):
            entered.set()
            release.wait(5)

    monkeypatch.setattr("minio.Minio", Client)
    store = MinioFiles(FileConfig(
        endpoint="test", bucket="test", access_key_env="A", secret_key_env="B",
        access_key="test", secret_key="test",
    ))

    async def scenario():
        task = asyncio.create_task(store.put_bytes(digest(b"data"), b"data"))
        assert await asyncio.to_thread(entered.wait, 2)
        try:
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
