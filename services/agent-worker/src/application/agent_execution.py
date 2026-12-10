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
from dataclasses import asdict, replace
from typing import Any
from uuid import uuid4

from application.execution import record_model_dispatch, run_with_lease
from application.ports.execution_graph import ExecutionGraphPort, ExecutionGraphResult
from application.ports.execution_repository import (
    CommitStepCommand,
    ExecutionRepositoryPort,
    ExecutionSnapshot,
)
from application.ports.external_tools import ExternalToolsPort
from application.ports.object_store import ObjectStorePort
from application.ports.skill_registry import LoadedSkillPackage, SkillRegistryPort
from application.verification import (
    RULE,
    digest,
    prepare_file_task,
)
from core.batching import CoverageRange, merge_coverage_ranges, split_complete_records
from core.budget import BudgetUsage, StepBudgetPolicy, evaluate_step_budget_exit
from core.capabilities import ExternalToolPermission, SkillBinding, check_external_tool_authorization
from core.execution import (
    CheckEvidence,
    ExecutionOutcome,
    apply_terminal_transition,
    evaluate_completion_gate,
)


class RecoveryError(Exception):
    """账本引用的恢复材料缺失或损坏。"""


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
        batch_threshold_bytes: int = 256 * 1024,
        batch_chunk_bytes: int = 64 * 1024,
    ) -> None:
        """注入业务账本、统一执行图、可选对象存储（无 `files` 模式可为空）、Skill 注册表与外部工具。"""
        self.repository = repository
        self.graph = graph
        self.store = store
        self.skill_registry = skill_registry
        self.external_tools = external_tools
        self.batch_threshold_bytes = batch_threshold_bytes
        self.batch_chunk_bytes = batch_chunk_bytes
        self._holder = uuid4().hex

    async def run_execution(self, execution_id: str) -> None:
        """
        功能：作为触发器统一入口，在租约与心跳监督下加载附件任务上下文并推进执行。
        """
        job = await self.repository.file_job(execution_id) if hasattr(self.repository, "file_job") else None
        keys = job[0] if job is not None else ()
        explicit_rule = job[2] if job is not None else None

        async def execute(execution: ExecutionSnapshot) -> None:
            await self.run(execution, keys, explicit_rule=explicit_rule)

        await run_with_lease(self.repository, self._holder, execution_id, execute)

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

        used = execution.used_model_steps
        artifact_record: dict[str, Any] | None = None
        final_answer: str | None = None
        failure = "模型预算用尽，尚未完成任务"
        input_version: str | None = None
        work_done = False
        result: ExecutionGraphResult | None = None
        recovery: dict[str, Any] | None = None
        evidences: list[CheckEvidence] = []
        required_checks: tuple[str, ...] = ("delivery_present",)

        try:
            # 第零步（C2 机器判定防线）：若上一轮因缺权暂停且本次恢复仍缺该权限，直接保持 paused。
            pause_reason = getattr(execution, "pause_reason", None)
            authorized_tools = getattr(execution, "authorized_tools", ())
            skill_bindings = getattr(execution, "skill_bindings", ())
            dependencies = getattr(execution, "dependencies", ())

            if pause_reason and pause_reason.startswith("缺少外部工具权限："):
                missing_perm_name = pause_reason.split("：", 1)[1].strip()
                if missing_perm_name not in authorized_tools:
                    await self.repository.pause_execution(
                        execution_id=execution.execution_id,
                        expected_epoch=execution.epoch,
                        expected_intent_version=execution.intent_version,
                        used_model_steps=execution.used_model_steps,
                        reason=pause_reason,
                    )
                    return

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
                    and hasattr(self.repository, "file_job")
                ):
                    dep_job = await self.repository.file_job(dep.execution_id)
                    if dep_job and dep_job[1] and dep_job[1].get("object_key"):
                        art_meta = dep_job[1]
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
                artifact_record["checks"] = [
                    dict(name=check.check_name, passed=check.is_passed, detail=check.detail)
                ]
                await self.repository.commit_execution_step(
                    CommitStepCommand(
                        execution.execution_id,
                        execution.epoch,
                        execution.intent_version,
                        used,
                        transition.state,
                        transition.outcome,
                        final_answer=f"已完成大文件分批追加合并与独立核验，共 {evidence['records']} 条记录，产物 result.csv 已可下载。",
                        artifact=artifact_record,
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
                    if checkpoint and checkpoint.get("version") == 2 and checkpoint.get("intent_version") == execution.intent_version:
                        channels = checkpoint["checkpoint"].get("channel_values", {})
                        if channels.get("messages") == messages:
                            messages = channels["messages"]
                    resume = (messages, archive)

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

                invoke_kwargs: dict[str, Any] = {
                    "resume": resume,
                    "save_step": save_step,
                    "persist_checkpoint": persist_checkpoint,
                    "persist_artifacts": self.store is not None,
                }
                if skill_packages:
                    invoke_kwargs["skill_packages"] = skill_packages
                if self.external_tools is not None:
                    invoke_kwargs["external_tools"] = self.external_tools
                    invoke_kwargs["authorize_external_tool"] = authorize_external_tool

                result = await self.graph.invoke(
                    effective_execution, effective_inputs, plan, record_dispatch, begin_tool, finish_tool,
                    **invoke_kwargs,
                )
                used = result.used_model_steps
                if result.paused_reason:
                    await self.repository.pause_execution(
                        execution_id=execution.execution_id,
                        expected_epoch=execution.epoch,
                        expected_intent_version=execution.intent_version,
                        used_model_steps=used,
                        reason=result.paused_reason,
                    )
                    return
                if result.candidate is not None or (result.final_answer and effective_inputs and self.store is not None):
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
                        object_key=object_key,
                        filename="result.csv",
                        content_type="text/csv",
                        **evidence,
                    )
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
                else:
                    evidences = [CheckEvidence("csv_content", False)]
            else:
                answer_text = (result.final_answer or "").strip()
                if result.candidate is not None:
                    cand_bytes = result.candidate
                    cand_sha = digest(cand_bytes)
                    cand_name = result.candidate_filename or "output.bin"
                    cand_ctype = result.candidate_content_type or "application/octet-stream"
                    object_key = recovery["candidate_object"]["key"]
                    artifact_record = {
                        "rule": "general.file_execution.v1",
                        "object_key": object_key,
                        "filename": cand_name,
                        "content_type": cand_ctype,
                        "inputs": list(plan.input_versions),
                        "sha256": cand_sha,
                        "size": len(cand_bytes),
                    }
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
                elif answer_text:
                    if keys:
                        artifact_record = {
                            "rule": "general.file_analysis.v1",
                            "inputs": list(plan.input_versions),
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
        if explicit_rule == RULE:
            completion = evaluate_completion_gate(
                evidences,
                expected_required_checks=("csv_content",),
                expected_input_version=input_version if artifact_record else None,
                expected_rule_version=RULE if artifact_record else None,
                expected_artifact_version=(
                    artifact_record["sha256"] if artifact_record else None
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
        if is_complete and artifact_record is not None:
            artifact_record["checks"] = [
                dict(name=check.check_name, passed=check.is_passed, detail=check.detail)
                for check in evidences
            ]
        await self.repository.commit_execution_step(
            CommitStepCommand(
                execution.execution_id,
                execution.epoch,
                execution.intent_version,
                used,
                transition.state,
                transition.outcome,
                final_answer=final_answer if is_complete else None,
                failure_reason=None if is_complete else failure,
                artifact=artifact_record if is_complete else None,
            )
        )

    async def _store_result(
        self,
        execution: ExecutionSnapshot,
        result: ExecutionGraphResult,
        input_version: str,
        explicit_rule: str | None,
    ) -> dict:
        """将执行图候选字节写入对象存储并构造与当前输入版本绑定的恢复记录。"""
        record = asdict(replace(result, candidate=None))
        record.pop("candidate")
        record["input_version"] = input_version
        if result.candidate is not None:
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

    async def _restore_result(self, record: dict, input_version: str, used: int) -> ExecutionGraphResult:
        """从阶段恢复记录与对象存储重建候选成果，并严格校验输入版本、步数和哈希。"""
        fields = dict(record)
        if fields.pop("input_version") != input_version or fields["used_model_steps"] != used:
            raise RecoveryError("恢复记录与业务账本不一致")
        reference = fields.pop("candidate_object", None)
        if reference is None:
            return ExecutionGraphResult(**fields)
        if self.store is None:
            raise RecoveryError("未配置对象存储，无法读取账本引用的恢复对象")
        try:
            candidate = await self.store.get_bytes(reference["key"])
        except Exception as error:
            raise RecoveryError("无法读取账本引用的文件恢复对象") from error
        if digest(candidate) != reference["sha256"]:
            raise RecoveryError("文件恢复对象哈希校验失败")
        return ExecutionGraphResult(candidate=candidate, **fields)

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
