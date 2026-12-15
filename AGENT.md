# Agent Worker 开发与协作规范（AGENT.md）

本文档约束所有参与本仓库编码、重构、文档维护和验收的开发者与 AI 助手。**本项目同时也是一个按台阶渐进搭建的学习型工程**，代码与注释不仅要让机器正确执行，更要让后来的读者（包括明天的你自己）一眼看懂“每一块为什么在这里、不这么写会出什么问题”。

---

## 1. 先读文档，再写代码

在动手建目录或改结构之前，先确认当前改动落在哪一层、哪个阶段：

- **项目总览**：[README.md](README.md)
- **平台规划（agent-ctxrun）**：[平台包结构、职能划分与调用链](docs/design/platform-architecture.md)
- **前端设计标准（必须遵循）**：[Web 视觉与设计规范（DESIGN.md）](apps/web/DESIGN.md)
- **对外行为契约（不可违背的判据）**：[职责契约](services/agent-worker/docs/superpowers/specs/2026-12-07-agent-worker-design.md)
- **原理与工程取舍**：[技术总设计](services/agent-worker/docs/design/architecture.md)
- **分层边界与时序**：[系统架构设计](services/agent-worker/docs/design/system-architecture.md)
- **Python 包结构与配置**：[代码结构与配置设计](services/agent-worker/docs/design/code-structure.md)
- **里程碑与施工清单**：[交付路线图](services/agent-worker/docs/roadmap.md) · [A 阶段分步搭建清单](services/agent-worker/docs/superpowers/plans/2026-12-08-phase-a-steps.md)

**推进纪律：**
1. Worker 代码直接落在 `services/agent-worker/` 下（避免后续搬迁路径）；`apps/gateway/`、`apps/web/` 与 `services/capability-hub/` 已按阶段落地，但仍**禁止提前为尚未实施的周边能力服务（如 `memory-service`、`knowledge-service`）创建空壳目录或占位文件**；按当前所处台阶只创建当下有职责、有验收手段的模块。
2. 任何会改变对外状态机、权限边界、恢复方式或交付语义的设计调整，必须先改设计文档与验收场景，再动代码。

---

## 2. 必须守住的架构红线

1. **洋葱依赖只向内，框架绝不入侵核心**
   - 依赖方向严格为：`bootstrap → adapters → application → core`，且 `adapters → application.ports`。
   - `services/agent-worker/src/core/` 只能依赖 Python 标准库与纯值对象，**禁止导入 LangChain、LangGraph、SQLAlchemy/psycopg、MinIO SDK 或容器库**。
   - LangGraph 节点只能通过 `ExecutionGraphPort` 和应用层步骤契约推进，不允许在图节点或中间件里私自决定任务终态、跳过权限或绕过提交流程。
2. **业务数据库是唯一权威账本**
   - LangGraph checkpoint 只作步进参考；重启或恢复时，一律以业务数据库里的 `epoch`、有效要求、动作记录和产物清单为准去校准图状态。
   - 每次派发动作前与提交成果前，必须在短事务内核对 `epoch`、意图版本和待处理控制指令；**所有模型调用、工具执行、沙箱运行和 MinIO 上传都必须在数据库事务/写锁之外完成**。
3. **隔离与验货只信硬边界**
   - 用户输入只读挂载、任务工作目录可读写、沙箱进程禁网、服务凭据留在沙箱外——必须由操作系统或容器运行时强制保证，禁止用路径字符串判断或命令关键字黑名单充当隔离。
   - 交付核验由沙箱外的服务侧代码（`application/verification.py`）独立执行，绝不把模型口头回复或沙箱自检脚本的 `exit 0` 当成通过证据。
4. **控制与凭据不越界**
   - 控制指令与执行状态严格分离；`*_env` 配置只保存环境变量名，凭据不得写入数据库检查点、日志、模型上下文、沙箱环境或下游 `dependencies`。
   - **受限例外登记（`tool_assets` 静态 API 凭据）**：因业务 HTTP API 的鉴权前缀与键值对位置多变，首期允许在 `services/capability-hub` 的 `tool_assets` 表中以 JSON 明文保存 `auth_headers_json` 与 `auth_query_json`（结构保留在存储层原位升级为加密列而不变更 API 契约的能力），但**以下四条下游红线绝不放宽**：
     1. 面向用户/前端的 `GET /tools`、`GET /tools/{tool_id}` 等公共接口强制脱敏，只返回键名与掩码（`****`），永不回传明文值；
     2. 仅内部受控端点 `GET /tools/{tool_id}/runtime-spec`（需校验 `Authorization: Bearer <CAPABILITY_HUB_TOKEN>`，环境变量优先读取 `CAPABILITY_HUB_TOKEN` 并兼容回退旧 `SKILL_HUB_TOKEN` + 合法 `X-User-Id` + 调用权 + `status == "active"`）向 `services/agent-worker` 返回完整鉴权 KV；
     3. `services/agent-worker` 仅在内存短生命周期内组装 `httpx` 请求头与查询串，**严禁写入** `exec_executions`、`exec_tool_actions`、`pending_confirmation_json`、LangGraph checkpoint、沙箱环境变量、日志输出、模型上下文/工具返回文本或下游 `dependencies`；
     4. 对外返回或展示给用户确认的参数摘要（含 `pending_confirmation`）仅包含模型传入的业务参数，不含任何静态 `auth_headers` / `auth_query`。

---

## 3. 代码与注释规范（核心要求：见文知意，讲清“为什么”）

本项目定位为“能边写边学、回头看一眼就懂”的工程，**注释不是代码翻译机，而是设计意图的现场说明书**。

### 3.1 语言与形式约定
1. **简体中文优先**：所有模块头说明、类/函数文档字符串（Docstring）、行内注释，以及面向开发者的报错解释，一律使用**简体中文**。仅标识符名称、类型注解和 Python 语法关键字保留英文。
2. **禁止废话注释**：不要逐字把 Python 语法翻译成中文（例如 `count += 1  # count 加 1`），代码本身已经说清楚的事不用重复。
3. **保留原有无关注释**：修改既有代码时，不得随意删除或改写与你本次改动无关的现有注释和 Docstring。

### 3.2 四层注释都要写出“作用与原因”

#### ① 模块顶部 Docstring（每个 `.py` 文件必写）
开头必须说清楚五件事（前三条定边界，后两条定协作与时效）：
1. **属于洋葱架构哪一层**；
2. **它承担什么核心职责**；
3. **它刻意不管什么（防止越界）**；
4. **协作关系与交接物**：若本模块与同层或相邻模块共同组成一条执行/启动链（如 `cli → config → composition`、`control → execution / file_execution → verification`），须点明上下游是谁、谁驱动谁、交接什么核心对象，以及关键配置/状态的生效时机（如是否支持热更新、受哪个开关控制）；
5. **随阶段演进同步刷新**：当模块扩展了后续阶段能力时，必须同步更新模块头与主入口 Docstring，禁止保留过期阶段标签（如已实现 A2–A4 却仍写“仅 A1”）。

```python
"""
模块定位：core 层执行规则（Execution Rules）。
核心职责：根据已确认的执行事实、预算和检查证据，裁决下一步允许派发、必须等待还是可以结束。
设计边界：本模块保持纯内存值运算，不依赖 LangGraph、数据库或文件系统，确保核心业务规则可脱离外部组件毫秒级单测。
协作关系：被 application/control.py（受理去重）与 application/execution.py（门禁与预算终态）调用，不主动访问外层端口。
"""
```

#### ② 类与函数 Docstring（写清“为什么存在”和“守住什么契约”）
所有类和函数都必须有简体中文三引号文档字符串，重点说明**调用它的目的、在业务链路中的作用、参数含义与返回值/异常语义**：

```python
def commit_artifact_manifest(
    execution_id: str,
    expected_epoch: int,
    expected_intent_version: int,
    artifact_refs: list[ArtifactRef],
) -> CommitOutcome:
    """
    功能：在业务数据库中以原子条件提交本批产物清单与核验证据。
    作用：作为“代次与意图”的最终防线——防止旧 Worker 进程网络恢复后迟到覆盖新结果，
          也防止在途期间用户已发来纠偏/取消时，旧推理成果静默发布成功。
    参数：
        execution_id: 执行唯一标识。
        expected_epoch: 当前执行者持有的任期版本号，必须与库中一致才允许提交。
        expected_intent_version: 本轮产出所依据的要求版本号，防止基于过期规则交卷。
        artifact_refs: 已上传 MinIO 并完成读回校验的不可变对象引用列表。
    返回：
        CommitOutcome：明确区分提交成功、被新指令抢先、代次已失效或任务已进入终态。
    """
```

#### ③ 关键逻辑与行内注释（解释“为什么这么做 / 防什么坑”）
遇到**并发临界区、顺序依赖、防竞态、异常兜底、状态校准、容错设计**时，必须在代码旁写出因果关系：

- **反面示例（只写干什么，见文不知意）**：
  ```python
  # 检查 epoch 并释放锁
  check_epoch(execution_id, epoch)
  # 上传到 MinIO
  obj_ref = object_store.put_bytes(data)
  # 更新状态
  repo.mark_committed(execution_id, obj_ref)
  ```

- **正面示例（写清作用、顺序原因与防范的风险）**：
  ```python
  # 第一步：仅在短事务内校验 epoch 和最新意图，确认后立刻放锁。
  # 目的：防止后续耗时几十秒的沙箱命令或模型调用占住数据库写锁，导致控制面无法受理用户的暂停/取消指令。
  repo.assert_dispatchable(execution_id=execution_id, expected_epoch=epoch, intent_version=intent_version)

  # 第二步：先向数据库登记“发布保护”，再把固定字节流写入 MinIO 并读回核对大小与摘要。
  # 原因：如果先传文件再落库中途崩溃，至少有发布保护防止 7 天保留期内的在途对象被 GC 误删；
  #       只有读回校验也通过，下一步才能在业务账本里把它转成正式交付引用。
  repo.register_publish_protection(execution_id=execution_id, object_key=object_key)
  obj_ref = object_store.upload_and_verify(object_key=object_key, payload=frozen_bytes)

  # 第三步：将“发布保护”转为正式引用。此时若刚巧发生接管或取消，数据库门禁会直接拦截，宁可留下孤儿对象待清理，也不承认无效成果。
  return repo.commit_batch_result(execution_id=execution_id, expected_epoch=epoch, artifact=obj_ref)
  ```

#### ④ 复杂表达式与步骤分段注释
- 较长的流程函数，用 `# 第一步：...`、`# 第二步：...` 标明主干阶段，让阅读者顺着台阶往下看。
- 使用列表推导式、复杂正则、`lambda`、装饰器或并发原语（如 `asyncio.Lock`、`ProcessGroup` 信号）时，在上方加一行大白话解释其展开逻辑与边界目的。例如：
  ```python
  # 使用进程内串行写协调器排队写入 SQLite，而非业务仓储与 LangGraph Checkpointer 各开连接直写。
  # 原因：SQLite 同一时刻只允许一个写事务，控制面受理与图步进并发落盘时若不共用队列，极易触发 SQLITE_BUSY。
  await write_coordinator.run_exclusive(save_checkpoint_and_ledger)
  ```

---

## 4. 数据库设计规范（字段统一、职责清晰、拒绝过度设计）

业务数据库是整个系统唯一可信的事实账本，表结构必须和代码一样克制、好懂、防误用。

### 4.1 命名原则：见文知意，全项目同一概念只用一个名字
1. **禁止模糊缩写和万能字段**：禁止 `stat`、`flg`、`val`、`info`、`ext_json`、`data` 等看不出业务含义的列名；时间戳统一 `*_at`（UTC），布尔值统一 `is_*` / `has_*`，数量统一 `*_count`，版本号统一 `*_version` 或 `epoch`。
2. **全项目核心字段统一**：同一概念在**数据库表、Python 领域模型、HTTP 接口 DTO、日志字段**中必须同名、同类型、同枚举值，禁止在库里叫 `run_id`、代码里叫 `task_id`、接口里叫 `job_id`。
3. **表名按职能归属加前缀（禁止项目名或服务/模块名）**：
   - 新建数据库表必须使用小写下划线**职能域前缀**，明确标明该表所属的业务职能，而非项目名称或部署服务/模块名称。
   - **禁止使用**：项目名（如 `ctxrun_*`）或服务/模块名（如 `gateway_*`、`worker_*`、`api_*`）。
   - **推荐职能前缀**：对话会话域 `chat_*`（如 `chat_sessions`、`chat_messages`、`chat_executions`）、执行调度域 `exec_*`、记忆域 `mem_*`、知识域 `kb_*`、技能域 `skill_*`、工具域 `tool_*`（如 `tool_assets`、`tool_user_grants`、`tool_group_grants`）、系统元数据域 `sys_*`（如 `sys_schema_migrations`）。（存量已建表后续按版本迁移平滑演进，不破坏既有基线。）

| 统一字段名 | 固定含义与枚举/类型 | 禁止再起的别名 |
| --- | --- | --- |
| `execution_id` | 一次 Worker 执行的唯一标识 | `task_id` / `run_id` / `job_id` |
| `request_id` | 调用方提交或控制指令的幂等去重标识 | `req_no` / `msg_id` / `trace_id` |
| `user_id` | 可信入口传入的归属用户标识（用于硬隔离） | `owner` / `uid` / `tenant_uid` |
| `state` | 执行存活状态：仅 `running` / `paused` / `ended` | `status` / `phase` |
| `outcome` | 终态结果：仅 `complete` / `incomplete` / `failed` / `canceled`（未结束为 `NULL`） | `result` / `final_status` |
| `epoch` | 当前有效执行者的任期递增整数（防脑裂门禁） | `generation` / `term` / `worker_ver` |
| `intent_version` | 随有效补充/纠偏递增的要求版本号 | `rule_ver` / `prompt_ver` |
| `object_key` | MinIO 不可变对象的唯一存储键 | `file_path` / `oss_key` / `uri` |
| `sha256` | 对象字节的完整性校验摘要 | `hash` / `md5` / `checksum` |
| `lease_holder` / `lease_expires_at` | PostgreSQL 租约当前持有者与数据库时钟到期时间 | `lock_owner` / `heartbeat_at` |

### 4.2 职责边界与克制原则：不把简单关系拆碎、不乱挂外键
1. **按阶段建表，一表只管一类核心事实**：
   - 遵循渐进搭建纪律：A 阶段只建当前用得到的最小表（如执行主表、指令去重回执表、产物/发布保护清单表）；租约、批次回执、外部动作记录等到 B/C1/C2 阶段需要时再通过迁移脚本加入，**禁止在 A 阶段预先建出一堆空表**。
   - 每张表职责单一：例如执行主表管当前状态/`epoch`/预算消耗，指令表管去重与受理/生效状态，产物表管发布保护与正式引用，不要把所有日志、上下文和业务结果全塞进一张大宽表。
2. **拒绝教条式拆表与过度 `JOIN`**：
   - 仅随单条记录一起生成、一起读取且无需独立检索的附属结构（例如某次核验的预期条件与实测明细、单批覆盖范围描述），直接保存在该记录内，不为追求形式上的“第三范式”拆成三四张子表再在核心路径做多表 `JOIN`。
3. **拒绝过度外键与级联删除**：
   - **禁止使用 `ON DELETE CASCADE`**：执行账本、未知外部动作记录、产物清单和发布保护属于不可篡改或受控清理的审计事实，绝不能因为删除上游记录把下游证据连带抹掉。
   - **业务表与 LangGraph Checkpoint 表严禁建立外键耦合**：两者只是碰巧共享同一数据库后端（[B-reliability.md](services/agent-worker/docs/design/B-reliability.md)），代码和 Schema 上必须保持完全独立，防止框架升级或清理图快照时锁死或破坏业务账本。
   - 跨执行 `dependencies` 或历史引用保存确定标识并在应用层校验归属与 `ended` 状态，不强绑数据库级自引用外键链。
4. **只建被真实查询证明需要的索引**：
   - 索引必须对应明确的高频查询或唯一性门禁（如 `(user_id, request_id)` 唯一约束防重、`execution_id` 主查询、到期租约与待清理对象扫描索引），**禁止给每个字段都加索引**（尤其在 SQLite 单串行写模式下，多余索引会直接拖慢写入速度并拉长持锁时间）。
5. **双数据库兼容与表注释**：
   - 表结构与迁移 SQL 保持 PostgreSQL 与 SQLite 语义兼容（不把核心裁决写进触发器或存储过程，不在 Schema 里依赖特定数据库的复杂专有语法）。
   - 每张表和关键列在迁移脚本或模型定义中必须写明**简体中文注释**，说明它守住哪条契约（例如为什么 `outcome` 在 `state != 'ended'` 时必须为 `NULL`）。

---

## 5. 质量、测试与交付验证标准

1. **短小清晰，拒绝过度抽象**：
   - 保持函数单一职责和浅层嵌套，早返回（early return）处理异常分支；不为只用一次的逻辑强行造抽象基类或工厂层。
2. **按层测试，不拿模拟当真运行**：
   - `core/` 的规则测试必须在零外部依赖下运行通过；
   - 涉及 `adapters/`（如 PostgreSQL 事务竞态、SQLite 串行写、MinIO 上传校验、容器沙箱隔离）时，必须在对应真实组件或明确标识的集成测试中验证，并在提交结果时**区分“已跑通的实测项目”和“未验证的环境前提”**。
3. **如实汇报，证据先于结论**：
   - 任何阶段宣称完成前，必须实际运行对应命令（如 `pytest`、配置检查或端到端脚本）并确认无跳过关键断言后，再报告通过；未运行的检查不得声称通过。

---

## 6. 配置模板与环境变量同步规范（强制自动维护）

为保证本地启动、新成员上手与多 Agent 协作始终“看模板就能配对”，凡涉及运行配置或环境变量的代码改动，必须同步维护示例模板：

1. **配置改动必须同步更新模板**：
   - 在任何服务中新增、修改或删除 YAML 配置项（如 `bootstrap/config.py` 中的校验字段）或环境变量引用（`*_env`、启动脚本/服务读取的变量）时，**必须在同一次提交/改动中同步更新**对应的 `*.example.yaml` 与 `.env.example`（例如 `services/agent-worker/config/worker.example.yaml`、`services/agent-worker/.env.example`、`services/capability-hub/config/capability-hub.example.yaml`、`services/capability-hub/.env.example`、`apps/gateway/config/gateway.example.yaml`、`apps/gateway/.env.example`）。
2. **模板必须自带简体中文说明**：
   - 每一个配置键和环境变量上方都必须用简体中文写清楚：**用途（做什么的）、是否必填、合法取值/格式示例、默认值及安全边界**（如哪些字段只能填环境变量名、哪些凭据严禁入沙箱）。
3. **严禁真实凭据与破坏默认可测试性**：
   - 示例模板中绝不允许写入真实密钥、生产密码或个人邮箱/内网真实 IP；占位值必须安全无害。
   - 保持 `*.example.yaml` 与自动化测试契约兼容（例如新增可选能力块且需要额外环境变量时，在默认测试引用的示例文件里保持注释说明或同步更新对应配置测试），改完模板后必须重跑配置与集成测试确认通过。

## 7. 代码契约与数据迁移分开处理

- 每项运行时行为以一个明确契约为准。端口、生产实现和测试替身统一签名，同类数据统一结构与命名。
- 旧数据、旧摘要和废弃字段通过独立迁移、回填或离线清理处理。禁止为旧数据在主流程加入双读、字段别名、签名反射或静默兜底。迁移是否执行由数据处置任务决定。
- 必须维持旧调用方协议时，在入口边界显式转换并测试，再将统一结构交给应用层。专项业务规则集中在对应规则实现里，通用流程只消费所需的输入、约束和结果。
- 只有当前调用方需要的扩展点才进入代码。发现契约靠旁路或例外才能成立时，先修正契约及调用方，再交付。

---

## 8. 前端视觉与设计标准（`apps/web/DESIGN.md`）

所有 `apps/web` 页面、组件、弹窗与状态样式重构及后续新界面开发，**一律以 [apps/web/DESIGN.md](apps/web/DESIGN.md) 为最高设计基准**：

1. **核心色彩与零阴影层级**：
   - 画布使用象牙纸底 `#faf9f5`（`--canvas`），浅色卡片与控件底色使用燕麦色 `#f5f4ed`（`--surface-card`）与 `#e8e6dc`（`--surface-strong`），主文字与主按钮填充使用柔黑 `#141413`（`--primary` / `--ink`），深色检查台与收尾页脚区使用 `#141413`（`--surface-dark`）+ `#262624`（`--control-dark`）+ `#3d3d3a`（`--hairline-dark`）。
   - **禁止使用投影（`box-shadow`）和额外彩色品牌主色装饰按钮/链接**：层级完全通过底色台阶（Ivory → Oat Card → Oat Strong → Dark Ink）和 `1px` 细线（`#dedcd1` / `#c2c0b6`）表达。
2. **排版与字体系**：
   - 界面、标题、按钮与筛选控件使用 Sans（`Inter` / 中文无衬线兜底）；声明句后半段、长文答复、Markdown 正文与引导语使用 Serif（`Source Serif 4` / 中文衬线兜底）；数量统计、表头、版本号与摘要校验使用全大写 Mono（`JetBrains Mono`）。
   - 保留签名级 **Sans 粗体起手句 + 同字号 Serif 延续句（`-0.41px` 字距）** 排版风格；按钮、胶囊、标签和元信息一律不用衬线体。
3. **控件几何尺度（不得随意放大或套框）**：
   - 顶栏导航胶囊（`nav-pill`）、筛选标签页与小号按钮/下拉框保持 `28px` 高度（搜索输入 `30px`）；主次动作按钮保持 `36px` 高度、`10px` 圆角（`--rounded-md`）。
   - 列表项之间通过 `1px` 顶/底分割线区分，禁止给列表里的每一条子项再套带边框的独立小盒。
