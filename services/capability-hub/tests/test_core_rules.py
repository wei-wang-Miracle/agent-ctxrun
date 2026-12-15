"""
模块定位：Skill Hub core 层纯单测。
核心职责：验证分类映射、语义版本与 slug 规范、标签去重、可见性/授权裁决以及热度对数评分，不依赖外部组件。
"""

import pytest

from capability_hub.core import (
    DEFAULT_CATEGORY_ID,
    SkillDomainError,
    category_label,
    compute_hot_score,
    evaluate_skill_access,
    normalize_category_id,
    normalize_tags,
    validate_semver,
    validate_skill_slug,
    validate_user_id,
)


def test_categories_and_tags_normalization():
    """验证预设分类兼容、自定义分类保留/清洗与标签中英文逗号解析去重规则。"""
    assert normalize_category_id(" software-development ") == "software-development"
    assert normalize_category_id("软件开发") == "software-development"
    assert normalize_category_id("") == DEFAULT_CATEGORY_ID
    assert normalize_category_id(None) == DEFAULT_CATEGORY_ID
    assert normalize_category_id(" 知识   检索 ") == "知识 检索"
    assert category_label("data-analysis") == "数据分析"
    assert category_label("知识检索") == "知识检索"
    assert category_label(None) == "通用能力"

    with pytest.raises(SkillDomainError):
        normalize_category_id("all")
    with pytest.raises(SkillDomainError):
        normalize_category_id("line1\nline2")
    with pytest.raises(SkillDomainError):
        normalize_category_id("x" * 33)

    assert normalize_tags("python, Python，数据分析 , ") == ["python", "数据分析"]
    assert normalize_tags(["a", "b", "A"], max_count=2) == ["a", "b"]


def test_identifiers_and_semver_validation():
    """验证用户账号、技能 slug 与严格 x.y.z 版本号校验。"""
    assert validate_user_id(" alice_01 ") == "alice_01"
    with pytest.raises(SkillDomainError):
        validate_user_id("../evil")

    assert validate_skill_slug("pdf-reader-2") == "pdf-reader-2"
    with pytest.raises(SkillDomainError):
        validate_skill_slug("PDF_Reader")

    assert validate_semver("1.0.0") == "1.0.0"
    with pytest.raises(SkillDomainError):
        validate_semver("v1.0.0")
    with pytest.raises(SkillDomainError):
        validate_semver("1.0")


def test_visibility_access_matrix():
    """验证 public / protected / private 三种可见性对作者、获授者与未授权方的裁决矩阵。"""
    owner_private = evaluate_skill_access(
        owner_user_id="alice",
        visibility="private",
        viewer_user_id="alice",
        has_direct_grant=False,
        has_group_grant=False,
    )
    assert owner_private.visible and owner_private.manageable and owner_private.can_download

    stranger_private = evaluate_skill_access(
        owner_user_id="alice",
        visibility="private",
        viewer_user_id="bob",
        has_direct_grant=True,
        has_group_grant=True,
    )
    assert not stranger_private.visible and not stranger_private.can_download

    stranger_protected = evaluate_skill_access(
        owner_user_id="alice",
        visibility="protected",
        viewer_user_id="bob",
        has_direct_grant=False,
        has_group_grant=False,
    )
    assert stranger_protected.visible and not stranger_protected.can_download

    group_protected = evaluate_skill_access(
        owner_user_id="alice",
        visibility="protected",
        viewer_user_id="bob",
        has_direct_grant=False,
        has_group_grant=True,
    )
    assert group_protected.visible and group_protected.can_download and group_protected.access_source == "group"


def test_hot_score_weights_recent_downloads_highest():
    """验证近期下载流水权重高于累计互动信号。"""
    low = compute_hot_score(
        recent_downloads=0, install_count=10, view_count=50, like_count=5, star_count=5
    )
    trending = compute_hot_score(
        recent_downloads=5, install_count=10, view_count=50, like_count=5, star_count=5
    )
    assert trending > low
