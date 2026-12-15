"""
模块定位：Skill Hub bootstrap 层包导出。
核心职责：汇总命令行入口、配置解析与环境装配逻辑。
设计边界：不实现业务领域逻辑，仅负责启动期校验与依赖注入连接。
协作关系：`cli.py -> config.py -> composition.py` 组成单向启动链。
"""
