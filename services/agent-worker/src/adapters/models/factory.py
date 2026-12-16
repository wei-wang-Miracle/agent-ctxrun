"""
模块定位：adapters.models 层 —— 模型客户端工厂。
核心职责：依据已校验部署配置创建 OpenAI-compatible LangChain 客户端。
设计边界：只在启动组装时选择实现；新协议通过新增注册分支接入，不污染 ModelPort。
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlparse

import httpx
from langchain_openai import ChatOpenAI

from adapters.models.openai_compatible import LangChainOpenAICompatibleModel
from bootstrap.config import ModelConfig


def _should_bypass_env_for_no_proxy(base_url: str) -> bool:
    """
    功能：判断目标模型端点是否命中 `NO_PROXY` / `no_proxy` 列表。
    作用：当系统环境配置了 `ALL_PROXY=socks5://...` 但缺少 `socksio` 依赖时，
          若目标地址明确在直连白名单（或本机环回地址）中，可直接关闭 `trust_env` 避免无谓报错。
    参数：
        base_url: 模型服务的基础 URL。
    返回：
        bool：命中直连规则时返回 True，否则返回 False。
    """
    host = (urlparse(base_url).hostname or "").lower()
    if not host:
        return False
    if host in {"127.0.0.1", "localhost", "::1"}:
        return True
    raw_no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    for item in raw_no_proxy.split(","):
        rule = item.strip().lower()
        if not rule:
            continue
        if rule == "*" or host == rule or (rule.startswith(".") and host.endswith(rule)):
            return True
        if rule.startswith("*.") and (host == rule[2:] or host.endswith(rule[1:])):
            return True
    return False


def create_model_adapter(
    config: ModelConfig,
    *,
    http_client: Any | None = None,
    http_async_client: Any | None = None,
) -> LangChainOpenAICompatibleModel:
    """
    功能：创建 DeepSeek 公域或兼容私有端点对应的模型端口实现。
    作用：在保持凭据仅写入客户端内部的前提下，隔离测试注入传输层并兜底处理缺失 `socksio` 的环境变量代理。
    参数：
        config: 已通过严格校验的模型配置。
        http_client: 可选同步 httpx 客户端（测试或自定义连接池注入用）。
        http_async_client: 可选异步 httpx 客户端（如 `MockTransport` 测试替身）。
    返回：
        LangChainOpenAICompatibleModel：实现 `ModelPort` 契约的适配器实例。
    """
    options: dict[str, Any] = {}
    if http_async_client is not None:
        options["http_async_client"] = http_async_client
        # 若测试仅注入异步 MockTransport，同步客户端也应关闭 env 代理读取，防止被宿主 ALL_PROXY=socks5 绊倒。
        options["http_client"] = http_client or httpx.Client(trust_env=False)
    elif http_client is not None:
        options["http_client"] = http_client

    try:
        client = ChatOpenAI(
            model=config.name,
            base_url=config.base_url,
            api_key=config.api_key.get_secret_value(),
            stream_usage=True,
            **options,
        )
    except ImportError as error:
        if "socksio" not in str(error) or http_client is not None or http_async_client is not None:
            raise
        # 当环境存在 socks5 代理变量但未安装 socksio 时：优先使用显式 HTTP(S) 代理或 NO_PROXY 直连兜底。
        http_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
        if _should_bypass_env_for_no_proxy(config.base_url):
            fallback_options = {
                "http_client": httpx.Client(trust_env=False),
                "http_async_client": httpx.AsyncClient(trust_env=False),
            }
        elif http_proxy:
            fallback_options = {
                "http_client": httpx.Client(proxy=http_proxy, trust_env=False),
                "http_async_client": httpx.AsyncClient(proxy=http_proxy, trust_env=False),
            }
        else:
            raise
        client = ChatOpenAI(
            model=config.name,
            base_url=config.base_url,
            api_key=config.api_key.get_secret_value(),
            stream_usage=True,
            **fallback_options,
        )
    return LangChainOpenAICompatibleModel(client)
