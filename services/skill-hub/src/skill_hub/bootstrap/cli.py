"""
模块定位：Skill Hub bootstrap 层 —— 命令行启动入口。
核心职责：解析 `--config` 参数、调用 `config.py` 读取配置文件与环境变量，并通过 `uvicorn` 启动独立 HTTP 服务。
设计边界：不包含具体配置字段解析或业务逻辑，只负责确定“以何种配置启动应用”。
协作关系：作为 `cli -> config -> composition` 启动链最顶端入口，对应脚本 `ctxrun-skill-hub`。
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import uvicorn

from .composition import create_production_app
from .config import load_settings

_DEFAULT_CONFIG = str(Path(__file__).resolve().parents[3] / "config" / "skill-hub.example.yaml")


def main() -> None:
    """
    功能：Skill Hub 进程启动入口。
    作用：支持通过 `--config` 或 `SKILL_HUB_CONFIG_PATH` 指定 YAML 配置路径，默认读取内置模板。
    """
    parser = argparse.ArgumentParser(prog="ctxrun-skill-hub", description="启动独立 Skill Hub 服务")
    parser.add_argument(
        "--config",
        default=os.getenv("SKILL_HUB_CONFIG_PATH", _DEFAULT_CONFIG),
        help="Skill Hub YAML 配置文件路径（默认读取 config/skill-hub.example.yaml）",
    )
    args = parser.parse_args()
    settings = load_settings(args.config)
    app = create_production_app(settings)
    uvicorn.run(app, host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
