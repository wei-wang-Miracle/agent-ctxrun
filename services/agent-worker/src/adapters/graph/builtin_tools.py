"""
模块定位：adapters.graph 层 —— 沙箱内置通用工具箱（参考 DeerFlow 沙箱工具规范）。
核心职责：
    1. 定义 Worker 默认内置的 7 个通用工具契约（`bash`、`ls`、`glob`、`grep`、`read`、`write`、`str_replace`）；
    2. 按工具 JSON Schema 执行整批派发前的严格参数与类型校验（拒绝不完整、未知字段或越界类型）；
    3. 将高级文件探索/检索/局部修改操作统一编译为受控沙箱内执行命令，严格经过 `authorize` 门禁。
设计边界：不在宿主机直接读写任务路径；不靠路径字符串白名单充当隔离（`/inputs` 与 `/skills` 只读由沙箱硬边界保证）。
协作关系：被 `adapters/graph/file_graph.py` 调用，把模型提议的工具调用安全派发到 `SandboxSession`。
"""

from __future__ import annotations

import inspect
import json
from typing import Any

from application.ports.model import ToolCallProposal, ToolDefinition


def _build_tool(
    name: str,
    description: str,
    properties: dict[str, dict[str, Any]],
    required: list[str],
) -> ToolDefinition:
    """构造同时支持必填与可选参数（禁止未知扩展键）的 OpenAI/LangChain 工具定义。"""
    return ToolDefinition(
        name=name,
        description=description,
        parameters_schema={
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    )


BUILTIN_TOOLS: tuple[ToolDefinition, ...] = (
    _build_tool(
        "bash",
        "在隔离沙箱（/work 可读写，/inputs 与 /skills 只读，无网络）中执行 shell 命令。",
        {
            "command": {"type": "string", "description": "要执行的 bash 命令字符串"},
            "description": {"type": "string", "description": "可选：本次命令的目的简述"},
        },
        ["command"],
    ),
    _build_tool(
        "ls",
        "以树形列出指定目录下的文件与子目录（默认最多 2 层），适合快速了解 /inputs、/skills、/work 或 .tool_outputs。",
        {
            "path": {"type": "string", "description": "要列出的沙箱绝对目录路径"},
            "max_depth": {"type": "integer", "description": "可选：最大展开层级，默认为 2（1..4）"},
            "description": {"type": "string", "description": "可选：操作说明"},
        },
        ["path"],
    ),
    _build_tool(
        "glob",
        "按文件名通配模式（如 **/*.csv、*.md）在指定根目录下递归查找匹配路径。",
        {
            "pattern": {"type": "string", "description": "通配匹配模式，例如 **/*.py 或 *.csv"},
            "path": {"type": "string", "description": "检索起始绝对目录路径"},
            "include_dirs": {"type": "boolean", "description": "可选：是否包含目录本身，默认 false"},
            "max_results": {"type": "integer", "description": "可选：最大返回条数，默认 200"},
            "description": {"type": "string", "description": "可选：操作说明"},
        },
        ["pattern", "path"],
    ),
    _build_tool(
        "grep",
        "在目录或单文件中按正则表达式（或字面量）搜索文本行，返回 `路径:行号:内容`。",
        {
            "pattern": {"type": "string", "description": "要检索的正则表达式或文本片段"},
            "path": {"type": "string", "description": "文件或目录的沙箱绝对路径"},
            "glob": {"type": "string", "description": "可选：仅检索匹配该通配符的文件名（如 *.py）"},
            "literal": {"type": "boolean", "description": "可选：为 true 时按纯字面量匹配，不做正则解析"},
            "max_matches": {"type": "integer", "description": "可选：最大返回匹配行数，默认 100"},
            "description": {"type": "string", "description": "可选：操作说明"},
        },
        ["pattern", "path"],
    ),
    _build_tool(
        "read",
        "读取文本文件内容；传入 start_line / end_line 可按 1-indexed 行范围分段读取并附带行号，适合大文件或外置输出回查。",
        {
            "path": {"type": "string", "description": "要读取文件的沙箱绝对路径"},
            "start_line": {"type": "integer", "description": "可选：起始行号（从 1 开始，含）"},
            "end_line": {"type": "integer", "description": "可选：结束行号（从 1 开始，含）"},
            "description": {"type": "string", "description": "可选：操作说明"},
        },
        ["path"],
    ),
    _build_tool(
        "write",
        "向沙箱文件写入内容（仅 /work 可写）；支持 overwrite（默认）与 append 追加写入以分段构建大文件。",
        {
            "path": {"type": "string", "description": "目标文件的沙箱绝对路径（如 /work/out.md）"},
            "content": {"type": "string", "description": "要写入的文本内容"},
            "append": {"type": "boolean", "description": "可选：为 true 时在文件末尾追加而非覆盖，默认 false"},
            "description": {"type": "string", "description": "可选：操作说明"},
        },
        ["path", "content"],
    ),
    _build_tool(
        "str_replace",
        "在已有文件中执行精确文本替换；默认要求 old_str 在文件中唯一出现（replace_all=true 可全部替换），保留原换行格式。",
        {
            "path": {"type": "string", "description": "目标文件沙箱绝对路径"},
            "old_str": {"type": "string", "description": "待替换的原始精确文本片段"},
            "new_str": {"type": "string", "description": "替换后的新文本片段"},
            "replace_all": {"type": "boolean", "description": "可选：是否替换全部匹配项，默认 false"},
            "description": {"type": "string", "description": "可选：操作说明"},
        },
        ["path", "old_str", "new_str"],
    ),
    _build_tool(
        "publish_artifacts",
        "声明本次要正式交付给用户的 /work/ 文件清单：primary 为直接回答诉求的主交付产物（如分析报告、最终结果表），"
        "supporting 为供按需核对的辅助材料（如清洗后底表、提取图片）；"
        "仅当你生成了需要交付的 /work/ 文件，或在 /work/ 中写入了不希望交付的临时文件需传 [] 清空时才调用；"
        "未在 /work/ 创建任何文件时无需调用，直接输出最终答复。调用本工具同轮勿输出最终结论，请在登记成功后的下一轮输出。",
        {
            "artifacts": {
                "type": "array",
                "description": "拟交付的文件列表；仅在 /work/ 创建了临时文件但不交付任何文件时传 []",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "沙箱 /work/ 下的文件绝对路径"},
                        "role": {"type": "string", "enum": ["primary", "supporting"], "description": "展示角色：primary（主交付）或 supporting（辅助材料）"},
                        "description": {"type": "string", "description": "可选：面向用户的简短中文说明"},
                    },
                    "required": ["path", "role"],
                    "additionalProperties": False,
                },
            },
        },
        ["artifacts"],
    ),
)


def _validate_value_by_schema(key: str, value: Any, schema: dict[str, Any]) -> None:
    """按 JSON Schema 递归校验单个字段类型、枚举与对象/数组元素结构。"""
    expected_type = schema.get("type", "string")
    if expected_type == "string":
        if not isinstance(value, str):
            raise ValueError(f"工具参数 {key} 必须为字符串")
        enum_vals = schema.get("enum")
        if enum_vals is not None and value not in enum_vals:
            raise ValueError(f"工具参数 {key} 取值不合法")
    elif expected_type == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"工具参数 {key} 必须为整数")
    elif expected_type == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"工具参数 {key} 必须为布尔值")
    elif expected_type == "array":
        if not isinstance(value, list):
            raise ValueError(f"工具参数 {key} 必须为数组")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(value):
                _validate_value_by_schema(f"{key}[{idx}]", item, item_schema)
    elif expected_type == "object":
        if not isinstance(value, dict):
            raise ValueError(f"工具参数 {key} 必须为对象")
        props = schema.get("properties", {})
        req = set(schema.get("required", ()))
        keys = set(value)
        if not req.issubset(keys):
            raise ValueError(f"工具参数 {key} 缺少必填字段")
        if schema.get("additionalProperties") is False and not keys.issubset(set(props)):
            raise ValueError(f"工具参数 {key} 包含未授权的额外字段")
        for sub_key, sub_val in value.items():
            if sub_key in props:
                _validate_value_by_schema(f"{key}.{sub_key}", sub_val, props[sub_key])


def validate_tool_batch(
    calls: tuple[ToolCallProposal, ...],
    allowed_tools: tuple[ToolDefinition, ...],
) -> None:
    """
    功能：整批校验模型提议的工具调用参数，任一条缺失必填字段、携带未知字段、类型错误或未闭合即拒收整批。
    作用：落实施工红线“半截工具参数零派发”，同时兼容各内置工具的可选参数。
    """
    schemas = {definition.name: definition.parameters_schema for definition in allowed_tools}
    if not calls or len(calls) > 16:
        raise ValueError("工具调用数量不合法")
    if len({call.call_id for call in calls}) != len(calls):
        raise ValueError("工具调用标识重复")

    for call in calls:
        if not call.call_id or not call.is_complete or call.tool_name not in schemas:
            raise ValueError("工具参数不完整或未获授权")
        schema = schemas[call.tool_name]
        properties: dict[str, dict[str, Any]] = schema.get("properties", {})
        required = set(schema.get("required", ()))
        arg_keys = set(call.arguments)

        if not required.issubset(arg_keys):
            raise ValueError("工具缺少必填参数")
        if not arg_keys.issubset(set(properties)):
            raise ValueError("工具包含未授权的额外参数")

        for key, value in call.arguments.items():
            _validate_value_by_schema(key, value, properties[key])


_LS_SCRIPT = r"""
import json, os, sys
from pathlib import Path

cfg = json.loads(sys.stdin.read())
root = Path(cfg["path"])
max_depth = max(1, min(4, int(cfg.get("max_depth", 2))))
max_items = 200
if not root.exists():
    print(f"Error: 路径不存在: {root}")
    sys.exit(1)
if not root.is_dir():
    print(f"Error: 目标不是目录: {root}")
    sys.exit(1)

lines = []
truncated = False

def walk(current: Path, depth: int, prefix: str) -> None:
    global truncated
    if depth > max_depth or len(lines) >= max_items:
        return
    try:
        entries = sorted(current.iterdir(), key=lambda p: (not p.is_dir(), p.name))
    except PermissionError:
        lines.append(f"{prefix}[权限不足]")
        return
    for entry in entries:
        if len(lines) >= max_items:
            truncated = True
            return
        if entry.is_dir():
            lines.append(f"{prefix}{entry.name}/")
            if depth < max_depth:
                walk(entry, depth + 1, prefix + "  ")
        else:
            lines.append(f"{prefix}{entry.name} ({entry.stat().st_size} B)")

walk(root, 1, "")
if not lines:
    print("(空目录)")
else:
    print("\n".join(lines))
    if truncated:
        print(f"... (已截断，仅显示前 {max_items} 项)")
"""

_GLOB_SCRIPT = r"""
import fnmatch, json, os, sys
from pathlib import Path

cfg = json.loads(sys.stdin.read())
root = Path(cfg["path"])
pattern = cfg["pattern"]
include_dirs = bool(cfg.get("include_dirs", False))
max_results = max(1, min(500, int(cfg.get("max_results", 200))))

if not root.exists():
    print(f"Error: 目录不存在: {root}")
    sys.exit(1)
if not root.is_dir():
    print(f"Error: 路径不是目录: {root}")
    sys.exit(1)

matches = []
truncated = False
for dirpath, dirnames, filenames in os.walk(root):
    dirnames.sort()
    filenames.sort()
    rel_dir = Path(dirpath).relative_to(root)
    candidates = ([("", d, True) for d in dirnames] if include_dirs else []) + [("", f, False) for f in filenames]
    for _, name, is_dir in candidates:
        rel_path = (rel_dir / name).as_posix() if str(rel_dir) != "." else name
        if fnmatch.fnmatch(rel_path, pattern) or ("/" not in pattern and fnmatch.fnmatch(name, pattern)):
            matches.append(str(root / rel_path) + ("/" if is_dir else ""))
            if len(matches) >= max_results:
                truncated = True
                break
    if truncated:
        break

if not matches:
    print(f"未找到匹配 `{pattern}` 的条目（目录：{root}）")
else:
    print("\n".join(matches))
    if truncated:
        print(f"... (结果已达上限 {max_results} 条)")
"""

_GREP_SCRIPT = r"""
import fnmatch, json, os, re, sys
from pathlib import Path

cfg = json.loads(sys.stdin.read())
target = Path(cfg["path"])
raw_pattern = cfg["pattern"]
file_glob = cfg.get("glob")
literal = bool(cfg.get("literal", False))
max_matches = max(1, min(500, int(cfg.get("max_matches", 100))))

if not target.exists():
    print(f"Error: 路径不存在: {target}")
    sys.exit(1)

try:
    regex = re.compile(re.escape(raw_pattern) if literal else raw_pattern)
except re.error as err:
    print(f"Error: 正则表达式语法无效: {err}")
    sys.exit(1)

files = []
if target.is_file():
    files = [target]
else:
    for dirpath, dirnames, filenames in os.walk(target):
        dirnames.sort()
        for fname in sorted(filenames):
            if file_glob and not fnmatch.fnmatch(fname, file_glob):
                continue
            files.append(Path(dirpath) / fname)

hits = []
truncated = False
for fpath in files:
    try:
        with fpath.open("r", encoding="utf-8", errors="strict") as handle:
            for lineno, line in enumerate(handle, start=1):
                if regex.search(line):
                    hits.append(f"{fpath}:{lineno}:{line.rstrip()}")
                    if len(hits) >= max_matches:
                        truncated = True
                        break
    except (UnicodeDecodeError, OSError):
        continue
    if truncated:
        break

if not hits:
    print(f"未找到匹配 `{raw_pattern}` 的内容")
else:
    print("\n".join(hits))
    if truncated:
        print(f"... (匹配已达上限 {max_matches} 行)")
"""

_READ_RANGE_SCRIPT = r"""
import json, sys
from pathlib import Path

cfg = json.loads(sys.stdin.read())
path = Path(cfg["path"])
start_line = cfg.get("start_line")
end_line = cfg.get("end_line")

if start_line is not None and start_line < 1:
    print("Error: start_line 必须 >= 1")
    sys.exit(1)
if end_line is not None and end_line < 1:
    print("Error: end_line 必须 >= 1")
    sys.exit(1)
s = 1 if start_line is None else int(start_line)
if end_line is not None and s > int(end_line):
    print("Error: start_line 不能大于 end_line")
    sys.exit(1)

if not path.exists():
    print(f"Error: 文件不存在: {path}")
    sys.exit(1)
if path.is_dir():
    print(f"Error: 目标是目录而非文件: {path}")
    sys.exit(1)

try:
    text = path.read_text(encoding="utf-8")
except UnicodeDecodeError:
    print(f"Error: {path} 为二进制或非 UTF-8 文本文件")
    sys.exit(1)

if not text:
    print("(文件为空)")
    sys.exit(0)

lines = text.splitlines()
total = len(lines)
if s > total:
    print(f"Error: start_line={s} 超出文件总行数（共 {total} 行）")
    sys.exit(1)
e = total if end_line is None else min(total, int(end_line))
rows = [f"{idx} | {lines[idx - 1]}" for idx in range(s, e + 1)]
print(f"文件 {path} 第 {s}-{e} 行（共 {total} 行）：")
print("\n".join(rows))
"""

_STR_REPLACE_SCRIPT = r"""
import json, sys
from pathlib import Path

cfg = json.loads(sys.stdin.read())
path = Path(cfg["path"])
old_str = cfg["old_str"]
new_str = cfg["new_str"]
replace_all = bool(cfg.get("replace_all", False))

if not old_str:
    print("Error: old_str 不能为空字符串")
    sys.exit(1)
if not path.exists():
    print(f"Error: 文件不存在: {path}")
    sys.exit(1)
if path.is_dir():
    print(f"Error: 目标是目录而非文件: {path}")
    sys.exit(1)

try:
    content = path.read_text(encoding="utf-8")
except UnicodeDecodeError:
    print(f"Error: {path} 不是 UTF-8 文本文件，拒绝修改")
    sys.exit(1)
except OSError as err:
    print(f"Error: 读取失败: {err}")
    sys.exit(1)

# 若文件为 CRLF 而 old_str 用 LF，统一对齐行尾再检测，写回时保留原行尾风格。
has_crlf = "\r\n" in content and "\r\n" not in old_str
work_content = content.replace("\r\n", "\n") if has_crlf else content
occurrences = work_content.count(old_str)
if occurrences == 0:
    print(f"Error: 在 {path} 中未找到完全匹配的 old_str")
    sys.exit(1)
if not replace_all and occurrences > 1:
    print(f"Error: old_str 在 {path} 中共出现 {occurrences} 次不唯一；请补充更多上下文或设置 replace_all=true")
    sys.exit(1)

updated = work_content.replace(old_str, new_str) if replace_all else work_content.replace(old_str, new_str, 1)
if has_crlf:
    updated = updated.replace("\n", "\r\n")

try:
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(updated)
except OSError as err:
    print(f"Error: 写入失败（目标可能只读）: {err}")
    sys.exit(1)

count = occurrences if replace_all else 1
print(f"OK: 已在 {path} 完成 {count} 处替换")
"""


async def _run_sandbox_tool(
    sandbox: Any,
    *args: str,
    authorize: Any,
    data: bytes | None = None,
) -> tuple[int, bytes] | None:
    """派发沙箱工具时按签名兼容传入 `truncate_on_limit=True`，避免超限管道直接抛错炸断执行。"""
    kwargs: dict[str, Any] = {"authorize": authorize}
    if data is not None:
        kwargs["data"] = data
    try:
        params = inspect.signature(sandbox.run).parameters
        if "truncate_on_limit" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            kwargs["truncate_on_limit"] = True
    except (TypeError, ValueError):
        pass
    return await sandbox.run(*args, **kwargs)


async def run_builtin_sandbox_tool(
    sandbox: Any,
    call: ToolCallProposal,
    *,
    authorize: Any,
) -> tuple[int, bytes] | None:
    """
    功能：将已通过校验的内置工具调用派发到隔离沙箱执行。
    作用：统一对 `bash`/`read`/`write` 保持现有直接执行路径兼容，并将 `ls`/`glob`/`grep`/分段 `read`/`str_replace`
          在受控容器内经 `authorize` 门禁执行，绝不在宿主机直接绕过沙箱读写。
    """
    args = dict(call.arguments)
    name = call.tool_name

    if name == "bash":
        return await _run_sandbox_tool(sandbox, "/bin/bash", "-c", args["command"], authorize=authorize)

    if name == "read":
        if "start_line" not in args and "end_line" not in args:
            return await _run_sandbox_tool(sandbox, "/bin/cat", "--", args["path"], authorize=authorize)
        return await _run_sandbox_tool(
            sandbox,
            "python3",
            "-c",
            _READ_RANGE_SCRIPT,
            data=json.dumps(args, ensure_ascii=False).encode("utf-8"),
            authorize=authorize,
        )

    if name == "write":
        redirect = ">>" if args.get("append", False) else ">"
        return await _run_sandbox_tool(
            sandbox,
            "/bin/bash",
            "-c",
            f'mkdir -p "$(dirname "$1")" && cat {redirect} "$1"',
            "write",
            args["path"],
            data=args["content"].encode("utf-8"),
            authorize=authorize,
        )

    script_map = {
        "ls": _LS_SCRIPT,
        "glob": _GLOB_SCRIPT,
        "grep": _GREP_SCRIPT,
        "str_replace": _STR_REPLACE_SCRIPT,
    }
    script = script_map.get(name)
    if script is None:
        raise ValueError(f"未知内置工具：{name}")
    return await _run_sandbox_tool(
        sandbox,
        "python3",
        "-c",
        script,
        data=json.dumps(args, ensure_ascii=False).encode("utf-8"),
        authorize=authorize,
    )
