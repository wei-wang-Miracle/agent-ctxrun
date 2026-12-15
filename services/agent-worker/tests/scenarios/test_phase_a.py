"""CSV 独立核验、真实隔离和文件 API 的无扩展基线。"""

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from adapters.sandbox.session import SandboxSession
from application.ports.model import ModelFinishReason, ModelTurnResult, ToolCallProposal
from application.verification import AppendExpectation, RULE, digest
from bootstrap.config import load_config, FileConfig
from bootstrap.composition import create_application

INPUTS = [b'id,text\n1,a\n2,"b\nc"\n1,a\n', b"id,text\n3,d\n4,e\n"]
EXPECTED = INPUTS[0] + INPUTS[1].split(b"\n", 1)[1]


def test_verification():
    expected = AppendExpectation.prepare(INPUTS, RULE)
    assert expected.verify(EXPECTED)["records"] == 5
    with pytest.raises(ValueError):
        expected.verify(EXPECTED.replace(b"1,a\n", b"", 1))
    with pytest.raises(ValueError):
        AppendExpectation.prepare(INPUTS, "合并")


@pytest.mark.skipif(sys.platform == "linux", reason="非 Linux 的闭锁行为")
def test_local_fails_closed():
    async def run():
        async with SandboxSession("local", INPUTS):
            pytest.fail("不应退回宿主 shell")

    with pytest.raises(RuntimeError, match="bubblewrap"):
        asyncio.run(run())


@pytest.mark.skipif(not os.getenv("RUN_SANDBOX_TESTS"), reason="需要真实沙箱")
def test_isolation(monkeypatch):
    monkeypatch.setenv("WORKER_TEST_SECRET", "sentinel")

    async def run():
        provider = os.getenv("TEST_SANDBOX", "docker")
        async with (
            SandboxSession(provider, INPUTS) as a,
            SandboxSession(provider, INPUTS) as b,
        ):
            assert (await a.run("bash", "-c", "echo private > /work/private"))[0] == 0
            assert (await b.run("test", "-e", "/work/private"))[0] != 0
            assert (await b.run("bash", "-c", "echo bad > /inputs/0.csv"))[0] != 0
            assert (await b.run("bash", "-c", 'test -z "$WORKER_TEST_SECRET"'))[0] == 0
            assert (
                await b.run(
                    "bash",
                    "-c",
                    """python3 -c 'import socket;socket.create_connection(("192.0.2.1",443),1)' """,
                )
            )[0] != 0

    asyncio.run(run())


@pytest.mark.skipif(not os.getenv("RUN_SANDBOX_TESTS"), reason="需要真实沙箱")
def test_file_http(tmp_path, monkeypatch):
    class Store:
        data = {}

        async def put_bytes(self, key, data, *, content_type=None):
            self.data[key] = data
            return key

        async def get_bytes(self, key):
            return self.data[key]

    class Model:
        calls = 0

        async def generate(self, messages, tools, max_output_tokens):
            self.calls += 1
            content = "id,text\n" if self.calls == 1 else EXPECTED.decode()
            return ModelTurnResult(
                "",
                ModelFinishReason.TOOL_CALLS,
                (
                    ToolCallProposal(
                        "call", "write", dict(path="/work/result.csv", content=content)
                    ),
                ),
            )

    monkeypatch.setattr("adapters.objects.minio_store.MinioFiles", lambda cfg, protect_upload: Store())
    config_path = tmp_path / "worker.yaml"
    example = Path(__file__).parents[2] / "config/worker.example.yaml"
    config_path.write_text(example.read_text().replace(
        "database:\n", "database:\n  sqlite_user_id: alice\n", 1
    ))
    settings = load_config(
        config_path,
        environ={
            "DEEPSEEK_API_KEY": "test",
            "AGENT_WORKER_DATABASE_DSN": f"sqlite:///{tmp_path}/db",
        },
    )
    settings.files = FileConfig(
        sandbox=os.getenv("TEST_SANDBOX", "docker"),
        endpoint="fake",
        bucket="fake",
        access_key_env="A",
        secret_key_env="B",
        access_key="test",
        secret_key="test",
    )
    model = Model()
    with TestClient(create_application(settings, model_adapter=model)) as client:
        headers = {"X-User-ID": "alice"}

        def post(rule):
            return client.post(
                "/v1/file-executions",
                headers=headers,
                data={"request_id": "r", "rule": rule},
                files=[("files", ("input.csv", x, "text/csv")) for x in INPUTS],
            )

        assert post("").status_code == 422
        response = post(RULE)
        assert response.status_code == 202, response.text
        path = "/v1/executions/" + response.json()["execution_id"]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status = client.get(path, headers=headers).json()
            if status["state"] == "ended":
                break
            assert (
                client.get(path + "/artifact", headers={"X-User-ID": "bob"}).status_code
                == 404
            )
            time.sleep(0.05)
        assert status["outcome"] == "complete", status
        assert model.calls == 2
        assert client.get(path + "/artifact", headers=headers).content == EXPECTED
        assert (
            client.get(path + "/artifact", headers={"X-User-ID": "bob"}).status_code
            == 404
        )
        assert post(RULE).json()["replayed"]
        assert status["artifacts"][0]["sha256"] == digest(EXPECTED)
        assert status["verification"]["checks"][0]["passed"]
        ids = []
        for data in INPUTS:
            uploaded = client.post(
                "/v1/files",
                headers=headers,
                files={"file": ("input.csv", data, "text/csv")},
            )
            assert uploaded.status_code == 201
            ids.append(uploaded.json()["file_id"])
        body = dict(
            request_id="r",
            goal="按输入顺序追加 CSV，保留重复行和一个表头",
            input_file_ids=ids,
        )
        replay = client.post("/v1/executions", headers=headers, json=body)
        assert replay.status_code == 202 and replay.json()["replayed"]
        assert (
            client.post(
                "/v1/executions", headers={"X-User-ID": "bob"}, json=body
            ).status_code
            == 404
        )
        assert (
            client.get(path + "/artifacts/result/download", headers=headers).content
            == EXPECTED
        )


@pytest.mark.parametrize(
    "valid,last_budget,expected_outcome,expected_calls",
    [
        (True, 1, "complete", 1),
        (False, 2, "failed", 2),
    ],
)
def test_file_budget_and_fixed_snapshot(
    valid, last_budget, expected_outcome, expected_calls
):
    from types import SimpleNamespace
    from adapters.graph.unified_graph import UnifiedExecutionGraph
    from application.agent_execution import AgentExecutionRunner
    from application.ports.execution_repository import CommitOutcome, CommitStatus
    from core.execution import ExecutionState

    class Repository:
        committed = None

        async def commit_execution_step(self, command):
            self.committed = command
            return CommitOutcome(CommitStatus.COMMITTED)

        async def requires_previous_workspace(self, execution):
            return False

        async def get_file_recovery(self, execution):
            return None

        async def save_file_graph_checkpoint(self, execution, snapshot):
            pass

        async def save_file_recovery(self, execution, record):
            return True

        async def has_unknown_tool_actions(self, execution_id):
            return False

        async def begin_tool_action(self, execution, action_id, tool):
            return True

        async def finish_tool_action(self, execution, action_id, exit_code):
            pass

    class Store:
        data = {str(index): data for index, data in enumerate(INPUTS)}

        async def get_bytes(self, key):
            return self.data[key]

        async def put_bytes(self, key, data, *, content_type=None):
            self.data[key] = data

    class Sandbox:
        candidate = b"id,text\n"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            self.candidate = b"tampered"

        async def snapshot_workspace(self):
            return self.candidate

        async def run(self, *args, data=b"", authorize=None):
            if authorize is not None and not await authorize():
                return None
            if args[0] == "/bin/cat":
                return 0, self.candidate
            # exit 0 自证无法使漏行文件过关。
            self.candidate = EXPECTED if valid else b"id,text\n"
            return 0, b"PASS"

    class Model:
        calls = 0

        async def generate(self, *args):
            self.calls += 1
            return ModelTurnResult(
                "",
                ModelFinishReason.TOOL_CALLS,
                (ToolCallProposal("call", "bash", {"command": "exit 0"}),),
            )

    repository, store, sandbox, model = Repository(), Store(), Sandbox(), Model()
    execution = SimpleNamespace(
        execution_id="job",
        user_id="alice",
        epoch=0,
        intent_version=0,
        state=ExecutionState.RUNNING,
        goal="append",
        system_prompt=None,
        used_model_steps=0,
        max_model_steps=last_budget,
        context_execution_ids=(),
        coordination_phase="none",
        completion_scope="goal_delivery",
        source_snapshot_id=None,
        cumulative_context=None,
    )
    asyncio.run(
        AgentExecutionRunner(
            repository, UnifiedExecutionGraph(lambda inputs: sandbox, model, 1000), store=store
        ).run(execution, [{"object_key": key, "filename": f"{key}.csv"} for key in ("0", "1")], explicit_rule=RULE)
    )
    assert repository.committed.outcome.value == expected_outcome
    assert model.calls == expected_calls
    if valid:
        artifact = repository.committed.artifacts[0]
        assert store.data[artifact["object_key"]] == EXPECTED
        assert sandbox.candidate == b"tampered"
        assert artifact["sha256"] == digest(EXPECTED)


@pytest.mark.parametrize(
    "calls",
    [
        (ToolCallProposal("bad", "write", {"path": "/work/result.csv"}),),
        (ToolCallProposal("bad", "unknown", {}),),
        (ToolCallProposal("bad", "bash", {"command": 1}),),
        (ToolCallProposal("bad", "bash", {"command": "exit 0"}, is_complete=False),),
    ],
)
def test_invalid_batch_rejected_before_dispatch(calls):
    from adapters.graph.unified_graph import validate_calls

    with pytest.raises(ValueError):
        validate_calls(calls)


def test_create_schema_builds_current_execution_tables_in_empty_database(tmp_path):
    """验证空库启动会创建当前命名规范下的 Worker 表。"""
    from sqlalchemy import create_engine, inspect, text
    from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository

    engine = create_engine(f"sqlite:///{tmp_path}/fresh-schema.db")
    repository = SqlAlchemyExecutionRepository(engine)
    repository.create_schema()
    repository.create_schema()
    with engine.connect() as connection:
        table_names = set(inspect(connection).get_table_names())
        assert {
            "exec_executions",
            "exec_artifacts",
            "exec_checkpoints",
            "exec_events",
            "exec_file_uploads",
            "exec_request_receipts",
            "sys_schema_migrations",
        } <= table_names
        assert not {"executions", "file_jobs", "exec_file_jobs", "exec_file_graph_checkpoints", "request_receipts", "schema_migrations"} & table_names
        assert connection.scalar(text("SELECT MAX(version) FROM sys_schema_migrations")) == 16
    repository.close()


def test_large_field_within_input_limit():
    """合法的 256 KiB 输入可以包含超过标准库默认 128 KiB 的单字段。"""
    data = b"text\n" + b"x" * (160 * 1024) + b"\n"
    assert AppendExpectation.prepare([data], RULE).verify(data)["records"] == 1


@pytest.mark.skipif(not os.getenv("RUN_SANDBOX_TESTS"), reason="需要真实沙箱")
def test_general_file_analysis_and_custom_artifact_via_http(tmp_path, monkeypatch):
    """
    功能：验证通用文件解析问答（JSON/文本）与通用产物生成，同时保留对真正歧义多表合并的 422 拦截。
    """
    class Store:
        data = {}

        async def put_bytes(self, key, data, content_type="application/octet-stream"):
            self.data[key] = data
            return key

        async def get_bytes(self, key):
            return self.data[key]

    class GeneralModel:
        async def generate(self, messages, tools, max_output_tokens):
            user_text = "\n".join(m.content for m in messages if m.role.value == "user")
            tool_msgs = [m for m in messages if m.role.value == "tool"]
            # 第一轮：根据提示先读取输入文件；若要求生成摘要文件则调用 write
            if not tool_msgs:
                if "summary.md" in user_text:
                    return ModelTurnResult(
                        "",
                        ModelFinishReason.TOOL_CALLS,
                        (
                            ToolCallProposal("c1", "read", {"path": "/inputs/report.json"}),
                            ToolCallProposal(
                                "c2",
                                "write",
                                {"path": "/work/summary.md", "content": "# 汇总\n共 2 条项目\n"},
                            ),
                        ),
                    )
                return ModelTurnResult(
                    "",
                    ModelFinishReason.TOOL_CALLS,
                    (ToolCallProposal("c1", "read", {"path": "/inputs/report.json"}),),
                )
            # 第二轮：拿到文件内容后返回准确分析答复
            return ModelTurnResult("已读取 report.json，包含 2 个条目。", ModelFinishReason.STOP)

    monkeypatch.setattr("adapters.objects.minio_store.MinioFiles", lambda cfg, protect_upload: Store())
    config_path = tmp_path / "worker.yaml"
    example = Path(__file__).parents[2] / "config/worker.example.yaml"
    config_path.write_text(example.read_text().replace(
        "database:\n", "database:\n  sqlite_user_id: alice\n", 1
    ))
    settings = load_config(
        config_path,
        environ={
            "DEEPSEEK_API_KEY": "test",
            "AGENT_WORKER_DATABASE_DSN": f"sqlite:///{tmp_path}/general.db",
        },
    )
    settings.files = FileConfig(
        sandbox=os.getenv("TEST_SANDBOX", "docker"),
        endpoint="fake",
        bucket="fake",
        access_key_env="A",
        secret_key_env="B",
        access_key="test",
        secret_key="test",
    )

    with TestClient(create_application(settings, model_adapter=GeneralModel())) as client:
        headers = {"X-User-ID": "alice"}

        # 1. 支持上传非 CSV 的通用 JSON 文件
        up_json = client.post(
            "/v1/files",
            headers=headers,
            files={"file": ("report.json", b'{"items": [1, 2]}', "application/json")},
        )
        assert up_json.status_code == 201
        json_id = up_json.json()["file_id"]

        # 2. 纯分析问答（无需写 "追加" 或生成 result.csv）应正常完成并返回 final_answer
        r_analyze = client.post(
            "/v1/executions",
            headers=headers,
            json={"request_id": "req-analyze", "goal": "请解析这个文件并告诉我内容", "input_file_ids": [json_id]},
        )
        assert r_analyze.status_code == 202
        exec_id_1 = r_analyze.json()["execution_id"]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            st = client.get(f"/v1/executions/{exec_id_1}", headers=headers).json()
            if st["state"] == "ended":
                break
            time.sleep(0.05)
        assert st["outcome"] == "complete", st
        assert "report.json" in (st["final_answer"] or "")
        assert st["artifacts"] == []
        assert st["verification"]["checks"][0]["passed"] is True

        # 3. 通用产物生成（summary.md）应保留原始文件名与内容类型并支持下载
        r_export = client.post(
            "/v1/executions",
            headers=headers,
            json={"request_id": "req-export", "goal": "读取文件并输出 /work/summary.md", "input_file_ids": [json_id]},
        )
        assert r_export.status_code == 202
        exec_id_2 = r_export.json()["execution_id"]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            st2 = client.get(f"/v1/executions/{exec_id_2}", headers=headers).json()
            if st2["state"] == "ended":
                break
            time.sleep(0.05)
        assert st2["outcome"] == "complete", st2
        assert st2["artifacts"][0]["filename"] == "summary.md"
        dl = client.get(f"/v1/executions/{exec_id_2}/artifacts/result/download", headers=headers)
        assert dl.status_code == 200
        assert "summary.md" in dl.headers.get("content-disposition", "")
        assert "# 汇总" in dl.text

        # 4. 真正歧义的多 CSV "合并它们" 仍应被 422 拦截，而多 CSV 对比分析应放行
        csv_ids = []
        for idx, data in enumerate(INPUTS):
            u = client.post(
                "/v1/files",
                headers=headers,
                files={"file": (f"t{idx}.csv", data, "text/csv")},
            )
            assert u.status_code == 201
            csv_ids.append(u.json()["file_id"])
        ambiguous = client.post(
            "/v1/executions",
            headers=headers,
            json={"request_id": "req-ambiguous", "goal": "合并它们", "input_file_ids": csv_ids},
        )
        assert ambiguous.status_code == 422
        compare_ok = client.post(
            "/v1/executions",
            headers=headers,
            json={"request_id": "req-compare", "goal": "解析这两个 CSV 并统计行数差异", "input_file_ids": csv_ids},
        )
        assert compare_ok.status_code == 202


@pytest.mark.parametrize("cancel_at_executor", [False, True])
def test_model_tool_proposal_is_discarded_after_cancel_is_persisted(tmp_path, cancel_at_executor):
    from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
    from adapters.graph.unified_graph import UnifiedExecutionGraph
    from application.agent_execution import AgentExecutionRunner
    from application.ports.execution_repository import ControlAction, ControlCommand, CreateExecutionCommand

    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'dispatch.db'}")
    repository.create_schema()

    class Sandbox:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def run(self, *args, authorize=None, **kwargs):
            if cancel_at_executor:
                await cancel()
            if authorize is not None and not await authorize():
                return None
            dispatched.append(args)
            return 0, b""

    async def cancel():
        await repository.accept_control(ControlCommand("job", "alice", "cancel", ControlAction.CANCEL))

    class Model:
        async def generate(self, *args):
            if not cancel_at_executor:
                await cancel()
            return ModelTurnResult(
                "", ModelFinishReason.TOOL_CALLS,
                (ToolCallProposal("late", "bash", {"command": "exit 0"}),),
            )

    class Store:
        async def get_bytes(self, key):
            return INPUTS[0]

    dispatched = []

    async def scenario():
        await repository.create_execution(CreateExecutionCommand("job", "alice", "new", "d", "process", 1))
        execution = await repository.claim_execution("job", "worker", 45)
        runner = AgentExecutionRunner(repository, UnifiedExecutionGraph(lambda _: Sandbox(), Model(), 1000), store=Store())
        await runner.run(execution, [{"object_key": "input", "filename": "input.csv"}])
        assert dispatched == []

    try:
        asyncio.run(scenario())
    finally:
        repository.close()


def test_cancel_stops_process_group_after_its_leader_exits(tmp_path):
    from adapters.sandbox.session import command

    leader_exited = tmp_path / "leader-exited"
    late_write = tmp_path / "late-write"

    async def scenario():
        task = asyncio.create_task(command(
            "/bin/bash", "-c",
            '(trap "" TERM; sleep 0.6; touch "$2") & touch "$1"; exit 0',
            "test", str(leader_exited), str(late_write),
        ))
        try:
            async with asyncio.timeout(2):
                while not leader_exited.exists():
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.05)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            await asyncio.sleep(0.65)
            assert not late_write.exists()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("damaged", [False, True])
def test_takeover_restores_confirmed_file_candidate(tmp_path, monkeypatch, damaged):
    from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
    from application.agent_execution import AgentExecutionRunner
    from application.ports.execution_graph import ExecutionGraphResult
    from application.ports.execution_repository import CreateExecutionCommand
    from core.execution import ExecutionState

    repository = SqlAlchemyExecutionRepository.from_dsn(f"sqlite:///{tmp_path / 'recovery.db'}")
    repository.create_schema()

    class Store:
        data = {"input": INPUTS[0]}
        uploads = 0

        async def get_bytes(self, key):
            return self.data[key]

        async def put_bytes(self, key, data, **kwargs):
            self.uploads += 1
            self.data[key] = data

    class Graph:
        calls = 0

        async def invoke(self, execution, inputs, plan, record_dispatch, *callbacks, **options):
            self.calls += 1
            assert self.calls == 1
            assert await record_dispatch(1)
            begin_tool, finish_tool = callbacks
            assert await begin_tool("write-result", "write")
            await finish_tool("write-result", 0)
            return ExecutionGraphResult(1, candidate=b"verified bytes", candidate_filename="result.txt")

    async def scenario():
        store, graph = Store(), Graph()
        runner = AgentExecutionRunner(repository, graph, store=store)
        inputs = ({"object_key": "input", "filename": "input.csv"},)
        await repository.create_execution(CreateExecutionCommand(
            "job", "alice", "create", "digest", "process", 1, file_inputs=inputs,
        ))
        first = await repository.claim_execution("job", "first", 45)
        commit = repository.commit_execution_step

        async def interrupt_final_commit(command):
            if command.next_state is ExecutionState.ENDED:
                raise ConnectionError("simulated interrupted commit")
            return await commit(command)

        with monkeypatch.context() as patch:
            patch.setattr(repository, "commit_execution_step", interrupt_final_commit)
            with pytest.raises(ConnectionError):
                await runner.run(first, inputs)
        await repository.release_execution("job", "first", first.epoch)
        second = await repository.claim_execution("job", "second", 45)
        if damaged:
            record = await repository.get_file_recovery(second)
            store.data[record["candidate_object"]["key"]] = b"modified"
        await runner.run(second, inputs)
        result = await repository.get_execution("job", "alice")
        assert graph.calls == 1
        assert store.uploads == 1
        assert result.used_model_steps == 1
        assert result.outcome.value == ("failed" if damaged else "complete")
        if damaged:
            assert "哈希" in result.failure_reason
        else:
            artifacts = await repository.list_artifacts("job")
            assert store.data[artifacts[0]["object_key"]] == b"verified bytes"

    try:
        asyncio.run(scenario())
    finally:
        repository.close()


def test_csv_stop_without_candidate_requests_another_turn():
    from types import SimpleNamespace
    from adapters.graph.unified_graph import UnifiedExecutionGraph
    from application.verification import prepare_file_task

    class Sandbox:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def run(self, *args):
            return 1, b""

    class Model:
        calls = 0

        async def generate(self, *args):
            self.calls += 1
            return ModelTurnResult("done", ModelFinishReason.STOP)

    async def record_dispatch(used):
        return True

    async def unexpected_tool(*args):
        pytest.fail("核验读取不应提交模型工具回执")

    model = Model()
    graph = UnifiedExecutionGraph(lambda _: Sandbox(), model, 1000)
    result = asyncio.run(graph.invoke(
        SimpleNamespace(used_model_steps=0, max_model_steps=2, goal="append", system_prompt=None),
        INPUTS, prepare_file_task(INPUTS, RULE), record_dispatch, unexpected_tool, unexpected_tool,
    ))
    assert model.calls == 2
    assert result.candidate is None


@pytest.mark.skipif(not os.getenv("RUN_SANDBOX_TESTS"), reason="需要真实沙箱")
@pytest.mark.parametrize("snapshot", ["missing", "ahead", "behind", "old-intent"])
@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
def test_takeover_restores_workspace_and_messages_after_tool_turn(tmp_path, monkeypatch, snapshot, backend):
    from adapters.graph.unified_graph import UnifiedExecutionGraph
    from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
    from application.agent_execution import AgentExecutionRunner
    from application.ports.execution_repository import CreateExecutionCommand

    from uuid import uuid4
    from adapters.objects.minio_store import MinioFiles

    if backend == "postgresql" and not os.getenv("AGENT_WORKER_TEST_POSTGRES_DSN"):
        pytest.skip("需要临时 PostgreSQL")
    dsn = (
        os.environ["AGENT_WORKER_TEST_POSTGRES_DSN"] if backend == "postgresql"
        else f"sqlite:///{tmp_path / 'step.db'}"
    )
    execution_id = f"step-{uuid4().hex}"
    repository = SqlAlchemyExecutionRepository.from_dsn(dsn)
    repository.create_schema()

    class Store:
        data = {"input": INPUTS[0]}

        async def get_bytes(self, key):
            return self.data[key]

        async def put_bytes(self, key, data, **kwargs):
            self.data[key] = data

    class Model:
        calls = 0

        async def generate(self, messages, *args):
            self.calls += 1
            if self.calls == 1:
                return ModelTurnResult("", ModelFinishReason.TOOL_CALLS, (
                    ToolCallProposal("write", "write", {"path": "/work/out.txt", "content": "saved"}),
                ))
            assert [message.tool_call_id for message in messages].count("write") == 1
            assert messages[-1].tool_call_id == "write"
            return ModelTurnResult("done", ModelFinishReason.STOP)

    async def scenario():
        model = Model()
        store = Store()
        input_key = "input"
        if os.getenv("TEST_MINIO_ENDPOINT"):
            store = MinioFiles(FileConfig(
                endpoint=os.environ["TEST_MINIO_ENDPOINT"],
                secure=False,
                bucket=os.environ["TEST_MINIO_BUCKET"],
                access_key_env="TEST_MINIO_ACCESS_KEY",
                secret_key_env="TEST_MINIO_SECRET_KEY",
                access_key=os.environ["TEST_MINIO_ACCESS_KEY"],
                secret_key=os.environ["TEST_MINIO_SECRET_KEY"],
            ))
            input_key = f"{execution_id}/input/{digest(INPUTS[0])}"
            await store.put_bytes(input_key, INPUTS[0])
        graph = UnifiedExecutionGraph(
            lambda inputs: SandboxSession(os.getenv("TEST_SANDBOX", "docker"), inputs), model, 1000
        )
        runner = AgentExecutionRunner(repository, graph, store=store)
        inputs = ({"object_key": input_key, "filename": "input.csv"},)
        await repository.create_execution(CreateExecutionCommand(
            execution_id, "alice", execution_id, "d", "process", 2, file_inputs=inputs,
        ))
        first = await repository.claim_execution(execution_id, "first", 45)
        save = repository.save_file_recovery

        async def stop_after_save(execution, record):
            assert await save(execution, record)
            running.cancel()
            await asyncio.Future()

        with monkeypatch.context() as patch:
            patch.setattr(repository, "save_file_recovery", stop_after_save)
            running = asyncio.create_task(runner.run(first, inputs))
            with pytest.raises(asyncio.CancelledError):
                await running

        original = await repository.get_file_graph_checkpoint(execution_id)
        assert original["checkpoint"]["id"]
        if snapshot == "missing":
            from adapters.persistence.execution_repository import _FileGraphCheckpoint

            with repository._write_transaction() as session:
                session.delete(session.get(_FileGraphCheckpoint, execution_id))
        else:
            record = await repository.get_file_recovery(first)
            messages = record["messages"]
            if snapshot == "ahead":
                messages = messages + [messages[-1]]
            elif snapshot == "behind":
                messages = messages[:-1]
            await repository.save_file_graph_checkpoint(first, {
                "version": 2,
                "intent_version": -1 if snapshot == "old-intent" else first.intent_version,
                "checkpoint": {
                    **original["checkpoint"],
                    "channel_values": {"messages": messages},
                },
            })

        await repository.release_execution(execution_id, "first", first.epoch)
        second = await repository.claim_execution(execution_id, "second", 45)
        await runner.run(second, inputs)
        result = await repository.get_execution(execution_id, "alice")
        assert result.outcome.value == "complete", result.failure_reason
        assert result.used_model_steps == model.calls == 2
        restored = await repository.get_file_graph_checkpoint(execution_id)
        assert restored["checkpoint"]["id"] != original["checkpoint"]["id"]
        artifacts = await repository.list_artifacts(execution_id)
        assert await store.get_bytes(artifacts[0]["object_key"]) == b"saved"

    try:
        asyncio.run(scenario())
    finally:
        repository.close()


@pytest.mark.skipif(not os.getenv("RUN_SANDBOX_TESTS"), reason="需要真实 Docker 沙箱")
@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
def test_http_cancel_stops_blocked_sandbox(tmp_path, backend):
    """验证取消回执持久化、无唤醒信号时收尾，以及旧执行无法提交成功。"""
    from uuid import uuid4

    import httpx

    from adapters.graph.unified_graph import UnifiedExecutionGraph
    from adapters.inbound.api import create_app
    from adapters.persistence.execution_repository import SqlAlchemyExecutionRepository
    from adapters.runtime.in_process_trigger import InProcessExecutionTrigger
    from application.agent_execution import AgentExecutionRunner
    from application.control import ExecutionControl
    from application.execution import run_with_lease
    from application.ports.execution_repository import (
        CreateExecutionCommand,
    )

    if backend == "postgresql" and not os.getenv("AGENT_WORKER_TEST_POSTGRES_DSN"):
        pytest.skip("需要临时 PostgreSQL")
    dsn = (
        os.environ["AGENT_WORKER_TEST_POSTGRES_DSN"] if backend == "postgresql"
        else f"sqlite:///{tmp_path / 'blocked.db'}"
    )
    repository = SqlAlchemyExecutionRepository.from_dsn(dsn)
    repository.start()
    execution_id = uuid4().hex
    inputs = ({"object_key": "input", "filename": "input.csv"},)

    class Store:
        async def get_bytes(self, key):
            return INPUTS[0]

    class Model:
        async def generate(self, *args):
            return ModelTurnResult("", ModelFinishReason.TOOL_CALLS, (
                ToolCallProposal("blocked", "bash", {"command":
                    "trap '' TERM; touch /work/started; sleep 5; touch /work/late; sleep 60"}),
            ))

    sandbox = SandboxSession("docker", [("input.csv", INPUTS[0])])
    graph = UnifiedExecutionGraph(lambda _: sandbox, Model(), 1000)
    files = AgentExecutionRunner(repository, graph, store=Store())

    async def scenario():
        old = None

        async def run(execution):
            nonlocal old
            old = execution
            await files.run(execution, inputs)

        trigger = InProcessExecutionTrigger(lambda _: run_with_lease(repository, "supervisor", execution_id, run))
        app = create_app(ExecutionControl(repository, trigger, max_model_steps=2), trigger=trigger)
        await repository.create_execution(CreateExecutionCommand(
            execution_id, "alice", execution_id, "d", "process", 2, file_inputs=inputs,
        ))
        work = asyncio.create_task(run_with_lease(repository, "supervisor", execution_id, run))
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
                headers={"X-User-ID": "alice"},
            ) as client:
                from adapters.sandbox.session import command

                async with asyncio.timeout(8):
                    while True:
                        rc, _ = await command("docker", "exec", sandbox.name, "test", "-e", "/work/started")
                        if rc == 0:
                            break
                        await asyncio.sleep(0.05)
                path = "/v1/executions/" + execution_id
                cancel = await client.post(path + "/controls", json={"request_id": "cancel", "action": "cancel"})
                assert cancel.status_code == 202
                assert cancel.json()["applied"] is False
                receipt = await client.get(path + "/controls/cancel")
                assert receipt.status_code == 200
                await asyncio.wait_for(work, timeout=4)
                assert (await client.get(path + "/controls/cancel")).json()["applied"] is True
                assert (await client.get(path)).json()["outcome"] == "canceled"
                assert (await command("docker", "inspect", sandbox.name))[0] != 0
                row = await repository.get_execution(execution_id, "alice")
                assert row.used_model_steps == 1
                assert old is not None
                assert not await repository.begin_tool_action(old, uuid4().hex, "write")
        finally:
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
            await trigger.close()

    try:
        asyncio.run(scenario())
    finally:
        repository.close()
