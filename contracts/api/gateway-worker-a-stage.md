# Gateway 与 Worker 的 HTTP 契约

Gateway 根据签名会话注入 `X-User-ID`，可配置 `X-Gateway-Token`。Worker 是执行状态、预算、产物及核验证据的权威源。

| 接口 | 请求与响应 |
| --- | --- |
| `POST /v1/executions` | JSON `request_id`、`goal`、`system_prompt`。有文件时追加有序 `input_file_ids`，阶段 C 可选传 `dependencies`、`authorized_tools`、`skills`。202 返回 `execution_id`、`state`、`replayed`，同号异内容或依赖不可用 409。 |
| `GET /v1/executions/{execution_id}` | 200 返回执行状态（`running`/`paused`/`ended`）、结果（`complete`/`incomplete`/`failed`/`canceled`）、步骤预算和可选 `artifacts`、`verification`、`pause_reason`、`authorized_tools`、`skills`。不存在或非本人返回 404。 |
| `POST /v1/executions/{execution_id}/controls` | JSON `request_id`、`action`（`pause`/`resume`/`cancel`/`correct`/`supplement`）及可选 `text`、`grant_tools`、`revoke_tools`、`file_ids`、`skill_version_overrides`。202 返回控制回执 `ControlReceipt`，终态或冲突返回 409，不存在或非本人返回 404。 |
| `GET /v1/executions/{execution_id}/controls/{request_id}` | 200 返回对应控制请求的 `ControlReceipt`。不存在或非本人返回 404。 |
| `POST /v1/files` | 单一 multipart `file`，流式接收，默认上限 64 MiB（超限返回 413）。200 或 201 返回 `file_id`、`filename`、`size_bytes`、`object_key`、`sha256`。 |
| `GET /v1/executions/{execution_id}/artifacts/{artifact_id}/download` | 200 流式返回已发布的产物。未完成、非本人或产物不存在返回 404。 |

Gateway 通过 `/openapi.json` 探测文件能力。A1 响应缺少 `artifacts` 和 `verification` 时分别归一化为 `[]` 和 `null`。文件入口缺失返回 501 `worker_capability_unavailable`，上游连接失败返回 502 `worker_unreachable`。
