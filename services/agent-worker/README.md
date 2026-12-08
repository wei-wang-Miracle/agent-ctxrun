# Agent Worker

Agent Worker 是一个通用执行内核。调用方通过统一服务提交执行请求、传入上下文与资源，并接收进度和产物。即使没有 Skill 和外部工具，Worker 也可以对话、处理文件并交付结果。

- **首次阅读：[技术总设计：稳定内核与能力扩展](docs/design/architecture.md)**。从一个文件合并请求看内核如何独立交付，了解扩展在何时参与、哪些裁决不能交给扩展。
- [平台架构（agent-ctxrun）](../../docs/design/platform-architecture.md)说明未来平台演进的 Monorepo 包结构、Runtime 与周边能力服务边界以及跨服务调用链。
- [架构设计](docs/design/system-architecture.md)说明系统由哪些组件组成、各层依赖谁，以及部署和执行时序怎样衔接。
- [代码结构与配置设计](docs/design/code-structure.md)说明 Python 包职责、适配器组装、部署配置与执行授权的边界。
- [功能与职责设计](docs/superpowers/specs/2026-12-07-agent-worker-design.md)记录对外契约、执行生命周期和验收场景。
- [分阶段实施路线图](docs/roadmap.md)记录各阶段的交付目标、先后关系和验证要求。

当前处于设计阶段。行为约定以设计稿为准，阶段计划和实测结果以路线图为准。调整对外行为时，先更新设计稿及对应验收场景，再同步实施计划。
