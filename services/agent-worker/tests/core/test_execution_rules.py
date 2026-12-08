"""
模块定位：core 层单元测试 —— 验证状态门禁、必做检查门禁、请求去重规则与洋葱依赖纯洁性。
核心职责：在零外部框架、零数据库环境下，独立验证 `core.execution` 与端口导入边界。
设计边界：不启动 HTTP 服务、不连数据库、不使用容器，所有测试应可在毫秒级完成。
"""

from __future__ import annotations

import ast
from pathlib import Path
import sys

import pytest

from application import ports
from core.execution import (
    CheckEvidence,
    DeduplicationStatus,
    ExecutionOutcome,
    ExecutionState,
    ExecutionTerminalError,
    RequestConflictError,
    RequestReceipt,
    apply_terminal_transition,
    canonical_request_digest,
    evaluate_completion_gate,
    evaluate_request_deduplication,
    validate_state_outcome_invariant,
)


def test_completion_gate_rejects_when_required_check_fails() -> None:
    """
    功能：验证存在必做检查未通过时，门禁必须拒绝进入 `complete`。
    作用：守住“哪怕只有一项必做检查失败也不能宣称完成”的底线。
    """
    checks = [
        CheckEvidence(check_name="output_readable", is_passed=True, is_required=True),
        CheckEvidence(
            check_name="record_count",
            is_passed=False,
            is_required=True,
            detail="预期 5 行，实测 4 行",
        ),
    ]

    decision = evaluate_completion_gate(checks)

    assert decision.is_allowed is False
    assert decision.failed_checks == ("record_count",)
    assert "record_count" in decision.reason

    with pytest.raises(ExecutionTerminalError):
        apply_terminal_transition(
            current_state=ExecutionState.RUNNING,
            target_outcome=ExecutionOutcome.COMPLETE,
            completion_decision=decision,
        )


def test_completion_gate_rejects_missing_expected_required_check() -> None:
    """
    功能：验证干活前约定的必做检查项若未实际执行，门禁必须拦截 `complete`。
    作用：防止只跑了部分检查就蒙混交卷。
    """
    checks = [
        CheckEvidence(check_name="output_readable", is_passed=True, is_required=True),
    ]

    decision = evaluate_completion_gate(
        checks,
        expected_required_checks={"output_readable", "record_count"},
    )

    assert decision.is_allowed is False
    assert decision.missing_checks == ("record_count",)


def test_completion_gate_rejects_version_mismatch_and_allows_optional_failure() -> None:
    """
    功能：验证证据版本不一致时拒绝 `complete`，而可选项失败且版本一致时允许通过。
    作用：确保“输入版本 + 规则版本 + 产物版本”绑定生效，同时不因非必做辅助检查阻塞交付。
    """
    mismatched_decision = evaluate_completion_gate(
        [
            CheckEvidence(
                check_name="record_count",
                is_passed=True,
                is_required=True,
                input_version="in_v1",
                rule_version="rule_v1",
                artifact_version="art_old",
            )
        ],
        expected_input_version="in_v1",
        expected_rule_version="rule_v1",
        expected_artifact_version="art_new",
    )
    assert mismatched_decision.is_allowed is False
    assert mismatched_decision.version_mismatched_checks == ("record_count",)

    allowed_decision = evaluate_completion_gate(
        [
            CheckEvidence(
                check_name="record_count",
                is_passed=True,
                is_required=True,
                input_version="in_v1",
                rule_version="rule_v1",
                artifact_version="art_new",
            ),
            CheckEvidence(
                check_name="optional_style_hint",
                is_passed=False,
                is_required=False,
                detail="辅助风格建议未采纳",
            ),
        ],
        expected_required_checks={"record_count"},
        expected_input_version="in_v1",
        expected_rule_version="rule_v1",
        expected_artifact_version="art_new",
    )
    assert allowed_decision.is_allowed is True

    transition = apply_terminal_transition(
        current_state=ExecutionState.RUNNING,
        target_outcome=ExecutionOutcome.COMPLETE,
        completion_decision=allowed_decision,
    )
    assert transition.state is ExecutionState.ENDED
    assert transition.outcome is ExecutionOutcome.COMPLETE


def test_ended_state_is_irreversible_and_state_invariants_hold() -> None:
    """
    功能：验证 `ended` 终态不可逆，以及 `running`/`ended` 与 `outcome` 的配对不变量。
    """
    validate_state_outcome_invariant(ExecutionState.RUNNING, None)
    validate_state_outcome_invariant(ExecutionState.ENDED, ExecutionOutcome.FAILED)

    with pytest.raises(ExecutionTerminalError):
        validate_state_outcome_invariant(ExecutionState.RUNNING, ExecutionOutcome.COMPLETE)

    with pytest.raises(ExecutionTerminalError):
        validate_state_outcome_invariant(ExecutionState.ENDED, None)

    with pytest.raises(ExecutionTerminalError):
        apply_terminal_transition(
            current_state=ExecutionState.ENDED,
            target_outcome=ExecutionOutcome.FAILED,
        )


def test_request_deduplication_idempotent_replay_and_conflict() -> None:
    """
    功能：验证相同 `request_id` 同内容幂等返回原回执，同号换内容或改投其他执行报错冲突。
    作用：确保断线重试不重复创建执行，也防止同号篡改载荷。
    """
    first_digest = canonical_request_digest({"goal": "合并两张表", "rules": ["保留重复", "单表头"]})
    reordered_same_digest = canonical_request_digest({"rules": ["保留重复", "单表头"], "goal": "合并两张表"})
    different_digest = canonical_request_digest({"goal": "合并两张表", "rules": ["按主键去重"]})

    receipt = RequestReceipt(
        user_id="user_alice",
        request_id="req_001",
        execution_id="exec_100",
        payload_digest=first_digest,
        receipt_payload={"execution_id": "exec_100", "state": "running"},
    )

    # 1. 同号同内容（即使键顺序不同），即使原执行已结束，也应先命中回执幂等返回。
    replay_decision = evaluate_request_deduplication(
        user_id="user_alice",
        request_id="req_001",
        payload_digest=reordered_same_digest,
        existing_receipt=receipt,
        target_execution_state=ExecutionState.ENDED,
    )
    assert replay_decision.status is DeduplicationStatus.REPLAY
    assert replay_decision.existing_receipt == receipt

    # 2. 同号换内容：必须判定冲突，并可触发 RequestConflictError。
    conflict_content_decision = evaluate_request_deduplication(
        user_id="user_alice",
        request_id="req_001",
        payload_digest=different_digest,
        existing_receipt=receipt,
    )
    assert conflict_content_decision.status is DeduplicationStatus.CONFLICT
    with pytest.raises(RequestConflictError):
        conflict_content_decision.raise_if_conflict()

    # 3. 同号改投另一个 execution_id：必须判定冲突。
    conflict_target_decision = evaluate_request_deduplication(
        user_id="user_alice",
        request_id="req_001",
        payload_digest=first_digest,
        existing_receipt=receipt,
        target_execution_id="exec_999",
    )
    assert conflict_target_decision.status is DeduplicationStatus.CONFLICT

    # 4. 新 request_id 投向已结束执行：按终态门禁拒收。
    ended_reject_decision = evaluate_request_deduplication(
        user_id="user_alice",
        request_id="req_002",
        payload_digest=first_digest,
        existing_receipt=None,
        target_execution_id="exec_100",
        target_execution_state=ExecutionState.ENDED,
    )
    assert ended_reject_decision.status is DeduplicationStatus.REJECTED_ENDED

    # 5. 全新 request_id 且未命中终态：允许首次受理。
    new_decision = evaluate_request_deduplication(
        user_id="user_bob",
        request_id="req_001",
        payload_digest=first_digest,
        existing_receipt=None,
    )
    assert new_decision.status is DeduplicationStatus.NEW_REQUEST


def test_core_layer_has_no_external_framework_imports_and_ports_are_importable() -> None:
    """
    功能：静态检查 `core/` 源码仅导入 Python 标准库与 `core`，并验证五大端口可导入。
    作用：自动守住洋葱架构“框架绝不入侵 core 层”的依赖红线。
    """
    core_dir = Path(__file__).resolve().parents[2] / "src" / "core"
    for py_file in core_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_pkg = alias.name.split(".")[0]
                    assert top_pkg in sys.stdlib_module_names or top_pkg == "core", (
                        f"{py_file.name} 非法导入外部依赖: {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                top_pkg = node.module.split(".")[0]
                assert top_pkg in sys.stdlib_module_names or top_pkg == "core", (
                    f"{py_file.name} 非法导入外部依赖: {node.module}"
                )

    # 确认 A0 要求的五个抽象端口均可正常导出。
    for symbol in (
        "ExecutionGraphPort",
        "ExecutionRepositoryPort",
        "ExecutionTriggerPort",
        "ModelPort",
        "ObjectStorePort",
        "SandboxPort",
    ):
        assert hasattr(ports, symbol)
