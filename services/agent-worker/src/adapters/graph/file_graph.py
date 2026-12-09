"""
模块定位：adapters.graph 层 —— 沙箱文件执行图适配器。
核心职责：在受隔离的沙箱会话中驱动模型与内置工具（`read`/`write`/`bash`）的多轮循环，
          按任务计划分别支持“通用文件解析/加工”与“明确规则的 CSV 有序追加”，并提取固定候选字节与模型答复。
设计边界：不自己上传 MinIO，不写业务数据库，也不自行决定执行终态。
协作关系：由 `application/file_execution.py` 调用；内部通过 `SandboxSession` 执行隔离命令、
          通过 `ModelPort` 发起推理，并把 `FileGraphResult` 交回应用层做最终验货与提交。
"""

from __future__ import annotations

import mimetypes
from collections.abc import Sequence
from typing import TypedDict

from application.ports.execution_graph import FileGraphResult
from application.ports.model import (
    ModelFinishReason,
    ModelMessage,
    ModelRole,
    ToolDefinition,
)
from application.verification import FileTaskPlan
from core.budget import BudgetUsage, StepBudgetPolicy, check_step_dispatch_budget
from langgraph.graph import END, START, StateGraph

_MAX_ARTIFACT_BYTES = 2 * 1024 * 1024
_SCRIPT_SUFFIXES = {".py", ".sh", ".bash", ".zsh"}


def validate_calls(calls):
    """
    功能：整批校验模型提议的工具调用，任一条参数不完整或未授权即拦截整批。
    作用：落实施工红线“半截工具参数零派发”，防止未完整生成的工具调用进入沙箱。
    """
    schemas = {definition.name: definition.parameters_schema for definition in TOOLS}
    if not calls or len(calls) > 16:
        raise ValueError("工具调用数量不合法")
    if len({call.call_id for call in calls}) != len(calls):
        raise ValueError("工具调用标识重复")
    for call in calls:
        if not call.call_id or not call.is_complete or call.tool_name not in schemas:
            raise ValueError("工具参数不完整或未获授权")
        if set(call.arguments) != set(schemas[call.tool_name]["required"]):
            raise ValueError("工具参数字段不匹配")
        if not all(isinstance(value, str) for value in call.arguments.values()):
            raise ValueError("工具参数必须为字符串")


def tool(name, fields):
    """构造仅接受指定字符串字段的内置工具 OpenAI/LangChain Schema。"""
    return ToolDefinition(
        name,
        name,
        dict(
            type="object",
            properties={k: {"type": "string"} for k in fields},
            required=fields,
            additionalProperties=False,
        ),
    )


TOOLS = (
    tool("bash", ["command"]),
    tool("read", ["path"]),
    tool("write", ["path", "content"]),
)


class State(TypedDict, total=False):
    """LangGraph 内部状态：仅保存消息历史与循环收敛标志。"""

    messages: list
    done: bool


def _pick_work_artifact(paths: list[str]) -> str | None:
    """
    功能：从 `/work` 产出的文件列表里挑选最可能作为最终交付物的文件路径。
    作用：优先忽略模型顺手留下的临时 `.py`/`.sh` 辅助脚本，若仅有脚本则返回最后一个文件。
    """
    if not paths:
        return None
    non_scripts = [
        p for p in paths if "." not in p or ("." + p.rsplit(".", 1)[-1].lower()) not in _SCRIPT_SUFFIXES
    ]
    pool = non_scripts or paths
    return pool[-1]


class FileExecutionGraph:
    """模型与沙箱工具循环适配器，兼容通用文件任务与 CSV 专项核验任务。"""

    def __init__(self, session, model, max_tokens):
        """
        功能：注入独占沙箱工厂、模型端口及单轮最大输出 Token 限制。
        """
        self.session = session
        self.model = model
        self.max_tokens = max_tokens

    async def invoke(
        self,
        execution,
        inputs: Sequence[tuple[str, bytes] | bytes],
        plan: FileTaskPlan,
    ) -> FileGraphResult:
        """
        功能：在沙箱生命周期内推进工具循环并返回文本答复、候选文件字节及实际模型步数。
        参数：
            execution: 当前执行快照。
            inputs: `(安全文件名, 原始字节)` 或纯字节列表。
            plan: 本次任务的执行与核验计划。
        返回：
            FileGraphResult：供 `FileExecutionRunner` 做独立校验与落库提交。
        """
        used = execution.used_model_steps
        verified_candidate: bytes | None = None
        candidate_filename: str | None = None
        candidate_content_type: str | None = None
        final_answer: str | None = None
        failure = "模型预算用尽，尚未完成任务"

        try:
            policy = StepBudgetPolicy(execution.max_model_steps)
            async with self.session(inputs) as sandbox:
                mounted = getattr(sandbox, "named_inputs", None)
                if mounted is None:
                    mounted = [(f"{i}.csv", item if isinstance(item, bytes) else item[1]) for i, item in enumerate(inputs)]

                async def step(state):
                    """消费一次模型预算，整批校验并执行工具，再按任务模式检查收尾条件。"""
                    nonlocal used, verified_candidate, candidate_filename, candidate_content_type, final_answer
                    if not check_step_dispatch_budget(policy, BudgetUsage(used)).is_allowed:
                        return {"done": True}
                    used += 1
                    messages = list(state["messages"])
                    result = await self.model.generate(messages, TOOLS, self.max_tokens)

                    if result.finish_reason == ModelFinishReason.TOOL_CALLS:
                        calls = result.tool_calls
                        validate_calls(calls)
                        messages.append(
                            ModelMessage(ModelRole.ASSISTANT, result.content, calls)
                        )
                        for c in calls:
                            a = c.arguments
                            if c.tool_name == "bash":
                                rc, out = await sandbox.run("/bin/bash", "-c", a["command"])
                            elif c.tool_name == "read":
                                rc, out = await sandbox.run("/bin/cat", "--", a["path"])
                            else:
                                rc, out = await sandbox.run(
                                    "/bin/bash",
                                    "-c",
                                    'mkdir -p "$(dirname "$1")" && cat > "$1"',
                                    "write",
                                    a["path"],
                                    data=a["content"].encode(),
                                )
                            messages.append(
                                ModelMessage(
                                    ModelRole.TOOL,
                                    f"{rc}: " + out[:8192].decode(errors="replace"),
                                    tool_call_id=c.call_id,
                                )
                            )
                    elif result.finish_reason != ModelFinishReason.STOP:
                        raise ValueError("未取得完整模型回复")

                    # 分支 1：明确要求“CSV 有序追加并保留重复行”的专项核验路径
                    if plan.verify_candidate is not None:
                        assert plan.candidate_path is not None
                        rc, candidate = await sandbox.run("/bin/cat", "--", plan.candidate_path)
                        if rc == 0:
                            try:
                                plan.verify_candidate(candidate)
                            except ValueError as error:
                                messages.append(ModelMessage(ModelRole.USER, str(error)))
                            else:
                                verified_candidate = candidate
                                candidate_filename = plan.candidate_path.rsplit("/", 1)[-1]
                                candidate_content_type = mimetypes.guess_type(candidate_filename)[0] or "application/octet-stream"
                                if result.content.strip():
                                    final_answer = result.content.strip()
                        elif result.finish_reason == ModelFinishReason.STOP:
                            messages.append(
                                ModelMessage(ModelRole.USER, f"缺少 {plan.candidate_path}，请生成文件。")
                            )
                        return {
                            "messages": messages,
                            "done": verified_candidate is not None or used >= policy.max_model_steps,
                        }

                    # 分支 2：通用文件解析 / 分析 / 加工路径
                    if result.finish_reason == ModelFinishReason.STOP:
                        text = result.content.strip()
                        # 扫描沙箱 /work 下产出的常规文件（如有），供调用方流式下载
                        rc_ls, listed = await sandbox.run(
                            "/bin/bash",
                            "-c",
                            "find /work -maxdepth 3 -type f ! -path '*/.*' | sed 's#^/work/##' | sort",
                        )
                        rel_paths = [
                            line.strip()
                            for line in listed.decode(errors="replace").splitlines()
                            if line.strip()
                        ] if rc_ls == 0 else []
                        chosen = _pick_work_artifact(rel_paths)
                        if chosen is not None:
                            rc_cat, payload = await sandbox.run("/bin/cat", "--", f"/work/{chosen}")
                            if rc_cat == 0 and len(payload) <= _MAX_ARTIFACT_BYTES:
                                verified_candidate = payload
                                candidate_filename = chosen.rsplit("/", 1)[-1]
                                guessed, _ = mimetypes.guess_type(candidate_filename)
                                candidate_content_type = guessed or "application/octet-stream"

                        if text or verified_candidate is not None:
                            final_answer = text or None
                            return {"messages": messages, "done": True}

                        messages.append(
                            ModelMessage(
                                ModelRole.USER,
                                "请基于读取到的文件内容给出明确结论，或在 /work 下写入交付文件。",
                            )
                        )

                    return {
                        "messages": messages,
                        "done": used >= policy.max_model_steps,
                    }

                graph = StateGraph(State)
                graph.add_node("step", step)
                graph.add_edge(START, "step")
                graph.add_conditional_edges("step", lambda s: END if s["done"] else "step")

                file_desc = "\n".join(
                    f"- /inputs/{name} ({len(data)} bytes)" for name, data in mounted
                )
                if plan.verify_candidate is not None:
                    prompt = (
                        f"{execution.goal}\n"
                        f"已挂载只读输入文件：\n{file_desc}\n"
                        f"{plan.instruction}"
                    )
                else:
                    prompt = (
                        f"{execution.goal}\n\n"
                        f"已挂载只读输入文件（位于 /inputs/，不可修改）：\n{file_desc}\n"
                        "可用内置工具：read、write、bash（仅 /work 目录可读写，沙箱禁网）。\n"
                        "请根据用户目标实际读取并处理文件：若为分析/解析/统计类问题，请在最终答复中给出准确结论；"
                        "若需要导出文件，请写入 /work/ 并在答复中说明产物文件名。"
                    )

                messages = []
                if execution.system_prompt:
                    messages.append(ModelMessage(ModelRole.SYSTEM, execution.system_prompt))
                messages.append(ModelMessage(ModelRole.USER, prompt))
                await graph.compile().ainvoke(
                    {"messages": messages},
                    {"recursion_limit": policy.max_model_steps + 2},
                )
        except Exception as error:
            return FileGraphResult(
                used,
                failure=f"文件执行失败（{type(error).__name__}）",
            )

        return FileGraphResult(
            used,
            candidate=verified_candidate,
            failure=failure,
            final_answer=final_answer,
            candidate_filename=candidate_filename,
            candidate_content_type=candidate_content_type,
        )
