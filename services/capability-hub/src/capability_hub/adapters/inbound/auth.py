"""
模块定位：Skill Hub adapters/inbound —— 可信调用方鉴权与用户身份提取。
核心职责：校验 Gateway/Worker 传入的共享服务令牌（`Authorization: Bearer <SKILL_HUB_TOKEN>`）并提取 `X-User-Id`。
设计边界：本服务不独立管理登录口令或浏览器 Cookie，仅接受持有服务密钥的可信调用方转交的用户身份。
协作关系：作为 FastAPI `Depends` 挂载于 `skills.py`、`groups.py` 与 `tools.py` 路由。
"""

from __future__ import annotations

from hmac import compare_digest

from fastapi import Header, HTTPException, Request

from capability_hub.core.domain import SkillDomainError
from capability_hub.core.rules import validate_user_id


def require_caller_user(
    request: Request,
    authorization: str = Header(default=""),
    x_user_id: str = Header(default=""),
) -> str:
    """
    功能：校验可信服务令牌与调用用户账号格式并返回合法 `user_id`。
    作用：阻止未授权直连端口或通过空白/非法 `X-User-Id` 伪造用户身份的请求。
    """
    expected = f"Bearer {request.app.state.service_token}".encode("utf-8")
    if not compare_digest(authorization.encode("utf-8"), expected):
        raise HTTPException(status_code=401, detail="Skill Hub 服务鉴权无效")
    try:
        return validate_user_id(x_user_id, field_name="X-User-Id")
    except SkillDomainError as err:
        raise HTTPException(status_code=401, detail="缺少或非法的 X-User-Id 身份标识") from err


# 对外兼容别名：供 Tool 注册中心路由及新契约文档直接引用
require_hub_user = require_caller_user
