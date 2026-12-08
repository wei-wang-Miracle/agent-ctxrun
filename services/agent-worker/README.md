# Agent Worker A1

Agent Worker A1 提供执行创建、后台纯文本对话、状态/进度查询和答复读取。首发模型适配为 OpenAI-compatible LangChain 客户端，可接 DeepSeek 公域 API 或兼容该协议的私有模型服务。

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
