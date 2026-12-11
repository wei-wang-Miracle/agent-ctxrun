"""
模块定位：tests.adapters —— 沙箱内置通用工具契约与真实 Docker 沙箱行为验收。
核心职责：
    1. 校验 7 个 DeerFlow 风格内置工具（`bash`/`ls`/`glob`/`grep`/`read`/`write`/`str_replace`）的参数与类型防线；
    2. 在真实 Docker 隔离沙箱中验证目录树、通配查找、正文搜索、按行读取、追加写、精准替换及只读防线；
    3. 验证“大工具输出外置到 `/work/.tool_outputs/` + `read` 按行分段回查”完整闭环。
"""

from __future__ import annotations

import asyncio
import os
import re

import pytest

from adapters.graph.builtin_tools import (
    BUILTIN_TOOLS,
    run_builtin_sandbox_tool,
    validate_tool_batch,
)
from adapters.graph.unified_graph import UnifiedExecutionGraph
from adapters.sandbox.session import SandboxSession
from application.ports.execution_repository import ExecutionSnapshot
from application.ports.model import ModelFinishReason, ModelTurnResult, ToolCallProposal
from application.verification import prepare_file_task
from core.execution import ExecutionState


def test_validate_tool_batch_handles_optional_and_rejects_invalid_args() -> None:
    """支持合法可选参数，同时严格拒绝缺少必填、额外未知键或类型错误的参数。"""
    validate_tool_batch(
        (
            ToolCallProposal("1", "ls", {"path": "/inputs", "max_depth": 2}, True),
            ToolCallProposal("2", "glob", {"pattern": "*.csv", "path": "/inputs", "max_results": 50}, True),
            ToolCallProposal("3", "grep", {"pattern": "Alice", "path": "/inputs", "literal": True}, True),
            ToolCallProposal("4", "read", {"path": "/inputs/a.csv", "start_line": 1, "end_line": 10}, True),
            ToolCallProposal("5", "write", {"path": "/work/a.txt", "content": "hi", "append": True}, True),
            ToolCallProposal("6", "str_replace", {"path": "/work/a.txt", "old_str": "hi", "new_str": "ok", "replace_all": False}, True),
        ),
        BUILTIN_TOOLS,
    )

    invalid_cases = [
        (ToolCallProposal("bad1", "read", {"path": "/work/a.txt", "start_line": "1"}, True),),
        (ToolCallProposal("bad2", "read", {"path": "/work/a.txt", "start_line": True}, True),),
        (ToolCallProposal("bad3", "write", {"path": "/work/a.txt", "content": "hi", "append": "yes"}, True),),
        (ToolCallProposal("bad4", "ls", {"path": "/inputs", "extra_field": "x"}, True),),
        (ToolCallProposal("bad5", "str_replace", {"path": "/work/a.txt", "old_str": "a"}, True),),
    ]
    for calls in invalid_cases:
        with pytest.raises(ValueError):
            validate_tool_batch(calls, BUILTIN_TOOLS)


@pytest.mark.skipif(not os.getenv("RUN_SANDBOX_TESTS"), reason="需要真实 Docker 沙箱")
def test_builtin_tools_work_inside_real_docker_sandbox_and_respect_readonly_inputs() -> None:
    """真实 Docker 容器内逐一验收 ls / glob / grep / write(append) / read(range) / str_replace 及只读防线。"""
    provider = os.getenv("TEST_SANDBOX", "docker")

    async def allow() -> bool:
        return True

    async def scenario() -> None:
        async with SandboxSession(
            provider,
            [("users.csv", b"id,name\n1,Alice\n2,Bob\n3,Alice\n")],
        ) as sandbox:
            rc, out = await run_builtin_sandbox_tool(
                sandbox,
                ToolCallProposal("1", "ls", {"path": "/inputs"}, True),
                authorize=allow,
            )
            assert rc == 0 and b"users.csv" in out

            rc, out = await run_builtin_sandbox_tool(
                sandbox,
                ToolCallProposal("2", "glob", {"pattern": "*.csv", "path": "/inputs"}, True),
                authorize=allow,
            )
            assert rc == 0 and b"/inputs/users.csv" in out

            rc, out = await run_builtin_sandbox_tool(
                sandbox,
                ToolCallProposal("3", "grep", {"pattern": "Alice", "path": "/inputs"}, True),
                authorize=allow,
            )
            text_out = out.decode("utf-8")
            assert rc == 0 and "/inputs/users.csv:2:1,Alice" in text_out and "/inputs/users.csv:4:3,Alice" in text_out

            rc, _ = await run_builtin_sandbox_tool(
                sandbox,
                ToolCallProposal("4", "write", {"path": "/work/doc.md", "content": "line1\nline2\n"}, True),
                authorize=allow,
            )
            assert rc == 0
            rc, _ = await run_builtin_sandbox_tool(
                sandbox,
                ToolCallProposal("5", "write", {"path": "/work/doc.md", "content": "line3\nline2\n", "append": True}, True),
                authorize=allow,
            )
            assert rc == 0

            rc, out = await run_builtin_sandbox_tool(
                sandbox,
                ToolCallProposal("6", "read", {"path": "/work/doc.md", "start_line": 2, "end_line": 4}, True),
                authorize=allow,
            )
            slice_text = out.decode("utf-8")
            assert rc == 0 and "2 | line2" in slice_text and "3 | line3" in slice_text and "4 | line2" in slice_text

            # 不唯一时不设 replace_all 必须报错拒绝
            rc, err_out = await run_builtin_sandbox_tool(
                sandbox,
                ToolCallProposal("7", "str_replace", {"path": "/work/doc.md", "old_str": "line2", "new_str": "X"}, True),
                authorize=allow,
            )
            assert rc != 0 and b"replace_all" in err_out

            rc, ok_out = await run_builtin_sandbox_tool(
                sandbox,
                ToolCallProposal("8", "str_replace", {"path": "/work/doc.md", "old_str": "line3", "new_str": "LINE_THREE"}, True),
                authorize=allow,
            )
            assert rc == 0 and b"OK:" in ok_out

            # 只读 /inputs 尝试修改必须被 OS/容器边界拒绝
            rc, ro_out = await run_builtin_sandbox_tool(
                sandbox,
                ToolCallProposal("9", "str_replace", {"path": "/inputs/users.csv", "old_str": "Bob", "new_str": "Hack"}, True),
                authorize=allow,
            )
            assert rc != 0

    asyncio.run(scenario())


@pytest.mark.skipif(not os.getenv("RUN_SANDBOX_TESTS"), reason="需要真实 Docker 沙箱")
def test_oversized_tool_output_externalized_and_reread_by_line_range() -> None:
    """DeerFlow 风格大返回外置 + 分段 read 回查闭环：超大返回写进 /work/.tool_outputs，模型再按行精准回查中间记录。"""
    provider = os.getenv("TEST_SANDBOX", "docker")
    lines = [f"row_{idx:03d}_payload_" + ("Z" * 40) for idx in range(1, 220)]
    big_bytes = ("\n".join(lines) + "\n").encode("utf-8")

    class ExternalizeThenReadRangeModel:
        def __init__(self) -> None:
            self.turn = 0
            self.tool_messages: list[str] = []

        async def generate(self, messages, tools, max_output_tokens):
            self.turn += 1
            if self.turn == 1:
                return ModelTurnResult(
                    finish_reason=ModelFinishReason.TOOL_CALLS,
                    content="",
                    tool_calls=(ToolCallProposal("c1", "read", {"path": "/inputs/big.txt"}, True),),
                )
            if self.turn == 2:
                tool_msg = messages[-1].content
                self.tool_messages.append(tool_msg)
                match = re.search(r"(/work/\.tool_outputs/[0-9a-f]+\.txt)", tool_msg)
                assert match is not None, f"未发现外置文件路径：{tool_msg}"
                ext_path = match.group(1)
                return ModelTurnResult(
                    finish_reason=ModelFinishReason.TOOL_CALLS,
                    content="",
                    tool_calls=(
                        ToolCallProposal(
                            "c2",
                            "read",
                            {"path": ext_path, "start_line": 100, "end_line": 102},
                            True,
                        ),
                    ),
                )
            range_msg = messages[-1].content
            self.tool_messages.append(range_msg)
            assert "row_100_payload_" in range_msg
            return ModelTurnResult(finish_reason=ModelFinishReason.STOP, content="已回查第100行：row_100_payload")

    model = ExternalizeThenReadRangeModel()

    async def scenario() -> None:
        graph = UnifiedExecutionGraph(lambda inputs, **kw: SandboxSession(provider, inputs), model, 500)
        snap = ExecutionSnapshot("exec-ext", "alice", ExecutionState.RUNNING, None, 1, 0, 0, 5, "回查第100行")
        plan = prepare_file_task([big_bytes], None)

        async def ok_dispatch(used):
            return True

        async def ok_begin(aid, name):
            return True

        async def ok_finish(aid, rc):
            return None

        result = await graph.invoke(
            snap,
            [("big.txt", big_bytes)],
            plan,
            ok_dispatch,
            ok_begin,
            ok_finish,
        )
        assert "已回查第100行" in (result.final_answer or "")
        assert "工具输出过长已外置" in model.tool_messages[0]
        assert "100 | row_100_payload_" in model.tool_messages[1]

    asyncio.run(scenario())


def test_run_builtin_sandbox_tool_forwards_truncate_on_limit_when_supported() -> None:
    """支持 truncate_on_limit 的沙箱自动开启有界截断，极简旧替身则保持兼容不报 TypeError。"""
    seen: list[dict] = []

    class ModernSandbox:
        async def run(self, *args, data=b"", authorize=None, truncate_on_limit=False):
            await authorize()
            seen.append({"args": args, "truncate_on_limit": truncate_on_limit})
            return 0, b"ok"

    class LegacyFakeSandbox:
        async def run(self, *args, data=b"", authorize=None):
            await authorize()
            seen.append({"args": args, "legacy": True})
            return 0, b"ok"

    async def allow() -> bool:
        return True

    async def scenario() -> None:
        rc1, _ = await run_builtin_sandbox_tool(
            ModernSandbox(),
            ToolCallProposal("1", "bash", {"command": "echo hi"}, True),
            authorize=allow,
        )
        rc2, _ = await run_builtin_sandbox_tool(
            LegacyFakeSandbox(),
            ToolCallProposal("2", "bash", {"command": "echo hi"}, True),
            authorize=allow,
        )
        assert rc1 == 0 and rc2 == 0
        assert seen[0]["truncate_on_limit"] is True
        assert seen[1]["legacy"] is True

    asyncio.run(scenario())


def test_unified_graph_recovers_from_sandbox_value_error_and_skips_reexternalize_on_tool_outputs() -> None:
    """沙箱工具抛 ValueError 时补调 finish_tool 并回传给模型恢复；read /work/.tool_outputs 不二次外置。"""

    class ErrorThenReadExternalSandbox:
        def __init__(self, inputs, **kw) -> None:
            self.named_inputs = []
            self.calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def run(self, *args, data=b"", authorize=None, truncate_on_limit=False):
            if authorize is not None and not await authorize():
                return None
            self.calls += 1
            if args[:2] == ("/bin/bash", "-c") and args[2] == "boom":
                raise ValueError("工具输出超限")
            if args[:2] == ("/bin/cat", "--") and args[2] == "/work/.tool_outputs/abc.txt":
                return 0, ("line\n" * 3000).encode("utf-8")
            if args[:2] == ("/bin/bash", "-c") and "find /work" in args[2]:
                return 0, b""
            return 0, b"ok"

    class RecoveryModel:
        def __init__(self) -> None:
            self.turn = 0
            self.tool_msgs: list[str] = []

        async def generate(self, messages, tools, max_output_tokens):
            self.turn += 1
            if self.turn == 1:
                return ModelTurnResult(
                    finish_reason=ModelFinishReason.TOOL_CALLS,
                    content="",
                    tool_calls=(ToolCallProposal("c1", "bash", {"command": "boom"}, True),),
                )
            if self.turn == 2:
                self.tool_msgs.append(messages[-1].content)
                return ModelTurnResult(
                    finish_reason=ModelFinishReason.TOOL_CALLS,
                    content="",
                    tool_calls=(ToolCallProposal("c2", "read", {"path": "/work/.tool_outputs/abc.txt"}, True),),
                )
            self.tool_msgs.append(messages[-1].content)
            return ModelTurnResult(finish_reason=ModelFinishReason.STOP, content="已从受限输出中恢复完成")

    finished_codes: list[int] = []

    async def scenario() -> None:
        model = RecoveryModel()
        graph = UnifiedExecutionGraph(ErrorThenReadExternalSandbox, model, 500)
        snap = ExecutionSnapshot("exec-recover", "alice", ExecutionState.RUNNING, None, 1, 0, 0, 5, "恢复测试")
        plan = prepare_file_task([], None)

        async def ok_dispatch(used):
            return True

        async def ok_begin(aid, name):
            return True

        async def record_finish(aid, rc):
            finished_codes.append(rc)

        result = await graph.invoke(snap, [], plan, ok_dispatch, ok_begin, record_finish)
        assert result.final_answer == "已从受限输出中恢复完成"
        assert "ValueError" not in (result.failure or "")
        assert finished_codes == [1, 0]
        assert "工具执行受限（工具输出超限）" in model.tool_msgs[0]
        assert "工具输出已执行首尾截断" in model.tool_msgs[1]
        assert "工具输出过长已外置" not in model.tool_msgs[1]

    asyncio.run(scenario())


def test_validate_tool_batch_validates_publish_artifacts_schema() -> None:
    """publish_artifacts 校验：支持空数组与主/辅声明，拒绝非法 role 或多余字段。"""
    validate_tool_batch(
        (
            ToolCallProposal(
                "p1",
                "publish_artifacts",
                {
                    "artifacts": [
                        {"path": "/work/report.md", "role": "primary", "description": "完整分析报告"},
                        {"path": "/work/data.csv", "role": "supporting"},
                    ]
                },
                True,
            ),
        ),
        BUILTIN_TOOLS,
    )
    validate_tool_batch(
        (ToolCallProposal("p2", "publish_artifacts", {"artifacts": []}, True),),
        BUILTIN_TOOLS,
    )
    for bad_args in (
        {"artifacts": [{"path": "/work/a.md", "role": "invalid"}]},
        {"artifacts": [{"path": "/work/a.md", "role": "primary", "extra": 1}]},
        {"artifacts": "not-a-list"},
    ):
        with pytest.raises(ValueError):
            validate_tool_batch((ToolCallProposal("bad", "publish_artifacts", bad_args, True),), BUILTIN_TOOLS)


def test_unified_graph_publish_artifacts_explicit_and_empty_qa() -> None:
    """显式 publish_artifacts 精确区分 primary/supporting；传 [] 时即使 /work 有临时文件也不挂载交付物。"""

    class WorkSandbox:
        def __init__(self, inputs, **kw) -> None:
            self.named_inputs = []
            self.files = {
                "阶段结论.md": b"# Conclusion\nDone",
                "data.csv": b"a,b\n1,2\n",
                "chart.png": b"PNGDATA",
            }

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def run(self, *args, data=b"", authorize=None, truncate_on_limit=False):
            if authorize is not None and not await authorize():
                return None
            if args[:2] == ("python3", "-c") and "os.path.getsize" in args[2]:
                rel = args[3].removeprefix("/work/")
                return 0, str(len(self.files[rel])).encode() if rel in self.files else b"-1"
            if args[:2] == ("/bin/cat", "--"):
                rel = args[2].removeprefix("/work/")
                return (0, self.files[rel]) if rel in self.files else (1, b"")
            return 0, b"ok"

    class ExplicitPublishModel:
        def __init__(self, payload: list[dict]) -> None:
            self.payload = payload
            self.turn = 0

        async def generate(self, messages, tools, max_output_tokens):
            self.turn += 1
            if self.turn == 1:
                return ModelTurnResult(
                    finish_reason=ModelFinishReason.TOOL_CALLS,
                    content="",
                    tool_calls=(ToolCallProposal("pub1", "publish_artifacts", {"artifacts": self.payload}, True),),
                )
            return ModelTurnResult(finish_reason=ModelFinishReason.STOP, content="已完成。")

    async def ok_dispatch(used):
        return True

    async def ok_begin(aid, name):
        return True

    async def ok_finish(aid, rc):
        return None

    async def scenario() -> None:
        snap = ExecutionSnapshot("exec-pub", "alice", ExecutionState.RUNNING, None, 1, 0, 0, 5, "交付测试")
        plan = prepare_file_task([], None)

        g1 = UnifiedExecutionGraph(
            WorkSandbox,
            ExplicitPublishModel([
                {"path": "/work/阶段结论.md", "role": "primary", "description": "完整结论"},
                {"path": "/work/data.csv", "role": "supporting", "description": "核验底表"},
            ]),
            500,
        )
        r1 = await g1.invoke(snap, [], plan, ok_dispatch, ok_begin, ok_finish)
        assert len(r1.delivered_artifacts) == 2
        assert r1.delivered_artifacts[0]["filename"] == "阶段结论.md" and r1.delivered_artifacts[0]["role"] == "primary"
        assert r1.delivered_artifacts[1]["filename"] == "data.csv" and r1.delivered_artifacts[1]["role"] == "supporting"

        g2 = UnifiedExecutionGraph(WorkSandbox, ExplicitPublishModel([]), 500)
        r2 = await g2.invoke(snap, [], plan, ok_dispatch, ok_begin, ok_finish)
        assert r2.delivered_artifacts == ()
        assert r2.candidate is None

    asyncio.run(scenario())


def test_pick_work_artifact_prefers_fresh_report_over_inherited_csv() -> None:
    """未显式声明时，新生成的 .md 报告即使正文提了 /work/data.csv 也应优先作为主产物。"""
    from adapters.graph.unified_graph import _pick_work_artifact

    chosen = _pick_work_artifact(
        ["data.csv", "阶段性结论.md", "dashboard.png"],
        final_answer="我对比了 /work/data.csv，并写入了 阶段性结论.md",
        mtimes={"data.csv": 100.0, "阶段性结论.md": 200.0, "dashboard.png": 150.0},
        fresh_paths={"阶段性结论.md", "dashboard.png"},
    )
    assert chosen == "阶段性结论.md"
