"""
模块定位：application 层 —— 统一执行编排用例（AgentExecutionRunner）。
核心职责：驱动全系统唯一的多轮统一执行循环，兼容无附件对话、Skill 授权锁定、C2 受控外部工具、
          C1 大文件分批/跨依赖合并，以及按需隔离沙箱核验与原子终态提交。
设计边界：不直接操作 Docker/bubblewrap 或 MinIO SDK 细节，也不信任模型自述或脚本退出码。
协作关系：由 `bootstrap/composition.py` 装配；通过 `application/execution.py` 领取/监督租约，
          委托 `ExecutionGraphPort` 推进模型与工具循环，并交由 `core/` 完成裁决与门禁提交。
"""

from __future__ import annotations

from collections.abc import Sequence
import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
from typing import Any
from uuid import uuid4

from application.execution import DRAIN_TIMEOUT_SECONDS, record_model_dispatch, run_with_lease
from application.ports.execution_events import ExecutionEventBusPort, ExecutionStreamFrame
from application.ports.execution_graph import ExecutionGraphPort, ExecutionGraphResult
from application.ports.execution_repository import (
    CommitStepCommand,
    ControlAction,
    ExecutionRepositoryPort,
    ExecutionSnapshot,
    StageSnapshot,
)
from application.ports.model import ModelMessage, ModelRole
from application.ports.external_tools import ExternalToolsPort
from application.ports.object_store import ObjectStorePort
from application.ports.skill_registry import LoadedSkillPackage, SkillRegistryPort
from application.ports.tool_registry import RegisteredToolSpec, ToolRegistryPort, ToolUnavailableError
from application.verification import (
    RULE,
    digest,
    prepare_file_task,
)
from core.batching import CoverageRange, merge_coverage_ranges, split_complete_records
from core.budget import BudgetUsage, StepBudgetPolicy, evaluate_step_budget_exit
from core.capabilities import ExternalToolPermission, SkillBinding, check_external_tool_authorization
from core.events import ExecutionEventInput, build_current_report
from core.http_tool_safety import (
    check_registered_tool_authorization,
    parse_registered_tool_token,
)
from core.execution import (
    CheckEvidence,
    ExecutionOutcome,
    ExecutionState,
    InterventionAction,
    apply_terminal_transition,
    evaluate_completion_gate,
    parse_intervention_action,
)


class RecoveryError(Exception):
    """账本引用的恢复材料缺失或损坏。"""


def _format_handover_progress(progress: dict[str, Any] | None, *, max_chars: int = 12000) -> str:
    """将阶段快照里的工作记忆摘要与 handover_messages 格式化为紧凑、按最新优先裁剪的前序分析轨迹。"""
    if not isinstance(progress, dict):
        return ""
    summary_parts: list[str] = []
    compaction_summary = str(progress.get("compaction_summary") or "").strip()
    if compaction_summary:
        summary_parts.append(f"[前序工作记忆摘要]\n{compaction_summary}")
    raw_registry = progress.get("compaction_external_registry")
    if isinstance(raw_registry, list) and raw_registry:
        reg_lines = [
            f"- {item.get('handle', 'out')}: tool={item.get('tool_name', '')}, path={item.get('path', '')}"
            for item in raw_registry
            if isinstance(item, dict) and item.get("path")
        ]
        if reg_lines:
            summary_parts.append("[前序外置文件注册表]\n" + "\n".join(reg_lines))
    raw_messages = progress.get("handover_messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        return "\n\n".join(summary_parts)

    entries: list[str] = []
    for idx, msg in enumerate(raw_messages):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        content = str(msg.get("content") or "").strip()
        if role == "system" or (role == "user" and idx == 0):
            continue
        if role == "assistant":
            parts: list[str] = []
            if content:
                parts.append(content[:1200] + ("..." if len(content) > 1200 else ""))
            tool_calls = msg.get("tool_calls") or []
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("tool_name") or "tool")
                    try:
                        args_str = json.dumps(tc.get("arguments") or {}, ensure_ascii=False)
                    except (TypeError, ValueError):
                        args_str = str(tc.get("arguments") or "")
                    if len(args_str) > 400:
                        args_str = args_str[:400] + "..."
                    parts.append(f"[调用工具] {tname}({args_str})")
            if parts:
                entries.append("[前序助手] " + "\n".join(parts))
        elif role == "tool":
            if len(content) > 1200:
                snippet = content[:800] + "\n...(省略)...\n" + content[-400:]
            else:
                snippet = content
            if snippet:
                entries.append(f"[工具返回] {snippet}")
        elif role == "user" and content:
            entries.append(f"[补充指令] {content[:600]}")

    if not entries:
        return "\n\n".join(summary_parts)

    summary_prefix = "\n\n".join(summary_parts)
    remaining = max(0, max_chars - (len(summary_prefix) + 2 if summary_prefix else 0))
    selected_reversed: list[str] = []
    omitted_older = False
    for entry in reversed(entries):
        cost = len(entry) + 2
        if cost <= remaining or (not selected_reversed and remaining > 0):
            selected_reversed.append(entry[:remaining] if cost > remaining else entry)
            remaining = max(0, remaining - cost)
        else:
            omitted_older = True
            break

    lines = list(reversed(selected_reversed))
    if omitted_older:
        lines.insert(0, "（前序更早步骤已省略，以下保留最近关键进展）")
    if summary_prefix:
        lines.insert(0, summary_prefix)
    if progress.get("has_unconfirmed_gap"):
        lines.append("注意：前序工作区快照超限未完整保存，引用中间结论前须核验。")
    return "\n\n".join(lines)


class AgentExecutionRunner:
    """统一 Agent 执行编排器：覆盖纯对话、外置工具、Skill 与沙箱/分批文件任务的唯一执行循环。"""

    def __init__(
        self,
        repository: ExecutionRepositoryPort,
        graph: ExecutionGraphPort,
        store: ObjectStorePort | None = None,
        *,
        skill_registry: SkillRegistryPort | None = None,
        external_tools: ExternalToolsPort | None = None,
        tool_registry: ToolRegistryPort | None = None,
        http_tool_executor: Any = None,
        model=None,
        intent_timeout_seconds: float = 15.0,
        drain_timeout_seconds: float | None = None,
        yield_to_execution_slot: bool = False,
        batch_threshold_bytes: int = 256 * 1024,
        batch_chunk_bytes: int = 64 * 1024,
        max_stage_artifact_bytes: int | None = None,
        event_bus: ExecutionEventBusPort | None = None,
    ) -> None:
        """注入业务账本、统一执行图、可选对象存储（无 `files` 模式可为空）、Skill 注册表、外部工具与事件总线。"""
        self.repository = repository
        self.graph = graph
        self.store = store
        self.skill_registry = skill_registry
        self.external_tools = external_tools
        self.tool_registry = tool_registry
        self.http_tool_executor = http_tool_executor
        self.model = model or getattr(graph, "model", None)
        self.intent_timeout_seconds = intent_timeout_seconds
        self.drain_timeout_seconds = drain_timeout_seconds
        self.yield_to_execution_slot = yield_to_execution_slot
        self.batch_threshold_bytes = batch_threshold_bytes
        self.batch_chunk_bytes = batch_chunk_bytes
        self.max_stage_artifact_bytes = max_stage_artifact_bytes
        self.event_bus = event_bus
        self._holder = uuid4().hex

    async def _record_event(self, event: ExecutionEventInput) -> dict[str, Any] | None:
        """
        功能：将执行事件写入业务账本并广播到实时事件总线。
        作用：保证落库先于通知，断线重连后始终能通过 `seq` 从数据库完整补拉。
        """
        append_fn = getattr(self.repository, "append_event", None)
        if append_fn is None:
            return None
        saved = await append_fn(event)
        if self.event_bus is not None:
            self.event_bus.publish(
                event.execution_id,
                ExecutionStreamFrame(
                    event="trace_event",
                    data=saved.to_dict(),
                    event_id=saved.seq,
                ),
            )
        return build_current_report(saved) if saved.audience == "user_report" else None

    def _publish_stream_delta(self, execution_id: str, kind: str, step_index: int, delta: str) -> None:
        """通过内存事件总线广播瞬时模型流式增量（不写数据库，避免高频写入阻塞短事务）。"""
        if self.event_bus is None or not delta:
            return
        event_name = "thinking_delta" if kind == "thinking" else "answer_delta"
        self.event_bus.publish(
            execution_id,
            ExecutionStreamFrame(
                event=event_name,
                data={
                    "execution_id": execution_id,
                    "step_index": step_index,
                    "delta": delta,
                },
                event_id=None,
            ),
        )

    def _publish_execution_state(
        self,
        *,
        execution_id: str,
        state: str,
        outcome: str | None,
        used_model_steps: int,
        max_model_steps: int,
        current_report: dict[str, Any] | None = None,
        pause_reason: str | None = None,
        failure_reason: str | None = None,
    ) -> None:
        """向在线 SSE 订阅者推送执行生命周期状态变更帧。"""
        if self.event_bus is None:
            return
        self.event_bus.publish(
            execution_id,
            ExecutionStreamFrame(
                event="execution_state",
                data={
                    "execution_id": execution_id,
                    "state": state,
                    "outcome": outcome,
                    "used_model_steps": used_model_steps,
                    "max_model_steps": max_model_steps,
                    "current_report": current_report,
                    "pause_reason": pause_reason,
                    "failure_reason": failure_reason,
                },
                event_id=None,
            ),
        )

    async def run_execution(self, execution_id: str) -> None:
        """
        功能：作为触发器统一入口，在租约与心跳监督下加载附件任务上下文并推进执行。
        """
        async def execute(execution: ExecutionSnapshot) -> None:
            await self.run(
                execution,
                getattr(execution, "input_files", ()),
                explicit_rule=getattr(execution, "verification_rule", None),
            )

        await run_with_lease(
            self.repository,
            self._holder,
            execution_id,
            execute,
            drain_timeout_seconds=self.drain_timeout_seconds,
        )

    async def run(
        self,
        execution: ExecutionSnapshot,
        keys: Sequence[dict[str, str]] = (),
        *,
        explicit_rule: str | None = None,
    ) -> None:
        """
        功能：在租约监督内推进统一执行循环，完成独立核验并原子提交终态与交付产物。
        """
        if await self.repository.has_unknown_tool_actions(execution.execution_id):
            transition = apply_terminal_transition(execution.state, ExecutionOutcome.FAILED)
            await self.repository.commit_execution_step(
                CommitStepCommand(
                    execution_id=execution.execution_id,
                    expected_epoch=execution.epoch,
                    expected_intent_version=execution.intent_version,
                    used_model_steps=execution.used_model_steps,
                    next_state=transition.state,
                    outcome=transition.outcome,
                    failure_reason="上一次沙箱动作结果未知，无法安全重放",
                )
            )
            return

        context_execution_ids = getattr(execution, "context_execution_ids", ())
        coordination_phase = getattr(execution, "coordination_phase", "none")
        if context_execution_ids and coordination_phase == "pending_intent":
            context_executions = await self.repository.get_context_executions(
                execution.user_id, context_execution_ids,
            )
            if context_executions is None:
                await self._finish_coordination_failure(execution, "关联前序执行不可用")
                return
            if context_executions:
                execution = await self._coordinate_intervention(execution, context_executions)
                if execution is None:
                    return

        used = execution.used_model_steps
        artifact_records: list[dict[str, Any]] = []
        verification_record: dict[str, Any] | None = None
        final_answer: str | None = None
        failure = "模型预算用尽，尚未完成任务"
        input_version: str | None = None
        work_done = False
        result: ExecutionGraphResult | None = None
        recovery: dict[str, Any] | None = None
        evidences: list[CheckEvidence] = []
        required_checks: tuple[str, ...] = ("delivery_present",)

        try:
            skill_bindings = getattr(execution, "skill_bindings", ())
            dependencies = getattr(execution, "dependencies", ())

            # 第零步半（C2 Skill 版本与授权复核）：恢复或接管时严禁静默切换版本。
            skill_packages: list[LoadedSkillPackage] = []
            if skill_bindings:
                if self.skill_registry is None:
                    await self.repository.pause_execution(
                        execution_id=execution.execution_id,
                        expected_epoch=execution.epoch,
                        expected_intent_version=execution.intent_version,
                        used_model_steps=execution.used_model_steps,
                        reason="Skill Hub 未配置或不可用，无法验证已绑定的 Skill 版本",
                    )
                    return
                for raw_binding in skill_bindings:
                    binding = SkillBinding(
                        skill_id=raw_binding["skill_id"],
                        version=raw_binding["version"],
                        sha256=raw_binding.get("sha256", ""),
                        display_name=raw_binding.get("display_name", ""),
                    )
                    try:
                        if binding.sha256:
                            still_valid = await self.skill_registry.verify_locked_binding(
                                user_id=execution.user_id,
                                binding=binding,
                            )
                            if not still_valid:
                                await self.repository.pause_execution(
                                    execution_id=execution.execution_id,
                                    expected_epoch=execution.epoch,
                                    expected_intent_version=execution.intent_version,
                                    used_model_steps=execution.used_model_steps,
                                    reason=f"已锁定的 Skill `{binding.skill_id}@{binding.version}` 已下线或被撤权，请恢复授权或显式指定切换版本",
                                )
                                return
                        loaded = await self.skill_registry.resolve_and_load(
                            user_id=execution.user_id,
                            skill_id=binding.skill_id,
                            version=binding.version,
                        )
                    except Exception:
                        await self.repository.pause_execution(
                            execution_id=execution.execution_id,
                            expected_epoch=execution.epoch,
                            expected_intent_version=execution.intent_version,
                            used_model_steps=execution.used_model_steps,
                            reason=f"Skill `{binding.skill_id}@{binding.version}` 当前不可用、未获授权或校验请求暂时失败",
                        )
                        return
                    skill_packages.append(loaded)

            # 读取前任依赖：先跨全部依赖收集分片并拒绝未核验（verified=False）分片，再执行全局去重合并。
            dep_snapshots = (
                await self.repository.resolve_dependencies(execution.user_id, dependencies)
                if dependencies
                else []
            )
            all_dep_shards: list[CoverageRange] = []
            dep_had_shards: dict[str, bool] = {}
            unverified_counts: dict[str, int] = {}
            for dep in dep_snapshots:
                dep_shards = (
                    await self.repository.list_batch_shards(dep.execution_id)
                    if hasattr(self.repository, "list_batch_shards")
                    else []
                )
                dep_had_shards[dep.execution_id] = bool(dep_shards)
                unverified_count = 0
                for s in dep_shards:
                    cov = CoverageRange(
                        execution_id=s["execution_id"],
                        input_version=s["input_version"],
                        rule_version=s["rule_version"],
                        start_record=s["start_record"],
                        end_record=s["end_record"],
                        is_cumulative=s["is_cumulative"],
                        verified=bool(s["verified"]),
                        object_key=s["object_key"],
                        sha256=s["sha256"],
                        size_bytes=s["size_bytes"],
                    )
                    if not cov.verified:
                        unverified_count += 1
                    all_dep_shards.append(cov)
                unverified_counts[dep.execution_id] = unverified_count

            merged_shards = merge_coverage_ranges(all_dep_shards, only_verified=True)
            inherited_inputs: list[tuple[str, bytes]] = []
            restored_by_dep: dict[str, int] = {}
            for shard in merged_shards:
                if not shard.object_key:
                    continue
                if self.store is None:
                    raise RecoveryError("未配置对象存储，无法恢复依赖分片文件")
                shard_bytes = await self.store.get_bytes(shard.object_key)
                if shard.sha256 and digest(shard_bytes) != shard.sha256:
                    raise RecoveryError(f"依赖执行 {shard.execution_id} 的分片哈希校验失败")
                fname = f"dep_{shard.execution_id[:8]}_r{shard.start_record}_{shard.end_record}.csv"
                inherited_inputs.append((fname, shard_bytes))
                restored_by_dep[shard.execution_id] = restored_by_dep.get(shard.execution_id, 0) + 1

            dep_context_lines: list[str] = []
            for dep in dep_snapshots:
                restored_count = restored_by_dep.get(dep.execution_id, 0)
                dep_artifact_note = ""
                if (
                    not dep_had_shards.get(dep.execution_id, False)
                    and self.store is not None
                    and hasattr(self.repository, "list_artifacts")
                ):
                    dep_artifacts = await self.repository.list_artifacts(dep.execution_id)
                    final_arts = [a for a in dep_artifacts if a.get("artifact_kind") == "final" and a.get("object_key")]
                    art_meta = next((a for a in final_arts if a.get("role") == "primary"), final_arts[0] if final_arts else None)
                    if art_meta is not None:
                        art_bytes = await self.store.get_bytes(art_meta["object_key"])
                        expected_art_sha = art_meta.get("sha256")
                        if expected_art_sha and digest(art_bytes) != expected_art_sha:
                            raise RecoveryError(f"依赖执行 {dep.execution_id} 的产物哈希校验失败")
                        art_name = art_meta.get("filename") or "artifact.bin"
                        mount_name = f"dep_{dep.execution_id[:8]}_{art_name}"
                        inherited_inputs.append((mount_name, art_bytes))
                        dep_artifact_note = f"，已恢复只读成果 `/inputs/{mount_name}`"
                rejected_n = unverified_counts.get(dep.execution_id, 0)
                rejected_note = f"，已拒绝未核验分片={rejected_n}" if rejected_n else ""
                dep_context_lines.append(
                    f"- 依赖 `{dep.execution_id}`（终态 {dep.outcome.value if dep.outcome else 'unknown'}）："
                    f"已恢复已核验分片={restored_count}{rejected_note}{dep_artifact_note}，"
                    f"答复摘要={(dep.final_answer or '')[:300]}"
                )

            effective_execution = (
                replace(
                    execution,
                    goal=(
                        execution.goal
                        + "\n\n前序只读依赖成果（已作为只读文件挂载到 `/inputs/`，不继承前任密钥与权限）：\n"
                        + "\n".join(dep_context_lines)
                    ),
                )
                if dep_context_lines
                else execution
            )
            cumulative_ctx = getattr(execution, "cumulative_context", None) or {}
            inherited_goal = cumulative_ctx.get("goal")
            if (
                getattr(execution, "completion_scope", "goal_delivery") == "goal_delivery"
                and inherited_goal
                and inherited_goal != execution.goal
                and not effective_execution.goal.startswith(inherited_goal)
            ):
                effective_execution = replace(
                    effective_execution,
                    goal=f"{inherited_goal}\n\n本次追加要求：\n{effective_execution.goal}",
                )
            terminal_context = cumulative_ctx.get("terminal_predecessor")
            if terminal_context and terminal_context.get("final_answer"):
                effective_execution = replace(
                    effective_execution,
                    goal=(
                        effective_execution.goal
                        + "\n\n前序执行已结束。服务端记录的终态答复如下，可据此完成本次要求：\n"
                        + terminal_context["final_answer"]
                    ),
                )

            inherited_workspace = b""
            stage_artifact_notes: list[str] = []
            source_snapshot_id = getattr(execution, "source_snapshot_id", None)
            if source_snapshot_id:
                source_snapshot = await self.repository.get_stage_snapshot(source_snapshot_id)
                if source_snapshot is None:
                    raise RecoveryError("关联阶段快照不存在")
                if source_snapshot.workspace_object_key:
                    if self.store is None:
                        raise RecoveryError("未配置对象存储，无法恢复关联工作区")
                    inherited_workspace = await self.store.get_bytes(source_snapshot.workspace_object_key)
                    if digest(inherited_workspace) != source_snapshot.workspace_sha256:
                        raise RecoveryError("关联工作区快照哈希校验失败")
                inherited_inputs.extend(await self._load_snapshot_inputs(source_snapshot))
                stage_loaded, stage_notes = await self._load_snapshot_artifacts(source_snapshot)
                inherited_inputs.extend(stage_loaded)
                stage_artifact_notes.extend(stage_notes)
                if stage_artifact_notes:
                    effective_execution = replace(
                        effective_execution,
                        goal=(
                            effective_execution.goal
                            + "\n\n前序阶段参考文件（已只读挂载到 `/inputs/`，引用前可按需复核；"
                            "面向用户答复时请用自然业务语言，不要输出内部路径、MD5 或核验标记）：\n"
                            + "\n".join(stage_artifact_notes)
                        ),
                    )
                progress_digest = _format_handover_progress(getattr(source_snapshot, "progress", None))
                if progress_digest:
                    used_steps = (getattr(source_snapshot, "progress", None) or {}).get("used_model_steps")
                    steps_note = f"共完成 {used_steps} 步；" if isinstance(used_steps, int) else ""
                    if getattr(execution, "completion_scope", "goal_delivery") == "stage_delivery":
                        goal_prefix = f"前序原始目标：{inherited_goal}\n" if inherited_goal else ""
                        progress_section = (
                            f"{goal_prefix}"
                            f"前序执行已完成的阶段分析轨迹（服务端快照固化，{steps_note}"
                            "请优先基于以下已获结论与 /work/ 已有文件直接汇总交付，无需从零重跑已完成步骤）：\n"
                            f"{progress_digest}"
                        )
                    else:
                        progress_section = (
                            f"前序执行已完成的分析轨迹（服务端快照固化，{steps_note}"
                            "/work/ 工作区已继承，请直接基于已有进展继续推进，避免重复执行已完成步骤）：\n"
                            f"{progress_digest}"
                        )
                    effective_execution = replace(
                        effective_execution,
                        goal=f"{effective_execution.goal}\n\n{progress_section}",
                    )

            recovery = await self.repository.get_file_recovery(execution)
            if await self.repository.requires_previous_workspace(execution):
                raise RecoveryError("上一次沙箱写入已结束，但工作目录缺少恢复记录")

            if keys and self.store is None:
                raise RecoveryError("未配置对象存储，无法读取关联输入文件")

            # 第一步：拉取不可变输入；达到分批阈值或已有分片时走 C1 增量分片主链路。
            named_inputs = (
                [
                    (item["filename"], await self.store.get_bytes(item["object_key"]))
                    for item in keys
                ]
                if keys and self.store is not None
                else []
            )
            payloads = [payload for _, payload in named_inputs]
            plan = prepare_file_task(payloads, explicit_rule)
            input_version = digest("".join(plan.input_versions).encode())
            effective_inputs = [*named_inputs, *inherited_inputs]

            existing_batch_shards = (
                await self.repository.list_batch_shards(execution.execution_id)
                if hasattr(self.repository, "list_batch_shards")
                else []
            )
            total_input_bytes = sum(len(payload) for payload in payloads)
            if explicit_rule == RULE and payloads and (
                total_input_bytes >= self.batch_threshold_bytes or bool(existing_batch_shards)
            ):
                if self.store is None:
                    raise RecoveryError("未配置对象存储，无法执行分批任务")
                batch_outcome = await self.run_batched_csv_append(
                    execution,
                    payloads,
                    max_batch_bytes=self.batch_chunk_bytes,
                )
                final_bytes = batch_outcome["final_bytes"]
                evidence = batch_outcome["evidence"]
                final_sha = digest(final_bytes)
                result_key = f"{execution.execution_id}/{final_sha}"
                await self.store.put_bytes(result_key, final_bytes, content_type="text/csv")
                if digest(await self.store.get_bytes(result_key)) != final_sha:
                    raise RecoveryError("分批交付结果上传校验失败")
                artifact_record = dict(
                    artifact_id="result",
                    artifact_kind="final",
                    role="primary",
                    object_key=result_key,
                    filename="result.csv",
                    content_type="text/csv",
                    **evidence,
                )
                check = CheckEvidence(
                    "csv_content",
                    True,
                    detail=f"分批处理与流式拼装独立核验通过，共 {evidence['records']} 条记录（复用 {batch_outcome['reused_batches']} 批）",
                    input_version=input_version,
                    rule_version=RULE,
                    artifact_version=final_sha,
                )
                completion = evaluate_completion_gate(
                    [check],
                    expected_required_checks=("csv_content",),
                    expected_input_version=input_version,
                    expected_rule_version=RULE,
                    expected_artifact_version=final_sha,
                )
                transition = apply_terminal_transition(execution.state, ExecutionOutcome.COMPLETE, completion)
                verification_record = {
                    "rule_version": RULE,
                    "input_versions": list(evidence.get("inputs", ())),
                    "artifact_version": final_sha,
                    "records": evidence.get("records"),
                    "checks": [dict(name=check.check_name, passed=check.is_passed, detail=check.detail)],
                }
                await self.repository.commit_execution_step(
                    CommitStepCommand(
                        execution.execution_id,
                        execution.epoch,
                        execution.intent_version,
                        used,
                        transition.state,
                        transition.outcome,
                        final_answer=f"已完成大文件分批追加合并与独立核验，共 {evidence['records']} 条记录，产物 result.csv 已可下载。",
                        artifacts=(artifact_record,),
                        verification=verification_record,
                    )
                )
                return

            # 第二步：进入统一图循环执行模型调用、外部工具或沙箱工具（全程在数据库短事务外运行）。
            async def record_dispatch(used_steps: int) -> bool:
                return await record_model_dispatch(self.repository, execution, used_steps)

            async def begin_tool(action_id: str, tool: str) -> bool:
                return await self.repository.begin_tool_action(execution, action_id, tool)

            async def finish_tool(action_id: str, exit_code: int) -> None:
                await self.repository.finish_tool_action(execution, action_id, exit_code)

            async def save_step(messages: list[dict], archive: bytes) -> bool:
                record: dict[str, Any] = {
                    "input_version": input_version,
                    "messages": messages,
                }
                if archive and self.store is not None:
                    checksum = digest(archive)
                    key = f"{execution.execution_id}/workspace/{checksum}"
                    await self.store.put_bytes(key, archive)
                    if digest(await self.store.get_bytes(key)) != checksum:
                        raise RecoveryError("工作目录快照上传校验失败")
                    record["workspace"] = {"key": key, "sha256": checksum}
                return await self.repository.save_file_recovery(execution, record)

            async def persist_checkpoint(snapshot: dict) -> None:
                await self.repository.save_file_graph_checkpoint(execution, snapshot)

            if recovery is not None and "messages" not in recovery:
                used = execution.used_model_steps
                result = await self._restore_result(recovery, input_version, used)
            else:
                resume = None
                resume_compaction_state: dict[str, Any] | None = None
                if recovery is not None:
                    if recovery["input_version"] != input_version:
                        raise RecoveryError("工作目录快照与当前输入不一致")
                    archive = b""
                    reference = recovery.get("workspace")
                    if reference is not None:
                        if self.store is None:
                            raise RecoveryError("未配置对象存储，无法读取账本引用的工作目录快照")
                        try:
                            archive = await self.store.get_bytes(reference["key"])
                        except Exception as error:
                            raise RecoveryError("无法读取账本引用的工作目录快照") from error
                        if digest(archive) != reference["sha256"]:
                            raise RecoveryError("工作目录快照哈希校验失败")
                    checkpoint = await self.repository.get_file_graph_checkpoint(execution.execution_id)
                    messages = recovery["messages"]
                    # 原因：PAUSE -> RESUME 或写确认恢复会递增 intent_version 但保留 recovery_record；
                    # 凡改变目标/规则的 CORRECT/SUPPLEMENT 已通过 _clear_file_recovery 清空 recovery，
                    # 因此在 recovery 有效且消息列表完全一致时，允许沿用 <= intent_version 的同脉络检查点。
                    cp_intent = checkpoint.get("intent_version") if isinstance(checkpoint, dict) else None
                    if (
                        checkpoint
                        and checkpoint.get("version") == 2
                        and isinstance(cp_intent, int)
                        and cp_intent <= execution.intent_version
                    ):
                        channels = checkpoint["checkpoint"].get("channel_values", {})
                        if channels.get("messages") == messages:
                            messages = channels["messages"]
                            if isinstance(channels.get("compaction_state"), dict):
                                resume_compaction_state = channels["compaction_state"]
                    resume = (messages, archive)

                # 处理已消费但尚未执行的写操作确认（批准前必须实时二次复核；拒绝则零请求注入回执）
                confirmed_ops = getattr(execution, "confirmed_operations", {}) or {}
                unhandled_confirmations = [
                    (op_id, dict(entry))
                    for op_id, entry in confirmed_ops.items()
                    if not entry.get("handled", False)
                ]
                if unhandled_confirmations:
                    injected_msgs: list[dict[str, Any]] = []
                    for op_id, entry in unhandled_confirmations:
                        decision = entry.get("decision")
                        tool_id = str(entry.get("tool_id") or "")
                        tool_name = str(entry.get("tool_name") or tool_id)
                        if decision == "approved":
                            if self.tool_registry is None or self.http_tool_executor is None:
                                await self.repository.pause_execution(
                                    execution_id=execution.execution_id,
                                    expected_epoch=execution.epoch,
                                    expected_intent_version=execution.intent_version,
                                    used_model_steps=execution.used_model_steps,
                                    reason="当前 Worker 未配置 Tool Registry 或 HTTP 执行器",
                                )
                                return
                            active_tokens = frozenset(getattr(execution, "authorized_tools", ()))
                            try:
                                latest_spec = await self.tool_registry.load_runtime_tool(
                                    user_id=execution.user_id,
                                    tool_id=tool_id,
                                )
                                auth_decision = check_registered_tool_authorization(
                                    tool_id,
                                    active_tokens,
                                    is_tool_active=(latest_spec.status == "active"),
                                    has_registry_access=True,
                                )
                            except ToolUnavailableError as exc:
                                auth_decision = check_registered_tool_authorization(
                                    tool_id,
                                    active_tokens,
                                    is_tool_active=False,
                                    has_registry_access=False,
                                )
                                if exc.status_code == 410:
                                    auth_decision = check_registered_tool_authorization(
                                        tool_id,
                                        active_tokens,
                                        is_tool_active=False,
                                        has_registry_access=True,
                                    )
                            if not auth_decision.is_allowed:
                                # 二次复核失败时立即作废本次批准，禁止后续工具恢复后在无重新确认下静默执行
                                if hasattr(self.repository, "mark_confirmation_handled"):
                                    await self.repository.mark_confirmation_handled(
                                        execution_id=execution.execution_id,
                                        operation_id=op_id,
                                        handled_status="blocked_on_recheck",
                                    )
                                await self.repository.pause_execution(
                                    execution_id=execution.execution_id,
                                    expected_epoch=execution.epoch,
                                    expected_intent_version=execution.intent_version,
                                    used_model_steps=execution.used_model_steps,
                                    reason=auth_decision.reason or f"二次复核未通过：{tool_id}",
                                )
                                return
                            if hasattr(self.repository, "mark_confirmation_handled"):
                                await self.repository.mark_confirmation_handled(
                                    execution_id=execution.execution_id,
                                    operation_id=op_id,
                                    handled_status="executed",
                                )
                            exec_res = await self.http_tool_executor.execute(
                                latest_spec,
                                dict(entry.get("arguments") or {}),
                                operation_id=op_id,
                            )
                            body_text = exec_res.payload or exec_res.error_message
                            if len(body_text) > 12000:
                                body_text = (
                                    body_text[:4800]
                                    + f"\n...（响应共 {len(body_text)} 字符，已截断中间内容）...\n"
                                    + body_text[-4800:]
                                )
                            status_tag = "成功" if exec_res.ok else f"失败（{exec_res.error_kind.value if exec_res.error_kind else 'error'}）"
                            injected_msgs.append(
                                {
                                    "role": "user",
                                    "content": f"[已批准并执行写操作 {tool_name}（operation_id={op_id}，结果={status_tag}）]\n{body_text}",
                                    "tool_calls": [],
                                    "tool_call_id": None,
                                    "name": None,
                                }
                            )
                        else:
                            if hasattr(self.repository, "mark_confirmation_handled"):
                                await self.repository.mark_confirmation_handled(
                                    execution_id=execution.execution_id,
                                    operation_id=op_id,
                                    handled_status="rejected",
                                )
                            injected_msgs.append(
                                {
                                    "role": "user",
                                    "content": f"[用户已拒绝写操作 {tool_name}（operation_id={op_id}），请不要重试该操作，直接向用户说明已取消。]",
                                    "tool_calls": [],
                                    "tool_call_id": None,
                                    "name": None,
                                }
                            )
                    if injected_msgs:
                        base_msgs, base_arch = resume if resume is not None else ([], b"")
                        resume = (list(base_msgs) + injected_msgs, base_arch)

                # 动态装配已授权的已注册 HTTP Tool
                registered_tools: list[RegisteredToolSpec] = []
                if self.tool_registry is not None:
                    seen_tool_ids: set[str] = set()
                    for tok in getattr(execution, "authorized_tools", ()):
                        tid = parse_registered_tool_token(tok)
                        if not tid or tid in seen_tool_ids:
                            continue
                        seen_tool_ids.add(tid)
                        try:
                            spec = await self.tool_registry.load_runtime_tool(
                                user_id=execution.user_id,
                                tool_id=tid,
                            )
                            if spec.status == "active":
                                registered_tools.append(spec)
                        except ToolUnavailableError:
                            continue

                async def authorize_registered_tool(
                    tool_id: str,
                ) -> tuple[bool, RegisteredToolSpec | None, str]:
                    """派发已注册 Tool 前实时核对会话授权与 Skill Hub 最新状态。"""
                    if self.tool_registry is None:
                        return False, None, "当前 Worker 未配置 Tool Registry"
                    latest = await self.repository.get_execution_for_worker(execution.execution_id)
                    if latest is None:
                        return False, None, "执行不存在"
                    active_tokens = frozenset(latest.authorized_tools)
                    try:
                        spec = await self.tool_registry.load_runtime_tool(
                            user_id=latest.user_id,
                            tool_id=tool_id,
                        )
                    except ToolUnavailableError as exc:
                        if exc.status_code == 410:
                            dec = check_registered_tool_authorization(
                                tool_id, active_tokens, is_tool_active=False, has_registry_access=True
                            )
                        else:
                            dec = check_registered_tool_authorization(
                                tool_id, active_tokens, is_tool_active=False, has_registry_access=False
                            )
                        return False, None, dec.reason or str(exc)
                    dec = check_registered_tool_authorization(
                        tool_id,
                        active_tokens,
                        is_tool_active=(spec.status == "active"),
                        has_registry_access=True,
                    )
                    return dec.is_allowed, (spec if dec.is_allowed else None), dec.reason

                async def execute_registered_tool(
                    spec: RegisteredToolSpec,
                    arguments: dict[str, Any],
                    action_id: str,
                ):
                    return await self.http_tool_executor.execute(
                        spec,
                        arguments,
                        operation_id=action_id,
                    )

                async def authorize_external_tool(permission: ExternalToolPermission) -> bool:
                    """派发外部工具前在短事务实时读取最新授权状态，确保暂停期间撤权立刻生效。"""
                    latest = await self.repository.get_execution_for_worker(execution.execution_id)
                    if latest is None:
                        return False
                    active_perms = frozenset(
                        ExternalToolPermission(name)
                        for name in latest.authorized_tools
                        if name in ExternalToolPermission._value2member_map_
                    )
                    return check_external_tool_authorization(permission, active_perms).is_allowed

                async def check_interrupt() -> str | None:
                    """轮询账本判断当前执行是否仅挂可逆屏障驻留、需拍照或应停机交接。"""
                    latest = await self.repository.get_execution_for_worker(execution.execution_id)
                    if latest is None or latest.epoch != execution.epoch:
                        return "control"
                    if latest.pending_control is not None:
                        return "control"
                    handover = getattr(latest, "handover_command", None)
                    if handover is not None:
                        if handover.get("target_state") == "running":
                            return "keep_running_snapshot"
                        return "handover"
                    barrier_by = getattr(latest, "barrier_by_execution_id", None)
                    if barrier_by is not None:
                        return "park"
                    return None

                async def on_keep_running_snapshot(
                    snap_msgs: tuple[dict, ...],
                    archive: bytes | None,
                    artifacts: tuple[dict, ...],
                    overflow: bool,
                ) -> None:
                    """A5 不停机拍照：在热沙箱内固化只读阶段快照并解除前序屏障后继续运行。"""
                    await self._persist_snapshot_payload(
                        execution,
                        handover_messages=snap_msgs,
                        workspace_archive=archive,
                        stage_artifacts=artifacts,
                        workspace_overflow=overflow,
                        used_model_steps=execution.used_model_steps,
                        force_keep_running=True,
                    )

                invoke_kwargs: dict[str, Any] = {
                    "resume": resume or (([], inherited_workspace) if inherited_workspace else None),
                    "save_step": save_step,
                    "persist_checkpoint": persist_checkpoint,
                    "persist_artifacts": self.store is not None,
                }
                if resume_compaction_state is not None:
                    invoke_kwargs["resume_compaction_state"] = resume_compaction_state
                if hasattr(self.repository, "get_execution_for_worker"):
                    invoke_kwargs["check_interrupt"] = check_interrupt
                    invoke_kwargs["on_keep_running_snapshot"] = on_keep_running_snapshot
                if skill_packages:
                    invoke_kwargs["skill_packages"] = skill_packages
                if self.external_tools is not None:
                    invoke_kwargs["external_tools"] = self.external_tools
                    invoke_kwargs["authorize_external_tool"] = authorize_external_tool
                if registered_tools:
                    invoke_kwargs["registered_tools"] = tuple(registered_tools)
                    invoke_kwargs["authorize_registered_tool"] = authorize_registered_tool
                    if self.http_tool_executor is not None:
                        invoke_kwargs["execute_registered_tool"] = execute_registered_tool
                if hasattr(self.repository, "append_event"):
                    async def _emit_graph_event(event: ExecutionEventInput) -> None:
                        await self._record_event(event)

                    invoke_kwargs["emit_event"] = _emit_graph_event
                if self.event_bus is not None:
                    invoke_kwargs["emit_stream_delta"] = (
                        lambda kind, step_idx, delta: self._publish_stream_delta(
                            execution.execution_id, kind, step_idx, delta
                        )
                    )
                    invoke_kwargs["should_stream_model"] = (
                        lambda: self.event_bus.has_subscribers(execution.execution_id)
                        if self.event_bus is not None
                        else False
                    )

                result = await self.graph.invoke(
                    effective_execution, effective_inputs, plan, record_dispatch, begin_tool, finish_tool,
                    **invoke_kwargs,
                )
                used = result.used_model_steps
                if result.handover_requested:
                    await self._persist_handover_snapshot(execution, result)
                    return
                if getattr(execution, "completion_scope", "goal_delivery") == "stage_delivery":
                    terminal = (getattr(execution, "cumulative_context", None) or {}).get("terminal_predecessor")
                    terminal_is_trusted = bool(
                        terminal
                        and terminal.get("outcome") in {"complete", "incomplete"}
                        and terminal.get("final_answer")
                    )
                    if not getattr(execution, "source_snapshot_id", None) and not terminal_is_trusted:
                        raise RecoveryError("阶段交付缺少服务端确认的前序快照或终态结果")
                    evidences.append(CheckEvidence("stage_snapshot_bound", True, detail="阶段交付已绑定固定快照或终态依据"))
                if result.paused_reason:
                    await self.repository.pause_execution(
                        execution_id=execution.execution_id,
                        expected_epoch=execution.epoch,
                        expected_intent_version=execution.intent_version,
                        used_model_steps=used,
                        reason=result.paused_reason,
                        pending_confirmation=getattr(result, "pending_confirmation", None),
                    )
                    latest_report = (
                        await self.repository.get_latest_user_report(execution.execution_id)
                        if hasattr(self.repository, "get_latest_user_report")
                        else None
                    )
                    self._publish_execution_state(
                        execution_id=execution.execution_id,
                        state=ExecutionState.PAUSED.value,
                        outcome=None,
                        used_model_steps=used,
                        max_model_steps=execution.max_model_steps,
                        current_report=latest_report,
                        pause_reason=result.paused_reason,
                    )
                    return
                if result.candidate is not None or result.delivered_artifacts or (result.final_answer and effective_inputs and self.store is not None):
                    record = await self._store_result(execution, result, input_version, explicit_rule)
                    recovery = record
                    if not await self.repository.save_file_recovery(execution, record):
                        return
            if result.failure:
                failure = result.failure

            # 第三步：按任务模式执行沙箱外独立核验并固定版本。
            if explicit_rule == RULE:
                required_checks = ("csv_content",)
                assert plan.verify_candidate is not None
                if result.candidate is not None:
                    evidence = plan.verify_candidate(result.candidate)
                    object_key = recovery["candidate_object"]["key"]
                    artifact_record = dict(
                        artifact_id="result",
                        artifact_kind="final",
                        role="primary",
                        object_key=object_key,
                        filename="result.csv",
                        content_type="text/csv",
                        **evidence,
                    )
                    artifact_records = [artifact_record]
                    final_answer = (
                        result.final_answer
                        or f"已完成 CSV 追加合并与服务侧独立核验，共 {evidence['records']} 条记录，产物 result.csv 已可下载。"
                    )
                    work_done = True
                    evidences = [
                        CheckEvidence(
                            "csv_content",
                            True,
                            detail=f"表头、记录顺序与内容一致，共 {evidence['records']} 条记录",
                            input_version=input_version,
                            rule_version=RULE,
                            artifact_version=artifact_record["sha256"],
                        )
                    ]
                    verification_record = {
                        "rule_version": RULE,
                        "input_versions": list(evidence.get("inputs", ())),
                        "artifact_version": artifact_record["sha256"],
                        "records": evidence.get("records"),
                        "checks": [dict(name=evidences[0].check_name, passed=evidences[0].is_passed, detail=evidences[0].detail)],
                    }
                else:
                    evidences = [CheckEvidence("csv_content", False)]
            else:
                answer_text = (result.final_answer or "").strip()
                delivered_list = list(getattr(result, "delivered_artifacts", ()) or ())
                if delivered_list:
                    stored_objs = (recovery or {}).get("delivered_objects") or []
                    first_primary_idx = next(
                        (i for i, item in enumerate(delivered_list) if item.get("role", "primary") == "primary"),
                        0,
                    )
                    extra_idx = 1
                    for idx, item in enumerate(delivered_list):
                        content_bytes = item["content"]
                        item_sha = digest(content_bytes)
                        obj_meta = stored_objs[idx] if idx < len(stored_objs) else {}
                        object_key = obj_meta.get("key") or f"{execution.execution_id}/{item_sha}"
                        art_id = "result" if idx == first_primary_idx else f"artifact_{extra_idx}"
                        if idx != first_primary_idx:
                            extra_idx += 1
                        artifact_records.append({
                            "artifact_id": art_id,
                            "artifact_kind": "final",
                            "role": item.get("role", "primary"),
                            "description": item.get("description"),
                            "object_key": object_key,
                            "filename": item.get("filename") or "output.bin",
                            "path": item.get("path"),
                            "content_type": item.get("content_type") or "application/octet-stream",
                            "size_bytes": len(content_bytes),
                            "sha256": item_sha,
                            "is_verified": True,
                            "sort_order": 0 if idx == first_primary_idx else idx + 1,
                        })
                    primary_rec = next((a for a in artifact_records if a["artifact_id"] == "result"), artifact_records[0])
                    final_answer = (
                        answer_text
                        or f"已完成文件处理并生成交付产物 {primary_rec['filename']}（{primary_rec['size_bytes']} B）。"
                    )
                    work_done = True
                    evidences = [
                        CheckEvidence("delivery_present", True),
                        CheckEvidence(
                            "artifact_integrity",
                            True,
                            detail=f"产物 {primary_rec['filename']} 回读与候选字节一致",
                        ),
                    ]
                    required_checks = ("delivery_present", "artifact_integrity")
                    verification_record = {
                        "rule_version": "general.file_execution.v1",
                        "input_versions": list(plan.input_versions),
                        "artifact_version": primary_rec["sha256"],
                    }
                elif result.candidate is not None:
                    cand_bytes = result.candidate
                    cand_sha = digest(cand_bytes)
                    cand_name = result.candidate_filename or "output.bin"
                    cand_ctype = result.candidate_content_type or "application/octet-stream"
                    object_key = recovery["candidate_object"]["key"]
                    artifact_records = [{
                        "artifact_id": "result",
                        "artifact_kind": "final",
                        "role": "primary",
                        "object_key": object_key,
                        "filename": cand_name,
                        "content_type": cand_ctype,
                        "size_bytes": len(cand_bytes),
                        "sha256": cand_sha,
                        "is_verified": True,
                        "sort_order": 0,
                    }]
                    final_answer = (
                        answer_text
                        or f"已完成文件处理并生成交付产物 {cand_name}（{len(cand_bytes)} B）。"
                    )
                    work_done = True
                    evidences = [
                        CheckEvidence("delivery_present", True),
                        CheckEvidence(
                            "artifact_integrity",
                            True,
                            detail=f"产物 {cand_name} 回读与候选字节一致",
                        ),
                    ]
                    required_checks = ("delivery_present", "artifact_integrity")
                    verification_record = {
                        "rule_version": "general.file_execution.v1",
                        "input_versions": list(plan.input_versions),
                        "artifact_version": cand_sha,
                    }
                elif answer_text:
                    if keys:
                        verification_record = {
                            "rule_version": "general.file_analysis.v1",
                            "input_versions": list(plan.input_versions),
                        }
                    final_answer = answer_text
                    work_done = True
                    evidences = [
                        CheckEvidence(
                            "delivery_present", True, detail="执行返回了非空文本答复"
                        )
                    ]
                    required_checks = ("delivery_present",)
                else:
                    evidences = [CheckEvidence("delivery_present", False)]
                    required_checks = ("delivery_present",)
        except RecoveryError as error:
            failure = str(error)
            evidences = [CheckEvidence(required_checks[0], False)]
            work_done = False
        except Exception as error:
            failure = f"任务执行未交付（{type(error).__name__}）"
            evidences = [CheckEvidence(required_checks[0], False)]
            work_done = False

        # 第四步：经 core 层完成门禁与预算出口裁决，并原子提交终态。
        if getattr(execution, "completion_scope", "goal_delivery") == "stage_delivery" and not any(
            e.check_name == "stage_snapshot_bound" for e in evidences
        ):
            terminal = (getattr(execution, "cumulative_context", None) or {}).get("terminal_predecessor")
            bound = bool(getattr(execution, "source_snapshot_id", None) or (terminal and terminal.get("final_answer")))
            evidences.append(CheckEvidence("stage_snapshot_bound", bound, detail="阶段快照绑定核验"))
            if "stage_snapshot_bound" not in required_checks:
                required_checks = (*required_checks, "stage_snapshot_bound")

        if explicit_rule == RULE:
            primary_art = artifact_records[0] if artifact_records else None
            completion = evaluate_completion_gate(
                evidences,
                expected_required_checks=("csv_content",),
                expected_input_version=input_version if primary_art else None,
                expected_rule_version=RULE if primary_art else None,
                expected_artifact_version=(
                    primary_art["sha256"] if primary_art else None
                ),
            )
        else:
            completion = evaluate_completion_gate(
                evidences,
                expected_required_checks=required_checks,
            )

        # 回查最新恢复记录，确保最后一步保存的工作区快照也能作为可接续依据。
        latest_recovery = recovery
        if not (isinstance(latest_recovery, dict) and "workspace" in latest_recovery):
            latest_recovery = await self.repository.get_file_recovery(execution)
        has_resumable_state = bool(
            await self.repository.list_batch_shards(execution.execution_id)
            if hasattr(self.repository, "list_batch_shards")
            else False
        )
        if not has_resumable_state and isinstance(latest_recovery, dict) and "workspace" in latest_recovery:
            has_resumable_state = True

        decision = evaluate_step_budget_exit(
            StepBudgetPolicy(execution.max_model_steps),
            BudgetUsage(used),
            is_work_done=work_done,
            completion_decision=completion,
            allow_incomplete=(
                bool(result.can_continue_via_dependencies) and has_resumable_state
                if result is not None
                else False
            ),
        )
        outcome = decision.outcome or ExecutionOutcome.FAILED
        transition = apply_terminal_transition(execution.state, outcome, completion)
        is_complete = transition.outcome is ExecutionOutcome.COMPLETE
        if is_complete and verification_record is not None:
            verification_record["checks"] = [
                dict(name=check.check_name, passed=check.is_passed, detail=check.detail)
                for check in evidences
            ]
        if transition.outcome is ExecutionOutcome.INCOMPLETE and self.store is not None and isinstance(latest_recovery, dict):
            workspace_ref = latest_recovery.get("workspace")
            if workspace_ref:
                budget_snapshot = StageSnapshot(
                    snapshot_id=f"snap_{uuid4().hex}",
                    execution_id=execution.execution_id,
                    epoch=execution.epoch,
                    intent_version=execution.intent_version,
                    trigger_reason="budget_incomplete",
                    input_files=tuple(dict(item) for item in keys if item.get("object_key")),
                    workspace_object_key=workspace_ref.get("key"),
                    workspace_sha256=workspace_ref.get("sha256"),
                    workspace_size_bytes=None,
                    stage_artifacts=(),
                    progress={"used_model_steps": used, "has_unconfirmed_gap": False},
                    created_at=datetime.now(timezone.utc),
                )
                await self.repository.commit_stage_snapshot_and_handover(
                    budget_snapshot,
                    None,
                    None,
                    None,
                    expected_intent_version=execution.intent_version,
                )
        if evidences:
            passed_count = sum(1 for item in evidences if item.is_passed)
            await self._record_event(
                ExecutionEventInput(
                    execution_id=execution.execution_id,
                    step_index=used,
                    audience="trace",
                    event_type="verification_finished",
                    phase="verifying",
                    status="succeeded" if passed_count == len(evidences) else "failed",
                    title=f"独立核验完成（{passed_count}/{len(evidences)} 项通过）",
                    payload={
                        "passed": passed_count == len(evidences),
                        "passed_count": passed_count,
                        "total_count": len(evidences),
                    },
                )
            )
        if is_complete and artifact_records:
            for item in artifact_records:
                await self._record_event(
                    ExecutionEventInput(
                        execution_id=execution.execution_id,
                        step_index=used,
                        audience="trace",
                        event_type="artifact_published",
                        phase="done",
                        status="succeeded",
                        title=f"已发布交付产物：{item.get('filename', 'artifact')}",
                        payload={
                            "artifact_id": item.get("artifact_id"),
                            "filename": item.get("filename"),
                            "role": item.get("role", "primary"),
                            "size_bytes": item.get("size_bytes", 0),
                        },
                    )
                )
        commit_outcome = await self.repository.commit_execution_step(
            CommitStepCommand(
                execution.execution_id,
                execution.epoch,
                execution.intent_version,
                used,
                transition.state,
                transition.outcome,
                final_answer=final_answer if is_complete else None,
                failure_reason=None if is_complete else failure,
                artifacts=tuple(artifact_records) if is_complete else (),
                verification=verification_record if is_complete else None,
            )
        )
        if getattr(commit_outcome, "status", None) and commit_outcome.status.value == "committed":
            end_title_map = {
                ExecutionOutcome.COMPLETE: "已完成任务并整理答复",
                ExecutionOutcome.INCOMPLETE: "已达到步数上限，保留当前阶段进展",
                ExecutionOutcome.CANCELED: "任务已按指令取消",
                ExecutionOutcome.FAILED: "任务未能通过核验或执行受阻",
            }
            end_phase = "done" if is_complete else ("failed" if transition.outcome in (ExecutionOutcome.FAILED, ExecutionOutcome.CANCELED) else "paused")
            end_status = "succeeded" if is_complete else ("failed" if transition.outcome in (ExecutionOutcome.FAILED, ExecutionOutcome.CANCELED) else "paused")
            end_report = await self._record_event(
                ExecutionEventInput(
                    execution_id=execution.execution_id,
                    step_index=used,
                    audience="user_report",
                    event_type="execution_ended",
                    phase=end_phase,
                    status=end_status,
                    title=end_title_map.get(transition.outcome, "执行已结束"),
                    detail=None if is_complete else failure,
                    payload={"outcome": transition.outcome.value if transition.outcome else None, "used_model_steps": used},
                )
            )
            self._publish_execution_state(
                execution_id=execution.execution_id,
                state=transition.state.value,
                outcome=transition.outcome.value if transition.outcome else None,
                used_model_steps=used,
                max_model_steps=execution.max_model_steps,
                current_report=end_report,
                failure_reason=None if is_complete else failure,
            )

    async def _store_result(
        self,
        execution: ExecutionSnapshot,
        result: ExecutionGraphResult,
        input_version: str,
        explicit_rule: str | None,
    ) -> dict:
        """将执行图候选字节写入对象存储并构造与当前输入版本绑定的恢复记录。"""
        record = asdict(replace(result, candidate=None, delivered_artifacts=()))
        record.pop("candidate")
        record.pop("delivered_artifacts", None)
        record["input_version"] = input_version
        if result.delivered_artifacts:
            if self.store is None:
                raise RecoveryError("未配置对象存储，无法持久化交付产物")
            delivered_objects: list[dict[str, Any]] = []
            for item in result.delivered_artifacts:
                payload = item["content"]
                checksum = digest(payload)
                key = f"{execution.execution_id}/{checksum}"
                ctype = item.get("content_type") or "application/octet-stream"
                await self.store.put_bytes(key, payload, content_type=ctype)
                if digest(await self.store.get_bytes(key)) != checksum:
                    raise RecoveryError("恢复对象上传校验失败")
                delivered_objects.append({
                    "key": key,
                    "sha256": checksum,
                    "filename": item.get("filename"),
                    "path": item.get("path"),
                    "content_type": ctype,
                    "role": item.get("role", "primary"),
                    "description": item.get("description"),
                })
            record["delivered_objects"] = delivered_objects
        elif result.candidate is not None:
            if self.store is None:
                raise RecoveryError("未配置对象存储，无法持久化交付产物")
            checksum = digest(result.candidate)
            key = f"{execution.execution_id}/{checksum}"
            content_type = (
                "text/csv" if explicit_rule == RULE
                else result.candidate_content_type or "application/octet-stream"
            )
            await self.store.put_bytes(key, result.candidate, content_type=content_type)
            if digest(await self.store.get_bytes(key)) != checksum:
                raise RecoveryError("恢复对象上传校验失败")
            record["candidate_object"] = {"key": key, "sha256": checksum}
        return record

    async def _collect_predecessor_inputs(self, target) -> list[dict[str, Any]]:
        """从前序累计上下文、最新阶段快照与执行输入汇总去重后的原始输入附件。"""
        by_key: dict[str, dict[str, Any]] = {}
        for item in (getattr(target, "cumulative_context", None) or {}).get("input_files", ()):
            if isinstance(item, dict) and item.get("object_key"):
                by_key[item["object_key"]] = dict(item)
        if getattr(target, "latest_snapshot_id", None):
            snap = await self.repository.get_stage_snapshot(target.latest_snapshot_id)
            if snap is not None:
                for item in snap.input_files:
                    if isinstance(item, dict) and item.get("object_key"):
                        by_key[item["object_key"]] = dict(item)
        for item in getattr(target, "input_files", ()) or ():
            if isinstance(item, dict) and item.get("object_key"):
                by_key[item["object_key"]] = dict(item)
        return list(by_key.values())

    async def _coordinate_intervention(self, execution, predecessors):
        """判定本条消息如何处理关联前序，并原子固化协调裁决。"""
        active = [item for item in predecessors if item.state is not ExecutionState.ENDED or item.outcome is ExecutionOutcome.INCOMPLETE]
        target = active[-1] if active else predecessors[-1]
        action = self._fast_intervention_action(execution.goal, target)
        used = execution.used_model_steps

        # 机器可判定阻塞短路（Spec §5.2）：锁定 Skill 下线时，仅发「继续」保持前序 paused 零步返回。
        if action is InterventionAction.TAKEOVER_CONTINUE and target.state is ExecutionState.PAUSED and target.pause_reason:
            reason = target.pause_reason
            still_blocked = False
            if reason.startswith("已锁定的 Skill"):
                still_blocked = not getattr(execution, "skill_bindings", ())
            if still_blocked:
                expected = self._predecessor_versions(predecessors)
                await self.repository.set_coordination_decision(
                    execution.execution_id, execution.epoch, execution.intent_version,
                    expected, "completed_control", "control_action", None, {}, target.latest_snapshot_id,
                )
                await self._commit_control_delivery(execution, used, reason, target_id=target.execution_id)
                return None

        if action is None:
            if self.model is None:
                await self._abort_coordination(execution, predecessors, used, "意图判定模型不可用")
                return None
            prompt = (
                "将用户本条消息分类为对关联前序执行的处理动作。只输出严格 JSON {\"action\":\"...\"}。\n"
                "action 只能是以下 8 种之一：\n"
                "- pause：仅暂停前序执行，不要求现在汇报结果。\n"
                "- cancel：取消/终止前序执行。\n"
                "- stage_pause：仅要求查看/汇总当前已分析出的阶段性结果，不要求继续完成全部原目标"
                "（若前序在运行则暂停并交付阶段结果；若前序已暂停则保持暂停并交付阶段结果）。\n"
                "- stage_continue：明确要求先给出阶段性结果，并且同时/接着继续推进完成剩余原目标。\n"
                "- takeover_continue：要求继续完成前序未完任务，无实质规则修改。\n"
                "- takeover_modify：修改、追加或纠正前序任务的目标、范围或规则并接棒完成。\n"
                "- clarify：前序语义不明确或有风险，需先暂停并向用户澄清。\n"
                "- independent：与前序任务无关的全新问题，互不干扰。\n"
                f"当前消息：{execution.goal}\n前序目标：{target.goal}\n"
                f"前序状态：{target.state.value}/{target.outcome.value if target.outcome else 'null'}\n"
                f"最新阶段快照摘要：{target.latest_snapshot_id or '无'}"
            )
            last_error: Exception | None = None
            for _ in range(2):
                try:
                    turn = await asyncio.wait_for(
                        self.model.generate([ModelMessage(ModelRole.USER, prompt)]),
                        timeout=self.intent_timeout_seconds,
                    )
                    used += 1
                    action = parse_intervention_action(turn.content)
                    break
                except Exception as error:
                    last_error = error
                    action = None
            if action is None:
                await self._abort_coordination(execution, predecessors, used, f"意图判定失败（{type(last_error).__name__ if last_error else 'Unknown'}）")
                return None

        # 二次复核前序最新状态，防止模型推理窗口内前序已完成或已被其他人接棒。
        latest_predecessors = await self.repository.get_context_executions(
            execution.user_id, execution.context_execution_ids,
        )
        if latest_predecessors is None:
            await self._abort_coordination(execution, predecessors, used, "关联前序状态不可用")
            return None
        predecessors = latest_predecessors
        target = next((item for item in predecessors if item.execution_id == target.execution_id), predecessors[-1])
        expected = self._predecessor_versions(predecessors)

        phase = "waiting_handover"
        scope = "goal_delivery"
        command = None
        target_snapshot_id = target.latest_snapshot_id
        inherited_files = await self._collect_predecessor_inputs(target)
        cumulative: dict[str, Any] = {
            "goal": target.goal,
            "input_files": inherited_files,
            "predecessor_ids": list(execution.context_execution_ids),
        }
        if target.state is ExecutionState.ENDED:
            cumulative["terminal_predecessor"] = {
                "execution_id": target.execution_id,
                "outcome": target.outcome.value if target.outcome else None,
                "final_answer": target.final_answer,
            }

        if action is InterventionAction.INDEPENDENT:
            phase = "executing"
            scope = "goal_delivery"
            command = None
            cumulative = {}
            target_snapshot_id = None
        elif action is InterventionAction.PAUSE:
            scope = "control_action"
            if target.state is ExecutionState.RUNNING:
                command = dict(target_execution_id=target.execution_id, action="pause", target_state="paused")
            else:
                phase = "completed_control"
        elif action is InterventionAction.CANCEL:
            scope = "control_action"
            if target.state is not ExecutionState.ENDED:
                command = dict(target_execution_id=target.execution_id, action="cancel", target_state="ended_canceled")
            else:
                phase = "completed_control"
        elif action is InterventionAction.CLARIFY:
            scope = "control_action"
            if target.state is ExecutionState.RUNNING:
                command = dict(target_execution_id=target.execution_id, action="clarify", target_state="paused")
            else:
                phase = "completed_control"
        elif action in (InterventionAction.STAGE_PAUSE, InterventionAction.STAGE_CONTINUE):
            if target.state is ExecutionState.ENDED:
                scope = "stage_delivery"
                phase = "executing"
            elif action is InterventionAction.STAGE_PAUSE:
                scope = "stage_delivery"
                if target.state is ExecutionState.RUNNING:
                    command = dict(target_execution_id=target.execution_id, action="stage_pause", target_state="paused")
                else:
                    phase = "executing"
            elif target.state is ExecutionState.RUNNING:
                scope = "stage_delivery"
                command = dict(target_execution_id=target.execution_id, action="keep_running_snapshot", target_state="running")
            else:
                # 已 paused 前序要求同时继续：升级为接棒继续目标并附带阶段成果。
                scope = "goal_delivery"
                command = dict(target_execution_id=target.execution_id, action="takeover_continue", target_state="ended_incomplete")
                phase = "executing"
        else:
            # TAKEOVER_CONTINUE / TAKEOVER_MODIFY
            scope = "goal_delivery"
            if target.state is ExecutionState.ENDED:
                phase = "executing"
            elif target.state is ExecutionState.PAUSED:
                command = dict(target_execution_id=target.execution_id, action=action.value, target_state="ended_incomplete")
                phase = "executing"
            else:
                command = dict(target_execution_id=target.execution_id, action=action.value, target_state="ended_incomplete")
                phase = "waiting_handover"

        persisted = await self.repository.set_coordination_decision(
            execution.execution_id, execution.epoch, execution.intent_version,
            expected, phase, scope, command, cumulative, target_snapshot_id,
        )
        if not persisted:
            await self._abort_coordination(execution, predecessors, used, "关联前序状态已变化，请重试本次介入")
            return None

        # 需要等待 RUNNING 前序交出快照的情况
        if command is not None and target.state is ExecutionState.RUNNING:
            snapshot = await self._wait_for_handover(target, target_snapshot_id)
            if snapshot is None:
                current_target = await self.repository.get_execution_for_worker(target.execution_id)
                if current_target is None or current_target.state is not ExecutionState.ENDED:
                    await self._abort_coordination(execution, predecessors, used, "前序未返回可验证的交接快照")
                    return None
                target = current_target
                target_snapshot_id = target.latest_snapshot_id
                cumulative["terminal_predecessor"] = {
                    "execution_id": target.execution_id,
                    "outcome": target.outcome.value if target.outcome else None,
                    "final_answer": target.final_answer,
                }
            else:
                target_snapshot_id = snapshot.snapshot_id
            latest_predecessors = await self.repository.get_context_executions(
                execution.user_id, execution.context_execution_ids,
            )
            if latest_predecessors is None:
                await self._abort_coordination(execution, predecessors, used, "交接后前序状态不可用")
                return None
            predecessors = latest_predecessors
            target = next((item for item in predecessors if item.execution_id == target.execution_id), target)
            expected = self._predecessor_versions(predecessors)
            next_phase = "completed_control" if scope == "control_action" else "executing"
            if not await self.repository.set_coordination_decision(
                execution.execution_id, execution.epoch, execution.intent_version,
                expected, next_phase, scope, None, cumulative, target_snapshot_id,
            ):
                await self._abort_coordination(execution, predecessors, used, "交接回执提交时前序状态已变化")
                return None

        if scope == "control_action":
            if action is InterventionAction.PAUSE:
                if target.state is ExecutionState.PAUSED:
                    answer = "目标任务已暂停，阶段快照已保存。"
                elif target.state is ExecutionState.ENDED:
                    answer = f"目标任务已结束，当前状态为 {target.outcome.value if target.outcome else 'unknown'}。"
                else:
                    answer = "目标任务已处于暂停状态。"
            elif action is InterventionAction.CANCEL:
                answer = (
                    "目标任务已取消，阶段快照已保存。"
                    if target.outcome is ExecutionOutcome.CANCELED
                    else f"目标任务已结束，当前状态为 {target.outcome.value if target.outcome else 'unknown'}。"
                )
            else:
                answer = "需要澄清后才能安全继续。"
            await self._commit_control_delivery(execution, used, answer, target_id=target.execution_id)
            return None

        if self.yield_to_execution_slot:
            # 协调阶段完成，先记录协调所耗步数并让渡协调槽位，由触发器切入业务槽位重新领取运行。
            committed = await self.repository.commit_execution_step(
                CommitStepCommand(
                    execution.execution_id,
                    execution.epoch,
                    execution.intent_version,
                    used,
                    ExecutionState.RUNNING,
                )
            )
            if committed.status.value != "committed":
                return None
            return None

        if action is InterventionAction.INDEPENDENT:
            return replace(
                execution,
                coordination_phase="executing",
                completion_scope="goal_delivery",
                used_model_steps=used,
                source_snapshot_id=None,
                cumulative_context={},
            )

        if scope == "stage_delivery":
            return replace(
                execution,
                used_model_steps=used,
                coordination_phase="executing",
                completion_scope=scope,
                source_snapshot_id=target_snapshot_id,
                cumulative_context=cumulative,
            )
        return replace(
            execution,
            goal=f"{target.goal}\n\n本次追加要求：\n{execution.goal}",
            used_model_steps=used,
            coordination_phase="executing",
            completion_scope="goal_delivery",
            source_snapshot_id=target_snapshot_id,
            cumulative_context=cumulative,
        )

    @staticmethod
    def _predecessor_versions(predecessors):
        return tuple(
            (item.execution_id, item.state.value, item.outcome.value if item.outcome else None, item.intent_version)
            for item in predecessors
        )

    async def _wait_for_handover(self, target, previous_snapshot_id):
        """在一次排空宽限期内等待前序在安全停点提交阶段快照。"""
        drain_window = self.drain_timeout_seconds if self.drain_timeout_seconds is not None else DRAIN_TIMEOUT_SECONDS
        deadline = asyncio.get_running_loop().time() + drain_window
        while asyncio.get_running_loop().time() < deadline:
            current = await self.repository.get_execution_for_worker(target.execution_id)
            if current is None:
                return None
            snapshot_id = current.latest_snapshot_id
            if snapshot_id and snapshot_id != previous_snapshot_id:
                return await self.repository.get_stage_snapshot(snapshot_id)
            if current.state is ExecutionState.ENDED:
                return None
            await asyncio.sleep(min(0.1, max(0, deadline - asyncio.get_running_loop().time())))
        return None

    @staticmethod
    def _fast_intervention_action(goal: str, target) -> InterventionAction | None:
        normalized = "".join(goal.lower().split())
        normalized = normalized.strip("，。！？,.!?;；:：、")
        if normalized in {"暂停", "暂停一下", "先停一下", "pause"}:
            return InterventionAction.PAUSE
        if normalized in {"取消", "停止", "别跑了", "cancel", "stop"}:
            return InterventionAction.CANCEL
        if normalized in {"继续", "继续执行", "接着跑", "resume", "continue"}:
            return InterventionAction.TAKEOVER_CONTINUE
        return None

    async def _finish_coordination_failure(self, execution, reason: str) -> None:
        await self.repository.set_coordination_decision(
            execution.execution_id, execution.epoch, execution.intent_version, (),
            "completed_control", "control_action", None, {}, None,
        )
        await self.repository.commit_execution_step(CommitStepCommand(
            execution.execution_id, execution.epoch, execution.intent_version,
            execution.used_model_steps, ExecutionState.ENDED, ExecutionOutcome.FAILED,
            failure_reason=reason,
        ))

    async def _abort_coordination(self, execution, predecessors, used: int, reason: str) -> None:
        expected = tuple(
            (item.execution_id, item.state.value, item.outcome.value if item.outcome else None, item.intent_version)
            for item in predecessors
        )
        await self.repository.set_coordination_decision(
            execution.execution_id, execution.epoch, execution.intent_version, expected,
            "completed_control", "control_action", None, {}, None,
        )
        await self.repository.commit_execution_step(CommitStepCommand(
            execution.execution_id, execution.epoch, execution.intent_version,
            used, ExecutionState.ENDED, ExecutionOutcome.FAILED,
            failure_reason=reason,
        ))

    async def _commit_control_delivery(
        self, execution, used: int, answer: str, *, target_id: str | None = None
    ) -> None:
        """经服务侧完成门禁核验控制结果后，原子提交 control_action 终态。"""
        control_applied = bool(answer.strip())
        if target_id:
            target = await self.repository.get_execution_for_worker(target_id)
            control_applied = target is not None and target.state in (ExecutionState.PAUSED, ExecutionState.ENDED)
        checks = [
            CheckEvidence("control_applied", control_applied, detail="前序控制目标状态已落库确认"),
            CheckEvidence("delivery_present", bool(answer.strip()), detail="已生成控制回执说明"),
        ]
        completion = evaluate_completion_gate(
            checks, expected_required_checks=("control_applied", "delivery_present"),
        )
        transition = apply_terminal_transition(
            execution.state,
            ExecutionOutcome.COMPLETE if completion.is_allowed else ExecutionOutcome.FAILED,
            completion if completion.is_allowed else None,
        )
        await self.repository.commit_execution_step(CommitStepCommand(
            execution.execution_id, execution.epoch, execution.intent_version,
            used, transition.state, transition.outcome,
            final_answer=answer if transition.outcome is ExecutionOutcome.COMPLETE else None,
            failure_reason=None if transition.outcome is ExecutionOutcome.COMPLETE else completion.reason,
        ))

    async def _persist_handover_snapshot(self, execution, result) -> None:
        await self._persist_snapshot_payload(
            execution,
            handover_messages=result.handover_messages,
            workspace_archive=result.workspace_archive,
            stage_artifacts=result.stage_artifacts,
            workspace_overflow=getattr(result, "workspace_overflow", False),
            used_model_steps=result.used_model_steps,
            force_keep_running=False,
            handover_compaction_state=getattr(result, "handover_compaction_state", None),
        )

    async def _persist_snapshot_payload(
        self,
        execution,
        *,
        handover_messages: tuple[dict, ...],
        workspace_archive: bytes | None,
        stage_artifacts: tuple[dict, ...],
        workspace_overflow: bool,
        used_model_steps: int,
        force_keep_running: bool,
        handover_compaction_state: dict[str, Any] | None = None,
    ) -> None:
        latest = await self.repository.get_execution_for_worker(execution.execution_id)
        if latest is None:
            raise RecoveryError("阶段交接目标已不可用")
        command = getattr(latest, "handover_command", None)
        pending_control = getattr(latest, "pending_control", None)
        if command is None and pending_control is None:
            raise RecoveryError("阶段交接目标已不可用")

        # 若只是按钮控制且没有任何工作区或阶段文件且未配置对象存储，直接交由 _supervise apply_control 收口即可。
        if command is None and pending_control is not None and self.store is None and not workspace_archive and not stage_artifacts:
            return

        workspace_key = None
        workspace_sha = None
        workspace_size = None
        if workspace_archive:
            if self.store is None:
                raise RecoveryError("未配置对象存储，无法保存阶段工作区")
            workspace_sha = digest(workspace_archive)
            workspace_key = f"{execution.execution_id}/stage/{workspace_sha}"
            await self.store.put_bytes(workspace_key, workspace_archive, "application/gzip")
            if digest(await self.store.get_bytes(workspace_key)) != workspace_sha:
                raise RecoveryError("阶段工作区上传校验失败")
            workspace_size = len(workspace_archive)

        artifacts = []
        for artifact in stage_artifacts:
            payload = artifact.get("content")
            if not isinstance(payload, bytes) or self.store is None:
                continue
            if self.max_stage_artifact_bytes is not None and len(payload) > self.max_stage_artifact_bytes:
                continue
            checksum = digest(payload)
            key = f"{execution.execution_id}/stage/{checksum}"
            await self.store.put_bytes(key, payload, artifact.get("content_type", "application/octet-stream"))
            if digest(await self.store.get_bytes(key)) != checksum:
                raise RecoveryError("阶段产物上传校验失败")
            artifacts.append({k: v for k, v in {
                "object_key": key, "sha256": checksum, "size_bytes": len(payload),
                "filename": artifact.get("filename"), "path": artifact.get("path"),
                "content_type": artifact.get("content_type"), "is_verified": False,
            }.items() if v is not None})

        input_files = tuple(await self._collect_predecessor_inputs(latest))
        trigger_reason = (
            command.get("action", "intervention")
            if command is not None
            else f"button_{pending_control.value}"
        )
        progress_payload: dict[str, Any] = {
            "handover_messages": list(handover_messages),
            "used_model_steps": used_model_steps,
            "has_unconfirmed_gap": bool(workspace_overflow),
        }
        if isinstance(handover_compaction_state, dict):
            summary_text = str(handover_compaction_state.get("summary_text") or "").strip()
            if summary_text:
                progress_payload["compaction_summary"] = summary_text
            registry = handover_compaction_state.get("external_registry")
            if isinstance(registry, list) and registry:
                progress_payload["compaction_external_registry"] = list(registry)
        snapshot = StageSnapshot(
            snapshot_id=f"snap_{uuid4().hex}",
            execution_id=execution.execution_id,
            epoch=execution.epoch,
            intent_version=execution.intent_version,
            trigger_reason=trigger_reason,
            input_files=input_files,
            workspace_object_key=workspace_key,
            workspace_sha256=workspace_sha,
            workspace_size_bytes=workspace_size,
            stage_artifacts=tuple(artifacts),
            progress=progress_payload,
            created_at=datetime.now(timezone.utc),
        )

        if force_keep_running or (command is not None and command.get("target_state") == "running"):
            target_state = None
            outcome = None
            successor = None
        elif command is not None:
            target_state = {
                "paused": ExecutionState.PAUSED,
                "ended_incomplete": ExecutionState.ENDED,
                "ended_canceled": ExecutionState.ENDED,
            }.get(command.get("target_state"), ExecutionState.ENDED)
            outcome = {
                "ended_incomplete": ExecutionOutcome.INCOMPLETE,
                "ended_canceled": ExecutionOutcome.CANCELED,
            }.get(command.get("target_state"))
            successor = command.get("by_execution_id") if target_state is ExecutionState.ENDED else None
        else:
            # 显式 /controls 按钮控制：先写入不可变阶段快照，随后由 _supervise 调用 apply_control 更新最终状态与回执。
            target_state = None
            outcome = None
            successor = None

        if not await self.repository.commit_stage_snapshot_and_handover(
            snapshot, target_state, outcome, successor, expected_intent_version=execution.intent_version,
        ):
            raise RecoveryError("阶段快照提交时前序状态已变化")

    async def _load_snapshot_inputs(self, snapshot):
        loaded, _ = await self._load_snapshot_objects(snapshot.input_files, "关联输入", prefix="")
        return loaded

    async def _load_snapshot_artifacts(self, snapshot):
        return await self._load_snapshot_objects(snapshot.stage_artifacts, "关联阶段产物", prefix="stage_")

    async def _load_snapshot_objects(self, objects, label, *, prefix: str = ""):
        loaded = []
        notes = []
        for item in objects:
            if not item.get("object_key"):
                continue
            if self.store is None:
                raise RecoveryError("未配置对象存储，无法读取关联阶段对象")
            payload = await self.store.get_bytes(item["object_key"])
            if item.get("sha256") and digest(payload) != item["sha256"]:
                raise RecoveryError(f"{label}哈希校验失败")
            raw_name = item.get("filename") or item["object_key"].rsplit("/", 1)[-1]
            mount_name = f"{prefix}{raw_name}" if prefix else raw_name
            loaded.append((mount_name, payload))
            if prefix:
                notes.append(f"- `/inputs/{mount_name}`（{len(payload)} B）")
        return loaded, notes

    async def _restore_result(self, record: dict, input_version: str, used: int) -> ExecutionGraphResult:
        """从阶段恢复记录与对象存储重建候选成果，并严格校验输入版本、步数和哈希。"""
        fields = dict(record)
        if fields.pop("input_version") != input_version or fields["used_model_steps"] != used:
            raise RecoveryError("恢复记录与业务账本不一致")
        reference = fields.pop("candidate_object", None)
        delivered_refs = fields.pop("delivered_objects", None)
        delivered_items: list[dict] = []
        if delivered_refs:
            if self.store is None:
                raise RecoveryError("未配置对象存储，无法读取账本引用的恢复对象")
            for ref in delivered_refs:
                try:
                    payload = await self.store.get_bytes(ref["key"])
                except Exception as error:
                    raise RecoveryError("无法读取账本引用的文件恢复对象") from error
                if digest(payload) != ref["sha256"]:
                    raise RecoveryError("文件恢复对象哈希校验失败")
                delivered_items.append({
                    "path": ref.get("path"),
                    "filename": ref.get("filename"),
                    "content": payload,
                    "content_type": ref.get("content_type"),
                    "role": ref.get("role", "primary"),
                    "description": ref.get("description"),
                })
        candidate = None
        if reference is not None:
            if self.store is None:
                raise RecoveryError("未配置对象存储，无法读取账本引用的恢复对象")
            try:
                candidate = await self.store.get_bytes(reference["key"])
            except Exception as error:
                raise RecoveryError("无法读取账本引用的文件恢复对象") from error
            if digest(candidate) != reference["sha256"]:
                raise RecoveryError("文件恢复对象哈希校验失败")
        elif delivered_items:
            primary_item = next((i for i in delivered_items if i.get("role") == "primary"), delivered_items[0])
            candidate = primary_item["content"]
        return ExecutionGraphResult(candidate=candidate, delivered_artifacts=tuple(delivered_items), **fields)

    async def run_batched_csv_append(
        self,
        execution: ExecutionSnapshot,
        raw_inputs: Sequence[bytes],
        *,
        max_batch_bytes: int,
        per_batch_hook=None,
    ) -> dict[str, Any]:
        """
        功能：按完整记录切分大 CSV 并执行“增量分片持久化 + 冷恢复断点复用”。
        作用：每批仅上传本批新增分片字节并登记 `exec_batch_shards`，冷恢复跳过已登记分片、绝不重传历史批次，
              全部批次确认后流式读回分片拼接为最终文件并通过服务侧独立核验。
        返回：
            dict：包含 `uploaded_bytes_by_batch`（每批新增上传字节数）、`reused_batches`（复用批数）及 `final_bytes`。
        """
        if self.store is None:
            raise RecoveryError("未配置对象存储，无法执行分批任务")
        plan = prepare_file_task(list(raw_inputs), RULE)
        input_version = digest("".join(plan.input_versions).encode())

        all_batches = []
        offset = 0
        for raw in raw_inputs:
            slices = split_complete_records(raw, max_batch_bytes=max_batch_bytes, has_header=True)
            for s in slices:
                all_batches.append((len(all_batches), offset + s.start_record, offset + s.end_record, s.header_bytes, s.payload))
            if slices:
                offset += slices[-1].end_record

        existing_shards = {
            item["batch_index"]: item
            for item in await self.repository.list_batch_shards(execution.execution_id)
            if item["input_version"] == input_version and item["rule_version"] == RULE
        }
        uploaded_bytes_by_batch: list[int] = []
        reused_batches = 0

        for batch_index, start_rec, end_rec, header_bytes, payload in all_batches:
            if batch_index in existing_shards:
                reused_batches += 1
                uploaded_bytes_by_batch.append(0)
                continue
            shard_bytes = (header_bytes + payload) if batch_index == 0 else payload
            shard_sha = digest(shard_bytes)
            object_key = f"{execution.execution_id}/shards/{batch_index:06d}/{shard_sha}"
            await self.store.put_bytes(object_key, shard_bytes, content_type="text/csv")
            if digest(await self.store.get_bytes(object_key)) != shard_sha:
                raise RecoveryError(f"批次 {batch_index} 分片上传校验失败")
            await self.repository.save_batch_shard(
                {
                    "execution_id": execution.execution_id,
                    "batch_index": batch_index,
                    "input_version": input_version,
                    "rule_version": RULE,
                    "start_record": start_rec,
                    "end_record": end_rec,
                    "is_cumulative": False,
                    "object_key": object_key,
                    "sha256": shard_sha,
                    "size_bytes": len(shard_bytes),
                    "verified": True,
                }
            )
            uploaded_bytes_by_batch.append(len(shard_bytes))
            if per_batch_hook is not None:
                await per_batch_hook(batch_index)

        shards = sorted(await self.repository.list_batch_shards(execution.execution_id), key=lambda s: s["batch_index"])
        parts: list[bytes] = []
        for shard in shards:
            part = await self.store.get_bytes(shard["object_key"])
            if digest(part) != shard["sha256"]:
                raise RecoveryError(f"分片 {shard['batch_index']} 读取哈希校验失败")
            parts.append(part)
        final_bytes = b"".join(parts)
        assert plan.verify_candidate is not None
        evidence = plan.verify_candidate(final_bytes)
        return {
            "uploaded_bytes_by_batch": uploaded_bytes_by_batch,
            "reused_batches": reused_batches,
            "final_bytes": final_bytes,
            "evidence": evidence,
        }
