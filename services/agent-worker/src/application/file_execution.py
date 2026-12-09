"""
模块定位：application 层 —— 文件任务执行与交付编排用例。
核心职责：在数据库短事务之外拉取只读输入、调用 `verification.prepare_file_task` 制定执行计划、
          驱动沙箱文件图产出文本答复或候选字节，经服务侧独立核验与对象存储锁版后，
          再通过 `core/` 门禁原子提交终态、答复与产物清单。
设计边界：不直接操作 Docker/bubblewrap 命令或 MinIO SDK 细节，也不信任模型自述或沙箱脚本退出码。
协作关系：由 `bootstrap/composition.py` 在检测到 `file_job` 时路由驱动（与 `execution.py` 纯对话链路并列）；
          上游输入来自 `ObjectStorePort`，计划与验货委托 `application/verification.py`，终态裁决交由 `core/{execution,budget}.py`。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from application.ports.execution_graph import FileExecutionGraphPort
from application.ports.execution_repository import (
    CommitStepCommand,
    ExecutionRepositoryPort,
    ExecutionSnapshot,
)
from application.ports.object_store import ObjectStorePort
from application.verification import (
    RULE,
    digest,
    prepare_file_task,
)
from core.budget import BudgetUsage, StepBudgetPolicy, evaluate_step_budget_exit
from core.execution import (
    CheckEvidence,
    ExecutionOutcome,
    apply_terminal_transition,
    evaluate_completion_gate,
)


class FileExecutionRunner:
    """串联文件执行图、独立核验与对象存储，最终状态由核心规则裁决并原子提交。"""

    def __init__(
        self,
        repository: ExecutionRepositoryPort,
        store: ObjectStorePort,
        graph: FileExecutionGraphPort,
    ):
        """注入业务账本、对象存储端口与文件执行图。"""
        self.repository = repository
        self.store = store
        self.graph = graph

    async def run(
        self,
        execution: ExecutionSnapshot,
        keys: Sequence[dict[str, str]],
        *,
        explicit_rule: str | None = None,
    ) -> None:
        """
        功能：在事务外执行文件沙箱流程，按计划做独立核验并原子提交终态与答复/产物。
        参数：
            execution: 当前处于 running 状态的执行快照。
            keys: 关联输入对象键（可含原始文件名元数据）。
            explicit_rule: 可选显式规则标识（如来自 `/v1/file-executions`）。
        """
        used = execution.used_model_steps
        artifact_record: dict[str, Any] | None = None
        final_answer: str | None = None
        failure = "模型预算用尽，尚未完成任务"
        input_version: str | None = None
        work_done = False
        evidences: list[CheckEvidence] = []
        required_checks: tuple[str, ...] = ("delivery_present",)

        try:
            # 第一步：从受信对象存储拉取不可变输入，并在干活前确定任务模式与期望条件。
            named_inputs = [
                (item["filename"], await self.store.get_bytes(item["object_key"]))
                for item in keys
            ]
            payloads = [payload for _, payload in named_inputs]
            plan = prepare_file_task(payloads, explicit_rule)
            input_version = digest("".join(plan.input_versions).encode())

            # 第二步：进入沙箱图循环执行读取、脚本或文件生成（全程在数据库短事务外运行）。
            result = await self.graph.invoke(execution, named_inputs, plan)
            used = result.used_model_steps
            if result.failure:
                failure = result.failure

            # 第三步：按任务模式执行沙箱外独立核验并固定版本。
            if explicit_rule == RULE:
                required_checks = ("csv_content",)
                assert plan.verify_candidate is not None
                if result.candidate is not None:
                    evidence = plan.verify_candidate(result.candidate)
                    object_key = execution.execution_id + "/" + evidence["sha256"]
                    await self.store.put_bytes(
                        object_key, result.candidate, content_type="text/csv"
                    )
                    if await self.store.get_bytes(object_key) != result.candidate:
                        raise ValueError("产物回读与核验版本不一致")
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
                # 通用文件任务：支持纯解析文本答复、生成任意产物，或两者兼有。
                answer_text = (result.final_answer or "").strip()
                if result.candidate is not None:
                    cand_bytes = result.candidate
                    cand_sha = digest(cand_bytes)
                    cand_name = result.candidate_filename or "output.bin"
                    cand_ctype = (
                        result.candidate_content_type or "application/octet-stream"
                    )
                    object_key = execution.execution_id + "/" + cand_sha
                    await self.store.put_bytes(
                        object_key, cand_bytes, content_type=cand_ctype
                    )
                    if await self.store.get_bytes(object_key) != cand_bytes:
                        raise ValueError("产物回读与核验版本不一致")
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
        except Exception as error:
            # 外部依赖或解析错误只记录异常类型，避免凭据或上传正文进入日志。
            failure = f"文件任务未交付（{type(error).__name__}）"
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

        decision = evaluate_step_budget_exit(
            StepBudgetPolicy(execution.max_model_steps),
            BudgetUsage(used),
            is_work_done=work_done,
            completion_decision=completion,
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
