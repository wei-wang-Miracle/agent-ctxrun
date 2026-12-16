"""
模块定位：洋葱架构 core 层 —— 工具长输出格式感知、三步结构化治理与外置规划规则。
核心职责：
    1. 根据总输入预算 `max_input_chars` 动态计算单次工具输出上限（支持配置覆盖），替代单一固定魔数；
    2. 对超过上限的工具纯净载荷按 JSON / Markdown / 纯文本分类，执行“纵向大字段剥离 → 横向数组无损瘦身 → 超限纯净外置与结构化样本预览”三步确定性流水线；
    3. 仅产出声明式的 `ToolOutputPlan`（含待落盘的纯净 `ExternalFileSpec` 与送模预览主体），绝不自行拼接不可信安全围栏或执行磁盘/沙箱 I/O。
设计边界：仅依赖 Python 标准库，零模型调用、零框架依赖、零文件或网络 I/O；
          即使未开启沙箱（`allow_external_files=False`），也能在同一套规则下优雅退回纯内存结构化摘要。
协作关系：与 `core/context_budget.py` 协同（复用于纯文本兜底截断），由 `adapters/graph/tool_output_pipeline.py` 驱动落盘并包裹外层安全边界。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any

from core.context_budget import format_tool_output_with_external_ref

DEFAULT_LEAF_EXTERNALIZE_CHARS = 2_000
DEFAULT_TOOL_OUTPUT_WINDOW_RATIO = 0.08
DEFAULT_TOOL_OUTPUT_MIN_LIMIT = 4_000
DEFAULT_TOOL_OUTPUT_MAX_LIMIT = 12_000
DEFAULT_FALLBACK_PREVIEW_MAX_CHARS = 4_500

_SECONDARY_JSON_MIN_CHARS = 512
_MIN_COMPACT_ARRAY_LEN = 4
_MAX_HEADINGS_IN_LEAF = 30
_MAX_HEADINGS_IN_FULL_MD = 40
_PREFER_PRETTY_DISK_JSON_MAX_CHARS = 200_000

_ENVELOPE_PRESERVE_KEYS = frozenset(
    {
        "code",
        "status",
        "ok",
        "success",
        "message",
        "msg",
        "error",
        "error_code",
        "total",
        "count",
        "total_count",
        "page",
        "page_no",
        "page_size",
        "has_more",
        "next_cursor",
        "request_id",
        "trace_id",
    }
)

_ATX_HEADING_RE = re.compile(r"^[ \t]{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_MARKER_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_MD_TABLE_SEP_RE = re.compile(r"^[ \t]*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{0,}:?\s*$")
_MD_TABLE_ROW_RE = re.compile(r"^[ \t]*\|.+\|[ \t]*$")
_MD_LIST_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+\.)\s+\S")
_SAFE_ACTION_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


@dataclass(frozen=True, slots=True)
class ExternalFileSpec:
    """
    功能：描述一次工具输出治理计划中需要写入沙箱 `.tool_outputs` 的单个纯净文件。
    作用：保证磁盘落盘内容 100% 为合法 JSON / Markdown / 纯文本，绝不混入退出码或不可信数据围栏。
    """

    path: str
    content: str
    fmt: str  # "json" | "markdown" | "text"
    chars: int
    lines: int


@dataclass(frozen=True, slots=True)
class ToolOutputPlan:
    """
    功能：封装三步流水线生成的不可变输出治理计划。
    作用：将“纯粹的结构化裁剪决策”与“adapters 层沙箱写盘/安全围栏/指标上报”彻底隔离。
    """

    body_text: str
    detected_format: str  # "json" | "markdown" | "text"
    was_budgeted: bool
    stages_applied: tuple[str, ...]
    external_files: tuple[ExternalFileSpec, ...]
    original_chars: int
    planned_body_chars: int


def compute_tool_output_char_limit(
    max_input_chars: int,
    *,
    configured_limit: int | None = None,
) -> int:
    """
    功能：计算当前执行上下文对应的单次工具输出字符上限。
    作用：将阈值锚定在总输入预算的约 8%（默认夹逼在 [4,000, 12,000]，120k 窗口下为 9,600），
          防止 11,945 字符这类卡线大报文在几步内直接打满窗口；若显式配置覆盖值则优先使用。
    """
    if configured_limit is not None:
        if configured_limit < 256:
            raise ValueError("tool_output_char_limit 必须大于等于 256")
        return configured_limit
    if max_input_chars < 1:
        raise ValueError("max_input_chars 必须大于等于 1")
    dynamic = int(max_input_chars * DEFAULT_TOOL_OUTPUT_WINDOW_RATIO)
    return min(DEFAULT_TOOL_OUTPUT_MAX_LIMIT, max(DEFAULT_TOOL_OUTPUT_MIN_LIMIT, dynamic))


def _sanitize_action_id(action_id: str) -> str:
    """清洗 action_id 为安全的单段文件名，防止路径穿越或异常字符。"""
    cleaned = _SAFE_ACTION_ID_RE.sub("_", action_id).strip("._")
    return cleaned or "tool_output"


def _count_lines(text: str) -> int:
    """统计文本行数（与 read/sed 行号口径一致）。"""
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def _compact_json_dumps(obj: Any) -> str:
    """以最紧凑格式序列化 JSON，用于预算长度判定与无损传输。"""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _pretty_json_dumps(obj: Any) -> str:
    """以缩进格式序列化 JSON，便于模型直观阅读结构化样本与磁盘文件检索。"""
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _json_strict_equal(a: Any, b: Any) -> bool:
    """
    功能：按 JSON 类型语义严格判等。
    原因：Python 中 `True == 1`、`False == 0` 为真，若直接用 `==` 提取常量列会把布尔与整数混为同值。
    """
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_strict_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_json_strict_equal(a[k], b[k]) for k in a)
    return a == b


def _try_parse_json_container(text: str) -> tuple[bool, Any]:
    """仅当字符串形态明显为 JSON 对象或数组时尝试解析，避免把普通数字/引号文本误判为 JSON。"""
    stripped = text.strip()
    if not stripped or stripped[0] not in ("{", "["):
        return False, None
    try:
        parsed = json.loads(stripped)
    except (ValueError, TypeError):
        return False, None
    if isinstance(parsed, (dict, list)):
        return True, parsed
    return False, None


def _detect_markdown(text: str, *, content_type: str | None = None) -> bool:
    """
    功能：轻量级纯规则嗅探一段多行文本是否为 Markdown 文档。
    作用：只针对长正文叶子或非 JSON 长文本执行，通过多特征命中避免把日志或 JSON 误判为 Markdown。
    """
    if "\n" not in text:
        return False
    stripped = text.strip()
    if stripped.startswith(("{", "[")) and stripped.endswith(("}", "]")):
        return False
    if content_type and "markdown" in content_type.lower():
        return True

    has_heading = False
    has_fence = False
    has_table_sep = False
    table_rows = 0
    list_lines = 0
    in_fence = False

    for line in text.splitlines()[:400]:
        if _FENCE_MARKER_RE.match(line):
            has_fence = True
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if _ATX_HEADING_RE.match(line):
            has_heading = True
        elif _MD_TABLE_SEP_RE.match(line):
            has_table_sep = True
        elif _MD_TABLE_ROW_RE.match(line):
            table_rows += 1
        elif _MD_LIST_RE.match(line):
            list_lines += 1

    categories = sum(
        (
            1 if has_heading else 0,
            1 if has_fence else 0,
            1 if (has_table_sep or table_rows >= 2) else 0,
            1 if list_lines >= 2 else 0,
        )
    )
    return categories >= 2


def _extract_markdown_headings(
    text: str,
    *,
    max_headings: int = _MAX_HEADINGS_IN_LEAF,
) -> list[dict[str, Any]]:
    """提取 Markdown 各级标题及精确 1-based 行号，自动跳过代码块内的 `#` 注释行。"""
    headings: list[dict[str, Any]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line_no, line in enumerate(text.splitlines(), start=1):
        fence_match = _FENCE_MARKER_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
            continue
        if in_fence:
            continue
        m = _ATX_HEADING_RE.match(line)
        if m:
            level = len(m.group(1))
            if level <= 4:
                headings.append(
                    {
                        "level": level,
                        "title": m.group(2).strip()[:120],
                        "line": line_no,
                    }
                )
                if len(headings) >= max_headings:
                    break
    return headings


def _step1_externalize_leaves(
    node: Any,
    *,
    safe_action_id: str,
    leaf_externalize_chars: int,
    allow_external_files: bool,
) -> tuple[Any, list[ExternalFileSpec], bool, bool]:
    """
    功能：流水线 Step 1 —— 纵向大字段剥离与二次序列化展开。
    作用：保留全部数字/布尔/空值与不超过阈值的短标量；只对超长字符串叶子做 MD/TXT 嗅探并剥离。
    返回：`(变换后对象, 待落盘子文件列表, 是否触发了叶子剥离, 是否展开过二次 JSON)`。
    """
    files: list[ExternalFileSpec] = []
    leaf_budgeted = False
    unpacked_secondary = False
    seq = 0

    def walk(value: Any, *, allow_secondary: bool) -> Any:
        nonlocal seq, leaf_budgeted, unpacked_secondary
        if isinstance(value, dict):
            return {k: walk(v, allow_secondary=allow_secondary) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(item, allow_secondary=allow_secondary) for item in value]
        if isinstance(value, str):
            # 最多展开 1 层二次序列化 JSON 字符串（常见于老接口把 JSON 塞进 data 字符串），随后继续纵向治理。
            if allow_secondary and len(value) > _SECONDARY_JSON_MIN_CHARS:
                ok, inner = _try_parse_json_container(value)
                if ok:
                    unpacked_secondary = True
                    return walk(inner, allow_secondary=False)

            if len(value) <= leaf_externalize_chars:
                return value

            leaf_budgeted = True
            total_chars = len(value)
            total_lines = _count_lines(value)
            is_md = _detect_markdown(value)

            if allow_external_files:
                seq += 1
                ext = "md" if is_md else "txt"
                file_path = f"/work/.tool_outputs/{safe_action_id}_{seq}.{ext}"
                files.append(
                    ExternalFileSpec(
                        path=file_path,
                        content=value,
                        fmt="markdown" if is_md else "text",
                        chars=total_chars,
                        lines=total_lines,
                    )
                )
                if is_md:
                    return {
                        "_externalized": True,
                        "format": "markdown",
                        "path": file_path,
                        "chars": total_chars,
                        "lines": total_lines,
                        "headings": _extract_markdown_headings(value),
                        "preview": value[:240].strip(),
                    }
                return {
                    "_externalized": True,
                    "format": "text",
                    "path": file_path,
                    "chars": total_chars,
                    "lines": total_lines,
                    "head_preview": value[:300],
                    "tail_preview": value[-200:],
                }

            # 无沙箱降级：不造假路径，直接在字段内保留长度与摘要/标题大纲。
            if is_md:
                return {
                    "_externalized": False,
                    "format": "markdown",
                    "note": "未启用沙箱，已保留标题大纲与前段预览",
                    "chars": total_chars,
                    "lines": total_lines,
                    "headings": _extract_markdown_headings(value, max_headings=20),
                    "preview": value[:400].strip(),
                }
            return {
                "_externalized": False,
                "format": "text",
                "note": "未启用沙箱，已保留首尾预览",
                "chars": total_chars,
                "lines": total_lines,
                "head_preview": value[:400],
                "tail_preview": value[-200:],
            }
        return value

    transformed = walk(node, allow_secondary=True)
    return transformed, files, leaf_budgeted, unpacked_secondary


def _step2_compact_tables(node: Any) -> tuple[Any, bool]:
    """
    功能：流水线 Step 2 —— 横向对象数组无损瘦身。
    作用：针对长度 >= 4 且全为 dict 的数组，提升所有元素完全相同的常量列到 `common_fields`，
          并将剩余差异列转为 `columns + rows` 紧凑表结构；仅在体积确实变小时采纳，保证 100% 无损且无负优化。
    """
    compacted_any = False

    def walk(value: Any) -> Any:
        nonlocal compacted_any
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        if isinstance(value, list):
            walked_items = [walk(item) for item in value]
            if len(walked_items) >= _MIN_COMPACT_ARRAY_LEN and all(
                isinstance(item, dict) for item in walked_items
            ):
                compact_candidate = _try_compact_dict_list(walked_items)
                if compact_candidate is not None:
                    if len(_compact_json_dumps(compact_candidate)) < len(_compact_json_dumps(walked_items)):
                        compacted_any = True
                        return compact_candidate
            return walked_items
        return value

    return walk(node), compacted_any


def _try_compact_dict_list(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    """将全 dict 列表尝试无损提取 `common_fields` + `columns` + `rows`。"""
    ordered_keys: list[str] = []
    seen: set[str] = set()
    for item in items:
        for k in item.keys():
            if k not in seen:
                seen.add(k)
                ordered_keys.append(k)
    if not ordered_keys:
        return None

    common_fields: dict[str, Any] = {}
    diff_columns: list[str] = []
    for k in ordered_keys:
        if all(k in item for item in items):
            first_val = items[0][k]
            if all(_json_strict_equal(item[k], first_val) for item in items[1:]):
                common_fields[k] = first_val
                continue
        diff_columns.append(k)

    rows = [[item.get(col, None) for col in diff_columns] for item in items] if diff_columns else []
    return {
        "_compact_table": True,
        "total_items": len(items),
        "common_fields": common_fields,
        "columns": diff_columns,
        "rows": rows,
    }


@dataclass(frozen=True, slots=True)
class _ListTruncationNote:
    """记录 Step 3 预览中各个数组截留样本的 JSONPath 与总条数，供摘要头部集中说明。"""

    json_path: str
    total_items: int
    shown_items: int


def _find_max_sampleable_len(node: Any) -> int:
    """统计 Step 1 后的 JSON 树中列表的最大长度，用来确定 Step 3 自适应 K 的搜索上界。"""
    max_len = 0

    def walk(value: Any) -> None:
        nonlocal max_len
        if isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            max_len = max(max_len, len(value))
            for item in value:
                walk(item)

    walk(node)
    return max_len


def _is_short_primitive_list(items: list[Any], *, max_len: int) -> bool:
    """判断是否为短小原始标量列表（如少量标签），避免对无害小数组画蛇添足做截留。"""
    if len(items) > max_len:
        return False
    return all(
        x is None or isinstance(x, (bool, int, float)) or (isinstance(x, str) and len(x) <= 40)
        for x in items
    )


def _build_step3_preview_obj(
    node: Any,
    *,
    sample_k: int,
    max_dict_keys: int | None = None,
    max_str_len: int | None = None,
) -> tuple[Any, list[_ListTruncationNote]]:
    """
    功能：基于原始结构（`step1_obj`）构造 Step 3 结构化样本预览，并收集各数组截留清单。
    作用：保证预览中的层级、键名与数组类型（保持原生 `list[dict]`，绝不改写成 `_compact_table` 字典）
          与落盘 `.json` 文件 100% 一致，防止模型在 `bash` 里用 `json.load` 读取磁盘文件时写错解析代码。
    """
    notes: list[_ListTruncationNote] = []

    def walk(value: Any, *, depth: int, path: str) -> Any:
        if isinstance(value, dict):
            if value.get("_externalized") is not None:
                return dict(value)

            keys = list(value.keys())
            if max_dict_keys is not None and len(keys) > max_dict_keys:
                # 优先保住常见信封与统计键，再按原始顺序填满配额。
                priority = [k for k in keys if k.lower() in _ENVELOPE_PRESERVE_KEYS]
                rest = [k for k in keys if k not in priority]
                chosen = (priority + rest)[:max_dict_keys]
                out = {k: walk(value[k], depth=depth + 1, path=f"{path}.{k}") for k in chosen}
                out["_omitted_keys"] = len(keys) - len(chosen)
                return out
            return {k: walk(v, depth=depth + 1, path=f"{path}.{k}") for k, v in value.items()}

        if isinstance(value, list):
            if len(value) > sample_k and not _is_short_primitive_list(value, max_len=max(sample_k, 8)):
                kept = [walk(x, depth=depth + 1, path=f"{path}[{i}]") for i, x in enumerate(value[:sample_k])]
                notes.append(
                    _ListTruncationNote(
                        json_path=path,
                        total_items=len(value),
                        shown_items=len(kept),
                    )
                )
                return kept
            return [walk(x, depth=depth + 1, path=f"{path}[{i}]") for i, x in enumerate(value)]

        if isinstance(value, str) and max_str_len is not None and len(value) > max_str_len:
            return value[:max_str_len] + f"...（共 {len(value)} 字符）"

        return value

    return walk(node, depth=0, path="$"), notes


def _format_step3_header(
    *,
    orig_chars: int,
    orig_lines: int,
    json_path: str | None,
    notes: list[_ListTruncationNote],
    unpacked_secondary: bool,
) -> str:
    """组装 Step 3 摘要头部说明：给出磁盘路径、截留数组清单与 100% 原始结构一致提示。"""
    lines: list[str] = []
    if json_path is not None:
        lines.append(f"[工具输出过长已外置] 原始 JSON 共 {orig_chars} 字符（{orig_lines} 行）。")
        lines.append(f"完整纯净原始 JSON 已保存至：{json_path}（与下方摘要字段名、层级和数组类型完全一致）")
    else:
        lines.append(
            f"[工具输出超限已结构化折叠] 原始 JSON 共 {orig_chars} 字符（未启用沙箱或写盘不可用，已退回内存结构化样本摘要）。"
        )

    if notes:
        lines.append("以下数组在摘要中仅截留头部样本：")
        for note in notes[:8]:
            omitted = max(0, note.total_items - note.shown_items)
            lines.append(f"- {note.json_path}：共 {note.total_items} 项，下方展示前 {note.shown_items} 项（省略 {omitted} 项）")
        if len(notes) > 8:
            lines.append(f"- （其余 {len(notes) - 8} 处嵌套数组亦已截留样本）")

    if unpacked_secondary and json_path is not None:
        lines.append("注意：部分字符串字段内嵌的 JSON 在下方已展开展示，读取磁盘原始文件时请对原字符串字段再做 json.loads。")

    if json_path is not None:
        lines.append("如需筛选、统计或读取全部记录，请用 bash 执行：")
        lines.append(
            f'python3 -c "import json; d=json.load(open(\'{json_path}\')); print(type(d), len(d) if isinstance(d, (dict, list)) else \'\')"'
        )
    lines.append("以下为保留完整信封与原始数组结构的头部样本结构化摘要：")
    return "\n".join(lines) + "\n"


def _step3_json_fallback(
    *,
    raw_payload: str,
    original_obj: Any,
    step1_obj: Any,
    step1_files: list[ExternalFileSpec],
    safe_action_id: str,
    tool_output_char_limit: int,
    allow_external_files: bool,
    stages_so_far: list[str],
    unpacked_secondary: bool,
) -> ToolOutputPlan:
    """
    功能：流水线 Step 3 —— 超限大 JSON 整包纯净落盘与自适应 K 条原始结构样本预览。
    作用：当 Step 1 + Step 2 仍无法在预算内一步直达时，将原始合法 JSON 写入 `/work/.tool_outputs/{id}.json`，
          并基于 `step1_obj`（不改写数组类型）生成与磁盘结构完全一致的前 K 条样本摘要，
          杜绝因 `_compact_table` 与磁盘 `list[dict]` 结构割裂导致模型 `json.load` 解析出错。
    """
    orig_chars = len(raw_payload)
    orig_lines = _count_lines(raw_payload)
    files = list(step1_files)
    stages = list(stages_so_far)

    json_path: str | None = None
    if allow_external_files:
        json_path = f"/work/.tool_outputs/{safe_action_id}.json"
        if orig_chars <= _PREFER_PRETTY_DISK_JSON_MAX_CHARS:
            disk_json = _pretty_json_dumps(original_obj)
        else:
            disk_json = raw_payload
        files.append(
            ExternalFileSpec(
                path=json_path,
                content=disk_json,
                fmt="json",
                chars=len(disk_json),
                lines=_count_lines(disk_json),
            )
        )
        stages.append("json_fallback_externalize")
    else:
        stages.append("json_memory_fallback")

    # 收紧 Step 3 外置/折叠预览上限至 min(tool_output_char_limit, 4_500)：
    # 原因：既然完整原始 JSON 已落盘（或无法直达），预览只需保留信封与头部样本作为导航目录；
    # 若继续顶着 9,600~12,000 上限塞满样本，多轮检索很快会把 120k 总窗口打穿并提前触发阶段一历史裁剪。
    preview_limit = min(tool_output_char_limit, DEFAULT_FALLBACK_PREVIEW_MAX_CHARS)

    max_list_len = _find_max_sampleable_len(step1_obj)
    candidate_ks = [k for k in (10, 8, 6, 5, 4, 3, 2, 1) if max_list_len == 0 or k <= max_list_len]
    if not candidate_ks:
        candidate_ks = [1]

    body_text: str | None = None
    # 第一轮：优先使用 indent=2 展示前 K 条完整原始样本，严格控制在 preview_limit 以内。
    for k in candidate_ks:
        candidate_obj, notes = _build_step3_preview_obj(step1_obj, sample_k=k)
        header = _format_step3_header(
            orig_chars=orig_chars,
            orig_lines=orig_lines,
            json_path=json_path,
            notes=notes,
            unpacked_secondary=unpacked_secondary,
        )
        pretty = _pretty_json_dumps(candidate_obj)
        if len(header) + len(pretty) <= preview_limit:
            body_text = header + pretty
            break

    # 第二轮：若 indent=2 在较小 K 下仍超限，改用紧凑 JSON 序列化以尽量保住完整字段与至少 3 条样本。
    if body_text is None:
        for k in (5, 3, 2, 1):
            if max_list_len > 0 and k > max_list_len and k > 1:
                continue
            candidate_obj, notes = _build_step3_preview_obj(step1_obj, sample_k=k)
            header = _format_step3_header(
                orig_chars=orig_chars,
                orig_lines=orig_lines,
                json_path=json_path,
                notes=notes,
                unpacked_secondary=unpacked_secondary,
            )
            compact = _compact_json_dumps(candidate_obj)
            if len(header) + len(compact) <= preview_limit:
                body_text = header + compact
                break

    # 第三轮：极端宽对象/长单条兜底，逐级收敛键数量与字符串样本长度，绝不产出半截坏掉的 JSON 语法。
    if body_text is None:
        for str_lim, key_lim in ((300, 24), (160, 16), (80, 10), (40, 6)):
            candidate_obj, notes = _build_step3_preview_obj(
                step1_obj,
                sample_k=1,
                max_dict_keys=key_lim,
                max_str_len=str_lim,
            )
            header = _format_step3_header(
                orig_chars=orig_chars,
                orig_lines=orig_lines,
                json_path=json_path,
                notes=notes,
                unpacked_secondary=unpacked_secondary,
            )
            compact = _compact_json_dumps(candidate_obj)
            if len(header) + len(compact) <= preview_limit:
                body_text = header + compact
                break

    if body_text is None:
        # 最终极窄窗口防线（保证永不超出 preview_limit，同时保留信封与路径指引）。
        minimal_obj, notes = _build_step3_preview_obj(step1_obj, sample_k=1, max_dict_keys=4, max_str_len=32)
        header = _format_step3_header(
            orig_chars=orig_chars,
            orig_lines=orig_lines,
            json_path=json_path,
            notes=notes,
            unpacked_secondary=unpacked_secondary,
        )
        json_budget = max(64, preview_limit - len(header))
        body_text = header + _compact_json_dumps(minimal_obj)[:json_budget]

    return ToolOutputPlan(
        body_text=body_text,
        detected_format="json",
        was_budgeted=True,
        stages_applied=tuple(stages),
        external_files=tuple(files),
        original_chars=orig_chars,
        planned_body_chars=len(body_text),
    )


def _plan_markdown_document(
    raw_payload: str,
    *,
    safe_action_id: str,
    tool_output_char_limit: int,
    allow_external_files: bool,
) -> ToolOutputPlan:
    """非 JSON 纯 Markdown 文档治理：落盘 `.md` 并生成带行号范围的标题目录 + 开头导语。"""
    orig_chars = len(raw_payload)
    orig_lines = _count_lines(raw_payload)
    headings = _extract_markdown_headings(raw_payload, max_headings=_MAX_HEADINGS_IN_FULL_MD)

    toc_lines: list[str] = []
    for idx, h in enumerate(headings):
        start_line = h["line"]
        end_line = (headings[idx + 1]["line"] - 1) if idx + 1 < len(headings) else orig_lines
        end_line = max(start_line, end_line)
        indent = "  " * (h["level"] - 1)
        toc_lines.append(f"{indent}- H{h['level']} [第{start_line}-{end_line}行] {h['title']}")
    toc_block = "\n".join(toc_lines) if toc_lines else "- （未检测到 Markdown 标题，建议从第 1 行起分段读取）"

    if allow_external_files:
        md_path = f"/work/.tool_outputs/{safe_action_id}.md"
        header = (
            f"[Markdown 输出过长已外置] 共 {orig_chars} 字符（{orig_lines} 行）。\n"
            f"完整纯净文档已保存至：{md_path}\n"
            f"请按下方标题目录行号使用 read(path='{md_path}', start_line=起行, end_line=止行) 精准分段读取：\n"
            f"--- 标题目录 (TOC) ---\n{toc_block}\n"
        )
        lead_budget = max(120, min(1200, tool_output_char_limit - len(header) - 48))
        lead = raw_payload[:lead_budget].rstrip()
        raw_body = f"{header}--- 开头导语 ---\n{lead}"
        body_text = raw_body[:tool_output_char_limit] if len(raw_body) > tool_output_char_limit else raw_body
        return ToolOutputPlan(
            body_text=body_text[:tool_output_char_limit] if len(body_text) > tool_output_char_limit else body_text,
            detected_format="markdown",
            was_budgeted=True,
            stages_applied=("markdown_externalize",),
            external_files=(
                ExternalFileSpec(
                    path=md_path,
                    content=raw_payload,
                    fmt="markdown",
                    chars=orig_chars,
                    lines=orig_lines,
                ),
            ),
            original_chars=orig_chars,
            planned_body_chars=len(body_text),
        )

    header = (
        f"[Markdown 输出已折叠（未启用沙箱）] 共 {orig_chars} 字符（{orig_lines} 行）。\n"
        f"--- 标题目录 (TOC) ---\n{toc_block}\n"
    )
    lead_budget = max(120, min(1200, tool_output_char_limit - len(header) - 40))
    raw_body = f"{header}--- 开头导语 ---\n{raw_payload[:lead_budget].rstrip()}"
    body_text = raw_body[:tool_output_char_limit] if len(raw_body) > tool_output_char_limit else raw_body
    return ToolOutputPlan(
        body_text=body_text[:tool_output_char_limit] if len(body_text) > tool_output_char_limit else body_text,
        detected_format="markdown",
        was_budgeted=True,
        stages_applied=("markdown_memory_truncate",),
        external_files=(),
        original_chars=orig_chars,
        planned_body_chars=len(body_text),
    )


def _plan_plain_text(
    raw_payload: str,
    *,
    safe_action_id: str,
    tool_output_char_limit: int,
    allow_external_files: bool,
) -> ToolOutputPlan:
    """普通纯文本 / Bash 输出 / 报错日志治理：复用首尾截断规则并在有沙箱时落盘纯净 `.txt`。"""
    orig_chars = len(raw_payload)
    orig_lines = _count_lines(raw_payload)
    txt_path = f"/work/.tool_outputs/{safe_action_id}.txt" if allow_external_files else None

    # 默认保留头 2,000 + 尾 1,000；若配置的单次预算更窄，则按预算等比收紧头尾，避免摘要反超上限。
    head_chars = 2000
    tail_chars = 1000
    if tool_output_char_limit < 3600:
        usable = max(120, tool_output_char_limit - 320)
        head_chars = int(usable * 0.65)
        tail_chars = usable - head_chars

    formatted = format_tool_output_with_external_ref(
        raw_payload,
        char_limit=tool_output_char_limit,
        external_path=txt_path,
        head_chars=head_chars,
        tail_chars=tail_chars,
    )
    if txt_path is not None:
        ext_files = (
            ExternalFileSpec(
                path=txt_path,
                content=raw_payload,
                fmt="text",
                chars=orig_chars,
                lines=orig_lines,
            ),
        )
        stages = ("text_externalize",)
    else:
        ext_files = ()
        stages = ("text_truncate",)

    return ToolOutputPlan(
        body_text=formatted.text,
        detected_format="text",
        was_budgeted=True,
        stages_applied=stages,
        external_files=ext_files,
        original_chars=orig_chars,
        planned_body_chars=len(formatted.text),
    )


def plan_tool_output(
    raw_payload: str,
    *,
    action_id: str,
    tool_output_char_limit: int,
    leaf_externalize_chars: int = DEFAULT_LEAF_EXTERNALIZE_CHARS,
    content_type: str | None = None,
    allow_external_files: bool = True,
) -> ToolOutputPlan:
    """
    功能：对单次工具返回的纯净载荷执行格式感知、三步结构化长度治理规划。
    作用：
        1. 未超上限直接放行，零修改零落盘；
        2. JSON 依次走 Step 1（纵向大字段剥离）→ Step 2（横向数组无损列式瘦身）→ Step 3（纯净 `.json` 落盘与结构化样本预览）；
        3. 非 JSON 按 Markdown（TOC 目录 + `.md`）与纯文本/日志（头尾保留 + `.txt`）分别处理。
    参数：
        raw_payload: 工具返回的纯净原文（不含 `0:` 状态前缀与不可信数据安全围栏）。
        action_id: 本次工具动作唯一标识，用于生成 `.tool_outputs/` 下无冲突文件名。
        tool_output_char_limit: 单次工具输出总预算上限。
        leaf_externalize_chars: JSON 单字段字符串叶子触发独立剥离的阈值（默认 2,000）。
        content_type: 可选的 HTTP Content-Type 辅助提示。
        allow_external_files: 是否允许规划沙箱外置文件；无沙箱或写盘失败时传 False 走纯内存降级。
    返回：
        ToolOutputPlan：不可变治理计划，供适配层执行 I/O、包裹安全壳与发射观测事件。
    """
    orig_chars = len(raw_payload)
    is_json, parsed_obj = _try_parse_json_container(raw_payload)

    if orig_chars <= tool_output_char_limit:
        fmt = "json" if is_json else ("markdown" if _detect_markdown(raw_payload, content_type=content_type) else "text")
        return ToolOutputPlan(
            body_text=raw_payload,
            detected_format=fmt,
            was_budgeted=False,
            stages_applied=(),
            external_files=(),
            original_chars=orig_chars,
            planned_body_chars=orig_chars,
        )

    safe_action_id = _sanitize_action_id(action_id)

    if is_json:
        stages: list[str] = []
        # Step 1：纵向大字段剥离与二次序列化 JSON 展开
        step1_obj, step1_files, leaf_budgeted, unpacked_secondary = _step1_externalize_leaves(
            parsed_obj,
            safe_action_id=safe_action_id,
            leaf_externalize_chars=leaf_externalize_chars,
            allow_external_files=allow_external_files,
        )
        if unpacked_secondary:
            stages.append("secondary_json_unpack")
        if leaf_budgeted:
            stages.append("leaf_externalize")

        step1_text = _compact_json_dumps(step1_obj)
        if len(step1_text) <= tool_output_char_limit:
            return ToolOutputPlan(
                body_text=step1_text,
                detected_format="json",
                was_budgeted=True,
                stages_applied=tuple(stages) if stages else ("json_reformat",),
                external_files=tuple(step1_files),
                original_chars=orig_chars,
                planned_body_chars=len(step1_text),
            )

        # Step 2：横向对象数组无损瘦身（仅当瘦身后可直接落在预算内免外置时采纳，避免污染 Step 3 磁盘结构认知）
        step2_obj, compacted_any = _step2_compact_tables(step1_obj)
        if compacted_any:
            step2_text = _compact_json_dumps(step2_obj)
            if len(step2_text) <= tool_output_char_limit:
                stages.append("table_compact")
                return ToolOutputPlan(
                    body_text=step2_text,
                    detected_format="json",
                    was_budgeted=True,
                    stages_applied=tuple(stages),
                    external_files=tuple(step1_files),
                    original_chars=orig_chars,
                    planned_body_chars=len(step2_text),
                )

        # Step 3：仍超限时规划整包纯净 .json 落盘，并基于 step1_obj 生成与磁盘 100% 同构的原生 list[dict] 样本预览
        return _step3_json_fallback(
            raw_payload=raw_payload,
            original_obj=parsed_obj,
            step1_obj=step1_obj,
            step1_files=step1_files,
            safe_action_id=safe_action_id,
            tool_output_char_limit=tool_output_char_limit,
            allow_external_files=allow_external_files,
            stages_so_far=stages,
            unpacked_secondary=unpacked_secondary,
        )

    if _detect_markdown(raw_payload, content_type=content_type):
        return _plan_markdown_document(
            raw_payload,
            safe_action_id=safe_action_id,
            tool_output_char_limit=tool_output_char_limit,
            allow_external_files=allow_external_files,
        )

    return _plan_plain_text(
        raw_payload,
        safe_action_id=safe_action_id,
        tool_output_char_limit=tool_output_char_limit,
        allow_external_files=allow_external_files,
    )
