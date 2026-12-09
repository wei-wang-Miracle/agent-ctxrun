# Agent Worker A 阶段

Agent Worker 提供执行创建、后台对话、CSV 文件处理、独立核验和固定版本产物下载。首发模型适配为 OpenAI-compatible LangChain 客户端，可接 DeepSeek 公域 API 或兼容该协议的私有模型服务。

## 本地启动

1. 复制配置：`cp config/worker.example.yaml worker.yaml`。
2. 设置 `AGENT_WORKER_DATABASE_DSN`（PostgreSQL SQLAlchemy DSN，例如 `postgresql+psycopg://...`）与 `DEEPSEEK_API_KEY` 环境变量。密钥只通过环境变量读取，不写入 YAML。
3. 安装并启动：`uv sync --locked`，然后 `uv run agent-worker --config worker.yaml`。
4. 提交纯文本任务：

```sh
curl -X POST http://127.0.0.1:8000/v1/executions \
  -H 'Content-Type: application/json' \
  -H 'X-User-ID: local-user' \
  -d '{"request_id":"req-001","goal":"用一句话介绍你自己"}'
```

使用响应中的 `execution_id` 轮询 `GET /v1/executions/{execution_id}`；完成后 `final_answer` 字段为模型答复。相同 `X-User-ID` 与 `request_id`、相同请求内容会返回原执行标识，不会再次调用模型；同号异容返回 HTTP 409。

## 私有化兼容部署

把 `model.provider` 改为 `openai_compatible`，设置服务端兼容 `/chat/completions` 的 `model.base_url`、模型名 `model.name` 和 `model.api_key_env`。DeepSeek 公域配置固定使用 `https://api.deepseek.com`，避免将其 API Key 意外发送到自定义服务。

`X-User-ID` 是受信入口注入的身份标识，不是认证机制。生产反向代理必须先完成身份认证并覆盖该请求头；不要直接把此 A1 开发入口暴露到不受信网络。

## 设计与阶段

- [技术总设计](docs/design/architecture.md)
- [系统架构](docs/design/system-architecture.md)
- [代码结构与配置](docs/design/code-structure.md)
- [A 阶段职责契约](docs/superpowers/specs/2026-12-07-agent-worker-design.md)
- [A 阶段分步清单](docs/superpowers/plans/2026-12-08-phase-a-steps.md)


## 文件任务与沙箱

在配置中启用示例的 `files` 段，并通过环境变量提供 MinIO 访问凭据。部署方预先创建 Bucket。服务端上传后回读对象并核对摘要，单个输入上限 256 KiB、每次最多 8 个文件，产物上限 2 MiB。

- `docker` 为默认后端。预先执行 `docker pull python:3.12-slim`，每个执行独占一个无网络、只读根文件系统的非 root 容器。
- `local` 使用 Linux bubblewrap 的用户、挂载、进程和网络命名空间。需要非 root 用户及允许创建用户命名空间的内核。macOS、缺少 bubblewrap 或权限不足时拒绝执行。容器中运行 Local 验收时，外层容器需要允许嵌套命名空间与 proc 挂载。
- 输入按顺序挂载为 `/inputs/0.csv` 等路径，成品路径为 `/work/result.csv`。三个内置工具都在隔离边界内部执行。服务端从原始输入先计算期望，再对候选字节独立解析，核验后上传固定对象。

可直接提交文件任务。

```sh
curl -X POST http://127.0.0.1:8000/v1/file-executions \
  -H 'X-User-ID: local-user' \
  -F 'request_id=csv-001' \
  -F 'rule=csv.append.ordered.keep_duplicates.v1' \
  -F 'files=@first.csv' -F 'files=@second.csv'
```

也可通过 `POST /v1/files` 的 `file` 字段逐个上传，将返回的有序 `file_id` 列表作为 `POST /v1/executions` 的 `input_file_ids`。目标需明确“按输入顺序追加 CSV，保留重复行和一个表头”。文件标识按用户隔离。

轮询 `GET /v1/executions/{execution_id}` 获取 `artifacts` 和 `verification`。完成后通过 `GET /v1/executions/{execution_id}/artifacts/result/download` 下载已核验的字节，也支持 `/artifact` 简短入口。下载前会核对摘要和大小。

## 验证

```sh
uv sync --locked
uv run pytest -q
RUN_SANDBOX_TESTS=1 uv run pytest -q
```

真实 PostgreSQL 测试通过 `AGENT_WORKER_TEST_POSTGRES_DSN` 指向独立临时数据库启用。真实 MinIO 测试需配置独立测试 Bucket 与测试凭据，详见 `tests/scenarios/test_minio_live.py`。
