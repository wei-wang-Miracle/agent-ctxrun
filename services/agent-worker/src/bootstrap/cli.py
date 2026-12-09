"""
模块定位：bootstrap 层 —— 命令行启动外壳（与 `config.py`、`composition.py` 共同组成三段式启动链）。
核心职责：只负责“决定以什么参数、从哪里读取配置并启动进程”——按优先级定位配置文件、
          驱动 `config.py` 校验、交给 `composition.py` 完成环境装配，并安全兜底启动异常后拉起 HTTP 服务。
设计边界：不自己解析 YAML 内容，不直接构造数据库/模型/沙箱对象，也不在日志中打印连接串或密钥原文。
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
    """
    功能：Worker CLI 唯一入口，串起“定位配置 → 校验凭据 → 装配环境 → 监听 HTTP”四步启动流程。
    作用：保证所有配置错误、缺失环境变量或数据库连接失败都在开始接收外部请求前暴露并退出；
          修改 `worker.yaml` 或 `.env` 后不会热更新，必须重启进程重新走完本入口才会生效。
    参数：无显式函数参数，通过命令行 `--config` 与环境变量 `AGENT_WORKER_CONFIG_PATH` 接收路径。
    返回：无返回值；配置错误以退出码 2 结束，基础设施启动失败以退出码 1 结束。
    """
    # 第一步：按固定优先级确定配置文件路径（命令行 `--config` > 环境变量 `AGENT_WORKER_CONFIG_PATH` > 当前目录 `worker.yaml`）。
    # 说明：使用 `or "worker.yaml"` 防止环境变量被设为空字符串时误解析成当前目录 `.`。
    parser = argparse.ArgumentParser(prog="agent-worker", description="启动 Agent Worker 服务")
    parser.add_argument("--config", type=Path, help="Worker YAML 配置文件路径（优先级最高）")
    parser.add_argument(
        "--collect-objects-offline", action="store_true",
        help="确认所有 Worker 已停止且对象存储已停写后，回收满七天的无引用对象",
    )
    args = parser.parse_args()
    config_path = args.config or Path(os.environ.get("AGENT_WORKER_CONFIG_PATH") or "worker.yaml")

    # 第二步：先加载并校验静态配置与环境变量，再交给 `composition.create_application` 初始化真实外部依赖。
    # 原因：如果在这里就因缺密钥或连不上库而失败，服务会直接退出，绝不会“半残状态”放行外部请求。
    try:
        settings = load_config(config_path)
        if args.collect_objects_offline:
            from bootstrap.composition import collect_objects_offline

            count = collect_objects_offline(settings)
            print(f"已回收 {count} 个无引用对象")
            return
        app = create_application(settings)
    except ConfigError as error:
        print(f"Agent Worker 配置错误：{error}", file=sys.stderr)
        raise SystemExit(2) from None
    except Exception as error:
        # 驱动异常文本可能包含 DSN 或主机凭据；命令行只报告异常类型，不打印原始异常。
        action = "离线对象回收" if args.collect_objects_offline else "Agent Worker 启动"
        print(f"{action}失败（{type(error).__name__}）；请检查数据库、模型与对象存储配置。", file=sys.stderr)
        raise SystemExit(1) from None

    # 第三步：全部环境与约束装配完毕后，再启动 ASGI 服务器对外受理 HTTP 请求。
    uvicorn.run(app, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
