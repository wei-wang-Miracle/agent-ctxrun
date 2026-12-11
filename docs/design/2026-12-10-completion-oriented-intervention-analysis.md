# 用户消息介入与“导向完成”分析报告（架构收敛修订版）

记录日期为 2026 年 12 月 10 日。

报告状态为代码扫描与架构决策收敛后的设计基线，作为正式规格说明（Spec）与分步实施计划（Plan）的输入依据。

代码基线为 `f755f77`，扫描分支为 `feat/code-reading-guide`。本修订版已纳入关于 **`agent-worker` 无会话边界、Worker 内置意图判定、`execution` 单一对外一等公民、单向不可变接力以及保留并适配 `/v1/executions/{id}/controls` 确定性控制入口** 的评审结论。

## 1. 背景、核心定位与目标

用户在日志分析任务运行期间发送“进行阶段性交付”，系统创建第二个 `execution`。第一项任务继续运行，第二项任务进入缺少前序附件和工作成果的新执行环境，界面焦点切换后第一项任务的进度也变得难以观察。

本次改造遵循以下核心定义与架构边界：

> 从接收到用户消息的那一刻起，系统结合关联任务当前真实状态判定用户意图，执行相应控制与现场交接，继承已有进展，最终把这次委托推进到有事实依据的完成结果。

1. **`execution` 是 `agent-worker` 对外唯一的一等公民**：每一次向 Worker 发起的用户消息委托都对应一笔独立的 `execution`（一次面向完成的受托履约单元），不在 Worker 对外暴露第二套独立的介入主键或平行状态机。
2. **`agent-worker` 不做会话管理**：会话（`session_id`）、消息顺序（`session_seq`）及会话关联前序列表的维护归属 `apps/gateway`。需要历史关联上下文时，由调用方将有序的候选关联前序标识（`context_execution_ids`）作为外部参数传入 `POST /v1/executions`。
3. **意图判定位于 `agent-worker` 内部**：只有 Worker 握有真实的在途工具动作、工作区文件现场、步数消耗与阻塞原因。新 `execution` 在同一租约生命周期内分**前置协调阶段（`coordinating`）→ 业务执行图阶段（`executing`）**两阶段推进。
4. **单向不可变接力（消除僵尸 `paused` 与双头脑裂）**：任何处于 `running` 或 `paused` 的前序执行，一旦被后继新 `execution` 接棒继续推进或修改方向，在交出不可变阶段快照的同一事务中原子收口为 `ended / incomplete`（记录接棒关系 `superseded_by_execution_id`），绝不留在 `paused` 形成僵尸任务或原地双头复活。
5. **保留并适配显式 `/v1/executions/{id}/controls`**：按钮明确发起的确定性状态控制（如对当前存活执行点击暂停、取消、在未被后继接棒前恢复或变更授权）无需模型判意图，直接作用于目标 `execution`，底层共用同一套协作式安全停点与阶段快照机制；一旦该执行已被后继接棒转入 `ended / incomplete`，既有终态门禁（`HTTP 409`）天然互斥拦截。

## 2. 结论摘要

1. 根因涉及消息可靠投递、派发与交接门禁混用、阶段成果持久化、依赖上下文装配与按完成范围核验之间的协调缺口。
2. 当前代码已具备租约、`epoch`、`intent_version`、控制指令、工作区归档、MinIO 上传保护校验和依赖分片读取，具备增量演进基础。
3. Gateway 先在本地短事务持久化消息、请求摘要与会话序号（`session_seq`），再幂等调用 Worker `POST /v1/executions`（传入 `context_execution_ids`）；Worker 在创建短事务中原子建立新 `execution` 并对活跃关联前序施加绑定新执行的**可逆派发屏障**。
4. 控制完成与现场交接采用两级权限门禁：屏障生效后立即阻断前序的新模型/新工具业务派发，同时在有界排空宽限期（Drain Window，期间持续续租）内允许已登记在途动作写回真实结果并提交冻结的阶段快照。
5. 阶段快照（`exec_stage_snapshots`）拥有不可变清单、上传保护与独立 GC 引用生命周期，支撑 `paused`、`incomplete`、`canceled`、`failed` 状态下查看/下载阶段产物，以及后继 `execution` 继承消费。
6. 单向接力与 `completion_scope`（`goal_delivery` / `stage_delivery` / `control_action`）配合：Gateway 默认回溯至最近一次 `completion_scope == "goal_delivery"` 且 `outcome == "complete"` 的边界组装 `context_execution_ids`；阶段总结的 `complete` 不会截断原始未完目标与附件。
7. 收敛为“扩展 `POST /v1/executions` + 同执行两阶段推进”后，预计最小纵向闭环为 **7～10 人日**，完整改造（含 `/controls` 适配、双库迁移、Web 呈现与全竞态验收）为 **15～19 人日**。

## 3. 现有代码事实

以下路径相对于仓库根目录，行号对应扫描基线 `f755f77`。

| 环节 | 实现位置 | 已确认行为与影响 |
| --- | --- | --- |
| Web 发送消息 | `apps/web/src/main.tsx`，236 行起 | 提交目标和本次附件，随后切换焦点到新 `execution`，缺少前序状态联动与显式按钮控制面板 |
| Web 状态同步 | `apps/web/src/main.tsx`，152 行起 | 向 Gateway 同步的执行仅覆盖 `running`，`paused` 执行被后继接棒或产出阶段文件后的状态变化存在可见性缺口 |
| Gateway 消息入口 | `apps/gateway/src/application/chat.py`，24 行起 | 先调用 `worker.create` 再写本地 `chat_executions`/`chat_messages`，崩溃窗口可能丢本地记录，且未自动携带 `context_execution_ids` |
| Gateway 路由与下载 | `apps/gateway/src/api/routes.py`，109、150 行起 | 未暴露 `/controls` 透传；产物下载硬编码要求 `state == "ended"` 且 `outcome == "complete"`，阶段产物无法下载 |
| 控制监督 | `services/agent-worker/src/application/execution.py`，48 行起 | 发现 `pending_control` 后立即 `work.cancel()` 取消执行协程，随后直接 `apply_control`，未留出在途收束与工作区快照上传窗口 |
| 控制受理与应用 | `services/agent-worker/src/adapters/persistence/execution_repository.py`，862、957 行起 | 立即递增 `intent_version` 并写 `pending_control`；应用 `correct`/`supplement`/`cancel` 时调用 `_clear_file_recovery` 清空恢复记录，并将 `started` 工具统一标为 `unknown` |
| 工具结果与恢复保存 | 同上，737、827、844 行起 | `_lock_tool_authority` 要求 `epoch`、`intent_version`、租约有效且 `pending_control IS NULL`，导致控制受理后旧执行无法登记已返回工具或保存最新现场 |
| 跨执行依赖校验 | 同上，1262 行起 | `resolve_dependencies` 要求来源须存在、归当前用户且 `state == ended`；不接受运行中/暂停中的前序交接引用 |
| 依赖材料装配 | `services/agent-worker/src/application/agent_execution.py`，189、288 行起 | 仅读取已核验分片或单一最终 `artifact_manifest`，答复摘要截断前 300 字符；所有输入与依赖通过 `store.get_bytes` 全量读入内存，缺少原始附件继承与大工作区体积保护 |
| 终态提交 | `services/agent-worker/src/adapters/persistence/execution_repository.py`，1149、1174 行起 | 进入 `ended` 时一律 `_clear_file_recovery`，连带清除了 `incomplete` 的工作区恢复引用 |
| 产物发布 | `services/agent-worker/src/adapters/inbound/files.py`，112 行起 | `describe_files` 严格要求 `execution.outcome == ExecutionOutcome.COMPLETE`，阶段成果缺少独立描述与下载路径 |
| 通用完成门禁 | `services/agent-worker/src/application/agent_execution.py`，494 行起 | 非空文本即可满足通用 `delivery_present` 检查，尚缺针对控制操作、阶段交付、目标交付的差异化事实核验 |
| 进程内并发触发 | `services/agent-worker/src/adapters/runtime/in_process_trigger.py`，20 行起 | 单一 `Semaphore(max_concurrent)` 控制全部执行；若活跃沙箱任务占满槽位，新到达的协调型 `execution` 会排队死锁 |
| 对象回收 | `services/agent-worker/src/adapters/persistence/execution_repository.py`，441 行起 | 引用集覆盖上传输入、`recovery_record`、分片和最终 `artifact_manifest`，新增阶段快照表需纳入同一引用集合 |

### 3.1 `dependencies` 与 `context_execution_ids` 的契约区分

- **`dependencies`（既有显式静态依赖）**：维持“来源必须已处于 `state == ended`”的严格契约（四种 `outcome` 均可），任一来源未结束即在创建时返回 `409` 拒绝，保障既有 API 调用方与手工依赖行为零破坏。
- **`context_execution_ids`（外部传入的关联前序上下文链）**：面向自然语言连续委托场景，允许包含 `ended`、`paused`、`running` 的本用户有序前序执行标识。Worker 在内部完成屏障施加、意图裁决与阶段快照交接后，将实际采纳的固定快照绑定至本次执行。

### 3.2 本地复现结果

通过临时 SQLite 数据库直接调用现有仓储，已实证复现以下三个断层：

| 操作 | 现有代码实际结果 |
| --- | --- |
| 控制受理前保存恢复记录 | 成功 |
| 控制受理后，旧 `ExecutionSnapshot` 保存最新恢复记录 | 返回 `False`（被 `_lock_tool_authority` 拦截） |
| 控制受理后登记已开始工具的成功返回，再应用控制 | `finish_tool_action` 被静默丢弃，动作最终被标为 `unknown` |
| 保存恢复记录后提交 `ended / incomplete` | 提交成功，`recovery_record` 随后被置为 `null` |

## 4. 根因分析

### 4.1 入口缺少“先落账本后转发”与上下文链传递

Gateway 目前先调 Worker 创建再落本地库，且未将当前会话未完结的上下文执行链传给 Worker，导致新 `execution` 被当作孤立任务启动。

### 4.2 派发阻断门禁与收尾交接门禁混用

递增 `intent_version` / 设置 `pending_control` 能阻止旧推理继续派发新动作或交卷，但共用同一把锁也剥夺了执行协程在安全停点“登记刚返回的在途动作”和“打包上传冻结现场”的权限。

### 4.3 执行内恢复记录与跨执行阶段快照生命周期未分离

`recovery_record` 只面向单次执行内部崩溃重启设计；终态即清空的规则加上 `files.py` 仅放行 `complete` 产物的限制，使 `paused` 与 `incomplete` 缺乏跨执行稳定可读的阶段快照。

### 4.4 完成范围与前序状态收口缺少闭合定义

一方面，“暂停确认”、“阶段总结”与“最终目标交付”具有不同的完成判据，阶段总结 `complete` 不能截断原任务的未完目标；另一方面，若后继新 `execution` 接替推进后仍让前序停留在 `paused`，会制造“僵尸 `paused`”、诱发双头脑裂并阻碍 GC 回收。

### 4.5 单一并发闸门与界面焦点切换放大了阻塞与断层

进程内单一 `Semaphore` 会让满载的长耗时执行阻塞新介入执行的协调启动；前端切换焦点且不轮询非 `running` 执行的后续状态收口，掩盖了前序任务的真实归宿。

## 5. 改造目标与可验证完成条件

| 编号 | 目标 | 可验证完成条件 |
| --- | --- | --- |
| G1 | 可靠受理与无会话传递 | Gateway 先落本地账本与 `session_seq` 再幂等转发 `context_execution_ids`；同号重放幂等，重启后待派发请求自动补发 |
| G2 | 可逆屏障与防饿死调度 | Worker 受理事务原子挂上绑定新 `execution` 租约的可逆屏障；协调阶段使用独立并发槽位，不被满载业务沙箱阻塞 |
| G3 | Worker 内置状态感知意图判定 | 结合前序真实状态、阶段成果与未完待办产出结构化意图，持久化判定版本，并在判定超时/取消/失败时自动解除前序屏障 |
| G4 | 协作式安全交接与快照固化 | 宽限期内续租等待单步收束，按交接权限登记在途真实回执，上传 MinIO 读回校验并提交 `exec_stage_snapshots` 后才确认保存完成 |
| G5 | 单向接力与 `/controls` 无冲突适配 | 后继接棒推进时前序原子收口为 `ended / incomplete`（零僵尸 `paused`）；显式 `/controls` 按钮共用安全停点底座并受终态门禁互斥保护 |
| G6 | 累计上下文与大工作区安全继承 | 后继取得原附件、固定阶段快照、已完成证据与未完待办；具备工作区归档体积上限保护，严格区分已核验分片与未核验工作区半成品 |
| G7 | 按 `completion_scope` 独立核验 | `control_action`、`stage_delivery`、`goal_delivery` 分别由服务侧核验对应事实证据，阶段产物在 `paused`/`incomplete`/`complete` 均可下载 |
| G8 | 连续介入与竞态可恢复 | 连续多条消息或协调中途取消均有确定处置结果与状态归宿，前序完成与新介入并发时按事务顺序唯一裁决 |
| G9 | 展示完整状态且兼容既有入口 | Web 清晰展示协调阶段、完成范围、接棒关系与阶段下载；不传 `context_execution_ids` 的独立执行与手工 `dependencies` 100% 回归通过 |

## 6. 职责划分与选定架构方案（做法一）

### 6.1 组件职责边界

| 组件 | 核心职责 | 严格不管什么 |
| --- | --- | --- |
| **Gateway** | 用户认证、会话归属、`session_seq` 顺序、先落库后可靠转发、按最近一次 `goal_delivery + complete` 边界组装 `context_execution_ids`、透传显式 `/controls` 按钮与阶段产物下载流 | 不跑模型做意图判定，不跑沙箱，不直连 Worker 数据库或 MinIO |
| **Worker** | 唯一一等公民 `execution` 管理；创建时原子挂可逆屏障；同租约两阶段推进（前置协调判意图与交接 → 业务图执行）；适配 `/controls` 安全停点；按 `completion_scope` 独立核验 | **不管理会话**，不存 `session_id` / `session_seq`，不主动猜测未传入的执行归属 |
| **MinIO** | 保存不可变输入附件、分片、阶段快照归档/阶段文件与最终交付产物 | 不直接向浏览器暴露预签名直链 |
| **Web** | 按对话流展示每笔 `execution` 的协调/执行进度、前后继接棒关系、显式暂停/取消/恢复按钮及阶段/最终产物下载（严格遵循 `apps/web/DESIGN.md`） | 不拼接 `user_id`，不绕过 Gateway 直连后端服务 |

### 6.2 架构做法比选与裁决

评审对比了三种工程做法：
- **做法一（选定）：扩展 `POST /v1/executions` + 同执行两阶段推进（前置协调阶段 → 业务图阶段）**。不新增平行创建端点，新 `execution` 在同一套 `run_with_lease` 租约心跳保护下先跑协调阶段（使用独立轻量协调槽位），完成意图判定与前序快照交接后无缝切入业务图或直接完成控制回执。全系统只有一套租约、心跳、取消与补扫底座。
- **做法二（放弃）：独立后台协调器（`InterventionCoordinator`）**。需在多实例 PostgreSQL 下额外维护第二套分布式租约、续期与跨协调器取消打断机制，架构重复且易出竞态死角。
- **做法三（放弃）：无屏障“先统一暂停打快照、再判意图分流”**。对无关独立新任务或“不停机看一眼阶段总结”也会强行停掉长耗时沙箱打包上传再冷启动，无谓打断开销过大。

### 6.3 两个明确的持久化时刻

1. **Gateway 本地落库时刻**：分配 `session_seq` 并写入 `dispatch_state = pending`，代表用户消息已可靠受理，进程重启或网络闪断均可按同一 `request_id` 幂等补发。
2. **Worker 创建事务提交时刻**：创建 `E_new`（`coordination_phase = pending_intent`）并对关联活跃前序写入带到期时间的 `barrier_by_execution_id = E_new`，代表派发屏障正式生效，前序下一步业务模型/工具派发立即受阻。

## 7. 同执行两阶段推进与单向接力状态机

```mermaid
flowchart TD
    A["Gateway 持久化消息与 session_seq"] --> B["调用 POST /v1/executions (携带 context_execution_ids)"]
    B --> C["Worker 短事务创建 E_new 并对活跃前序挂可逆屏障"]
    C --> D["协调槽位领取 E_new (run_with_lease 续租)"]
    D --> E["结合前序真实状态与快照摘要判定意图"]
    E --> F{"意图分支裁决"}
    F -->|"独立新任务"| G["解除前序屏障(无损继续 running) → E_new 切入业务槽位独立执行"]
    F -->|"阶段汇报且原任务不停(前序在跑)"| H["前序安全点固化快照后解障继续 running → E_new 读快照产出阶段交付并 complete"]
    F -->|"仅暂停 / 阶段交付并挂起"| I["前序安全点固化快照转 paused → E_new 产出回执/阶段总结并 complete"]
    F -->|"继续 / 改向补充 / 补权续跑"| J["前序(running或paused)固化/交出快照并原子收口为 ended/incomplete → E_new 继承快照切入业务槽位推进"]
    F -->|"停止 / 取消"| K["前序收束动作转 ended/canceled → E_new 产出取消确认并 complete"]
```

### 7.1 单向 DAG 状态转移与 `/controls` 协同规则

设关联前序为 `E1`，新委托执行为 `E2`：

| 触发途径与判定意图 | `E1` 状态迁移 | `E2` 行为与终态（`completion_scope`） |
| --- | --- | --- |
| 新消息：仅暂停 | `running → paused`（固化阶段快照） | 输出暂停确认与已保存范围 → `ended / complete`（`control_action`） |
| 新消息：阶段性交付（默认挂起原任务） | `running → paused`（固化阶段快照）；若已 `paused` 保持 `paused` | 读取固定快照生成阶段结论/文件 → `ended / complete`（`stage_delivery`） |
| 新消息：阶段汇报且明确要求原任务继续 | 若 `E1` 为 `running`：安全点固化只读快照后解障继续 `running`；若 `E1` 已 `paused`：按接棒处理（转 `ended / incomplete`） | 若 `E1` 继续跑：`E2` 读快照交付阶段报告 → `ended / complete`（`stage_delivery`）；若接棒已暂停 `E1`：先交付阶段摘要再继续完成目标（`goal_delivery`） |
| 新消息：继续 / 修改方向 / 补充要求 / 补权续跑 | `running` 或 `paused` → **`ended / incomplete`**（记录 `superseded_by = E2` 及固定快照） | 继承原附件 + 阶段快照 + 累计未完目标，切入业务图推进 → 终态（`goal_delivery`） |
| 新消息：停止 / 取消 | `running` 或 `paused` → `ended / canceled`（收束在途动作并保留已有快照） | 输出取消回执与在途处置结果 → `ended / complete`（`control_action`） |
| 新消息：实质歧义需澄清 | 若 `E1` 为 `running`：安全点固化快照转 `paused`；若已 `paused` 保持 `paused` | 输出明确澄清问题 → `ended / complete`（`control_action`，保持同一分支最多一个 `paused` 现场） |
| 新消息：独立新任务 | 解除临时屏障，`E1` 无损保持原状态 | 独立执行新目标 → 终态（`goal_delivery`） |
| 显式按钮：`POST /v1/executions/{E1}/controls` | 未被接棒前：直接对 `E1` 执行协作式 `pause` / `cancel` / `resume`；已被接棒（`E1` 已 `ended`）：直接返回 `409` | 不创建 `E2`，立即在 `E1` 上生效并持久化 `ControlReceipt` |

### 7.2 屏障防死锁与意图判定兜底

- **租约联动自动解障**：前序 `E1` 上的 `barrier_by_execution_id` 同时记录 `barrier_expires_at`（与 `E2` 租约对齐）。若 `E2` 在协调阶段模型调用失败（`E2 → ended / failed`）、被用户取消（`E2 → ended / canceled`）或进程崩溃租约过期，`E1` 的屏障自动解除或由补扫清理，绝不将 `E1` 锁死。
- **确定性快筛 + 结构化模型判定**：无活跃/暂停关联前序时直接跳过协调进入 `goal_delivery`；纯短指令（如明确“暂停”、“取消”、“继续”）可经确定性规则结合前序状态直接裁决；其余走单次结构化输出模型调用（消耗计入 `E2.used_model_steps`），返回后再次核对 `E1` 当前状态版本（若 `E1` 在此瞬间已自然 `complete`，自动基于 `E1` 终态快照重算）。

## 8. 协作式交接、两级权限门禁与沙箱边界

### 8.1 屏障与交接期的两级权限门禁

| 操作类型 | 屏障或挂起控制生效后的门禁规则 |
| --- | --- |
| 前序派发新模型推理或新工具调用 | **立即阻断**（`record_model_dispatch` / `begin_tool_action` 返回 `False`，执行图在安全点优雅退出当前步） |
| 已处于 `started` 的在途动作写回真实退出码/结果 | **允许**（核对 `action_id`、`execution_id`、当前持有租约的 `epoch` 有效即可写入 `finished`，不再因 `pending_control` 或屏障静默丢弃） |
| 提交冻结的阶段快照（`exec_stage_snapshots`） | **允许**（核对当前持有租约的 `epoch` 与目标屏障/控制版本后原子落库并确认对象引用） |
| 前序提交旧意图的正常 `complete` 终态 | **阻断**（继续严格核对 `epoch`、`intent_version`、`pending_control IS NULL` 且无未决接管屏障） |

### 8.2 两阶段排空监督顺序（适配 `_supervise`）

1. **排空宽限期（Drain Window，默认 `10s`，配置可调）**：监督器检测到屏障或 `pending_control` 后，**不立即 `work.cancel()`**，而是通知图循环停止下一步派发，并在宽限期内**继续维持租约心跳续期**，等待当前单步工具自然返回、打包工作区归档、登记上传保护、写入 MinIO 并读回校验 SHA-256。
2. **超时强制中断（Hard Cancel）**：仅当在途工具超过宽限期仍未退出时，才调用 `work.cancel()` 强杀受管沙箱进程组，将超时仍未返回的 `started` 动作如实标记为 `unknown`，基于最近一次已确认检查点/工作区生成快照并标注进展缺口。
3. **短事务原子交接**：在同一数据库短事务中写入 `exec_stage_snapshots`、更新前序状态（`paused` / `ended(incomplete)` / `ended(canceled)` / 解障保持 `running`）并更新后继 `E2` 的绑定快照引用，随后释放沙箱并唤醒后继。

### 8.3 阶段快照结构与沙箱读写防 OOM 边界

`exec_stage_snapshots` 以不可变记录保存：
- 来源 `execution_id`、`epoch`、`intent_version`、触发来源与创建时间；
- 原始输入附件引用清单（避免多轮接力后丢失最初上传的日志文件）；
- 工作区归档引用（`workspace_object_key`、`workspace_sha256`、`workspace_size_bytes`）与可单独下载的阶段文件清单（每项显式标记 `is_verified: bool`）；
- 结构化进展摘要（已完成项、未完待办、未知外部动作列表、已锁定 Skill 版本）。

**防 OOM 与核验隔离红线**：
- 工作区归档设置明确大小上限（如默认 `64 MiB`，可配置），超出上限时仅提取符合规则的候选阶段文件并拒绝全量内存打包，防止多轮 `get_bytes` 打爆 Worker 进程内存；
- 后继恢复时：原始附件与前任 `verified=True` 的分片继续以**只读方式**挂载至 `/inputs/`；前任阶段快照中的未核验工作区归档解包至新沙箱可写工作目录供继续加工，**在未通过本次 `verification.py` 服务侧独立核验前，绝不自动获得 `verified=True` 资格**。

## 9. 依赖连续性与按完成范围核验

### 9.1 默认上下文范围与累计上下文

- **Gateway 组装边界**：Gateway 在会话内默认回溯至最近一次 `completion_scope == "goal_delivery"` 且 `outcome == "complete"` 的执行（含其后直至当前的所有同会话执行），按 `session_seq` 有序传入 `context_execution_ids`（上限 32 项，不受手工 `dependencies` 16 项限制）。
- **累计上下文（`cumulative_context_json`）**：每次介入执行持久化继承后的“原始未完业务目标、去重后的原始输入附件引用、最新有效阶段快照 ID 与未完待办摘要”。因此 `E1(日志分析未完 → paused)` → `E2(阶段总结 → ended/complete, scope=stage_delivery)` → `E3(继续)` 时，`E3` 依然能拿到 `E1` 的原始目标、原始日志附件与 `E1` 阶段快照，并把 `E1` 原子收口为 `ended / incomplete`。

### 9.2 按 `completion_scope` 的服务侧完成门禁

| `completion_scope` | 适用意图 | 服务侧必做核验条件（`core/execution.py` + `verification.py`） |
| --- | --- | --- |
| `control_action` | 仅暂停、停止/取消、实质歧义澄清 | 目标前序已实际落库预期状态（`paused` 或 `ended/canceled`），快照/在途动作状态已持久化，回执说明非空 |
| `stage_delivery` | 阶段性交付（挂起或不停机汇报） | 已绑定有效的固定阶段快照版本；若产出阶段文件须通过字节回读完整性校验，且正文/元数据如实标注阶段性质与未完范围 |
| `goal_delivery` | 正常任务、继续完结、修改方向后交付、独立新任务 | 遵守既有目标级必做检查（如 CSV 行数/表头独立核验、产物完整性回读、无未决阻塞项） |

## 10. 连续消息、竞态与故障恢复矩阵

| 并发或故障场景 | 收敛后的确定性处理规则 |
| --- | --- |
| 连续多条消息快速到达 | Gateway 按 `session_seq` 顺序落库转发；后一条 `E3` 可对尚处于协调阶段或执行阶段的 `E2` 及其关联的 `E1` 施加新屏障并接管最新意图 |
| 协调阶段用户点击取消 `E2` | `E2` 走标准 `/controls (cancel)` 进入 `ended / canceled`，同一事务或清理钩子自动释放 `E1` 上的 `barrier_by = E2` |
| `E1` 自然完成与 `E2` 创建同时竞争 | 由 Worker 数据库写锁串行化：`E1` 先提交 `complete` 则不挂屏障，`E2` 协调阶段读取 `E1` 终态成果裁决；`E2` 先挂屏障则拦截 `E1` 旧终态提交，改走安全点快照交接 |
| 工具刚返回与屏障/控制同时发生 | 两级门禁放行已登记 `started` 工具写回 `finished` 退出码，随后在下一步派发前优雅停在安全点 |
| 快照上传 MinIO 期间或之后 Worker 崩溃 | 上传前已登记 `exec_object_upload_protections` 防 GC 误删；重启后补扫按最新已提交快照/检查点幂等恢复交接或执行 |
| 已接棒 `E1 (ended/incomplete)` 收到迟到按钮 `/controls` | `E1` 已处于 `ended`，控制端口直接按终态门禁返回 `HTTP 409`，杜绝旧现场原地复活 |
| Gateway 重启或向 Worker 转发超时 | Gateway 后台/请求路径按本地 `pending` 记录复用同一 `request_id` 重放 `POST /v1/executions`，幂等取回同一 `execution_id` |

## 11. 数据与 API 增量概览

具体字段定义、索引与 HTTP Schema 以配套《设计规格说明（Spec）》为准，核心增量如下：

| 归属服务 | 表或接口 | 核心增量职责 |
| --- | --- | --- |
| Gateway (`chat_*`) | `chat_messages` / `chat_executions`（迁移 v2） | 增加 `session_seq`、请求幂等摘要与 `dispatch_state`（先落库后转发）；投影 `coordination_phase`、`completion_scope`、`superseded_by_execution_id` |
| Gateway API | `/api/sessions/{id}/messages`、`/api/executions/{id}/controls`、`/api/.../download` | 自动组装 `context_execution_ids`；新增显式 `pause/cancel/resume` 按钮透传；放开已固化阶段产物下载 |
| Worker (`exec_*`) | `exec_executions`、`exec_stage_snapshots` | 记录关联前序、协调阶段、完成范围、接棒指向、租约绑定屏障及不可变阶段快照清单（无外键级联，纳入 GC 保护） |
| Worker API | `POST /v1/executions`、`GET /v1/executions/{id}`、`/v1/.../controls`、`/v1/.../download` | 接收可选 `context_execution_ids`；返回协调阶段、完成范围、接棒关系与阶段产物清单；适配 `/controls` 安全停点 |

## 12. 实施顺序与成本预估（按做法一校准）

| 阶段 | 交付内容 | 预估人日 |
| --- | --- | --- |
| 阶段 1：核心状态规则与仓储底座 | `core` 层两级门禁、单向接力与 `completion_scope` 规则；Worker `exec_stage_snapshots` 与屏障/接棒字段迁移（SQLite + PG） | 3～4 |
| 阶段 2：协作式停点、快照固化与 `/controls` 适配 | `_supervise` 排空宽限期与续租、在途工具真实回执保存、MinIO 阶段快照上传校验与 GC 保护、`/controls` 适配及阶段产物下载 | 4～5 |
| 阶段 3：双槽位触发器、内置意图协调与累计上下文接力 | `InProcessExecutionTrigger` 协调/执行双槽位、前置协调阶段意图判定、单向接棒收口 `ended/incomplete`、原附件与工作区安全继承 | 4～5 |
| 阶段 4：Gateway 可靠投递与 Web 状态/阶段成果呈现 | Gateway v2 账本先落库后转发、`context_execution_ids` 组装、`/controls` 透传；Web 轮询收敛、按钮控制、接棒状态与阶段下载（遵循 `DESIGN.md`） | 2～3 |
| 阶段 5：端到端竞态与真实组件回归验收 | 覆盖 A1～A14 验收矩阵（含 Docker、PostgreSQL、MinIO 真实联调及旧入口回归） | 2 |
| **合计** | **完整导向完成介入能力** | **15～19** |

其中**首个纵向闭环**（原任务运行 → 发送“进行阶段性交付”安全挂起并产出可下载阶段结果 → 发送“继续”单向接棒把原执行收口为 `ended/incomplete` 并完成最终交付）预计 **7～10 人日**（含在总工期内）。

## 13. 验收矩阵

| 编号 | 场景 | 必须观察到的结果 |
| --- | --- | --- |
| A1 | 运行中请求阶段性交付（默认挂起） | `E1` 在安全点固化快照转 `paused`；`E2` 继承原附件与阶段材料，产出可下载阶段产物并 `ended / complete`（`stage_delivery`） |
| A2 | 消息要求暂停 vs 按钮点击暂停 | 两种方式均经协作式停点保存阶段快照使 `E1` 进入 `paused`；消息方式额外完成 `E2 (control_action)` 回执 |
| A3 | 阶段交付或暂停后发消息“继续” | `E1` 原子收口为 `ended / incomplete`（`superseded_by = E3`），绝不残留僵尸 `paused`；`E3` 继承原目标、原附件、快照与待办完成最终交付 |
| A4 | 已接棒 `E1` 收到迟到 `/controls` 请求 | 因 `E1` 已 `ended / incomplete`，`/controls` 立即返回 `HTTP 409`，不发生原地复活脑裂 |
| A5 | 运行中要求“阶段汇报且原任务不停” | `E1` 在安全点生成只读快照后解障无损继续 `running`；`E2` 基于该固定快照独立完成阶段汇报 |
| A6 | 连续多条消息（总结 → 改方向 → 停止） | 按 `session_seq` 有序处理，各前序状态唯一收口，每条消息对应的 `execution` 均有明确终态与处置说明 |
| A7 | 前序自然 `complete` 与新介入并发竞争 | 数据库事务串行裁决，仅产生单一权威事实，`E2` 基于 `E1` 真实终态或交接快照推进 |
| A8 | 工具刚返回瞬间收到屏障或按钮控制 | 已登记 `started` 的完成工具成功写回 `finished` 退出码，不被误标为 `unknown` |
| A9 | 快照上传中途失败、超时或进程崩溃 | 在途对象受上传保护；超时触发强杀并如实标注未知动作；崩溃重启后按最后已提交快照恢复且屏障不死锁 |
| A10 | 协调阶段取消 `E2` 或意图判定失败 | `E2` 进入 `ended`（`canceled` / `failed`），`E1` 上的临时屏障立即自动解除，协调槽位不被业务槽位阻塞 |
| A11 | Gateway 转发超时重试与进程重启补发 | 本地 `session_seq` 稳定，按同一 `request_id` 重放 `POST /v1/executions` 幂等返回同一 `execution_id` |
| A12 | 阶段快照跨离线 GC 周期 | 仍被未完结工作链或阶段交付引用的快照对象在 `collect_unreferenced_objects` 后依然完整可读 |
| A13 | 无关独立新任务并发提交 | `E2` 判定为独立任务后立即解除 `E1` 屏障，`E1` 与 `E2` 各自独立推进完成 |
| A14 | 旧独立执行与手工 `dependencies` 回归 | 不传 `context_execution_ids` 的创建请求及手工 `ended` 依赖校验保持原有契约与测试结果 |

## 14. 已执行基线检查与后置事项

基线扫描阶段已执行三端存量测试（Worker 41 通过 / 2 跳过，Gateway 14 通过 / 1 跳过，Web 10 通过，合计 65 通过 / 3 因真实 Docker/PG 环境条件跳过）及临时 SQLite 竞态复现脚本。

以下两项外部工具传输层加固维持既定后置修复安排，不在本次介入改造范围内混改：
- `HttpExternalToolsTransport._validate_http_url` 的 SSRF 目标地址限制策略；
- `HttpExternalToolsTransport.check_operation` 对远端状态响应正文的严格状态分类解析。
