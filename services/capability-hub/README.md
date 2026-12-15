# Capability Hub 独立服务

面向 `agent-ctxrun` 的独立统一能力注册与分发服务（Python 包名 `capability_hub`，CLI `ctxrun-capability-hub`，兼保留 `ctxrun-skill-hub` 别名），统一承载 **Skill 技能市场**（编目、不可变版本治理、在线预览与群组分发，核心规则与交互设计迁移并适配自开源项目 `openJiuwen-ai/skillhub`）、**HTTP API Tool 注册中心**与**群组授权**。服务本身与 `services/agent-worker` 保持独立部署与数据隔离，通过 HTTP 契约支持 `apps/gateway` 的管理/UI 代理，以及 `services/agent-worker` 在显式启用配置时的 Skill 授权拉包/版本锁定与已注册 Tool 运行时规格拉取。

## 1. 基础设施复用、隔离边界与向后兼容

- **PostgreSQL 复用（表域策略不变）**：默认接入现有本地 PostgreSQL 实例的 `ctxrun` 数据库，所有表名继续严格使用 `skill_*` 与 `tool_*` 职能域前缀（`skill_assets`、`skill_asset_versions`、`skill_interactions`、`skill_fetch_records`、`skill_user_grants`、`skill_groups`、`skill_group_members`、`skill_group_join_requests`、`skill_group_grants`、`skill_schema_migrations`，以及 Schema v2 新增的 `tool_assets`、`tool_user_grants`、`tool_group_grants`），全表不启用 `ON DELETE CASCADE`。
- **MinIO 复用（桶复用策略不变）**：默认复用现有 `agent-worker` 存储桶，新上传对象通过配置前缀 `capability-hub/`（可用 `CAPABILITY_HUB_MINIO_PREFIX` 覆盖）与 `agent-worker` 运行产物彻底隔离，不改动 `agent-worker` 既有读写逻辑；历史已入库对象按数据库记录的完整 `object_key`（如 `skill-hub/...`）读取，不受前缀变更影响。
- **环境变量向后兼容**：服务配置与调用方优先读取 `CAPABILITY_HUB_*` 主名（如 `CAPABILITY_HUB_TOKEN`、`CAPABILITY_HUB_DATABASE_DSN`、`CAPABILITY_HUB_MINIO_*`、`CAPABILITY_HUB_HOST`、`CAPABILITY_HUB_PORT`），未设置时自动兼容回退旧 `SKILL_HUB_*` 变量。

## 2. 配置与启动

1. 复制环境模板并按本地实际情况填写凭据（切勿提交 `.env`）：

```sh
cd services/capability-hub
cp .env.example .env
```

2. 使用 `uv sync`（或已有 `.venv`）启动独立服务：

```sh
set -a && source .env && set +a
PYTHONPATH=src .venv/bin/python -m capability_hub.bootstrap.cli --config config/capability-hub.example.yaml
# 或安装为包后直接运行 CLI（兼保留 ctxrun-skill-hub 兼容入口）：
# .venv/bin/ctxrun-capability-hub --config config/capability-hub.example.yaml
```

服务默认监听 `http://127.0.0.1:8012`，接口契约见 [Skill Hub 契约](../../contracts/api/skill-hub.md) 与 [Tool Hub 契约](../../contracts/api/tool-hub.md)。

## 3. 测试与验收

```sh
cd services/capability-hub
.venv/bin/pytest -q
```

如需运行针对真实 PostgreSQL（`ctxrun` 库）与真实 MinIO（`agent-worker` 桶）的端到端集成测试：

```sh
RUN_CAPABILITY_HUB_LIVE_TESTS=1 \
CAPABILITY_HUB_TEST_POSTGRES_DSN='postgresql+psycopg://ctxrun:123456@127.0.0.1:5432/ctxrun' \
CAPABILITY_HUB_TEST_MINIO_ENDPOINT='127.0.0.1:9000' \
CAPABILITY_HUB_TEST_MINIO_BUCKET='agent-worker' \
CAPABILITY_HUB_TEST_MINIO_ACCESS_KEY='minioadmin' \
CAPABILITY_HUB_TEST_MINIO_SECRET_KEY='minioadmin' \
.venv/bin/pytest -q tests/test_pg_minio_live.py
```
