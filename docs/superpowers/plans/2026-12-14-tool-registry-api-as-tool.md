# Tool 注册中心（API as Tool）分步实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在现有 `services/skill-hub`、`services/agent-worker`、`apps/gateway` 与 `apps/web` 上建成端到端全栈闭环的 `API as Tool` 注册中心，支持声明式 HTTP API 注册、个人/群组与执行级两层授权、写操作 `paused` 人工确认、统一 SSRF 白名单防护与在线试调（Test-Run）。

**Architecture:** 复用 `services/skill-hub`（`:8012`）承载 `tool_*` 数据域与 `/tools*` 管理/授权接口（二分类 `active`/`disabled` 无版本表）；`services/agent-worker` 通过 `ToolRegistryPort` 装配 `ToolDefinition`、在内核门禁复核授权并经带 SSRF 白名单与写确认停点的模板 HTTP 执行器发起调用；`apps/gateway` 反代管理接口、转发 Test-Run 至 Worker 并透传会话工具授权与确认指令；`apps/web` 按 `DESIGN.md` 提供 Tool Hub、Test-Run、会话勾选与写确认交互。

**Tech Stack:** Python 3.12、FastAPI、SQLAlchemy 2.x（PostgreSQL + SQLite 双兼容）、Pydantic v2、httpx、pytest、TypeScript / React 18 / Vite / Vitest。

**Spec:** [docs/superpowers/specs/2026-12-14-tool-registry-api-as-tool-design.md](../specs/2026-12-14-tool-registry-api-as-tool-design.md)（验收判据 T1–T14）

## Global Constraints

- `services/agent-worker/src/core/` 仅允许依赖 Python 3.12 标准库，严禁导入 `httpx`、SQLAlchemy、LangGraph 或环境变量 I/O。
- `services/skill-hub` 新增表统一使用 `tool_*` 前缀（`SKILL_SCHEMA_VERSION = 2`），`services/agent-worker` 增量迁移升至 `v15`；**全表严禁 `ON DELETE CASCADE`**，同时兼容 PostgreSQL 与 SQLite。
- `auth_headers_json` / `auth_query_json` 仅允许在 `tool_assets` 表中首期明文落库；对外 `GET /tools*` 强制脱敏只返回键名与 `****`，且严禁进入模型上下文、checkpoint、Worker 账本/日志、沙箱环境、`pending_confirmation_json` 或下游 `dependencies`。
- 写接口（`side_effect == "write"`）创建默认 `require_confirmation = True`，派发前未获批必进 `paused`；批准 `confirm_operation_id` 一次性消费，不匹配或重复提交返回 `409`。
- SSRF 默认禁止云元数据/链路本地（`169.254.0.0/16`、`fe80::/10`、`0.0.0.0/8`）、禁止重定向跟随、路径参数编码防 Host 篡改，内网/回环仅在 `worker.yaml` 白名单显式放行。
- 所有新增配置项须同步更新 `worker.example.yaml`、`.env.example`、`contracts/` 与 `AGENT.md`；`apps/web` 严格遵守 `apps/web/DESIGN.md`（零 `box-shadow`、`28px` 顶栏胶囊、`1px` 细线列表）。
- 所有模块头、类、函数与关键边界注释均用简体中文；提交信息遵循中文规范 `<类型>(范围): <简明描述>`。

## Review Focus

以下 5 类规格隐含但极易踩坑的边界条件必须在对应任务中以自动化测试钉死：

1. **模型参数注入覆盖鉴权头或篡改目标 Host**：模型向 `header` 参数传 `Authorization` 试图覆盖 `auth_headers`，或向 `path` 参数传 `../../internal` / `@evil.com` → 必须被 `core/http_tool_safety.py` 拒绝或强制编码且不可覆盖敏感鉴权头（钉死在 Task 3）。
2. **编辑 Tool 时误清未传的既有明文凭据**：用户通过 `PATCH /tools/{tool_id}` 仅修改 `description` 或 `status` 而未提交 `auth_headers` 明文值 → 后端必须保留原存储的凭据值，只有显式传 `auth_headers` 变更或删除指令时才更新（钉死在 Task 2）。
3. **DNS 解析返回私网或云元数据 IP（DNS Rebinding / 302 跳转）**：域名表面看似公网但 DNS 解析出 `127.0.0.1` 或 `169.254.169.254`，或目标接口返回 `302 Location: http://169.254.169.254/...` → 必须拦截请求且不跟随重定向（钉死在 Task 4）。
4. **暂停等待写确认期间被停用/撤权后仍点击批准**：执行因写确认处于 `paused`，此时管理员停用该 Tool 或撤销用户权限，随后用户点击“批准并继续” → 恢复派发前二次复核必须拦下并保持 `paused`，绝不发出 HTTP 请求（钉死在 Task 5）。
5. **同名注册工具跨作者冲突**：用户在一次执行中同时勾选两位不同作者注册的同名 Tool（如都叫 `query_order`） → 装配期必须确定性去重映射（`<name>__<tool_id[-6:]>`）并在派发时准确路由回各自 `tool_id`（钉死在 Task 5）。

---

### Task 1: 跨服务契约、Schema 与规范文档基线

**Files:**
- Create: `contracts/api/tool-hub.md`
- Modify: `contracts/api/gateway-worker-a-stage.md`
- Modify: `contracts/api/web-gateway.md`
- Modify: `contracts/schemas/execution.schema.json`
- Modify: `AGENT.md`（第 2.4 节补充 `tool_assets` 受限例外登记，第 4.1 节补充 `tool_*` 职能前缀）

**Interfaces:**
- Produces: 统一 HTTP 契约字段定义（`tool:<tool_id>`、`pending_confirmation`、`confirm_operation_id`、`confirm_decision`、`POST /tools/{tool_id}/test-run`、`GET /tools/{tool_id}/runtime-spec`），供 Task 2–8 共同遵循。

- [ ] **Step 1: 编写 `contracts/api/tool-hub.md`**

完整定义 `/tools`、`/tools/{tool_id}`、`/tools/{tool_id}/runtime-spec`、`/tools/{tool_id}/grants*`、`/groups/{group_id}/tool-grants*` 的请求体、脱敏响应体与状态码（401/403/404/409/410/422）。

- [ ] **Step 2: 同步更新 `gateway-worker-a-stage.md`、`web-gateway.md`、`execution.schema.json` 与 `AGENT.md`**

在 `execution.schema.json` 增加可选 `pending_confirmation` 对象 Schema；在两份 API 契约补充 `tool:<tool_id>`、扩展 `/controls` 确认字段与 `/test-run` 端点；在 `AGENT.md` 登记凭据受限例外与 `tool_*` 前缀。

- [ ] **Step 3: 校验 JSON Schema 语法与现有契约测试**

Run: `python3 -m json.tool contracts/schemas/execution.schema.json > /dev/null && (cd apps/gateway && uv run --locked pytest -q tests/test_worker_contract.py)`
Expected: 退出码 0，现有契约测试全部 PASS。

- [ ] **Step 4: Commit**

```bash
git add contracts/api/tool-hub.md contracts/api/gateway-worker-a-stage.md contracts/api/web-gateway.md contracts/schemas/execution.schema.json AGENT.md
git commit -m "docs(contracts): 新增 Tool 注册中心契约并登记凭据边界规范"
```

---

### Task 2: `services/skill-hub` Tool 领域规则、持久化（v2）与 REST API

**Files:**
- Create: `services/skill-hub/src/skill_hub/core/tool_rules.py`
- Create: `services/skill-hub/src/skill_hub/application/tool_service.py`
- Create: `services/skill-hub/src/skill_hub/adapters/inbound/tools.py`
- Modify: `services/skill-hub/src/skill_hub/application/ports/repository.py`
- Modify: `services/skill-hub/src/skill_hub/adapters/persistence/repository.py`（`SKILL_SCHEMA_VERSION = 2`，新增 `tool_assets`、`tool_user_grants`、`tool_group_grants` 及 `delete_group` 显式清理 `tool_group_grants`）
- Modify: `services/skill-hub/src/skill_hub/bootstrap/composition.py`（挂载 `tools_router` 与 `app.state.tool_service`）
- Test: `services/skill-hub/tests/test_tool_registry_api.py`

**Interfaces:**
- Consumes: `skill_hub.adapters.inbound.auth`（`require_hub_user`）、现有 `skill_groups`/`skill_group_members` 表与 `SkillDomainError`。
- Produces:
  - `validate_tool_definition(payload: dict) -> ValidatedToolSpec`（`core/tool_rules.py`）
  - `mask_auth_kv(kv: dict[str, str]) -> dict[str, str]`（只返回 `{k: "****"}`）
  - `ToolService`: `create_tool`、`list_tools`、`get_tool`、`update_tool`、`delete_tool`、`get_runtime_spec`、`list_user_grants`、`grant_user`、`revoke_user`、`list_group_grants`、`grant_group`、`decide_group_grant`、`revoke_group_grant`
  - HTTP 路由：`GET/POST /tools`、`GET/PATCH/DELETE /tools/{tool_id}`、`GET /tools/{tool_id}/runtime-spec`、`GET/PUT/DELETE /tools/{tool_id}/grants*`、`GET/POST/DELETE /groups/{group_id}/tool-grants*`

- [ ] **Step 1: 编写失败测试 `services/skill-hub/tests/test_tool_registry_api.py`**

覆盖 T1、T2、T3 与 Review Focus #2：
- `test_tool_crud_and_reserved_name_validation`：创建/查询/启停/删除；内置保留名、非 `http/https`、Host 含 `{param}`、未绑定路径占位符返回 `422`；`side_effect="write"` 默认 `require_confirmation=True`。
- `test_tool_auth_masking_and_partial_patch_preserves_secrets`：`GET /tools` 与 `GET /tools/{id}` 不含明文值；`PATCH` 仅改 `description` 后 `runtime-spec` 仍保留原 `auth_headers`/`auth_query`；显式删除键可清除。
- `test_tool_visibility_user_and_group_grants`：`private` 他人 404；`protected` 未授权 `runtime-spec` 返回 403；个人直授与群主审批后返回 200；置为 `disabled` 后 `runtime-spec` 返回 410；解散群组显式清理 `tool_group_grants`。

- [ ] **Step 2: 运行测试确认失败**

Run: `(cd services/skill-hub && .venv/bin/pytest -q tests/test_tool_registry_api.py)`
Expected: FAIL（模块或路由尚未存在）。

- [ ] **Step 3: 实现 `core/tool_rules.py`、仓储 v2 迁移、`application/tool_service.py` 与 `adapters/inbound/tools.py`**

按契约实现纯校验函数、SQLite/PG 双兼容建表与迁移（禁止 `ON DELETE CASCADE`）、服务层权限与脱敏逻辑，并在 `composition.py` 挂载路由。

- [ ] **Step 4: 运行全量 Skill Hub 测试验证通过**

Run: `(cd services/skill-hub && .venv/bin/pytest -q)`
Expected: 全部 PASS（含既有 10 条 Skill/Group 测试零回归）。

- [ ] **Step 5: Commit**

```bash
git add services/skill-hub/
git commit -m "feat(skill-hub): 新增 HTTP API Tool 注册、启停、脱敏与群组授权能力"
```

---

### Task 3: `services/agent-worker` 纯内核规则（权限扩展、URL 安全渲染与 SSRF 判定）

**Files:**
- Create: `services/agent-worker/src/core/http_tool_safety.py`
- Modify: `services/agent-worker/src/core/capabilities.py`
- Test: `services/agent-worker/tests/core/test_http_tool_safety.py`

**Interfaces:**
- Consumes: `core/capabilities.py` 既有 `ExternalToolPermission`、`wrap_untrusted_external_text`。
- Produces:
  - `REGISTERED_TOOL_PREFIX = "tool:"`、`parse_registered_tool_token(token: str) -> str | None`
  - `RegisteredToolAuthDecision` 与 `check_registered_tool_authorization(tool_id: str, active_authorized_tools: frozenset[str], is_tool_active: bool, has_registry_access: bool) -> RegisteredToolAuthDecision`
  - `RenderedHttpRequest(method, url, preview_url, query_params, headers, json_body)`
  - `render_safe_http_request(*, method, url_template, param_bindings, arguments, static_headers, auth_headers, auth_query) -> RenderedHttpRequest`
  - `validate_target_host_and_ips(*, hostname: str, resolved_ips: Sequence[str], allowed_hosts: Sequence[str], allow_private_networks: bool) -> None`（违规抛 `UnsafeNetworkTargetError`）

- [ ] **Step 1: 编写失败测试 `services/agent-worker/tests/core/test_http_tool_safety.py`**

覆盖 Review Focus #1 与 T9 纯规则部分：
- `test_render_encodes_path_params_and_blocks_host_tampering`：参数含 `../admin`、`@evil.com`、`?x=1` 被严格编码或拒绝，渲染后 `scheme`/`netloc` 严格等于模板原始值。
- `test_render_blocks_model_overriding_auth_headers_and_crlf`：模型传入 `Authorization` 试图覆盖 `auth_headers` 或含 `\r\n` 均抛异常；`preview_url` 永不包含 `auth_query`。
- `test_ssrf_ip_validation_blocks_metadata_always_and_respects_whitelist`：`169.254.169.254`、`fe80::1`、`0.0.0.0` 即使 `allow_private_networks=True` 或加白仍永久拒绝；`127.0.0.1` / `10.0.0.5` 默认拒绝、命中 `allowed_hosts` 或 `allow_private_networks=True` 时放行。
- `test_registered_tool_authorization_decisions`：验证 `allowed`、`not_authorized_in_execution`、`tool_disabled`、`registry_access_revoked` 四种裁决。

- [ ] **Step 2: 运行测试确认失败**

Run: `(cd services/agent-worker && uv run --locked pytest -q tests/core/test_http_tool_safety.py)`
Expected: FAIL（`core.http_tool_safety` 未定义）。

- [ ] **Step 3: 实现 `core/http_tool_safety.py` 与 `core/capabilities.py` 扩展**

严格保持零外部第三方库依赖（仅用标准库 `ipaddress`、`fnmatch`、`urllib.parse`、`dataclasses`）。

- [ ] **Step 4: 运行内核测试确认通过**

Run: `(cd services/agent-worker && uv run --locked pytest -q tests/core/)`
Expected: 全部 PASS。

- [ ] **Step 5: Commit**

```bash
git add services/agent-worker/src/core/ services/agent-worker/tests/core/test_http_tool_safety.py
git commit -m "feat(agent-worker): 新增注册工具权限裁决与 URL/SSRF 纯内核安全规则"
```

---

### Task 4: `services/agent-worker` Tool Registry 适配器、SSRF 模板执行器与配置扩展

**Files:**
- Create: `services/agent-worker/src/application/ports/tool_registry.py`
- Create: `services/agent-worker/src/adapters/skills/tool_registry_client.py`
- Create: `services/agent-worker/src/adapters/tools/http_tool_executor.py`
- Modify: `services/agent-worker/src/bootstrap/config.py`（`ExternalToolsConfig` 新增 `allowed_hosts: list[str] = []`、`allow_private_networks: bool = False`）
- Modify: `services/agent-worker/config/worker.example.yaml` & `services/agent-worker/.env.example`
- Test: `services/agent-worker/tests/adapters/test_http_tool_executor.py`

**Interfaces:**
- Consumes: Task 3 的 `render_safe_http_request`、`validate_target_host_and_ips`；`core/capabilities.py` 的 `wrap_untrusted_external_text`、`ExternalErrorKind`。
- Produces:
  - `RegisteredToolSpec` 与 `ToolRegistryPort`（`load_runtime_tool(user_id, tool_id)`、`list_runtime_tools(user_id, tool_ids)`）
  - `HttpToolRegistryClient(base_url, service_token, timeout_seconds, transport=None)`
  - `HttpToolExecutionResult(ok, status_code, elapsed_ms, payload, raw_bytes_len, truncated, error_kind, error_message)`
  - `HttpRegisteredToolExecutor(allowed_hosts, allow_private_networks, dns_resolver=None, transport=None)` 及其 `execute(spec, arguments, operation_id) -> HttpToolExecutionResult`

- [ ] **Step 1: 编写失败测试 `services/agent-worker/tests/adapters/test_http_tool_executor.py`**

覆盖 Review Focus #3 与 T9/T10 传输契约：
- `test_executor_resolves_dns_and_blocks_private_or_metadata_ip`：注入 `dns_resolver` 返回 `127.0.0.1` / `169.254.169.254`，确认零请求发出且返回安全错误。
- `test_executor_blocks_302_redirect_and_bounds_response_size`：上游返回 302 跳转内网不跟随；超 `max_response_bytes` 流式截断不 OOM；返回正文带不可信边界且不含 `auth_headers`/`auth_query`。
- `test_executor_write_timeout_returns_remote_unknown_without_retry`：`side_effect="write", idempotent=False` 超时仅发 1 次请求并返回 `ExternalErrorKind.REMOTE_UNKNOWN`。
- `test_tool_registry_client_maps_403_404_410`：核验 `HttpToolRegistryClient` 对 `runtime-spec` 不同状态码的异常映射。

- [ ] **Step 2: 运行测试确认失败**

Run: `(cd services/agent-worker && uv run --locked pytest -q tests/adapters/test_http_tool_executor.py)`
Expected: FAIL。

- [ ] **Step 3: 实现 `ToolRegistryPort`、`HttpToolRegistryClient`、`HttpRegisteredToolExecutor` 并更新 `config.py` 与配置模板**

使用 `httpx.AsyncClient(follow_redirects=False)` + 流式 `aiter_bytes`，在发起前调用 `dns_resolver` 并交由 `validate_target_host_and_ips` 校验，同步更新 `worker.example.yaml` 与 `.env.example`。

- [ ] **Step 4: 运行适配器与配置测试验证通过**

Run: `(cd services/agent-worker && uv run --locked pytest -q tests/adapters/test_http_tool_executor.py tests/bootstrap/test_config.py)`
Expected: 全部 PASS。

- [ ] **Step 5: Commit**

```bash
git add services/agent-worker/src/application/ports/tool_registry.py services/agent-worker/src/adapters/skills/tool_registry_client.py services/agent-worker/src/adapters/tools/http_tool_executor.py services/agent-worker/src/bootstrap/config.py services/agent-worker/config/worker.example.yaml services/agent-worker/.env.example services/agent-worker/tests/adapters/test_http_tool_executor.py
git commit -m "feat(agent-worker): 实现 ToolRegistryPort 与带 SSRF 白名单的 HTTP 工具执行器"
```

---

### Task 5: `services/agent-worker` 执行链集成（v15 迁移、写操作 `paused` 确认、二次复核与 `/test-run`）

**Files:**
- Modify: `services/agent-worker/src/adapters/persistence/execution_repository.py`（v15 迁移：`exec_executions` 新增 `pending_confirmation_json`、`approved_operation_ids_json`，及原子提交/消费确认状态方法）
- Modify: `services/agent-worker/src/application/ports/execution_repository.py`
- Modify: `services/agent-worker/src/application/control.py`（`ControlBody` 扩展 `confirm_operation_id`/`confirm_decision`，校验 `operation_id` 匹配与防重放 409）
- Modify: `services/agent-worker/src/application/agent_execution.py` & `services/agent-worker/src/adapters/graph/unified_graph.py`（动态装配注册工具 `ToolDefinition`、同名去重 `<name>__<tool_id[-6:]>`、派发前实时复核 `active`/授权、写确认进入 `paused`、审批恢复与拒绝回执注入、大响应 12,000 字符外置）
- Modify: `services/agent-worker/src/adapters/inbound/api.py`（`ControlBody`/`ExecutionResponse` 扩展 + `POST /v1/tools/{tool_id}/test-run`）
- Modify: `services/agent-worker/src/bootstrap/composition.py`（将 `HttpToolRegistryClient` 与 `HttpRegisteredToolExecutor` 注入 Runner 与 API）
- Test: `services/agent-worker/tests/scenarios/test_registered_tools_e2e.py`

**Interfaces:**
- Consumes: Task 3 与 Task 4 的全部产出。
- Produces:
  - Worker API：`POST /v1/executions`（支持 `authorized_tools` 含 `tool:<tool_id>`）、`GET /v1/executions/{id}`（含 `pending_confirmation`）、`POST /v1/executions/{id}/controls`（支持 `confirm_operation_id` + `confirm_decision`）、`POST /v1/tools/{tool_id}/test-run`。

- [ ] **Step 1: 编写失败端到端测试 `services/agent-worker/tests/scenarios/test_registered_tools_e2e.py`**

覆盖 T3–T8、T10、T11 及 Review Focus #4 & #5：
- `test_readonly_registered_tool_e2e_and_secret_non_leakage`：授权只读工具执行成功；断言数据库行、消息历史与最终响应均不含 `auth_headers`/`auth_query` 明文；未勾选的工具不可调用。
- `test_write_tool_confirmation_approve_reject_and_replay_guard`：写接口未获批进 `paused` 暴露 `pending_confirmation`（无 `auth_query`）；`approve` 后仅发 1 次 HTTP 请求；重复提交同 `operation_id` 返回 409；`reject` 不发 HTTP 请求并把拒绝回执交模型。
- `test_disabled_or_revoked_tool_blocks_even_after_approval`（Review Focus #4）：处于 `paused` 待确认期间将 Tool 置 `disabled` 或撤权，点击批准后二次复核拦停保持 `paused`，零 HTTP 请求。
- `test_same_name_tools_from_different_owners_disambiguated`（Review Focus #5）：同时授权两个同名不同 `tool_id` 的工具，验证工具名确定性消歧并各自正确路由。
- `test_large_api_response_externalized_and_test_run_endpoint`：超过 12,000 字符响应走头尾预览外置；`POST /v1/tools/{id}/test-run` 正常返回脱敏试调结果并受 SSRF 拦截。

- [ ] **Step 2: 运行测试确认失败**

Run: `(cd services/agent-worker && uv run --locked pytest -q tests/scenarios/test_registered_tools_e2e.py)`
Expected: FAIL。

- [ ] **Step 3: 实施 v15 仓储迁移、执行图装配/门禁/确认状态机及 `/v1/tools/{tool_id}/test-run` 接口**

确认所有 HTTP 调用与 `ToolRegistryPort` 拉取均在数据库写事务外执行，状态提交与 `operation_id` 消费在短事务内原子完成。

- [ ] **Step 4: 运行全量 `agent-worker` 测试（覆盖 T14 无扩展基线回归）**

Run: `(cd services/agent-worker && uv run --locked pytest -q)`
Expected: 全部 PASS（零回归）。

- [ ] **Step 5: Commit**

```bash
git add services/agent-worker/
git commit -m "feat(agent-worker): 集成注册工具动态装配、写操作人工确认、二次复核与试调入口"
```

---

### Task 6: `apps/gateway` 代理路由、Test-Run 转发与会话/控制契约扩展

**Files:**
- Modify: `apps/gateway/src/api/skills.py`（增加 `/api/tools{path:path}` 反向代理至 `SKILL_HUB_URL`，放行 `POST /api/tools/{tool_id}/test-run` 走独立路由；复用 `/api/groups{path:path}` 代理群组 Tool 授权）
- Modify: `apps/gateway/src/api/routes.py`（扩展 `ControlBody` 支持 `grant_tools`/`revoke_tools`/`confirm_operation_id`/`confirm_decision`/`text`；新增 `POST /api/tools/{tool_id}/test-run` 转发至 Worker）
- Modify: `apps/gateway/src/ports/worker.py`、`apps/gateway/src/adapters/worker_http.py`、`apps/gateway/src/adapters/worker_mock.py`（支持 `test_run_tool`、Mock 模式支持 `pending_confirmation` 与 `approve`/`reject` 演练）
- Modify: `apps/gateway/src/application/chat.py`（同步透传 `pending_confirmation` 与完整控制字段）
- Test: `apps/gateway/tests/test_tools_gateway.py`

**Interfaces:**
- Consumes: Task 2 的 `skill-hub /tools*` 契约与 Task 5 的 Worker 契约。
- Produces: Web 同源 API `ALL /api/tools*`、`POST /api/tools/{tool_id}/test-run`、`POST /api/sessions/{id}/messages`（透传 `authorized_tools`）、`POST /api/executions/{id}/controls`（支持写确认与动态授权控制）。

- [ ] **Step 1: 编写失败测试 `apps/gateway/tests/test_tools_gateway.py`**

覆盖 T11 & T12：
- `test_gateway_proxies_tools_crud_with_cookie_user_and_strips_forged_header`：Cookie 验签后转发 `/api/tools*`，剥离客户端伪造 `X-User-Id`。
- `test_gateway_forwards_test_run_to_worker_and_supports_mock_mode`：`POST /api/tools/{id}/test-run` 走 Worker 适配器而非直接回落到 `skill-hub`。
- `test_gateway_forwards_authorized_tools_and_confirmation_controls`：会话发消息透传 `tool:<tool_id>`；`POST /api/executions/{id}/controls` 接受 `confirm_operation_id` + `confirm_decision` 并返回更新后的执行投影。

- [ ] **Step 2: 运行测试确认失败**

Run: `(cd apps/gateway && uv run --locked pytest -q tests/test_tools_gateway.py)`
Expected: FAIL。

- [ ] **Step 3: 实现 Gateway 路由代理、Worker 适配器与 Mock 替身扩展**

注意保持 `POST /api/tools/{tool_id}/test-run` 路由优先于泛化 `/api/tools{path:path}` 代理匹配。

- [ ] **Step 4: 运行全量 Gateway 测试**

Run: `(cd apps/gateway && uv run --locked pytest -q)`
Expected: 全部 PASS（零回归）。

- [ ] **Step 5: Commit**

```bash
git add apps/gateway/
git commit -m "feat(gateway): 新增 Tool 反向代理、试调转发与写确认控制透传"
```

---

### Task 7: `apps/web` Tool Hub 管理页、在线试调、会话工具勾选与写确认交互

**Files:**
- Create: `apps/web/src/tool-hub/types.ts`
- Create: `apps/web/src/tool-hub/ToolFormModal.tsx`（单条 HTTP API 表单/参数 Schema/鉴权脱敏编辑/授权管理）
- Create: `apps/web/src/tool-hub/ToolTestRunPanel.tsx`（在线试调参数表单与状态码/耗时/预览输出）
- Create: `apps/web/src/ToolHub.tsx`（列表筛选、启停开关、详情与试调工作区）
- Modify: `apps/web/src/api/client.ts`（扩展 `Execution` 类型含 `pending_confirmation`，封装 `/api/tools*` 与确认控制请求）
- Modify: `apps/web/src/main.tsx`（顶栏三态切换 `chat`/`skills`/`tools`；发送栏显式勾选 Tool 胶囊；执行区与右侧检查台写操作 `paused` 确认卡片）
- Modify: `apps/web/src/styles.css`（严格遵循 `apps/web/DESIGN.md`：零 `box-shadow`、`#faf9f5`/`#f5f4ed`/`#141413` 阶梯、`28px` 顶栏胶囊、`1px` 细线分割）
- Test: `apps/web/tests/tool-hub.test.ts`

**Interfaces:**
- Consumes: Task 6 的 Gateway `/api/tools*`、`/api/sessions/*/messages` 与 `/api/executions/*/controls` 接口。
- Produces: 完整 Web 前端 Tool 管理、试调、勾选与写确认 UI。

- [ ] **Step 1: 编写失败测试 `apps/web/tests/tool-hub.test.ts`**

覆盖 T13 核心状态与构造逻辑：
- `test_build_tool_schema_and_bindings_from_form_rows`：可视化参数行正确生成 `parameters_schema_json` 与 `param_bindings_json`；`GET` 不生成 `body` 绑定。
- `test_patch_payload_omits_unchanged_masked_auth_keys`：编辑态未改动脱敏占位符的鉴权键时不覆盖原凭据。
- `test_execution_state_formats_authorized_tools_and_confirmation_payload`：勾选工具正确序列化为 `tool:<tool_id>`；批准/拒绝动作生成正确 `confirm_operation_id` 与 `confirm_decision`。

- [ ] **Step 2: 运行前端测试确认失败**

Run: `(cd apps/web && npm test)`
Expected: FAIL（`src/tool-hub/types` 未定义）。

- [ ] **Step 3: 实现 Tool Hub 组件、主工作台勾选与写确认交互及 `DESIGN.md` 样式**

核对 `styles.css` 新增规则不包含任何 `box-shadow` 或额外彩色主色按钮。

- [ ] **Step 4: 运行 TypeScript 编译、Vite 构建与 Vitest 单测**

Run: `(cd apps/web && npm run build && npm test)`
Expected: `tsc --noEmit`、`vite build` 与全部 Vitest 用例 PASS。

- [ ] **Step 5: Commit**

```bash
git add apps/web/
git commit -m "feat(web): 新增 Tool Hub 管理与试调页、会话工具勾选及写确认交互"
```

---

### Task 8: 全栈联调回归验收与文档同步

**Files:**
- Modify: `README.md`、`services/skill-hub/README.md`、`services/agent-worker/README.md`、`apps/gateway/README.md`（同步 Tool Hub 能力、配置与试调说明）
- Modify: `services/agent-worker/docs/roadmap.md`（标记“SSRF 目标限制 P1”已于 Tool 注册中心执行器收敛，保留未解决的 `check_operation` 正文校验项）

**Interfaces:**
- Consumes: Task 1–7 全部交付物。

- [ ] **Step 1: 运行全仓库四端自动化测试与前端构建**

Run:
```bash
(cd services/skill-hub && .venv/bin/pytest -q) && \
(cd services/agent-worker && uv run --locked pytest -q) && \
(cd apps/gateway && uv run --locked pytest -q) && \
(cd apps/web && npm run build && npm test)
```
Expected: 四端全部 PASS，零回归。

- [ ] **Step 2: 静态检查红线与样式约束**

Run:
```bash
git diff main -- apps/web/src/styles.css | grep -E '^\+.*box-shadow' && exit 1 || echo "no box-shadow added"
git diff --check
```
Expected: 无新增 `box-shadow`，无空白格式错误。

- [ ] **Step 3: 同步更新各 README 与 `roadmap.md` 并提交**

```bash
git add README.md services/skill-hub/README.md services/agent-worker/README.md apps/gateway/README.md services/agent-worker/docs/roadmap.md
git commit -m "docs: 同步 Tool 注册中心文档与 SSRF 收敛记录"
```
