# Web 与 Gateway 集成层设计规格（A 阶段联调版）

设计基线：2026 年 12 月 8 日。本文依据 [平台架构设计](../../design/platform-architecture.md)、[Agent Worker 职责契约](../../../services/agent-worker/docs/superpowers/specs/2026-12-07-agent-worker-design.md) 与 [开发与注释规范](../../../AGENT.md) 制定，定义 `contracts/`、`apps/gateway/` 与 `apps/web/` 的模块边界、跨服务接口契约、数据归属、Claude Code 风格前端交互与联调验收标准。

---

## 一、目标与范围边界

### 1.1 建设目标

在不干扰、不修改 `services/agent-worker/` 内部实现的前提下，搭建独立可运行、可观测的平台薄接入层：

1. **`contracts/`**：沉淀 `gateway ↔ agent-worker` 与 `web ↔ gateway` 的显式 HTTP/Schema 传输契约，作为双方联调的共同基准，但不作内部 ORM 或领域模型共享库。
2. **`apps/gateway/`**：面向 Web 的统一后端入口，负责开发态用户认证与切换、会话（`session_id`）生命周期管理、维护 `session ↔ execution_id` 映射、向下代理请求与文件流、向 Web 汇总执行进度与服务侧核验证据。
3. **`apps/web/`**：参考 Anthropic Claude / Claude Code 设计风格的交互工作台，向用户提供简洁的对话与文件任务入口，并在右侧深色「内核检查台」中透明呈现 `execution_id`、步数预算、文件摘要与独立核验明细。

### 1.2 明确不做的事（防止范围蔓延）

- 不修改或提前写死 `services/agent-worker` 内部代码（由另一位协作者独立按 `A-kernel.md` 推进）；
- 不实现 `memory-service`、`knowledge-service`、`skill-hub` 及其对应目录；
- 不在本阶段实现 B 阶段运行中纠偏、暂停/取消或 `incomplete` 跨执行接力操作（保留字段与展示位兼容性，不虚构后端未实现行为）；
- 绝不在 `apps/gateway` 中直连 `agent-worker` 数据库或 MinIO 桶。

---

## 二、目录落位与依赖方向

```text
agent-ctxrun/
├── contracts/
│   ├── api/
│   │   ├── gateway-worker-a-stage.md    # Gateway ↔ Agent Worker A 阶段契约（A1 实测 + A3/A4 约定）
│   │   └── web-gateway.md               # Web ↔ Gateway 对外 HTTP API 契约
│   └── schemas/
│       └── execution.schema.json        # 跨服务核心字段与执行响应 JSON Schema
├── apps/
│   ├── gateway/
│   │   ├── pyproject.toml               # 独立 Python 3.12 + FastAPI 项目配置
│   │   ├── config/gateway.example.yaml  # 网关配置示例（端口、数据库、worker.mode 与 base_url）
│   │   ├── src/
│   │   │   ├── api/                     # FastAPI 路由、DTO、Cookie 鉴权与异常映射
│   │   │   ├── application/             # 会话、执行代理、文件代理用例
│   │   │   ├── ports/                   # WorkerClientPort、SessionRepositoryPort
│   │   │   ├── adapters/
│   │   │   │   ├── persistence/         # SQLite WAL / PostgreSQL 独立会话账本
│   │   │   │   ├── worker_http.py       # 真实 agent-worker HTTP 适配器
│   │   │   │   └── worker_mock.py       # A 阶段内置联调替身适配器
│   │   │   └── bootstrap/               # 配置加载、装配与 CLI 启动入口
│   │   └── tests/                       # 仓储隔离、契约、双模路由与端到端联调测试
└── apps/web/
    ├── package.json                     # React 19 + Vite + TypeScript + Tailwind CSS
    ├── vite.config.ts                   # 开发期 `/api` 代理至 Gateway
    ├── src/
    │   ├── api/                         # 只对接 `/api/*` 的强类型请求客户端
    │   ├── state/                       # 会话、轮询、用户态与检查台状态管理
    │   ├── components/                  # 顶栏、左侧会话栏、对话流、Composer、右侧深色内核检查台
    │   └── styles/                      # Claude 暖调令牌 + Claude Code 深色等宽主题
    └── tests/                           # 关键状态与交互组件单测
```

**全平台统一字段命名（不可违规）**：所有传输载荷与表结构统一使用 `execution_id`、`request_id`、`user_id`、`state`（`running` / `ended`）、`outcome`（`complete` / `failed`）、`object_key`、`sha256`。

---

## 三、`contracts/` 跨服务契约与 A1 → A4 兼容规则

### 3.1 `gateway ↔ agent-worker` 接口契约

Gateway 必须同时兼容“当前已落地的 A1 `agent-worker`”与“即将落地的 A3/A4 `agent-worker`”：

1. **创建执行（A1 已就绪）**：`POST /v1/executions`
   - 请求头：`X-User-ID: <可信用户标识>`（可选服务间鉴权头 `X-Gateway-Token` 预留配置注入）。
   - 请求体（无附件时严格只发送 A1 字段，避免触发 Worker 的 `extra="forbid"` 422）：
     ```json
     {
       "request_id": "req-001",
       "goal": "用户目标",
       "system_prompt": "可选系统提示词"
     }
     ```
   - 存在已上传附件时附带 `input_file_ids: string[]`。
   - 响应：`202 Accepted` 返回 `{ "execution_id": "...", "state": "running", "replayed": false }`；`request_id` 同号异容返回 `409 Conflict`。
2. **查询执行（A1 已就绪 + A3/A4 可选字段向后兼容）**：`GET /v1/executions/{execution_id}`
   - 请求头：`X-User-ID: <可信用户标识>`。
   - 响应：`200 OK`，基础字段为 `execution_id`、`state`、`outcome`、`progress: { used_model_steps, max_model_steps }`、`final_answer`、`failure_reason`；可选扩展字段 `artifacts: ArtifactItem[]`、`verification: VerificationReport | null`。
   - 若上游 A1 Worker 未返回 `artifacts` 或 `verification`，Gateway 统一归一化为空数组 `[]` 和 `null`。
   - 越权或不存在统一返回 `404 Not Found`。
3. **文件上传（A3 约定扩展）**：`POST /v1/files`
   - 请求头：`X-User-ID: <可信用户标识>`；请求体：`multipart/form-data`（字段 `file`）。
   - 响应：`201 Created` 或 `200 OK` 返回 `{ "file_id": "...", "object_key": "...", "filename": "...", "size_bytes": 123, "sha256": "..." }`。
4. **产物下载（A3 约定扩展）**：`GET /v1/executions/{execution_id}/artifacts/{artifact_id}/download`
   - 请求头：`X-User-ID: <可信用户标识>`；响应：`StreamingResponse` 字节流与 `Content-Disposition`、`Content-Type`。

### 3.2 能力降级处理

当 Gateway 运行在 `real` 模式而目标 `agent-worker` 尚处于 A1（调用 `/v1/files` 返回 `404` / `405` / `501`）时：

- Gateway 将其明确映射为 `501 Not Implemented`（错误码 `worker_capability_unavailable`）并告知 Web“当前连接的 Worker 尚处于 A1 阶段，暂不支持文件上传，请等待 A3 接入或切换 Mock 联调模式”；
- 纯文本对话链路保持完全可用，不受文件能力缺失影响。

---

## 四、`apps/gateway` 核心设计

### 4.1 认证与多用户隔离机制

- Gateway 对 Web 提供开发态登录与用户切换接口：
  - `GET /api/auth/me`：返回当前登录用户信息（未登录返回 `401` 或默认提示选择开发用户）。
  - `POST /api/auth/dev-login`：接收 `{"user_id": "alice"}`（允许 `alice`、`bob`、`accept-user` 或合法自定义用户标识），签发 `HttpOnly`、`SameSite=Lax` 的 HMAC 签名 Cookie（`ctxrun_session`）。
  - `POST /api/auth/logout`：清除 Session Cookie。
- **硬性隔离原则**：Web 请求不自行传 `X-User-ID`；Gateway 仅从验签后的服务端 Session 中读取 `user_id`，再写入发往 Worker 的 `X-User-ID` 请求头与 Gateway 自身数据库查询过滤条件中。

### 4.2 Gateway 独立数据库模型

Gateway 使用独立数据库（默认本地 SQLite WAL 文件 `gateway.db`，支持通过配置切换为独立 PostgreSQL DSN），严禁与 `agent-worker` 共用表或建立跨库外键，严禁使用 `ON DELETE CASCADE`。表名遵循 `AGENT.md` 4.1 规则，统一采用**职能归属前缀**（对话会话域 `chat_*` 与系统元数据域 `sys_*`，不使用项目名或模块名如 `ctxrun_*` / `gateway_*`）：

1. **`chat_sessions`**：`session_id` (PK), `user_id` (indexed), `title`, `created_at`, `updated_at`
2. **`chat_messages`**：`message_id` (PK), `session_id` (indexed), `user_id`, `role` (`user` / `assistant`), `content`, `execution_id` (nullable), `attachments_json`, `created_at`
3. **`chat_executions`**：`execution_id` (PK), `session_id` (indexed), `user_id`, `request_id`, `goal`, `state`, `outcome`, `used_model_steps`, `max_model_steps`, `final_answer`, `failure_reason`, `artifacts_json`, `verification_json`, `is_replayed`, `created_at`, `updated_at`
4. **`sys_schema_migrations`**：`version` (PK), `applied_at`

**权威源规则**：`agent-worker` 永远是 `state`、`outcome`、`progress`、`final_answer`、`artifacts` 与 `verification` 的唯一权威源。当 Gateway 收到 `GET /api/executions/{execution_id}` 时，若本地投影仍为 `running`，必须向 `WorkerClientPort` 实时查询同步；一旦同步到 `ended`，同时将 `final_answer` 或失败提示回填到 `chat_messages`（幂等去重，每个 `execution_id` 仅生成一条对应的助手结果消息）。

### 4.3 对 Web 暴露的接口清单（`/api/*`）

| 方法与路径 | 职责说明 |
| --- | --- |
| `GET /api/system/status` | 返回网关运行模式（`real` / `mock`）、Worker 连通状态与能力支持度（`files` / `verification`，不含密钥或内网凭据） |
| `GET /api/auth/me` / `POST /api/auth/dev-login` / `POST /api/auth/logout` | 开发态用户登录、切换与登出 |
| `GET /api/sessions` / `POST /api/sessions` | 列出当前用户的会话 / 创建新会话 |
| `GET /api/sessions/{session_id}` | 获取会话详情、消息流及关联执行摘要（按 `user_id` 校验，他人会话返回 `404`） |
| `POST /api/sessions/{session_id}/messages` | 提交用户消息并向 Worker 创建执行（支持显式传入 `request_id` 以在界面现场演示幂等重放与 `409` 冲突） |
| `GET /api/executions/{execution_id}` | 校验归属后同步并返回最新执行状态、预算进度、产物清单与核验证据 |
| `POST /api/files` | 接收浏览器 multipart 上传并代理至 `WorkerClientPort` |
| `GET /api/executions/{execution_id}/artifacts/{artifact_id}/download` | 校验当前用户拥有该执行后，从 Worker 流式代理产物下载 |

### 4.4 双模 `WorkerClientPort` 实现

1. **`HttpWorkerClient`（`worker.mode = real`）**：
   - 使用 `httpx.AsyncClient(trust_env=False)`（局域网/本机默认直连，避免宿主 SOCKS 代理干扰），携带 `X-User-ID` 调用真实 `agent-worker`；
   - 正确映射上游 `202`、`404`、`409`、`422` 与不可达错误（`502 worker_unreachable`）。
2. **`MockPhaseAWorkerClient`（`worker.mode = mock`）**：
   - 纯内存模拟真实 A 阶段状态机、预算消耗与 3 类核心验收场景：
     - **标准纯对话**：短暂 `running` 后进入 `ended / complete` 并生成文本答复；
     - **两张 CSV 合并交付**：先校验已上传的两份 CSV，首轮轮询保持 `running`（模拟沙箱中间临时文件状态，不提前宣告完成），次轮轮询进入 `ended / complete`，真实解析合并两份 CSV 生成产物（可点击流式下载）并产出绑定 `sha256` 的独立核验证据（总记录数、表头、格式全部 `PASS`）；
     - **歧义 / 反假核验演练**：当输入仅包含「合并它们」且无明确合并规则时，拦截并进入 `ended / failed`，附带明确的缺规则诊断与失败核验条目；当目标包含「模拟假核验」关键词时，展示“沙箱自检脚本返回 `exit 0` 但服务侧独立解析检出漏行”的拦截证据。

---

## 五、`apps/web` 界面与交互设计（Anthropic Claude / Claude Code 风格）

### 5.1 视觉规范与令牌

参考 Anthropic Claude 暖调编辑美学与 Claude Code 终端工程感：

- **浅色对话主面**：主背景 `#faf9f5`、左侧导航 `#f5f0e8`、卡片/用户消息 `#efe9de`、边框线 `#e6dfd8`、主文字 `#141413`、次文字 `#6c6a64`、珊瑚主交互色 `#cc785c`（悬停 `#a9583e`）。
- **深色内核检查台（右侧抽屉）**：深炭黑底 `#181715`、elevated 卡片 `#252320`、高对比米白字 `#faf9f5`、语义状态色（运行中 `#5db8a6`、通过 `#5db872`、警告 `#e8a55a`、失败/冲突 `#c64545`）。
- **字体**：标题使用暖调衬线体（`Georgia, "Source Serif 4", "Noto Serif SC", serif`），正文字体使用清晰无衬线，所有 `execution_id`、`request_id`、步数、字节大小、`sha256` 与核验细节使用 `JetBrains Mono, ui-monospace, monospace` 与等宽数字。

### 5.2 页面结构与核心交互

1. **顶部细栏（52px）**
   - 左侧：Anthropic 风格几何星标 + `agent-ctxrun` 标题 + 当前会话名；
   - 右侧：
     - **Worker 状态胶囊**：实时显示 `Real Worker` 或 `Mock A-Stage`、连接灯与能力标签（`Chat` / `Files` / `Verification`）；
     - **开发态用户切换器**：下拉切换 `alice` / `bob` / `accept-user`（切换后立即刷新左侧会话列表并拦截跨用户访问，便于演示 404 隔离）；
     - **Kernel Inspector 开关**：一键展开/收起右侧深色检查台。
2. **左侧会话导航（260px）**
   - 珊瑚色 `+ 新建任务` 按钮；
   - 当前用户的历史会话列表（显示标题、最近执行终态徽点）。
3. **中央对话流（max-width 760px 居中）**
   - **空态引导**：衬线欢迎标题 + 3 个快捷填入卡片（纯文本问答、CSV 按行追加合并、歧义「合并它们」拦截测试）；
   - **消息气泡与内嵌执行条**：
     - 用户消息：暖卡面 `#efe9de`，展示已附加文件名称与大小；
     - Worker 回复：无框排版正文（支持等宽代码块），底部附带一行 **Claude Code 风格执行条**（点击可定位右侧检查台到该执行），并直接提供交付产物的流式下载按钮；
   - **底部 Composer**：
     - 支持点击选择或拖拽上传附件（若当前 Worker 尚处于 A1 不支持文件上传，附件按钮清晰提示当前模式限制，切到 Mock 或 A3 Worker 后立即可用）；
     - 可折叠的 **联调参数抽屉**：允许填入可选 `system_prompt` 与自定义 `request_id`（并提供「复用上一条 request_id」快捷按钮，方便一秒复现幂等重放与改目标 `409` 冲突）；
     - 发送后自动轮询 `GET /api/executions/{execution_id}`（500ms–1000ms）直到 `ended`。
4. **右侧深色「内核检查台」（380px，可折叠）**
   - **Lifecycle 卡片**：展示 `execution_id`、`request_id`、`replayed` 标识、`state` 与 `outcome` 状态徽章；
   - **Budget 卡片**：等宽进度条与 `used_model_steps / max_model_steps` 数值；
   - **Artifacts 卡片**：分别列出只读输入原件与正式交付产物（`filename`、`size_bytes`、`sha256` 前缀、下载链接）；
   - **Verification Gate 卡片**：逐条展示服务端独立核验项（`PASS`/`FAIL`、预期条件 vs 实测详情、版本绑定说明）。

---

## 六、测试与集成验收标准

### 6.1 自动化测试

- **`apps/gateway`（`pytest`）**：
  1. 会话隔离测试：`bob` 尝试访问 `alice` 的会话、执行状态或产物下载均返回 `404`；
  2. 幂等与冲突测试：相同 `request_id` 重放返回 `replayed=true` 且不重复落库多条执行；同号改内容透传 `409`；
  3. A1 真实契约兼容测试：无附件请求发往真实 `agent-worker` 时只含 `{request_id, goal, system_prompt}`；`artifacts`/`verification` 缺省时正确归一化；
  4. Mock 模式端到端测试：双 CSV 上传 → `running` 中间态 → `ended / complete` → 产物下载内容与 `sha256` 校验一致；歧义输入拦截测试。
- **`apps/web`**：
  1. `tsc --noEmit` 类型检查零错误、`vite build` 生产构建成功；
  2. 核心状态流单测（基于 `vitest` 或纯逻辑单测）：验证轮询收敛、用户切换重置视图与调试参数 `request_id` 行为。

### 6.2 真实三方联调验收

同时启动：
1. `services/agent-worker`（A1 真实 DeepSeek + Docker PostgreSQL）
2. `apps/gateway`（`worker.mode=real` 指向 `agent-worker`）
3. `apps/web`

在浏览器（并通过 Chrome DevTools 核验控制台与网络请求）完成：
- 通过 Web 创建会话、提交纯文本问题、实时看到状态从 `running` 变为 `ended / complete` 并呈现模型真实答复；
- 复用同一 `request_id` 重发验证幂等徽标，同号改问题验证 `409` 报错提示；
- 在顶栏切换为另一个用户 `bob`，确认看不到 `alice` 的会话记录；
- 切换 Gateway 到 `mock` 模式，完整走通双 CSV 上传合并、下载成品及右侧深色内核检查台展示。
