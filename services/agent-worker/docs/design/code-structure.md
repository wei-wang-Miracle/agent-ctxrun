# Agent Worker 代码结构与配置设计

本文面向实现者和维护者。将现有洋葱架构落到 Python 3.12 的包结构，明确一次执行的各类决策由谁负责，以及更换部署组件时如何保持恢复语义。对外状态与接入行为以职责契约为准。 [职责契约](../superpowers/specs/2026-12-07-agent-worker-design.md) · [架构设计](system-architecture.md) · [交付路线图](../roadmap.md)

## 1. 设计决定

采用 `src/` 下直接包含 `core`、`application`、`adapters`、`bootstrap` 等顶层包的结构，并通过配置驱动启动组装。统一服务入口进入应用层，应用层负责执行和监督，核心层负责根据事实裁决。LangGraph、LangChain、数据库、MinIO、沙箱和可选能力通过端口接入。服务入口与执行循环可以同进程运行，应用层控制通道独立于图节点。

部署者可以通过 YAML 选择已有实现和调整运行参数。调用方通过执行入口传入目标、系统提示词、上下文、可信归属和资源授权。两类输入的生命周期不同，分别校验。业务状态、派发条件和终态依据执行契约由内核判定。

## 2. 目录与职责

下列目录表示完整设计的归位（直接落位于 `agent-ctxrun` Monorepo 的 `services/agent-worker/` 下，避免后续搬迁路径）。每个阶段只创建当前有职责和可验收行为的模块。

```text
agent-ctxrun/services/agent-worker/
├── pyproject.toml                  # 安装、依赖与服务启动入口
├── config/
│   ├── worker.example.yaml          # 默认 PostgreSQL 的示例配置
│   └── worker.sqlite.example.yaml   # 单用户、单进程的示例配置
├── src/
│   ├── core/
│   │   ├── execution.py            # 状态、指令、动作、证据与终态的规则
│   │   ├── budget.py               # 预算出口、进展判定与窗口边界
│   │   └── coverage.py             # 分片覆盖、重叠与可复用条件
│   ├── application/
│   │   ├── control.py              # 创建、跟进、暂停、取消、查询和取产物
│   │   ├── execution.py            # 单轮推进编排、动作裁决与提交卡口
│   │   ├── verification.py         # 候选产物检查、证据生成与核验结果
│   │   ├── supervisor.py           # 调度、执行者租约、运行句柄与中断
│   │   ├── recovery.py             # 现场校准、未知动作核实与安全续跑
│   │   ├── context.py              # 上下文装配、原文引用、续写与截断处理
│   │   ├── dependencies.py         # 依赖校验、按需取现场与覆盖复用
│   │   ├── capabilities.py         # Skill 选择、版本约束与外部工具接入
│   │   └── ports/                  # 应用所需的编排、模型、存储、执行契约
│   ├── adapters/
│   │   ├── inbound/                # 统一入口协议、请求与回执映射
│   │   ├── graph/                  # LangGraph 节点、图状态及检查点映射
│   │   ├── models/                 # LangChain、供应商消息与结束原因映射
│   │   ├── persistence/            # PostgreSQL / SQLite 业务事务与迁移
│   │   ├── runtime/                # A 阶段进程内触发器；后续运行时适配
│   │   ├── objects/                # MinIO 对象读写与完整性校验
│   │   ├── sandbox/                # 沙箱、输入投影、内置工具及进程终止
│   │   └── capabilities/           # Skill 资料加载与外部工具协议适配
│   └── bootstrap/
│       ├── config.py               # YAML 加载、校验、密钥引用解析
│       └── composition.py          # 已登记组件的选择、组装与生命周期
└── tests/                           # 核心规则、适配器契约、调用方场景
```

| 位置 | 拥有的决策或事实 | 边界交接 |
| --- | --- | --- |
| `core` | 哪个意图有效、动作是否允许、证据是否满足、能否结束、覆盖能否复用 | 接收值与事实，返回裁决。与框架、环境变量及持久化格式解耦 |
| `application/control.py` | 对外受理结果。可信归属校验、去重与冲突、依赖创建前校验、查询视图 | 先提交受理再发出执行唤醒。A 使用进程内触发适配器；B 起由监督器接管。调用方按统一入口取得 `execution_id`、回执、产物引用 |
| `application/execution.py` | 编排单轮推进，核对意图版本与执行代次，组织提议、派发、核验和提交卡口 | 图节点调用应用步骤。派发与提交分别通过业务端口执行，产物检查交给 `verification.py` |
| `application/verification.py` | 对固定版本的候选产物执行适用的沙箱外核验，生成绑定输入、规则和产物版本的证据；A 阶段包含内置文件可读性、格式和记录数等基础检查 | 从受信存储/文件端口读取候选版本并返回结构化证据，不以模型自检脚本的退出码代替基础核验 |
| `application/supervisor.py` 与 `recovery.py` | 监督器负责谁能执行、何时中断。恢复负责从哪个已确认边界继续 | 监督器持有租约与运行句柄。恢复读取业务事实、对象清单与检查点参考，将校准结果交回执行用例 |
| `application/context.py`、`dependencies.py`、`capabilities.py` | 上下文视图、依赖复用和专业能力各自负责其场景。共享内核裁决 | 交回有界输入、候选分片、做法或工具提议，统一经过执行用例的派发与核验 |
| `adapters` | 协议和具体 I/O。数据库提供原子条件提交，沙箱落实 OS 隔离，模型返回结构化提议与流结束事实 | DTO、容器句柄、数据库行和对象键在适配边界转换。实际提交状态由业务事务确认 |
| `bootstrap` | 选择实现、校验组合、初始化资源并统一关闭 | 注入已校验的策略和端口。SQLite 模式由此处构造一个进程内 `SQLiteWriteCoordinator`，同时注入业务仓储与图检查点适配器；图适配器使用遵守该协调器的项目检查点包装器，不另行创建绕过队列的写连接。A 阶段装配进程内触发器，B 阶段改为装配监督器。测试可注入替身，经同一应用用例验证规则 |

### 依赖与执行路径

```text
代码依赖   bootstrap → adapters → application → core
                            └────→ application.ports

执行推进   入站适配器 → control → 业务事务 → supervisor
           supervisor → execution → ExecutionGraphPort → LangGraph 适配器
           LangGraph 节点 → 应用步骤契约 → 派发 / 核验 / 提交

恢复推进   supervisor 领取执行 → recovery 读取账本与清单
           → 核实未决动作、校准图视图 → execution 推进或重建
```

`application.ports` 隶属于应用层。图端口表达推进、恢复、重建，图适配器使用应用层定义的步骤契约进入统一执行路径。适配器之间的工作通过应用用例串联。业务存储端口表达「按当前代次与有效意图确认本批」等原子意图，让应用用例能区分提交成功、指令抢先、代次失效和终态已落库。PostgreSQL 和 SQLite 在各自的事务机制中实现相同判据。

例如，写文件动作返回后，执行用例先固定候选版本并执行适用的服务侧核验。可修复的问题返回执行循环。需要保存对象时，登记发布保护后上传并回读校验，同一版本的核验证据与对象清单经业务事务确认，满足收尾条件时一并提交终态。若第七批已确认而图快照仍停在第六批，`recovery` 按第七批的业务记录恢复，图适配器从校准后的位置推进。控制指令通过独立的 `control` 和 `supervisor` 受理与中断，数据库代次与意图门禁约束任何迟到的提交。 [运行时序与持久化边界](system-architecture.md)

### 首版入站协议

A 阶段对外采用 **HTTP REST + JSON**：创建执行和提交跟进使用 JSON 请求与 JSON 回执；小型附件通过 multipart 上传；进度与状态通过查询接口轮询；产物通过下载接口以流式响应返回。创建请求快速返回执行标识，不让 HTTP 请求连接承载模型执行时长。首版不引入 SSE，也不定义浏览器会话或 WebSocket 协议。

HTTP 只负责传输和认证上下文的映射，应用层仍使用与协议无关的请求值及用例。后续若新增 SSE，只作为相同进度记录的通知通道，不成为状态或交付物的权威来源；断线后仍可通过 REST 查询恢复。大体积上传与分片传输按 C1 的容量设计演进。

### A 到 B 的唤醒实现演进

A 阶段不提前实现租约、接管和进程中断机制。`control` 在持久化创建记录后，通过 `ExecutionTriggerPort` 唤醒进程内异步触发器，由它启动 `execution` 用例；这是单进程原型闭环，不承诺进程重启后自动恢复。B 阶段由 `WorkerSupervisor` 替换该端口实现，负责领取执行、租约与代次、运行句柄、中断和恢复。`control` 与 `execution` 的业务职责和调用契约不变，变化限于启动组装选择的运行时适配器。

## 3. 配置驱动的范围

DeerFlow 会集中加载 YAML，检查版本、解析环境变量、应用默认值并做模型校验。它还允许模型、沙箱和部分工具通过 `use` 指定 Python 实现，数据库选项覆盖 `memory`、`sqlite` 和 `postgres`。本项目沿用集中加载、类型校验、分环境配置和按配置选组件的方式。组件由启动代码用稳定标识匹配已登记实现。新实现随代码和依赖发布，之后可用配置切换，便于单人维护时从配置直接追溯到实现和测试。Worker 默认 PostgreSQL，SQLite 用于单用户单进程。 [DeerFlow 配置加载](../../../../../deer-flow/backend/packages/harness/deerflow/config/app_config.py#L473) · [数据库选项](../../../../../deer-flow/backend/packages/harness/deerflow/config/database_config.py#L144) · [实现解析](../../../../../deer-flow/backend/packages/harness/deerflow/reflection/resolvers.py#L25)（本地提交 `55dea39d9`）

| 来源 | 适用内容 | 生效边界 |
| --- | --- | --- |
| 部署配置 | 数据库、MinIO、模型及沙箱适配器、执行并发、预算策略、C2 已部署能力 | 启动时形成一份只读配置。部署了某项能力，仅表示服务具备相应适配器 |
| 单次执行输入 | 系统提示词、目标、输入、上下文、归属、`dependencies` 与后续业务指令 | 创建时或跟进被持久化接纳时纳入当前意图。Worker 补充当前时间和内核执行约束 |
| 本次有效授权 | 开放的 Skill 名称、外部能力及有效凭据 | 由可信接入传递，在使用和派发时核对。搜索、读取、下载和 API 请求分别裁决 |
| 内核执行约束 | 任务空间可写、用户原件只读、沙箱禁网、指令竞态裁决、证据及终态门禁 | 随代码契约生效。沙箱适配器以 OS 隔离强制执行，基础核验由沙箱外的服务执行 |

内置 `read`、`write`、`bash` 随 Worker 提供，对当前任务自动可用，受同一归属与沙箱约束。C2 开始时可让部署只登记搜索适配器，调用方仍需给本次执行授予搜索权限。当前任务只授予搜索时，即使后续部署新增下载适配器，该任务也只有搜索权限。Skill 内容可以提出下载做法，内核按实际授权裁决。 [Skill 与工具边界](C2-capabilities.md)

### 配置形态

以下是用于评审的生产配置示例。字段与组件标识随各阶段的实现和验收落地。

```yaml
version: 1
worker:
  max_concurrent_executions: 4
  tenancy: multi_user

database:
  backend: postgres
  dsn_env: AGENT_WORKER_DATABASE_DSN

objects:
  backend: minio
  endpoint: minio.internal:9000
  bucket: agent-worker
  access_key_env: AGENT_WORKER_MINIO_ACCESS_KEY
  secret_key_env: AGENT_WORKER_MINIO_SECRET_KEY
  retention_days: 7  # 无正式引用且解除发布保护后的默认回收保留期

model:
  adapter: langchain_openai_compatible
  endpoint_env: AGENT_WORKER_MODEL_ENDPOINT
  name: worker-default-model
  api_key_env: AGENT_WORKER_MODEL_API_KEY

sandbox:
  adapter: container
  image: agent-worker-sandbox:1

budget:
  defaults:
    # 具体可配置预算项由阶段验收后定型；任务创建时固化实际策略
    max_model_steps: 40
    max_output_tokens: 16000

# B 阶段启用；A 阶段由进程内触发器执行，不读取租约参数
supervisor:
  lease_seconds: 30
  heartbeat_seconds: 10
  control_poll_seconds: 2
  process_termination_grace_seconds: 5

# 部署可用实现清单，不代表某次执行已获授权；首版可省略或为空
capabilities: []
```

上例中的数值展示配置归属，不在此锁定最终默认值；租约、轮询和终止宽限期属于 B 阶段参数，预算字段及模型 Token 口径需要在相应验收后定型。`capabilities` 只登记部署可用适配器，调用方为单次执行授予的 Skill/工具权限仍由请求与控制面决定。对象保留期遵循已确定的 7 天规则，正式引用和发布保护优先于回收。

SQLite 示例选择 `database.backend: sqlite`，设置数据库文件路径和 `worker.tenancy: single_user`，以单 Worker 进程运行。该模式使用 WAL、短事务与同一进程内串行写入入口，业务记录和 LangGraph 检查点都经过该写入入口。启动时对数据库路径获取进程间独占锁，同一路径已有服务实例时拒绝启动。`SQLiteWriteCoordinator` 串行承接业务记录与检查点的写操作；图检查点适配器须通过 composition 注入的协调器写入，不得另建独立写连接。两个数据库模式使用相同的对象存储职责和执行契约。 [部署与恢复规则](B-reliability.md)

### 加载、验证与生效

预算、工具超时和并发等部署策略可以由受校验的参数表达。预算在任务创建时由 Worker 选定，调用方通过阶段交付和新执行继续未完工作。保留与清理由既有的业务引用和发布保护规则判定。

1. 启动参数 `--config` 优先于 `AGENT_WORKER_CONFIG_PATH`，两者均未设置时，读取工作目录的 `worker.yaml`。选定文件后，各相对资源路径以该文件所在目录为基准。
2. 用 PyYAML 的安全加载器解析单份 YAML，加载器遇到重复键时报错。再依据 `version` 选择 Pydantic 配置模型，校验字段类型并拒绝未知字段和不支持的版本。每种后端仅接受该后端所需的字段。`*_env` 字段只指定环境变量的名称，组装时从该名称取值，错误信息只报告配置路径和缺项。
3. 校验跨字段组合及组件可用性，绑定数据库、检查点存储、模型、MinIO 和沙箱等实现。缺必填参数、组件未登记、SQLite 与多租户组合冲突，或必需资源初始化失败时，服务在开始受理前报错。诊断与配置摘要仅输出非敏感字段。
4. 运行中的各组件消费注入的参数或本次业务事实。改 YAML 后通过重启切换配置。数据库后端、存储位置或对象命名空间的切换要先完成显式迁移并校验清单的可读性，再接受提交和接管。生产部署支持 `all`（入口与执行循环同进程）、`api`（只提供入站服务）和 `worker`（只运行执行监督器）三种进程角色，由启动 CLI 选择；A 阶段只启用 `all`。PostgreSQL 支持多进程角色组合，SQLite 限单实例。`max_concurrent_executions` 约束每个 Worker 进程同时运行的执行数。

### 重启时配置与现场如何对账

| 变化 | 同一次执行如何处理 |
| --- | --- |
| 并发容量或部署连接参数更新 | 重启后使用新容量或连接。恢复仍以同一业务账本及对象清单为准 |
| 默认预算调整 | 创建执行时将实际预算策略与累计消耗作为业务事实保存。活执行继续原预算，新执行采用当前默认策略 |
| 默认模型或上下文配置调整 | 记录实际使用的模型标识、可取得的版本和任务所需的窗口策略。恢复时按已记录标识解析适配器并检查能力。模型别名改指其他实现时需要重新确认兼容性。已确认事实继续有效。必需条件无法满足时，按可补救性进入等待补充或失败。新执行使用当前默认设置 |
| Skill 或工具配置变化 | Skill 继续使用已记录版本，并核对当前实际授权。缺少原版本或必要授权时按契约暂停或明确失败，换版须由有效指令触发。旧工具操作依原标识和协议核实；适配器不可用时保留未知事实 |
| 图或检查点结构变化 | 业务记录作为权威源。检查点结构不兼容时，按已确认意图、动作、证据、预算与清单重建图视图 |

只保存恢复必需的非敏感配置事实。数据库、对象存储及模型服务的凭据留在对应服务适配器。外部操作的临时授权材料按本次授权的生命周期处理。跨执行依赖可读取获准的持久化事实和产物，其新权限和预算由本次执行建立。 [依赖复用规则](C1-capacity.md) · [恢复规则](B-reliability.md)

## 4. 实施顺序与验证入口

| 阶段 | 代码落点 | 可验收结果 |
| --- | --- | --- |
| A · 独立内核 | 逐步建立 `core`、控制与执行用例、`verification`、协议适配器和启动组装；使用进程内触发器，不提前引入 `supervisor` | 先跑通 REST 对话，再加入内置工具及真实隔离，最后交付经独立核验的小型文件结果。PostgreSQL + MinIO + 沙箱均经配置组装；没有 C2 能力时内置工具正常工作 |
| B · 可靠执行 | 以 `WorkerSupervisor` 替换 A 的进程内触发器，增加租约、恢复、业务事务和检查点对账，接入 SQLite 单进程配置及 API/Worker 分角色启动 | 原标识可重连、接管和恢复。命令阻塞时仍能受理控制。SQLite 仓储与图检查点共用受控串行写协调器，错误部署组合在受理前明确失败 |
| C1 · 容量增强 | 增加覆盖规则、依赖用例和上下文管理，扩充现有对象与模型端口的场景覆盖 | 批次上传增量分片，检查点落后时从清单恢复。长正文能续写，半截工具参数零派发 |
| C2 · 专业能力 | 增加 `capabilities` 用例与对应适配器登记 | 已登记下载能力但任务只有搜索授权时，下载派发为零。恢复遇到旧 Skill 不可用时遵守版本门禁 |
| D · 联合验收 | 跨适配器契约场景与真实部署验证 | 更换配置后验证接管、恢复、隔离、既有授权与预算。通过实际调用入口核验回执与下载产物 |

实现阶段的结构检查覆盖向内依赖，以及框架类型是否跨过适配边界。配置契约检查覆盖路径优先级、重复键、未知组件、缺环境变量、SQLite 组合约束和无 C2 能力默认路径。恢复测试分别验证旧执行继续遵守已保存预算、图快照按业务账本校准，以及撤销授权后实际派发次数。 [联合验收](D-assurance.md)
