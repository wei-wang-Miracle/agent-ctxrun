# Tool Hub（API as Tool）独立服务与网关接口契约

本文档定义 `apps/gateway` / `services/agent-worker` 与宿主服务 `services/capability-hub`（Capability Hub 独立服务，统一承载 Skill 市场、HTTP API Tool 注册中心与群组授权）之间的 HTTP 接口、数据脱敏、授权与错误语义契约。

- 宿主服务为 `services/capability-hub`（默认 `http://127.0.0.1:8012`，零新增进程/端口，契约文件保留 `contracts/api/tool-hub.md` 命名不变），**数据库表与 MinIO 桶复用策略不变**：复用 PostgreSQL `ctxrun` 数据库（表名统一使用 `tool_*` 职能前缀：`tool_assets`、`tool_user_grants`、`tool_group_grants`，Schema 版本 `SKILL_SCHEMA_VERSION = 3`，v2→v3 增量迁移为 `tool_assets` 补齐 `category_id` 与 `tags_json` 列）。
- 复用现有 `skill_groups` 与 `skill_group_members` 群组协作表，所有关联删除在短事务内按从属顺序显式执行，严禁使用 `ON DELETE CASCADE`。
- **环境变量向后兼容**：服务与调用方优先读取 `CAPABILITY_HUB_*`（如 `CAPABILITY_HUB_TOKEN`），未设置时自动兼容回退旧 `SKILL_HUB_*`（如 `SKILL_HUB_TOKEN`）。
- 采用二分类生命周期（`active` / `disabled`），不维护历史版本表；远端 HTTP API 变更通过实时编辑与停用生效。

## 1. 认证与身份透传

- 浏览器仅通过同源 `apps/gateway` 访问 `/api/tools*` 与 `/api/groups/{group_id}/tool-grants*`，身份来源于已验签的 `ctxrun_session` HttpOnly Cookie，浏览器手写 `X-User-Id` 无效（`POST /api/tools/{tool_id}/test-run` 由 Gateway 转发至 `services/agent-worker`，见 [Web 与 Gateway 契约](web-gateway.md)）。
- Gateway 与 Worker 向独立宿主服务 `services/capability-hub` 发起请求时，必须携带：
  - `Authorization: Bearer <CAPABILITY_HUB_TOKEN>`（环境变量优先读取 `CAPABILITY_HUB_TOKEN`，未设置时兼容回退旧 `SKILL_HUB_TOKEN`）
  - `X-User-Id: <已验签 user_id>`（格式校验 `^[a-zA-Z0-9_-]{1,64}$`）
- 除 `GET /health` 外，缺失或错误服务令牌、`X-User-Id` 缺失或非法的请求统一返回 `401`。

## 2. 可见性、生命周期与凭据脱敏模型

### 2.1 可见性与调用权限

每个注册 Tool 具有固定归属作者（`owner_user_id`）、可见性（`visibility`）与二分类状态（`status`: `active` / `disabled`）：

| 可见性 | 目录列表与详情（`GET /tools*`） | 运行时调用与试调（`GET /tools/{tool_id}/runtime-spec`） | 适用场景 |
| --- | --- | --- | --- |
| `public` | 所有登录用户可见 | `status == "active"` 时所有登录用户可调用 | 团队公开共享 API Tool |
| `protected` | 所有登录用户可见（未授权不可调用） | 作者、个人直授账号（`tool_user_grants`）、已批准群组授权（`tool_group_grants.status == "approved"`）的群组成员 | 内部受控发布 API Tool |
| `private` | 仅作者可见（其他用户返回 `404` 不可感知） | 仅作者 | 个人草稿与私有 API Tool |

### 2.2 凭据受限存储与强制脱敏契约

- `auth_headers_json` 与 `auth_query_json` 在首期按受限例外以 JSON 明文保存于 `tool_assets` 表，用于适配多变的第三方 HTTP 鉴权头与查询参数。
- **公共端强制脱敏**：所有面向浏览器/用户的端点（`GET /tools`、`POST /tools`、`GET /tools/{tool_id}`、`PATCH /tools/{tool_id}`）**严禁返回任何 `auth_headers_json` / `auth_query_json` 明文值**，响应中仅暴露：
  - `auth_headers_masked`: 仅保留键名并将值替换为 `"****"`（例如 `{"Authorization": "****"}`）
  - `auth_query_masked`: 仅保留键名并将值替换为 `"****"`（例如 `{"access_code": "****"}`）
  - `auth_header_keys`: 鉴权请求头键名数组（`list[str]`）
  - `auth_query_keys`: 鉴权查询参数键名数组（`list[str]`）
- **内部受控明文读取**：仅 `GET /tools/{tool_id}/runtime-spec` 在校验服务令牌、`X-User-Id` 调用权及 `status == "active"` 全部通过后，向 `services/agent-worker` 返回完整 `auth_headers_json` 与 `auth_query_json`。

## 3. Tool 核心端点

| 方法与路径 | 权限与核心语义 | 关键状态码 |
| --- | --- | --- |
| `GET /tools` | 检索可见 Tool 列表（支持范围、分类、标签、状态等筛选与分页，强制脱敏返回） | `200` / `401` / `422` |
| `GET /tools/categories` | 返回当前用户可见 Tool 的动态分类列表与计数（含自定义分类，严格隔离他人私有分类） | `200` / `401` |
| `POST /tools` | 注册新 HTTP API Tool（校验参数、URL 模板与保留名，强制脱敏返回） | `201` / `401` / `409` / `422` |
| `GET /tools/{tool_id}` | 获取单个 Tool 详情（强制脱敏返回，含当前用户可调用标记） | `200` / `401` / `404` |
| `PATCH /tools/{tool_id}` | 仅作者修改定义、启停 `status` 或更新鉴权 KV（未传键保留原值） | `200` / `401` / `403` / `404` / `409` / `422` |
| `DELETE /tools/{tool_id}` | 仅作者删除 Tool（事务内先显式删 `tool_user_grants`、`tool_group_grants`，再删 `tool_assets`） | `200` / `401` / `403` / `404` |
| `GET /tools/{tool_id}/runtime-spec` | **仅供 Worker 调用**：校验调用权与 `active` 状态，返回完整运行时定义含明文鉴权 KV | `200` / `401` / `403` / `404` / `410` |

### 3.1 `GET /tools`（目录检索与列表）

- **Query 参数**：
  - `scope`: `all` | `mine` | `group` | `usable`（默认 `all`；`usable` 仅返回当前用户有调用权的 Tool）
  - `category_id`: 可选分类过滤（匹配当前 `category_id`；传 `all` 或空表示不过滤）
  - `tag`: 可选单个标签精确过滤（忽略大小写）
  - `visibility`: 可选 `public` | `protected` | `private`
  - `status`: 可选 `active` | `disabled`
  - `side_effect`: 可选 `read` | `write`
  - `group_id`: 当 `scope=group` 时指定群组标识
  - `search_keyword`: 可选关键词（匹配 `name`、`display_name`、`description`、`url_template`）
  - `page`: 页码（默认 `1`，`>= 1`）；`page_size`: 每页条数（默认 `20`，`1 ~ 100`）
- **响应体（`200`）**：`{"items": [<MaskedToolSummary>, ...], "total": int, "page": int, "page_size": int}`。

### 3.1.1 `GET /tools/categories`（动态分类目录与可见计数）

- 聚合当前用户可见 Tool 的 `category_id`，返回 `[{"category_id": str, "category_name": str, "count": int}, ...]`，按 `count` 降序、名称升序排列；他人 `private` 工具独占的分类绝不出现在结果中。

### 3.2 `POST /tools`（注册 HTTP API Tool）

- **请求体（JSON）**：
  - `name` (`str`, 必填): 规范化工具标识 slug，匹配 `^[a-z][a-z0-9_-]{1,63}$`，与 `owner_user_id` 联合唯一；**禁止与内置工具重名**：`ls`、`glob`、`grep`、`read`、`write`、`str_replace`、`bash`、`publish_artifacts`、`web_search`、`web_read`、`file_download`、`api_request`。
  - `display_name` (`str`, 必填, `1..128`)
  - `description` (`str`, 必填, `1..2048`): 供模型理解的工具说明。
  - `category_id` (`str`, 可选, 默认 `"general"`): 分类标识，支持预设分类或创建者自定义分类（清洗后 `1..32` 字符，保留字 `"all"` 禁止作为分类）。
  - `tags` (`list[str]`, 可选, 默认 `[]`): 细粒度标签列表（如所属业务系统/模块，最多 8 个，单标签 `1..32` 字符）。
  - `visibility` (`"public" | "protected" | "private"`, 默认 `"private"`)
  - `status` (`"active" | "disabled"`, 默认 `"active"`)
  - `http_method` (`"GET" | "POST" | "PUT" | "PATCH" | "DELETE"`, 必填)
  - `url_template` (`str`, 必填, `<= 1024`): 仅允许 `http://` 或 `https://`，`hostname` 非空，且 `scheme` 与 `netloc` 段**严禁包含 `{...}` 占位符**。
  - `parameters_schema_json` (`dict`, 必填): OpenAPI 子集兼容 JSON Schema（`type: "object"`、`properties`、`required`、`additionalProperties: false`）。
  - `param_bindings_json` (`dict[str, "path" | "query" | "header" | "body"]`, 必填):
    - 所有 `url_template` 中的 `{param}` 路径占位符必须声明为 `"path"` 且存在于 `parameters_schema_json.properties`；
    - 绑定键必须全部存在于 `parameters_schema_json.properties`；
    - `GET` / `DELETE` 方法默认禁止出现 `"body"` 绑定。
  - `static_headers_json` (`dict[str, str]`, 默认 `{}`): 非敏感固定请求头。
  - `auth_headers_json` (`dict[str, str]`, 默认 `{}`): 鉴权请求头键值对。
  - `auth_query_json` (`dict[str, str]`, 默认 `{}`): 鉴权查询参数键值对。
  - `side_effect` (`"read" | "write"`, 默认 `"read"`)
  - `require_confirmation` (`bool | null`, 可选): 若 `side_effect == "write"` 且未显式传入，后端默认设为 `true`；若 `side_effect == "read"` 且未显式传入，默认设为 `false`。
  - `idempotent` (`bool`, 默认 `false`): 远端是否具备幂等保证（用于写超时 `REMOTE_UNKNOWN` 判定）。
  - `timeout_seconds` (`float`, 默认 `15.0`, 范围 `1.0 ~ 60.0`)
  - `max_response_bytes` (`int`, 默认 `1048576`, 范围 `1024 ~ 2097152` 即最大 `2 MiB`)
- **响应体（`201`）**：返回脱敏 Tool 详情对象（`tool_id` 格式 `tool_<uuid4_hex[:16]>`），不含明文鉴权值。

### 3.3 `GET /tools/{tool_id}` 与脱敏响应体结构

- **响应体（`200`）**：
  ```json
  {
    "tool_id": "tool_0123456789abcdef",
    "owner_user_id": "alice",
    "name": "query_order",
    "display_name": "查询订单详情",
    "description": "根据订单号查询当前状态",
    "category_id": "订单中心",
    "category_name": "订单中心",
    "tags": ["erp", "order"],
    "visibility": "protected",
    "status": "active",
    "http_method": "GET",
    "url_template": "https://api.example.com/orders/{order_id}",
    "parameters_schema_json": {
      "type": "object",
      "properties": {"order_id": {"type": "string"}},
      "required": ["order_id"],
      "additionalProperties": false
    },
    "param_bindings_json": {"order_id": "path"},
    "static_headers_json": {"Accept": "application/json"},
    "auth_headers_masked": {"Authorization": "****"},
    "auth_query_masked": {},
    "auth_header_keys": ["Authorization"],
    "auth_query_keys": [],
    "side_effect": "read",
    "require_confirmation": false,
    "idempotent": true,
    "timeout_seconds": 15.0,
    "max_response_bytes": 1048576,
    "can_invoke": true,
    "created_at": "2026-12-14T08:00:00+00:00",
    "updated_at": "2026-12-14T08:00:00+00:00"
  }
  ```

### 3.4 `PATCH /tools/{tool_id}`（局部更新与凭据保留）

- **权限**：仅 `owner_user_id` 本人可修改；非本人对 `public`/`protected` 返回 `403`，对 `private` 或不存在返回 `404`。
- **请求体**：全部字段可选。
  - **未传字段保持原值**：仅修改 `description` 或 `status` 而不传 `auth_headers_json` / `auth_query_json` 时，**不得清空或覆盖库中已存明文凭据**。
  - **鉴权 KV 增量更新与显式删除**：
    - `auth_headers_json` / `auth_query_json`：对传入的非空字符串键值执行新增或覆盖；若键值为 `null` 或在可选删除列表 `remove_auth_header_keys` / `remove_auth_query_keys`（`list[str]`）中指定，则显式清除对应键。
  - 涉及 `name`、`http_method`、`url_template`、`parameters_schema_json`、`param_bindings_json` 的变更时，执行与 `POST /tools` 同等完整一致性校验。
- **响应体（`200`）**：返回更新后的脱敏 Tool 详情。

### 3.5 `DELETE /tools/{tool_id}`

- **权限**：仅作者可删除（非作者 `403`，私有他人或不存在 `404`）。
- **语义**：同一短事务内按从属顺序先显式删除 `tool_user_grants`、`tool_group_grants`，再删除 `tool_assets`。
- **响应体（`200`）**：`{"deleted": true, "tool_id": "<tool_id>"}`。

### 3.6 `GET /tools/{tool_id}/runtime-spec`（Worker 运行时定义拉取）

- **调用方**：仅供 `services/agent-worker` 通过 `ToolRegistryPort` 向 `services/capability-hub` 调用（需携带 `Authorization: Bearer <CAPABILITY_HUB_TOKEN>`，兼容回退旧 `SKILL_HUB_TOKEN`，以及合法 `X-User-Id`）。
- **校验顺序与状态码**：
  1. 令牌或 `X-User-Id` 非法 → `401`；
  2. `tool_id` 不存在，或 `visibility == "private"` 且 `owner_user_id != caller` → `404`；
  3. 当前用户无调用权（如 `visibility == "protected"` 且非作者、无 `tool_user_grants`、无 `approved` 状态的群组授权）→ `403`；
  4. `status == "disabled"`（即使作者本人调用）→ `410`；
  5. 全部通过 → `200` 返回完整运行时定义：
     ```json
     {
       "tool_id": "tool_0123456789abcdef",
       "owner_user_id": "alice",
       "name": "query_order",
       "display_name": "查询订单详情",
       "description": "根据订单号查询当前状态",
       "status": "active",
       "http_method": "GET",
       "url_template": "https://api.example.com/orders/{order_id}",
       "parameters_schema_json": { "...": "..." },
       "param_bindings_json": {"order_id": "path"},
       "static_headers_json": {"Accept": "application/json"},
       "auth_headers_json": {"Authorization": "Bearer real-secret"},
       "auth_query_json": {},
       "side_effect": "read",
       "require_confirmation": false,
       "idempotent": true,
       "timeout_seconds": 15.0,
       "max_response_bytes": 1048576
     }
     ```

## 4. 个人直授端点

| 方法与路径 | 说明 | 状态码 |
| --- | --- | --- |
| `GET /tools/{tool_id}/grants` | 仅作者查看个人直授用户列表 `{"items": [{"grantee_user_id", "granted_by_user_id", "created_at"}]}` | `200` / `401` / `403` / `404` |
| `PUT /tools/{tool_id}/grants/{grantee_user_id}` | 仅作者幂等授予个人调用权（校验 `grantee_user_id` 格式 `^[a-zA-Z0-9_-]{1,64}$`） | `200` / `401` / `403` / `404` / `422` |
| `DELETE /tools/{tool_id}/grants/{grantee_user_id}` | 仅作者幂等撤销个人调用权 | `200` / `401` / `403` / `404` |

## 5. 群组 Tool 授权端点

复用现有 `skill_groups`（群组与群主）及 `skill_group_members`（群成员）权限体系：

| 方法与路径 | 说明与请求/响应语义 | 状态码 |
| --- | --- | --- |
| `GET /groups/{group_id}/tool-grants` | 群成员查看群组授权工具列表；支持可选 Query `status`（`approved`/`pending`/`rejected`，非群主仅看已批准项或群主查看待审批项） | `200` / `401` / `403` / `404` |
| `POST /groups/{group_id}/tool-grants` | Body `{"tool_id": "<tool_id>"}`。Tool 作者向群组发起授权：若作者同时是群主则直接置为 `approved`；非群主作者提交则置为 `pending` 待群主审批（`private` 工具不可授权给群组返回 `422`） | `201` / `401` / `403` / `404` / `409` / `422` |
| `POST /groups/{group_id}/tool-grants/{tool_id}/decision` | Body `{"status": "approved" | "rejected"}`。仅群主审批群组 Tool 授权申请 | `200` / `401` / `403` / `404` / `422` |
| `DELETE /groups/{group_id}/tool-grants/{tool_id}` | 群主或 Tool 作者撤销群组 Tool 授权 | `200` / `401` / `403` / `404` |

## 6. 统一错误状态码约定

错误响应体统一使用 `{"detail": "<中文说明或错误码>"}`。

| HTTP 状态码 | 典型场景 |
| --- | --- |
| `401` | 缺少或错误 `Authorization: Bearer <CAPABILITY_HUB_TOKEN>`（兼容回退旧 `SKILL_HUB_TOKEN`），或 `X-User-Id` 缺失/格式非法 |
| `403` | 非作者修改/删除/授权他人工具；非群主审批；`protected` 工具未获授权调用 `runtime-spec`；非群成员查看群授权 |
| `404` | `tool_id` / `group_id` / 授权记录不存在，或访问他人 `private` 工具 |
| `409` | 同作者注册重复 `name` 工具；群组重复提交冲突申请 |
| `410` | `GET /tools/{tool_id}/runtime-spec` 目标 Tool 当前 `status == "disabled"`（已停用） |
| `422` | 工具 `name` 非法或命中内置保留工具名；`url_template` 非 `http/https` 或在 `scheme`/`netloc` 含 `{param}`；`param_bindings_json` 与 `parameters_schema_json` 不一致；`GET`/`DELETE` 绑定 `body`；`private` 工具授权群组 |
