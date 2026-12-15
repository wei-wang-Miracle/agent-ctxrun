"""
模块定位：Skill Hub 技能包安全解析器单测。
核心职责：覆盖恶意路径穿越、绝对路径、符号链接、YAML 冒号容错、多布局兼容与包内文件树预览。
"""

from io import BytesIO
from zipfile import ZipFile, ZipInfo
import stat

import pytest

from capability_hub.application.package_inspector import inspect_archive_files, inspect_skill_package
from capability_hub.core.domain import SkillDomainError


def _zip_from_entries(entries: dict[str, bytes | str], *, modes: dict[str, int] | None = None) -> bytes:
    buf = BytesIO()
    with ZipFile(buf, "w") as zf:
        for path, payload in entries.items():
            info = ZipInfo(path)
            if modes and path in modes:
                info.external_attr = modes[path] << 16
            data = payload.encode("utf-8") if isinstance(payload, str) else payload
            zf.writestr(info, data)
    return buf.getvalue()


def test_inspect_standard_directory_layout_and_tree():
    """验证标准 `<slug>/SKILL.md` + README + 源码文件树预览与前端冒号描述容错。"""
    raw = _zip_from_entries(
        {
            "demo-skill/SKILL.md": (
                "---\n"
                "name: demo-skill\n"
                "description: Note: 解析包含英文冒号的说明\n"
                "category: software-development\n"
                "tags:\n  - python\n  - cli\n"
                "---\n\n"
                "# Demo Skill\n\n详细步骤说明。\n"
            ),
            "demo-skill/README.md": "# 说明文档\n\n支持在线查看。\n",
            "demo-skill/scripts/run.py": "print('hello')\n",
        }
    )
    inspected = inspect_skill_package(raw)
    assert inspected.name == "demo-skill"
    assert inspected.description == "Note: 解析包含英文冒号的说明"
    assert inspected.category_id == "software-development"
    assert inspected.tags == ["python", "cli"]
    assert "# 说明文档" in inspected.readme_markdown
    assert inspected.file_count == 3

    tree = inspect_archive_files(raw, target_path="demo-skill/scripts/run.py")
    assert [f["path"] for f in tree["files"]] == [
        "demo-skill/README.md",
        "demo-skill/SKILL.md",
        "demo-skill/scripts/run.py",
    ]
    assert tree["content"] == "print('hello')\n"


def test_rejects_traversal_symlink_and_mismatched_dir():
    """验证拦截路径穿越、符号链接和目录名与 name 不一致。"""
    traversal = _zip_from_entries({"../evil/SKILL.md": "---\nname: evil\ndescription: x\n---\n"})
    with pytest.raises(SkillDomainError):
        inspect_skill_package(traversal)

    symlink_zip = _zip_from_entries(
        {"bad/SKILL.md": "---\nname: bad\ndescription: x\n---\n"},
        modes={"bad/SKILL.md": stat.S_IFLNK | 0o777},
    )
    with pytest.raises(SkillDomainError):
        inspect_skill_package(symlink_zip)

    mismatch = _zip_from_entries({"other-name/SKILL.md": "---\nname: demo-skill\ndescription: x\n---\n"})
    with pytest.raises(SkillDomainError):
        inspect_skill_package(mismatch)
