# 执行期上下文超限治理与滚动压缩设计规格说明（Spec）

设计日期：2026 年 12 月 16 日。  
代码基线：`main`（`88b0300`）；参考实证样本：`exec_d71d377c0f0b4475878874139ef028de`（25 步、`ended / complete`）。  
关联规范：[开发与协作规范（AGENT.md）](../../../AGENT.md) · [平台架构设计](../../design/platform-architecture.md) · [工具长输出外置设计规格](2026-12-16-tool-output-externalization-design.md) · [上下文预算模块](../../../services/agent-worker/src/core/context_budget.py) · [统一执行图](../../../services/agent-worker/src/adapters/graph/unified_graph.py) · [模型端口契约](../../../services/agent-worker/src/application/ports/model.py)。

---

## 一、背景与设计目标

在前序规格 [工具长输出外置设计规格](2026-12-16-tool-output-externalization-design.md)（`592c7ed` / `88b0300`）落地后，单次工具返回的纵向/横向膨胀已经通过“格式感知三步结构化治理 + 纯净文件外置”得到有效控制——这一步本质上解决的是**单次大载荷“怎么存、怎么查”**的问题。

但在长链路、多轮推理任务（20～100 步）中，即便每次工具返回都保持紧凑，多轮累积的历史消息依然会逼近并突破模型输入窗口上限。此时面对的不再是存储格式问题，而是更本质的**执行期上下文“取舍”问题**：在有限的注意力与 Token 预算内，哪些硬事实绝不能丢、哪些过程试错必须有损舍弃、如何保持前缀稳定以吃满模型 Prompt Cache。

本设计稿聚焦于**阶段一（调模型前的上下文窗口预算治理与滚动压缩）**，目标如下：
1. **消除反向贪心挖洞与前缀抖动**：彻底替换现有的“顶上限反向贪心拼包”，用**四段式只读上下文投影 + 双水位锯齿 Compaction**替代；
2. **明确无损硬状态与有损工作记忆的边界**：由代码确定性维护契约锚点与外置文件句柄注册表，由模型在高水位时做滚雪球式语义压缩，真正舍弃无效试错过程、保留确定性回溯能力；
3. **升级预算计量口径**：从粗略字符数 `len(text)` 升级为**上游真实 `input_tokens` 校准 + `core/` 无依赖 CJK/ASCII 加权增量估算**，同时补齐 Prompt Cache 命中率与压缩行为的可观测性。

> **范围边界（Non-Goals）**：
> - 本规格仅治理**单次执行内部（`services/agent-worker`）的阶段一上下文窗口预算与滚动压缩**，不改动阶段二（`finish_reason == length` 续写保护）与阶段三（`core/tool_output_budget.py` 工具长输出外置管道，仅消费其产出的外置文件元信息）；
> - 本期不建设跨会话长期记忆（`services/memory-service`）与知识库服务（`services/knowledge-service`），不改动 `apps/gateway` 会话表结构与前端主交互；
> - 不引入 LangChain / LangGraph Middleware 框架体系，不向 `core/` 引入第三方分词器 SDK（如 `tiktoken`），严守 `AGENT.md` 洋葱架构与“业务数据库是唯一权威账本”红线。

---

## 二、当前解法（As-Is）

当前阶段一上下文预算治理由 [core/context_budget.py](../../../services/agent-worker/src/core/context_budget.py)（`fit_context_items`）与 [adapters/graph/unified_graph.py](../../../services/agent-worker/src/adapters/graph/unified_graph.py)（`_apply_context_window_budget`）协同完成，执行链路如下：

```mermaid
%%{init: {"theme":"base","flowchart":{"htmlLabels":true,"curve":"basis","padding":16,"nodeSpacing":56,"rankSpacing":72,"wrappingWidth":200,"useMaxWidth":true}}}%%
flowchart TD
    classDef hub fill:#DBEAFE,stroke:#1D4ED8,stroke-width:2.5px,color:#1E3A8A,font-weight:bold
    classDef worker fill:#FFFFFF,stroke:#64748B,stroke-width:1.2px,color:#0F172A
    classDef check fill:#FEF3C7,stroke:#D97706,stroke-width:1.4px,color:#92400E
    classDef term fill:#F1F5F9,stroke:#334155,stroke-width:1.8px,color:#0F172A,font-weight:bold
    classDef hitl fill:#DBEAFE,stroke:#2563EB,stroke-width:1.8px,color:#1E40AF,font-weight:bold
    classDef endNode fill:#FEE2E2,stroke:#DC2626,stroke-width:1.8px,color:#991B1B,font-weight:bold

    START((每步调模型前)):::term --> group["按工具调用配对原子分组<br/>_apply_context_window_budget"]:::worker
    group --> markPin["标记 pinned 必保组<br/>System / 首个 User / 最新组 / 续写段"]:::worker
    markPin --> calcChars["按 len 估算总字符<br/>不含 Tool Schema 开销"]:::worker
    calcChars --> checkPin{"pinned 字符大于<br/>max_input_chars 120k？"}:::check
    checkPin -.->|"是且可缩窄"| pauseNode["暂停请用户缩窄范围<br/>overflow_action = pause"]:::hitl
    checkPin -.->|"是且不可拆"| failNode["直接失败退出<br/>overflow_action = fail"]:::endNode
    checkPin -.->|"否"| reverseLoop{{"从后往前反向贪心遍历普通组<br/>fit_context_items"}}:::hub
    reverseLoop --> checkFit{"当前组字符小于等于<br/>remaining？"}:::check
    checkFit -.->|"是"| keep["加入保留集并扣减 remaining"]:::worker
    checkFit -.->|"否"| skip["跳过本组但不中断<br/>继续扫描更早小组"]:::worker
    keep ==>|"前移一组"| reverseLoop
    skip ==>|"前移一组"| reverseLoop
    reverseLoop -.->|"遍历完成"| emit["按原序拼出临时 model_messages<br/>静默送模且无裁剪事件"]:::term
```

关键实现位置与行为事实：
1. **原子分组与四类必保标记**：[unified_graph.py#L79-L147](../../../services/agent-worker/src/adapters/graph/unified_graph.py#L79-L147) 将 `ASSISTANT(tool_calls)` 与紧随其后的 `TOOL` 消息捆绑为原子组，保护 `SYSTEM`、首个 `USER`、最新一组以及 `_CONTINUATION_CHUNK_NAME` 续写段。
2. **字符长度单一阈值与反向贪心跳过**：[context_budget.py#L66-L111](../../../services/agent-worker/src/core/context_budget.py#L66-L111) 用 `len(text)` 估算每组开销，在 `remaining = max_input_chars - pinned_chars` 内从后往前扫描普通历史组；**遇到塞不下的大组时并不停止，而是跳过它并继续把更早的小组塞进来**。
3. **非破坏性临时副本**：裁剪结果仅用于当步 `model_messages`，不会修改 `state["messages"]` 与数据库 `exec_checkpoints`。
4. **仅采集输出 Token**：[model.py#L81-L93](../../../services/agent-worker/src/application/ports/model.py#L81-L93) 中 `ModelTurnResult` 目前仅有 `output_tokens`，未采集上游返回的 `prompt_tokens` 与 `cached_tokens`。

---

## 三、存在的问题（基于真实运行实证）

以本地真实执行 `exec_d71d377c0f0b4475878874139ef028de`（25 步、`max_input_chars = 120,000`）的 `exec_checkpoints` 与 `exec_events` 重放结果为实证，当前解法暴露出 **5 个结构性问题**：

### 问题 1：反向贪心“见缝插针”导致时间线挖洞与旧消息反复复活，打穿 Prompt Cache

实证数据清晰记录了第 20～25 步的真实淘汰轨迹：

| 步数 | 原始消息组 / 总字符 | 送模消息数 / 保留字符 | 被淘汰原子组 | 异常现象 |
| ---: | :--- | :--- | :--- | :--- |
| 第 20 步 | 20 组 / 118,569 | 47 条 / 118,569 | 无 | 距上限仅差 1,431 字符 |
| 第 21 步 | 21 组 / 126,825 | 47 条 / 119,593 | `g2`（7,232） | 丢掉 `g2`，反把更早的 `g1`（2,015）留下来 |
| 第 22 步 | 22 组 / 131,004 | 44 条 / 119,940 | `g1` + `g2` + `g3`（共 8 条） | 连续淘汰最早 3 组 |
| 第 23 步 | 23 组 / 131,451 | **49 条** / 118,125 | `g1` + **`g4`（11,311）** | **上一步刚丢的 `g2`、`g3` 复活回上下文**，反而把更晚且关键的大块 `g4` 挖洞丢掉 |
| 第 24 步 | 24 组 / 138,530 | **51 条** / 119,987 | `g2` + `g4` | **`g1` 再次复活**，`g2` 再次消失 |
| 第 25 步 | 25 组 / 138,726 | 50 条 / 118,168 | `g1` + `g2` + `g4` | `g3` 留在洞间，前缀第 5 次连变 |

- **双重恶果**：
  1. **本末倒置**：系统试图把 120k 塞到 119.9k“尽量多留内容”，结果按体积歧视无差别丢掉了 11,311 字符的关键 `bash` 查证结果（`g4`），反倒留着早期 2k 的低优先级片段；
  2. **Prompt Cache 连续全 Miss**：连续 5 步每一步从 `g1`/`g2` 起的前缀都在剧烈变化，且每步都顶着 ~119k 字符重算全量 Prefill，成本与首字延迟（TTFT）双双恶化。

### 问题 2：“顶上限平跑”与“逐条索引全都要”都未解决过程噪音的真正取舍

- **平顶贴线跑造成 Context Rot**：从第 21 步到第 25 步始终在 118k～120k 满载区运行，历史里混杂着大量早期探索试错（如第 3 步失败的 `sed`、第 4/6/7 步反复剥壳、多个无关知识库尝试），稀释了模型对当前目标的注意力。
- **简单“每步摘要 + 落盘索引”也不够**：如果只是把每一历史步替换成一条“哪一步/干了什么/文件在哪”的静态索引，本质上是“全都要、按需拿”，在 50～100 步长任务里，无效试错的墓碑索引本身仍会膨胀并持续污染注意力，必须引入**有损语义取舍**将过程噪音真正压缩舍弃。

### 问题 3：纯字符估算（`len(text)`）与模型真实 Token 窗口严重失真

- **中英文 Token 密度差 2～3 倍**：同样 `120,000` 字符，全英文/JSON 约 35k～45k Tokens（严重浪费窗口），全中文制度文本则可能达到 80k～110k Tokens（极易触发上游超窗报错）。
- **漏算隐藏开销**：当前估算未计入每次请求携带的 `active_tools`（如 13 个工具的完整 JSON Schema，通常占 2k～5k Tokens）以及消息角色包装开销；且未利用模型响应自带的真实 `usage.prompt_tokens` 做闭环校准。

### 问题 4：运行期持久硬状态混在普通消息流里，极易被误裁或产生摘要幻觉

- 当前 `pinned` 仅锁定首个 `USER`、System、最新组与续写段：
  - 运行中用户追加的 `correct` / `supplement` 指令若位于中间轮次，在超限时可能被当作普通历史消息淘汰；
  - 历史步骤产生的 `/work/.tool_outputs/*.json` 路径、来源工具和已生成的工作区产物，目前散落在普通 `TOOL` 消息正文里——一旦旧轮次被裁剪或由模型总结，极易丢失或抄错 32 位哈希文件名，导致“索引不可回溯”。

### 问题 5：上下文裁剪与缓存命中率处于监控盲区

- 当前 `exec_events` 仅在 `model_step_started` 中记录裁剪后的 `message_count`，既不记录裁剪前消息数、被淘汰组数与估算/真实 Token 数，也不记录 `cached_input_tokens` 与 Compaction 触发详情，线上排查成本和效果归因必须手工反查 checkpoint。

---

## 四、讨论过程与核心思想

在形成最终方案前，结合本地实证样本与字节跳动开源项目 **DeerFlow** 近期 Context Governance（`DurableContextMiddleware`、`DeerFlowSummarizationMiddleware`、`tool_artifacts`、Reconstructable Tail、`trim_messages_to_budget`）的演进实践，完成了四轮关键讨论与取舍：

| 讨论议题 | 备选思路 | 最终结论与取舍理由 |
| :--- | :--- | :--- |
| **1. 在有损摘要前，是否增加一道“0 模型按步龄旧 Tool 输出折叠（Observation Masking）”？** | 对超过 N 步之前的旧 `TOOL` 消息，不经模型直接把正文替换成一行短占位符，试图零成本多扛几步。 | **明确否决。** 原因有三：<br>① **违背“总—分—总”推理规律**：以 `get_knowledge_bases`（知识库总览）、`ls`（文件目录）为代表的早期工具返回体积很小（如 `g1` 仅 2k），但属于贯穿全局的导航地图；按步龄一刀切折叠会迫使模型后半程反复重查；<br>② **边际收益已大减**：`592c7ed` 已将单次工具预览收紧至 `<= 4,500` 字符并完成结构化瘦身，不再存在单条 12k 裸文本占满上下文的问题；<br>③ **破坏 Prompt Cache**：每步向前滑动折叠一条旧消息，同样会每步改写前缀导致缓存失效。因此 0 模型逻辑只守两头（入口三步外置 + 底层硬安全阀），中间直接交给高水位语义 Compaction。 |
| **2. 持久态硬账本（无损）与滚动摘要（有损）的边界如何切分？** | 全部交给模型在 `summary_text` 里自由总结；或把每步都做成无损索引表“全都要、按需拿”。 | **以“代码不理解语义能否 100% 确定性掌握”为刀口分治。**<br>① **持久态账本区（代码维护，0 幻觉）**：升级原 `pinned` 概念，收录初始化契约（System、原始 `goal`、初始 `/inputs/`、前置上下文）、运行期全部有效 `correct/supplement` 要求，以及三步外置管道产生的**短句柄外置注册表**（`out_01` → 真实路径/工具/结构摘要）与产物清单；<br>② **滚动摘要区（模型维护，有损取舍）**：仅负责需要智力判断的内容——将移出活跃区的旧轮次与旧摘要**合并重写**为固定四段结论（全局地图与已确认事实 / 已排除路径与避坑 / 当前进展与未决待办 / 可回溯句柄索引）。模型只需引用短句柄（如 `[out_04]`），既实现真正舍弃无效试错，又杜绝抄错 32 位文件路径。 |
| **3. 如何借鉴 DeerFlow Context Governance 又守住 `agent-ctxrun` 架构红线？** | 照搬 DeerFlow 的多层 LangChain Middleware（`DurableContextMiddleware` + `DynamicContextMiddleware` + `SummarizationMiddleware`）在消息列表里注入多种隐藏 `HumanMessage`。 | **吸收分层思想，否决隐藏消息叠加中间件。** DeerFlow 自己在多个隐藏消息中间件与 `trim_messages_to_budget` 间踩过互相误裁的坑（如 Issue `#9198`）。本项目继续坚持洋葱架构：原始 `messages` 账本只追加不篡改，每次调模型前由单一确定性投影函数拼装**显式四段式 `model_messages`**，层次边界清晰零冲突。 |
| **4. 预算计量口径是否从字符数升级为 Token？** | 沿用 `max_input_chars` 纯字符估算；或引入 `tiktoken` 做精确分词。 | **升级为「真实 `input_tokens` 校准 + 无依赖 CJK/ASCII 加权估算」双轨制。** 不向 `core/` 引入重型分词器依赖；在 `ModelTurnResult` 透传上游返回的真实 `input_tokens` 与 `cached_input_tokens`（自动包含 Tool Schema 开销），仅对本步新增增量做轻量中英文加权估算，既精准又可量化观测缓存命中率。 |

**四条设计铁律（核心思想浓缩）**：
1. **分治取舍，不混为一谈**：硬契约与精确文件句柄由代码确定性守护（绝不交给模型背诵），探索试错过程由模型滚雪球有损压缩（绝不逐条堆叠“墓碑索引”）。
2. **双水位锯齿，坚决不顶上限平跑**：高水位一次性触发压缩并回落至低水位，压缩后锚定截断点与稳定前缀，换取后续连续多步吃满 Prompt Cache。
3. **只读投影，永不篡改权威账本**：`CompactionState`（含 `summary_text` 与截断点）与原始 `messages` 分离存储，断点恢复、审计排查和单向接力始终以完整账本为准。
4. **连续兜底，永不挖洞复活**：最底层的硬上限安全阀严格按时间顺序连续淘汰最老普通原子组，彻底废除反向贪心跳过拼包。

---

## 五、解决方案（To-Be 详细设计）

### 5.1 总体架构与双水位治理闭环

```mermaid
%%{init: {"theme":"base","flowchart":{"htmlLabels":true,"curve":"basis","padding":16,"nodeSpacing":56,"rankSpacing":72,"wrappingWidth":200,"useMaxWidth":true}}}%%
flowchart TD
    classDef hub fill:#DBEAFE,stroke:#1D4ED8,stroke-width:2.5px,color:#1E3A8A,font-weight:bold
    classDef worker fill:#FFFFFF,stroke:#64748B,stroke-width:1.2px,color:#0F172A
    classDef check fill:#FEF3C7,stroke:#D97706,stroke-width:1.4px,color:#92400E
    classDef term fill:#F1F5F9,stroke:#334155,stroke-width:1.8px,color:#0F172A,font-weight:bold
    classDef hitl fill:#DBEAFE,stroke:#2563EB,stroke-width:1.8px,color:#1E40AF,font-weight:bold
    classDef endNode fill:#FEE2E2,stroke:#DC2626,stroke-width:1.8px,color:#991B1B,font-weight:bold

    START((步骤开始<br/>读取 messages 与 CompactionState)):::term --> est["Token 预算计量<br/>上步真实 input_tokens 基线 + 新增增量估算"]:::worker
    est --> checkHigh{"估算总 Token 是否超过<br/>高水位 72% 且不在冷却期？"}:::check

    subgraph COMPACT["adapters/graph/ · 按需滚动压缩（context_compactor.py）"]
        pickCut["按低水位 28% 切出待压缩旧原子组<br/>对齐工具调用配对边界"]:::worker
        runSummary["调用模型合并重写四段 summary_text<br/>旧摘要 + 新移出旧轮次 + 句柄表"]:::worker
        checkSumOk{"压缩成功且<br/>体积确实下降？"}:::check
        saveState["推进 compacted_up_to_group<br/>更新 summary_text 并发射 context_compacted"]:::worker
        coolDown["记录失败冷却标记<br/>不修改既有摘要，交由安全阀兜底"]:::worker

        pickCut --> runSummary --> checkSumOk
        checkSumOk -.->|"是"| saveState
        checkSumOk -.->|"否或异常"| coolDown
    end

    checkHigh -.->|"是"| pickCut
    checkHigh -.->|"否"| project

    subgraph CORE["core/context_budget.py · 纯确定性投影与硬安全阀（0 框架 / 0 I/O）"]
        project{{"装配四段式只读上下文投影<br/>契约锚点 + 持久账本 + 滚动摘要 + 活跃尾段"}}:::hub
        checkHard{"投影后总 Token 是否超<br/>硬安全阀 92%？"}:::check
        hardTrim["严格按时间序连续淘汰最老活跃组<br/>绝不挖洞、绝不复活"]:::worker
        checkFixed{"固定前缀本身是否超<br/>硬安全阀 92%？"}:::check
        pauseNode["暂停请用户缩窄范围<br/>overflow_action = pause"]:::hitl
        failNode["不可拆直接失败<br/>overflow_action = fail"]:::endNode

        project --> checkHard
        checkHard -.->|"是"| checkFixed
        checkFixed -.->|"是且可缩窄"| pauseNode
        checkFixed -.->|"是且不可拆"| failNode
        checkFixed -.->|"否"| hardTrim
    end

    saveState --> project
    coolDown --> project
    checkHard -.->|"否"| callModel["调用模型推理并采集真实 usage<br/>input_tokens / cached_input_tokens"]:::worker
    hardTrim --> emitTrim["发射 context_budget_trimmed 事件"]:::worker --> callModel
    callModel --> OUT(((更新真实 Token 基线<br/>进入工具执行或收尾))):::term
```

### 5.2 只读上下文投影结构（Cache-Friendly 布局）

为了同时保证**硬事实零丢失**、**前缀缓存最大化命中**以及**`ASSISTANT(tool_calls) -> TOOL` 消息序列合法性**，每次送入模型的 `model_messages` 严格按**稳定性从高到低**装配为以下只读投影（原始 `state["messages"]` 永不删除）：

```text
[第 1 段 · 契约锚定区]      System Prompt + 原始用户 goal + 初始 /inputs/ 清单 + 前置继承上下文
                           （执行期内几乎不变，永久命中前缀缓存）
[第 2 段 · 稳定工作记忆区]  仅当存在滚动摘要、有效运行期约束，或存在已移出活跃区的外置文件句柄时出现；
                           合并为单一结构化记忆块置于锚点之后、活跃区之前：
                           - 合并重写后的 <working_summary>（在两次高水位之间纹丝不动）
                           - 运行期有效纠偏/补充约束汇总（active_directives）
                           - 仅已移出活跃区的外置文件短句柄注册表（out_01..out_N）
                           （未移出活跃区的句柄已在 TOOL 原文中，不提前写入本段，避免每新增外置文件就打穿前缀缓存）
[第 3 段 · 活跃工作区]      compacted_up_to_group 之后的连续完整原子组（ASSISTANT + TOOL 配对）
                           （含近期推理与最新工具回执，只往尾部增量追加，保持末尾消息类型合法）
```

> **为什么把外置文件注册表“按需晋升”进第 2 段，而不是放在第 1 段或第 3 段末尾？**
> - ① 若放在第 1 段并在每次工具外置时实时追加，会立刻打穿后续整片 KV Cache；
> - ② 若作为一条额外 `USER` 尾注放在第 3 段活跃区末尾，会打断 `ASSISTANT(tool_calls) -> TOOL` 的合法结尾，触发部分兼容网关协议校验错误；
> - ③ 改为**仅在句柄对应的 `TOOL` 消息被 Compaction 或硬淘汰移出活跃区时，才一次性并入第 2 段工作记忆块**，既保证正常轮次前缀零变动（高命中 Prompt Cache），又确保任何旧外置文件路径 100% 确定性可回溯。

#### 持久态外置句柄注册表格式（代码确定性维护）

每当 [tool_output_pipeline.py](../../../services/agent-worker/src/adapters/graph/tool_output_pipeline.py) 成功将纯净文件写入 `/work/.tool_outputs/`，运行时自动在 `CompactionState.external_registry` 中追加一条确定性记录（无需模型参与），按顺序分配短句柄 `out_01`、`out_02`…：

```text
[持久外置文件注册表（沙箱内纯净数据文件，按需可用 python3/read 精确回查）]
- out_01 | step=2 | tool=knowledge_retrieval | path=/work/.tool_outputs/2648de1c...json | format=json | 16,144 chars | array_items=20
- out_02 | step=5 | tool=get_klg_files | path=/work/.tool_outputs/b36f9fd0...json | format=json | 28,540 chars | array_items=60
```

### 5.3 Token 计量体系与双水位配置

#### 1. 上游真实 Token 采集（`application/ports/model.py` + `adapters/models/`）

- 在 [ModelTurnResult](../../../services/agent-worker/src/application/ports/model.py#L81-L93) 中新增两个可选字段（默认 `None`，保持所有既有测试替身完全兼容）：
  - `input_tokens: int | None = None`：本轮实际输入总 Token 数（读取 LangChain `usage_metadata.input_tokens` 或 OpenAI `token_usage.prompt_tokens`）；
  - `cached_input_tokens: int | None = None`：本轮命中前缀缓存的输入 Token 数（读取 `usage_metadata.input_token_details.cache_read` 或 DeepSeek/OpenAI `prompt_cache_hit_tokens` / `prompt_tokens_details.cached_tokens`）。
- 在 [adapters/models/factory.py](../../../services/agent-worker/src/adapters/models/factory.py) 创建 `ChatOpenAI` 时显式开启 `stream_usage=True`（并在遇到不支持 `stream_options` 的私有兼容网关时，延续 [openai_compatible.py](../../../services/agent-worker/src/adapters/models/openai_compatible.py) 现有的安全兼容策略，缺省回退至估算器）。

#### 2. `core/` 零依赖增量估算与基线校准算法

在 [core/context_budget.py](../../../services/agent-worker/src/core/context_budget.py) 新增纯标准库函数 `estimate_tokens(text: str) -> int`：
- 遍历字符统计两类数量：`non_ascii_chars`（主要是 CJK 汉字与全角标点）与 `ascii_chars`（英文单词、代码、JSON 符号）；
- 保守加权估算公式（确保宁可略高估 5%～10% 提前压缩，也不低估导致上游 400 爆窗）：
  $$\text{tokens}(text) = \lceil 0.9 \times N_{\text{non-ascii}} + 0.32 \times N_{\text{ascii}} \rceil$$
- 单条消息额外叠加 `6` Tokens 角色与结构封装开销；工具定义开销若尚无真实基线，按 `estimate_tokens(json_schema)` 计入。
- **闭环基线校准**：
  - 记录上一步真实送模后的 `(last_real_input_tokens, last_projected_fingerprint)`；
  - 若当前步尚未发生压缩且只是在尾部追加了新原子组，则：
    $$\text{estimated\_total} = \text{last\_real\_input\_tokens} + \sum_{g \in \text{new\_groups}} \text{estimate\_group\_tokens}(g)$$
  - 一旦发生 Compaction 或重启恢复无基线，则对当前四段式投影重新全量估算，并在下一次模型返回后立刻重新对齐真实 `input_tokens`。

#### 3. 预算配置升级与平滑兼容（`bootstrap/config.py` + `worker.example.yaml`）

在 `BudgetConfig` 中引入 Token 级双水位配置，同时保持旧 `max_input_chars` 配置文件零破坏兼容：

| 配置项（`budget.*`） | 默认值 | 职责与说明 |
| :--- | :--- | :--- |
| `max_input_tokens` | `None`（未配时由 `max_input_chars` 推导，或默认 `96_000`） | **单轮可用输入 Token 上限**（应设为 `模型总窗口 - max_output_tokens`，例如 128k 模型配 `max_output_tokens=16000` 时建议设 `96_000`～`104_000`）。未显式设置时，按 `max(1, int(max_input_chars * 0.8))` 从既有 `max_input_chars` 平滑推导（如默认 `120_000` 字符精确对应 `96_000` Tokens，同时兼容小预算测试比例缩放）。 |
| `compaction_enabled` | `true` | 是否启用高水位滚动语义 Compaction（关闭时退化为严格连续时间序硬安全阀，无模型额外调用）。 |
| `compaction_trigger_ratio` | `0.72` | **高水位触发线**：当估算总输入 Token 超过 `max_input_tokens * 0.72` 时触发一次滚动压缩。 |
| `compaction_keep_recent_ratio` | `0.28` | **低水位活跃尾段目标**：触发压缩时，从尾部向前保留连续完整原子组直至占满约 `28%` 预算，更早的普通原子组全部送入本次滚动压缩；为后续步骤留出约 `40%+` 的前缀缓存滑行空间。 |
| `hard_limit_ratio` | `0.92` | **硬安全阀上限**：任何情况下送模前估算不得突破 `max_input_tokens * 0.92`（预留 8% 估算误差缓冲），突破时触发严格连续时间序硬裁剪或 `pause/fail`。 |
| `max_input_chars` | `120_000`（保留） | 兼容既有配置与 `tool_output_char_limit` 的 8% 联动公式；若显式配置了 `max_input_tokens` 且未配 `tool_output_char_limit`，单次工具上限也可安全保持在 `[4_000, 12_000]` 区间。 |

### 5.4 滚动 Compaction 触发规则、提示词契约与边界处理

#### 1. 截断点选取规则（`select_compaction_slice`）
当 `estimated_input_tokens > trigger_tokens` 时：
1. 取 `compacted_up_to_group` 之后的全部当前活跃原子组 `active_groups`；
2. 至少保留最近 **2 个完整原子组**（防止刚做完的动作回执立刻被压缩），并在此基础上继续向前纳入连续原子组，直到活跃尾段估算 Token 接近 `keep_recent_tokens`；
3. 切分边界严格落在**原子组之间**（绝不拆散 `ASSISTANT(tool_calls)` 与对应 `TOOL` 回执），且若遇到待续写段 `_CONTINUATION_CHUNK_NAME` 必须整体保留在活跃尾段；
4. 若切出的待压缩旧组数量 `< 2`（例如单条最新工具返回极其巨大），则本次跳过 Compaction，直接交由硬安全阀评估。

#### 2. 结构化滚动摘要提示词契约
调用 `ModelPort.generate`（**不传 `tools`**，防止模型在摘要调用里误发工具请求；限制单次 `max_output_tokens = min(2_048, max_output_tokens)`）将「旧 `summary_text`（如有）+ 本次切出的旧原子组 + 持久外置文件注册表」合并重写为一份**严格四段式工作记忆**：

```markdown
## 1. 全局地图与已确认事实
- 记录后续仍需复用的全局目录/元数据（如知识库 ID 映射、核心文件路径）及已核实的关键事实/数值/条款；
- 凡来源于外置文件或工作区文件的事实，必须标注短句柄或路径（如 `[out_02]`、`/work/result.csv`）。

## 2. 已排除路径与避坑记录
- 简明记录已经试错但无关、失败或已证伪的检索方向/脚本思路，避免后续重复踩坑（直接舍弃报错细节与中间过程）。

## 3. 当前进展与未决待办
- 列出已完成阶段、尚未核对的关键项、当前阻塞点与下一步计划。

## 4. 按需回查索引提示
- 仅列出后续极可能仍需再次精查的少数关键外置句柄与用途（完整句柄路径见系统持久注册表，勿凭记忆改写长哈希路径）。
```

#### 3. 关键边界与容错约束

1. **与运行中用户纠偏/补充（`correct` / `supplement`）的交互**：
   - 运行中通过控制面插入的 `correct` / `supplement` 要求不仅存在于消息流，同时登记在 `CompactionState.active_directives`（附 `intent_version`）；即使其所在历史轮次被移入滚动摘要，**所有有效用户纠偏要求仍由代码确定性保留在第 2 段稳定工作记忆块中，永不被有损压缩抹掉**。
2. **与 `max_model_steps` 预算及计费的关系**：
   - Compaction 属于内部运行时治理调用，**不扣减用户可见的业务推理步数 `used_model_steps`**，但必须设置防死循环保护：单次执行中相邻两次 Compaction 之间至少间隔 `>= 2` 个业务步骤，且若连续失败 `2` 次则进入冷却（本执行剩余步骤暂不再调模型压缩，直接由严格连续硬安全阀兜底），并将 Compaction 自身消耗的 `input_tokens`/`output_tokens` 完整记录在 `context_compacted` 事件中保持账目透明。
3. **断点恢复、接管与单向接力（Handover）**：
   - 新增结构化 `compaction_state`（含 `version`、`summary_text`、`compacted_up_to_group`、`compaction_count`、`external_registry`、`active_directives`、`last_real_input_tokens`）随 `exec_checkpoints.graph_snapshot` 与阶段接力快照一并持久化；
   - 进程重启恢复或单向接力继承上下文时，直接复用已有 `compaction_state`，不重复触发无谓摘要，也绝不破坏原始 `messages` 账本。
4. **严格连续时间序硬安全阀（彻底替代反向贪心）**：
   - 若 Compaction 被关闭、调用模型失败/超时，或压缩后估算仍超过 `hard_limit_tokens`：
     - 锁死固定区（契约锚定区 + 滚动摘要 + 最新 1 个原子组 + 续写段 + 有效纠偏）；
     - 若固定区本身已超 `hard_limit_tokens`，按既有契约返回 `overflow_action = "pause"`（可缩窄）或 `"fail"`（不可行）；
     - 否则从活跃尾段**最老的原子组开始严格连续向后淘汰**，直到落入 `hard_limit_tokens` 以内——**遇到放不下的组即停止向前回看，彻底消灭“挖洞 + 旧组复活”现象**。
5. **纯对话 / 无沙箱模式兼容**：
   - 无沙箱或未发生任何文件外置时，`external_registry` 为空，自动省略注册表段，其余三段投影与双水位 Compaction 对纯文本多轮对话同样生效。

### 5.5 模块落位与代码结构（严格遵循洋葱架构）

| 模块路径 | 层级 | 核心职责 | 依赖红线 |
| :--- | :--- | :--- | :--- |
| `services/agent-worker/src/core/context_budget.py` | `core` | 纯函数 Token 加权估算（`estimate_tokens`）、原子分组、`CompactionState` / `ExternalOutputRecord` / `ContextProjectionPlan` 值对象、双水位触发判定、切分点选择、四段式只读投影拼装与**严格连续时间序硬安全阀** | 仅 Python 标准库，**零框架、零分词器 SDK、零 I/O** |
| `services/agent-worker/src/adapters/graph/context_compactor.py` | `adapters.graph` | 薄协作者：封装滚动 Compaction 提示词、调用 `ModelPort.generate`（无 tools、带超时与失败冷却）、维护 `CompactionState` 更新并返回观测事件载荷 | 不入侵 `core`，不直接读写 DB，不决定任务终态 |
| `services/agent-worker/src/application/ports/model.py`<br>`services/agent-worker/src/adapters/models/openai_compatible.py`<br>`services/agent-worker/src/adapters/models/factory.py` | `application.ports` / `adapters.models` | `ModelTurnResult` 透传 `input_tokens` 与 `cached_input_tokens`；流式模式开启 `stream_usage=True`（带私有网关安全兜底） | 不泄漏供应商 SDK 类型给应用层 |
| `services/agent-worker/src/adapters/graph/unified_graph.py` | `adapters.graph` | 移除旧反向贪心 `_apply_context_window_budget`；在 `step()` 接入 `context_compactor`、从 `tool_output_pipeline` 结果登记 `external_registry`、在 checkpoint / handover 中持久化 `compaction_state`、发射观测事件 | 继续为 `unified_graph.py` 减负，保持无外部依赖内核测试全部通过 |
| `services/agent-worker/src/bootstrap/config.py`<br>`services/agent-worker/config/worker.example.yaml` | `bootstrap` / `config` | 扩展 `BudgetConfig` Token 双水位字段并同步维护中文示例模板与联动说明 | 遵循 `AGENT.md` 第 6 节配置模板同步规范 |

### 5.6 降级策略与可观测性

1. **分层降级保障主任务不中断**：
   - 上游供应商不返回 `usage` / `cached_tokens` → 自动无缝退回 `core` 的 CJK/ASCII 加权估算，不影响双水位判定；
   - Compaction 模型调用超时、报错、返回空正文或摘要后总 Token 反而未下降 → 放弃本次摘要覆盖、进入失败冷却、记录事件并自动交由**严格连续硬安全阀**兜底，绝不阻塞或炸毁正在执行的任务。
2. **补齐可观测事件（`exec_events`，`audience="trace"`）**：
   - **`model_step_started`**（扩展载荷）：补充 `raw_message_count`、`projected_message_count`、`estimated_input_tokens`、`budget_limit_tokens`、`compaction_count`；
   - **`model_step_finished`**（扩展载荷）：补充 `input_tokens`、`cached_input_tokens`、`cache_hit_ratio`；
   - **`context_compacted`**（新增事件）：记录 `trigger_reason`、`before_tokens`、`after_tokens`、`compacted_group_range`、`kept_recent_groups`、`summary_chars`、`compaction_input_tokens`、`compaction_output_tokens`、`status`（`succeeded` / `skipped` / `failed_fallback`）；
   - **`context_budget_trimmed`**（新增事件）：仅在硬安全阀触发连续淘汰时发射，记录 `before_tokens`、`after_tokens`、`dropped_groups`、`dropped_messages`、`reason`。

---

## 六、解决了什么问题（前后对照与验收判据）

### 6.1 问题解决对照表

| 既有痛点 | 当前表现（As-Is） | 新方案表现（To-Be） |
| :--- | :--- | :--- |
| **反向贪心挖洞与旧消息复活** | 第 23 步丢 `g4`（11k）、复活 `g2`/`g3`，每步前缀剧变 | 严格连续时间序 + 双水位锯齿；压缩后连续多步前缀零变动，最大化吃满 Prompt Cache |
| **过程噪音无取舍、贴上限平跑** | 第 21～25 步始终在 118k～120k 满载运行，失败试错与核心结论混杂 | 撞高水位 72% 触发滚雪球合并重写，有效舍弃试错噪音，活跃区回落至 ~28% 保持高信噪比 |
| **前期“总分总”导航信息保护** | 若加机械步龄折叠会误伤 `get_knowledge_bases` 等前期总览 | 不做按步龄盲折；由语义 Compaction 主动将全局目录沉淀到第 1 段“全局地图与已确认事实” |
| **外置路径与纠偏约束防丢失** | 散落在普通消息中，裁剪或模型摘要易丢/抄错 32 位哈希路径 | 代码确定性维护契约锚点、`active_directives` 与短句柄注册表（`out_01`..`out_N`），零幻觉可回溯 |
| **字符估算失真与漏算 Schema** | `len(text)` 忽略中英文 Token 差异与 Tool Schema 占用 | 真实 `input_tokens` 闭环校准 + CJK/ASCII 无依赖增量估算，覆盖工具定义与系统开销 |
| **治理过程黑盒不可观测** | 需手工重放 checkpoint 才能发现上下文已丢弃 | `exec_events` 完整沉淀压缩前后 Token、裁剪详情与 Prompt Cache 命中率 |

### 6.2 验收判据（后续实施完成标准）

1. **`core/` 零依赖单元测试**：
   - 验证 `estimate_tokens` 对纯中文、纯英文、混合 JSON 的估算单调性与合理区间；
   - 验证双水位触发、原子组切分（绝不拆散 `ASSISTANT + TOOL` 与 `_CONTINUATION_CHUNK_NAME`）、只读投影顺序（静态锚点与第 2 段工作记忆在前、未移出活跃区的外置句柄不改写前缀、末尾保持 `ASSISTANT + TOOL` 合法结构）；
   - 验证硬安全阀严格按时间序连续淘汰（构造类似第 21～25 步的大小交替组序列，断言**绝不出现跳洞或旧组复活**），以及固定区超限时正确返回 `pause` / `fail`。
2. **真实样本 `exec_d71d377c0f0b4475878874139ef028de` 离线回放验收**：
   - 使用其 25 步真实 checkpoint 消息流与模拟摘要器离线回放新治理管道，验证：
     - 原始 58 条消息账本零篡改；
     - 触发 Compaction 后连续后续步骤的**头部投影前缀字节 100% 一致**（验证 Prompt Cache 友好性）；
     - 全部 9 份外置文件短句柄 `out_01`～`out_09` 在压缩后依然完整精确可查。
3. **适配层、降级与恢复集成验收**：
   - 验证 `openai_compatible`（流式与非流式）正确提取 `input_tokens` 与 `cached_input_tokens`，缺省字段时平滑退回估算；
   - 验证 Compaction 模型超时/抛错时进入冷却并平滑落入严格连续硬安全阀，主执行不崩溃；
   - 验证运行中收到 `correct`/`supplement`、暂停冷恢复及单向接力后，`compaction_state` 正确恢复且有效纠偏不丢失；
   - 验证 `exec_events` 正确记录 `context_compacted`、`context_budget_trimmed` 与每步 `input_tokens` / `cached_input_tokens`。
