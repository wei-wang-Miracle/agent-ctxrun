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
| `POST /api/sessions/{session_id}/messages` | `request_id`、`goal` 及可选 `system_prompt`、`input_file_ids`。返回 202、`execution_id`、`state`、`replayed`。同号异内容或跨会话重用返回 409。 |
| `GET /api/executions/{execution_id}` | [执行响应](../schemas/execution.schema.json)。运行时同步上游，终态持久化。 |
| `POST /api/files` | multipart `file`，返回文件元数据，单件上限 256 KiB。 |
| `GET /api/executions/{execution_id}/artifacts/{artifact_id}/download` | 已完成产物的字节流。 |

不存在及跨用户访问统一返回 404。错误响应以 `detail` 提供错误码或参数校验详情。文件能力未开启返回 501。

会话详情中每条消息的 `attachments` 保存提交时的有序上传回执快照。文件标识须来自当前用户的 Gateway 上传记录。
