"""测试 core.events 的参数脱敏、预览截断与业务阶段汇报映射规则。"""

from core.events import (
    ExecutionEvent,
    build_current_report,
    classify_tool_report,
    sanitize_tool_arguments,
    truncate_preview,
)


def test_sanitize_tool_arguments_masks_secrets_and_truncates_long_text() -> None:
    raw = {
        "query": "知识库列表",
        "Authorization": "Bearer secret-token-value",
        "nested": {
            "api_key": "sk-123456",
            "payload": "x" * 400,
        },
        "items": list(range(20)),
    }
    sanitized = sanitize_tool_arguments(raw)
    assert sanitized["query"] == "知识库列表"
    assert sanitized["Authorization"] == "****"
    assert sanitized["nested"]["api_key"] == "****"
    assert sanitized["nested"]["payload"].endswith("（共 400 字符）")
    assert len(sanitized["items"]) == 17
    assert "其余 4 项已省略" in sanitized["items"][-1]


def test_truncate_preview_caps_large_tool_outputs() -> None:
    short_text, short_truncated = truncate_preview("ok", limit=100)
    assert short_text == "ok"
    assert short_truncated is False

    long_text, long_truncated = truncate_preview("a" * 200, limit=50)
    assert long_truncated is True
    assert "总长 200 字符" in long_text


def test_classify_tool_report_maps_human_friendly_business_stages() -> None:
    assert classify_tool_report(
        "kb_list", tool_kind="registered_http", display_name="知识库查询", side_effect="read"
    ) == ("fetching", "正在查询「知识库查询」")
    assert classify_tool_report(
        "kb_create", tool_kind="registered_http", display_name="新建知识库", side_effect="write"
    ) == ("working", "正在执行「新建知识库」")
    assert classify_tool_report("read", tool_kind="builtin") == ("working", "正在查阅并分析工作区资料")
    assert classify_tool_report("bash", tool_kind="builtin") == ("working", "正在工作区处理数据与整理结果")


def test_build_current_report_projects_user_facing_summary() -> None:
    event = ExecutionEvent(
        seq=3,
        execution_id="exec_1",
        step_index=2,
        audience="user_report",
        event_type="stage_report",
        phase="fetching",
        status="running",
        title="正在查询「知识库列表」",
        detail="获取当前账号可用权限",
        created_at="2026-12-15T02:30:00+00:00",
    )
    report = build_current_report(event)
    assert report == {
        "phase": "fetching",
        "title": "正在查询「知识库列表」",
        "detail": "获取当前账号可用权限",
        "step_index": 2,
        "started_at": "2026-12-15T02:30:00+00:00",
    }
