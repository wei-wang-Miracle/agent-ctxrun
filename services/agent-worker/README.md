# Agent Worker

Agent Worker 是 `agent-ctxrun` 的唯一运行时执行内核，提供统一 Agent 执行循环（纯文本对话、通用文件/脚本处理与 CSV 专项核验）、隔离沙箱、执行账本与断点恢复、运行中控制与导向完成介入（阶段快照、单向接力与工作区继承）、有界输出与上下文预算治理、v15 多产物分层交付（`primary` / `supporting`）与写操作人工确认（`pending_confirmation`），以及可选的 Skill Hub 版本锁定与已注册 HTTP Tool（API as Tool，带 SSRF/DNS 钉死与 `/v1/tools/{tool_id}/test-run` 在线试调）能力。首发模型适配为 OpenAI-compatible LangChain 客户端，可接 DeepSeek 公域 API 或兼容该协议的私有模型服务。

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

`X-User-ID` 是受信入口注入的身份标识，不是认证机制。生产反向代理必须先完成身份认证并覆盖该请求头；不要直接把此开发入口暴露到不受信网络。

## 设计与阶段

- [技术总设计](docs/design/architecture.md)
- [系统架构](docs/design/system-architecture.md)
- [代码结构与配置](docs/design/code-structure.md)
- [Agent Worker 职责契约](docs/superpowers/specs/2026-12-07-agent-worker-design.md)
- [交付路线图](docs/roadmap.md)
- [A 阶段分步清单](docs/superpowers/plans/2026-12-08-phase-a-steps.md)


## 控制指令与导向完成介入

- **运行中控制**：通过 `POST /v1/executions/{execution_id}/controls` 提交 `pause`、`resume`、`cancel`、`correct` 或 `supplement` 指令（带幂等 `request_id`），可通过 `GET /v1/executions/{execution_id}/controls/{request_id}` 查询回执。
- **导向完成介入与接力**：`POST /v1/executions` 支持传入有序 `context_execution_ids`（可关联运行中/暂停/已结束前序）与 `dependencies`（要求已结束前序）；Worker 通过双槽位触发器（`worker.max_concurrent_coordinations`）先执行前置协调，按意图单向接棒收口前序并安全继承阶段快照、工作区与输入附件。详细设计见 [导向完成介入设计规格](../../docs/superpowers/specs/2026-12-10-completion-oriented-intervention-design.md)。

## 文件任务、沙箱与多产物交付

- **沙箱可独立开启**：配置示例中的 `sandbox` 段可在不启用 MinIO `files` 的情况下独立提供隔离沙箱；当配置了 `files` 或 `capability_hub`（兼容旧 `skill_hub`）时也会启用隔离沙箱。
- **文件上传与产物治理**：启用示例的 `files` 段并通过环境变量提供 MinIO 访问凭据（部署方预先创建 Bucket）。`POST /v1/files` 流式接收任意格式文件，默认单文件上限 **64 MiB**（由 `files.max_input_bytes` 控制）；阶段产物默认上限 **16 MiB**，工作区快照归档默认上限 **64 MiB**。服务端上传后回读对象并核对摘要。
- **隔离后端**：
  - `docker` 为默认后端。预先执行 `docker pull python:3.12-slim`，每个执行独占一个无网络、只读根文件系统的非 root 容器。
  - `local` 使用 Linux bubblewrap 的用户、挂载、进程和网络命名空间。需要非 root 用户及允许创建用户命名空间的内核。macOS、缺少 bubblewrap 或权限不足时拒绝执行。容器中运行 Local 验收时，外层容器需要允许嵌套命名空间与 proc 挂载。
- **沙箱内置工具与分层交付**：输入挂载在只读 `/inputs/` 目录，任务工作目录为 `/work/`。内置工具包括 `ls`、`glob`、`grep`、`read`、`write`、`str_replace`、`bash` 与 `publish_artifacts`，均在隔离边界与有界输出/上下文预算治理下运行。模型通过 `publish_artifacts` 显式区分 `primary`（主交付产物）与 `supporting`（可选核验/辅助材料）；CSV 有序追加任务继续由服务侧独立解析原件并核验后锁版上传。

可直接提交 CSV 专项文件任务：

```sh
curl -X POST http://127.0.0.1:8000/v1/file-executions \
  -H 'X-User-ID: local-user' \
  -F 'request_id=csv-001' \
  -F 'rule=csv.append.ordered.keep_duplicates.v1' \
  -F 'files=@first.csv' -F 'files=@second.csv'
```

也可通过 `POST /v1/files` 的 `file` 字段逐个上传，将返回的有序 `file_id` 列表作为 `POST /v1/executions` 的 `input_file_ids`（同时支持通用文件分析/生成任务与 CSV 有序追加任务）。文件标识按用户隔离。

轮询 `GET /v1/executions/{execution_id}` 获取 `artifacts`（区分 `primary` / `supporting` 及 `final` / `stage`）和 `verification`。完成后通过 `GET /v1/executions/{execution_id}/artifacts/{artifact_id}/download` 下载已核验/已发布的字节，兼容 `/artifact` 简短入口。下载前会核对归属、摘要和大小。

## 可选扩展配置（Capability Hub 与外部工具）

- **`capability_hub`**（兼容旧 `skill_hub`）：取消 `config/worker.example.yaml` 中 `capability_hub` 段注释并配置 `CAPABILITY_HUB_TOKEN`（兼容旧 `SKILL_HUB_TOKEN`）后，Worker 可按调用方身份向独立 `services/capability-hub` 拉取并锁定不可变 Skill 版本及已注册 HTTP Tool 运行时规格，在暂停恢复或接管时重新核验权限与版本可用性。
- **`external_tools`**：显式配置 `external_tools.enabled: true` 后启用受控外部网络工具（`web_search`、`web_read`、`file_download`、`api_request`），仍受每次执行逐项授权与不可信边界约束。
- 所有配置项与环境变量说明详见 [worker.example.yaml](config/worker.example.yaml) 与 [.env.example](.env.example)。

## 验证

```sh
uv sync --locked
uv run pytest -q
RUN_SANDBOX_TESTS=1 uv run pytest -q
```

真实 PostgreSQL 测试通过 `AGENT_WORKER_TEST_POSTGRES_DSN` 指向独立临时数据库启用。真实 MinIO 测试需配置独立测试 Bucket 与测试凭据，详见 `tests/scenarios/test_minio_live.py`。
