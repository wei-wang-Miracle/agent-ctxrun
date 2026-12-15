"""
模块定位：Skill Hub adapters 层 —— MinIO 对象存储适配器。
核心职责：实现 `ObjectStorePort`，将不可变技能包 ZIP 与可选图标写入共享 MinIO 桶（默认 `agent-worker`）
          的隔离前缀（默认 `skill-hub/`）下，并在上传后做基础存在与字节读回核对。
设计边界：绝不修改或删除 `agent-worker` 原生对象键路径；通过配置前缀自然隔离双方命名空间。
协作关系：被 `bootstrap/composition.py` 初始化并注入 `application/skill_service.py`。
"""

from __future__ import annotations

from io import BytesIO

from minio import Minio
from minio.error import S3Error

from capability_hub.core.domain import SkillDomainError


class MinioObjectStore:
    """
    功能：基于 MinIO Python SDK 的不可变技能资产对象存储适配器。
    作用：确保所有 Skill Hub 二进制资产均存放在配置前缀下，读取时强制上限保护并映射存储异常为受控领域错误。
    """

    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        secure: bool = False,
        key_prefix: str = "skill-hub/",
    ) -> None:
        self._bucket = bucket
        clean_prefix = key_prefix.strip().lstrip("/")
        if clean_prefix and not clean_prefix.endswith("/"):
            clean_prefix += "/"
        self._prefix = clean_prefix
        self._client = Minio(
            endpoint,
            access_key=access_key,
            secret_key=secret_key,
            secure=secure,
        )

    def ensure_bucket(self) -> None:
        """在启动期确保存储桶已就绪；使用仅限前缀权限的子账号时若无桶级权限则跳过建桶检查。"""
        try:
            if not self._client.bucket_exists(self._bucket):
                self._client.make_bucket(self._bucket)
        except S3Error as err:
            if err.code == "AccessDenied":
                return
            raise

    def _full_key(self, object_key: str) -> str:
        """拼接隔离前缀，保证 Skill Hub 对象键永远落在独立前缀下。"""
        return self._prefix + object_key.lstrip("/")

    def put_bytes(self, object_key: str, data: bytes, *, content_type: str) -> None:
        """上传固定字节对象，并在失败时映射为 503 存储不可用错误。"""
        full_key = self._full_key(object_key)
        try:
            self._client.put_object(
                self._bucket,
                full_key,
                BytesIO(data),
                len(data),
                content_type=content_type,
            )
            # 读回核对长度，防止半写或静默截断
            stat = self._client.stat_object(self._bucket, full_key)
            if int(stat.size or 0) != len(data):
                raise SkillDomainError(502, "技能包写入对象存储后大小校验不一致", error_code="STORAGE_VERIFY_FAILED")
        except SkillDomainError:
            raise
        except S3Error as err:
            raise SkillDomainError(503, "技能包对象存储暂不可用", error_code="STORAGE_UNAVAILABLE") from err

    def get_bytes(self, object_key: str, *, max_bytes: int) -> bytes:
        """受限读取对象字节流并确保底层 HTTP 连接及时归还连接池。"""
        full_key = self._full_key(object_key)
        try:
            response = self._client.get_object(self._bucket, full_key)
            try:
                data = response.read(max_bytes + 1)
            finally:
                response.close()
                response.release_conn()
        except S3Error as err:
            if err.code == "NoSuchKey":
                raise SkillDomainError(404, "技能包对象不存在", error_code="OBJECT_NOT_FOUND") from err
            raise SkillDomainError(502, "无法从对象存储读取技能包", error_code="STORAGE_READ_ERROR") from err

        if len(data) > max_bytes:
            raise SkillDomainError(502, "存储对象超过允许大小上限", error_code="OBJECT_TOO_LARGE")
        return data

    def ping(self) -> bool:
        """通过探测 packages/ 下哨兵对象验证连通性与最小权限凭证（兼容仅授权 packages/* 的子账号）。"""
        try:
            self._client.stat_object(self._bucket, self._full_key("packages/__health_probe__"))
            return True
        except S3Error as err:
            return err.code == "NoSuchKey"
        except Exception:
            return False
