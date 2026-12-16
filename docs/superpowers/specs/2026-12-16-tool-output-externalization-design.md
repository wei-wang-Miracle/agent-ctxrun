# 工具长输出结构化治理与外置设计规格说明（Spec）

设计日期：2026 年 12 月 16 日。  
代码基线：`main`（`cd0a852`）；参考实证样本：`exec_d71d377c0f0b4475878874139ef028de`（25 步、`ended / complete`）。  
关联规范：[开发与协作规范（AGENT.md）](../../../AGENT.md) · [平台架构设计](../../design/platform-architecture.md) · [上下文预算模块](../../../services/agent-worker/src/core/context_budget.py) · [统一执行图](../../../services/agent-worker/src/adapters/graph/unified_graph.py)。

---

## 一、背景与设计目标

在长链路、多轮工具调用任务中，外部 API 工具（如知识库检索、文件目录拉取、文档内容读取）返回的数据量往往远高于单轮推理所需，是触发上下文窗口膨胀与额外工具步数的首要来源。

本设计稿聚焦于**单次工具返回阶段的长度治理与外置机制**，旨在不给 `services/capability-hub` 工具配置者增加打标负担、不引入模型额外调用、不违反 `agent-worker` 洋葱架构红线的前提下，将现有的“盲切头尾 + 纯文本 `.txt` 外置”升级为**格式感知、零配置、纯确定性的三步结构化治理流水线**。

> **范围边界（Non-Goals）**：
> - 本规格仅治理**阶段三（工具回传长度治理与外置）**，不改变阶段一（`fit_context_items` 入参窗口裁剪/水位线/Compaction，留作后续独立设计）与阶段二（`finish_reason == length` 续写保护）；
> - 本期不修改 `services/capability-hub` 表结构、API 契约与前端交互，不做人工响应字段打标；
> - 不引入 LangChain / LangGraph Middleware 框架体系。

---

## 二、当前解法（As-Is）

当前工具长输出治理由 [core/context_budget.py](../../../services/agent-worker/src/core/context_budget.py) 与 [adapters/graph/unified_graph.py](../../../services/agent-worker/src/adapters/graph/unified_graph.py) 共同承担，执行链路如下：

```mermaid
%%{init: {"theme":"base","flowchart":{"htmlLabels":true,"curve":"basis","padding":16,"nodeSpacing":56,"rankSpacing":72,"wrappingWidth":200,"useMaxWidth":true}}}%%
flowchart TD
    classDef worker fill:#FFFFFF,stroke:#64748B,stroke-width:1.2px,color:#0F172A
    classDef check fill:#FEF3C7,stroke:#D97706,stroke-width:1.4px,color:#92400E
    classDef term fill:#F1F5F9,stroke:#334155,stroke-width:1.8px,color:#0F172A,font-weight:bold

    START((工具执行返回)):::term --> wrap["先拼接退出码前缀与安全围栏<br/>0: + 不可信外部数据开始/结束"]:::worker
    wrap --> lenCheck{"非回查 .tool_outputs 且<br/>len 大于 12,000 字符？"}:::check
    lenCheck -.->|"否"| direct["整段原样写入 messages"]:::term
    lenCheck -.->|"是"| sandboxCheck{"是否启用沙箱？"}:::check
    sandboxCheck -.->|"是"| dumpTxt["整段含安全壳写入单一文件<br/>/work/.tool_outputs/action_id.txt"]:::worker
    sandboxCheck -.->|"否"| cutOnly["纯首尾截断<br/>头 2,000 + 尾 1,000"]:::worker
    dumpTxt --> fmtRef["替换预览文本<br/>头 2,000 + 尾 1,000 + read/sed 提示"]:::worker
    fmtRef --> appendMsg["写入 messages 与 checkpoint"]:::term
    cutOnly --> appendMsg
```

关键实现位置与行为事实：
1. **提前拼接安全围栏与状态前缀**：外部工具在 [adapters/tools/external_tools.py#L27-L44](../../../services/agent-worker/src/adapters/tools/external_tools.py#L27-L44) 或 [unified_graph.py#L935-L938](../../../services/agent-worker/src/adapters/graph/unified_graph.py#L935-L938) 中，先将响应包上 `[不可信外部数据开始 source=...]` / `[不可信外部数据结束 ...]` 并拼上 `0: ` 或 `1: ` 成为 `raw_tool_text`。
2. **统一按单一字符阈值触发外置**：在 [unified_graph.py#L1237-L1263](../../../services/agent-worker/src/adapters/graph/unified_graph.py#L1237-L1263)，只要 `len(raw_tool_text) > DEFAULT_TOOL_OUTPUT_CHAR_LIMIT`（固定 `12,000` 字符）且不是在 `read` `/work/.tool_outputs/` 目录，就把整段 `raw_tool_text` 写入 `/work/.tool_outputs/<action_id>.txt`。
3. **固定头尾截断**：调用 [format_tool_output_with_external_ref](../../../services/agent-worker/src/core/context_budget.py#L114-L171)，无论响应是 JSON、Markdown 还是日志，一律保留头部 `2,000` 字符 + 省略字数 + 尾部 `1,000` 字符，并提示模型使用 `read` 或 `bash` 执行 `sed -n '起行,止行p'` 回查。

---

## 三、存在的问题（基于真实运行实证）

以本地执行 `exec_d71d377c0f0b4475878874139ef028de`（25 步模型推理、33 次工具调用，其中 9 次触发外置）的真实账本与 checkpoint 为实证样本，当前解法暴露出 **5 个结构性问题**：

### 问题 1：固定 `12,000` 字符阈值违背后端接口分布，且与窗口预算脱钩
- 真实接口返回并非正态分布，而是按接口语义**两极/多峰聚类**：
  - `get_klg_files`（文件列表）：5 次全部集中在 `28,217 ～ 33,448` 字符；
  - `knowledge_retrieval`（检索切片）：11 次分布在 `2,908 ～ 18,522` 字符；
  - `get_knowledge_file_content` / `ls` / `write`：均在 `4,300` 字符以下。
- 本次任务中有一条 `knowledge_retrieval` 恰好为 **`11,945` 字符**（差 55 字符未触发外置），整坨裸 JSON 直接灌入上下文，单次吃掉 `max_input_chars = 120,000` 总预算的 **10%**；同时，固定魔数无法随模型窗口大小（如 128k vs 1M）自适应。

### 问题 2：外置为 `.txt` 且混入状态前缀与安全围栏，彻底破坏 JSON / Markdown 结构优势
- 实证中全部 9 次超限响应均为**单行压缩 JSON**，拼上前后安全边界标签后，整个 `.txt` 文件只有 **3 行**：
  - 第 1 行：`0: [不可信外部数据开始 source=...]`
  - 第 2 行：长达 `16,144 ～ 33,448` 字符的单行 JSON
  - 第 3 行：`[不可信外部数据结束 ...]`
- **直接恶果**：
  1. 提示语引导模型使用 `sed -n '起行,止行p'`，导致模型在第 3 步按提示执行 `sed -n '1,40p'` 扑空，白白浪费推理步数；
  2. 因为文件里混入了状态前缀和安全提示文本，模型无法直接 `json.load`，不得不在第 4、6、7、9 步反复手写脆弱的字符串剥壳脚本（`split('\n', 1)[1].replace('[不可信外部数据开始...]', '')`）把 JSON 还原回来。

### 问题 3：“头 2,000 + 尾 1,000”盲切保不住核心信息，反而诱发高频回查
- 以本次第 2 步 `knowledge_retrieval`（共 `20` 条检索结果，`16,144` 字符）为例：
  - 头部 `2,000` 字符仅够展示第 1 条结果的前半截；
  - 尾部 `1,000` 字符仅展示相关性排名垫底的第 20 条结果的尾巴；
  - **中间第 2～19 条命中的文件名、知识库归属和相关度分数全部丢失**。
- 模型被迫额外发起 **9 次 `bash` 回查**去扫描 `/work/.tool_outputs/*.txt`，既拉长了任务耗时，又把总步数推高到 25 步，最终在第 21～25 步撞穿 120k 总窗口上限。

### 问题 4：未区分“纵向爆炸”与“横向爆炸”两种截然不同的超长形态
- 对真实样本做字段级测量发现，超长 JSON 存在两种完全不同的膨胀来源：
  - **纵向爆炸（大正文型）**：单个字符串字段极长（如嵌套在 `data.content`、`info.markdown` 里的万字制度原文或长日志）；
  - **横向爆炸（长列表型）**：如 `get_klg_files`（60 条 × 550 字符 = 33KB）与 `knowledge_retrieval`（20 条 × 600～900 字符 = 18KB），**单条内没有任何一个字段超过 `2,000` 字符**，全是大量短标量（其中还包含大量重复键名和跨行不变的常量字段，如 `kb_id`、`file_type`、`node_type`、`status`、`source_url: null`）乘以数组长度膨胀而成。
- 单一截断策略无法同时优雅应对这两种形态。

### 问题 5：缺少可观测性沉淀
- 当前 `exec_events` 仅记录 `tool_finished` 的截断预览，未记录原始字节数、压缩后字节数、触发了哪类压缩/外置步骤以及外置文件路径列表，排障和成本分析必须反查 checkpoint。

---

## 四、讨论过程与核心思想

在形成最终方案前，针对能力边界、交互成本与实现形态进行了四轮关键讨论与取舍，确立以下核心思想：

| 讨论议题 | 备选思路 | 最终结论与取舍理由 |
| :--- | :--- | :--- |
| **1. 是否在 Capability Hub 增加“核心字段打标”？** | 在 Tool Playground 试调拿到响应后，由配置者在 JSON 树上勾选核心字段，存库并经 `/runtime-spec` 下发给 Worker 做精准投影。 | **本期否决，坚持零配置负担。** 深入分析发现，核心字段打标本质上是对通用层无能的妥协；实际接口中，外层信封字段和单条内的十几个短标量本身占用并不致命，真正撑爆上下文的是“超长文本叶子”和“数组重复结构”。通过 Worker 通用层保留短标量 + 剥离超长叶子 + 无损数组去冗余，即可零配置覆盖绝大多数接口，避免给工具配置者增加心智与维护负担。 |
| **2. 通用层如何应对 `code`/`status`/`message` 信封与嵌套 Markdown？** | 写死字段名白名单（如 `data`/`info`/`result`）抽取业务字段。 | **否决硬编码字段名，改用“树结构 + 长度阈值 + 叶子内容嗅探”。** 信封字段天然极短，一律原样保留（同时保留错误状态判定能力）；只对超长字符串叶子本身做轻量内容嗅探（检测 Markdown 标题/表格/代码块或二次序列化 JSON），无论它藏在 `data.content` 还是 `info.body` 都能精准识别并独立剥离。 |
| **3. 仅做“单字段 > 阈值外置”是否足够？** | 只拆出超过 `2,000` 字符的字符串字段，其余短标量全保留。 | **实证否决，升级为纵横双治三步流水线。** 用本次 `get_klg_files`（33KB，0 个字段 > 2,000 字符）和 `knowledge_retrieval`（18KB，单条 `content` 仅 90～740 字符）实测验证：只治纵向大字段对长列表无效。必须在纵向剥离之后补上“数组常量列无损提升 + 超限纯净 `.json` 落盘与样本预览”。 |
| **4. 是否采用 LangGraph 中间件实现？** | 参考 DeerFlow `ToolOutputBudgetMiddleware`，改写为 LangGraph / LangChain 中间件。 | **明确否决，坚守洋葱架构红线。** 当前 `unified_graph.py` 是单节点 `step` 自控循环，未使用 `ToolNode` 或框架 Middleware；`AGENT.md` 明确要求 `core/` 仅依赖 Python 标准库、零框架侵入。借鉴中间件“可插拔管道”设计思想，但落地为 **`core/` 纯函数变换管道 + `adapters/` 薄 I/O 协作者**。 |

**四条设计铁律（核心思想浓缩）**：
1. **纯净数据与安全围栏彻底解耦**：磁盘落盘文件只存纯净原始载荷（`.json` / `.md` / `.txt`），绝不混入 `0:` 前缀或 `[不可信外部数据开始]` 标签；安全围栏仅包裹在最终喂给模型的 `TOOL` 消息最外层。
2. **格式感知，绝不把结构降维成纯文本**：JSON 保持 JSON 语义、Markdown 提取标题大纲与行号、纯文本日志才走头尾截断。
3. **先无损、再折叠、最后才外置**：尽可能用无损去冗余和结构化瘦身让模型“一步看懂免回查”；实在装不下时，给出完整结构样本 + 纯净文件路径让模型“一步直达”。
4. **0 模型参与、纯确定性、框架无关**：全部裁剪与压缩算法位于 `core/`，零额外 Token 消耗、零幻觉风险、毫秒级可单测。

---

## 五、解决方案（To-Be 详细设计）

### 5.1 总体架构与三步流水线

```mermaid
%%{init: {"theme":"base","flowchart":{"htmlLabels":true,"curve":"basis","padding":16,"nodeSpacing":56,"rankSpacing":72,"wrappingWidth":200,"useMaxWidth":true}}}%%
flowchart TD
    classDef hub fill:#DBEAFE,stroke:#1D4ED8,stroke-width:2.5px,color:#1E3A8A,font-weight:bold
    classDef worker fill:#FFFFFF,stroke:#64748B,stroke-width:1.2px,color:#0F172A
    classDef check fill:#FEF3C7,stroke:#D97706,stroke-width:1.4px,color:#92400E
    classDef term fill:#F1F5F9,stroke:#334155,stroke-width:1.8px,color:#0F172A,font-weight:bold

    IN((纯净工具载荷<br/>未包安全围栏)):::term --> parseJson{"是否可解析为<br/>JSON 结构？"}:::check

    subgraph CORE["core/ 层 · 纯确定性变换管道（0 框架 / 0 I/O）"]
        step1["Step 1 · 纵向大字段剥离<br/>信封与短标量保留，超长叶子嗅探 MD/JSON/TXT"]:::worker
        check1{"序列化长度是否<br/>小于等于目标上限？"}:::check
        step2["Step 2 · 横向数组无损瘦身<br/>list of dict 常量列提升 + 紧凑表结构"]:::worker
        check2{"瘦身后长度是否<br/>小于等于目标上限？"}:::check
        step3["Step 3 · 超限整包外置计划<br/>规划纯净 .json 落盘 + 信封 + 字段 + 前 K 条样本"]:::worker
        nonJson["非 JSON 分支<br/>嗅探 Markdown 提取目录 TOC 或日志头尾预览"]:::worker
        planOut{{"输出声明式计划<br/>ToolOutputPlan"}}:::hub

        step1 --> check1
        check1 -.->|"是"| planOut
        check1 -.->|"否"| step2 --> check2
        check2 -.->|"是"| planOut
        check2 -.->|"否"| step3 --> planOut
        nonJson --> planOut
    end

    parseJson -.->|"是"| step1
    parseJson -.->|"否"| nonJson

    subgraph ADAPTER["adapters/graph/ 层 · 薄 I/O 协作者（tool_output_pipeline.py）"]
        writeFiles["按计划将纯净文件写入沙箱<br/>/work/.tool_outputs/（失败则降级纯内存预览）"]:::worker
        fence["仅在最外层包裹状态前缀与安全围栏<br/>0: + 不可信外部数据开始/结束"]:::worker
        emitEvt["发射可观测事件并写入 messages<br/>tool_output_budgeted"]:::worker

        writeFiles --> fence --> emitEvt
    end

    planOut --> writeFiles
    emitEvt --> OUT(((进入模型上下文))):::term
```

### 5.2 前置重构：彻底解耦“纯净载荷”与“安全围栏”

在调用管道前，工具执行分支（`builtin`、`external`、`registered_http`）统一产出结构化的原始载体，不再在工具内部提前把安全标签焊死在字符串里：
- `raw_payload: str`：远端 API 或沙箱命令返回的**纯净原文**（无 `0: ` 前缀、无 `[不可信外部数据开始]` 围栏）；
- `ok: bool` / `exit_code: int`：执行成败状态；
- `source: str`：来源标识（如 `tool:knowledge_retrieval`、`web_read`）；
- `is_untrusted: bool`：是否来自外部不可信边界（`external` 与 `registered_http` 为 `True`，沙箱内置工具为 `False`）；
- `content_type: str | None`：HTTP 响应头 `Content-Type`（可选提示，不作为唯一判据）。

> **安全边界保证**：无论是否触发外置，只要 `is_untrusted == True`，最终进入 `ModelMessage(ModelRole.TOOL, ...)` 的文本最外层**必定**经 `wrap_untrusted_external_text(source, body)` 包裹；落盘到 `/work/.tool_outputs/` 的文件为纯净数据文件（与 `/inputs/` 上传文件同属沙箱只读/工作区不可信输入材料，受既有沙箱禁网与核验硬边界隔离）。

### 5.3 阈值策略：动态比例兜底 + 叶子独立阈值

不再使用单一全局写死的 `12,000` 魔数，改为两个语义清晰、可配置且自带安全默认值的参数：

| 参数名 | 默认值计算 | 职责与意图 |
| :--- | :--- | :--- |
| `leaf_externalize_chars` | `2,000` 字符 | **纵向阈值**：当单次总输出超过 `tool_output_char_limit` 时，JSON 树内任意单个字符串叶子超过此长度即触发内容嗅探与独立剥离，防止单篇长正文霸占结构视图。 |
| `tool_output_char_limit` | `min(12_000, max(4_000, int(max_input_chars * 0.08)))`（120k 窗口下默认 `9,600` 字符，可在配置中覆盖） | **单次一步直达总预算**：锚定总上下文窗口 `max_input_chars` 比例（约 8%，两者强联动），防止多次“卡线大响应”在几步内直接打满窗口。 |
| `fallback_preview_max_chars`（内置常量） | `min(tool_output_char_limit, 4_500)` | **Step 3 外置预览收紧预算**：一旦落入 Step 3 整包落盘，完整原始数据已持久化至 `.json`，送模预览预算自动收紧到 `<= 4,500` 字符，防止多轮高频检索累积撑爆 `max_input_chars`。 |

### 5.4 核心三步流水线规则（`core/tool_output_budget.py`）

#### Step 1：纵向大字段剥离与格式嗅探（JSON 路径）
1. **解析与二次序列化兼容**：对 `raw_payload` 尝试 `json.loads`。递归遍历时，若遇到某字符串值以 `{` 或 `[` 开头且长度 `> 512`、能成功 `json.loads` 为容器对象，允许最多展开 1 层再继续治理（兼容老旧接口把 JSON 塞进 `data` 字符串的常见写法）。
2. **信封与短标量全保留**：`int`/`float`/`bool`/`None` 以及长度 `<= leaf_externalize_chars` 的字符串原样保留。
3. **超长叶子独立剥离**：凡长度 `> leaf_externalize_chars` 的字符串叶子：
   - **Markdown 嗅探**（纯规则判断：包含多行文本，且命中至少两类特征如 `# `～`#### ` 标题、Markdown 表格 `|...|`、围栏代码块 ```` ``` ````、有序/无序列表）：
     - 规划写入纯净文件 `/work/.tool_outputs/{action_id}_{seq}.md`；
     - 在 JSON 原位替换为轻量引用对象：
       ```json
       {
         "_externalized": true,
         "format": "markdown",
         "path": "/work/.tool_outputs/act_xxx_1.md",
         "chars": 14820,
         "lines": 216,
         "headings": [
           {"level": 1, "title": "股票期权经纪业务管理办法", "line": 1},
           {"level": 2, "title": "第三章 营业部资格条件", "line": 48}
         ],
         "preview": "第一条 为规范证券公司营业部开展..."
       }
       ```
   - **普通长纯文本**：
     - 规划写入纯净文件 `/work/.tool_outputs/{action_id}_{seq}.txt`；
     - 原位替换为 `{"_externalized": true, "format": "text", "path": "...", "chars": ..., "lines": ..., "head_preview": "...", "tail_preview": "..."}`。
4. 若 Step 1 完成后，JSON 紧凑序列化长度 `<= tool_output_char_limit`，直接结束流水线返回。

#### Step 2：横向对象数组无损瘦身（专治长列表爆炸）
当 Step 1 后仍超 `tool_output_char_limit` 时，递归查找长度 `>= 4` 且全部元素均为 `dict` 的数组（如 `data.items`、`data.results`）：
1. **常量列提升（零信息丢失）**：统计所有元素中“每个元素都存在且值完全相等”的键（例如 60 条记录里完全一致的 `kb_id`、`file_type: "document"`、`node_type: "file"`、`status: "ready"`、`source_url: null`、`published_at: null`），统一提取到 `common_fields`。
2. **列式紧凑表达（消除重复键名）**：将剩余差异键抽取为有序 `columns` 表头，每条记录按 `columns` 顺序转为 `rows` 二维数组（缺失键补 `null`）：
   ```json
   {
     "_compact_table": true,
     "total_items": 60,
     "common_fields": {
       "kb_id": "c26315fe...",
       "file_type": "document",
       "node_type": "file",
       "status": "ready",
       "source_url": null
     },
     "columns": ["node_id", "name", "path", "size", "url"],
     "rows": [
       ["6be16707...", "证券投资顾问业务管理办法.pdf", "公司制度/...", 607242, "https://..."]
     ]
   }
   ```
3. **无损判定**：该变换 100% 保留全部短标量事实，不丢任何字段；若变换后整体长度 `<= tool_output_char_limit`（实测对几十条的列表通常可直接压缩 40%～60%），直接结束流水线，模型无需二次回查。

#### Step 3：超限整包外置兜底（纯净 `.json` + 结构化样本预览）
若经 Step 1 + Step 2 后仍超过 `tool_output_char_limit`（如返回 200+ 条大列表或高度异构大 JSON）：
1. **整包纯净落盘**：将**未经安全围栏污染的原始 JSON**（或按需 `indent=2` 便于阅读/检索）规划写入 `/work/.tool_outputs/{action_id}.json`。
2. **结构化样本预览**（替代盲切头尾，并与磁盘 `.json` 100% 同构）：
   - 保留完整顶层信封字段（`code`、`message`、`total` 等）；
   - 基于 Step 1 结果（**不采纳 Step 2 的 `_compact_table` 结构改写**）保持超长数组为原生 `list[dict]`，在收紧后的预览预算 `min(tool_output_char_limit, 4_500)` 内自适应截留前 `K` 条完整样本（优先保证至少 3 条），并在摘要头部集中列出各截留数组的 `JSONPath` 与总条数/省略条数，确保模型看到的结构与磁盘 `.json` 完全一致；
   - 明确给出纯净 `.json` 路径及**精确回查指引**（例如：`完整纯净原始 JSON 已保存至 /work/.tool_outputs/<action_id>.json，可用 python3 -c "import json; d=json.load(open('...'))" 按字段筛选`，**绝不再对 JSON 文件提示 `sed -n '起行,止行p'`**）。

#### 非 JSON 分支（Markdown 文档 / 日志 / 纯文本）
当 `raw_payload` 不是合法 JSON 且长度超过 `tool_output_char_limit` 时：
- **Markdown 文本**：落盘纯净 `/work/.tool_outputs/{action_id}.md`，返回自动提取的 **标题目录（TOC + 行号范围）+ 开头导语**，指引模型按行号使用 `read` 精准读取对应章节；
- **纯文本 / Bash 输出 / 报错日志**：落盘纯净 `/work/.tool_outputs/{action_id}.txt`，沿用「头部预览 + 尾部预览（确保保留错误栈与 Exit Code）」+ `read`/`grep`/`sed` 指引。

### 5.5 模块落位与代码结构（严格遵循洋葱架构）

| 模块路径 | 层级 | 核心职责 | 依赖红线 |
| :--- | :--- | :--- | :--- |
| `services/agent-worker/src/core/tool_output_budget.py` | `core` | 纯函数三步流水线、Markdown/JSON 嗅探器、`ExternalFileSpec` 与 `ToolOutputPlan` 值对象（与 `core/context_budget.py` 协同，原 `format_tool_output_with_external_ref` 收敛为纯文本兜底分支） | 仅 Python 标准库（`json`/`re`/`dataclasses`），**零框架、零 I/O** |
| `services/agent-worker/src/adapters/graph/tool_output_pipeline.py` | `adapters.graph` | 薄 I/O 协作者：调用 `core` 生成计划 → 按需拉起沙箱写入纯净文件（失败优雅降级）→ 最外层拼接状态前缀与不可信安全围栏 → 返回可观测元信息 | 不入侵 `core`，不决定任务终态 |
| `services/agent-worker/src/adapters/graph/unified_graph.py` | `adapters.graph` | 剥离工具结果格式化与安全围栏过早拼接的逻辑，统一委托 `tool_output_pipeline`，并新增发射 `tool_output_budgeted` trace 事件 | 顺手为 1,540 行文件减负；保留回查 `/work/.tool_outputs/` 防递归外置规则 |

### 5.6 降级策略与可观测性

1. **无沙箱 / 落盘失败降级**：当 `self.session is None` 或沙箱写盘返回非零时，不阻断主流程：Step 1 改为仅保留字段内短预览（不附路径），Step 2 正常生效（纯内存零 I/O 仍能无损瘦身），Step 3 退化为纯内存结构化样本预览并标明未落盘原因。
2. **防递归外置**：当模型调用 `read` 读取 `/work/.tool_outputs/*` 时，继续跳过整包外置；但通过 `bash` 读取外置文件产生的大输出仍受单次预算保护。
3. **可观测事件（`exec_events`）**：只要触发 Step 1/2/3 任一治理动作，发射一条 `audience="trace"` 的 `tool_output_budgeted` 事件，记录：
   - `action_id`、`tool_name`、`detected_format`（`json` / `markdown` / `text`）
   - `original_chars`、`final_chars`、`compression_ratio`
   - `stages_applied`（如 `["leaf_externalize", "table_compact"]` 或 `["json_fallback_externalize"]`）
   - `external_files`（落盘的纯净文件路径与各自字节数）

---

## 六、解决了什么问题（前后对照与验收判据）

### 6.1 问题解决对照表

| 既有痛点 | 当前表现（As-Is） | 新方案表现（To-Be） |
| :--- | :--- | :--- |
| **安全壳污染落盘文件** | `[不可信外部数据开始]` 与 `0:` 写进 `.txt`，模型被迫手写字符串 `split`/`replace` 扒皮 | 磁盘文件 100% 纯净合法 `.json` / `.md` / `.txt`；安全围栏仅包在送模 `TOOL` 消息最外层 |
| **单行 JSON 无法按行回查** | 33KB 挤在第 2 行，`sed -n '1,40p'` 扑空浪费步数 | 结构化摘要 + 纯净 `.json` + `json.load` 指引；内嵌大 Markdown 拆成独立 `.md` + 标题行号目录 |
| **盲切头尾丢核心目录** | 20 条检索结果只剩第 1 条半截 + 第 20 条尾巴，丢掉第 2～19 条 | 保留完整信封 + 列表全部条目的结构化信息或前 K 条高相关完整样本，避免盲目回查 |
| **短字段长列表（横向爆炸）** | `get_klg_files` 33KB 全是短字段，无压缩手段直接触发外置 | 常量列提升 + 列式表压缩（无损降噪 40%～60%），大量中小列表可一步直达免外置 |
| **12,000 硬阈值卡线撑爆** | 11,945 字符直接原样灌入，吃掉 10% 总窗口 | 按 `max_input_chars` 比例动态锚定单次上限 + 2,000 字符叶子阈值分层治理 |
| **配置负担与架构侵入** | 若下沉 Tool Hub 需人工打标；若用 LangGraph 中间件违背洋葱红线 | **0 人工打标、0 框架入侵、0 模型额外消耗**，`core/` 毫秒级单测全覆盖 |
| **治理过程黑盒不可见** | 只能靠重放 checkpoint 排查 | `exec_events` 直接记录压缩前后字符数、生效阶段与外置文件清单 |

### 6.2 验收判据（后续实施完成标准）

1. **`core/` 零依赖单元测试**：覆盖深层嵌套 JSON（含 `code`/`status`/`message` 信封）、内嵌超长 Markdown 提取 TOC、二次序列化 JSON 字符串、60 条含常量列的 `list[dict]` 无损压缩、300 条超大数组样本兜底、纯 Markdown 文档、普通 Bash 报错日志（保留 Exit Code）、以及 `is_untrusted` 与落盘隔离断言。
2. **历史真实样本离线回归**：直接拿 `exec_d71d377c0f0b4475878874139ef028de` 中的 `get_klg_files` 与 `knowledge_retrieval` 真实结构样本跑新管道，验证：
   - 落盘的 `.json` 文件可被 `json.loads()` **直接无报错解析**；
   - `get_klg_files` 经 Step 2 无损瘦身后字符体积较原始 JSON 下降 **≥ 40%** 且零字段丢失；
   - `knowledge_retrieval`（20 条）预览完整保留信封与头部高相关结果目录，无残缺半截 JSON 片段。
3. **沙箱集成与降级验收**：验证真实 Docker 沙箱内纯净文件可读可解析、关闭沙箱时优雅退回内存样本预览且不抛异常、`exec_events` 正确记录 `tool_output_budgeted` 事件。
