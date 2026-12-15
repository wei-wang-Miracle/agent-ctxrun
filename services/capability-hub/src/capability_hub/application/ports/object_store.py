"""
模块定位：Skill Hub application/ports —— 对象存储端口协议。
核心职责：定义不可变技能包与可选图标字节在底层存储（如本地 MinIO 或内存测试替身）上的读写契约。
设计边界：不关心桶前缀拼装细节；端口只接收相对对象键（如 `packages/<sha256>.zip`）。
协作关系：由 `adapters/objects/minio_store.py` 实现，被 `application/skill_service.py` 调用。
"""

from __future__ import annotations

from typing import Protocol


class ObjectStorePort(Protocol):
    """
    功能：封装技能包与图标二进制对象的持久化读取协议。
    作用：确保上传校验与下载验真逻辑可同时运行在真实 MinIO 与无外部依赖的单测替身之上。
    """

    def put_bytes(self, object_key: str, data: bytes, *, content_type: str) -> None:
        """上传不可变字节流；实现方须确保持久化写入并完成基础校验。"""

    def get_bytes(self, object_key: str, *, max_bytes: int) -> bytes:
        """读取不超过上限的字节流；超出大小或对象不存在时抛出受控异常。"""

    def ping(self) -> bool:
        """检查底层对象存储桶是否可达，用于健康检查端点。"""
