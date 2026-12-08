"""
模块定位：bootstrap 层启动配置加载与校验。
核心职责：安全解析 YAML、严格校验 A1 配置，并按变量名解析数据库和模型凭据。
设计边界：不创建连接或服务组件；凭据仅以 SecretStr 传递，不进入诊断文本。
"""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator


_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ConfigError(ValueError):
    """配置无法安全加载或校验时抛出的启动错误。"""


class _UniqueKeyLoader(yaml.SafeLoader):
    """拒绝 YAML 中重复键，避免后出现的值静默覆盖前值。"""


def _construct_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False) -> dict:
    """逐项构造 YAML 映射，并在覆盖键值前拒绝重复键。"""
    loader.flatten_mapping(node)
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in result:
            raise ConfigError(f"配置包含重复键：{key}")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


class _StrictModel(BaseModel):
    """统一启用未知字段拒绝与严格类型校验的配置基类。"""
    model_config = ConfigDict(extra="forbid", strict=True)


class WorkerConfig(_StrictModel):
    """承载 A1 进程内并发上限等运行配置。"""
    max_concurrent_executions: Annotated[int, Field(ge=1)] = 2


class BudgetConfig(_StrictModel):
    """承载创建时使用的模型步数与输出长度上限。"""
    max_model_steps: Annotated[int, Field(ge=1)] = 8
    max_output_tokens: Annotated[int, Field(ge=1)] = 16000


class DatabaseConfig(_StrictModel):
    """以环境变量名声明数据库 DSN，并只在运行时保存 SecretStr。"""
    dsn_env: str
    dsn: SecretStr


class ModelConfig(_StrictModel):
    """描述模型协议、provider、端点和模型名。"""
    adapter: Literal["openai_compatible"]
    provider: Literal["deepseek", "openai_compatible"]
    name: str
    api_key_env: str
    api_key: SecretStr
    base_url: str

    @model_validator(mode="after")
    def validate_provider_endpoint(self) -> ModelConfig:
        """防止 DeepSeek 公域凭据被错误发送至自定义端点。"""
        if self.provider == "deepseek" and self.base_url != "https://api.deepseek.com":
            raise ValueError("deepseek provider 固定使用官方 API endpoint")
        if self.provider == "openai_compatible" and not self.base_url:
            raise ValueError("openai_compatible provider 必须配置 base_url")
        return self


class WorkerSettings(_StrictModel):
    """汇总通过严格校验并完成密钥引用解析的启动设置。"""
    version: Literal[1]
    worker: WorkerConfig
    database: DatabaseConfig
    model: ModelConfig
    budget: BudgetConfig = Field(default_factory=BudgetConfig)


def load_config(path: str | Path, *, environ: dict[str, str] | None = None) -> WorkerSettings:
    """读取配置文件并解析必需的环境变量引用。"""
    config_path = Path(path)
    try:
        raw = yaml.load(config_path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
    except FileNotFoundError:
        raise ConfigError(f"配置文件不存在：{config_path}") from None
    except yaml.YAMLError as error:
        raise ConfigError(f"YAML 配置格式错误：{error.problem or '无法解析'}") from None

    if not isinstance(raw, dict):
        raise ConfigError("配置根节点必须是映射")
    if raw.get("version") != 1:
        raise ConfigError("不支持的配置 version")
    database = raw.get("database")
    model = raw.get("model")
    if not isinstance(database, dict) or not isinstance(model, dict):
        raise ConfigError("配置必须包含 database 与 model 映射")

    if "dsn" in database or "api_key" in model:
        raise ConfigError("配置文件不得直接包含凭据；请使用 *_env 引用环境变量")
    if model.get("provider") == "deepseek" and "base_url" not in model:
        model["base_url"] = "https://api.deepseek.com"

    values = os.environ if environ is None else environ
    for section, variable_field, secret_field in (
        (database, "dsn_env", "dsn"),
        (model, "api_key_env", "api_key"),
    ):
        variable_name = section.get(variable_field)
        if not isinstance(variable_name, str) or not variable_name:
            raise ConfigError(f"缺少有效的环境变量名称：{variable_field}")
        if not _ENV_VAR_NAME_RE.fullmatch(variable_name):
            # 严禁在错误文本中回显非法值，防止用户误把 sk-... 或 DSN 直接填进 *_env 后泄露到日志。
            raise ConfigError(f"{variable_field} 必须是合法环境变量名，不得直接填写凭据或连接串")
        value = values.get(variable_name)
        if not value:
            raise ConfigError(f"缺少必需环境变量：{variable_name}")
        section[secret_field] = SecretStr(value)

    # 校验错误仅保留字段路径和错误类型，绝不包含输入值或 SecretStr 内容。
    try:
        return WorkerSettings.model_validate(raw)
    except ValidationError as error:
        details = "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or '<root>'}: {item['type']}"
            for item in error.errors(include_input=False, include_url=False)
        )
        raise ConfigError(f"配置校验失败：{details}") from None
