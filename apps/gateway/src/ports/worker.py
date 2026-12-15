"""接入层调用 Worker 的 HTTP 语义端口。"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import BinaryIO, Protocol


class WorkerError(Exception):
    """可安全返回浏览器的上游错误。"""

    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code


@dataclass
class Download:
    """携带逐块字节流及下载响应类型。"""

    chunks: AsyncIterator[bytes]
    content_type: str = "text/csv; charset=utf-8"


class WorkerClientPort(Protocol):
    """业务只依赖 Worker 公共能力。"""

    async def status(self) -> dict: ...
    async def create(self, user_id: str, body: dict) -> dict: ...
    async def get(self, user_id: str, execution_id: str) -> dict: ...
    async def control(self, user_id: str, execution_id: str, body: dict) -> dict: ...
    async def test_run_tool(self, user_id: str, tool_id: str, body: dict) -> dict: ...
    async def upload(self, user_id: str, filename: str, data: bytes | BinaryIO) -> dict: ...
    async def download(
        self, user_id: str, execution_id: str, artifact_id: str
    ) -> Download: ...
    async def close(self) -> None: ...
