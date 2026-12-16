"""
模块定位：tests.core —— 工具长输出三步结构化治理流水线零依赖单元测试与真实样本离线回归。
核心职责：
    1. 验证动态单次输出上限计算（120k 下 9,600，夹逼在 [4,000, 12,000]，支持配置覆盖）；
    2. 验证 Step 1 纵向剥离（保留信封与短标量、Markdown TOC 提取并忽略代码块内 `#`、二次 JSON 展开 1 层）；
    3. 验证 Step 2 横向对象数组无损列式瘦身（区分 `True` 与 `1`、还原后 100% 零丢失）；
    4. 验证 Step 3 超限纯净 `.json` 落盘与自适应 K 条样本预览（无半截语法、绝不对 JSON 提示 `sed`）；
    5. 基于 `exec_d71d377c0f0b4475878874139ef028de` 中 `get_klg_files` 与 `knowledge_retrieval` 真实结构开展离线回归验证。
"""

from __future__ import annotations

import json

import pytest

from core.tool_output_budget import (
    DEFAULT_LEAF_EXTERNALIZE_CHARS,
    compute_tool_output_char_limit,
    plan_tool_output,
)


def _restore_compact_table(table: dict) -> list[dict]:
    """测试辅助：将 Step 2 产出的 `_compact_table` 无损还原为原始对象列表以断言零信息丢失。"""
    assert table.get("_compact_table") is True
    common = table["common_fields"]
    cols = table["columns"]
    restored: list[dict] = []
    for row in table["rows"]:
        item = dict(common)
        for col, val in zip(cols, row):
            item[col] = val
        restored.append(item)
    return restored


def _build_klg_files_sample(count: int = 60) -> tuple[str, list[dict]]:
    """构造与历史执行 `exec_d71d377c0f0b4475878874139ef028de` 等比例结构的 `get_klg_files` 样本（每条短字段均 < 150 字符）。"""
    items: list[dict] = []
    for idx in range(count):
        items.append(
            {
                "kb_id": "c26315fe-6514-4d8a-819b-010203040506",
                "file_type": "document",
                "node_type": "file",
                "status": "ready",
                "source_url": None,
                "published_at": None,
                "tenant_code": "wealth_mgmt_prod",
                "node_id": f"node-{idx:04d}-abcdef1234567890",
                "name": f"第{idx + 1:02d}号_证券投资顾问与分支机构合规管理细则_2026修订版.pdf",
                "path": f"公司制度/合规风控/经纪与投顾业务/{idx // 10 + 1:02d}类/制度_{idx + 1:02d}.pdf",
                "size": 420_000 + idx * 1024,
                "url": f"https://kb.internal.example.com/files/download?id=node-{idx:04d}&v=2",
            }
        )
    payload = {
        "code": 0,
        "status": "ok",
        "message": "success",
        "data": {
            "total": count,
            "items": items,
        },
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")), items


def _build_knowledge_retrieval_sample(count: int = 20) -> tuple[str, list[dict]]:
    """构造与 `exec_d71d377c0f0b4475878874139ef028de` 一致的 `knowledge_retrieval` 20 条短正文检索样本（约 18KB）。"""
    results: list[dict] = []
    for idx in range(count):
        results.append(
            {
                "kb_id": "c26315fe-6514-4d8a-819b-010203040506",
                "kb_name": "财富管理合规制度库",
                "source_type": "document_chunk",
                "file_id": f"file-{idx // 2:03d}-99887766",
                "file_name": f"股票期权与投顾业务管理办法_{idx + 1:02d}.md",
                "chunk_index": idx % 5 + 1,
                "score": round(0.95 - idx * 0.02, 4),
                "content": (
                    f"【第{idx + 1}条命中切片】证券公司营业部开展衍生品及投资顾问业务应当具备专职合规人员、"
                    "独立隔离的技术系统与留痕机制，严禁由未取得对应执业资格的人员向客户作出收益承诺或代客操作。"
                    "相关业务档案及客户适当性评估记录应当保存不少于二十年，分支机构负责人负首要复核责任。"
                    + ("合规留痕条款补充说明。" * 30)
                ),
            }
        )
    payload = {
        "code": 200,
        "status": "success",
        "message": "ok",
        "data": {
            "query": "证券营业部资格条件与合规留痕",
            "total": count,
            "results": results,
        },
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")), results


def test_compute_tool_output_char_limit_dynamic_and_override() -> None:
    """120k 下动态阈值为 9,600，夹逼在 [4,000, 12,000]，显式配置优先且校验下限。"""
    assert DEFAULT_LEAF_EXTERNALIZE_CHARS == 2_000
    assert compute_tool_output_char_limit(120_000) == 9_600
    assert compute_tool_output_char_limit(1_000_000) == 12_000
    assert compute_tool_output_char_limit(20_000) == 4_000
    assert compute_tool_output_char_limit(120_000, configured_limit=6_500) == 6_500
    with pytest.raises(ValueError):
        compute_tool_output_char_limit(120_000, configured_limit=100)


def test_under_limit_passthrough_without_externalizing() -> None:
    """未超过单次输出上限时原样放行，不修改内容也不写外置文件。"""
    raw = json.dumps({"code": 0, "data": {"content": "x" * 2_500}}, ensure_ascii=False)
    plan = plan_tool_output(raw, action_id="act_small", tool_output_char_limit=9_600)
    assert plan.was_budgeted is False
    assert plan.body_text == raw
    assert plan.external_files == ()
    assert plan.stages_applied == ()


def test_step1_externalizes_nested_markdown_leaf_and_extracts_toc() -> None:
    """Step 1 精准剥离深层嵌套超长 Markdown 叶子，保留信封并跳过围栏代码块内 # 注释。"""
    md_doc = (
        "# 股票期权经纪业务管理办法\n\n"
        "第一条 总则说明。\n\n"
        "```python\n# 这段代码注释绝不能当成 Markdown 标题\nx = 1\n```\n\n"
        "## 第三章 营业部资格条件\n\n"
        "- 条件一：合规专员配备齐全\n"
        "- 条件二：交易风控系统通过验收\n\n"
        "| 项目 | 要求 |\n| :--- | :--- |\n| 留痕 | 20年 |\n\n"
        + ("细则正文补充条款与实施细则阐述。\n" * 650)
    )
    envelope = {
        "code": 0,
        "status": "ok",
        "message": "success",
        "info": {
            "doc_id": "doc-8899",
            "title": "股票期权经纪业务管理办法",
            "body": md_doc,
        },
    }
    raw = json.dumps(envelope, ensure_ascii=False)
    assert len(raw) > 9_600

    plan = plan_tool_output(raw, action_id="act_md_leaf", tool_output_char_limit=9_600)
    assert plan.was_budgeted is True
    assert plan.detected_format == "json"
    assert plan.stages_applied == ("leaf_externalize",)
    assert len(plan.external_files) == 1

    ext_file = plan.external_files[0]
    assert ext_file.path == "/work/.tool_outputs/act_md_leaf_1.md"
    assert ext_file.fmt == "markdown"
    assert ext_file.content == md_doc
    assert "[不可信外部数据" not in ext_file.content

    parsed_body = json.loads(plan.body_text)
    assert parsed_body["code"] == 0
    assert parsed_body["info"]["doc_id"] == "doc-8899"
    ref = parsed_body["info"]["body"]
    assert ref["_externalized"] is True
    assert ref["format"] == "markdown"
    assert ref["path"] == "/work/.tool_outputs/act_md_leaf_1.md"
    titles = [h["title"] for h in ref["headings"]]
    assert "股票期权经纪业务管理办法" in titles
    assert "第三章 营业部资格条件" in titles
    assert "这段代码注释绝不能当成 Markdown 标题" not in titles


def test_step1_unpacks_secondary_json_string_once_only() -> None:
    """二次序列化的 JSON 字符串最多展开 1 层，展开后的超长正文与数组可继续被治理。"""
    nested_deep = json.dumps({"cannot_expand_twice": "z" * 600})
    inner = {
        "records": [{"k": "const", "id": i, "v": f"val-{i}"} for i in range(6)],
        "article": "# 嵌套制度\n\n- 条款A\n- 条款B\n\n```sh\necho ok\n```\n" + ("正文内容明细条款说明\n" * 1000),
        "deeper_json": nested_deep,
    }
    outer = {"code": 0, "data_json": json.dumps(inner, ensure_ascii=False)}
    raw = json.dumps(outer, ensure_ascii=False)

    plan = plan_tool_output(raw, action_id="act_sec", tool_output_char_limit=9_600)
    assert plan.was_budgeted is True
    assert "secondary_json_unpack" in plan.stages_applied
    assert "leaf_externalize" in plan.stages_applied
    parsed = json.loads(plan.body_text)
    assert isinstance(parsed["data_json"], dict)
    assert parsed["data_json"]["article"]["_externalized"] is True
    assert isinstance(parsed["data_json"]["deeper_json"], str)


def test_step2_compacts_klg_files_losslessly_and_distinguishes_bool_from_int() -> None:
    """Step 2 对真实结构 60 条 `get_klg_files` 无损减容 >= 40%，且严格区分 True 与 1。"""
    raw, original_items = _build_klg_files_sample(60)
    assert len(raw) > 12_000

    # 用略宽但仍远小于原文的 limit 验证 Step 2 单独完成无损瘦身并直达模型（无需 Step 3 落盘）
    plan = plan_tool_output(raw, action_id="act_klg_step2", tool_output_char_limit=11_500)
    assert plan.was_budgeted is True
    assert plan.stages_applied == ("table_compact",)
    assert plan.external_files == ()

    ratio_saved = 1.0 - (len(plan.body_text) / len(raw))
    assert ratio_saved >= 0.40

    parsed = json.loads(plan.body_text)
    assert parsed["code"] == 0
    restored = _restore_compact_table(parsed["data"]["items"])
    assert restored == original_items

    # 额外核验 True vs 1 不会错误归入 common_fields（构造足够多常量字段使 Step 2 一步直达）
    bool_vs_int_raw = json.dumps(
        {
            "items": [
                {"flag": True, "same1": "const_a" * 10, "same2": "const_b" * 10, "name": "a" * 80, "id": 1},
                {"flag": 1, "same1": "const_a" * 10, "same2": "const_b" * 10, "name": "b" * 80, "id": 2},
                {"flag": True, "same1": "const_a" * 10, "same2": "const_b" * 10, "name": "c" * 80, "id": 3},
                {"flag": 1, "same1": "const_a" * 10, "same2": "const_b" * 10, "name": "d" * 80, "id": 4},
            ]
        },
        ensure_ascii=False,
    )
    assert len(bool_vs_int_raw) > 1_000
    p_bool = plan_tool_output(bool_vs_int_raw, action_id="act_bool", tool_output_char_limit=1_000)
    assert p_bool.stages_applied == ("table_compact",)
    assert p_bool.external_files == ()
    compact_tbl = json.loads(p_bool.body_text)["items"]
    assert "same1" in compact_tbl["common_fields"]
    assert "flag" not in compact_tbl["common_fields"]
    assert "flag" in compact_tbl["columns"]


def test_step3_knowledge_retrieval_regression_and_300_item_oversized_list() -> None:
    """Step 3 验证 20 条 `knowledge_retrieval` 与 300 条超大数组：落盘纯净 .json + 与磁盘 100% 同构的原生数组样本预览。"""
    kr_raw, _ = _build_knowledge_retrieval_sample(20)
    assert len(kr_raw) > 9_600

    plan_kr = plan_tool_output(kr_raw, action_id="act_kr_20", tool_output_char_limit=9_600)
    assert plan_kr.was_budgeted is True
    assert plan_kr.stages_applied == ("json_fallback_externalize",)
    # Step 3 外置预览预算严格收紧至 min(tool_output_char_limit, 4_500)，防止多轮检索撑爆总上下文
    assert len(plan_kr.body_text) <= 4_500
    assert len(plan_kr.external_files) == 1

    disk_file = plan_kr.external_files[0]
    assert disk_file.path == "/work/.tool_outputs/act_kr_20.json"
    assert disk_file.fmt == "json"
    assert "[不可信外部数据" not in disk_file.content
    assert not disk_file.content.startswith("0:")
    disk_kr = json.loads(disk_file.content)
    assert disk_kr == json.loads(kr_raw)

    assert "sed -n" not in plan_kr.body_text
    assert "json.load" in plan_kr.body_text
    assert "$.data.results：共 20 项" in plan_kr.body_text
    _, preview_json_str = plan_kr.body_text.split("结构化摘要：\n", 1)
    preview_obj = json.loads(preview_json_str)
    assert preview_obj["code"] == 200
    assert preview_obj["data"]["query"] == "证券营业部资格条件与合规留痕"
    # 关键防回归：预览中 results 必须保持原生 list[dict]，与磁盘 .json 字段名和类型完全一致
    results_preview = preview_obj["data"]["results"]
    assert isinstance(results_preview, list)
    assert len(results_preview) >= 3
    assert isinstance(results_preview[0], dict)
    assert set(results_preview[0].keys()) == set(disk_kr["data"]["results"][0].keys())

    # 300 条超大数组压测（~160KB）
    huge_raw, _ = _build_klg_files_sample(300)
    assert len(huge_raw) > 100_000
    plan_300 = plan_tool_output(huge_raw, action_id="act_klg_300", tool_output_char_limit=9_600)
    assert plan_300.was_budgeted is True
    assert plan_300.stages_applied == ("json_fallback_externalize",)
    assert len(plan_300.body_text) <= 4_500
    assert len(plan_300.external_files) == 1
    disk_300 = json.loads(plan_300.external_files[0].content)
    assert disk_300 == json.loads(huge_raw)
    assert "$.data.items：共 300 项" in plan_300.body_text
    _, preview_300_str = plan_300.body_text.split("结构化摘要：\n", 1)
    preview_300 = json.loads(preview_300_str)
    items_preview = preview_300["data"]["items"]
    assert isinstance(items_preview, list)
    assert len(items_preview) >= 3
    assert set(items_preview[0].keys()) == set(disk_300["data"]["items"][0].keys())


def test_non_json_markdown_and_bash_error_log_externalization() -> None:
    """非 JSON 分支区分纯 Markdown 文档（.md + TOC）与 Bash 报错日志（.txt + Exit Code）。"""
    md_doc = (
        "# 系统设计说明书\n\n"
        "- 模块 A\n- 模块 B\n\n"
        "```yaml\nversion: 1\n```\n\n"
        + ("普通正文内容。" * 900)
        + "\n## 第二部分\n\n"
        + ("更多正文细节。" * 900)
    )
    md_plan = plan_tool_output(md_doc, action_id="act_md", tool_output_char_limit=9_600)
    assert md_plan.detected_format == "markdown"
    assert md_plan.stages_applied == ("markdown_externalize",)
    assert md_plan.external_files[0].path == "/work/.tool_outputs/act_md.md"
    assert "标题目录 (TOC)" in md_plan.body_text
    assert "系统设计说明书" in md_plan.body_text
    assert "第二部分" in md_plan.body_text
    assert len(md_plan.body_text) <= 9_600

    bash_log = ("INFO running build step...\n" * 400) + "\nTraceback (most recent call last):\n  RuntimeError: boom\nExit Code: 2"
    txt_plan = plan_tool_output(bash_log, action_id="act_bash", tool_output_char_limit=9_600)
    assert txt_plan.detected_format == "text"
    assert txt_plan.stages_applied == ("text_externalize",)
    assert txt_plan.external_files[0].path == "/work/.tool_outputs/act_bash.txt"
    assert "Exit Code: 2" in txt_plan.body_text
    assert "工具输出过长已外置" in txt_plan.body_text
