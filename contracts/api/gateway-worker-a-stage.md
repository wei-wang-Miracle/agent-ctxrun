# Gateway 与 Worker 的 HTTP 契约

Gateway 根据签名会话注入 `X-User-ID`，可配置 `X-Gateway-Token`。Worker 是执行状态、预算、产物及核验证据的权威源。

| 接口 | 请求与响应 |
| --- | --- |
| `POST /v1/executions` | JSON `request_id`、`goal`、`system_prompt`。有文件时追加有序 `input_file_ids`，可选传 `dependencies`、`context_execution_ids`（有序关联前序，最多 32 项，允许 running/paused/ended）、`authorized_tools`（最多 16 项，支持内置能力名及注册中心 `tool:<tool_id>` 格式）、`skills`。`dependencies` 仍要求来源 ended。Worker 创建事务受理关联上下文并进入协调阶段，之后结合关联执行状态处理介入。202 返回 `execution_id`、`state`、`replayed`，同号异内容或引用不可用返回 409。 |
| `GET /v1/executions/{execution_id}` | 200 返回执行状态（`running`/`paused`/`ended`）、结果（`complete`/`incomplete`/`failed`/`canceled`）、步骤预算、`coordination_phase`、`completion_scope`、`superseded_by_execution_id`、当前阶段性汇报摘要 `current_report`（`{phase, title, detail?, step_index, started_at}` 或 `null`）和可选 `artifacts`、`verification`、`pause_reason`、`pending_confirmation`（写操作人工确认脱敏快照，不含鉴权凭据）、`authorized_tools`、`skills`。artifact 项含 `artifact_kind`（`final`/`stage`）及 `is_verified`。不存在或非本人返回 404。 |
| `GET /v1/executions/{execution_id}/events` | 查询参数 `after_seq`（默认 0）与 `limit`（默认 500，上限 1000）。200 返回 `{execution_id, events, last_seq}`，按 `seq` 升序返回脱敏后的持久化阶段汇报与执行轨迹事件（绝不含静态鉴权凭据）。不存在或非本人返回 404。 |
| `GET /v1/executions/{execution_id}/stream` | SSE（`text/event-stream`），支持 `after_seq` 查询参数或 `Last-Event-ID` 请求头断点续传。先补发 `seq > after_seq` 的已落库 `trace_event`（带 `id: <seq>`），再实时推送后续 `trace_event`、瞬时流式帧 `thinking_delta` / `answer_delta`（不落库、无 `id`）与状态变更帧 `execution_state`；每 15 秒发送保活注释，终态追平后关闭。断线后可随时通过 REST 恢复。不存在或非本人返回 404。 |
| `POST /v1/executions/{execution_id}/controls` | JSON `request_id`、`action`（`pause`/`resume`/`cancel`/`correct`/`supplement`）及可选 `text`、`grant_tools`、`revoke_tools`（均支持 `tool:<tool_id>`）、`file_ids`、`skill_version_overrides`、`confirm_operation_id`、`confirm_decision`（`approve`/`reject`，配合 `resume` 提交写确认；`operation_id` 不匹配或重复提交返回 409）。202 返回控制回执 `ControlReceipt`，终态或冲突返回 409，不存在或非本人返回 404。 |
| `GET /v1/executions/{execution_id}/controls/{request_id}` | 200 返回对应控制请求的 `ControlReceipt`。不存在或非本人返回 404。 |
| `POST /v1/files` | 单一 multipart `file`，流式接收，默认上限 64 MiB（超限返回 413）。200 或 201 返回 `file_id`、`filename`、`size_bytes`、`object_key`、`sha256`。 |
| `GET /v1/executions/{execution_id}/artifacts/{artifact_id}/download` | 200 流式返回正式发布的阶段或最终产物，按执行产物清单校验归属。未发布、非本人或产物不存在返回 404。 |
| `POST /v1/tools/{tool_id}/test-run` | JSON `{"arguments": {...}}`。校验 `X-User-ID`，经 `ToolRegistryPort` 拉取定义并复用受 SSRF 白名单约束的 HTTP 执行器发起单次在线试调（绝不回传 `auth_headers`/`auth_query`）。200 返回 `{ok, status_code, elapsed_ms, response_preview, truncated, error_kind, error_message}`；工具不可用返回 403/404/410，参数校验失败返回 422。 |

Gateway 通过 `/openapi.json` 探测文件能力。A1 响应缺少 `artifacts` 和 `verification` 时分别归一化为 `[]` 和 `null`。文件入口缺失返回 501 `worker_capability_unavailable`，上游连接失败返回 502 `worker_unreachable`。
