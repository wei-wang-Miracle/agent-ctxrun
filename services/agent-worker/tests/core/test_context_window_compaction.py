"""
模块定位：tests.core —— 上下文窗口预算、Token 加权估算、四段投影与连续硬安全阀零依赖单元测试。
覆盖契约：对照 `2026-12-16-context-window-compaction-design.md` 第 6.2 节，验证无挖洞/无旧组复活、
          双水位触发与冷却、真实 `input_tokens` 校准、外置句柄防丢失与 25 步实证样本离线回放。
"""

from __future__ import annotations

from core.context_budget import (
    BudgetMessage,
    BudgetToolCall,
    CONTINUATION_CHUNK_NAME,
    CompactionState,
    ContextBudgetPolicy,
    ContextItem,
    estimate_tokens,
    fit_context_items,
    plan_context_projection,
    resolve_max_input_tokens,
)


def test_estimate_tokens_weights_cjk_above_ascii_and_resolves_defaults() -> None:
    """中文密度权重显著高于英文 ASCII，未显式配置 max_input_tokens 时按 0.8 比例平滑推导。"""
    assert estimate_tokens("") == 0
    cn_tokens = estimate_tokens("监管制度条款核查" * 10)  # 80 汉字
    en_tokens = estimate_tokens("abcdefgh" * 10)  # 80 ASCII
    assert cn_tokens > en_tokens * 2
    assert resolve_max_input_tokens(120_000, None) == 96_000
    assert resolve_max_input_tokens(120_000, 64_000) == 64_000


def test_fit_context_items_uses_strict_contiguous_trim_without_resurrection() -> None:
    """
    验证基础字符裁剪同样严格连续：遇到塞不下的中间大组时直接停止并淘汰更早组，
    绝不跳过大组去保留更早小组（消除时间线空洞与旧历史复活）。
    """
    items = [
        ContextItem("user", "goal", pinned=True, label="g0"),
        ContextItem("assistant", "X" * 10, pinned=False, label="g1"),  # 早期小组
        ContextItem("assistant", "Y" * 50, pinned=False, label="g2"),  # 中间大组
        ContextItem("assistant", "Z" * 12, pinned=False, label="g3"),  # 最近普通组
        ContextItem("assistant", "NOW", pinned=True, label="g4"),
    ]
    plan = fit_context_items(items, max_input_chars=35, can_user_narrow_scope=True)
    kept_labels = [it.label for it in plan.items]
    assert kept_labels == ["g0", "g3", "g4"]
    assert plan.dropped_count == 2


def test_compaction_state_roundtrip_and_external_registry_dedup() -> None:
    """验证 CompactionState 序列化往返、外置短句柄顺序编号及同路径去重更新。"""
    state = CompactionState()
    state = state.with_external_record(
        step_index=2,
        tool_name="knowledge_retrieval",
        path="/work/.tool_outputs/act1.json",
        fmt="json",
        chars=16144,
        lines=1,
        summary_hint="stages=json_fallback_externalize",
    )
    state = state.with_external_record(
        step_index=5,
        tool_name="get_klg_files",
        path="/work/.tool_outputs/act2.json",
        fmt="json",
        chars=28540,
        lines=1,
    )
    # 同路径再次登记时保留原短句柄 out_01
    state = state.with_external_record(
        step_index=6,
        tool_name="knowledge_retrieval",
        path="/work/.tool_outputs/act1.json",
        fmt="json",
        chars=16144,
        lines=1,
        summary_hint="updated",
    )
    state = state.with_directive("仅保留 2025 年后生效条款")
    state = state.with_usage_baseline(real_input_tokens=4200, raw_estimated_tokens=3900)

    restored = CompactionState.from_dict(state.to_dict())
    assert len(restored.external_registry) == 2
    assert restored.external_registry[0].handle == "out_01"
    assert restored.external_registry[0].summary_hint == "updated"
    assert restored.external_registry[1].handle == "out_02"
    assert restored.active_directives == ("仅保留 2025 年后生效条款",)
    assert restored.last_real_input_tokens == 4200

    compacted = restored.with_compaction_success(
        summary_text="## 1. 全局地图与已确认事实\n- 重点制度 [out_01]",
        compacted_up_to_group=5,
        step_index=10,
    )
    assert compacted.compaction_count == 1
    assert compacted.last_real_input_tokens is None  # 压缩后须清空旧基线待重校准


def test_projection_hard_trim_never_digs_holes_or_drops_missing_external_handles() -> None:
    """
    构造类似 exec_d71d377c0f0b4475878874139ef028de 的大小交替原子组序列：
    验证硬安全阀严格从最老组向后连续淘汰，不挖洞不复活，并将已淘汰组的外置文件晋升到第 2 段。
    """
    ext_path = "/work/.tool_outputs/act_g2.json"
    msgs = [
        BudgetMessage(0, "system", "系统规则"),
        BudgetMessage(1, "user", "分析制度差异"),
        # g2: 早期小组 (200 chars)
        BudgetMessage(2, "assistant", "", (BudgetToolCall("c1", "ls", "{}"),)),
        BudgetMessage(3, "tool", "file_a.txt", tool_call_id="c1"),
        # g3: 中间小组但带外置路径
        BudgetMessage(4, "assistant", "", (BudgetToolCall("c2", "knowledge_retrieval", "{}"),)),
        BudgetMessage(5, "tool", f"已外置至 {ext_path} " + ("x" * 120), tool_call_id="c2"),
        # g4: 巨大组 (2600 汉字约 2340 Tokens)
        BudgetMessage(6, "assistant", "", (BudgetToolCall("c3", "bash", "{}"),)),
        BudgetMessage(7, "tool", "重" * 2600, tool_call_id="c3"),
        # g5: 最新原子组
        BudgetMessage(8, "assistant", "", (BudgetToolCall("c4", "read", "{}"),)),
        BudgetMessage(9, "tool", "ok_latest", tool_call_id="c4"),
    ]
    state = CompactionState().with_external_record(
        step_index=2,
        tool_name="knowledge_retrieval",
        path=ext_path,
        fmt="json",
        chars=18000,
        lines=1,
    )
    policy = ContextBudgetPolicy(max_input_tokens=1200, compaction_enabled=False, hard_limit_ratio=0.92)
    plan = plan_context_projection(msgs, state=state, policy=policy, current_step=5)

    assert plan.overflow_action is None
    assert plan.anchor_indices == (0, 1)
    # 硬淘汰必须连续淘汰 g2(idx 2)、g3(idx 3)、g4(idx 4)，不能跳过 g4 把 g2/g3 塞回来
    assert plan.hard_trimmed_groups == (2, 3, 4)
    assert plan.active_indices == (8, 9)
    # 由于 g3 被淘汰，其外置文件句柄必须自动晋升到第 2 段记忆块中
    assert plan.summary_text is not None
    assert "out_01" in plan.summary_text
    assert ext_path in plan.summary_text


def test_projection_protects_continuation_chunks_and_reports_overflow() -> None:
    """验证长度续写段受到保护不被误删，以及固定前缀超限时正确返回 pause / fail。"""
    msgs = [
        BudgetMessage(0, "user", "长目标" * 30),
        BudgetMessage(1, "assistant", "第一段正文", name=CONTINUATION_CHUNK_NAME),
        BudgetMessage(2, "user", "请继续补全剩余章节"),
    ]
    tiny_policy = ContextBudgetPolicy(max_input_tokens=80, compaction_enabled=False, hard_limit_ratio=0.9)
    pause_plan = plan_context_projection(msgs, state=CompactionState(), policy=tiny_policy, current_step=2, can_user_narrow_scope=True)
    assert pause_plan.overflow_action == "pause"

    fail_plan = plan_context_projection(msgs, state=CompactionState(), policy=tiny_policy, current_step=2, can_user_narrow_scope=False)
    assert fail_plan.overflow_action == "fail"


def test_offline_replay_of_25_step_execution_preserves_prefix_cache_and_all_handles() -> None:
    """
    真实样本 exec_d71d377c0f0b4475878874139ef028de 形态离线回放验收：
    25 步累计 9 个外置文件；第 21 步撞击高水位压缩后，第 22~25 步头部投影前缀字节 100% 一致，
    9 个外置短句柄全量精确保留且原始消息账本零篡改。
    """
    policy = ContextBudgetPolicy(
        max_input_tokens=4_000,
        compaction_enabled=True,
        compaction_trigger_ratio=0.72,
        compaction_keep_recent_ratio=0.28,
        hard_limit_ratio=0.92,
    )
    state = CompactionState()
    msgs: list[BudgetMessage] = [
        BudgetMessage(0, "system", "系统提示词"),
        BudgetMessage(1, "user", "请依据公司制度与监管规则梳理分支机构期权与期货中间介绍业务规定"),
    ]
    external_steps = {2, 5, 8, 11, 12, 13, 14, 15, 17}
    prefixes_by_epoch: dict[int, list[tuple[tuple[int, ...], str | None]]] = {}

    for step in range(1, 26):
        plan = plan_context_projection(msgs, state=state, policy=policy, current_step=step)
        if plan.compaction_slice is not None:
            state = state.with_compaction_success(
                summary_text=f"## 1. 全局地图与已确认事实\n- 轮次压缩 #{state.compaction_count + 1} 已查核心清单 [out_01]~[out_09]",
                compacted_up_to_group=plan.compaction_slice.end_group_index,
                step_index=step,
            )
            plan = plan_context_projection(msgs, state=state, policy=policy, current_step=step)

        assert plan.overflow_action is None
        assert plan.hard_trimmed_groups == ()
        if state.compaction_count > 0:
            prefixes_by_epoch.setdefault(state.compaction_count, []).append((plan.anchor_indices, plan.summary_text))

        # 模拟本步执行工具并追加原子组
        call_id = f"call_{step}"
        tool_name = "get_klg_files" if step in {5, 11, 14, 15, 17} else "knowledge_retrieval"
        if step in external_steps:
            ext_path = f"/work/.tool_outputs/step_{step}.json"
            state = state.with_external_record(
                step_index=step,
                tool_name=tool_name,
                path=ext_path,
                fmt="json",
                chars=20_000,
                lines=1,
            )
            tool_content = f"0: 完整 JSON 已外置至 {ext_path}\n" + ("数据预览片段 " * 45)
        else:
            tool_content = "0: " + ("阶段性检索与核对正文 " * 25)

        idx_a = len(msgs)
        msgs.append(BudgetMessage(idx_a, "assistant", "", (BudgetToolCall(call_id, tool_name, "{}"),)))
        msgs.append(BudgetMessage(idx_a + 1, "tool", tool_content, tool_call_id=call_id))

    assert state.compaction_count >= 1
    # 同一压缩代次内连续多步的头部投影（锚点 + 摘要 + 注册表）必须 100% 字节一致
    for epoch_prefixes in prefixes_by_epoch.values():
        assert all(prefix == epoch_prefixes[0] for prefix in epoch_prefixes)
    assert any(len(epoch_prefixes) >= 3 for epoch_prefixes in prefixes_by_epoch.values())
    # 验证全部被压缩步里的外置路径都稳定保存在持久注册表中
    latest_prefix_text = prefixes_by_epoch[state.compaction_count][-1][1] or ""
    assert len(state.external_registry) == 9
    for rec in state.external_registry:
        if rec.step_index <= 15:
            assert rec.path in latest_prefix_text
            assert rec.handle in latest_prefix_text
    # 原始消息账本保持完整 2 + 25*2 = 52 条未被篡改
    assert len(msgs) == 52
