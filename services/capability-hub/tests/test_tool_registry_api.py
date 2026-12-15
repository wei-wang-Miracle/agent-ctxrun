"""
模块定位：Skill Hub Tool 注册中心（API as Tool）HTTP 全链路契约测试。
核心职责：使用 SQLite 内存库与内存对象存储替身，端到端验证 Schema v2 迁移与禁级联外键约束、
          Tool 注册校验（保留名/URL模板/参数绑定/写确认默认值）、凭据脱敏与 PATCH 保留、
          可见性/个人直授/群组审批/启停 410 与解散清理。
"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient
from sqlalchemy import inspect, text

from capability_hub.adapters.persistence.repository import (
    SKILL_SCHEMA_VERSION,
    SqlSkillHubRepository,
)
from capability_hub.bootstrap.composition import create_app


class InMemoryObjectStore(dict):
    """测试用内存对象存储替身。"""

    def put_bytes(self, object_key: str, data: bytes, *, content_type: str) -> None:
        self[object_key] = data

    def get_bytes(self, object_key: str, *, max_bytes: int) -> bytes:
        return self[object_key][: max_bytes + 1]

    def ping(self) -> bool:
        return True


def _headers(user_id: str) -> dict[str, str]:
    return {"Authorization": "Bearer test-token", "X-User-Id": user_id}


def _sample_tool_payload(**overrides) -> dict:
    base = {
        "name": "query_order",
        "display_name": "查询订单详情",
        "description": "根据订单号查询订单当前状态",
        "visibility": "protected",
        "status": "active",
        "http_method": "GET",
        "url_template": "https://api.example.com/orders/{order_id}",
        "parameters_schema_json": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "订单号"},
                "verbose": {"type": "boolean"},
            },
            "required": ["order_id"],
            "additionalProperties": False,
        },
        "param_bindings_json": {
            "order_id": "path",
            "verbose": "query",
        },
        "static_headers_json": {"Accept": "application/json"},
        "auth_headers_json": {"Authorization": "Bearer super-secret-token"},
        "auth_query_json": {"access_code": "secret-query-code"},
        "side_effect": "read",
        "idempotent": True,
        "timeout_seconds": 15.0,
        "max_response_bytes": 1048576,
    }
    base.update(overrides)
    return base


def test_tool_crud_and_reserved_name_validation():
    """验证 Schema v3 建表（禁级联外键）、Tool CRUD、默认值与参数/URL/保留名 422 校验。"""
    repo = SqlSkillHubRepository("sqlite://")
    store = InMemoryObjectStore()
    assert SKILL_SCHEMA_VERSION == 3

    # 校验迁移版本记录与外键禁止 ON DELETE CASCADE
    with repo._engine.connect() as conn:
        versions = set(
            conn.scalars(text("SELECT version FROM skill_schema_migrations")).all()
        )
        assert {1, 2, 3}.issubset(versions)

    insp = inspect(repo._engine)
    for table_name in ("tool_assets", "tool_user_grants", "tool_group_grants"):
        assert insp.has_table(table_name)
        for fk in insp.get_foreign_keys(table_name):
            assert (fk.get("options") or {}).get("ondelete") != "CASCADE"

    with TestClient(
        create_app(service_token="test-token", repository=repo, object_store=store)
    ) as client:
        # 1. 未携带鉴权头返回 401
        assert client.get("/tools").status_code == 401
        assert (
            client.get("/tools", headers={"Authorization": "Bearer wrong", "X-User-Id": "alice"}).status_code
            == 401
        )
        assert (
            client.get("/tools", headers={"Authorization": "Bearer test-token", "X-User-Id": "../bad"}).status_code
            == 401
        )

        # 2. 创建读操作工具：未显式传 require_confirmation 时默认 False
        read_res = client.post("/tools", headers=_headers("alice"), json=_sample_tool_payload())
        assert read_res.status_code == 201
        read_tool = read_res.json()
        assert read_tool["tool_id"].startswith("tool_")
        assert read_tool["require_confirmation"] is False
        assert read_tool["can_invoke"] is True

        # 3. 创建写操作工具：未显式传 require_confirmation 时默认 True
        write_payload = _sample_tool_payload(
            name="create_order",
            display_name="创建订单",
            http_method="POST",
            url_template="https://api.example.com/orders",
            parameters_schema_json={
                "type": "object",
                "properties": {"sku": {"type": "string"}},
                "required": ["sku"],
                "additionalProperties": False,
            },
            param_bindings_json={"sku": "body"},
            side_effect="write",
        )
        write_res = client.post("/tools", headers=_headers("alice"), json=write_payload)
        assert write_res.status_code == 201
        write_tool = write_res.json()
        assert write_tool["require_confirmation"] is True
        assert write_tool["side_effect"] == "write"

        # 4. 同作者重名返回 409，不同作者允许同名 201
        dup_res = client.post("/tools", headers=_headers("alice"), json=_sample_tool_payload())
        assert dup_res.status_code == 409
        other_author = client.post("/tools", headers=_headers("bob"), json=_sample_tool_payload())
        assert other_author.status_code == 201

        # 5. 非法输入校验（保留名、协议、Host 占位符、路径绑定缺失、GET 带 body 等）返回 422
        invalid_cases = [
            # 内置保留工具名
            _sample_tool_payload(name="bash"),
            _sample_tool_payload(name="api_request"),
            _sample_tool_payload(name="web_search"),
            # 非法 slug
            _sample_tool_payload(name="QueryOrder"),
            _sample_tool_payload(name="1bad"),
            # 非 http/https
            _sample_tool_payload(name="bad_scheme", url_template="ftp://api.example.com/orders/{order_id}"),
            # Host / port 含占位符
            _sample_tool_payload(name="host_tmpl", url_template="https://{host}/orders/{order_id}"),
            _sample_tool_payload(name="sub_tmpl", url_template="https://api.{env}.com/orders/{order_id}"),
            _sample_tool_payload(
                name="port_tmpl", url_template="https://api.example.com:{port}/orders/{order_id}"
            ),
            # 路径占位符未在 param_bindings_json 声明为 path
            _sample_tool_payload(
                name="unbound_path",
                param_bindings_json={"order_id": "query", "verbose": "query"},
            ),
            # param_bindings 含不存在于 properties 的参数
            _sample_tool_payload(
                name="unknown_prop_bind",
                param_bindings_json={"order_id": "path", "ghost": "query"},
            ),
            # GET 方法绑定 body
            _sample_tool_payload(
                name="get_with_body",
                url_template="https://api.example.com/orders",
                parameters_schema_json={
                    "type": "object",
                    "properties": {"payload": {"type": "object"}},
                    "required": [],
                    "additionalProperties": False,
                },
                param_bindings_json={"payload": "body"},
            ),
            # 超时与字节上限越界
            _sample_tool_payload(name="bad_timeout", timeout_seconds=0.5),
            _sample_tool_payload(name="bad_max_bytes", max_response_bytes=3 * 1024 * 1024),
        ]
        for case in invalid_cases:
            bad = client.post("/tools", headers=_headers("alice"), json=case)
            assert bad.status_code == 422, f"预期 422 但得到 {bad.status_code}：{case['name']}"

        # 6. 列表检索筛选、停用与删除
        mine_writes = client.get(
            "/tools?scope=mine&side_effect=write&search_keyword=创建",
            headers=_headers("alice"),
        )
        assert mine_writes.status_code == 200
        assert mine_writes.json()["total"] == 1
        assert mine_writes.json()["items"][0]["tool_id"] == write_tool["tool_id"]

        disabled = client.patch(
            f"/tools/{read_tool['tool_id']}",
            headers=_headers("alice"),
            json={"status": "disabled"},
        )
        assert disabled.status_code == 200
        assert disabled.json()["status"] == "disabled"
        assert disabled.json()["can_invoke"] is False

        deleted = client.delete(f"/tools/{read_tool['tool_id']}", headers=_headers("alice"))
        assert deleted.status_code == 200
        assert deleted.json() == {"deleted": True, "tool_id": read_tool["tool_id"]}
        assert client.get(f"/tools/{read_tool['tool_id']}", headers=_headers("alice")).status_code == 404


def test_tool_auth_masking_and_partial_patch_preserves_secrets():
    """验证列表与详情零明文泄漏、PATCH 未传凭据保留原值及显式增量更新/删除键语义。"""
    repo = SqlSkillHubRepository("sqlite://")
    store = InMemoryObjectStore()
    secret_header_val = "Bearer top-secret-xyz"
    secret_header_key2 = "k-987654"
    secret_query_val = "q-secret-456"

    with TestClient(
        create_app(service_token="test-token", repository=repo, object_store=store)
    ) as client:
        created = client.post(
            "/tools",
            headers=_headers("alice"),
            json=_sample_tool_payload(
                auth_headers_json={
                    "Authorization": secret_header_val,
                    "X-Api-Key": secret_header_key2,
                },
                auth_query_json={"access_code": secret_query_val},
            ),
        )
        assert created.status_code == 201
        tool_id = created.json()["tool_id"]

        # 1. 创建/详情/列表响应均严禁包含任何明文值或 auth_*_json 字段，且结构一致
        list_res = client.get("/tools", headers=_headers("alice"))
        detail_res = client.get(f"/tools/{tool_id}", headers=_headers("alice"))
        assert list_res.status_code == 200 and detail_res.status_code == 200
        list_item = list_res.json()["items"][0]
        detail_item = detail_res.json()

        for obj in (created.json(), list_item, detail_item):
            dumped = json.dumps(obj, ensure_ascii=False)
            assert secret_header_val not in dumped
            assert secret_header_key2 not in dumped
            assert secret_query_val not in dumped
            assert "auth_headers_json" not in obj
            assert "auth_query_json" not in obj
            assert obj["auth_headers_masked"] == {"Authorization": "****", "X-Api-Key": "****"}
            assert obj["auth_query_masked"] == {"access_code": "****"}
            assert obj["auth_header_keys"] == ["Authorization", "X-Api-Key"]
            assert obj["auth_query_keys"] == ["access_code"]
        assert set(list_item.keys()) == set(detail_item.keys())

        # 2. PATCH 仅改 description，不传 auth_*：必须保留原明文凭据
        patch_desc = client.patch(
            f"/tools/{tool_id}",
            headers=_headers("alice"),
            json={"description": "仅修改说明文本，不改凭据"},
        )
        assert patch_desc.status_code == 200
        assert patch_desc.json()["description"] == "仅修改说明文本，不改凭据"
        assert patch_desc.json()["auth_headers_masked"] == {
            "Authorization": "****",
            "X-Api-Key": "****",
        }

        runtime_1 = client.get(f"/tools/{tool_id}/runtime-spec", headers=_headers("alice"))
        assert runtime_1.status_code == 200
        assert runtime_1.json()["auth_headers_json"] == {
            "Authorization": secret_header_val,
            "X-Api-Key": secret_header_key2,
        }
        assert runtime_1.json()["auth_query_json"] == {"access_code": secret_query_val}

        # 3. PATCH 传入空字符串 "" 时返回 422，且不破坏原凭据
        empty_val_patch = client.patch(
            f"/tools/{tool_id}",
            headers=_headers("alice"),
            json={"auth_headers_json": {"X-Api-Key": ""}},
        )
        assert empty_val_patch.status_code == 422

        # 4. PATCH 增量覆盖、null 删除与 remove_*_keys 显式删除
        patch_auth = client.patch(
            f"/tools/{tool_id}",
            headers=_headers("alice"),
            json={
                "auth_headers_json": {
                    "Authorization": None,
                    "X-Api-Key": "k-rotated",
                    "X-Tenant": "t-100",
                },
                "remove_auth_query_keys": ["access_code"],
            },
        )
        assert patch_auth.status_code == 200
        assert patch_auth.json()["auth_headers_masked"] == {
            "X-Api-Key": "****",
            "X-Tenant": "****",
        }
        assert patch_auth.json()["auth_query_masked"] == {}

        runtime_2 = client.get(f"/tools/{tool_id}/runtime-spec", headers=_headers("alice"))
        assert runtime_2.status_code == 200
        assert runtime_2.json()["auth_headers_json"] == {
            "X-Api-Key": "k-rotated",
            "X-Tenant": "t-100",
        }
        assert runtime_2.json()["auth_query_json"] == {}

        # 5. 非作者编辑返回 403，空 PATCH / null 字段 / 同名冲突 / 方法绑定冲突返回 422/409
        assert (
            client.patch(
                f"/tools/{tool_id}",
                headers=_headers("bob"),
                json={"description": "越权修改"},
            ).status_code
            == 403
        )
        assert client.patch(f"/tools/{tool_id}", headers=_headers("alice"), json={}).status_code == 422
        assert (
            client.patch(f"/tools/{tool_id}", headers=_headers("alice"), json={"description": None}).status_code
            == 422
        )
        # static_headers_json 与 auth_headers_json 大小写冲突拦截
        assert (
            client.patch(
                f"/tools/{tool_id}",
                headers=_headers("alice"),
                json={"static_headers_json": {"x-api-key": "conflict"}},
            ).status_code
            == 422
        )
        # 注册第二个工具验证 PATCH 改名冲突返回 409，以及 POST 改 GET 保留 body 绑定返回 422
        second = client.post(
            "/tools",
            headers=_headers("alice"),
            json=_sample_tool_payload(
                name="create_item",
                http_method="POST",
                url_template="https://api.example.com/items",
                parameters_schema_json={
                    "type": "object",
                    "properties": {"body_data": {"type": "object"}},
                    "required": ["body_data"],
                    "additionalProperties": False,
                },
                param_bindings_json={"body_data": "body"},
            ),
        )
        assert second.status_code == 201
        second_id = second.json()["tool_id"]
        assert (
            client.patch(
                f"/tools/{second_id}",
                headers=_headers("alice"),
                json={"name": "query_order"},
            ).status_code
            == 409
        )
        assert (
            client.patch(
                f"/tools/{second_id}",
                headers=_headers("alice"),
                json={"http_method": "GET"},
            ).status_code
            == 422
        )


def test_tool_visibility_user_and_group_grants():
    """验证 private/protected/public 可见性、个人直授、群组审批、停用 410 与解散/删除清理。"""
    repo = SqlSkillHubRepository("sqlite://")
    store = InMemoryObjectStore()

    with TestClient(
        create_app(service_token="test-token", repository=repo, object_store=store)
    ) as client:
        # 1. private 工具对他人不可感知（404）
        priv_res = client.post(
            "/tools",
            headers=_headers("alice"),
            json=_sample_tool_payload(name="alice_private", visibility="private"),
        )
        assert priv_res.status_code == 201
        priv_id = priv_res.json()["tool_id"]
        assert client.get(f"/tools/{priv_id}", headers=_headers("bob")).status_code == 404
        assert client.get(f"/tools/{priv_id}/runtime-spec", headers=_headers("bob")).status_code == 404
        assert client.patch(f"/tools/{priv_id}", headers=_headers("bob"), json={"description": "x"}).status_code == 404
        assert client.delete(f"/tools/{priv_id}", headers=_headers("bob")).status_code == 404
        assert client.get(f"/tools/{priv_id}/runtime-spec", headers=_headers("alice")).status_code == 200

        # 2. protected 工具：未授权可见不可调（403），且 public/private 不允许个人直授（422）
        pub_res = client.post(
            "/tools",
            headers=_headers("alice"),
            json=_sample_tool_payload(name="alice_public", visibility="public"),
        )
        pub_id = pub_res.json()["tool_id"]
        assert client.put(f"/tools/{pub_id}/grants/bob", headers=_headers("alice")).status_code == 422
        assert client.put(f"/tools/{priv_id}/grants/bob", headers=_headers("alice")).status_code == 422

        prot_res = client.post(
            "/tools",
            headers=_headers("alice"),
            json=_sample_tool_payload(name="alice_protected", visibility="protected"),
        )
        assert prot_res.status_code == 201
        prot_id = prot_res.json()["tool_id"]

        bob_detail = client.get(f"/tools/{prot_id}", headers=_headers("bob"))
        assert bob_detail.status_code == 200
        assert bob_detail.json()["can_invoke"] is False
        assert client.get(f"/tools/{prot_id}/runtime-spec", headers=_headers("bob")).status_code == 403

        # 3. 个人直授授予与撤销
        grant_bob = client.put(f"/tools/{prot_id}/grants/bob", headers=_headers("alice"))
        assert grant_bob.status_code == 200
        grants_list = client.get(f"/tools/{prot_id}/grants", headers=_headers("alice")).json()
        assert len(grants_list["items"]) == 1
        assert grants_list["items"][0]["grantee_user_id"] == "bob"
        assert grants_list["items"][0]["granted_by_user_id"] == "alice"

        assert client.get(f"/tools/{prot_id}/runtime-spec", headers=_headers("bob")).status_code == 200
        bob_usable = client.get("/tools?scope=usable", headers=_headers("bob")).json()["items"]
        assert prot_id in {item["tool_id"] for item in bob_usable}

        revoke_bob = client.delete(f"/tools/{prot_id}/grants/bob", headers=_headers("alice"))
        assert revoke_bob.status_code == 200
        assert client.get(f"/tools/{prot_id}/runtime-spec", headers=_headers("bob")).status_code == 403

        # 4. 群组授权：由 charlie 建群、bob 入群，alice 提交待审批，charlie 审批后 bob 获得调用权
        grp = client.post(
            "/groups",
            headers=_headers("charlie"),
            json={"name": "研发工具组", "description": "共享内部 API 工具", "visibility": "listed"},
        )
        assert grp.status_code == 201
        group_id = grp.json()["group_id"]
        assert (
            client.put(
                f"/groups/{group_id}/members",
                headers=_headers("charlie"),
                json={"user_id": "bob", "role": "member"},
            ).status_code
            == 200
        )

        # private 工具不可授权给群组（422）
        assert (
            client.post(
                f"/groups/{group_id}/tool-grants",
                headers=_headers("alice"),
                json={"tool_id": priv_id},
            ).status_code
            == 422
        )

        # 非群成员查看群授权列表返回 403
        assert client.get(f"/groups/{group_id}/tool-grants", headers=_headers("alice")).status_code == 403

        # alice（非群主）发起授权申请 -> pending，重复申请返回 409
        grp_grant = client.post(
            f"/groups/{group_id}/tool-grants",
            headers=_headers("alice"),
            json={"tool_id": prot_id},
        )
        assert grp_grant.status_code == 201
        assert grp_grant.json()["status"] == "pending"
        assert (
            client.post(
                f"/groups/{group_id}/tool-grants",
                headers=_headers("alice"),
                json={"tool_id": prot_id},
            ).status_code
            == 409
        )
        assert client.get(f"/tools/{prot_id}/runtime-spec", headers=_headers("bob")).status_code == 403

        # 非群主不可审批（403）；群主可查看 pending 队列，普通成员传 status=pending 仅可见 approved
        assert (
            client.post(
                f"/groups/{group_id}/tool-grants/{prot_id}/decision",
                headers=_headers("bob"),
                json={"status": "approved"},
            ).status_code
            == 403
        )
        owner_pending = client.get(
            f"/groups/{group_id}/tool-grants?status=pending", headers=_headers("charlie")
        )
        assert owner_pending.status_code == 200
        assert [item["tool_id"] for item in owner_pending.json()] == [prot_id]
        member_pending = client.get(
            f"/groups/{group_id}/tool-grants?status=pending", headers=_headers("bob")
        )
        assert member_pending.status_code == 200
        assert member_pending.json() == []

        # 拒绝后允许作者重新申请，群主审批通过后 bob 立即可调用（200）
        assert (
            client.post(
                f"/groups/{group_id}/tool-grants/{prot_id}/decision",
                headers=_headers("charlie"),
                json={"status": "rejected"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/groups/{group_id}/tool-grants",
                headers=_headers("alice"),
                json={"tool_id": prot_id},
            ).status_code
            == 201
        )
        decide = client.post(
            f"/groups/{group_id}/tool-grants/{prot_id}/decision",
            headers=_headers("charlie"),
            json={"status": "approved"},
        )
        assert decide.status_code == 200
        assert decide.json()["status"] == "approved"

        # 群主将自己名下 Tool 授权给自己的群组应直接变为 approved
        charlie_tool = client.post(
            "/tools",
            headers=_headers("charlie"),
            json=_sample_tool_payload(name="charlie_team_tool", visibility="protected"),
        ).json()
        self_grant = client.post(
            f"/groups/{group_id}/tool-grants",
            headers=_headers("charlie"),
            json={"tool_id": charlie_tool["tool_id"]},
        )
        assert self_grant.status_code == 201
        assert self_grant.json()["status"] == "approved"
        assert client.get(f"/tools/{charlie_tool['tool_id']}/runtime-spec", headers=_headers("bob")).status_code == 200
        assert client.delete(
            f"/groups/{group_id}/tool-grants/{charlie_tool['tool_id']}",
            headers=_headers("charlie"),
        ).status_code == 200
        assert client.get(f"/tools/{charlie_tool['tool_id']}/runtime-spec", headers=_headers("bob")).status_code == 403

        group_tools = client.get(f"/tools?scope=group&group_id={group_id}", headers=_headers("bob")).json()
        assert [item["tool_id"] for item in group_tools["items"]] == [prot_id]
        assert client.get(f"/tools/{prot_id}/runtime-spec", headers=_headers("bob")).status_code == 200

        # 5. 停用后 runtime-spec 对作者与已授权群成员均返回 410
        assert (
            client.patch(
                f"/tools/{prot_id}",
                headers=_headers("alice"),
                json={"status": "disabled"},
            ).status_code
            == 200
        )
        assert client.get(f"/tools/{prot_id}/runtime-spec", headers=_headers("alice")).status_code == 410
        assert client.get(f"/tools/{prot_id}/runtime-spec", headers=_headers("bob")).status_code == 410

        # 重新启用后恢复 200
        assert (
            client.patch(
                f"/tools/{prot_id}",
                headers=_headers("alice"),
                json={"status": "active"},
            ).status_code
            == 200
        )
        assert client.get(f"/tools/{prot_id}/runtime-spec", headers=_headers("bob")).status_code == 200

        # 6. 解散群组显式清理 tool_group_grants 并回收群成员调用权
        assert client.delete(f"/groups/{group_id}", headers=_headers("charlie")).status_code == 200
        assert client.get(f"/tools/{prot_id}/runtime-spec", headers=_headers("bob")).status_code == 403
        with repo._engine.connect() as conn:
            cnt = conn.scalar(
                text("SELECT COUNT(*) FROM tool_group_grants WHERE group_id = :gid"),
                {"gid": group_id},
            )
            assert cnt == 0

        # 7. 删除工具事务内先删 tool_user_grants / tool_group_grants 再删 tool_assets
        assert client.put(f"/tools/{prot_id}/grants/bob", headers=_headers("alice")).status_code == 200
        assert client.delete(f"/tools/{prot_id}", headers=_headers("alice")).status_code == 200
        with repo._engine.connect() as conn:
            assert (
                conn.scalar(
                    text("SELECT COUNT(*) FROM tool_user_grants WHERE tool_id = :tid"),
                    {"tid": prot_id},
                )
                == 0
            )
            assert (
                conn.scalar(
                    text("SELECT COUNT(*) FROM tool_assets WHERE tool_id = :tid"),
                    {"tid": prot_id},
                )
                == 0
            )


def test_schema_v1_to_v2_incremental_migration(tmp_path):
    """验证已有 Schema v1 数据库平滑增量升级至 v2 时保留旧数据并补建 tool_* 表。"""
    db_path = tmp_path / "legacy_v1.db"
    dsn = f"sqlite:///{db_path}"

    # 第一步：模拟已有 v1 库（仅含 skill_* 表与 version=1 迁移记录，不含 tool_* 表）
    from sqlalchemy import create_engine

    from capability_hub.adapters.persistence.repository import (
        skill_groups,
        skill_schema_migrations,
    )

    legacy_engine = create_engine(dsn)
    skill_schema_migrations.create(legacy_engine)
    skill_groups.create(legacy_engine)
    with legacy_engine.begin() as conn:
        conn.execute(
            skill_schema_migrations.insert().values(
                version=1, applied_at="2026-12-01T00:00:00+00:00"
            )
        )
    legacy_engine.dispose()

    # 第二步：初始化 v2 仓储，验证自动补建 tool_* 表并登记 version=2，且不重复插入 version=1
    repo = SqlSkillHubRepository(dsn)
    try:
        insp = inspect(repo._engine)
        for table_name in ("tool_assets", "tool_user_grants", "tool_group_grants"):
            assert insp.has_table(table_name)
        with repo._engine.connect() as conn:
            versions = sorted(
                conn.scalars(text("SELECT version FROM skill_schema_migrations")).all()
            )
            assert versions == [1, 2, 3]
    finally:
        repo.close()


def test_tool_invalid_url_port_and_group_grant_visibility_downgrade():
    """验证非法 URL/端口返回 422 而非 500，且 Tool 降级为 private 后群成员无法在群授权列表中看到。"""
    repo = SqlSkillHubRepository("sqlite://")
    store = InMemoryObjectStore()
    with TestClient(
        create_app(service_token="test-token", repository=repo, object_store=store)
    ) as client:
        for bad_url in (
            "https://[bad/orders",
            "https://api.example.com:abc/orders",
            "https://api.example.com:99999/orders",
        ):
            bad_resp = client.post(
                "/tools",
                json=_sample_tool_payload(name="bad_url_tool", url_template=bad_url),
                headers=_headers("alice"),
            )
            assert bad_resp.status_code == 422

        # 创建群组并加入 bob
        grp = client.post(
            "/groups",
            json={"name": "vis-grp", "description": "vis", "visibility": "listed"},
            headers=_headers("charlie"),
        )
        assert grp.status_code == 201
        group_id = grp.json()["group_id"]
        assert (
            client.put(
                f"/groups/{group_id}/members",
                json={"user_id": "bob", "role": "member"},
                headers=_headers("charlie"),
            ).status_code
            == 200
        )

        # alice 创建 protected 工具并授权给群组（charlie 审批通过），然后降级为 private
        tool = client.post(
            "/tools",
            json=_sample_tool_payload(name="downgrade_tool", visibility="protected"),
            headers=_headers("alice"),
        )
        assert tool.status_code == 201
        tool_id = tool.json()["tool_id"]
        assert (
            client.post(
                f"/groups/{group_id}/tool-grants",
                json={"tool_id": tool_id},
                headers=_headers("alice"),
            ).status_code
            == 201
        )
        assert (
            client.post(
                f"/groups/{group_id}/tool-grants/{tool_id}/decision",
                json={"status": "approved"},
                headers=_headers("charlie"),
            ).status_code
            == 200
        )

        # 降级前 bob 可在群组授权列表看到
        before = client.get(f"/groups/{group_id}/tool-grants", headers=_headers("bob"))
        assert before.status_code == 200
        assert [item["tool_id"] for item in before.json()] == [tool_id]

        # 降级为 private 后 bob 不应再看到该工具元数据
        assert (
            client.patch(
                f"/tools/{tool_id}",
                json={"visibility": "private"},
                headers=_headers("alice"),
            ).status_code
            == 200
        )
        after = client.get(f"/groups/{group_id}/tool-grants", headers=_headers("bob"))
        assert after.status_code == 200
        assert after.json() == []


def test_tool_custom_categories_tags_filtering_and_v2_to_v3_migration(tmp_path):
    """验证 Tool 自定义分类/标签 CRUD、隐私隔离聚合、多维检索与 v2→v3 增量加列迁移。"""
    from sqlalchemy import create_engine

    # 1. 构造模拟 v2 旧表结构（无 category_id / tags_json 列），验证确保不丢旧数据并自动升级到 v3
    db_file = tmp_path / "legacy_v2.db"
    dsn = f"sqlite:///{db_file}"
    legacy_engine = create_engine(dsn)
    with legacy_engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE skill_schema_migrations ("
                "version INTEGER PRIMARY KEY, applied_at VARCHAR(64) NOT NULL)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO skill_schema_migrations (version, applied_at) "
                "VALUES (1, '2026-12-01T00:00:00+00:00'), (2, '2026-12-10T00:00:00+00:00')"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE tool_assets ("
                "tool_id VARCHAR(64) PRIMARY KEY, "
                "owner_user_id VARCHAR(64) NOT NULL, "
                "name VARCHAR(64) NOT NULL, "
                "display_name VARCHAR(128) NOT NULL, "
                "description TEXT NOT NULL, "
                "visibility VARCHAR(16) NOT NULL, "
                "status VARCHAR(16) NOT NULL, "
                "http_method VARCHAR(10) NOT NULL, "
                "url_template VARCHAR(1024) NOT NULL, "
                "parameters_schema_json JSON NOT NULL, "
                "param_bindings_json JSON NOT NULL, "
                "static_headers_json JSON NOT NULL, "
                "auth_headers_json JSON NOT NULL, "
                "auth_query_json JSON NOT NULL, "
                "side_effect VARCHAR(16) NOT NULL, "
                "require_confirmation BOOLEAN NOT NULL, "
                "idempotent BOOLEAN NOT NULL, "
                "timeout_seconds FLOAT NOT NULL, "
                "max_response_bytes INTEGER NOT NULL, "
                "created_at VARCHAR(64) NOT NULL, "
                "updated_at VARCHAR(64) NOT NULL)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO tool_assets VALUES ("
                "'tool_legacy_1', 'alice', 'legacy_kb', '历史知识库', '旧版工具', "
                "'public', 'active', 'GET', 'https://kb.example.com/list', "
                ":schema_json, "
                "'{}', '{}', '{}', '{}', 'read', 0, 1, 15.0, 1048576, "
                "'2026-12-10T00:00:00+00:00', '2026-12-10T00:00:00+00:00')"
            ),
            {
                "schema_json": '{"type":"object","properties":{},"required":[],"additionalProperties":false}',
            },
        )
    legacy_engine.dispose()

    repo = SqlSkillHubRepository(dsn)
    store = InMemoryObjectStore()
    try:
        cols = {col["name"] for col in inspect(repo._engine).get_columns("tool_assets")}
        assert {"category_id", "tags_json"}.issubset(cols)
        with repo._engine.connect() as conn:
            versions = sorted(conn.scalars(text("SELECT version FROM skill_schema_migrations")).all())
            assert versions == [1, 2, 3]

        with TestClient(
            create_app(service_token="test-token", repository=repo, object_store=store)
        ) as client:
            # 旧记录自动归为 general / 通用能力
            legacy_detail = client.get("/tools/tool_legacy_1", headers=_headers("bob")).json()
            assert legacy_detail["category_id"] == "general"
            assert legacy_detail["category_name"] == "通用能力"
            assert legacy_detail["tags"] == []

            # alice 注册自定义分类 public 工具 + 仅 alice 可见的 private 工具
            pub_resp = client.post(
                "/tools",
                json=_sample_tool_payload(
                    name="kb_search",
                    display_name="知识库检索",
                    category_id="知识检索",
                    tags=["知识库", "cnht", "知识库"],
                    visibility="public",
                    url_template="https://ai.cnht.com.cn/api/open/kb/{order_id}/retrieval",
                ),
                headers=_headers("alice"),
            )
            assert pub_resp.status_code == 201
            pub_data = pub_resp.json()
            assert pub_data["category_id"] == "知识检索"
            assert pub_data["category_name"] == "知识检索"
            assert pub_data["tags"] == ["知识库", "cnht"]

            priv_resp = client.post(
                "/tools",
                json=_sample_tool_payload(
                    name="secret_hr",
                    display_name="私有薪酬接口",
                    category_id="机密人事",
                    visibility="private",
                ),
                headers=_headers("alice"),
            )
            assert priv_resp.status_code == 201

            # 禁用保留字 all 作为分类
            bad_cat = client.post(
                "/tools",
                json=_sample_tool_payload(name="bad_cat_tool", category_id="all"),
                headers=_headers("alice"),
            )
            assert bad_cat.status_code == 422

            # bob 看不到 alice 私有分类“机密人事”，能看到“知识检索”与“通用能力”
            bob_cats = client.get("/tools/categories", headers=_headers("bob")).json()
            assert [c["category_id"] for c in bob_cats] == ["知识检索", "general"]

            # 按自定义分类、tag、URL 关键词筛选
            by_cat = client.get(
                "/tools",
                params={"category_id": "知识检索", "tag": "CNHT", "search_keyword": "ai.cnht.com.cn"},
                headers=_headers("bob"),
            ).json()
            assert by_cat["total"] == 1
            assert by_cat["items"][0]["name"] == "kb_search"

            # PATCH 修改分类与标签，且不破坏原鉴权凭据
            patched = client.patch(
                f"/tools/{pub_data['tool_id']}",
                json={"category_id": "企业知识库", "tags": ["kb-v2"]},
                headers=_headers("alice"),
            )
            assert patched.status_code == 200
            assert patched.json()["category_id"] == "企业知识库"
            assert patched.json()["tags"] == ["kb-v2"]
    finally:
        repo.close()
