# Skill Hub 独立服务

面向 `agent-ctxrun` 的独立 Skill 编目、不可变版本治理、在线预览与群组分发服务（核心规则与交互设计迁移并适配自开源项目 `openJiuwen-ai/skillhub`）。服务本身与 `services/agent-worker` 保持独立部署与数据隔离，通过 HTTP 契约支持 `apps/gateway` 的管理/UI 代理，以及 `services/agent-worker` 在显式启用 `skill_hub` 配置时的授权拉包与版本锁定。

## 1. 基础设施复用与隔离边界

- **PostgreSQL 复用**：默认接入现有本地 PostgreSQL 实例的 `ctxrun` 数据库，所有表名严格使用 `skill_*` 与 `tool_*` 职能域前缀（`skill_assets`、`skill_asset_versions`、`skill_interactions`、`skill_fetch_records`、`skill_user_grants`、`skill_groups`、`skill_group_members`、`skill_group_join_requests`、`skill_group_grants`、`skill_schema_migrations`，以及 Schema v2 新增的 `tool_assets`、`tool_user_grants`、`tool_group_grants`），全表不启用 `ON DELETE CASCADE`。
- **MinIO 复用**：默认复用现有 `agent-worker` 存储桶，通过配置前缀 `skill-hub/` 与 `agent-worker` 运行产物彻底隔离，不改动 `agent-worker` 既有读写逻辑。

## 2. 配置与启动

1. 复制环境模板并按本地实际情况填写凭据（切勿提交 `.env`）：

```sh
cd services/skill-hub
cp .env.example .env
```

2. 使用 `uv sync`（或已有 `.venv`）启动独立服务：

```sh
set -a && source .env && set +a
PYTHONPATH=src .venv/bin/python -m skill_hub.bootstrap.cli --config config/skill-hub.example.yaml
```

服务默认监听 `http://127.0.0.1:8012`，接口契约见 [Skill Hub 契约](../../contracts/api/skill-hub.md) 与 [Tool Hub 契约](../../contracts/api/tool-hub.md)。

## 3. 测试与验收

```sh
cd services/skill-hub
.venv/bin/pytest -q
```

如需运行针对真实 PostgreSQL（`ctxrun` 库）与真实 MinIO（`agent-worker` 桶）的端到端集成测试：

```sh
RUN_SKILL_HUB_LIVE_TESTS=1 \
SKILL_HUB_TEST_POSTGRES_DSN='postgresql+psycopg://ctxrun:123456@127.0.0.1:5432/ctxrun' \
SKILL_HUB_TEST_MINIO_ENDPOINT='127.0.0.1:9000' \
SKILL_HUB_TEST_MINIO_BUCKET='agent-worker' \
SKILL_HUB_TEST_MINIO_ACCESS_KEY='minioadmin' \
SKILL_HUB_TEST_MINIO_SECRET_KEY='minioadmin' \
.venv/bin/pytest -q tests/test_pg_minio_live.py
```
