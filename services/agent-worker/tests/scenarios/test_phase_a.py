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

    monkeypatch.setattr("adapters.objects.minio_store.MinioFiles", lambda cfg: Store())
    settings = load_config(
        Path(__file__).parents[2] / "config/worker.example.yaml",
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
    from adapters.graph.file_graph import FileExecutionGraph
    from application.file_execution import FileExecutionRunner
    from core.execution import ExecutionState

    class Repository:
        committed = None

        async def commit_execution_step(self, command):
            self.committed = command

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

        async def run(self, *args, data=b""):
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
        epoch=0,
        intent_version=0,
        state=ExecutionState.RUNNING,
        goal="append",
        system_prompt=None,
        used_model_steps=0,
        max_model_steps=last_budget,
    )
    asyncio.run(
        FileExecutionRunner(
            repository, store, FileExecutionGraph(lambda inputs: sandbox, model, 1000)
        ).run(execution, [{"object_key": key, "filename": f"{key}.csv"} for key in ("0", "1")], explicit_rule=RULE)
    )
    assert repository.committed.outcome.value == expected_outcome
    assert model.calls == expected_calls
    if valid:
        artifact = repository.committed.artifact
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
    from adapters.graph.file_graph import validate_calls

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
            "exec_file_jobs",
            "exec_file_uploads",
            "exec_request_receipts",
            "sys_schema_migrations",
        } <= table_names
        assert not {"executions", "file_jobs", "request_receipts", "schema_migrations"} & table_names
        assert connection.scalar(text("SELECT MAX(version) FROM sys_schema_migrations")) == 3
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

    monkeypatch.setattr("adapters.objects.minio_store.MinioFiles", lambda cfg: Store())
    settings = load_config(
        Path(__file__).parents[2] / "config/worker.example.yaml",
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
