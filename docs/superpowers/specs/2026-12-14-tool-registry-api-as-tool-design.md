# Tool 注册中心（API as Tool）设计规格说明（Spec）

设计基线：2026 年 12 月 14 日。本文基于 [平台架构设计](../../design/platform-architecture.md)、[C2 能力扩展设计](../../../services/agent-worker/docs/design/C2-capabilities.md)、[Skill Hub 契约](../../../contracts/api/skill-hub.md)、[Web 视觉与设计规范](../../../apps/web/DESIGN.md) 及 [开发与协作规范（AGENT.md）](../../../AGENT.md) 制定，覆盖 `services/skill-hub/`、`services/agent-worker/`、`apps/gateway/`、`apps/web/` 与 `contracts/` 的端到端全栈设计。

---

## 一、设计意图与核心架构决策（Intent & Why）

在尚未构建完整“Agent 编排平台（系统提示词 + 技能 + 工具预设绑定）”之前，团队需要一个轻量、可控、可平滑演进的 **Tool 注册中心**，优先解决**把现有 HTTP REST API 声明式注册为 Agent 可调用 Tool** 的问题。

本次设计确立以下核心架构基石：

1. **采用 `API as Tool` 作为内部原生主模型（而非 `API as MCP`）**：注册中心维护声明式 HTTP API 元数据，由 `agent-worker` 直接通过 `httpx` 受控执行器发起调用，避免为内部业务接口额外托管 MCP Server 进程与长连接状态；未来需要接入第三方现成 MCP 生态时，仅在 `agent-worker` 新增 `McpToolAdapter` 挂入同一套 `ToolDefinition` 与权限门禁即可。
2. **复用现有 `services/skill-hub` 进程（零新增进程/端口）**：在 `:8012` 的 `services/skill-hub` 服务内新增 `tool_*` 职能域表与 `/tools*` 路由，直接复用已有的用户认证头（`Authorization: Bearer <SKILL_HUB_TOKEN>` + `X-User-Id`）、群组协作体系（`skill_groups`、`skill_group_members`）和 Gateway 反向代理链路。
3. **非 LangGraph 中间件方案（坚持洋葱架构）**：工具动态构建（`build tool`）通过 `ToolRegistryPort` 在适配层转为纯领域对象 `ToolDefinition` 喂给模型；授权复核、写操作确认和 SSRF 门禁留在 `core/` + `application/` 执行链路中，不引入 LangChain/LangGraph 中间件黑盒。
4. **二分类生命周期（无历史版本表）**：远端 HTTP API 本身实时演进，Tool 状态采用二分类（`active` / `disabled`），不维护多版本历史表；Worker 在执行装配与每次派发/恢复前实时校验 `active` 状态与有效授权。
5. **平滑演进到未来 Agent 实体**：本规格完成后，未来在 `apps/gateway` 只需增加一张极薄的 Agent Profile 预设表（`system_prompt + skill_ids + tool_ids + budget`），发消息时展开传给 `agent-worker` 即可，无需改动 Runtime 内核。

---

## 二、目标、非目标与反目标

### 2.1 建设目标（Goals）
1. **声明式 HTTP API 注册**：支持按单条表单/JSON 注册 HTTP API（`method`、`url_template`、参数 JSON Schema 与位置映射 `path`/`query`/`header`/`body`、超时、读写属性、是否需人工确认与灵活鉴权 KV），结构对齐 OpenAPI 子集以便二期无缝加入批量导入。
2. **两层授权模型**：目录层复用 `skill-hub` 的 `public`/`protected`/`private` 与个人/群组授权；执行层由调用方在创建执行或控制指令中显式传入 `authorized_tools`（使用 `tool:<tool_id>` 命名空间），运行中支持 `grant_tools` / `revoke_tools`，派发前二次复核。
3. **写操作人工确认门禁**：显式区分 `side_effect: read | write` 与 `require_confirmation: bool`；只读默认直接执行，写接口默认派发前进入 `paused` 展示工具名与脱敏参数，经用户确认后放行执行（允许安全幂等写接口显式关闭确认）。
4. **统一 SSRF 与网络出口防护**：默认禁止云元数据/链路本地地址（`169.254.0.0/16`、`fe80::/10`）、禁重定向跟随、路径与查询参数强制编码防止 Host 篡改，并通过 `worker.yaml` 显式白名单按需放行内网或本机联调地址。
5. **在线试调（Test-Run）与全栈 Web 闭环**：前端严格按 `apps/web/DESIGN.md` 提供 Tool Hub 管理页、在线试调（走 Gateway → Worker 统一 SSRF 执行链路）、对话页 Tool 显式勾选及写操作 `paused` 确认交互。

### 2.2 非目标（Non-Goals）
- 不在本期实现 OpenAPI / Swagger 文档批量解析导入（留作二期无痛扩展）；
- 不在本期实现 MCP Server 注册与 `McpToolAdapter`；
- 不在本期实现自定义 Python/JS 函数脚本型 Tool 或独立 Agent 实体配置表；
- 不在本期引入 KMS 或加密密钥轮换基础设施（凭据表按受限例外设计，保留无痛升级为加密列的结构）。

### 2.3 反目标（Anti-Goals：即使功能跑通也视为设计失败）
- 在 Tool 列表/详情响应、模型提示词、模型工具返回、LangGraph checkpoint、Worker 执行账本/日志、沙箱环境变量或下游 `dependencies` 中出现任何 `auth_headers` / `auth_query` 明文凭据值；
- 仅凭模型上下文菜单出现过该工具就跳过派发前最新授权与 `active` 状态复核；
- 将 `POST` 粗暴等同于写操作，或让 `require_confirmation = true` 的写操作在未经用户显式批准的情况下发出真实 HTTP 请求；
- 模型通过参数值（如 `../../admin`、`@evil.com`）篡改已注册 URL 的协议或 Host，或利用 HTTP 302 重定向绕过 SSRF 白名单访问 `169.254.169.254` 等内网/元数据地址；
- `apps/web` 新增页面引入 `box-shadow`、额外彩色品牌按钮或给列表子项套独立边框小盒。

---

## 三、全局架构约束与规范例外登记

1. **洋葱依赖红线**：`services/agent-worker/src/core/` 保持纯 Python 3.12 标准库，零外部 I/O、零 `httpx`/SQLAlchemy/LangGraph 导入。
2. **数据库命名与禁级联红线（`AGENT.md` 第 4 节）**：
   - `services/skill-hub` 新增表统一使用 `tool_*` 职能前缀（`tool_assets`、`tool_user_grants`、`tool_group_grants`），版本号升至 `SKILL_SCHEMA_VERSION = 2`；
   - `services/agent-worker` 增量迁移版本升至 `v15`；
   - **全表严禁 `ON DELETE CASCADE`**，所有关联删除在短事务内显式按从属顺序执行；SQL 与 Schema 同时兼容 PostgreSQL 与 SQLite。
3. **凭据明文落库的受限例外登记（`AGENT.md` 第 2.4 节对齐说明）**：
   - 因业务 API 的鉴权前缀（如 `Bearer`、`Token`、`ApiKey`）和键值对位置（多 Header、Query `access_code` 等）高度多变，本规格允许首期在 `services/skill-hub` 的 `tool_assets` 表中以 JSON 明文保存 `auth_headers_json` 与 `auth_query_json`，并在 `AGENT.md` 登记此受限例外（后续可在存储层原位替换为加密列而不改 API 契约）。
   - **四条绝不放宽的下游红线**：
     1. 面向用户/前端的 `GET /tools`、`GET /tools/{tool_id}` 接口**只返回键名与脱敏掩码**（例如 `{"Authorization": "****", "X-App-Id": "****"}`），永不回传明文值；
     2. 仅新增的内部受控端点 `GET /tools/{tool_id}/runtime-spec`（需 `Authorization: Bearer <SKILL_HUB_TOKEN>` + 合法 `X-User-Id` + 权限与 `active` 校验通过）向 `agent-worker` 返回完整鉴权 KV；
     3. `agent-worker` 仅在内存短生命周期内组装 `httpx` 请求头与查询串，**严禁写入** `exec_executions`、`exec_tool_actions`、`pending_confirmation_json`、LangGraph checkpoint、沙箱环境变量、日志输出或返回给模型的文本；
     4. 对外返回或展示给用户确认的参数摘要仅包含模型传入的业务参数，不含任何静态 `auth_headers` / `auth_query`。
4. **配置模板强制同步（`AGENT.md` 第 6 节）**：`services/agent-worker/config/worker.example.yaml`、`services/agent-worker/.env.example` 与 `apps/gateway/config/gateway.example.yaml` 同步补充所有新增配置键与简体中文注释。

---

## 四、数据模型与迁移设计

### 4.1 `services/skill-hub` 数据模型（`SKILL_SCHEMA_VERSION = 2`）

复用现有 `skill_groups` 与 `skill_group_members` 群组表，新增三张 `tool_*` 表：

1. **`tool_assets`（API Tool 主表）**：
   - `tool_id` (`String(64)`, PK，格式 `tool_<uuid4_hex[:16]>`)
   - `owner_user_id` (`String(64)`, not null, indexed)：归属作者
   - `name` (`String(64)`, not null)：规范化工具标识 slug（`^[a-z][a-z0-9_-]{1,63}$`，与 `owner_user_id` 联合唯一，且禁止与内置工具名 `ls`/`glob`/`grep`/`read`/`write`/`str_replace`/`bash`/`publish_artifacts`/`web_search`/`web_read`/`file_download`/`api_request` 重名）
   - `display_name` (`String(128)`, not null)：展示标题
   - `description` (`Text`, not null)：供模型阅读的工具用途与使用说明（上限 2048 字符）
   - `visibility` (`String(16)`, not null, default `"private"`)：`public` / `protected` / `private`
   - `status` (`String(16)`, not null, default `"active"`)：`active` / `disabled`（二分类状态）
   - `http_method` (`String(10)`, not null)：`GET` / `POST` / `PUT` / `PATCH` / `DELETE`
   - `url_template` (`String(1024)`, not null)：完整 `http://` 或 `https://` URL 模板，支持 `{param}` 路径占位符（占位符不得出现在 scheme 或 host 段）
   - `parameters_schema_json` (`JSON`, not null)：OpenAPI 子集兼容的 JSON Schema（`type: "object"`, `properties`, `required`, `additionalProperties: false`）
   - `param_bindings_json` (`JSON`, not null)：每个参数名到 HTTP 位置的映射 `{"<param>": "path" | "query" | "header" | "body"}`（`GET`/`DELETE` 默认不接受 `body`）
   - `static_headers_json` (`JSON`, not null, default `{}`)：非敏感固定请求头（如 `Content-Type`、`Accept`）
   - `auth_headers_json` (`JSON`, not null, default `{}`)：鉴权请求头键值对（首期受限明文，列表/详情接口强制脱敏）
   - `auth_query_json` (`JSON`, not null, default `{}`)：鉴权查询参数键值对（首期受限明文，列表/详情接口强制脱敏）
   - `side_effect` (`String(16)`, not null, default `"read"`)：`read` / `write`
   - `require_confirmation` (`Boolean`, not null, default `False`)：执行前是否必须暂停等待人工确认（创建时若 `side_effect == "write"` 且未显式指定，后端默认置为 `True`）
   - `idempotent` (`Boolean`, not null, default `False`)：是否具备远端幂等保证（用于超时 `REMOTE_UNKNOWN` 判定）
   - `timeout_seconds` (`Float`, not null, default `15.0`)：单次请求超时上限（`1.0 ~ 60.0`）
   - `max_response_bytes` (`Integer`, not null, default `1048576`)：单次流式读取上限（最大 `2 MiB`）
   - `created_at` (`String(64)`, not null) / `updated_at` (`String(64)`, not null)
   - 约束与索引：`UniqueConstraint("owner_user_id", "name", name="uk_tool_assets_owner_name")`，`Index("idx_tool_assets_owner", "owner_user_id")`，`Index("idx_tool_assets_visibility_status", "visibility", "status")`。

2. **`tool_user_grants`（受保护 Tool 个人直授表）**：
   - `tool_id` (`String(64)`, `ForeignKey("tool_assets.tool_id")`, PK)
   - `grantee_user_id` (`String(64)`, PK)
   - `granted_by_user_id` (`String(64)`, not null)
   - `created_at` (`String(64)`, not null)

3. **`tool_group_grants`（受保护 Tool 群组授权表）**：
   - `tool_id` (`String(64)`, `ForeignKey("tool_assets.tool_id")`, PK)
   - `group_id` (`String(64)`, `ForeignKey("skill_groups.group_id")`, PK)
   - `status` (`String(16)`, not null)：`approved` / `pending` / `rejected`（对齐 `skill_group_grants` 语义：群主自授直接 `approved`，非群主提交 `pending` 待审批）
   - `requested_by_user_id` (`String(64)`, not null)
   - `decided_by_user_id` (`String(64)`, nullable)
   - `created_at` (`String(64)`, not null) / `updated_at` (`String(64)`, not null)
   - `Index("idx_tool_group_grants_group_status", "group_id", "status")`

### 4.2 `services/agent-worker` 数据模型（增量迁移 `v15`）

1. **`exec_executions` 新增列**：
   - `pending_confirmation_json` (`JSON`, nullable)：当执行因写操作确认进入 `paused` 时保存待确认动作快照：
     ```json
     {
       "operation_id": "op_<uuid4_hex[:16]>",
       "tool_token": "tool:<tool_id>",
       "tool_name": "create_jira_issue",
       "display_name": "创建 Jira 工单",
       "http_method": "POST",
       "target_url_preview": "https://jira.example.com/rest/api/2/issue",
       "side_effect": "write",
       "arguments": {"summary": "修复超时", "project": "SZXTPT"},
       "tool_call_id": "call_xxx",
       "requested_at": "2026-12-14T08:00:00+00:00"
     }
     ```
     *硬约束*：`target_url_preview` 严禁包含 `auth_query` 参数；该字段严禁存放任何 `auth_headers` / `auth_query`；用户确认（`approve`）或拒绝（`reject`）后清空，且审批结果经短事务原子核对 `operation_id` 防止重放。
   - `approved_operation_ids_json` (`JSON`, nullable)：本执行已获用户一次性批准的 `operation_id` 列表（仅允许消费一次，执行发出 HTTP 请求前校验并标记已消费，防重复触发写操作）。

---

## 五、核心运行时设计

### 5.1 统一工具授权命名空间（向后兼容既有 `authorized_tools`）

- 既有内置外部能力继续保留原标识符：`web_search`、`web_read`、`file_download`、`api_request`。
- 注册中心 HTTP Tool 统一使用 **`tool:<tool_id>`** 标识传入 `POST /v1/executions` 的 `authorized_tools` 及 `POST /v1/executions/{id}/controls` 的 `grant_tools` / `revoke_tools`。
- 暴露给模型的函数名采用规范化注册名 `name`（若同一执行中不同作者的已选工具 `name` 冲突，则在装配期确定性后缀化为 `<name>__<tool_id[-6:]>` 并保持 `model_tool_name ↔ tool_id` 映射）。
- **核心门禁扩展（`services/agent-worker/src/core/capabilities.py`）**：
  - 保留原有 `ExternalToolPermission` 枚举检查；
  - 新增纯规则函数 `check_registered_tool_authorization(tool_id: str, active_authorized_tools: frozenset[str], is_tool_active: bool, has_registry_access: bool) -> RegisteredToolDecision`，明确区分 `allowed`、`not_authorized_in_execution`、`tool_disabled`、`registry_access_revoked`。

### 5.2 端口抽象与装配（`ToolRegistryPort`）

- 在 `services/agent-worker/src/application/ports/tool_registry.py` 新增 `ToolRegistryPort` 与值对象 `RegisteredToolSpec`：
  - `load_runtime_tool(user_id: str, tool_id: str) -> RegisteredToolSpec`：向 `skill-hub` 的 `GET /tools/{tool_id}/runtime-spec` 请求最新定义与权属状态（404/403/410 分别映射为确定性不可用错误）；
  - `list_runtime_tools(user_id: str, tool_ids: Sequence[str]) -> dict[str, RegisteredToolSpec]`：执行启动/恢复前批量加载本次 `authorized_tools` 中的 `tool:<tool_id>`。
- 在 `services/agent-worker/src/adapters/skills/skill_hub_client.py`（或同目录 `tool_registry_client.py`）复用 `SkillHubConfig`（`base_url`、`token`、`timeout_seconds`）实现 `HttpToolRegistryClient`，无需在 `worker.yaml` 重复配置第二套 Hub 地址与令牌。

### 5.3 URL 模板渲染、参数编码与 SSRF 白名单（`core/http_tool_safety.py` + `adapters/tools/http_tool_executor.py`）

1. **纯规则校验与模板渲染（`core/http_tool_safety.py`，零 I/O）**：
   - 解析 `url_template` 时强制校验：`scheme in ("http", "https")`，`hostname` 非空，且 `scheme` / `netloc` 中**严禁包含 `{...}` 占位符**；
   - `path` 绑定参数逐项经 `urllib.parse.quote(str(val), safe="")` 编码，显式拒绝渲染后出现 `..` 路径穿越或变更 `scheme`/`netloc`；
   - `query` 绑定参数通过 `httpx` 参数列表传递，禁止拼接原始字符串；`header` 绑定参数拒绝含 `\r`/`\n` 的值，且**严禁模型参数覆盖 `auth_headers` 中已声明的敏感键名**；
   - 校验 `url_template` 与 `param_bindings_json`、`parameters_schema_json` 完整一致（所有 `{path_param}` 必须声明在 `param_bindings` 为 `path` 且存在于 `properties`）。
2. **网络层 SSRF 防护（`adapters/tools/http_tool_executor.py`）**：
   - 在 `ExternalToolsConfig` 新增可配置策略：
     - `allowed_hosts: list[str] = []`（支持精确域名/IP 与通配后缀如 `*.corp.internal`）
     - `allow_private_networks: bool = False`（默认禁止 RFC1918 私网、回环 `127.0.0.0/8`/`::1` 及私有网段；即便设为 `true`，或某主机命中 `allowed_hosts` 放行内网时，仍**永久硬禁止云元数据与链路本地地址** `169.254.0.0/16`、`fe80::/10`、`0.0.0.0/8`）；
   - 发起 HTTP 请求前先在应用侧执行异步 DNS 解析（`asyncio.get_running_loop().getaddrinfo`），对**全部解析结果 IP** 逐一校验后再建连（防 DNS 重绑定绕过），并保持 `follow_redirects=False`；
   - 流式读取响应体，严格受 `min(tool.max_response_bytes, 2 MiB)` 限制；结果文本经 `wrap_untrusted_external_text` 包裹，超过 `12_000` 字符自动沿用现有 `format_tool_output_with_external_ref` 外置与头尾预览。

### 5.4 写操作 `paused` 人工确认状态机

```mermaid
sequenceDiagram
    participant M as LLM
    participant G as UnifiedGraph / Runner
    participant DB as Worker Ledger (v15)
    participant GW as Gateway & Web UI
    participant API as Target HTTP API

    M->>G: 提议调用已授权写工具 create_ticket(args)
    G->>DB: 派发前复核 active + authorized_tools + registry 权限
    alt require_confirmation == true 且未获批
        G->>DB: 短事务写 pending_confirmation_json(operation_id, 脱敏参数)，置 state=paused
        GW->>DB: 轮询获取 state=paused + pending_confirmation
        GW-->>GW: Web 弹出/展示确认卡片（工具名 + 目标地址 + 参数 + 批准/拒绝）
        alt 用户点击批准
            GW->>DB: POST /controls {action:"resume", confirm_operation_id, confirm_decision:"approve"}
            G->>DB: 核对 operation_id 匹配并一次性消费批准标记，清 pending_confirmation
            G->>API: 在沙箱外注入 auth_headers/auth_query 发起真实 HTTP 请求
            API-->>G: 返回响应（包装不可信边界）
            G->>M: 将结果送回模型继续推理
        else 用户点击拒绝
            GW->>DB: POST /controls {action:"resume", confirm_operation_id, confirm_decision:"reject", text?:原因}
            G->>DB: 清 pending_confirmation，不发 HTTP 请求
            G->>M: 注入明确的工具拒绝回执，由模型调整方案或结束
        end
    end
```

- **幂等与防并发双发**：批准通过 `POST /v1/executions/{id}/controls` 提交（带 `request_id` 幂等去重）；`confirm_operation_id` 必须严格等于当前 `pending_confirmation.operation_id`，不匹配返回 `HTTP 409`。
- **超时无回执保护**：对于 `side_effect == "write"` 且非幂等（`idempotent == False`）的请求，网络超时不自动重试，直接返回 `ExternalErrorKind.REMOTE_UNKNOWN`，禁止模型或内核盲目重发第二遍。

### 5.5 在线试调（Test-Run）统一执行链路

为确保“在线试调”与“Agent 实际调用”遵守完全一致的 SSRF 白名单、参数编码与响应脱敏策略，Test-Run 链路定为：
1. Web 调用 `POST /api/tools/{tool_id}/test-run`（入参 `arguments: dict[str, Any]`）；
2. Gateway 校验 Cookie 身份后转发给 `agent-worker` 的 `POST /v1/tools/{tool_id}/test-run`（携带 `X-User-ID` 与可选 `X-Gateway-Token`）；
3. Worker 调用 `ToolRegistryPort.load_runtime_tool(user_id, tool_id)` 核权取定义，复用同一 `HttpRegisteredToolExecutor` 执行一次受 SSRF 白名单约束的 HTTP 请求，返回 `{ok, status_code, elapsed_ms, response_preview, truncated, error_kind, error_message}`（绝不回传 `auth_headers`/`auth_query`）；
4. 当 Gateway 运行在 `mock` 模式时，返回确定性的 Mock 试调响应以便前端独立联调与单测。

---

## 六、跨服务接口契约变更

### 6.1 新增 `contracts/api/tool-hub.md`（`services/skill-hub` 新增路由）

| 方法与路径 | 权限与语义 |
| --- | --- |
| `GET /tools` | 按 `scope`（`all`/`mine`/`group`/`usable`）、`status`（`active`/`disabled`）、`side_effect`（`read`/`write`）、`search_keyword`、`group_id`、`page`、`page_size` 检索可见工具（**脱敏返回** `auth_header_keys` / `auth_query_keys`，不含明文值） |
| `POST /tools` | 注册新 HTTP API Tool（校验 `name`、URL 模板、JSON Schema、`param_bindings` 完整性；`side_effect == "write"` 时默认 `require_confirmation = true`） |
| `GET /tools/{tool_id}` | 获取工具详情（脱敏返回鉴权键名；私有非本人返回 404） |
| `PATCH /tools/{tool_id}` | 仅作者修改定义、启停 `status`（`active`/`disabled`）或更新鉴权 KV（支持增量/显式清空指定键，未传字段保持原值） |
| `DELETE /tools/{tool_id}` | 仅作者删除工具（事务内先显式删除 `tool_user_grants`、`tool_group_grants`，再删除 `tool_assets`） |
| `GET /tools/{tool_id}/runtime-spec` | **仅供 Worker 调用**：校验服务令牌 + `X-User-Id` 可调用权 + `status == "active"`（停用返回 410、无权返回 403、私有他人返回 404），返回完整执行定义含 `auth_headers`/`auth_query` |
| `GET/PUT/DELETE /tools/{tool_id}/grants[/{grantee_user_id}]` | 仅作者管理个人直授名单 |
| `GET/POST/DELETE /groups/{group_id}/tool-grants[/{tool_id}]` 及 `POST /groups/{group_id}/tool-grants/{tool_id}/decision` | 复用 `skill_groups` 成员与群主权限，实现群组 Tool 授权、审批与撤销 |

### 6.2 更新 `contracts/api/gateway-worker-a-stage.md`、`contracts/api/web-gateway.md` 与 `contracts/schemas/execution.schema.json`

1. `POST /v1/executions` 与 `POST /api/sessions/{session_id}/messages`：现有 `authorized_tools` 字段扩展接受 `tool:<tool_id>` 格式（最大 16 项不变）。
2. `POST /v1/executions/{execution_id}/controls` 与 `POST /api/executions/{execution_id}/controls`：
   - Gateway `ControlBody` 扩展支持 `grant_tools`、`revoke_tools`、`confirm_operation_id`、`confirm_decision`（`approve` / `reject`）及可选 `text`（拒绝理由）；
   - Worker `ControlBody` 新增可选 `confirm_operation_id: str | None = None`、`confirm_decision: Literal["approve", "reject"] | None = None`。
3. `ExecutionResponse` 与 `contracts/schemas/execution.schema.json`：新增可选字段 `pending_confirmation: dict | None = None`。
4. 新增路由：
   - Worker：`POST /v1/tools/{tool_id}/test-run`
   - Gateway：`ALL /api/tools{path:path}`（除 `POST /api/tools/{tool_id}/test-run` 走 Worker 外，其余反代至 `skill-hub`）以及 `/api/groups/{group_id}/tool-grants*` 走既有 `/api/groups*` 反代自动覆盖！

---

## 七、Web 工作台交互设计（严格遵循 `apps/web/DESIGN.md`）

1. **视觉硬约束**：沿用象牙底 `#faf9f5`、燕麦卡片 `#f5f4ed`/`#e8e6dc`、柔黑主色 `#141413` 与 `1px` 细线分割；**零 `box-shadow`**、零额外彩色按钮、列表子项仅以 `1px` 分割线区分不套独立小盒；顶栏切换胶囊保持 `28px` 高度，主按钮 `36px` 高度 / `10px` 圆角。
2. **顶栏导航扩展（`apps/web/src/main.tsx`）**：将单一 `showSkills` 布尔切换升级为三态视图 `activeView: "chat" | "skills" | "tools"`，在 `.top-actions` 提供同尺度 `28px` 切换按钮（`对话工作台` / `Skill Hub` / `Tool Hub`）。
3. **Tool Hub 页面（`apps/web/src/ToolHub.tsx` 及 `apps/web/src/tool-hub/`）**：
   - **列表与筛选区**：按范围（全部可用 / 我的工具 / 群组共享）、状态（启用 / 停用）、读写属性（只读 / 写操作）和关键词筛选；行内展示 HTTP Method（Mono 胶囊）、URL 模板、读写与确认标记、启停开关。
   - **注册 / 编辑抽屉或模态框**：支持配置基础信息、`method` + `url_template`、可视化参数列表（自动生成 JSON Schema 与 `param_bindings`，也支持高级 JSON 切换）、`side_effect` + `require_confirmation` + `idempotent`、鉴权 KV（`auth_headers` / `auth_query`，编辑态已存值显示占位符不回显明文，支持保留/覆盖/删除）以及个人与群组授权管理。
   - **在线试调面板（Test-Run）**：根据 `parameters_schema_json` 渲染参数表单，点击“运行试调”调用 `POST /api/tools/{tool_id}/test-run`，以等宽字体展示状态码、耗时与响应预览（含截断提示）。
4. **对话工作台集成（`apps/web/src/main.tsx`）**：
   - **Tool 显式勾选区**：在发送栏旁提供轻量的“工具授权（已选 N）”触发胶囊，展开可选列表（来自 `GET /api/tools?scope=usable&status=active`），发送消息时将选中的 `tool:<tool_id>` 随 `authorized_tools` 传给 Gateway。
   - **写操作 `paused` 确认卡片**：当聚焦执行处于 `state === "paused"` 且 `pending_confirmation` 非空时，在消息区/右侧深色检查台顶部清晰展示待确认工具名、HTTP 方法、目标地址预览（不含 `auth_query`）与参数 JSON，提供 **“批准并继续”** 与 **“拒绝此调用”** 动作按钮（调用 `POST /api/executions/{id}/controls`）。

---

## 八、配置模板同步清单

- [services/agent-worker/config/worker.example.yaml](../../../services/agent-worker/config/worker.example.yaml)：在 `external_tools` 段补充 `allowed_hosts`、`allow_private_networks` 及简体中文安全说明；在 `skill_hub` 段注释补充“同时承担 Tool Registry 运行时定义拉取”。
- [services/agent-worker/.env.example](../../../services/agent-worker/.env.example)：核对 `SKILL_HUB_TOKEN` 说明同步覆盖 Skill + Tool 拉取。
- [AGENT.md](../../../AGENT.md)：在第 2.4 节补充 `tool_assets` 凭据表首期明文存储的受限例外及下游四条绝不放宽红线，在第 4.1 节职能前缀列表补充工具域 `tool_*`。

---

## 九、验收矩阵（T1–T14）

| 编号 | 验收场景 | 预期结果（判据） |
| --- | --- | --- |
| **T1** | 注册中心 CRUD 与重名/保留名校验 | 创建/查询/更新/启停/删除完整落库（PG/SQLite 兼容）；使用保留内置工具名或非 `http/https`、Host 含 `{param}` 均返回 `422`；删除工具同步清理授权表且无外键级联。 |
| **T2** | 目录层两层可见性与群组授权 | `private` 他人 404；`protected` 未授权他人仅见目录不可调用（`runtime-spec` 403），个人直授或群组审批通过后可调用，撤销后立即 403。 |
| **T3** | 凭据脱敏与零泄漏红线 | `GET /tools` 与 `GET /tools/{id}` 不返回任何 `auth_headers`/`auth_query` 明文值；执行完成后核查 `exec_executions`、模型消息历史、日志、沙箱环境与 `pending_confirmation` 均不含明文凭据。 |
| **T4** | 动态装配与未勾选隔离 | 注册中心有 A、B 两个可用工具，本次执行只传 `authorized_tools=["tool:A"]`：模型菜单仅见 A，强行调用 B 被内核门禁拒绝并暂停。 |
| **T5** | 只读 API Tool 端到端执行 | 授权只读工具后，Worker 经 `ToolRegistryPort` 装配并成功完成真实 HTTP（测试桩/本地白名单服务）调用、参数绑定（`path`/`query`/`header`/`body`）与回答交付。 |
| **T6** | 写操作默认人工确认 — 批准路径 | `side_effect="write", require_confirmation=true`：模型提议调用时未发出 HTTP 请求即进入 `paused` 并写入 `pending_confirmation`；提交 `approve` + 匹配 `operation_id` 后仅发出 1 次真实 HTTP 请求并完成任务。 |
| **T7** | 写操作人工确认 — 拒绝与重放防线 | 提交 `reject` 后不发 HTTP 请求、将拒绝事实交回模型；重复提交同一 `operation_id` 或错误 `operation_id` 返回 `409` 且不触发二次请求。 |
| **T8** | 运行中停用或撤权阻断 | 执行中途把 Tool 置为 `disabled` 或撤销用户授权（或通过 `revoke_tools` 收回）：派发前二次复核立即拦截并进入 `paused`，零 HTTP 请求发出。 |
| **T9** | SSRF 与 Host 篡改防护 | 默认拒绝 `127.0.0.1`、`10.0.0.1`、`169.254.169.254` 及重定向到内网的 302；模型传入 `../` 或 `@evil.com` 参数被编码/拦截无法改写 Host；在 `allowed_hosts` 白名单配置本机/内网域名后正常放行，但元数据 IP 仍永久拒绝。 |
| **T10** | 写超时 `REMOTE_UNKNOWN` 与大响应外置 | 非幂等写接口超时后不自动重试，返回 `REMOTE_UNKNOWN`；超过 `12_000` 字符的响应正文自动外置并向模型提供头尾预览，响应超 `2 MiB` 流式截断不 OOM。 |
| **T11** | 在线试调（Test-Run）统一通道 | `POST /api/tools/{tool_id}/test-run` 经 Gateway 转发至 Worker，复用同一 SSRF 白名单与凭据注入，返回状态码/耗时/预览，不泄漏明文凭据；Mock 模式可稳定联调。 |
| **T12** | Gateway 代理与会话透传 | Gateway 校验 Cookie 后代理 `/api/tools*` 与 `/api/groups/{id}/tool-grants*`，透传 `authorized_tools` 与扩展 `ControlBody`（`approve`/`reject`/`grant`/`revoke`），跨用户访问返回 404。 |
| **T13** | Web 前端全链路与视觉规范 | Tool Hub CRUD、授权管理、Test-Run、对话勾选工具与写确认弹窗全部可用；`npm run build && npm test` 通过；无 `box-shadow` 与违规主色样式。 |
| **T14** | 无扩展基线回归 | 未配置 `skill_hub` / 未传任何 `tool:*` 授权时，Worker、Gateway、Skill Hub、Web 既有全部测试零回归。 |
