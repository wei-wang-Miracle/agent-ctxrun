# agent-ctxrun 平台架构：包结构、职能划分与调用链

**文档定位：** 本文面向后续接手实现各模块的开发工程师与 AI 助手，定义整个 **`agent-ctxrun`** 平台（**Harness = Runtime + Context**）的顶层包结构、服务职能边界与跨服务调用链。

> **核心理念：** `agent-ctxrun` 把智能体执行拆成两半——**Runtime（`agent-worker`）** 是唯一的执行与工具派发内核，负责在硬隔离边界内把单次执行推进到可验证的结束状态；**周边能力服务（`memory-service`、`knowledge-service`、`capability-hub`）** 分别从外部为运行时供给记忆、知识与技能/工具能力上下文；**`gateway`** 作为面向 Web 与外部产品调用方的统一入口，负责身份、会话与上下文装配。

相关底层设计基线：
- [Agent Worker 职责契约](../../services/agent-worker/docs/superpowers/specs/2026-12-07-agent-worker-design.md)（Runtime 对外行为不可违背的底线）
- [Agent Worker 架构设计](../../services/agent-worker/docs/design/system-architecture.md) · [代码结构与配置设计](../../services/agent-worker/docs/design/code-structure.md)
- [A 阶段分步搭建清单](../../services/agent-worker/docs/superpowers/plans/2026-12-08-phase-a-steps.md) · [开发与注释规范](../../AGENT.md)

---

## 1. 平台 Monorepo 包结构与职能总览

```text
agent-ctxrun/
├── apps/
│   ├── web/                    # 前端交互应用（只对接 gateway，不直连任何后端 service）
│   └── gateway/                # 面向 Web 与外部产品调用方的统一入口：用户认证、会话管理、上下文预装配并调用 agent-worker
├── services/
│   ├── agent-worker/           # 【Runtime】唯一执行内核：沙箱隔离、执行状态机、账本、工具派发、断点恢复与独立验货（首阶段直接落位于此）
│   ├── memory-service/         # 【周边能力】跨任务记忆管理：事实抽取、去重合并、冲突处理、检索与遗忘
│   ├── knowledge-service/      # 【周边能力】知识库管理与检索（RAG / 全文 / 图谱等均可作为内部实现）
│   └── capability-hub/         # 【周边能力】Capability Hub：Skill 编目与不可变版本分发、HTTP API Tool 注册中心与群组授权
├── contracts/                  # 跨服务传输契约（定义外部 API 与 DTO，不作为内部共享领域模型或表结构）
│   ├── api/                    # OpenAPI / 接口协议与错误语义定义（gateway ↔ 各 service、web ↔ gateway）
│   └── schemas/                # 跨服务传输数据结构（如 ExecutionSubmit、Outcome、SkillRef、KnowledgeHit 等）
├── deploy/                     # 容器编排、环境变量模板、基础设施配置（PG / MinIO / 沙箱镜像）
├── docs/                       # 平台架构文档与各服务设计基线
└── scripts/                    # 本地联调、契约校验、数据备份与验收脚本
```

### 各包核心职能与“刻意不管什么”

| 模块 | 核心职能（做什么） | 严格边界（刻意不管什么） | 独立数据归属 |
| --- | --- | --- | --- |
| **`apps/web`** | 对话界面、文件上传/下载入口、执行进度与产物展示、暂停/纠偏/取消交互 | **不保存任何服务凭据**，不感知沙箱路径，不自行拼接 `user_id` 越权访问 | 仅浏览器本地 UI 状态 |
| **`apps/gateway`** | 面向 Web 与外部产品调用方的统一入口：用户认证、会话（`session_id`）管理、维护 `session ↔ execution_id` 映射、调用 `memory-service`/`capability-hub` 预装配上下文并代理 Skill/Tool 管理、向 `agent-worker` 传递可信 `user_id` 与范围受限的授权声明、处理跨执行接续（`dependencies`），以及决定何时向 `memory-service` 提交记忆候选（内部服务间调用按各自契约直连，周边服务可保留独立管理入口） | **不拥有模型执行循环与工具派发权**，不跑沙箱，不直接读写任何 `service` 的数据库，不自行实现记忆抽取/去重算法，不替业务强行代理 Worker 的终态裁决 | 账号、会话消息流、业务任务编排记录 |
| **`services/agent-worker`**<br>*(Runtime)* | 唯一执行出口：把单次执行推进到可验证终态（`running` / `paused` / `ended`）；校验可信调用方与授权范围；管理沙箱硬隔离、`epoch` 租约、`request_id` 去重、分批恢复与独立核验 | **不管理用户账号与登录态**；不扫会话猜测输入归属；不做跨任务长期记忆；不自行授予自己权限；不替换调用方决定的业务规则 | 执行账本 DB（含 LangGraph checkpoint）、MinIO 产物、任务沙箱 |
| **`services/memory-service`**<br>*(周边能力)* | 跨任务记忆全生命周期管理：从候选材料中抽取记忆事实、去重、合并、冲突处理、按 `user_id` 检索与遗忘 | **不直接参与单次执行循环控制**，不被 `agent-worker` 内核直接写入 | 记忆向量库 / 记忆关系库 |
| **`services/knowledge-service`**<br>*(周边能力)* | 文档入库切片、索引、权限过滤、多路检索（RAG 等）与溯源引用返回 | **不拥有工具授权裁决权**；被 Worker 检索时受 `user_id` 与本次查询配额限制，返回内容只作为数据 | 知识库文档与索引库 |
| **`services/capability-hub`**<br>*(周边能力 · Capability Hub)* | 统一承载 Skill 市场（元数据编目、不可变版本发布如 `v1.2.0`、脚本/资料完整性校验与只读包分发）、HTTP API Tool 注册中心（脱敏目录与受控 `/runtime-spec` 下发）与个人/群组授权；环境变量主名 `CAPABILITY_HUB_*` 并兼容回退旧 `SKILL_HUB_*` | **不负责授予某次执行权限**，也不跳过 Worker 的版本锁（冷恢复遇到版本下线须由 Worker 报停）；公共接口绝不泄露 Tool 明文鉴权 KV | PostgreSQL `ctxrun` 复用库内 `skill_*` / `tool_*` 职能表域与 MinIO `agent-worker` 复用桶独立前缀 |
| **`contracts/`** | 统一跨服务传输 API、错误语义与核心字段字典（`execution_id`、`request_id`、`user_id`、`state`、`outcome` 等全平台同名同义） | **不作为各服务内部 ORM 或领域模型的强制共享库**，各服务内部自主映射与持久化 | 纯跨服务传输契约 |

> **关键独立性原则：** `services/agent-worker` 必须永远保持一个可独立测试、独立启动的 Python 包。**即使移除 `apps/` 与全部周边能力服务，`agent-worker` 的内核单测、无扩展端到端基线测试与契约替身测试依然能全部通过**；各扩展能力的真实联调测试才依赖对应周边服务。

---

## 2. 跨服务核心调用链（AI 实现必读）

> **跨服务通信铁律：** 所有**跨服务通信**（`apps/*` 与 `services/*` 之间）都通过 `contracts/` 定义的服务契约进行，**严禁跨服务直接访问对方数据库或对象存储**；单个服务内部遵循自身的模块依赖与端口边界（例如 `agent-worker` 内部的洋葱架构进程内调用）。

### 调用链一：正常执行主链路（`gateway` 预装配上下文 + `agent-worker` 执行 + 事后沉淀记忆）

```mermaid
sequenceDiagram
    autonumber
    actor User as 用户 (apps/web)
    participant GW as apps/gateway
    participant MEM as services/memory-service
    participant HUB as services/capability-hub (Capability Hub)
    participant WK as services/agent-worker (Runtime)
    participant KN as services/knowledge-service

    User->>GW: 1. 发起请求（会话ID + 目标 + 附件 + 勾选能力）
    Note over GW: 校验用户登录态，确定可信 user_id 与当前权限集

    par 上下文预装配（均带 user_id 隔离）
        GW->>MEM: 2a. 检索与本次目标相关的跨任务长期记忆
        MEM-->>GW: 返回记忆片段（只读文本；失败时按网关策略降级跳过）
    and
        GW->>HUB: 2b. 校验本次开放的 Skill / Tool 能力目录与允许范围
        HUB-->>GW: 返回开放清单（Skill 名称与约束版本、脱敏 Tool 目录）
    end

    GW->>WK: 3. 经可信通道提交执行（request_id, user_id, 目标, 记忆上下文, 开放Skill清单, 授权列表与范围受限的本次授权声明, 附件）
    WK-->>GW: 核验可信来源后立刻返回 execution_id 与「已受理」回执（不阻塞 HTTP）
    GW-->>User: 返回任务已提交（可轮询/订阅进度）

    Note over WK: 以下在 Worker 内部执行循环（带沙箱与账本）
    opt 本次开放了 Skill 或注册 Tool 且模型决定启用
        WK->>HUB: 4a. 按名称与允许版本只读拉取 Skill 包（锁定版本号），或凭服务令牌拉取已授权 Tool 的 runtime-spec
        HUB-->>WK: 返回不可变 Skill 资料与脚本（只读投影进沙箱）或受控 Tool 运行时定义（仅驻留 Worker 内存）
    end
    opt 模型提出知识检索 且 本次获准 knowledge_search 权限
        WK->>KN: 4b. 携带可信 Worker 实例身份 + 网关签发的受限授权声明检索知识库
        Note over KN: 独立验签并校验 user_id、允许的知识库范围与配额（不信任裸 user_id）
        KN-->>WK: 返回带出处的知识片段（仅作为纯数据进入模型窗口）
    end

    Note over WK: 沙箱计算 → 服务侧独立验货 → MinIO 锁版 → 业务事务提交终态 ended

    loop 轮询或通知获取状态
        GW->>WK: 5. 查询执行状态 / 检查证据 / 产物清单
        WK-->>GW: 返回 state=ended, outcome=complete 及产物引用
    end

    opt outcome 为 complete 或有价值阶段成果（由 gateway 策略决定）
        GW->>MEM: 6. 提交本次对话与结果摘要作为记忆候选
        Note over MEM: memory-service 负责抽取、去重、合并、冲突处理并落库
        MEM-->>GW: 记忆处理完成
    end

    GW-->>User: 7. 展示答复并提供产物下载入口
```

**这条链路定死的三条归属红线：**
1. **`memory-service` 独立管记忆，只和 `gateway` 对话**：`gateway` 只决定“是否提交记忆候选以及送出哪些结果”，**记忆事实的抽取、去重、合并、冲突处理与遗忘全部留在 `memory-service` 内部**；`agent-worker` 不在内核里读写跨任务长期记忆。
2. **`capability-hub`（Capability Hub）是“授权在前、拉取在后”**：`gateway` 决定**允许用哪几个 Skill 与已注册 HTTP Tool**；`agent-worker` 在用到时再去 `capability-hub` 拉取确定版本的 Skill 包（把版本号记进账本并只读投影进沙箱）或通过内部受控端点 `/runtime-spec` 拉取已授权 Tool 运行时定义（明文鉴权 KV 仅驻留内存、严禁落库或入沙箱）。冷恢复时 Skill 只认已锁定版本，不静默换版。
3. **`knowledge-service` 只是受控工具**：若无需实时检索，`gateway` 可在提交前预检索并塞入上下文；若需要执行中多轮检索，则由 `gateway` 授予权限后，由 `agent-worker` 作为外部工具按需调用（计入执行预算）。

---

### 跨服务安全、信任分级与故障降级边界

1. **授权如何可信地到达 `agent-worker` 与周边服务**：
   - **Gateway → Worker**：`user_id` 与授权列表不能只是裸 HTTP 请求里可由任意客户端伪造的普通字段。`gateway` 与 `agent-worker` 之间必须通过**可信服务间鉴权通道**（如服务间签名令牌、mTLS 或部署层内网可信凭据）传递；`agent-worker` 仅接受来自已认证 `gateway` 的 `user_id` 声明，并在内部按该 `user_id` 与本次授权清单独立核对每一步动作。
   - **Worker → Knowledge Service（受限范围授权声明）**：仅靠请求里带一个裸 `user_id` 不足以代表查询授权。`gateway` 须在提交执行时下发**可验证、范围受限、带有效期的本次授权声明**（明确签发方、关联的 `user_id`/`execution_id`、允许访问的知识库/集合范围及配额）；Worker 检索时向 `knowledge-service` 同时传递**可信 Worker 实例身份 + 该受限授权声明**，由 `knowledge-service` 独立验签并校验范围与配额。**严禁 `knowledge-service` 仅信任裸 `user_id`，也严禁把 Worker 的长期服务凭据当成用户的全库权限；同时该授权声明不进沙箱、不进检查点、不进日志。**
2. **周边服务返回内容的信任分级**：
   - **纯数据**（`memory-service` 与 `knowledge-service` 返回的检索文本）：只作为上下文材料，绝不能修改执行优先级、扩大文件范围或授予额外工具权限。
   - **专业指引与受限脚本**（`capability-hub` 返回的 Skill 包）：可提供步骤与专项检查，但仍受沙箱只读挂载、禁网与本次工具授权的硬约束，不可覆盖内核规则。
   - **有效授权**：仅来自可信 `gateway` 本次提交或运行时有效补充指令里的明确授权。
3. **周边能力服务不可用或超时时的处理**：
   - **`memory-service` 异常**：是否跳过记忆检索或延后补写沉淀，由 `gateway` 的产品策略决定，**不阻塞 `agent-worker` 接受并执行主任务**。
   - **`knowledge-service` 异常**：作为外部工具调用失败，严格遵循 Worker 外部工具契约（临时故障有限重试、无匹配交由模型改词或结束、写/状态不明按未知处理）。
   - **`capability-hub` 异常、已锁定 Skill 版本下线或目标 Tool 已停用**：Skill 遵循 C2 契约——在需要使用该 Skill 的步骤前保存现场、进入 `paused` 并指明所缺 Skill 版本，由调用方决定换版或调整要求，不静默降级；已停用（`410`）或未授权（`403`）的 Tool 直接拒绝执行，不静默跳过。

---

### 调用链二：运行中补充、纠偏、暂停、取消与 `incomplete` 接力

```mermaid
sequenceDiagram
    autonumber
    actor User as 用户 (apps/web)
    participant GW as apps/gateway
    participant WK as services/agent-worker

    User->>GW: 在会话里发「改成只留最新一条」或点击「暂停 / 取消」
    Note over GW: 根据会话上下文确定目标 execution_id，生成幂等 request_id
    GW->>WK: 经可信通道提交控制指令（execution_id, user_id, request_id, 新要求/控制类型）

    alt execution 仍存活 (running / paused)
        WK-->>GW: 落库受理并返回「已受理」回执（不阻塞等模型返回）
        Note over WK: 控制面唤醒监督器，短事务拦截失效派发/强杀超时子进程，更新 intent_version
        GW-->>User: 提示指令已受理，可刷新最新状态
    else execution 已处于 ended（如刚巧 complete 或已 incomplete）
        WK-->>GW: 返回终态门禁拒绝（附原 outcome 及产物清单）
        Note over GW: 由 gateway 决定业务策略：提示用户，或发起一笔新执行
        opt 用户选择在阶段成果上继续推进
            GW->>WK: 创建新执行（新 request_id, dependencies=[旧 execution_id], 新预算与有效授权）
            WK-->>GW: 返回新 execution_id
        end
    end
```

**关键设计原因：**
- **为什么 `gateway` 维护 `session ↔ execution_id` 映射**：终端用户只管在聊天窗口里发消息或点按钮，不该让用户手动选 `execution_id`。`agent-worker` 也绝不反过来扫描 `gateway` 的会话表猜测归属。
- **为什么 `ended` 是硬门禁**：哪怕 `gateway` 在页面上展示“继续”按钮，发给后端的也必须是一笔带 `dependencies` 的**全新执行**（新 `execution_id`、新预算、重新评估当前有效授权），绝不能把旧的 `incomplete` 任务重新拉活。

---

### 调用链三：文件上传、隔离加工与产物下载（防越权与防假交付）

```text
1. 上传阶段：apps/web ──(multipart)──▶ apps/gateway ──(可信 user_id 上传输入)──▶ services/agent-worker
                                                                                   └─ 存入 Worker MinIO，只读投影进沙箱

2. 加工核验：agent-worker 沙箱内脚本写到任务工作区 ──▶ 服务侧 verification.py 独立解析核验 ──▶ 锁版写 MinIO 并提交 DB

3. 下载阶段：apps/web ──(下载请求)──▶ apps/gateway (校验会话归属) ──▶ services/agent-worker (核对 user_id + 下载流)
```

- **绝不把 Worker MinIO 预签名直链直接暴露给浏览器越权绕过**：`web` 统一走 `gateway` 下载，或者由 `gateway` 核权后向 `agent-worker` 代理流式拉取（所有外部入口都收口在统一边界内）。

---

## 3. 写给实现者的落地纪律（目录一步到位，服务分步建）

> **当前落地进展：** 第一阶段（`services/agent-worker/`）、第二阶段（`contracts/`、`apps/gateway/`、`apps/web/`、`scripts/dev.sh`）以及第三阶段的 `services/capability-hub/`（原 `services/skill-hub/`，统一承载 Skill 市场、HTTP API Tool 注册中心与群组授权；环境变量优先 `CAPABILITY_HUB_*` 并兼容回退 `SKILL_HUB_*`，PostgreSQL `skill_*`/`tool_*` 表域与 MinIO `agent-worker` 桶复用策略不变）均已按本规范落地；`services/memory-service/` 与 `services/knowledge-service/` 尚未进入实施，继续遵守“进入实施前不建空壳目录”的纪律。

按本规划确定 `agent-ctxrun` Monorepo 根目录结构并分阶段落地各服务，严禁提前创建尚未进入实施的周边服务空壳目录或占位服务，避免未来搬迁改路径，也避免被空服务拖慢节奏：

| 阶段 | 本阶段只落哪些真实目录 | 可判定出口与验收前提 |
| --- | --- | --- |
| **第一阶段：打透 Runtime 主路径** | 仅实际开发 `services/agent-worker/`（按 [A 阶段分步搭建清单](../../services/agent-worker/docs/superpowers/plans/2026-12-08-phase-a-steps.md) 从 `A0 → A4`，并推进 `B` 的基本受理/查询/下载/恢复契约） | 用 `curl` 和测试脚手架验证 Worker 的服务契约。**此时不建 `apps/` 与三个周边能力服务的空壳。** 出口：提交、控制、查询、产物下载与基础中断恢复链路稳定。 |
| **第二阶段：分步挂接薄接入层** | 无需搬迁 `services/agent-worker/`；按需新建最薄的 `contracts/`、`apps/gateway/` 与 `apps/web/` | **无需等 Worker 的 C1/D 全部做完即可挂接。** 出口：真实调用方走完「浏览器提交 → `gateway` 鉴权转发 → `agent-worker` 独立交付 → 浏览器下载成品」；同时 Worker 内核测试依然零外部依赖通过。 |
| **第三阶段：按需接入周边能力服务** | 按需求独立逐项新建并接入：`services/capability-hub/`、`services/knowledge-service/`、`services/memory-service/`（可与 Worker C1/C2/D 并行按需推进） | 每接入一个周边服务，更新对应 `contracts/` 并跑通联调、授权声明验证与故障降级测试；同时回归校验：**去掉该服务或关闭相关授权时，`agent-worker` 的无扩展基线测试依然全部通过。** |

### 实现红线自检清单（提交代码前逐条核对）
- [ ] `agent-worker` 代码是否直接建在 `services/agent-worker/` 下，且没有提前建出 `apps/` 或其他 `services/*` 的空壳目录？
- [ ] 全平台对外接口与核心字段中，`execution_id`、`request_id`、`user_id`、`state`、`outcome` 等是否遵循 [AGENT.md 数据库规范](../../AGENT.md#4-数据库设计规范字段统一职责清晰拒绝过度设计) 的统一命名，且 `contracts/schemas` 未被强行当作服务内部 ORM/领域模型？
- [ ] `apps/web` 是否只调用 `apps/gateway`，没有任何直连后端 `services/*` 的代码？
- [ ] `agent-worker` 是否校验了可信 `gateway` 身份，且调 `knowledge-service` 时传递了可验证的范围受限授权声明，而非裸 `user_id`？
- [ ] 移除周边服务时，`services/agent-worker` 的内核单测、无扩展端到端基线测试与契约替身测试是否仍全部通过？
- [ ] 是否不存在跨服务直接查库或直接读写对方 MinIO 桶的代码？
- [ ] 所有 Python 模块头、类、函数与关键边界注释是否遵循 [AGENT.md 注释规范](../../AGENT.md#3-代码与注释规范核心要求见文知意讲清为什么) 的简体中文“讲清作用与为什么”规范？
