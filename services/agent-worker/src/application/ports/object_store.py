"""
模块定位：洋葱架构 application.ports 层 —— 不可变对象存储端口契约。
核心职责：定义上传、读回核对与流式读取交付物或用户输入文件的统一接口。
设计边界：不包含 MinIO SDK、连接配置、凭据或 Bucket 生命周期管理，凭据严禁跨过端口泄漏到沙箱。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import BinaryIO, Protocol


@dataclass(frozen=True, slots=True)
class StoredObjectRef:
    """
    功能：表示对象存储中已确认存在的不可变对象引用。
    作用：统一携带 `object_key`、`size_bytes` 与 `sha256`，供内核对比发布版本与核验字节完整性。
    """

    object_key: str
    size_bytes: int
    sha256: str
    content_type: str = "application/octet-stream"


class ObjectStorePort(Protocol):
    """
    功能：定义对象存储（如 MinIO）的抽象读写端口。
    作用：支持先固定服务侧字节流上传、再读回校验摘要与大小，并向调用方提供流式下载通道。
    """

    async def put_bytes(
        self,
        object_key: str,
        payload: bytes,
        content_type: str = "application/octet-stream",
    ) -> StoredObjectRef:
        """
        功能：将不可变字节内容写入指定 `object_key`，并返回对象元信息。
        参数：
            object_key: 对象存储中的唯一键。
            payload: 已在服务侧固定下来的完整字节流。
            content_type: 对象 MIME 类型。
        返回：
            StoredObjectRef：包含写入后对象键、字节大小与 SHA-256 摘要的引用。
        """
        ...

    async def put_stream(
        self,
        object_key: str,
        stream: BinaryIO,
        size_bytes: int,
        expected_sha256: str,
        content_type: str = "application/octet-stream",
    ) -> StoredObjectRef:
        """
        功能：以定长可重读流的方式写入大对象（最高支持 64 MiB）并流式回读校验摘要。
        作用：避免将数十兆上传载荷一次性复制成内存字节对象，降低 OOM 风险。
        """
        ...

    async def get_bytes(self, object_key: str) -> bytes:
        """
        功能：读取指定对象的完整字节内容（主要用于上传后回读核对及小文件独立验货）。
        参数：
            object_key: 对象存储中的唯一键。
        返回：
            bytes：对象的原始字节内容。
        """
        ...

    def open_read_stream(
        self,
        object_key: str,
        chunk_size: int = 65536,
    ) -> AsyncIterator[bytes]:
        """
        功能：以异步流方式分块读取对象内容，供 HTTP 下载接口流式返回给调用方。
        参数：
            object_key: 对象存储中的唯一键。
            chunk_size: 每次产出的分块大小（字节），默认 64 KiB。
        返回：
            AsyncIterator[bytes]：按顺序产出对象字节分块的异步迭代器。
        """
        ...

    async def head_object(self, object_key: str) -> StoredObjectRef | None:
        """
        功能：查询对象是否存在及其字节大小、摘要元信息。
        参数：
            object_key: 对象存储中的唯一键。
        返回：
            StoredObjectRef | None：对象存在时返回元信息，不存在时返回 None。
        """
        ...
