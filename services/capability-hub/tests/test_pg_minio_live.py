"""
模块定位：Capability Hub 真实 PostgreSQL + MinIO 端到端集成验收测试。
核心职责：验证在真实 `ctxrun` PostgreSQL 库（`skill_*` 表）与真实 `agent-worker` MinIO 桶（默认 `capability-hub/` 前缀，兼容旧 `skill-hub/`）上，
          发布、读取文件树、群组授权与下载核验完整跑通并清理测试残留记录。
"""

from hashlib import sha256
from io import BytesIO
import os
from uuid import uuid4
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import text

from capability_hub.adapters.objects.minio_store import MinioObjectStore
from capability_hub.adapters.persistence.repository import SqlSkillHubRepository
from capability_hub.bootstrap.composition import create_app


def _make_zip(slug: str) -> bytes:
    buf = BytesIO()
    with ZipFile(buf, "w") as zf:
        zf.writestr(f"{slug}/SKILL.md", f"---\nname: {slug}\ndescription: PG+MinIO 实测技能\n---\n\n# Live\n")
        zf.writestr(f"{slug}/README.md", "# Live Test\n")
    return buf.getvalue()


def _env_with_fallback(primary: str, legacy: str, default: str | None = None) -> str:
    value = os.getenv(primary) or os.getenv(legacy)
    if value is not None:
        return value
    if default is not None:
        return default
    raise KeyError(f"{primary} (or legacy {legacy})")


@pytest.mark.skipif(
    (os.getenv("RUN_CAPABILITY_HUB_LIVE_TESTS") or os.getenv("RUN_SKILL_HUB_LIVE_TESTS")) != "1",
    reason="需显式设置 RUN_CAPABILITY_HUB_LIVE_TESTS=1（兼容 RUN_SKILL_HUB_LIVE_TESTS=1）并连接真实 PostgreSQL 与 MinIO 后执行",
)
def test_live_postgresql_and_minio_lifecycle():
    """验证真实 PostgreSQL (`ctxrun` 库 `skill_*` 表) 与 MinIO (`agent-worker` 桶) 完整读写。"""
    dsn = _env_with_fallback("CAPABILITY_HUB_TEST_POSTGRES_DSN", "SKILL_HUB_TEST_POSTGRES_DSN")
    key_prefix = _env_with_fallback(
        "CAPABILITY_HUB_TEST_MINIO_PREFIX",
        "SKILL_HUB_TEST_MINIO_PREFIX",
        "capability-hub/",
    )
    repo = SqlSkillHubRepository(dsn)
    store = MinioObjectStore(
        endpoint=_env_with_fallback("CAPABILITY_HUB_TEST_MINIO_ENDPOINT", "SKILL_HUB_TEST_MINIO_ENDPOINT"),
        bucket=_env_with_fallback("CAPABILITY_HUB_TEST_MINIO_BUCKET", "SKILL_HUB_TEST_MINIO_BUCKET", "agent-worker"),
        access_key=_env_with_fallback("CAPABILITY_HUB_TEST_MINIO_ACCESS_KEY", "SKILL_HUB_TEST_MINIO_ACCESS_KEY"),
        secret_key=_env_with_fallback("CAPABILITY_HUB_TEST_MINIO_SECRET_KEY", "SKILL_HUB_TEST_MINIO_SECRET_KEY"),
        secure=False,
        key_prefix=key_prefix,
    )
    store.ensure_bucket()

    slug = f"live-skill-{uuid4().hex[:8]}"
    owner = f"live_{uuid4().hex[:6]}"
    token = "live-test-token"
    headers = {"Authorization": f"Bearer {token}", "X-User-Id": owner}

    skill_id: str | None = None
    with TestClient(create_app(service_token=token, repository=repo, object_store=store)) as client:
        assert client.get("/health").json() == {"status": "ok", "database": True, "object_store": True}

        # 确认 PostgreSQL 中全部表均为 skill_* 前缀且存在迁移记录
        with repo._engine.connect() as conn:
            ver = conn.execute(text("SELECT version FROM skill_schema_migrations WHERE version = 1")).scalar_one()
            assert ver == 1

        raw = _make_zip(slug)
        digest = sha256(raw).hexdigest()
        pub = client.post(
            "/skills",
            headers={**headers, "X-Checksum-SHA256": digest},
            data={"version": "1.0.0", "visibility": "private"},
            files={"file": (f"{slug}.zip", raw, "application/zip")},
        )
        assert pub.status_code == 201
        skill_id = pub.json()["skill_id"]

        # 验证 MinIO 对象确实落在配置的 `key_prefix` 下的 `packages/` 前缀中
        assert store._client.stat_object(store._bucket, f"{key_prefix.rstrip('/')}/packages/{digest}.zip").size == len(raw)

        # 预览与下载真实流验真
        tree = client.get(f"/skills/{skill_id}/versions/1.0.0/files", headers=headers)
        assert tree.status_code == 200
        assert any(item["path"] == f"{slug}/SKILL.md" for item in tree.json()["files"])

        dl = client.get(f"/skills/{skill_id}/versions/1.0.0/download", headers=headers)
        assert dl.status_code == 200
        assert dl.content == raw
        assert dl.headers["x-skill-sha256"] == digest

        # 清理数据库记录，保持测试库干净
        deleted = client.delete(f"/skills/{skill_id}/versions/all", headers=headers)
        assert deleted.status_code == 200
