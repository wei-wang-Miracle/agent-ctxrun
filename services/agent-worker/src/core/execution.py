"""
模块定位：洋葱架构 core 层 —— 执行状态、请求去重与终态门禁规则。
核心职责：
    1. 定义执行生命周期状态（`running` / `paused` / `ended`）与终态结果（`complete` / `incomplete` / `failed` / `canceled`）及不变量；
    2. 裁决 `complete` 前的必做核验门禁（缺失、失败或版本不一致均拒绝进入 `complete`）；
    3. 裁决控制与创建请求的 `(user_id, request_id)` 幂等重放、冲突拦截与终态门禁顺序。
设计边界：
    本模块仅依赖 Python 标准库与纯值对象，刻意不管数据库事务、HTTP DTO、LangGraph 图状态及沙箱 I/O，
    确保核心裁决规则可以在零外部依赖下毫秒级验证。
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
import hashlib
import json
from typing import Any


class ExecutionState(StrEnum):
    """执行账本与 API 共用的生命周期状态。"""

    RUNNING = "running"
    PAUSED = "paused"
    ENDED = "ended"


class ExecutionOutcome(StrEnum):
    """执行结束后持久化的结果。"""

    COMPLETE = "complete"
    INCOMPLETE = "incomplete"
    FAILED = "failed"
    CANCELED = "canceled"


class CoordinationPhase(StrEnum):
    """描述一个 execution 当前处于意图协调还是业务交付阶段。"""

    NONE = "none"
    PENDING_INTENT = "pending_intent"
    WAITING_HANDOVER = "waiting_handover"
    EXECUTING = "executing"
    COMPLETED_CONTROL = "completed_control"


class CompletionScope(StrEnum):
    """限定本次 execution 需要完成的结果范围。"""

    GOAL_DELIVERY = "goal_delivery"
    STAGE_DELIVERY = "stage_delivery"
    CONTROL_ACTION = "control_action"


class InterventionAction(StrEnum):
    """结构化表示新消息对关联前序执行提出的处理方式。"""

    PAUSE = "pause"
    CANCEL = "cancel"
    STAGE_PAUSE = "stage_pause"
    STAGE_CONTINUE = "stage_continue"
    TAKEOVER_CONTINUE = "takeover_continue"
    TAKEOVER_MODIFY = "takeover_modify"
    CLARIFY = "clarify"
    INDEPENDENT = "independent"


def parse_intervention_action(content: str) -> InterventionAction:
    """解析意图模型的严格 JSON 输出，只接受已定义的介入动作。"""
    try:
        payload = json.loads(content)
    except json.JSONDecodeError as error:
        raise ValueError("意图判定必须返回 JSON 对象") from error
    if not isinstance(payload, dict) or set(payload) != {"action"}:
        raise ValueError("意图判定 JSON 必须只包含 action 字段")
    try:
        return InterventionAction(payload["action"])
    except (TypeError, ValueError) as error:
        raise ValueError("意图判定 action 无效") from error


class ExecutionRuleError(Exception):
    """
    功能：core 层执行规则违规的基础异常。
    作用：为调用方提供统一的领域规则异常基类，便于在上层按业务语义映射为 HTTP 错误码。
    """


class RequestConflictError(ExecutionRuleError):
    """
    功能：请求幂等去重发生内容或目标执行冲突时抛出的异常。
    作用：防止调用方复用同一个 `request_id` 却悄然篡改参数或改投其他执行。
    """


class ExecutionTerminalError(ExecutionRuleError):
    """
    功能：违反不可逆终态门禁或 `complete` 必做检查门禁时抛出的异常。
    作用：守住“已结束执行不能重开”和“未通过必做核验绝不能宣布完成”两条核心底线。
    """


@dataclass(frozen=True, slots=True)
class CheckEvidence:
    """
    功能：表示单条服务侧核验或必做检查的不可变实测证据。
    作用：把“检查项是否通过”以及可选的“输入/规则/成品版本绑定”传递给终态门禁，
          避免仅凭模型口头自述或沙箱脚本退出码放行 `complete`。
    参数：
        check_name: 检查项唯一名称（例如 `"output_readable"`、`"record_count"`）。
        is_passed: 本次独立核验是否通过。
        is_required: 是否为进入 `complete` 的必做检查项，默认为 True。
        detail: 实测说明或失败原因摘要。
        input_version: 可选，本次核验所依据的输入版本号。
        rule_version: 可选，本次核验所依据的规则版本号。
        artifact_version: 可选，本次核验所对应的待交付产物版本号。
    """

    check_name: str
    is_passed: bool
    is_required: bool = True
    detail: str = ""
    input_version: str | None = None
    rule_version: str | None = None
    artifact_version: str | None = None


@dataclass(frozen=True, slots=True)
class CompletionDecision:
    """
    功能：表示 `complete` 门禁裁决结果的不可变值对象。
    作用：明确告知调用方是否允许进入 `complete`，并在被拒时列出缺失项、失败项与版本不匹配项。
    """

    is_allowed: bool
    missing_checks: tuple[str, ...] = ()
    failed_checks: tuple[str, ...] = ()
    version_mismatched_checks: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True, slots=True)
class ExecutionTransitionResult:
    """
    功能：表示终态迁移校验通过后的目标状态与结果。
    作用：保证 `state == ended` 与非空 `outcome` 成对产出，维持状态不变量。
    """

    state: ExecutionState
    outcome: ExecutionOutcome


class DeduplicationStatus(StrEnum):
    """
    功能：表示请求去重规则的四种裁决分支。
    作用：清晰区分首次受理、同号幂等重放、同号异容冲突以及终态拒收。
    """

    NEW_REQUEST = "new_request"
    REPLAY = "replay"
    CONFLICT = "conflict"
    REJECTED_ENDED = "rejected_ended"


@dataclass(frozen=True, slots=True)
class RequestReceipt:
    """
    功能：表示已持久化的请求受理回执记录（纯内存值视图）。
    作用：按 `(user_id, request_id)` 绑定首次受理的目标 `execution_id`、请求内容摘要与原回执载荷，
          作为断线重发时幂等返回和冲突检测的权威依据。
    """

    user_id: str
    request_id: str
    execution_id: str
    payload_digest: str
    receipt_payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DeduplicationDecision:
    """
    功能：表示请求去重规则的裁决输出。
    作用：向上层传递是否首次受理、命中的历史回执或冲突原因。
    """

    status: DeduplicationStatus
    existing_receipt: RequestReceipt | None = None
    reason: str = ""

    def raise_if_conflict(self) -> None:
        """
        功能：若去重裁决为冲突，则抛出 `RequestConflictError`。
        作用：方便上层在需要异常中断的流程中直接触发冲突报错，而无需重复判断状态枚举。
        返回：无返回值；仅在 `status == DeduplicationStatus.CONFLICT` 时抛出异常。
        """
        if self.status is DeduplicationStatus.CONFLICT:
            raise RequestConflictError(self.reason or "请求标识发生冲突")


def validate_state_outcome_invariant(
    state: ExecutionState,
    outcome: ExecutionOutcome | None,
) -> None:
    """
    功能：校验执行状态与终态结果之间的结构不变量。
    作用：强制落实契约要求——未结束的执行 `outcome` 必须为 `None`，已结束的执行必须具备明确 `outcome`。
    参数：
        state: 当前执行状态。
        outcome: 当前终态结果（未结束时应为 `None`）。
    返回：无返回值；不满足不变量时抛出 `ExecutionTerminalError`。
    """
    if state is not ExecutionState.ENDED and outcome is not None:
        raise ExecutionTerminalError("执行尚未结束时，outcome 必须为空")
    if state is ExecutionState.ENDED and outcome is None:
        raise ExecutionTerminalError("执行已进入 ended 状态时，必须提供明确的 outcome")


def evaluate_completion_gate(
    checks: Sequence[CheckEvidence],
    *,
    expected_required_checks: Collection[str] | None = None,
    expected_input_version: str | None = None,
    expected_rule_version: str | None = None,
    expected_artifact_version: str | None = None,
) -> CompletionDecision:
    """
    功能：裁决当前核验证据是否满足进入 `complete` 的全部必做条件。
    作用：作为 `complete` 之前的硬门禁——只要存在必做检查未通过、必做检查项缺失，
          或检查证据绑定的输入/规则/产物版本与预期不一致，一律拒绝放行 `complete`。
    参数：
        checks: 本轮独立核验产生的证据列表。
        expected_required_checks: 可选，干活前预先确定的必做检查项名称集合；若提供，缺失其中任一项均拦截。
        expected_input_version: 可选，期望绑定的输入版本；非空时要求必做检查证据的 `input_version` 一致。
        expected_rule_version: 可选，期望绑定的规则版本；非空时要求必做检查证据的 `rule_version` 一致。
        expected_artifact_version: 可选，期望绑定的产物版本；非空时要求必做检查证据的 `artifact_version` 一致。
    返回：
        CompletionDecision：包含是否放行及缺失项、失败项、版本不匹配项明细的裁决结果。
    """
    required_names = set(expected_required_checks or ())
    present_names: set[str] = set()
    failed_names: list[str] = []
    version_mismatched_names: list[str] = []

    # 第一步：逐条扫描已提交的核验证据，收集失败的必做项与版本不一致项。
    # 说明：即使某个同名检查出现多条记录，只要其中任意一条必做检查失败，就必须拦截完成。
    for evidence in checks:
        present_names.add(evidence.check_name)
        is_mandatory = evidence.is_required or evidence.check_name in required_names
        if not is_mandatory:
            continue

        if not evidence.is_passed:
            failed_names.append(evidence.check_name)
            continue

        if _has_version_mismatch(
            evidence,
            expected_input_version=expected_input_version,
            expected_rule_version=expected_rule_version,
            expected_artifact_version=expected_artifact_version,
        ):
            version_mismatched_names.append(evidence.check_name)

    # 第二步：检查是否存在“干活前约定必做、但交付时根本没跑”的遗漏检查项。
    missing_names = sorted(name for name in required_names if name not in present_names)
    unique_failed = tuple(sorted(set(failed_names)))
    unique_mismatched = tuple(sorted(set(version_mismatched_names)))
    unique_missing = tuple(missing_names)

    if not unique_missing and not unique_failed and not unique_mismatched:
        return CompletionDecision(
            is_allowed=True,
            reason="全部必做核验均已通过且版本一致，允许进入 complete",
        )

    # 第三步：汇总具体拦截原因，便于执行循环决定退回重修或按失败退出。
    reasons: list[str] = []
    if unique_missing:
        reasons.append(f"缺少必做检查项: {', '.join(unique_missing)}")
    if unique_failed:
        reasons.append(f"必做检查未通过: {', '.join(unique_failed)}")
    if unique_mismatched:
        reasons.append(f"检查证据版本不匹配: {', '.join(unique_mismatched)}")

    return CompletionDecision(
        is_allowed=False,
        missing_checks=unique_missing,
        failed_checks=unique_failed,
        version_mismatched_checks=unique_mismatched,
        reason="；".join(reasons),
    )


def _has_version_mismatch(
    evidence: CheckEvidence,
    *,
    expected_input_version: str | None,
    expected_rule_version: str | None,
    expected_artifact_version: str | None,
) -> bool:
    """
    功能：校验单条必做证据的版本绑定是否与当前预期版本一致。
    作用：防止拿上一版输入或旧草稿的核验通过记录，顶替当前版本的交付验收。
    参数：
        evidence: 待核对的检查证据。
        expected_input_version: 期望输入版本（为 None 时跳过该维度检查）。
        expected_rule_version: 期望规则版本（为 None 时跳过该维度检查）。
        expected_artifact_version: 期望产物版本（为 None 时跳过该维度检查）。
    返回：
        bool：若任一已指定的预期版本不匹配则返回 True，否则返回 False。
    """
    if expected_input_version is not None and evidence.input_version != expected_input_version:
        return True
    if expected_rule_version is not None and evidence.rule_version != expected_rule_version:
        return True
    if expected_artifact_version is not None and evidence.artifact_version != expected_artifact_version:
        return True
    return False


def apply_terminal_transition(
    current_state: ExecutionState,
    target_outcome: ExecutionOutcome,
    completion_decision: CompletionDecision | None = None,
) -> ExecutionTransitionResult:
    """
    功能：执行向终态 `ended` 迁移的规则门禁校验。
    作用：
        1. 守住“终态不可逆”门禁，禁止已处于 `ended` 的执行再次修改终态或重新激活；
        2. 守住“无门禁不完成”底线，要求迁移至 `complete` 时必须持有放行的 `CompletionDecision`。
    参数：
        current_state: 执行当前所处的存活状态。
        target_outcome: 期望提交的终态结果（`complete`、`incomplete`、`failed` 或 `canceled`）。
        completion_decision: 目标为 `complete` 时必须传入的门禁裁决结果。
    返回：
        ExecutionTransitionResult：校验通过后的新状态与终态结果。
    """
    if current_state is ExecutionState.ENDED:
        raise ExecutionTerminalError("执行已处于不可逆终态 ended，禁止重复提交或重新拉起")

    if target_outcome is ExecutionOutcome.COMPLETE:
        if completion_decision is None or not completion_decision.is_allowed:
            detail = completion_decision.reason if completion_decision is not None else "未提供必做检查门禁裁决"
            raise ExecutionTerminalError(f"必做检查门禁未通过，拒绝进入 complete：{detail}")

    return ExecutionTransitionResult(
        state=ExecutionState.ENDED,
        outcome=target_outcome,
    )


def canonical_request_digest(payload: Any) -> str:
    """
    功能：对请求核心载荷生成规范化 SHA-256 摘要。
    作用：通过固定键排序和紧凑序列化，消除 JSON 字段顺序或空白符差异带来的误报冲突，
          为 `(user_id, request_id)` 去重提供稳定的内容指纹。
    参数：
        payload: 任意可 JSON 序列化的请求内容（如字典、列表、字符串）。
    返回：
        str：64 位小写十六进制 SHA-256 摘要字符串。
    """
    canonical_json = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def evaluate_request_deduplication(
    *,
    user_id: str,
    request_id: str,
    payload_digest: str,
    existing_receipt: RequestReceipt | None,
    target_execution_id: str | None = None,
    target_execution_state: ExecutionState | None = None,
) -> DeduplicationDecision:
    """
    功能：裁决一条入站请求是首次受理、幂等重放、同号冲突还是终态拒收。
    作用：严格遵守契约顺序——“先查已有回执，再判断执行是否已结束”。
          这样即使执行已进入 `ended`，原请求的断线重发仍能查回原回执，而真正的新请求会被终态门禁拒绝。
    参数：
        user_id: 可信入口传入的归属用户标识。
        request_id: 调用方传入的幂等请求标识。
        payload_digest: 本次请求内容的规范化摘要（通常由 `canonical_request_digest` 生成）。
        existing_receipt: 按 `(user_id, request_id)` 查到的既有回执，未命中时为 `None`。
        target_execution_id: 若为针对已有执行的跟进/控制请求，传入目标 `execution_id`。
        target_execution_state: 若已知目标执行的当前状态，传入用于新请求终态门禁检查。
    返回：
        DeduplicationDecision：包含裁决结果、原回执（重放时）及说明原因。
    """
    if not user_id or not request_id:
        raise ValueError("user_id 与 request_id 均不能为空")

    # 第一步：优先检查 (user_id, request_id) 是否已有持久化回执。
    if existing_receipt is not None:
        # 防御性校验：调用方不应把其他用户或不同 request_id 的记录传入当前用户归属的判定。
        if existing_receipt.user_id != user_id or existing_receipt.request_id != request_id:
            raise ValueError("既有回执的 user_id 或 request_id 与当前请求不匹配")

        # 同号改投到另一个 execution_id 属于非法复用，必须报冲突。
        if target_execution_id is not None and existing_receipt.execution_id != target_execution_id:
            return DeduplicationDecision(
                status=DeduplicationStatus.CONFLICT,
                existing_receipt=existing_receipt,
                reason=(
                    f"request_id={request_id} 已绑定到执行 {existing_receipt.execution_id}，"
                    f"不能改投至 {target_execution_id}"
                ),
            )

        # 同号但请求内容摘要变化，拒绝静默覆盖，明确报冲突。
        if existing_receipt.payload_digest != payload_digest:
            return DeduplicationDecision(
                status=DeduplicationStatus.CONFLICT,
                existing_receipt=existing_receipt,
                reason=f"request_id={request_id} 已被使用，但请求内容与首次受理不一致",
            )

        # 同号且同内容：幂等返回原始回执，保证只应用一次。
        return DeduplicationDecision(
            status=DeduplicationStatus.REPLAY,
            existing_receipt=existing_receipt,
            reason="命中相同 request_id 与相同内容，幂等返回原回执",
        )

    # 第二步：确认不是重发请求后，再检查目标执行是否已进入不可逆终态 ended。
    if target_execution_state is ExecutionState.ENDED:
        return DeduplicationDecision(
            status=DeduplicationStatus.REJECTED_ENDED,
            reason="目标执行已进入不可逆终态 ended，拒绝受理新请求",
        )

    # 第三步：既无历史回执又未触及终态门禁，允许作为新请求受理。
    return DeduplicationDecision(
        status=DeduplicationStatus.NEW_REQUEST,
        reason="首次受理该 request_id",
    )
