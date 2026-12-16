"""
模块定位：bootstrap 层 —— 配置加载器与强类型校验模型（启动安检门）。
核心职责：把磁盘上的 `worker.yaml` 和进程环境变量解析、校验成只读的 `WorkerSettings` 配置对象，
          拦截重复键、未知字段、错误版本、明文凭据以及缺失/非法的 `*_env` 变量名。
设计边界：只负责“静态声明校验与凭据安全封装（SecretStr）”，刻意不创建任何数据库连接、网络客户端或沙箱容器；
          真正按配置初始化外部环境和运行时限制由 `composition.py` 承担。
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
    """承载执行并发、协调并发与介入判定/排空时限。"""
    max_concurrent_executions: Annotated[int, Field(ge=1)] = 2
    max_concurrent_coordinations: Annotated[int, Field(ge=1)]
    drain_timeout_seconds: Annotated[float, Field(gt=0)] = 10.0
    intent_timeout_seconds: Annotated[float, Field(gt=0)] = 15.0

    @model_validator(mode="before")
    @classmethod
    def default_coordination_capacity(cls, value):
        """默认协调槽为执行槽的两倍，且至少保留四个轻量协调名额。"""
        if isinstance(value, dict) and "max_concurrent_coordinations" not in value:
            execution_capacity = value.get("max_concurrent_executions", 2)
            if isinstance(execution_capacity, int) and not isinstance(execution_capacity, bool):
                value = {**value, "max_concurrent_coordinations": max(4, execution_capacity * 2)}
        return value


class BudgetConfig(_StrictModel):
    """
    承载创建时使用的模型步数、输入预算、Token 双水位压缩阈值、输出长度与工具长输出治理阈值。
    联动说明：
        1. `max_input_tokens` 为阶段一输入 Token 上限；未显式配置时按 `max(256, int(max_input_chars * 0.8))`
           从 `max_input_chars` 平滑推导（默认 `120000` → `96000` Tokens）；
        2. 双水位控制：`compaction_trigger_ratio`（默认 0.72）触发一次滚动压缩并将活跃尾段回落到
           `compaction_keep_recent_ratio`（默认 0.28），`hard_limit_ratio`（默认 0.92）作为连续硬淘汰安全阀；
        3. `max_input_chars` 同时作为未显式配置 `tool_output_char_limit` 时的动态锚点：
           `min(12000, max(4000, int(max_input_chars * 0.08)))`；
        4. `leaf_externalize_chars` 仅在单次返回总长超过 `tool_output_char_limit` 后参与 JSON 纵向叶子剥离；
        5. `max_model_steps` 与上下文累积体积直接相关，长步数任务建议开启 `compaction_enabled: true`。
    """
    max_model_steps: Annotated[int, Field(ge=1)] = 8
    max_output_tokens: Annotated[int, Field(ge=1)] = 16000
    max_input_chars: Annotated[int, Field(ge=256)] = 120000
    max_input_tokens: Annotated[int, Field(ge=256)] | None = None
    compaction_enabled: bool = True
    compaction_trigger_ratio: Annotated[float, Field(gt=0.0, lt=1.0)] = 0.72
    compaction_keep_recent_ratio: Annotated[float, Field(gt=0.0, lt=1.0)] = 0.28
    hard_limit_ratio: Annotated[float, Field(gt=0.0, le=1.0)] = 0.92
    tool_output_char_limit: Annotated[int, Field(ge=256)] | None = None
    leaf_externalize_chars: Annotated[int, Field(ge=128)] = 2000

    @model_validator(mode="after")
    def validate_watermarks(self) -> BudgetConfig:
        """校验双水位与硬安全阀比例严格递增，避免压缩立即反复震荡或安全阀低于高水位。"""
        if not (self.compaction_keep_recent_ratio < self.compaction_trigger_ratio < self.hard_limit_ratio):
            raise ValueError(
                "budget 水位比例必须严格满足 compaction_keep_recent_ratio < compaction_trigger_ratio < hard_limit_ratio"
            )
        return self


class DatabaseConfig(_StrictModel):
    """以环境变量名声明数据库 DSN，并只在运行时保存 SecretStr。"""
    dsn_env: str
    dsn: SecretStr
    sqlite_user_id: Annotated[str, Field(min_length=1, max_length=255)] | None = None

    @model_validator(mode="after")
    def require_sqlite_owner(self):
        """SQLite 实例固定为一个受信入口用户。"""
        if self.dsn.get_secret_value().startswith(("sqlite:", "sqlite+")):
            if not self.sqlite_user_id or not self.sqlite_user_id.strip():
                raise ValueError("SQLite 需要指定 database.sqlite_user_id")
        elif self.sqlite_user_id is not None:
            raise ValueError("database.sqlite_user_id 仅适用于 SQLite")
        return self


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


class SandboxConfig(_StrictModel):
    """描述与对象存储解耦的隔离沙箱配置，按需用于内置工具与完整 Skill 执行。"""

    enabled: bool = True
    provider: Literal["local", "docker"] = "docker"
    image: str = "python:3.12-slim"


class FileConfig(_StrictModel):
    sandbox: Literal["local", "docker"] = "docker"
    image: str = "python:3.12-slim"
    endpoint: str
    bucket: str
    secure: bool = True
    max_input_bytes: Annotated[int, Field(ge=1024)] = 64 * 1024 * 1024
    max_workspace_archive_bytes: Annotated[int, Field(ge=1)] = 64 * 1024 * 1024
    max_stage_artifact_bytes: Annotated[int, Field(ge=1)] = 16 * 1024 * 1024
    access_key_env: str
    secret_key_env: str
    access_key: SecretStr
    secret_key: SecretStr


class CapabilityHubConfig(_StrictModel):
    """描述 C2 Capability Hub 服务的连接地址与服务令牌环境变量指针。"""

    base_url: str
    token_env: str
    token: SecretStr
    timeout_seconds: Annotated[float, Field(gt=0)] = 10.0


SkillHubConfig = CapabilityHubConfig


class ExternalToolsConfig(_StrictModel):
    """描述 C2 标准部署下的受控外部 HTTP 工具与已注册 Tool 的网络传输与 SSRF 白名单参数。"""

    enabled: bool = False
    timeout_seconds: Annotated[float, Field(gt=0)] = 10.0
    max_transient_retries: Annotated[int, Field(ge=0, le=5)] = 2
    search_endpoint: str | None = None
    status_endpoint: str | None = None
    allowed_hosts: list[str] = Field(default_factory=list)
    allow_private_networks: bool = False


class WorkerSettings(_StrictModel):
    """汇总通过严格校验并完成密钥引用解析的启动设置。"""
    version: Literal[1]
    worker: WorkerConfig
    database: DatabaseConfig
    model: ModelConfig
    sandbox: SandboxConfig | None = None
    files: FileConfig | None = None
    capability_hub: CapabilityHubConfig | None = None
    external_tools: ExternalToolsConfig | None = None
    budget: BudgetConfig = Field(default_factory=BudgetConfig)

    @model_validator(mode="before")
    @classmethod
    def compat_skill_hub_field(cls, value):
        """兼容旧字段名 `skill_hub`，映射至主字段 `capability_hub`；两者同时出现时拒绝。"""
        if isinstance(value, dict) and "skill_hub" in value:
            if "capability_hub" in value:
                raise ValueError("配置不能同时包含 capability_hub 与旧字段 skill_hub，请只保留 capability_hub")
            value = {**value}
            value["capability_hub"] = value.pop("skill_hub")
        return value

    @property
    def skill_hub(self) -> CapabilityHubConfig | None:
        """只读兼容属性：返回 `capability_hub`，避免既有调用方断裂。"""
        return self.capability_hub

    @model_validator(mode="after")
    def validate_sandbox_and_files(self) -> WorkerSettings:
        """启用了 MinIO 文件能力时，禁止通过 `sandbox.enabled=false` 显式关闭隔离沙箱。"""
        if self.files is not None and self.sandbox is not None and not self.sandbox.enabled:
            raise ValueError("已启用 files 时必须保持隔离沙箱可用（sandbox.enabled 不能为 false）")
        return self


def load_config(path: str | Path, *, environ: dict[str, str] | None = None) -> WorkerSettings:
    """
    功能：读取 `worker.yaml` 并从环境变量解析所有 `*_env` 凭据，生成不可变配置模型。
    作用：在服务初始化任何外部连接前完成全部静态检查；支持在测试中通过 `environ` 注入隔离环境变量。
    参数：
        path: YAML 配置文件路径。
        environ: 可选的环境变量字典，测试时可传入替身；为 None 时读取当前进程 `os.environ`。
    返回：
        WorkerSettings：已通过类型/约束校验并完成 `SecretStr` 凭据解析的配置对象。
    """
    config_path = Path(path)
    # 第一步：使用拒绝重复键的 SafeLoader 解析 YAML，防止同名键静默覆盖导致排障困难。
    try:
        raw = yaml.load(config_path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
    except FileNotFoundError:
        raise ConfigError(f"配置文件不存在：{config_path}") from None
    except yaml.YAMLError as error:
        raise ConfigError(f"YAML 配置格式错误：{error.problem or '无法解析'}") from None

    # 第二步：校验根节点、版本与核心段结构，拒绝将密码或 API Key 明文写进 YAML。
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

    # 第三步：按 `*_env` 指定的环境变量名读取真实凭据并包装成 `SecretStr`；
    # 若存在可选的 `files` 段，则一并校验对象存储所需的 `access_key_env` / `secret_key_env`。
    files = raw.get("files")
    credentials = [
        (database, "dsn_env", "dsn"),
        (model, "api_key_env", "api_key"),
    ]
    if files is not None:
        if not isinstance(files, dict):
            raise ConfigError("files 必须是映射")
        if "access_key" in files or "secret_key" in files:
            raise ConfigError("对象存储凭据必须使用 *_env 引用")
        credentials.extend([(files, "access_key_env", "access_key"), (files, "secret_key_env", "secret_key")])
    has_capability_hub = "capability_hub" in raw
    has_skill_hub = "skill_hub" in raw
    if has_capability_hub and has_skill_hub:
        raise ConfigError("配置不能同时包含 capability_hub 与旧字段 skill_hub，请只保留 capability_hub")
    if has_skill_hub:
        raw["capability_hub"] = raw.pop("skill_hub")
    capability_hub = raw.get("capability_hub")
    if capability_hub is not None:
        if not isinstance(capability_hub, dict):
            raise ConfigError("capability_hub 必须是映射")
        if "token" in capability_hub:
            raise ConfigError("Capability Hub 令牌必须使用 token_env 引用")
        credentials.append((capability_hub, "token_env", "token"))
    values = os.environ if environ is None else environ
    for section, variable_field, secret_field in credentials:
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

    # 第四步：交由 Pydantic 做最终严格类型与业务组合校验；
    # 校验错误仅保留字段路径和错误类型，绝不包含输入值或 SecretStr 内容。
    try:
        return WorkerSettings.model_validate(raw)
    except ValidationError as error:
        details = "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or '<root>'}: {item['type']}"
            for item in error.errors(include_input=False, include_url=False)
        )
        raise ConfigError(f"配置校验失败：{details}") from None
