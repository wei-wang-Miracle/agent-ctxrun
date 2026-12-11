# 导向完成介入能力实施计划

> 本计划执行已确认的设计规格，按用户要求在当前工作区推进至验收完成。

**目标** 让每条新消息自 Gateway 可靠受理后，结合关联 execution 的权威状态完成意图裁决、协作式控制、进展接力与服务侧验收。

**架构** 每条消息继续创建独立 execution。Gateway 负责 session_seq 与 context_execution_ids，Worker 在同一租约内完成协调及业务推进，以阶段快照和原子账本状态形成连续性。

**技术栈** Python 3.12、FastAPI、SQLAlchemy、SQLite/PostgreSQL、MinIO、TypeScript/React、现有 pytest 与 Web 测试工具。

**规格** `docs/superpowers/specs/2026-12-10-completion-oriented-intervention-design.md`，验收依据为其中 A1–A14。

## 全局约束

- Worker 不存储 `session_id` 或 `session_seq`。
- `dependencies` 保持只接受同用户且 `state == ended` 的 execution。
- 前序 execution 接棒时与阶段快照在同一事务内收口为 `ended/incomplete`。
- 生产配置模板、API 契约、Schema 与 Worker 设计文档随行为变更同步。
- SSRF 目标限制和远端状态响应正文校验仍属后置修复，不纳入验收。
- 保留工作区原有未提交改动，不创建 worktree，不提交或合并。

## 实施阶段

### 阶段一 可靠投递与上下文范围

- [x] 保留 Gateway 消息先落账、session_seq、request_id 幂等补发和 context_execution_ids 组装。
- [ ] 验证同 session 不同消息并发转发顺序，后续消息纳入更早 pending 消息，并增加竞态测试。
- [ ] 验证 Web 对每笔运行中 execution 持续展示状态，不因 focused execution 切换而隐藏。

### 阶段二 Worker 状态协调与快照底座

- [x] 建立 context execution、协调阶段、完成范围、阶段快照、接棒关系与 GC 引用。
- [ ] 修复阶段快照提交的 intent_version 条件门禁并覆盖旧版/错误版本边界。
- [ ] 实现意图快筛与结构化裁决、版本复核、取消/失败解障、INDEPENDENT 解屏障。
- [ ] 实现阶段快照提交、MinIO 上传保护与回读、来源状态收口及后继快照绑定。
- [ ] 恢复来源快照工作区并累计继承原始输入附件与待办，校验 SHA-256 和隔离未核验产物。

### 阶段三 协作式安全停点与控制

- [ ] 统一消息介入与 `/controls` 的派发门禁、在途动作排空、续租、超时取消和安全快照路径。
- [ ] 证明已自然完成的工具动作保留真实回执，只有超时仍在途动作记录为 unknown。
- [ ] 接入协调与业务独立并发槽位及组合根读取器。

### 阶段四 完成范围验货与端到端呈现

- [ ] 实现 control_action、stage_delivery、goal_delivery 的服务侧完成门禁。
- [ ] 验证阶段及最终产物查询、下载、接棒状态、按钮控制和 Web 轮询。
- [ ] 同步 Gateway/Worker/Web 契约、Schema、配置模板及 Worker 设计规格。

### 阶段五 验收

- [ ] 运行 Worker、Gateway、Web 定向与完整测试以及前端构建，修复回归。
- [ ] 对照 A1–A14 逐项记录测试或真实组件证据。
- [ ] 对 PostgreSQL、MinIO、Docker 等不可用的真实组件明确标注未验证项，不以替身测试宣称通过。
- [ ] 检查工作区差异和 `git diff --check`，确保没有覆盖任务前已有改动。
