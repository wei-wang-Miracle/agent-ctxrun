"""
模块定位：Skill Hub application 层 —— 技能包 ZIP 安全校验、元数据提取与包内文件树预览。
核心职责：移植并精简上游 `openJiuwen-ai/skillhub` 的双层 ZIP 安全校验逻辑，完成防路径穿越、防 Zip Bomb、
          SKILL.md YAML frontmatter 容错解析、README/图标提取以及版本文件树按需安全读取。
设计边界：纯内存流解析，不直接访问数据库、MinIO SDK 或操作系统磁盘路径。
协作关系：被 `application/skill_service.py` 在 `POST /skills` 发布验包与 `GET /versions/{v}/files` 预览时调用。
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import posixpath
import re
import stat
from typing import Any
from zipfile import BadZipFile, LargeZipFile, ZipFile
from zlib import error as ZlibError

import yaml

from capability_hub.core.categories import category_label, normalize_category_id
from capability_hub.core.domain import SkillDomainError
from capability_hub.core.rules import normalize_tags, validate_skill_slug

# 包大小、条目数与解压总字节预算，防止 Zip Bomb 耗尽内存
MAX_PACKAGE_BYTES = 16 * 1024 * 1024
MAX_ZIP_ENTRIES = 512
MAX_DECOMPRESSED_BYTES = 4 * MAX_PACKAGE_BYTES
MAX_COMPRESSION_RATIO = 100
MAX_SKILL_MD_BYTES = 64 * 1024
MAX_ICON_BYTES = 512 * 1024
MAX_PREVIEW_FILE_BYTES = 256 * 1024

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_WIN_DRIVE_PATTERN = re.compile(r"^[A-Za-z]:")
_READ_CHUNK_BYTES = 65536
_FRONTMATTER_REPAIR_KEYS = frozenset({"description", "compatibility", "license"})

_TEXT_EXTENSIONS = frozenset({
    ".py", ".yaml", ".yml", ".json", ".jsonl", ".md", ".txt", ".sh", ".toml",
    ".ini", ".cfg", ".conf", ".xml", ".html", ".js", ".ts", ".tsx", ".jsx",
    ".csv", ".log", ".sql", ".java", ".go", ".rs", ".cpp", ".c", ".h",
    ".rb", ".php", ".swift", ".kt", ".r", ".lua", ".pl", ".bat", ".ps1",
})


@dataclass(frozen=True)
class InspectedSkillPackage:
    """
    功能：封装通过安全与结构校验后的技能包元数据与正文内容。
    作用：让发布用例直接取得规范化后的 slug、描述、标签、Markdown 正文与可选图标字节。
    """

    name: str
    description: str
    tags: list[str]
    category_id: str
    category_name: str
    skill_markdown: str
    readme_markdown: str
    icon_bytes: bytes | None
    file_count: int


@dataclass(frozen=True)
class ArchiveFileEntry:
    """描述 ZIP 包内单个可预览文件的相对路径、体积与是否为文本。"""

    path: str
    size_bytes: int
    is_text: bool


class _DecompressBudget:
    """流式解压累计字节计数器，防范伪造 ZipInfo 头的压缩炸弹。"""

    def __init__(self, limit: int = MAX_DECOMPRESSED_BYTES) -> None:
        self.total = 0
        self.limit = limit

    def consume(self, count: int) -> None:
        self.total += count
        if self.total > self.limit:
            raise SkillDomainError(
                422,
                f"技能包解压总量超过上限（{self.limit // (1024 * 1024)} MiB）",
                error_code="ZIP_DECOMPRESSED_TOO_LARGE",
            )


def _is_text_path(path: str) -> bool:
    """判断归档内相对路径是否为适合在浏览器内在线阅读的文本文件。"""
    lower = path.lower()
    base = posixpath.basename(lower)
    if "." not in base:
        return True
    _, ext = posixpath.splitext(base)
    return ext in _TEXT_EXTENSIONS


def _validate_and_index_archive(archive: ZipFile) -> tuple[dict[str, Any], int]:
    """
    功能：执行第一层 ZIP 元信息安检（条目上限、路径安全、模式、压缩率及 CRC）。
    返回：
        tuple[dict[str, ZipInfo], int]: 规范相对路径 -> ZipInfo 映射与普通文件总数。
    """
    entries = archive.infolist()
    if len(entries) > MAX_ZIP_ENTRIES:
        raise SkillDomainError(422, f"技能包条目数不能超过 {MAX_ZIP_ENTRIES} 个")

    declared_total = sum(max(0, item.file_size) for item in entries)
    if declared_total > MAX_DECOMPRESSED_BYTES:
        raise SkillDomainError(422, "技能包声明解压总大小超出 64 MiB 限制")

    files_map: dict[str, Any] = {}
    seen_all: set[str] = set()

    for entry in entries:
        raw_name = getattr(entry, "orig_filename", entry.filename)
        if isinstance(raw_name, bytes):
            raw_name = raw_name.decode("latin-1", errors="replace")

        if "\x00" in raw_name or "\\" in raw_name or raw_name.startswith("/"):
            raise SkillDomainError(422, "技能包包含非法或绝对路径条目")

        cleaned = raw_name.rstrip("/")
        if not cleaned:
            raise SkillDomainError(422, "技能包包含空路径条目")

        parts = cleaned.split("/")
        if any(part in {"", ".", ".."} for part in parts) or any(_WIN_DRIVE_PATTERN.match(p) for p in parts):
            raise SkillDomainError(422, f"技能包包含不安全路径：{cleaned}")

        mode = stat.S_IFMT(entry.external_attr >> 16)
        if mode not in {0, stat.S_IFREG, stat.S_IFDIR}:
            raise SkillDomainError(422, f"技能包禁止符号链接或特殊文件类型：{cleaned}")
        if entry.flag_bits & 1:
            raise SkillDomainError(422, "不支持加密压缩包")

        if cleaned in seen_all:
            raise SkillDomainError(422, f"技能包存在重复路径：{cleaned}")
        seen_all.add(cleaned)

        if not entry.is_dir():
            if entry.compress_size > 0 and entry.file_size / entry.compress_size > MAX_COMPRESSION_RATIO:
                raise SkillDomainError(422, f"文件压缩率异常，怀疑为压缩炸弹：{cleaned}")
            if entry.compress_size == 0 and entry.file_size > 1024 * 1024:
                raise SkillDomainError(422, f"异常零压缩大文件条目：{cleaned}")
            files_map[cleaned] = entry

    if not files_map:
        raise SkillDomainError(422, "技能包不能为空，须至少包含 SKILL.md")

    bad_member = archive.testzip()
    if bad_member is not None:
        raise SkillDomainError(422, f"技能包 CRC 校验失败：{bad_member}")

    return files_map, len(files_map)


def _safe_read_entry(archive: ZipFile, entry: Any, budget: _DecompressBudget, *, cap_bytes: int | None = None) -> bytes:
    """边读取边计数解压字节，防止伪造 ZipInfo size 的流式解压溢出。"""
    chunks: list[bytes] = []
    read_len = 0
    with archive.open(entry, "r") as handle:
        while True:
            chunk = handle.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            budget.consume(len(chunk))
            read_len += len(chunk)
            if cap_bytes is not None and read_len > cap_bytes:
                raise SkillDomainError(422, f"文件内容超出单文件预览限制：{entry.filename}")
            chunks.append(chunk)
    return b"".join(chunks)


def _repair_unquoted_scalars_with_colons(fm_text: str) -> str:
    """
    功能：修复 SKILL.md frontmatter 中描述文本里未加引号且带英文冒号的常见写法。
    作用：沿用上游 `skill.py` 容错策略，防止用户写 `description: Note: ...` 时直接被 YAML 判为映射语法错误。
    """
    output: list[str] = []
    for line in fm_text.splitlines():
        if line.startswith((" ", "\t")) or ":" not in line:
            output.append(line)
            continue
        key, _, value = line.partition(":")
        key_stripped = key.strip()
        value_stripped = value.strip()
        if key_stripped not in _FRONTMATTER_REPAIR_KEYS or not value_stripped:
            output.append(line)
            continue
        if value_stripped[0] in "\"'|>" or ":" not in value_stripped:
            output.append(line)
            continue
        escaped = value_stripped.replace("\\", "\\\\").replace('"', '\\"')
        output.append(f'{key_stripped}: "{escaped}"')
    return "\n".join(output)


def _parse_skill_markdown(text: str) -> tuple[dict[str, Any], str]:
    """解析 SKILL.md YAML 头部与正文内容。"""
    normalized = text.lstrip("\ufeff")
    lines = normalized.splitlines()
    if not lines or lines[0].rstrip() != "---":
        raise SkillDomainError(422, "SKILL.md 顶部缺少 YAML frontmatter（---）")

    close_idx = -1
    for idx in range(1, len(lines)):
        line = lines[idx].rstrip()
        if line == "---" and not lines[idx].startswith((" ", "\t")):
            close_idx = idx
            break
    if close_idx < 0:
        raise SkillDomainError(422, "SKILL.md 缺少结束分隔符 ---")

    fm_raw = "\n".join(lines[1:close_idx])
    try:
        meta = yaml.safe_load(fm_raw)
    except yaml.YAMLError:
        repaired = _repair_unquoted_scalars_with_colons(fm_raw)
        if repaired == fm_raw:
            raise SkillDomainError(422, "SKILL.md YAML 元数据格式无效")
        try:
            meta = yaml.safe_load(repaired)
        except yaml.YAMLError as err:
            raise SkillDomainError(422, "SKILL.md YAML 元数据格式无效") from err

    if not isinstance(meta, dict):
        raise SkillDomainError(422, "SKILL.md 头部元数据须为键值映射")

    body = "\n".join(lines[close_idx + 1 :]).strip()
    return meta, normalized


def inspect_skill_package(raw: bytes) -> InspectedSkillPackage:
    """
    功能：对上传的 Skill ZIP 字节执行完整安全校验、布局检验与元数据提取。
    作用：同时支持根目录直放 `SKILL.md` 与标准单层 `<skill-slug>/SKILL.md` 目录两种常见打包方式，
          并拒绝混放多目录的含糊归档。
    参数：
        raw: 客户端上传的 ZIP 二进制字节。
    返回：
        InspectedSkillPackage：提取并清洗后的结构化元信息、Markdown 与可选图标字节。
    """
    if len(raw) > MAX_PACKAGE_BYTES:
        raise SkillDomainError(413, "技能包不能超过 16 MiB", error_code="PACKAGE_TOO_LARGE")

    try:
        with ZipFile(BytesIO(raw)) as archive:
            files_map, file_count = _validate_and_index_archive(archive)
            skill_docs = [p for p in sorted(files_map) if posixpath.basename(p) == "SKILL.md"]
            if len(skill_docs) != 1:
                raise SkillDomainError(422, "技能包必须包含且仅包含一个核心 SKILL.md 文件")

            skill_md_path = skill_docs[0]
            depth = len(skill_md_path.split("/"))
            if depth > 2:
                raise SkillDomainError(422, "SKILL.md 须位于压缩包根目录或单一技能一级子目录下")

            root_dir = "" if depth == 1 else skill_md_path.split("/")[0]
            if root_dir:
                # 若采用 `<skill_dir>/SKILL.md`，只允许同属该一级目录，或根级可选说明/图标文件
                for path in files_map:
                    if "/" in path and path.split("/", 1)[0] != root_dir:
                        raise SkillDomainError(422, "技能包最多只能包含一个技能一级目录")

            budget = _DecompressBudget()
            skill_bytes = _safe_read_entry(archive, files_map[skill_md_path], budget, cap_bytes=MAX_SKILL_MD_BYTES)
            try:
                skill_text = skill_bytes.decode("utf-8")
            except UnicodeDecodeError as err:
                raise SkillDomainError(422, "SKILL.md 必须采用 UTF-8 编码") from err

            meta, normalized_skill_md = _parse_skill_markdown(skill_text)
            slug = validate_skill_slug(str(meta.get("name") or ""))
            if root_dir and root_dir != slug:
                raise SkillDomainError(
                    422,
                    f"目录名 {root_dir!r} 与 SKILL.md 声明的 name {slug!r} 不一致",
                )

            raw_desc = meta.get("description")
            if not isinstance(raw_desc, str) or not 1 <= len(raw_desc.strip()) <= 1024:
                raise SkillDomainError(422, "SKILL.md 的 description 须为 1 至 1024 字符")
            description = raw_desc.strip()

            tags = normalize_tags(meta.get("tags"))
            category_id = normalize_category_id(meta.get("category") if isinstance(meta.get("category"), str) else None)

            # 查找可选 README.md（优先技能目录内，其次压缩包根目录）
            readme_markdown = ""
            for candidate in [f"{root_dir}/README.md" if root_dir else "README.md", "README.md"]:
                matched = next((k for k in files_map if k.lower() == candidate.lower()), None)
                if matched:
                    readme_bytes = _safe_read_entry(archive, files_map[matched], budget, cap_bytes=MAX_PREVIEW_FILE_BYTES)
                    readme_markdown = readme_bytes.decode("utf-8", errors="replace").lstrip("\ufeff")
                    break

            # 查找并校验可选 PNG 图标
            icon_bytes: bytes | None = None
            for candidate in [f"{root_dir}/icon.png" if root_dir else "icon.png", "icon.png"]:
                if candidate in files_map:
                    candidate_bytes = _safe_read_entry(archive, files_map[candidate], budget, cap_bytes=MAX_ICON_BYTES)
                    if not candidate_bytes.startswith(PNG_MAGIC):
                        raise SkillDomainError(422, "icon.png 必须是合法 PNG 图片")
                    icon_bytes = candidate_bytes
                    break

            return InspectedSkillPackage(
                name=slug,
                description=description,
                tags=tags,
                category_id=category_id,
                category_name=category_label(category_id),
                skill_markdown=normalized_skill_md,
                readme_markdown=readme_markdown,
                icon_bytes=icon_bytes,
                file_count=file_count,
            )
    except (BadZipFile, LargeZipFile, OSError, ZlibError, RuntimeError) as err:
        raise SkillDomainError(422, "无法读取 ZIP 文件，请确认包格式有效且未损坏") from err


def inspect_archive_files(raw: bytes, *, target_path: str | None = None) -> dict[str, Any]:
    """
    功能：读取已存技能 ZIP 的安全文件清单；若传入 `target_path`，同时安全提取该文本文件内容预览。
    作用：支持 Web 详情页在不下载完整压缩包的情况下在线浏览目录树与源码文件。
    """
    try:
        with ZipFile(BytesIO(raw)) as archive:
            files_map, _ = _validate_and_index_archive(archive)
            entries = [
                ArchiveFileEntry(
                    path=path,
                    size_bytes=int(info.file_size),
                    is_text=_is_text_path(path),
                )
                for path, info in sorted(files_map.items())
            ]

            content: str | None = None
            selected_path: str | None = None
            truncated = False

            if target_path is not None:
                normalized_target = target_path.strip().lstrip("/")
                if normalized_target not in files_map:
                    raise SkillDomainError(404, f"技能包中不存在文件：{target_path}")
                selected_path = normalized_target
            elif entries:
                # 首次打开默认优先展示 SKILL.md 或 README.md
                default_pick = next(
                    (e.path for e in entries if e.path.lower().endswith("/skill.md") or e.path.lower() == "skill.md"),
                    None,
                ) or next((e.path for e in entries if e.is_text), None)
                selected_path = default_pick

            if selected_path and _is_text_path(selected_path):
                budget = _DecompressBudget()
                info = files_map[selected_path]
                raw_text = _safe_read_entry(
                    archive,
                    info,
                    budget,
                    cap_bytes=MAX_PREVIEW_FILE_BYTES + 1024,
                )
                if len(raw_text) > MAX_PREVIEW_FILE_BYTES:
                    raw_text = raw_text[:MAX_PREVIEW_FILE_BYTES]
                    truncated = True
                content = raw_text.decode("utf-8", errors="replace").lstrip("\ufeff")

            return {
                "files": [
                    {
                        "path": item.path,
                        "size_bytes": item.size_bytes,
                        "is_text": item.is_text,
                    }
                    for item in entries
                ],
                "selected_path": selected_path,
                "content": content,
                "truncated": truncated,
            }
    except SkillDomainError:
        raise
    except (BadZipFile, LargeZipFile, OSError, ZlibError, RuntimeError) as err:
        raise SkillDomainError(502, "技能包档案损坏，无法读取文件列表") from err
