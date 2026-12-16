"""
模块定位：adapters.graph 层 —— 工具长输出治理管道 I/O 协作者（Tool Output Pipeline）。
核心职责：
    1. 衔接 `core/tool_output_budget.py` 的纯确定性三步流水线与隔离沙箱磁盘写入；
    2. 仅将未经安全标签污染的纯净数据（`.json` / `.md` / `.txt`）写入 `/work/.tool_outputs/`，
       若未开启沙箱或沙箱写盘失败，自动退回纯内存结构化摘要而不报错阻断任务；
    3. 仅在最终送入模型的 `TOOL` 消息最外层拼接退出码前缀与 `wrap_untrusted_external_text` 安全围栏，
       彻底消除旧方案把安全壳写进外置文件的问题。
设计边界：只负责单次工具回传的格式化、外置写盘与指标统计；不裁剪历史消息窗口，也不裁决任务终态。
协作关系：被 `adapters/graph/unified_graph.py` 在每次工具执行结束后调用，产出最终 `ModelMessage` 文本与可观测事件元信息。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from core.capabilities import wrap_untrusted_external_text
from core.tool_output_budget import (
    DEFAULT_LEAF_EXTERNALIZE_CHARS,
    ExternalFileSpec,
    ToolOutputPlan,
    plan_tool_output,
)


@dataclass(frozen=True, slots=True)
class ToolOutputPipelineResult:
    """
    功能：封装单次工具输出治理管道的最终送模文本与观测指标。
    作用：向 `unified_graph.py` 一次性交付可直接追加到 `messages` 的消息正文以及 `tool_output_budgeted` 事件载荷。
    """

    message_text: str
    plan: ToolOutputPlan
    written_files: tuple[ExternalFileSpec, ...]
    final_chars: int
    compression_ratio: float
    write_fallback: bool


def _assemble_tool_message(
    *,
    exit_code: int,
    body_text: str,
    source: str,
    is_untrusted: bool,
    leading_notice: str = "",
) -> str:
    """
    功能：在管道末端统一包裹不可信数据边界与退出码状态前缀。
    作用：确保“纯净数据落盘 / 结构化计算”与“送模提示词注入隔离”分层彻底解耦。
    """
    rendered_body = body_text
    if is_untrusted and rendered_body and "[不可信外部数据开始" not in rendered_body:
        rendered_body = wrap_untrusted_external_text(source, rendered_body)

    notice = leading_notice.strip()
    if notice:
        return f"{exit_code}: {notice}\n{rendered_body}".strip() if rendered_body else f"{exit_code}: {notice}"
    return f"{exit_code}: {rendered_body}"


async def apply_tool_output_pipeline(
    raw_payload: str,
    *,
    exit_code: int,
    action_id: str,
    source: str,
    is_untrusted: bool,
    tool_output_char_limit: int,
    leaf_externalize_chars: int = DEFAULT_LEAF_EXTERNALIZE_CHARS,
    content_type: str | None = None,
    leading_notice: str = "",
    has_sandbox: bool = False,
    ensure_sandbox: Callable[[], Awaitable[Any]] | None = None,
    skip_externalize: bool = False,
) -> ToolOutputPipelineResult:
    """
    功能：执行“core 规划 → 沙箱纯净落盘（带降级）→ 最外层安全围栏包裹”完整工具输出治理。
    参数：
        raw_payload: 未包 `0:` 与未包不可信围栏的纯净原始返回文本。
        exit_code: 工具执行状态码（0 表示成功，非 0 表示失败）。
        action_id: 本次工具动作唯一标识。
        source: 数据来源标识（如 `web_read`、`tool:knowledge_retrieval`、`bash`）。
        is_untrusted: 是否属于外部不可信边界；为 True 且正文非空时，最终结果必包安全围栏。
        tool_output_char_limit: 单次工具输出总字符上限。
        leaf_externalize_chars: JSON 字符串叶子触发纵向独立剥离的字符阈值。
        content_type: 可选的 HTTP Content-Type 辅助提示。
        leading_notice: 可选的受信任状态说明（如 `[transient] 上游接口返回状态码 502`），放在围栏外层。
        has_sandbox: 当前执行是否配置了隔离沙箱。
        ensure_sandbox: 延迟获取已启动沙箱实例的异步回调。
        skip_externalize: 是否跳过外置写盘（如模型正在 `read /work/.tool_outputs/` 时防递归）。
    返回：
        ToolOutputPipelineResult：最终送入模型上下文的消息正文、落盘清单与压缩指标。
    """
    allow_files = bool(has_sandbox and ensure_sandbox is not None and not skip_externalize)

    # 第一步：在纯内存中规划治理策略；若长度未超限，直接跳过写盘进入最终包装。
    plan = plan_tool_output(
        raw_payload,
        action_id=action_id,
        tool_output_char_limit=tool_output_char_limit,
        leaf_externalize_chars=leaf_externalize_chars,
        content_type=content_type,
        allow_external_files=allow_files,
    )

    written_files: list[ExternalFileSpec] = []
    write_fallback = False

    # 第二步：仅当存在待落盘文件时才按需拉起沙箱写入纯净载荷；写盘失败则优雅降级为纯内存摘要。
    if plan.external_files and allow_files and ensure_sandbox is not None:
        write_ok = True
        try:
            sandbox = await ensure_sandbox()
            for spec in plan.external_files:
                rc, _ = await sandbox.run(
                    "/bin/bash",
                    "-c",
                    'mkdir -p /work/.tool_outputs && cat > "$1"',
                    "ext",
                    spec.path,
                    data=spec.content.encode("utf-8"),
                )
                if rc != 0:
                    write_ok = False
                    break
                written_files.append(spec)
        except Exception:
            write_ok = False

        if not write_ok:
            # 原因：沙箱写盘未完成时绝不把不存在的文件路径塞进模型预览，统一重算纯内存降级计划。
            write_fallback = True
            written_files.clear()
            plan = plan_tool_output(
                raw_payload,
                action_id=action_id,
                tool_output_char_limit=tool_output_char_limit,
                leaf_externalize_chars=leaf_externalize_chars,
                content_type=content_type,
                allow_external_files=False,
            )

    # 第三步：在最外层拼接退出码前缀与不可信安全围栏，确保盘上文件与送模安全边界互不干扰。
    message_text = _assemble_tool_message(
        exit_code=exit_code,
        body_text=plan.body_text,
        source=source,
        is_untrusted=is_untrusted,
        leading_notice=leading_notice,
    )
    final_chars = len(message_text)
    ratio = round(final_chars / plan.original_chars, 4) if plan.original_chars > 0 else 1.0

    return ToolOutputPipelineResult(
        message_text=message_text,
        plan=plan,
        written_files=tuple(written_files),
        final_chars=final_chars,
        compression_ratio=ratio,
        write_fallback=write_fallback,
    )
