# agent-ctxrun

`agent-ctxrun` 是面向智能体执行的单仓库平台。当前只建设底层执行服务 **Agent Worker**；Gateway、Web、Memory、Knowledge 和 Skill Hub 在各自进入实施阶段前不创建空壳目录或占位服务。

- [平台架构](docs/design/platform-architecture.md)：仓库结构、服务职责边界与跨服务调用链。
- [Agent Worker 项目](services/agent-worker/README.md)：Worker 当前设计与实现入口。

平台目标目录不要求一次性建齐。每项跨服务契约、部署配置和运维脚本在首次被真实实现需要时再建立。
