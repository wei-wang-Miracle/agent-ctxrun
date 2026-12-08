# A 阶段分步搭建清单（A0–A4）

本文是 [A 阶段设计](../../design/A-kernel.md) 的渐进式施工计划，按“每次只引入一个新角色/新边界、每一步都能亲手跑出可观测结果”的竖切顺序拆解，所有代码直接建在 `services/agent-worker/` 下（暂不建 `apps/` 与周边能力服务空壳），模块归属严格遵循 [代码结构与配置设计](../../design/code-structure.md)，对外契约以 [职责契约](../specs/2026-12-07-agent-worker-design.md) 为准。当前尚未开始编码，以下清单用于指导逐步搭建和阶段验收。

```text
A0 纯内存内核规则（零框架、零数据库）
 └─▶ A1 配置 + PostgreSQL + 模型 + HTTP，跑通纯对话
      └─▶ A2 真实容器沙箱 + 内置工具，先验隔离红线
           └─▶ A3 MinIO 对象存储 + 文件上传下载，区分“临时输出”与“交卷”
                └─▶ A4 服务侧独立验货员，抓出“模型假核验”与歧义请求
```

---

## A0 · 纯内存内核规则：不用任何外部框架，先看懂“内核怎么拍板”

- **学习目标**：看清洋葱最内层 `core/` 和 `application/ports/` 的边界——不连 PostgreSQL、不装 LangGraph、不接大模型，纯规则也能独立测试。
- **新建文件**：
  - `services/agent-worker/pyproject.toml`（基础项目配置、`pytest` 与包结构声明）
  - `services/agent-worker/src/agent_worker/core/execution.py`（A 阶段所需的状态 `running` / `ended`、终态 `complete` / `failed`、请求去重规则、`complete` 前必做检查门禁）
  - `services/agent-worker/src/agent_worker/core/budget.py`（步数预算判定：包含“最后一步恰好用完额度且验收通过仍判 `complete`”）
  - `services/agent-worker/src/agent_worker/application/ports/`（执行仓储、触发器、模型、对象存储、沙箱的抽象端口定义）
  - `services/agent-worker/tests/core/`
- **亲手见证与验收**：
  - [ ] 在 `services/agent-worker/` 下运行 `pytest tests/core/`，毫秒级验证：
    - 必做检查未通过时拒绝进入 `complete`；
    - 最后一步用尽预算但检查全过时返回 `complete`，超限未完成时按失败退出；
    - 相同 `request_id` 且同内容幂等返回原回执，同号换内容报错冲突。

---

## A1 · 统一入口、配置与纯对话闭环：第一个能用 `curl` 聊天的 HTTP 服务

- **学习目标**：把 `bootstrap`、`inbound`、`persistence`、`runtime`、`models`、`graph` 串成一条最短端到端竖切，先不碰沙箱和文件处理。
- **新建文件**：
  - `services/agent-worker/config/worker.example.yaml`、`services/agent-worker/src/agent_worker/bootstrap/config.py`、`services/agent-worker/src/agent_worker/bootstrap/composition.py`（PyYAML 禁重复键、Pydantic `version` 校验、`*_env` 环境变量解析、缺失报错）
  - `services/agent-worker/src/agent_worker/adapters/persistence/`（PostgreSQL 最小表结构与迁移：执行记录、指令去重回执、步骤记录）
  - `services/agent-worker/src/agent_worker/adapters/runtime/`（实现 `ExecutionTriggerPort` 的最简进程内异步触发器）
  - `services/agent-worker/src/agent_worker/adapters/models/`（LangChain 对接 OpenAI-compatible 模型，将流结束标记转换为结构化事实）
  - `services/agent-worker/src/agent_worker/adapters/graph/`（最简 LangGraph 循环：加载意图 → 模型推理 → 核验 → 结束）
  - `services/agent-worker/src/agent_worker/application/control.py`、`services/agent-worker/src/agent_worker/application/execution.py`、`services/agent-worker/src/agent_worker/adapters/inbound/`（HTTP REST + JSON：创建执行、查询状态与进度、获取文本答复）
- **亲手见证与验收**：
  - [ ] 故意删除配置文件引用的环境变量启动服务，确认在受理请求前就明确报错（错误信息不打印密钥值）；
  - [ ] 用 `curl` 提交纯文本问题，立刻拿到 `execution_id`，轮询查到状态从 `running` 变为 `ended / complete` 并取回文本答复；
  - [ ] 用同一个 `request_id` 重发创建请求，确认只启动一笔执行且返回原回执。

---

## A2 · 焊死容器沙箱：接入 `read` / `write` / `bash`，先验隔离边界

- **学习目标**：在让模型跑脚本合并文件之前，先亲眼确认容器“笼子”真能关住 `bash` 和它的子进程。
- **新建与扩展文件**：
  - `services/agent-worker/src/agent_worker/adapters/sandbox/`（容器运行时适配、用户输入只读挂载、当前任务目录可读写、network namespace 禁网、服务凭据不注入容器；实现内置 `read`、`write`、`bash`）
  - `services/agent-worker/src/agent_worker/application/execution.py`（接入派发前卡口：检查预算、工具可用性与隔离边界就绪状态）
  - `services/agent-worker/tests/adapters/test_sandbox_isolation.py`
- **亲手见证与验收**：
  - [ ] 沙箱启动前若缺少隔离边界（如未禁网或挂载不可用），直接拒绝执行；
  - [ ] 在真实沙箱内执行 `bash` 与子进程越权验证：
    - 尝试修改或删除用户只读目录中的原件 → 被拒绝；
    - 尝试访问宿主机服务凭据（数据库 DSN、MinIO 密钥、模型 API Key）或其他任务目录 → 不可见/不可访问；
    - 尝试用 `curl` 或 Python socket 访问外网 → 网络不可达；
    - 在任务工作目录内正常读写文件并运行脚本 → 正常通过。

---

## A3 · 接上 MinIO 与文件上传下载：分清“中间产出”与“正式交卷”

- **学习目标**：打通文件进出全链路，理解为什么“沙箱吐出文件 != 任务完成”，以及为什么“验货后不能被沙箱偷换字节”。
- **新建与扩展文件**：
  - `services/agent-worker/src/agent_worker/adapters/objects/`（MinIO 客户端：上传对象并读回核对大小与摘要）
  - 扩展 `services/agent-worker/src/agent_worker/adapters/inbound/`（multipart 上传小文件、流式下载最终产物接口）
  - 扩展 `services/agent-worker/src/agent_worker/adapters/persistence/`（产物清单记录）
  - 扩展 `services/agent-worker/src/agent_worker/application/execution.py`（固定服务侧字节副本 → 登记发布保护 → 上传并读回校验 MinIO → 业务事务转成有效引用）
- **亲手见证与验收**：
  - [ ] 上传两张小 CSV，让模型调 `bash` 在任务目录合并并输出；
  - [ ] 验证中间过程：沙箱里生成临时文件时查询任务状态，仍显示未结束（`running`），不把临时产出当最终结果；
  - [ ] 完成后通过下载接口流式取回成品，并检查用户原件保持原样；
  - [ ] 模拟在固定服务侧版本之后改写沙箱工作副本，确认调用方下载到的字节仍与已锁定提交的版本一致。

---

## A4 · 装上沙箱外独立验货员：跑通 A 阶段全部出口验收

- **学习目标**：补齐内核最核心的防作弊机制——干活前按输入和规则固定及格线，交付前由沙箱外代码独立复核，绝不轻信模型自述或沙箱脚本的退出码。
- **新建与扩展文件**：
  - `services/agent-worker/src/agent_worker/application/verification.py`（干活前计算预期条件；交付前在沙箱外重新解析待交付文件，核对格式、表头、顺序、记录数及内容，返回绑定输入/规则/成品版本的证据）
  - 扩展 `services/agent-worker/src/agent_worker/application/execution.py`（区分清晰指令与歧义请求；可修复检查失败退回循环重修，不直接放行 `complete`）
  - `services/agent-worker/tests/scenarios/test_phase_a.py`
- **亲手见证与验收**：
  - [ ] **标准 CSV 合并**：两张分别含 3 条和 2 条记录（含字段内引号换行）的 CSV，无 Skill、无业务提示词，自动完成合并、独立核验 5 条记录通过、成品可下载；
  - [ ] **反假核验**：给漏掉 1 行的产物配一个强行返回 `exit 0` 的检查脚本（甚至模型自称已完成），`verification.py` 必须独立检出缺失并拦截 `complete`；
  - [ ] **歧义拦截**：仅给两张表和一句「合并它们」（当按行追加与按主键去重会产生不同结果且无上下文约定），内核不猜测也不先出结果再倒推标准，明确报告缺少必要合并规则；
  - [ ] **无扩展基线保留**：完整测试集作为后续 B/C1/C2/D 阶段持续回归的无扩展对照组。
