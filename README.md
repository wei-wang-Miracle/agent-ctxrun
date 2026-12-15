# agent-ctxrun

`agent-ctxrun` 是面向智能体执行的单仓库平台（**Harness = Runtime + Context**），将执行内核（Runtime）与上下文/接入层解耦建设。

## 当前已落地模块

| 目录 | 定位 | 当前状态与核心能力 |
| --- | --- | --- |
| [`services/agent-worker`](services/agent-worker/README.md) | Runtime 执行内核 | 统一 Agent 执行图、Docker / Linux bubblewrap 沙箱隔离、执行账本与断点恢复、运行控制（暂停/恢复/取消/纠偏/补充/写操作人工确认）、导向完成介入与单向接力、有界输出与上下文预算治理、v15 多产物分层交付与独立核验、可选 Capability Hub 接入（Skill 版本锁定与已注册 HTTP Tool「API as Tool」安全执行器） |
| [`services/capability-hub`](services/capability-hub/README.md) | 统一能力注册与分发服务（Capability Hub） | 独立承载 Skill 技能市场（编目/不可变版本/群组分发）与 HTTP API Tool 注册中心（`tool_*` 表域、鉴权 KV 脱敏与个人/群组授权）；复用 PostgreSQL（`skill_*`/`tool_*` 表域）与 MinIO（`agent-worker` 桶前缀隔离），环境变量主名 `CAPABILITY_HUB_*` 并兼容回退旧 `SKILL_HUB_*` |
| [`apps/gateway`](apps/gateway/README.md) | 统一接入网关 | 开发态签名 Cookie 会话、会话与执行投影（含写确认持久化）、按序消息补发与关联上下文自动装配、文件流式上传（默认 64 MiB）与产物授权下载、Capability Hub（Skill/Tool）反向代理（屏蔽 `/runtime-spec`）与 `/api/tools/{id}/test-run` 试调转发，支持 `mock` / `real` 双模式 |
| [`apps/web`](apps/web/DESIGN.md) | Web 工作台 | 对话与附件上传、会话级 Tool 勾选胶囊、写操作人工确认交互、执行状态与介入/控制、主产物突出展示与辅助材料/核验折叠预览、Skill Hub & Tool Hub 管理界面 |
| [`contracts/`](contracts/api/web-gateway.md) | 跨服务契约 | `web ↔ gateway`、`gateway ↔ worker`、`skill-hub` / `tool-hub`（由 `services/capability-hub` 承载）HTTP 契约与执行响应 Schema |
| [`scripts/dev.sh`](scripts/dev.sh) | 本地联调脚本 | 一键启动、重启、停止、状态探测与日志查看，自动识别 `real` / `mock` 模式并安全清理同类残留进程 |

> 规划中的其余周边能力服务（`services/memory-service`、`services/knowledge-service`）在进入真实实施前仍保持“不建空壳目录或占位服务”原则。

## 本地快速启动

推荐使用根目录脚本一键启动（默认端口：Web `5178`、Gateway `8100`、Worker `8101`、Capability Hub `8012`）：

```sh
# 自动检测模式：存在 services/agent-worker/worker.yaml 与 .env 时走 real，否则走 mock
./scripts/dev.sh start

# 显式指定 mock 模式（无需 Worker / PostgreSQL / MinIO / 模型密钥，仅启动 Gateway + Web）
./scripts/dev.sh start --mode mock

# 常用维护命令
./scripts/dev.sh status
./scripts/dev.sh logs gateway   # 可选: worker | capability-hub | gateway | web
./scripts/dev.sh stop
```

首次使用 `real` 模式前，先参考 [`services/agent-worker/README.md`](services/agent-worker/README.md) 复制并配置 `services/agent-worker/worker.yaml` 与 `.env`，脚本会自动检查并拉起本地 Docker PostgreSQL 与 MinIO 容器；各模块单独启动方式见对应子目录 README。

## 测试与构建

```sh
# Agent Worker
(cd services/agent-worker && uv run --locked pytest -q)

# Capability Hub
(cd services/capability-hub && .venv/bin/pytest -q)

# Gateway
(cd apps/gateway && uv run --locked pytest -q)

# Web 前端构建与单测
(cd apps/web && npm run build && npm test)
```

真实 PostgreSQL / MinIO / 沙箱集成测试默认跳过，按各子目录 README 中的环境变量开启。

## 核心文档导航

- [开发与协作规范（AGENT.md）](AGENT.md)：架构红线、注释规范、数据库命名与配置模板同步要求。
- [平台架构设计](docs/design/platform-architecture.md)：单仓库结构、服务职责边界与跨服务调用链。
- [导向完成介入设计规格](docs/superpowers/specs/2026-12-10-completion-oriented-intervention-design.md)：运行中介入、双槽位防死锁、阶段快照与单向接力设计。
- [Web 视觉与设计规范](apps/web/DESIGN.md)：前端配色、排版与控件尺度基准。
- 服务文档：[Agent Worker](services/agent-worker/README.md) · [Gateway 与 Web](apps/gateway/README.md) · [Capability Hub](services/capability-hub/README.md)
- 跨服务契约：[Web ↔ Gateway](contracts/api/web-gateway.md) · [Gateway ↔ Worker](contracts/api/gateway-worker-a-stage.md) · [Skill Hub](contracts/api/skill-hub.md) · [Tool Hub](contracts/api/tool-hub.md) · [Execution Schema](contracts/schemas/execution.schema.json)
