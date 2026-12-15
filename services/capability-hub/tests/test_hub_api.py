"""
模块定位：Skill Hub HTTP 全链路契约测试。
核心职责：使用 SQLite 内存库与内存对象存储替身，端到端验证技能发布、分类标签筛选排序、文件树预览、
          互动计数、直授与群组协作生命周期以及版本上下线/删除行为。
"""

from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

from fastapi.testclient import TestClient

from capability_hub.adapters.persistence.repository import SqlSkillHubRepository
from capability_hub.bootstrap.composition import create_app


class InMemoryObjectStore(dict):
    """测试用内存对象存储替身，实现与 MinIO 适配器相同的端口语义。"""

    def put_bytes(self, object_key: str, data: bytes, *, content_type: str) -> None:
        self[object_key] = data

    def get_bytes(self, object_key: str, *, max_bytes: int) -> bytes:
        data = self[object_key]
        return data[: max_bytes + 1]

    def ping(self) -> bool:
        return True


def _build_skill_zip(slug: str = "demo-skill", desc: str = "示例技能", extra_script: str = "print(1)\n") -> bytes:
    buf = BytesIO()
    with ZipFile(buf, "w") as zf:
        zf.writestr(
            f"{slug}/SKILL.md",
            f"---\nname: {slug}\ndescription: {desc}\ncategory: software-development\ntags: [python, automation]\n---\n\n# {slug}\n\n步骤一\n",
        )
        zf.writestr(f"{slug}/README.md", f"# {slug} 说明\n\n正文内容。\n")
        zf.writestr(f"{slug}/scripts/helper.py", extra_script)
    return buf.getvalue()


def _headers(user_id: str) -> dict[str, str]:
    return {"Authorization": "Bearer test-token", "X-User-Id": user_id}


def test_full_market_detail_preview_interactions_and_version_lifecycle():
    """验证发布、市场筛选排序、详情文件树预览、点赞收藏计数与版本上下线/删除链路。"""
    repo = SqlSkillHubRepository("sqlite://")
    store = InMemoryObjectStore()
    with TestClient(create_app(service_token="test-token", repository=repo, object_store=store)) as client:
        assert client.get("/health").json()["status"] == "ok"
        assert client.get("/skills").status_code == 401

        raw_v1 = _build_skill_zip("alpha-skill", "Alpha 描述")
        digest_v1 = sha256(raw_v1).hexdigest()

        # 校验 X-Checksum-SHA256 不一致被拒绝
        bad_hash = client.post(
            "/skills",
            headers={**_headers("alice"), "X-Checksum-SHA256": "0" * 64},
            data={"version": "1.0.0"},
            files={"file": ("alpha.zip", raw_v1, "application/zip")},
        )
        assert bad_hash.status_code == 422

        # 正常发布 v1.0.0
        pub_v1 = client.post(
            "/skills",
            headers={**_headers("alice"), "X-Checksum-SHA256": digest_v1},
            data={"version": "1.0.0", "display_name": "Alpha 助手", "changelog": "首次发布"},
            files={"file": ("alpha.zip", raw_v1, "application/zip")},
        )
        assert pub_v1.status_code == 201
        skill_id = pub_v1.json()["skill_id"]

        # 幂等重传同版本同摘要
        replay = client.post(
            "/skills",
            headers=_headers("alice"),
            data={"version": "1.0.0"},
            files={"file": ("alpha.zip", raw_v1, "application/zip")},
        )
        assert replay.status_code == 201
        assert replay.json()["sha256"] == digest_v1

        # 变更内容同版本触发 409 冲突
        raw_v1_diff = _build_skill_zip("alpha-skill", "改动后的内容")
        conflict = client.post(
            "/skills",
            headers=_headers("alice"),
            data={"version": "1.0.0"},
            files={"file": ("alpha.zip", raw_v1_diff, "application/zip")},
        )
        assert conflict.status_code == 409

        # 发布第二个技能与分类/标签统计校验
        raw_beta = _build_skill_zip("beta-skill", "Beta 工具")
        client.post(
            "/skills",
            headers=_headers("alice"),
            data={"version": "1.0.0", "tags": "rust, cli", "category_id": "automation-ops"},
            files={"file": ("beta.zip", raw_beta, "application/zip")},
        )
        cats = client.get("/skills/categories", headers=_headers("bob")).json()
        assert next(c for c in cats if c["category_id"] == "software-development")["count"] == 1
        assert next(c for c in cats if c["category_id"] == "automation-ops")["count"] == 1

        # 自定义分类发布、隔离与筛选验证
        raw_gamma = _build_skill_zip("gamma-skill", "自定义分类技能")
        gamma_pub = client.post(
            "/skills",
            headers=_headers("alice"),
            data={"version": "1.0.0", "category_id": "知识工程", "tags": "domain-kb", "visibility": "public"},
            files={"file": ("gamma.zip", raw_gamma, "application/zip")},
        )
        assert gamma_pub.status_code == 201
        assert gamma_pub.json()["category_id"] == "知识工程"
        assert gamma_pub.json()["category_name"] == "知识工程"

        raw_priv = _build_skill_zip("priv-skill", "私有分类技能")
        priv_pub = client.post(
            "/skills",
            headers=_headers("alice"),
            data={"version": "1.0.0", "category_id": "私有秘境", "visibility": "private"},
            files={"file": ("priv.zip", raw_priv, "application/zip")},
        )
        assert priv_pub.status_code == 201

        bob_cats = client.get("/skills/categories", headers=_headers("bob")).json()
        assert any(c["category_id"] == "知识工程" and c["count"] == 1 for c in bob_cats)
        assert all(c["category_id"] != "私有秘境" for c in bob_cats)

        filtered_gamma = client.get("/skills", params={"category_id": "知识工程"}, headers=_headers("bob")).json()
        assert filtered_gamma["total"] == 1
        assert filtered_gamma["items"][0]["name"] == "gamma-skill"

        tags = client.get("/skills/tags", headers=_headers("bob")).json()
        assert any(item["tag"] == "python" for item in tags)

        # 市场检索：按标签与排序分页
        listed = client.get(
            "/skills?tags=python&order_by=hot_score",
            headers=_headers("bob"),
        ).json()
        assert listed["total"] == 1
        assert listed["items"][0]["display_name"] == "Alpha 助手"

        # 详情、文件树预览与源码内容读取
        detail = client.get(f"/skills/{skill_id}", headers=_headers("bob")).json()
        assert detail["versions"][0]["changelog"] == "首次发布"
        files_tree = client.get(
            f"/skills/{skill_id}/versions/1.0.0/files?path=alpha-skill/scripts/helper.py",
            headers=_headers("bob"),
        ).json()
        assert files_tree["content"] == "print(1)\n"

        # 互动（浏览 + 点赞 + 收藏 + 下载）与热度变化
        assert client.post(f"/skills/{skill_id}/view", headers=_headers("bob")).json()["view_count"] == 1
        like_res = client.post(
            f"/skills/{skill_id}/interact",
            headers=_headers("bob"),
            json={"action_type": "like"},
        ).json()
        assert like_res["is_liked"] is True and like_res["like_count"] == 1
        star_res = client.post(
            f"/skills/{skill_id}/interact",
            headers=_headers("bob"),
            json={"action_type": "star"},
        ).json()
        assert star_res["is_starred"] is True and star_res["star_count"] == 1

        starred_mine = client.get("/skills?scope=starred", headers=_headers("bob")).json()
        assert [item["skill_id"] for item in starred_mine["items"]] == [skill_id]

        dl = client.get(f"/skills/{skill_id}/versions/1.0.0/download", headers=_headers("bob"))
        assert dl.status_code == 200
        assert dl.headers["x-skill-sha256"] == digest_v1
        after_dl = client.get(f"/skills/{skill_id}", headers=_headers("bob")).json()
        assert after_dl["install_count"] == 1
        assert after_dl["hot_score"] > 0

        # 版本下线、410 检查与删除
        assert (
            client.patch(
                f"/skills/{skill_id}/versions/1.0.0",
                headers=_headers("alice"),
                json={"is_available": False},
            ).status_code
            == 200
        )
        assert client.get(f"/skills/{skill_id}/versions/1.0.0/download", headers=_headers("bob")).status_code == 410
        assert client.delete(f"/skills/{skill_id}/versions/1.0.0", headers=_headers("alice")).json()["deleted"] == "all"
        assert client.get(f"/skills/{skill_id}", headers=_headers("bob")).status_code == 404


def test_groups_join_approval_and_protected_skill_sharing():
    """验证群组创建、入群申请审批、protected 技能授权群组以及授权前后权限切换。"""
    repo = SqlSkillHubRepository("sqlite://")
    store = InMemoryObjectStore()
    with TestClient(create_app(service_token="test-token", repository=repo, object_store=store)) as client:
        # 1. alice 发布 protected 技能
        raw = _build_skill_zip("team-skill", "团队技能")
        pub = client.post(
            "/skills",
            headers=_headers("alice"),
            data={"version": "1.0.0", "visibility": "protected"},
            files={"file": ("team.zip", raw, "application/zip")},
        )
        assert pub.status_code == 201
        skill_id = pub.json()["skill_id"]

        # bob 未获授权前可看目录但不能预览文件或下载
        assert client.get(f"/skills/{skill_id}/versions/1.0.0/download", headers=_headers("bob")).status_code == 403
        assert client.get(f"/skills/{skill_id}/versions/1.0.0/files", headers=_headers("bob")).status_code == 403

        # 2. alice 创建公开群组并授权该技能
        grp = client.post(
            "/groups",
            headers=_headers("alice"),
            json={"name": "AI 平台核心组", "description": "内部共享团队", "visibility": "listed"},
        )
        assert grp.status_code == 201
        group_id = grp.json()["group_id"]

        grant_res = client.post(
            f"/groups/{group_id}/grants",
            headers=_headers("alice"),
            json={"skill_id": skill_id},
        )
        assert grant_res.status_code == 201
        assert grant_res.json()["status"] == "approved"

        # 3. bob 发现群组、申请入群，alice 审批通过后 bob 自动获得下载权
        discover = client.get("/groups/discover", headers=_headers("bob")).json()
        assert [g["group_id"] for g in discover] == [group_id]

        req = client.post(
            f"/groups/{group_id}/join-requests",
            headers=_headers("bob"),
            json={"message": "申请加入"},
        )
        assert req.status_code == 201
        req_id = req.json()["request_id"]

        decide = client.post(
            f"/groups/{group_id}/join-requests/{req_id}/decision",
            headers=_headers("alice"),
            json={"status": "approved"},
        )
        assert decide.status_code == 200

        # 此时 bob 在群组内与下载端均已有权限
        group_skills = client.get(f"/skills?scope=group&group_id={group_id}", headers=_headers("bob")).json()
        assert [item["skill_id"] for item in group_skills["items"]] == [skill_id]
        assert client.get(f"/skills/{skill_id}/versions/1.0.0/download", headers=_headers("bob")).status_code == 200

        # 4. 撤销授权后权限立即回收
        revoke = client.delete(f"/groups/{group_id}/grants/{skill_id}", headers=_headers("alice"))
        assert revoke.status_code == 200
        assert client.get(f"/skills/{skill_id}/versions/1.0.0/download", headers=_headers("bob")).status_code == 403
