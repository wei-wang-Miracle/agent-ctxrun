"""
模块定位：bootstrap 层命令行入口。
核心职责：定位并校验配置，在服务开始监听前初始化数据库，再运行 ASGI 应用。
设计边界：不输出凭据或完整配置；服务组件由 composition 统一装配。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import uvicorn

from bootstrap.composition import create_application
from bootstrap.config import ConfigError, load_config


def main() -> None:
    """解析启动参数并在监听前校验配置与数据库。"""
    parser = argparse.ArgumentParser(prog="agent-worker", description="启动 Agent Worker A1 服务")
    parser.add_argument("--config", type=Path, help="Worker YAML 配置路径")
    args = parser.parse_args()
    config_path = args.config or Path(os.environ.get("AGENT_WORKER_CONFIG_PATH") or "worker.yaml")
    try:
        settings = load_config(config_path)
        app = create_application(settings)
    except ConfigError as error:
        print(f"Agent Worker 配置错误：{error}", file=sys.stderr)
        raise SystemExit(2) from None
    except Exception as error:
        # 驱动异常文本可能包含 DSN；命令行只报告错误类型，不打印原始异常。
        print(f"Agent Worker 启动失败（{type(error).__name__}）；请检查数据库与模型连接配置。", file=sys.stderr)
        raise SystemExit(1) from None
    uvicorn.run(app, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
