# 用户消息介入与“导向完成”设计规格说明（Spec）

设计基线：2026 年 12 月 10 日。本文基于架构收敛后的 [用户消息介入与“导向完成”分析报告](../../design/2026-12-10-completion-oriented-intervention-analysis.md)、[平台架构设计](../../design/platform-architecture.md)、[Agent Worker 职责契约](../../../services/agent-worker/docs/superpowers/specs/2026-12-07-agent-worker-design.md)、[Web 视觉与设计规范](../../../apps/web/DESIGN.md) 及 [开发与协作规范（AGENT.md）](../../../AGENT.md) 制定，覆盖 `contracts/`、`services/agent-worker/`、`apps/gateway/` 与 `apps/web/` 的完整技术设计。

---

## 一、设计意图与问题定义（Intent & Why）

在长耗时任务（如大文件处理、多步日志分析）运行或暂停期间，用户会随时通过对话消息发起“阶段性交付”、“暂停”、“取消”、“修改规则/补充材料”、“继续”或“并发开启无关新任务”，也会通过界面按钮对当前运行中的任务发起显式状态控制。

本次设计的核心目标是兑现以下承诺：

> **从接收到用户消息的那一刻起，系统结合关联任务当前真实现场判定用户意图，执行受门禁保护的控制与阶段快照交接，继承已有进展与原始输入，最终把本次委托推进到经服务侧独立核验的终态。**

同时守住四条已拍板的架构基石：
1. **`execution` 是 `agent-worker` 对外唯一的一等公民**：每次用户消息委托都创建一笔独立的 `execution`，不在 Worker 对外暴露第二套介入主键或平行状态机。
2. **`agent-worker` 不做会话管理**：Worker 不感知 `session_id` 或 `session_seq`；会话消息排序与候选关联前序列表（`context_execution_ids`）由 `apps/gateway` 维护并作为外部参数传入。
3. **意图判定位于 `agent-worker` 内部**：在 Worker 同一租约监督生命周期内分**前置协调阶段 → 业务执行图阶段**推进，直接依据权威账本中的真实状态、在途动作和阶段成果裁决意图。
4. **单向不可变接力 + 保留适配显式 `/controls`**：前序执行一旦被后继新 `execution` 接棒推进，立即在交出阶段快照的同时原子收口为 `ended / incomplete`（消除僵尸 `paused` 与双头脑裂）；显式按钮 `/v1/executions/{id}/controls` 作为对当前未终结执行的确定性立即控制保留，底层共用同一套协作式安全停点与阶段快照机制，并由 `ended` 终态门禁天然互斥。

---

## 二、目标、非目标与反目标

### 2.1 建设目标（Goals）
1. **Gateway 可靠投递**：消息先在本地 `chat_*` 账本持久化并分配单调递增的 `session_seq`，再按同一 `request_id` 幂等转发 Worker；断线或重启后可恢复补发。
2. **双槽位防死锁与可逆派发屏障**：Worker 在创建 `E_new` 短事务中对活跃关联前序挂上租约绑定的可逆派发屏障；前置协调阶段使用独立并发槽位，绝不因业务沙箱槽位占满而互锁。
3. **协作式安全停点与两级门禁**：阻断前序新业务派发的同时，在有界排空宽限期（Drain Window，期间持续续租）内允许已登记 `started` 的在途工具写回真实退出码、打包上传工作区与阶段文件并提交 `exec_stage_snapshots`；超时未退才强杀进程组并标为 `unknown`。
4. **阶段快照独立生命周期与可下载性**：阶段快照纳入上传保护与离线 GC 引用集合，支持在 `paused`、`ended/incomplete`、`ended/canceled`、`ended/failed`、`ended/complete` 全状态下查询与流式下载已固化阶段产物。
5. **累计上下文继承与按 `completion_scope` 验货**：跨多轮介入（含中间穿插 `stage_delivery` 的 `complete`）不丢失原始未完目标、原始输入附件与待办；服务侧按 `control_action`、`stage_delivery`、`goal_delivery` 分别执行事实核验。
6. **Web 全链路透明呈现**：对话流与右侧深色内核检查台清晰展示协调进度、完成范围、前后继接棒归宿、显式暂停/取消/恢复按钮与阶段产物下载。

### 2.2 非目标（Non-Goals）
- 不在本规格中实现 `memory-service` 与 `knowledge-service`；
- 不支持同一工作分支分叉出两个同时写同一业务目标的并行 `execution`（“阶段汇报且原任务不停”中，汇报方仅只读消费时间点快照并立即结束，主目标仍仅由原活跃执行唯一推进）；
- 不包含 `HttpExternalToolsTransport` 的 SSRF 目标地址限制与 `check_operation` 响应正文细分加固（维持既有后置安排）。

### 2.3 反目标（Anti-Goals：即使功能跑通也视为设计失败的情况）
- 在 `agent-worker` 的任何表、领域对象或端口中引入 `session_id` / `session_seq`；
- 后继 `E3` 已接手继续推进后，前序 `E1` 仍停留在 `state = "paused"`（产生可被再次 `resume` 的僵尸任务及 GC 泄漏）；
- 后继 `E2` 在意图判定阶段失败、被取消或崩溃失租后，前序 `E1` 身上的屏障未被释放导致永久卡死；
- 将多轮累计的大工作区归档无上限一次性 `get_bytes` 读入 Worker 内存引发 OOM，或把前任未核验的工作区半成品静默当作 `verified = True` 的成品放行；
- 在 `apps/web` 中引入 `box-shadow`、额外彩色主按钮或给列表子项套独立边框小盒（违背 `apps/web/DESIGN.md`）。

---

## 三、全局架构约束（Constraints）

1. **洋葱依赖方向（不可违背）**：`services/agent-worker` 严格遵循 `bootstrap → adapters → application → core`，`core/` 仅依赖 Python 3.12 标准库，零外部 I/O、零 ORM/LangGraph 导入。
2. **短事务铁律**：所有模型推理（含意图判定模型调用）、沙箱打包、工具等待与 MinIO 上传/下载必须在数据库写事务之外执行；数据库事务仅做毫秒级条件核对与状态/引用提交。
3. **数据库与命名红线（`AGENT.md` 第 4 节）**：
   - Worker 新增表统一用 `exec_*` 前缀，Gateway 表统一用 `chat_*` 前缀，迁移表统一为 `sys_schema_migrations`；
   - 核心字段全链路同名同枚举：`execution_id`、`request_id`、`user_id`、`state`（`running` / `paused` / `ended`）、`outcome`（`complete` / `incomplete` / `failed` / `canceled` / `null`）、`epoch`、`intent_version`、`object_key`、`sha256`；
   - **严禁使用 `ON DELETE CASCADE`**，严禁业务表与 LangGraph Checkpoint 表建立外键；SQL 与 Schema 同时兼容 PostgreSQL 与 SQLite WAL（复用 Worker 既有进程内写协调器防止 `SQLITE_BUSY`）。
4. **配置模板强制同步（`AGENT.md` 第 6 节）**：任何新增配置项（如排空宽限时长、协调并发数、工作区快照字节上限、意图判定超时）必须在同一任务内同步更新 `worker.example.yaml`、`gateway.example.yaml` 及对应 `.env.example` 并附简体中文说明。
5. **契约同步更新（`AGENT.md` 第 1.2 & 7 节）**：实施时同步更新 `contracts/schemas/execution.schema.json`、`contracts/api/` 及 `services/agent-worker/docs/superpowers/specs/2026-12-07-agent-worker-design.md` 中关于跨执行快照接力与单向收口的说明；不保留无人调用的旁路双读逻辑。

---

## 四、备选方案与架构选型（Approaches）

| 方案 | 核心机制 | 关键取舍 | 结论 |
| --- | --- | --- | --- |
| **做法一：扩展 `POST /v1/executions` + 同执行两阶段推进** | `POST /v1/executions` 增加可选 `context_execution_ids`；`E_new` 在同一套 `run_with_lease` 监督下先占轻量协调槽位完成意图裁决与前序快照交接，再按需切入沙箱执行槽位或直接核验收尾 | 只有一套租约、心跳、取消与崩溃补扫底座；协调期取消 `E_new` 可直接联动解障；需拆分协调槽位与执行槽位 | **选定方案** |
| **做法二：独立后台协调器 `InterventionCoordinator`** | `E_new` 落库后挂起，由独立常驻协调服务扫表、判意图、发内部控制，就绪后再放行给 `AgentExecutionRunner` | `AgentExecutionRunner` 改动小，但在 PG 多实例下需维护第二套分布式租约、续期与跨组件取消机制 | 放弃 |
| **做法三：无屏障先统一暂停打快照再分流** | 凡带 `running` 前序的新请求一律先暂停前序落快照，判完意图若无关再自动 `resume` | 状态分支少，但并发问无关问题或不停机汇报也会强拆长耗时热沙箱并上传/拉取归档 | 放弃 |

---

## 五、核心领域模型、状态机与并发门禁

### 5.1 新增核心枚举（`services/agent-worker/src/core/execution.py`）

1. **`CoordinationPhase`（执行内部协调阶段，`state` 仍维持 `running / paused / ended` 三态不变）**：
   - `NONE = "none"`：未传入 `context_execution_ids` 的传统直通执行。
   - `PENDING_INTENT = "pending_intent"`：已传入 `context_execution_ids`（且活跃前序已挂临时屏障），等待或正在执行意图判定。
   - `WAITING_HANDOVER = "waiting_handover"`：意图已持久化，已向前序写入 `handover_command`，等待前序到达安全停点提交 `exec_stage_snapshots` 及状态收口。
   - `EXECUTING = "executing"`：前序交接完成（或无需交接），正式占用沙箱执行槽位运行业务执行图。
   - `COMPLETED_CONTROL = "completed_control"`：纯控制或澄清类委托已完成前序状态确认，直接进入完成门禁核验并提交终态。

2. **`CompletionScope`（本次执行的完成范围契约）**：
   - `GOAL_DELIVERY = "goal_delivery"`：交付完整业务目标（独立任务、接棒继续、修改方向后交付）。
   - `STAGE_DELIVERY = "stage_delivery"`：基于固定阶段快照交付阶段总结或中间成果文件。
   - `CONTROL_ACTION = "control_action"`：兑现暂停、取消或实质歧义澄清并汇报已确认现场范围。

3. **`InterventionAction`（结构化意图裁决结果）**：
   - `PAUSE = "pause"`：仅暂停活跃目标前序；
   - `CANCEL = "cancel"`：取消活跃或已暂停的目标前序；
   - `STAGE_PAUSE = "stage_pause"`：固化阶段快照并使活跃前序进入 `paused`（若已 `paused` 则直接读其快照），本次执行产出阶段交付（用户仅说“阶段性交付/总结一下目前进展”时的默认行为）；
   - `STAGE_CONTINUE = "stage_continue"`：用户明确要求“阶段汇报同时原任务继续”。若目标前序当前为 `running`，前序在安全点固化只读阶段快照后解除屏障继续 `running`，本次执行基于该快照产出 `stage_delivery` 并结束；若目标前序已处于 `paused` 或 `ended/incomplete`，则升级为接棒（前序若 `paused` 则转 `ended/incomplete`），由本次执行继承现场以 `goal_delivery` 先输出阶段进展并继续跑完目标；
   - `TAKEOVER_CONTINUE = "takeover_continue"`：接棒继续未完目标（前序若为 `running/paused` 则交出快照并原子转为 `ended/incomplete`，记录 `superseded_by_execution_id`）；
   - `TAKEOVER_MODIFY = "takeover_modify"`：修改规则、补充要求/附件或变更授权后继续（前序若为 `running/paused` 则交出快照并原子转为 `ended/incomplete`，本次执行更新合并后的有效目标继续推进）；
   - `CLARIFY = "clarify"`：用户指令与当前现场存在实质冲突或歧义（若前序为 `running` 则在安全点固化快照转 `paused`，本次执行输出明确澄清问题后以 `control_action` 正常 `ended/complete`，保证同一分支最多只留一个 `paused` 现场）；
   - `INDEPENDENT = "independent"`：与传入前序无关的独立新任务（立即解除前序临时屏障，清空本次累计继承关系，按普通 `goal_delivery` 独立运行）。

### 5.2 意图判定流程、快筛与降级规则

1. **输入上下文**：本次 `goal`、本次新增附件元数据、`context_execution_ids` 中各执行的当前权威状态快照（`state`、`outcome`、`completion_scope`、`goal`、`pause_reason`、最新阶段快照摘要、未知工具动作记录）。
2. **零步数确定性快筛**（不消耗模型步数）：
   - `context_execution_ids` 为空：直接 `CoordinationPhase.NONE` → `EXECUTING`（`GOAL_DELIVERY`）；
   - 存在未终结（`running` / `paused`）或最近未完结（`ended/incomplete`）主干目标时：
     - 纯暂停短语（去标点空白后匹配 `暂停` / `暂停一下` / `先停一下` / `pause`）：若目标 `running` → `PAUSE`；若目标已 `paused` → 直接以 `CONTROL_ACTION` 回复“目标任务已处于暂停状态”；
     - 纯取消短语（`取消` / `停止` / `别跑了` / `cancel` / `stop`）：若目标未 `ended` → `CANCEL`；若已 `ended` → 直接以 `CONTROL_ACTION` 回复目标原终态；
     - 纯继续短语（`继续` / `继续执行` / `接着跑` / `resume` / `continue`）：
       - **机器可判定阻塞短路**（遵守职责契约第三节）：若前序因缺少指定外部工具授权或指定 Skill 版本下线而 `paused`，且本次请求既未授予该工具/覆盖该 Skill 版本也未修改规则，则**零模型步数**保持前序 `paused` 不变（不无谓终结前序），本次 `E_new` 以 `CONTROL_ACTION` 明确返回仍缺失的阻塞条件并结束；
       - 否则直接裁决为 `TAKEOVER_CONTINUE`。
3. **结构化模型判定**：
   - 其余自然语言输入通过 `ModelPort` 执行一次带严格 JSON Schema 校验的判定调用，超时上限 `intent_timeout_seconds`（默认 `15s`），消耗计入 `E_new.used_model_steps`（`+1`）；
   - **状态版本二次复核**：模型返回后，在落库裁决的短事务中核对目标前序 `(state, outcome, intent_version)` 是否在推理窗口内发生变化：
     - 若前序在此期间已自然 `ended / complete`：`PAUSE` / `CANCEL` 转为如实汇报前序已完成（`CONTROL_ACTION`）；`STAGE_PAUSE` / `STAGE_CONTINUE` 转为总结前序最终产物（`STAGE_DELIVERY`）；`TAKEOVER_MODIFY` 转为基于前序终态产物与原始输入执行新要求（`GOAL_DELIVERY`）。
   - **失败与取消安全解障**：若意图模型超时、返回无法解析的结构（重试 1 次仍失败）或 `E_new` 在协调期收到取消指令，在同一数据库短事务中将 `E_new` 置为 `ended / failed`（或 `ended / canceled`）**并清除所有 `barrier_by_execution_id == E_new` 的前序屏障**。

### 5.3 可逆屏障、两级权限门禁与协作式排空（`_supervise` 改造）

#### 1. 两级仓储权限门禁（替代单一 `_lock_tool_authority`）

| 仓储操作 | 允许条件（短事务原子校验） |
| --- | --- |
| **业务派发与常规终态门禁**<br>`record_model_dispatch` / `begin_tool_action` / `commit_execution_step` / `pause_execution` | `state == "running"` 且 `epoch == expected_epoch` 且 `lease_expires_at > db_now()` 且 `intent_version == expected_intent_version` 且 `pending_control IS NULL` 且无未过期屏障（`barrier_by_execution_id IS NULL OR barrier_expires_at <= db_now()`）且 `handover_command_json IS NULL` |
| **在途动作收束与快照交接门禁**<br>`finish_tool_action` / `save_file_recovery` / `commit_stage_snapshot_and_handover` | `state == "running"` 且 `epoch == expected_epoch` 且 `lease_expires_at > db_now()`（**不受 `pending_control`、`barrier_by_execution_id`、`handover_command_json` 或 `intent_version` 递增阻断**） |

#### 2. 热沙箱原地驻留与两阶段排空时序

- **阶段 A：未决可逆屏障驻留（Warm Park）**
  当 `E1` 准备派发下一步模型或工具时，若发现 `E1` 仅挂载了未过期的 `barrier_by_execution_id = E2` 但 `handover_command_json` 与 `pending_control` 均为空（即 `E2` 正在花 1～2 秒判意图）：
  - `E1` 的执行循环在派发卡口原地异步等待（每 `0.2s` 复查一次账本，最长不超过 `barrier_expires_at`），期间 `_supervise` 正常为 `E1` 续租，**不销毁沙箱容器、不取消协程**；
  - 若 `E2` 裁决为 `INDEPENDENT` 并清除屏障（或 `E2` 异常退出/屏障到期），`E1` 立刻在原热沙箱内继续下一步派发，**零停机重建损耗**；
  - 若 `E2` 裁决为 `STAGE_CONTINUE`（写入 `handover_command = keep_running_snapshot`），`E1` 在原热沙箱内导出当前工作区快照写入 `exec_stage_snapshots`、清除 `handover_command` 与屏障后，立刻在原热沙箱继续下一步派发！

- **阶段 B：确定性停点排空宽限期（Cooperative Drain Window）**
  当 `E1` 收到 `handover_command`（目标为 `paused` / `ended_incomplete` / `ended_canceled`）或显式按钮 `pending_control` 时：
  1. `_supervise` 启动 `drain_timeout_seconds`（默认 `10.0s`，配置可调）倒计时，**倒计时与快照上传期间继续执行 `renew_execution` 心跳续租**（防止上传大工作区时 `45s` 租约过期引发误抢占）；
  2. 若当前正在执行单步工具且在 `drain_timeout_seconds` 内自然返回：`finish_tool_action` 经第二级门禁写入真实 `exit_code`（`status = "finished"`），图循环优雅退出当前步并返回最新 `messages` 与工作区归档字节；
  3. 若超过 `drain_timeout_seconds` 在途工具仍未返回：`_supervise` 调用 `work.cancel()` 强制终止沙箱子进程组，仓储将该 `epoch` 下仍为 `started` 的工具标记为 `unknown`，回退使用最近一次已确认的 `recovery_record` / `batch_shards` 构建快照并标记 `has_unconfirmed_gap = True`；
  4. 在数据库事务外将工作区归档与候选阶段文件写入 MinIO（前置登记 `exec_object_upload_protections` 并执行 `get_bytes` SHA-256 读回校验）；
  5. 在短事务中调用 `commit_stage_snapshot_and_handover`：原子持久化 `exec_stage_snapshots`、确认对象引用、将 `E1` 更新至目标状态（`paused` / `ended(incomplete)` / `ended(canceled)`）、释放 `E1` 租约，并推进等待该快照的 `E2` 进入 `EXECUTING`（或 `COMPLETED_CONTROL`），随后主动调用 `trigger.trigger(E2)` 立即唤醒后继。

### 5.4 显式 `/v1/executions/{id}/controls` 的适配契约

保留 `POST /v1/executions/{id}/controls` 供界面按钮与底层确定性控制使用，做如下对齐适配：
1. **`pause` / `cancel`**：写入 `pending_control` 后不再由 `_supervise` 秒级盲调 `work.cancel()`，而是统一走 5.3 节阶段 B 的排空宽限期 + 固化 `exec_stage_snapshots` 流程，确保点击暂停或取消按钮也能保存完整在途工具结果与可下载阶段快照。
2. **`resume` / `supplement` / `correct`**：
   - 仅当目标执行尚未进入 `ended` 时允许受理；若目标已被后继新 `execution` 接棒（状态已收口为 `ended / incomplete`），按既有终态门禁返回 `HTTP 409 Conflict`（`ExecutionTerminalError`）；
   - 应用 `supplement` / `correct` 时，在生成新 `intent_version` 前保留已固化的 `exec_stage_snapshots` 历史快照（不再抹除已有阶段快照证据）。

### 5.5 双槽位防饿死触发器（`InProcessExecutionTrigger`）

将进程内单一 `Semaphore(max_concurrent)` 拆分为两级独立并发闸门：
- **`coordination_semaphore`**（默认 `max_concurrent_coordinations = max(4, max_concurrent_executions * 2)`）：专供 `coordination_phase in ("pending_intent", "waiting_handover", "completed_control")` 的轻量协调推进使用；
- **`execution_semaphore`**（沿用配置的 `max_concurrent_executions`，默认 `2`）：专供进入业务图沙箱执行的阶段使用。
- **防占租死等规则**：当 `E_new` 在协调槽位完成快照绑定、转入 `coordination_phase = "executing"` 后，若此时 `execution_semaphore` 已满，应先释放当前数据库租约并在排队拿到 `execution_semaphore` 后再重新 `claim_execution`，避免排队等待沙箱名额期间耗尽 `45s` 数据库租约。

---

## 六、数据库模型与存储迁移（双库兼容）

### 6.1 Worker 数据库（`services/agent-worker`，迁移版本升至 `v2`）

1. **`exec_executions` 新增列**（均为可空或带安全默认值，支持 SQLite `ALTER TABLE ADD COLUMN` 与 PostgreSQL 平滑在线迁移）：
   - `context_execution_ids_json` (`JSON`, nullable)：创建时调用方传入的有序候选关联前序列表；
   - `coordination_phase` (`String(32)`, not null, default `"none"`)：协调阶段（`none` / `pending_intent` / `waiting_handover` / `executing` / `completed_control`）；
   - `completion_scope` (`String(32)`, not null, default `"goal_delivery"`)：完成范围（`goal_delivery` / `stage_delivery` / `control_action`）；
   - `superseded_by_execution_id` (`String(64)`, nullable)：当本执行因后继接棒而收口为 `ended / incomplete` 时，记录接棒后继的 `execution_id`；
   - `barrier_by_execution_id` (`String(64)`, nullable)：当前对本执行施加临时可逆屏障的后继 `execution_id`；
   - `barrier_expires_at` (`Float(53)`, nullable)：临时屏障到期的数据库时钟秒数（随持障后继续租同步刷新）；
   - `handover_command_json` (`JSON`, nullable)：待安全停点执行的确定性交接指令（含发起方、目标状态、快照要求）；
   - `source_snapshot_id` (`String(64)`, nullable)：本次执行实际绑定消费的前序阶段快照标识；
   - `latest_snapshot_id` (`String(64)`, nullable)：本执行最近一次成功固化的阶段快照标识；
   - `cumulative_context_json` (`JSON`, nullable)：持久化的累计未完目标、去重原始输入附件列表、继承待办摘要与意图裁决审计记录。

2. **新建 `exec_stage_snapshots` 表**（不设外键级联删除）：
   - `snapshot_id` (`String(64)`, PK，格式 `snap_<uuid4_hex>`)：阶段快照唯一标识；
   - `execution_id` (`String(64)`, indexed, not null)：产出该快照的来源执行标识；
   - `epoch` (`Integer`, not null)：固化快照时的有效执行代次；
   - `intent_version` (`Integer`, not null)：固化快照时对应的要求版本；
   - `trigger_reason` (`String(32)`, not null)：触发原因（`intervention_pause` / `intervention_takeover` / `intervention_stage` / `button_control` / `auto_pause` / `budget_incomplete` / `terminal`）；
   - `input_files_json` (`JSON`, not null)：该执行链继承及自有的原始输入附件清单（`[{"file_id", "filename", "object_key", "sha256", "size_bytes"}]`）；
   - `workspace_object_key` (`String(512)`, nullable)：MinIO 中的工作区 tar.gz 归档对象键；
   - `workspace_sha256` (`String(64)`, nullable)：工作区归档的 SHA-256 摘要；
   - `workspace_size_bytes` (`Integer`, nullable)：工作区归档字节大小；
   - `stage_artifacts_json` (`JSON`, not null)：可独立展示与下载的阶段产物清单（`[{"artifact_id", "filename", "content_type", "object_key", "sha256", "size_bytes", "is_verified"}]`）；
   - `progress_json` (`JSON`, not null)：现场进展摘要（`{"completed_summary": str, "pending_todos": list[str], "unknown_actions": list[str], "has_unconfirmed_gap": bool, "used_model_steps": int, "skill_bindings": list[dict], "messages_digest": list[dict]}`）；
   - `created_at` (`DateTime(timezone=True)`, not null)：快照提交时间。

3. **MinIO 对象保护与离线 GC 扩展**：
   - `collect_unreferenced_objects` 与 `list_referenced_object_keys` 将 `exec_stage_snapshots` 中的 `workspace_object_key`、`input_files_json[*].object_key` 及 `stage_artifacts_json[*].object_key` 全部纳入存活引用保护集；
   - `ended / incomplete` 提交时保留并生成对应的 `exec_stage_snapshots`（`latest_snapshot_id`），彻底修复原实现中 `incomplete` 清空 `recovery_record` 后无处恢复工作区的问题。

### 6.2 Gateway 数据库（`apps/gateway`，迁移版本升至 `v2`）

1. **`chat_sessions` 新增列**：
   - `last_seq` (`Integer`, not null, default `0`)：会话内单调递增消息序号计数器。

2. **新建 `chat_dispatches` 表**（先落库后转发的可靠投递账本，`(user_id, request_id)` 唯一约束）：
   - `request_id` (`String`, PK part 2) & `user_id` (`String`, PK part 1)：幂等请求主键；
   - `session_id` (`String`, indexed, not null)：所属会话标识；
   - `session_seq` (`Integer`, not null)：在会话短事务内分配的稳定顺序号；
   - `request_body_json` (`Text`, not null)：规范化后的待转发请求载荷（含计算好的 `context_execution_ids` 与附件快照）；
   - `request_digest` (`String`, not null)：客户端原始请求体的 SHA-256 摘要（用于同号异容 `409` 检测）；
   - `dispatch_state` (`String`, not null)：`pending`（已落库待调 Worker）/ `dispatched`（已拿到 `execution_id` 并写入 `chat_executions`）/ `failed`（上游返回确定性 `4xx` 业务拒绝）；
   - `execution_id` (`String`, nullable)：Worker 返回的执行标识；
   - `error_code` (`Integer`, nullable) & `error_detail` (`Text`, nullable)：确定性业务拒绝记录；
   - `created_at` (`String`, not null) & `updated_at` (`String`, not null)。

3. **`chat_executions` 新增投影列**：
   - `session_seq` (`Integer`, nullable)：对应会话序号，保证列表排序严格遵循提交因果顺序；
   - `coordination_phase` (`String`, not null, default `"none"`)；
   - `completion_scope` (`String`, not null, default `"goal_delivery"`)；
   - `superseded_by_execution_id` (`String`, nullable)；
   - `pause_reason` (`Text`, nullable)。

---

## 七、跨服务接口契约（`contracts/`）

### 7.1 `Gateway ↔ Agent Worker`

1. **`POST /v1/executions`**（向后兼容扩展）
   - 请求新增可选字段：`context_execution_ids: list[str]`（默认 `[]`，最大长度 `32`）。
   - 校验规则：
     - `dependencies` 维持既有规则（所有项必须存在、归当前用户且 `state == "ended"`，否则 `409`）；
     - `context_execution_ids` 中所有项必须存在且归当前用户（不存在或跨用户统一返回 `409 "关联前序执行不可用"`，防枚举越权），**允许状态为 `running`、`paused` 或 `ended`**；
     - 若某活跃前序当前已被另一笔尚未完成协调的 `E_other` 持有未过期屏障，新到达的 `E_new` 允许排队等待 `E_other` 协调落地（或若 `E_new` 经快筛为 `CANCEL` 则同时作用于 `E_other` 与原活跃前序）。
   - 响应 `202 Accepted`：`{ "execution_id": "exec_...", "state": "running", "replayed": false }`。

2. **`GET /v1/executions/{execution_id}`**（向后兼容扩展字段）
   - 在既有字段基础上新增：
     ```json
     {
       "coordination_phase": "none | pending_intent | waiting_handover | executing | completed_control",
       "completion_scope": "goal_delivery | stage_delivery | control_action",
       "superseded_by_execution_id": "exec_... | null"
     }
     ```
   - `artifacts` 数组扩展：当执行处于 `paused` 或 `ended`（任意 `outcome`）且拥有已提交的 `latest_snapshot_id`（或 `artifact_manifest`）时，返回全部可下载产物，每项包含：
     ```json
     {
       "artifact_id": "result | stage_0 ...",
       "filename": "summary.md",
       "object_key": "...",
       "sha256": "...",
       "size_bytes": 1024,
       "artifact_kind": "final | stage",
       "is_verified": true
     }
     ```

3. **`GET /v1/executions/{execution_id}/artifacts/{artifact_id}/download`**
   - 放开原“仅 `outcome == complete` 可下载”限制：只要目标 `execution` 归当前用户，且 `artifact_id` 存在于该执行已正式提交的 `artifact_manifest` 或 `latest_snapshot_id` 对应的 `stage_artifacts_json` 中，即按 `object_key` 校验归属并流式返回字节流。

4. **`POST /v1/executions/{execution_id}/controls`**
   - 维持既有请求/响应 Schema，底层切换至协作式排空与阶段快照固化底座。

### 7.2 `Web ↔ Gateway`

1. **`POST /api/sessions/{session_id}/messages`**
   - Gateway 在本地短事务中：① 校验会话归属；② 核对 `(user_id, request_id)` 幂等；③ 查询本会话自最近一次 `completion_scope == "goal_delivery" AND outcome == "complete"` 以来（含该次）按 `session_seq` 排序的 `execution_id` 列表（最多取最近 32 项）作为 `context_execution_ids`；④ 递增 `chat_sessions.last_seq` 写入 `chat_dispatches(pending)`；
   - 事务外调用 Worker `POST /v1/executions`，成功后更新 `chat_dispatches(dispatched)` 并写入 `chat_executions` 与用户侧 `chat_messages`；
   - Gateway 启动及会话详情读取时，若发现该会话存在 `dispatch_state == "pending"` 的滞留记录，自动用原 `request_id` 与载荷补发对齐。

2. **新增 `POST /api/executions/{execution_id}/controls`**（显式按钮控制代理）
   - 请求体：`{ "request_id": "...", "action": "pause | resume | cancel" }`；
   - Gateway 校验 `execution_id` 归属当前登录用户后转发至 Worker `POST /v1/executions/{execution_id}/controls`，并立即同步一次该执行的最新状态回本地 `chat_executions` 投影。

3. **`GET /api/executions/{execution_id}/artifacts/{artifact_id}/download`**
   - 移除 `routes.py` 第 158 行硬编码的 `current["outcome"] != "complete"` 拦截，改为先同步（若本地尚未包含该 `artifact_id`）并校验 `artifact_id` 存在于该执行的已发布 `artifacts` 列表中（兼容 `final` 与 `stage` 产物），随后流式代理下载。

---

## 八、沙箱工作区继承、体积防线与核验边界

1. **工作区归档大小与候选提取上限**：
   - 新增配置 `files.max_workspace_archive_bytes`（默认 `67108864`，即 `64 MiB`）与 `files.max_stage_artifact_bytes`（默认 `16777216`，即 `16 MiB`）；
   - 安全停点打包沙箱可写工作目录时：排除临时缓存目录（如 `__pycache__`、`.tmp`），将工作区可见产出文件登记为 `stage_artifacts_json`（`is_verified = False`）；若整个工作区压缩后超过 `max_workspace_archive_bytes`，跳过全量 `workspace.tar.gz` 上传并在 `progress_json.has_unconfirmed_gap` 记录超限说明，仅保留未超限的关键阶段文件与分片引用，杜绝 Worker 进程 OOM。
2. **后继沙箱恢复隔离规则**：
   - **只读输入区（`/inputs/`）**：挂载本次新上传附件 + `cumulative_context` 继承的去重原始输入附件 + 前序已通过核验（`verified = True`）的增量/累计分片；
   - **可写工作区（任务工作目录）**：若绑定了前序 `exec_stage_snapshots.workspace_object_key`，校验 SHA-256 后解包至新沙箱可写工作目录供后继脚本继续读写；
   - **独立验货底线**：解包进工作区的前任半成品不自动视作本次已核验交付物；`GOAL_DELIVERY` 结束前仍必须由沙箱外的 `verification.py` 对最终候选产物重新执行完整性与业务规则核验。
3. **按 `CompletionScope` 的门禁核验实现（`core/execution.py` + `application/agent_execution.py`）**：
   - `CONTROL_ACTION`：必做检查项 `("control_applied", "delivery_present")`——由服务侧直接查库确认目标前序已处于预期状态（`paused` 或 `ended/canceled` 或阻塞未解除原态）且对应快照/回执已落盘，绝不靠模型文本口头声称“已暂停”；
   - `STAGE_DELIVERY`：必做检查项 `("stage_snapshot_bound", "delivery_present")`（若生成了阶段汇总文件则追加 `"artifact_integrity"`）——服务侧确认 `source_snapshot_id` 存在且归属合法，产物字节读回哈希一致；
   - `GOAL_DELIVERY`：完全沿用并执行既有必做检查（如专项 `csv_content` 或通用 `delivery_present` + `artifact_integrity`）。

---

## 九、Web 交互与视觉呈现（遵循 `apps/web/DESIGN.md`）

1. **状态轮询收敛修正（`apps/web/src/main.tsx`）**：
   - 轮询同步集合从仅 `row.state === "running"` 扩展为：`row.state === "running"` **或**（会话内存在 `running` 执行时，同时刷新尚未进入 `ended` 的 `paused` 执行，以便及时捕获前序被接棒转为 `ended / incomplete` 的瞬间）；当会话内所有执行均为 `ended` 或仅剩稳定 `paused`（无任何 `running` 执行）时优雅停止轮询；点击控制按钮或发送新消息递增 `revision` 立即重拉。
2. **对话流与执行条呈现**：
   - 每条执行显示明确的范围与协调徽标（全大写 Mono 标签，如 `COORDINATING`、`STAGE DELIVERY`、`CONTROL`、`SUPERSEDED → EXEC_XXXX`），不因新消息切换 `focusedId` 而隐藏前序任务的收口状态；
   - 对当前 `state === "running"` 的执行提供 `28px` 高度燕麦底细线胶囊按钮 **「暂停」** 与 **「取消」**；对 `state === "paused"`（且未被接棒）的执行提供 **「继续」** 与 **「取消」** 按钮（直接调用 `POST /api/executions/{id}/controls`）；
   - 阶段产物与最终产物均展示在对应消息及右侧深色「内核检查台（`#141413`）」中，未核验阶段文件以大写 Mono 标注 `STAGE · UNVERIFIED` 并支持一键预览/下载。
3. **视觉红线自检**：全程使用 `--canvas (#faf9f5)`、`--surface-card (#f5f4ed)`、`--surface-strong (#e8e6dc)` 与 `--surface-dark (#141413)` 底色台阶及 `1px` `#dedcd1` 分割线，零 `box-shadow`，零额外彩色装饰按钮。

---

## 十、留给实现者的局部自由度（What's Left to the Builder）

以下局部实现细节无需回退架构评审，由实现者在遵守全局约束前提下择优确定：
1. 结构化意图判定 Prompt 的具体措辞与内部 Pydantic 解析辅助类名（须覆盖 5.1 节全部 8 种 `InterventionAction` 并带单元测试替身）；
2. SQLite 与 PostgreSQL 在线 schema 演进迁移函数的内部模块拆分方式（须幂等检查列/表是否存在并推进 `sys_schema_migrations` 版本号至 `2`）；
3. Web 控制按钮与阶段徽标在现有 `main.tsx` 或子组件中的具体组件抽取粒度。

---

## 十一、验收矩阵映射（A1～A14）

实施完成后须逐项通过修订版分析报告第 13 节定义的 **A1～A14** 验收场景（涵盖：默认挂起阶段交付 A1、消息暂停与按钮暂停一致性 A2、单向接棒收口零僵尸 `paused` A3、已接棒执行拒收迟到 `/controls` A4、不停机只读快照阶段汇报 A5、连续多消息覆盖 A6、自然完成与介入事务竞态 A7、在途完成工具免标 `unknown` A8、上传失败/超时强杀与崩溃补扫 A9、协调期取消联动解障与双槽位防饿死 A10、Gateway 先落库后幂等补发 A11、阶段快照跨 GC 保留 A12、无关新任务无损解障 A13、旧独立执行与手工 `dependencies` 回归 A14）。
