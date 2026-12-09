# Gateway 与 Web 本地运行

Gateway 使用独立 Python 3.12 环境和 SQLite WAL 数据库。开发登录仅用于本机联调。

```sh
cd apps/gateway
export GATEWAY_COOKIE_SECRET=$(openssl rand -hex 32)
uv run --locked ctxrun-gateway --config config/gateway.example.yaml
```

另开终端启动工作台。

```sh
cd apps/web
npm ci
npm run dev
```

配置默认使用 `mock`。将配置复制为 `config/gateway.yaml`，把 `worker.mode` 改成 `real`，再通过 `--config config/gateway.yaml` 启动即可连接 Worker。`GATEWAY_DATABASE_DSN` 可指定独立 PostgreSQL 数据库。API 定义位于仓库根目录 `contracts/`。

在各自目录运行 `uv run --locked pytest -q` 和 `npm run build && npm test`。配置 `GATEWAY_TEST_POSTGRES_DSN` 后，Gateway 测试也会验证独立 PostgreSQL 上的并发事务。
