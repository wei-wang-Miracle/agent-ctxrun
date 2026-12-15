# Gateway 与 Web 本地运行

Gateway 使用独立 Python 3.12 环境，支持 SQLite WAL 与独立 PostgreSQL 账本，负责开发态签名会话、会话与执行投影、导向完成介入的关联上下文自动装配、文件流式上传（默认单件上限 64 MiB）与阶段/最终产物下载代理，面向独立 Capability Hub 的 `/api/skills*`、`/api/groups*`、`/api/tools*` 反向代理，以及转发至 Worker 的 `POST /api/tools/{tool_id}/test-run` 在线试调入口。开发登录仅用于本机联调。

## 方式一：一键联调脚本（推荐）

在仓库根目录可直接一键启动全栈（自动检测 `real` / `mock` 模式）：

```sh
./scripts/dev.sh start          # 存在 worker.yaml 与 .env 时走 real，否则走 mock
./scripts/dev.sh start --mode mock
```

## 方式二：手动分别启动

```sh
cd apps/gateway
export GATEWAY_COOKIE_SECRET=$(openssl rand -hex 32)
uv run --locked ctxrun-gateway --config config/gateway.example.yaml
```

另开终端启动工作台：

```sh
cd apps/web
npm ci
npm run dev
```

## 配置说明

- 示例配置默认使用 `mock` 模式。将配置复制为 `config/gateway.yaml`，把 `worker.mode` 改成 `real`，再通过 `--config config/gateway.yaml` 启动即可连接真实 Worker；如需服务间鉴权，可配置 `worker.gateway_token_env`（如 `GATEWAY_WORKER_TOKEN`）。
- `GATEWAY_DATABASE_DSN` 可指定独立 PostgreSQL 数据库（未设置时默认使用本地 SQLite WAL）。
- 配置 `CAPABILITY_HUB_URL` 与 `CAPABILITY_HUB_TOKEN`（兼容回退旧 `SKILL_HUB_URL` 与 `SKILL_HUB_TOKEN`）后，Gateway 会自动开启 Web 端 Skill Hub / Tool Hub 与群组接口代理。
- 完整配置与环境变量见 [gateway.example.yaml](config/gateway.example.yaml) 与 [.env.example](.env.example)，API 定义位于仓库根目录 [`contracts/`](../../contracts/api/web-gateway.md)，前端视觉标准见 [`apps/web/DESIGN.md`](../web/DESIGN.md)。

## 测试与构建

在各自目录运行 `uv run --locked pytest -q` 和 `npm run build && npm test`。配置 `GATEWAY_TEST_POSTGRES_DSN` 后，Gateway 测试也会验证独立 PostgreSQL 上的并发事务。
