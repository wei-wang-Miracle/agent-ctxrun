"""
模块定位：application 层 —— 控制面受理用例。
核心职责：按可信用户归属创建执行（纯对话或带输入文件作业）、绑定幂等回执、触发后台运行并读取执行状态。
设计边界：不依赖 HTTP、ORM 或具体触发机制，也不直接执行模型推理或文件核验。
协作关系：由 `adapters/inbound/{api,files}.py` 调用；创建时通过 `ExecutionRepositoryPort` 与 `core.execution`
          完成幂等去重落库，仅在非重放时调用 `ExecutionTriggerPort.trigger` 唤醒 `composition.py` 装配的执行流。
"""

from __future__ import annotations

from uuid import uuid4

from application.ports.execution_repository import (
    ControlCommand,
    ControlReceipt,
    CreateExecutionCommand,
    CreateExecutionResult,
    ExecutionRepositoryPort,
    ExecutionSnapshot,
)
from application.ports.trigger import ExecutionTriggerPort
from core.execution import canonical_request_digest


class ExecutionControl:
    """承接执行创建（纯文本与文件任务）、幂等重放与按归属查询的控制面应用服务。"""

    def __init__(
        self,
        repository: ExecutionRepositoryPort,
        trigger: ExecutionTriggerPort,
        *,
        max_model_steps: int,
    ) -> None:
        """保存请求受理所需端口和本部署固定的步数预算。"""
        self._repository = repository
        self._trigger = trigger
        self._max_model_steps = max_model_steps

    async def create(
        self,
        *,
        user_id: str,
        request_id: str,
        goal: str,
        system_prompt: str | None = None,
        file_inputs: tuple[dict[str, str], ...] = (),
        file_rule: str | None = None,
    ) -> CreateExecutionResult:
        """创建或幂等重放执行，并仅在首次受理时触发后台处理。"""
        payload: dict[str, object] = {"goal": goal, "system_prompt": system_prompt}
        if file_inputs:
            # 归一化输入键列表参与幂等摘要，兼容 `/v1/file-executions` 与 `/v1/executions` 两种入口的重放比对。
            payload["input_object_keys"] = [
                item["object_key"] for item in file_inputs
            ]
        if file_rule is not None:
            payload["file_rule"] = file_rule
        result = await self._repository.create_execution(
            CreateExecutionCommand(
                execution_id=f"exec_{uuid4().hex}",
                user_id=user_id,
                request_id=request_id,
                payload_digest=canonical_request_digest(payload),
                goal=goal,
                file_inputs=file_inputs,
                file_rule=file_rule,
                system_prompt=system_prompt,
                max_model_steps=self._max_model_steps,
            )
        )
        if not result.is_replayed:
            await self._trigger.trigger(result.execution.execution_id)
        return result

    async def accept_control(self, command: ControlCommand) -> ControlReceipt | None:
        """持久化控制指令并在仍有待落地控制时唤醒后台执行器。"""
        receipt = await self._repository.accept_control(command)
        if receipt is not None:
            await self._trigger.trigger(command.execution_id)
        return receipt

    async def get_control(self, execution_id: str, user_id: str, request_id: str) -> ControlReceipt | None:
        """按用户归属读取指定控制请求的受理回执。"""
        return await self._repository.get_control(execution_id, user_id, request_id)

    async def get(self, *, user_id: str, execution_id: str) -> ExecutionSnapshot | None:
        """按可信归属查询执行快照。"""
        return await self._repository.get_execution(execution_id, user_id)
