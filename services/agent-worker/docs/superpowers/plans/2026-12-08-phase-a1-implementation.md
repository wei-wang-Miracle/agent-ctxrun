# A1 统一入口与 DeepSeek 模型接入实施计划

> **For agentic workers:** 按此计划逐项实现；每个行为先写失败测试，再实现并运行相关测试。不得覆盖本地已有 A0 文件或提交生成缓存。

**目标：** 在 A1 实现可配置、可持久化的纯对话 HTTP 闭环，首发支持 DeepSeek 公域 API，并通过 OpenAI-compatible 配置支持兼容的私有部署。

**架构：** 继续遵循 `bootstrap → adapters → application → core`。`ModelPort` 保持供应商无关；LangChain OpenAI-compatible 适配器负责协议映射，provider 配置负责端点与模型差异，PostgreSQL 是本阶段业务账本；HTTP 请求先持久化受理，再由进程内触发器启动执行。

**技术栈：** Python 3.12、Pydantic、PyYAML、FastAPI、SQLAlchemy/psycopg PostgreSQL、LangChain OpenAI-compatible、LangGraph、pytest/httpx。

**依据：** `docs/superpowers/plans/2026-12-08-phase-a-steps.md` A1、`docs/design/code-structure.md`、`docs/design/system-architecture.md`、`docs/superpowers/specs/2026-12-07-agent-worker-design.md`。

## 全局约束

- `core/` 仅依赖 Python 标准库与纯值对象。
- 供应商 SDK、LangChain、LangGraph、数据库与 HTTP 类型不得穿过 `application.ports` 边界。
- YAML 使用安全加载，拒绝重复键、未知字段和不支持的版本。
- `*_env` 只存环境变量名；缺失密钥时报错不得回显密钥值。
- 模型适配首发用一个 OpenAI-compatible 实现；DeepSeek 公域使用官方端点，私有部署可自定义兼容端点；协议不兼容的厂商未来独立适配。
- 未配置或缺少必要资源时，服务须在开始受理前失败。
- 不实现 A2 沙箱、A3 对象存储、A4 独立文件验货，也不提前引入 B 阶段恢复与租约。

## 文件职责

- `bootstrap/config.py`、`config/worker.example.yaml`：严格配置解析和非敏感配置对象。
- `adapters/models/openai_compatible.py`：ModelPort 到 LangChain/OpenAI-compatible 消息、工具及响应的映射。
- `adapters/persistence/`：PostgreSQL schema、异步端口包装的线程池事务仓储与请求幂等。
- `application/control.py`、`application/execution.py`：受理/查询用例及最小纯文本执行闭环。
- `adapters/runtime/`、`adapters/graph/`：进程内触发器、LangGraph 调用。
- `adapters/inbound/`、`bootstrap/composition.py`：FastAPI 路由、应用装配与 CLI 启动。
- `tests/`：配置、模型映射、仓储契约、应用及 HTTP 场景测试。

## 分段任务

实施记录（2026-12-08）：配置/模型映射、SQLite 仓储契约、临时 PostgreSQL 仓储集成、应用执行、真实 TCP HTTP 场景及启动前缺失密钥检查均已按下方测试实现并运行。真实 DeepSeek 账号连通性和用户自行部署的 PostgreSQL 参数尚需部署侧凭据/环境做最终验收；模型协议自动化测试使用 OpenAI-compatible 本地模拟响应，不发起收费 API 调用。

### 1. 项目依赖和配置
- [x] 写测试覆盖有效 DeepSeek 配置、私有兼容 endpoint、自定义模型、重复键、未知字段、错误版本、缺失环境变量及密钥不回显。
- [x] 运行测试确认按预期失败。
- [x] 添加最小依赖组、严格 Pydantic 配置模型、YAML 安全解析器、DeepSeek 示例配置。
- [x] 运行配置测试及现有 `tests/core/`。

### 2. OpenAI-compatible 模型适配
- [x] 写契约测试覆盖 role/content、工具 schema、tool call、finish reason 与 usage 的结构化映射；实际 HTTP 请求使用 MockTransport 验证。
- [x] 运行测试确认失败。
- [x] 实现适配器工厂及 LangChain 接入；密钥仅注入客户端，不进入日志/模型消息。
- [x] 用本地 mock HTTP transport 验证实际 HTTP payload 和响应，不依赖公网或真实密钥。

### 3. PostgreSQL 持久化与控制用例
- [x] 写仓储测试覆盖创建、归属隔离、同号同内容重放、同号异内容冲突及状态查询。
- [x] 运行测试确认失败。
- [x] 实现最小执行记录和带版本号的 schema 初始化、事务仓储、`control` 用例。
- [x] 使用临时 PostgreSQL 验证 schema、同号重放和终态提交；并发竞态由数据库唯一约束与 IntegrityError 后查回执处理。

### 4. 执行循环与进程内触发器
- [x] 写应用测试覆盖已受理请求触发模型、结果持久化、无工具纯文本终态和异常失败。
- [x] 运行测试确认失败。
- [x] 实现进程内触发器、最小 LangGraph 过程及执行用例，维持模型异常与终态的明确映射。
- [x] 验证同一个 request 重放不会触发第二次模型调用。

### 5. HTTP 入口与完整验收
- [x] 写 HTTP 场景覆盖创建、查询状态/进度/文本答复、越权执行统一 404、重复创建幂等。
- [x] 运行测试确认失败。
- [x] 实现 API、composition、启动 CLI 和本地配置/启动文档。
- [x] 启动本地服务并通过真实 TCP HTTP 入口完成创建、轮询、取答复、幂等重放和冲突；PG 使用临时测试实例，模型使用协议 MockTransport。
- [ ] 使用部署侧真实 PostgreSQL 与 DeepSeek 凭据复核网络策略、模型权限和公域 API 连通性。
- [x] 运行完整测试、Python 编译检查、`uv lock --offline --python 3.12` 和 `git diff --check`；未配置独立格式/类型检查工具。
