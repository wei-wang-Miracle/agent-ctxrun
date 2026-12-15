# Skill Hub 独立服务与网关接口契约

本文档定义 `apps/gateway`（面向浏览器/可信业务入口）与宿主服务 `services/capability-hub`（Capability Hub 独立服务，统一承载 Skill 技能市场、HTTP API Tool 注册中心与群组授权）之间面向 **Skill 编目、不可变版本管理与群组分发** 能力的 HTTP 接口与错误语义契约。

- 宿主服务为 `services/capability-hub`（默认 `http://127.0.0.1:8012`，契约文件保留 `contracts/api/skill-hub.md` 命名不变），同时支撑 `apps/gateway` 的管理/UI 代理与 `services/agent-worker` 在显式启用时的授权拉包与版本锁定。
- **存储复用策略不变**：复用现有 PostgreSQL 实例的 `ctxrun` 数据库（表名统一使用 `skill_*` 职能前缀）与现有 MinIO 实例的 `agent-worker` 桶（对象键统一使用可配置前缀隔离，新对象默认 `capability-hub/`，历史已入库对象按数据库记录的完整 `object_key` 如 `skill-hub/` 读取）。
- **环境变量向后兼容**：服务与调用方优先读取 `CAPABILITY_HUB_*`（如 `CAPABILITY_HUB_TOKEN`），未设置时自动兼容回退旧 `SKILL_HUB_*`（如 `SKILL_HUB_TOKEN`）。

## 1. 认证与身份透传

- 浏览器仅通过同源 `apps/gateway` 访问 `/api/skills*` 与 `/api/groups*`，身份来源于已验签的 `ctxrun_session` HttpOnly Cookie，浏览器手写 `X-User-Id` 无效。
- Gateway（及按契约拉包的 Worker）向独立宿主服务 `services/capability-hub`（默认 `http://127.0.0.1:8012`）转发或发起请求时，必须携带：
  - `Authorization: Bearer <CAPABILITY_HUB_TOKEN>`（环境变量优先读取 `CAPABILITY_HUB_TOKEN`，未设置时兼容回退旧 `SKILL_HUB_TOKEN`）
  - `X-User-Id: <已验签 user_id>`（格式校验 `^[a-zA-Z0-9_-]{1,64}$`）
- 除 `GET /health` 外，Capability Hub 对缺少或错误服务令牌、`X-User-Id` 非法的请求统一返回 `401`。

## 2. 统一可见性与权限模型

每个 Skill 具有固定归属作者（`owner_user_id`）和整包生效的可见性级别（`visibility`）：

| 可见性 | 市场列表 / 详情目录 | 文件预览 / ZIP 下载 | 适用场景 |
| --- | --- | --- | --- |
| `public` | 所有登录用户可见 | 所有登录用户可预览与下载可用版本 | 团队公开共享技能 |
| `protected` | 所有登录用户可见（可申请或展示需要授权） | 作者、个人直授账号（`skill_user_grants`）、已通过群组授权（`skill_group_grants`）的群组成员 | 内部受控发布技能 |
| `private` | 仅作者可见（其他用户 404 不可感知） | 仅作者 | 个人草稿与私有技能 |

## 3. 技能核心端点

| 方法与路径 | 说明 | 关键参数 / 请求与响应语义 |
| --- | --- | --- |
| `GET /health` | 健康检查 | 返回数据库、MinIO 连通状态与服务版本 |
| `GET /skills` | 技能目录检索与个人列表 | 支持 `page`、`page_size`、`scope`（`market`/`mine`/`starred`/`liked`/`group`）、`group_id`、`category_id`、`search_keyword`、`tags`、`tags_match`（`all`/`any`）、`order_by`（`hot_score`/`update_time`/`install_count`/`like_count`/`star_count`/`create_time`）、`desc`、`visibility` |
| `GET /skills/categories` | 分类列表与可见计数 | 返回当前用户可见 Skill 的动态分类及数量统计（兼容预设分类并支持创建者自定义分类） |
| `GET /skills/tags` | 标签候选 | 支持 `keyword`、`limit`，返回按使用频次排序的标签及数量 |
| `POST /skills` | 发布技能或新版本 | `multipart/form-data`：`file`（`.zip` ≤ 16 MiB）、`version`（`x.y.z`）、可选 `display_name`、`short_desc`、`category_id`、`tags`、`visibility`、`changelog`、`force`；可选请求头 `X-Checksum-SHA256`。同作者同名同版本同摘要幂等返回，内容变化且未 `force` 返回 `409` |
| `GET /skills/{skill_id}` | 技能详情 | 返回元信息、全部可见版本明细、当前版本 `skill_markdown` / `readme_markdown` 与互动状态 |
| `PATCH /skills/{skill_id}` | 修改技能元信息与可见性 | 仅作者可改 `display_name`、`short_desc`、`category_id`、`tags`、`visibility` |
| `GET /skills/{skill_id}/versions/{version}/files` | 在线浏览 ZIP 包文件树与文本内容 | 从 MinIO 读取并执行流式安全上限校验；支持 `?path=` 获取单文件文本内容 |
| `PATCH /skills/{skill_id}/versions/{version}` | 上下线版本 | 仅作者提交 `{"is_available": true|false}` |
| `DELETE /skills/{skill_id}/versions/{version}` | 删除指定版本或全部 | `version=all` 删除整个技能；删除当前唯一或最新版本后自动重算 `latest_version` |
| `GET /skills/{skill_id}/versions/{version}/download` | 安全下载可用版本 | 校验可见性与授权（未授权 403、私有他人 404、已下线 410），校验字节长度与 `sha256`，记录 `skill_fetch_records` 并刷新 `install_count` / `hot_score`，返回 ZIP 与 `X-Skill-Sha256` |
| `POST /skills/{skill_id}/view` | 浏览计数 | 记录有效可见资产浏览次数并更新热度 |
| `POST /skills/{skill_id}/interact` | 点赞与收藏切换 | Body `{"action_type": "like" | "star"}`，返回最新 `is_liked`、`is_starred` 与计数 |
| `GET /skills/{skill_id}/grants` | 查询个人直授名单 | 仅作者查看 |
| `PUT /skills/{skill_id}/grants/{grantee_user_id}` | 授予个人下载权 | 仅作者操作，支持幂等重试 |
| `DELETE /skills/{skill_id}/grants/{grantee_user_id}` | 撤销个人下载权 | 仅作者操作，支持幂等重试 |

## 4. 群组协作端点

| 方法与路径 | 说明 |
| --- | --- |
| `POST /groups` | 创建群组（`name`、`description`、`visibility`: `listed` / `private`） |
| `GET /groups/my` | 查询我创建或加入的群组列表 |
| `GET /groups/discover` | 发现可申请加入的公开（`listed`）群组 |
| `GET /groups/grantable-skills` | 查询当前用户可授权给指定群组的技能清单 |
| `GET /groups/{group_id}` | 获取群组详情（包含成员数、技能数与当前用户角色/申请状态） |
| `PATCH /groups/{group_id}` | 群主修改群名称、描述或可见性 |
| `DELETE /groups/{group_id}` | 群主解散群组（级联应用层清理成员、申请与授权记录） |
| `GET /groups/{group_id}/members` | 群成员查看成员列表 |
| `PUT /groups/{group_id}/members` | 群主添加或更新群成员角色（`owner`/`member`） |
| `DELETE /groups/{group_id}/members/{member_user_id}` | 群主移除成员或成员主动退群（最后一名群主不可退群） |
| `POST /groups/{group_id}/join-requests` | 申请加入公开群组 |
| `GET /groups/{group_id}/join-requests` | 群主查看入群申请 |
| `POST /groups/{group_id}/join-requests/{request_id}/decision` | 群主审批入群申请（`approved` / `rejected`） |
| `GET /groups/{group_id}/grants` | 群成员查看群内授权技能（群主可按状态筛选待审批请求） |
| `POST /groups/{group_id}/grants` | Skill 作者将技能授权给指定群组（群主自授直接生效，非群主提交为 `pending` 待群主审批） |
| `POST /groups/{group_id}/grants/{skill_id}/decision` | 群主审批群组技能授权（`approved` / `rejected`） |
| `DELETE /groups/{group_id}/grants/{skill_id}` | 群主或 Skill 作者撤销群组技能授权 |
