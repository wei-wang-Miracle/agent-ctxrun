"""
模块定位：Skill Hub core 层 —— HTTP API Tool 定义校验、脱敏与可见性裁决纯规则。
核心职责：集中实现 API Tool 标识规范、内置保留名拦截、URL 模板与参数绑定一致性校验、
          静态凭据 KV 脱敏掩码生成、增量合并规则以及可见性与调用权裁决。
设计边界：纯无状态内存计算，严格不依赖数据库、FastAPI、httpx 或任何外部 I/O。
协作关系：被 `application/tool_service.py` 与 `adapters/persistence/repository.py` 调用。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

from .categories import normalize_category_id
from .domain import DEFAULT_CATEGORY_ID, SkillDomainError
from .rules import normalize_tags

# 工具 slug 正则：小写字母开头，总长度 2..64，仅允许小写字母、数字、下划线或连字符
TOOL_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")

# 路径占位符抽取正则与控制字符检测
_PATH_PLACEHOLDER_PATTERN = re.compile(r"\{([^{}]+)\}")
_CONTROL_CHAR_PATTERN = re.compile(r"[\r\n\x00]")

# 与 agent-worker 内置工具完全一致的保留名称集合，防止模型函数名冲突或覆盖系统工具
RESERVED_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "ls",
        "glob",
        "grep",
        "read",
        "write",
        "str_replace",
        "bash",
        "publish_artifacts",
        "web_search",
        "web_read",
        "file_download",
        "api_request",
    }
)

VALID_TOOL_VISIBILITIES: frozenset[str] = frozenset({"public", "protected", "private"})
VALID_TOOL_STATUSES: frozenset[str] = frozenset({"active", "disabled"})
VALID_HTTP_METHODS: frozenset[str] = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
VALID_PARAM_BINDINGS: frozenset[str] = frozenset({"path", "query", "header", "body"})
VALID_SIDE_EFFECTS: frozenset[str] = frozenset({"read", "write"})

MIN_TIMEOUT_SECONDS = 1.0
MAX_TIMEOUT_SECONDS = 60.0
MIN_RESPONSE_BYTES = 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB 硬上限


@dataclass(frozen=True)
class ToolAccessDecision:
    """
    功能：承载某用户对指定 HTTP Tool 的可见性、管理权与调用权裁决结果。
    作用：将“目录可见”与“可调用 runtime-spec”分离，防止 `protected` 未授权漏调或 `private` 信息泄露。
    """

    visible: bool
    manageable: bool
    can_invoke: bool
    access_source: str | None


@dataclass(frozen=True)
class ValidatedToolSpec:
    """
    功能：经过完整契约校验并规范化后的 HTTP Tool 定义值对象。
    作用：确保进入仓储层与运行时拉取端的工具定义在方法、模板、Schema 与安全阈值上严格一致。
    """

    name: str
    display_name: str
    description: str
    category_id: str
    tags: list[str]
    visibility: str
    status: str
    http_method: str
    url_template: str
    parameters_schema_json: dict[str, Any]
    param_bindings_json: dict[str, str]
    static_headers_json: dict[str, str]
    auth_headers_json: dict[str, str]
    auth_query_json: dict[str, str]
    side_effect: str
    require_confirmation: bool
    idempotent: bool
    timeout_seconds: float
    max_response_bytes: int


def mask_auth_kv(kv: Mapping[str, str] | None) -> dict[str, str]:
    """
    功能：对鉴权键值对执行强制脱敏，仅保留键名并将值统一掩码为 `"****"`。
    作用：作为公共端接口的最后脱敏防线，确保列表与详情响应绝不出现明文凭据。
    """
    if not kv:
        return {}
    return {str(key): "****" for key in kv}


def evaluate_tool_access(
    *,
    owner_user_id: str,
    visibility: str,
    viewer_user_id: str,
    has_direct_grant: bool,
    has_group_grant: bool,
) -> ToolAccessDecision:
    """
    功能：统一裁决当前用户对指定 Tool 的可见性、管理权与调用权。
    作用：保证 `GET /tools`、`GET /tools/{id}` 与 `GET /tools/{id}/runtime-spec` 使用同一套权限矩阵。
    """
    if viewer_user_id == owner_user_id:
        return ToolAccessDecision(
            visible=True,
            manageable=True,
            can_invoke=True,
            access_source="owner",
        )

    if visibility == "public":
        return ToolAccessDecision(
            visible=True,
            manageable=False,
            can_invoke=True,
            access_source="public",
        )

    if visibility == "protected":
        if has_direct_grant:
            return ToolAccessDecision(
                visible=True,
                manageable=False,
                can_invoke=True,
                access_source="direct_grant",
            )
        if has_group_grant:
            return ToolAccessDecision(
                visible=True,
                manageable=False,
                can_invoke=True,
                access_source="group",
            )
        return ToolAccessDecision(
            visible=True,
            manageable=False,
            can_invoke=False,
            access_source=None,
        )

    # 私有 Tool 对非作者彻底不可感知，外部统一表现为 404
    return ToolAccessDecision(
        visible=False,
        manageable=False,
        can_invoke=False,
        access_source=None,
    )


def _validate_kv_dict(
    raw: Any,
    *,
    field_label: str,
    case_insensitive_keys: bool,
    forbid_crlf: bool,
) -> dict[str, str]:
    """校验静态请求头、鉴权头或鉴权查询参数字典，拦截空键值、控制字符与大小写冲突键。"""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise SkillDomainError(422, f"{field_label} 必须为键值对对象", error_code="INVALID_TOOL_KV")

    cleaned: dict[str, str] = {}
    seen_lower: set[str] = set()
    for raw_key, raw_val in raw.items():
        if not isinstance(raw_key, str):
            raise SkillDomainError(422, f"{field_label} 键名必须为字符串", error_code="INVALID_TOOL_KV")
        key = raw_key.strip()
        if not 1 <= len(key) <= 128 or _CONTROL_CHAR_PATTERN.search(key):
            raise SkillDomainError(
                422,
                f"{field_label} 键名须为 1-128 位且不得包含控制字符",
                error_code="INVALID_TOOL_KV",
            )
        if case_insensitive_keys:
            lowered = key.lower()
            if lowered in seen_lower:
                raise SkillDomainError(
                    422,
                    f"{field_label} 存在大小写冲突的重复请求头键：{key}",
                    error_code="DUPLICATE_HEADER_KEY",
                )
            seen_lower.add(lowered)

        if not isinstance(raw_val, str) or not raw_val.strip():
            raise SkillDomainError(
                422,
                f"{field_label} 中键 {key} 的值必须为非空字符串",
                error_code="EMPTY_AUTH_VALUE",
            )
        if forbid_crlf and _CONTROL_CHAR_PATTERN.search(raw_val):
            raise SkillDomainError(
                422,
                f"{field_label} 中键 {key} 的值不得包含换行或控制字符",
                error_code="INVALID_HEADER_VALUE",
            )
        cleaned[key] = raw_val
    return cleaned


def merge_auth_kv(
    existing: Mapping[str, str] | None,
    updates: Mapping[str, Any] | None,
    remove_keys: Iterable[str] | None,
    *,
    field_label: str,
    case_insensitive_keys: bool,
    forbid_crlf: bool,
) -> dict[str, str]:
    """
    功能：在局部更新（PATCH）时安全合并鉴权键值对与显式删除键列表。
    作用：确保未传字段完整保留原凭据，键值 `null` 或 `remove_*_keys` 精确移除，
          且任何空字符串 `""` 都会被立即拒绝（422），防止凭据被意外清空。
    """
    merged: dict[str, str] = {str(k): str(v) for k, v in (existing or {}).items()}

    if updates is not None:
        if not isinstance(updates, Mapping):
            raise SkillDomainError(422, f"{field_label} 必须为键值对对象", error_code="INVALID_TOOL_KV")
        for raw_key, raw_val in updates.items():
            if not isinstance(raw_key, str):
                raise SkillDomainError(422, f"{field_label} 键名必须为字符串", error_code="INVALID_TOOL_KV")
            key = raw_key.strip()
            if not 1 <= len(key) <= 128 or _CONTROL_CHAR_PATTERN.search(key):
                raise SkillDomainError(
                    422,
                    f"{field_label} 键名须为 1-128 位且不得包含控制字符",
                    error_code="INVALID_TOOL_KV",
                )

            if raw_val is None:
                # 若传入值为 null，按契约显式清除对应键（Header 同时匹配忽略大小写的既有键）
                if case_insensitive_keys:
                    to_del = [k for k in merged if k.lower() == key.lower()]
                    for k in to_del:
                        merged.pop(k, None)
                else:
                    merged.pop(key, None)
                continue

            if not isinstance(raw_val, str) or not raw_val.strip():
                raise SkillDomainError(
                    422,
                    f"{field_label} 中键 {key} 的值不能为空字符串；如需删除请传 null 或使用删除键列表",
                    error_code="EMPTY_AUTH_VALUE",
                )
            if forbid_crlf and _CONTROL_CHAR_PATTERN.search(raw_val):
                raise SkillDomainError(
                    422,
                    f"{field_label} 中键 {key} 的值不得包含换行或控制字符",
                    error_code="INVALID_HEADER_VALUE",
                )

            if case_insensitive_keys:
                # 避免大小写不同但同名的请求头同时滞留，先清理旧大小写键再写入新键值
                for old_key in [k for k in merged if k.lower() == key.lower() and k != key]:
                    merged.pop(old_key, None)
            merged[key] = raw_val

    if remove_keys is not None:
        if isinstance(remove_keys, (str, bytes)) or not isinstance(remove_keys, Iterable):
            raise SkillDomainError(422, f"{field_label} 删除键列表必须为字符串数组", error_code="INVALID_TOOL_KV")
        for raw_key in remove_keys:
            if not isinstance(raw_key, str) or not raw_key.strip():
                raise SkillDomainError(422, f"{field_label} 待删除键名必须为非空字符串", error_code="INVALID_TOOL_KV")
            key = raw_key.strip()
            if case_insensitive_keys:
                for old_key in [k for k in merged if k.lower() == key.lower()]:
                    merged.pop(old_key, None)
            else:
                merged.pop(key, None)

    return merged


def _extract_and_validate_url_template(raw_url: Any) -> tuple[str, set[str]]:
    """校验 URL 模板仅含 http/https、非空 hostname、无 Host/Scheme 占位符，并提取路径占位符集合。"""
    if not isinstance(raw_url, str):
        raise SkillDomainError(422, "url_template 必须为字符串", error_code="INVALID_URL_TEMPLATE")
    cleaned = raw_url.strip()
    if not 1 <= len(cleaned) <= 1024 or any(ch.isspace() or ch == "\x00" for ch in cleaned):
        raise SkillDomainError(
            422,
            "url_template 须为 1-1024 位非空 URL 且不得包含空白或控制字符",
            error_code="INVALID_URL_TEMPLATE",
        )

    try:
        parsed = urlsplit(cleaned)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise SkillDomainError(
            422,
            f"url_template 格式不合法，无法解析主机或端口: {exc}",
            error_code="INVALID_URL_TEMPLATE",
        ) from exc

    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or "{" in parsed.scheme or "}" in parsed.scheme:
        raise SkillDomainError(
            422,
            "url_template 仅支持 http:// 或 https:// 协议且协议段禁止占位符",
            error_code="INVALID_URL_SCHEME",
        )
    if not parsed.netloc or not hostname:
        raise SkillDomainError(
            422,
            "url_template 必须包含合法的主机名（hostname）",
            error_code="INVALID_URL_HOST",
        )
    # 阻断 https://{host}/... 或 https://api.example.com:{port}/... 通过占位符篡改网络目标
    if "{" in parsed.netloc or "}" in parsed.netloc:
        raise SkillDomainError(
            422,
            "url_template 的主机与端口段（netloc）严禁包含 {param} 占位符",
            error_code="PLACEHOLDER_IN_HOST",
        )
    if "{" in parsed.query or "}" in parsed.query or "{" in parsed.fragment or "}" in parsed.fragment:
        raise SkillDomainError(
            422,
            "请勿在 url_template 的查询串或锚点中使用 {param} 占位符，查询参数请使用 param_bindings_json",
            error_code="PLACEHOLDER_IN_QUERY",
        )

    # 剥离合法 {param} 后如仍残余孤立花括号，说明存在未闭合或嵌套语法错误
    residual = _PATH_PLACEHOLDER_PATTERN.sub("", parsed.path)
    if "{" in residual or "}" in residual:
        raise SkillDomainError(
            422,
            "url_template 路径中存在空花括号或未闭合的占位符",
            error_code="MALFORMED_PATH_PLACEHOLDER",
        )

    placeholders: set[str] = set()
    for match in _PATH_PLACEHOLDER_PATTERN.finditer(parsed.path):
        param_name = match.group(1)
        if not param_name or any(ch.isspace() or ch == "/" for ch in param_name):
            raise SkillDomainError(
                422,
                f"路径占位符 {{{param_name}}} 格式非法",
                error_code="MALFORMED_PATH_PLACEHOLDER",
            )
        placeholders.add(param_name)

    return cleaned, placeholders


def _validate_parameters_schema(raw_schema: Any) -> dict[str, Any]:
    """校验参数 Schema 符合 OpenAPI 子集规范（object / properties / required / additionalProperties: false）。"""
    if not isinstance(raw_schema, Mapping):
        raise SkillDomainError(422, "parameters_schema_json 必须为 JSON Schema 对象", error_code="INVALID_TOOL_SCHEMA")
    if raw_schema.get("type") != "object":
        raise SkillDomainError(
            422,
            'parameters_schema_json.type 必须为 "object"',
            error_code="INVALID_TOOL_SCHEMA",
        )

    raw_props = raw_schema.get("properties")
    if not isinstance(raw_props, Mapping):
        raise SkillDomainError(
            422,
            "parameters_schema_json.properties 必须为对象字典",
            error_code="INVALID_TOOL_SCHEMA",
        )
    normalized_props: dict[str, Any] = {}
    for prop_name, prop_def in raw_props.items():
        if not isinstance(prop_name, str) or not prop_name.strip():
            raise SkillDomainError(
                422,
                "parameters_schema_json.properties 键名必须为非空字符串",
                error_code="INVALID_TOOL_SCHEMA",
            )
        if not isinstance(prop_def, Mapping):
            raise SkillDomainError(
                422,
                f"参数 {prop_name} 的 Schema 定义必须为对象",
                error_code="INVALID_TOOL_SCHEMA",
            )
        normalized_props[prop_name] = dict(prop_def)

    raw_required = raw_schema.get("required", [])
    if not isinstance(raw_required, list):
        raise SkillDomainError(
            422,
            "parameters_schema_json.required 必须为字符串列表",
            error_code="INVALID_TOOL_SCHEMA",
        )
    deduped_required: list[str] = []
    seen_req: set[str] = set()
    for req_name in raw_required:
        if not isinstance(req_name, str) or req_name not in normalized_props:
            raise SkillDomainError(
                422,
                f"parameters_schema_json.required 中的参数 {req_name!r} 未在 properties 中声明",
                error_code="INVALID_TOOL_SCHEMA",
            )
        if req_name not in seen_req:
            seen_req.add(req_name)
            deduped_required.append(req_name)

    additional_props = raw_schema.get("additionalProperties", False)
    if additional_props is not False:
        raise SkillDomainError(
            422,
            "parameters_schema_json.additionalProperties 必须为 false",
            error_code="INVALID_TOOL_SCHEMA",
        )

    normalized = dict(raw_schema)
    normalized["type"] = "object"
    normalized["properties"] = normalized_props
    normalized["required"] = deduped_required
    normalized["additionalProperties"] = False
    return normalized


def validate_tool_definition(payload: Mapping[str, Any]) -> ValidatedToolSpec:
    """
    功能：校验完整 HTTP API Tool 定义并输出规范化不可变值对象 `ValidatedToolSpec`。
    作用：作为创建（POST）与局部更新合并后（PATCH）的统一领域门禁，保证参数 Schema、
          路径占位符、HTTP 方法、请求头冲突、确认默认值与超时阈值全面合法。
    参数：
        payload: 待校验的工具定义字典，字段命名与 `contracts/api/tool-hub.md` 对齐。
    返回：
        ValidatedToolSpec：通过校验且规范化后的领域值对象。
    异常：
        SkillDomainError(422)：任意字段格式、保留名、模板占位符或绑定一致性不合规时抛出。
    """
    # 第一步：校验工具标识 slug 与内置保留工具名互斥
    raw_name = payload.get("name")
    if not isinstance(raw_name, str):
        raise SkillDomainError(422, "工具标识 name 必须为字符串", error_code="INVALID_TOOL_NAME")
    name = raw_name.strip()
    if not TOOL_NAME_PATTERN.fullmatch(name):
        raise SkillDomainError(
            422,
            "工具标识 name 须以小写字母开头，由 2-64 位小写字母、数字、下划线或连字符组成",
            error_code="INVALID_TOOL_NAME",
        )
    if name in RESERVED_TOOL_NAMES:
        raise SkillDomainError(
            422,
            f"工具标识 {name} 为内置系统保留名称，请改用其他名称",
            error_code="RESERVED_TOOL_NAME",
        )

    raw_display_name = payload.get("display_name")
    if not isinstance(raw_display_name, str) or not 1 <= len(raw_display_name.strip()) <= 128:
        raise SkillDomainError(422, "display_name 须为 1-128 个非空字符", error_code="INVALID_DISPLAY_NAME")
    display_name = raw_display_name.strip()

    raw_desc = payload.get("description")
    if not isinstance(raw_desc, str) or not 1 <= len(raw_desc.strip()) <= 2048:
        raise SkillDomainError(422, "description 须为 1-2048 个非空字符", error_code="INVALID_DESCRIPTION")
    description = raw_desc.strip()

    raw_category = payload.get("category_id")
    if raw_category is not None and not isinstance(raw_category, str):
        raise SkillDomainError(422, "category_id 必须为字符串", error_code="INVALID_CATEGORY")
    category_id = normalize_category_id(raw_category if raw_category is not None else DEFAULT_CATEGORY_ID)

    raw_tags = payload.get("tags")
    if raw_tags is not None and not isinstance(raw_tags, (str, list, tuple)):
        raise SkillDomainError(422, "tags 必须为字符串数组或逗号分隔字符串", error_code="INVALID_TAGS")
    tags = normalize_tags(raw_tags, max_count=8)

    visibility = payload.get("visibility", "private")
    if not isinstance(visibility, str) or visibility not in VALID_TOOL_VISIBILITIES:
        raise SkillDomainError(422, f"不支持的可见性：{visibility}", error_code="INVALID_VISIBILITY")

    status = payload.get("status", "active")
    if not isinstance(status, str) or status not in VALID_TOOL_STATUSES:
        raise SkillDomainError(422, f"不支持的 Tool 状态：{status}", error_code="INVALID_TOOL_STATUS")

    raw_method = payload.get("http_method")
    if not isinstance(raw_method, str):
        raise SkillDomainError(422, "http_method 必须为字符串", error_code="INVALID_HTTP_METHOD")
    http_method = raw_method.strip().upper()
    if http_method not in VALID_HTTP_METHODS:
        raise SkillDomainError(
            422,
            f"不支持的 HTTP 方法：{raw_method}，仅支持 GET/POST/PUT/PATCH/DELETE",
            error_code="INVALID_HTTP_METHOD",
        )

    # 第二步：校验 URL 模板、参数 Schema 与 param_bindings_json 三者交叉一致性
    url_template, path_placeholders = _extract_and_validate_url_template(payload.get("url_template"))
    parameters_schema = _validate_parameters_schema(payload.get("parameters_schema_json"))
    prop_names = set(parameters_schema["properties"].keys())

    raw_bindings = payload.get("param_bindings_json")
    if not isinstance(raw_bindings, Mapping):
        raise SkillDomainError(422, "param_bindings_json 必须为字典对象", error_code="INVALID_PARAM_BINDINGS")

    param_bindings: dict[str, str] = {}
    path_bound_params: set[str] = set()
    for param_key, binding_loc in raw_bindings.items():
        if not isinstance(param_key, str) or param_key not in prop_names:
            raise SkillDomainError(
                422,
                f"param_bindings_json 中的参数 {param_key!r} 未在 parameters_schema_json.properties 中定义",
                error_code="UNDECLARED_PARAM_BINDING",
            )
        if not isinstance(binding_loc, str) or binding_loc not in VALID_PARAM_BINDINGS:
            raise SkillDomainError(
                422,
                f"参数 {param_key} 的绑定位置 {binding_loc!r} 非法，仅允许 path/query/header/body",
                error_code="INVALID_PARAM_BINDING_LOCATION",
            )
        if http_method in {"GET", "DELETE"} and binding_loc == "body":
            raise SkillDomainError(
                422,
                f"{http_method} 请求方法默认禁止绑定 body 参数（{param_key}）",
                error_code="BODY_BINDING_NOT_ALLOWED",
            )
        if binding_loc == "path":
            path_bound_params.add(param_key)
        param_bindings[param_key] = binding_loc

    missing_path_bindings = path_placeholders - path_bound_params
    if missing_path_bindings:
        raise SkillDomainError(
            422,
            f"URL 路径占位符 {', '.join(sorted(missing_path_bindings))} 必须在 param_bindings_json 中绑定为 path 且存在于 properties",
            error_code="UNBOUND_PATH_PLACEHOLDER",
        )
    extra_path_bindings = path_bound_params - path_placeholders
    if extra_path_bindings:
        raise SkillDomainError(
            422,
            f"绑定为 path 的参数 {', '.join(sorted(extra_path_bindings))} 未在 url_template 路径中声明为占位符",
            error_code="ORPHAN_PATH_BINDING",
        )

    # 第三步：校验静态头与鉴权 KV，防止非敏感头与鉴权头重名造成执行期覆盖歧义
    static_headers = _validate_kv_dict(
        payload.get("static_headers_json"),
        field_label="static_headers_json",
        case_insensitive_keys=True,
        forbid_crlf=True,
    )
    auth_headers = _validate_kv_dict(
        payload.get("auth_headers_json"),
        field_label="auth_headers_json",
        case_insensitive_keys=True,
        forbid_crlf=True,
    )
    auth_query = _validate_kv_dict(
        payload.get("auth_query_json"),
        field_label="auth_query_json",
        case_insensitive_keys=False,
        forbid_crlf=False,
    )
    header_overlap = {k.lower() for k in static_headers} & {k.lower() for k in auth_headers}
    if header_overlap:
        raise SkillDomainError(
            422,
            f"static_headers_json 与 auth_headers_json 存在同名冲突请求头：{', '.join(sorted(header_overlap))}",
            error_code="HEADER_CONFLICT",
        )

    # 第四步：校验读写属性、人工确认默认值及资源上限阈值
    side_effect = payload.get("side_effect", "read")
    if not isinstance(side_effect, str) or side_effect not in VALID_SIDE_EFFECTS:
        raise SkillDomainError(422, f"side_effect 仅支持 read 或 write：{side_effect}", error_code="INVALID_SIDE_EFFECT")

    raw_confirm = payload.get("require_confirmation")
    if raw_confirm is None:
        # 写操作默认开启人工确认门禁，避免未经批准直接向远端业务系统发出变更请求
        require_confirmation = side_effect == "write"
    elif isinstance(raw_confirm, bool):
        require_confirmation = raw_confirm
    else:
        raise SkillDomainError(422, "require_confirmation 必须为布尔值", error_code="INVALID_REQUIRE_CONFIRMATION")

    raw_idempotent = payload.get("idempotent", False)
    if not isinstance(raw_idempotent, bool):
        raise SkillDomainError(422, "idempotent 必须为布尔值", error_code="INVALID_IDEMPOTENT")

    raw_timeout = payload.get("timeout_seconds", 15.0)
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise SkillDomainError(422, "timeout_seconds 必须为数值", error_code="INVALID_TIMEOUT")
    timeout_seconds = float(raw_timeout)
    if not MIN_TIMEOUT_SECONDS <= timeout_seconds <= MAX_TIMEOUT_SECONDS:
        raise SkillDomainError(
            422,
            f"timeout_seconds 须在 {MIN_TIMEOUT_SECONDS} 至 {MAX_TIMEOUT_SECONDS} 秒之间",
            error_code="INVALID_TIMEOUT",
        )

    raw_max_bytes = payload.get("max_response_bytes", 1048576)
    if isinstance(raw_max_bytes, bool) or not isinstance(raw_max_bytes, int):
        raise SkillDomainError(422, "max_response_bytes 必须为整数", error_code="INVALID_MAX_RESPONSE_BYTES")
    if not MIN_RESPONSE_BYTES <= raw_max_bytes <= MAX_RESPONSE_BYTES:
        raise SkillDomainError(
            422,
            f"max_response_bytes 须在 {MIN_RESPONSE_BYTES} 至 {MAX_RESPONSE_BYTES} 字节之间",
            error_code="INVALID_MAX_RESPONSE_BYTES",
        )

    return ValidatedToolSpec(
        name=name,
        display_name=display_name,
        description=description,
        category_id=category_id,
        tags=tags,
        visibility=visibility,
        status=status,
        http_method=http_method,
        url_template=url_template,
        parameters_schema_json=parameters_schema,
        param_bindings_json=param_bindings,
        static_headers_json=static_headers,
        auth_headers_json=auth_headers,
        auth_query_json=auth_query,
        side_effect=side_effect,
        require_confirmation=require_confirmation,
        idempotent=raw_idempotent,
        timeout_seconds=timeout_seconds,
        max_response_bytes=raw_max_bytes,
    )
