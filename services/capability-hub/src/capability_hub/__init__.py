"""
模块定位：services/capability-hub 顶层包导出。
核心职责：标识独立技能编目与分发服务命名空间，不在此执行导入副作用或服务初始化。
设计边界：实际 CLI 入口位于 `capability_hub.bootstrap.cli:main`，应用装配位于 `capability_hub.bootstrap.composition`。
协作关系：与 `agent-worker` 完全解耦，仅通过 `contracts/api/skill-hub.md` 对 Gateway 提供服务。
"""
