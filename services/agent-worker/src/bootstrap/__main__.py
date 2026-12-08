"""
模块定位：bootstrap 层模块执行入口。
核心职责：允许通过 `python -m bootstrap` 启动服务。
设计边界：具体参数解析与组装委托给 CLI。
"""

from bootstrap.cli import main

main()
