# Web 与 Gateway 的 HTTP 契约

所有请求同源访问 `/api`。开发态登录签发 HttpOnly、SameSite=Lax 的 `ctxrun_session` Cookie，其余资源请求从 Cookie 派生身份。

| 方法与路径 | 返回 |
| --- | --- |
| `GET /api/system/status` | `mode`、`connected` 和 `capabilities.chat/files/verification`。 |
| `POST /api/auth/dev-login` | 入参 `user_id`，返回当前身份与签名 Cookie。 |
| `GET /api/auth/me` | 已认证身份或 401。 |
| `POST /api/auth/logout` | 清除 Cookie。 |
| `GET /api/sessions` | 当前用户的会话列表。 |
| `POST /api/sessions` | 可选 `title`，返回 201 与 `session_id`。 |
| `GET /api/sessions/{session_id}` | 会话、消息流及执行投影。 |
| `POST /api/sessions/{session_id}/messages` | `request_id`、`goal` 及可选 `system_prompt`、`input_file_ids`、`dependencies`、`authorized_tools`（支持内置能力及 `tool:<tool_id>` 格式，上限 16 项）、`skills`。Gateway 按会话顺序自动构建关联上下文，不接受客户端传入 `context_execution_ids`。返回 202、`execution_id`（字符串或 `null`）、`state`、`replayed`。当前序消息仍待投递时，返回 `execution_id: null`、`state: "pending"`、`replayed: true`，表示本条消息已持久化并等待按序补发。客户端保留现有执行焦点，并将其显示为待投递状态。同号异内容或跨会话重用返回 409。 |
| `GET /api/executions/{execution_id}` | [执行响应](../schemas/execution.schema.json)。运行时同步上游，终态持久化，包含协调阶段、完成范围、接棒关系、当前阶段性汇报 `current_report`、写确认摘要 `pending_confirmation` 及阶段/最终产物元数据。 |
| `GET /api/executions/{execution_id}/events` | 校验用户归属后透传 Worker 轨迹查询，支持 `after_seq` 与 `limit`，返回 `{execution_id, events, last_seq}`，用于阶段性汇报与检查台时间线回放。 |
| `GET /api/executions/{execution_id}/stream` | 校验用户归属后透明流式代理 Worker SSE（`text/event-stream`），支持 `after_seq` 与 `Last-Event-ID` 断点续传，实时推送阶段汇报、轨迹事件、流式正文/思考增量与执行状态变化。 |
| `POST /api/executions/{execution_id}/controls` | JSON `request_id`、`action`（`pause`/`resume`/`cancel`/`correct`/`supplement`）及可选 `text`、`grant_tools`、`revoke_tools`、`file_ids`、`skill_version_overrides`、`confirm_operation_id`、`confirm_decision`（`approve`/`reject`）。透传 Worker 控制回执。 |
| `POST /api/files` | multipart `file`，返回文件元数据，默认单件上限 64 MiB（超限返回 413）。 |
| `GET /api/executions/{execution_id}/artifacts/{artifact_id}/download` | 按执行的正式产物清单授权下载阶段或最终产物，包含已提交阶段快照中的产物。 |
| `ALL /api/tools*`（不含 `/test-run`） | 反向代理至 `services/capability-hub` 的 `/tools*`（见 [Tool Hub 契约](tool-hub.md)），剥离浏览器伪造 `X-User-Id` 并注入已验签用户身份与服务令牌（`CAPABILITY_HUB_TOKEN`，兼容回退旧 `SKILL_HUB_TOKEN`），响应强制脱敏。 |
| `POST /api/tools/{tool_id}/test-run` | JSON `{"arguments": {...}}`，验签 Cookie 后转发至 Worker `POST /v1/tools/{tool_id}/test-run`（`mock` 模式返回确定性模拟试调结果）。 |
| `ALL /api/groups/{group_id}/tool-grants*` | 随 `/api/groups*` 反向代理至 `services/capability-hub`，管理群组 Tool 授权与审批（见 [Tool Hub 契约](tool-hub.md)）。 |

不存在及跨用户访问统一返回 404。错误响应以 `detail` 提供错误码或参数校验详情。文件能力未开启返回 501。

会话详情中每条消息的 `attachments` 保存提交时的有序上传回执快照。文件标识须来自当前用户的 Gateway 上传记录。
