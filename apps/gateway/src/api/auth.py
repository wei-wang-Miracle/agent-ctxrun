"""开发态签名 Cookie，浏览器传入的身份头不参与鉴权。"""

import base64
import hashlib
import hmac
import json
import time

from fastapi import HTTPException, Request

COOKIE = "ctxrun_session"
LIFETIME = 86400


def sign(user_id: str, secret: bytes) -> str:
    """签发一天有效的用户身份。"""
    payload = base64.urlsafe_b64encode(
        json.dumps(
            {"user_id": user_id, "expires": int(time.time()) + LIFETIME}
        ).encode()
    ).decode()
    return (
        payload + "." + hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    )


def identity(request: Request) -> str:
    """验签和时效校验后才将身份交给应用层。"""
    token = request.cookies.get(COOKIE, "")
    try:
        payload, signature = token.rsplit(".", 1)
        expected = hmac.new(
            request.app.state.cookie_secret, payload.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("signature")
        data = json.loads(base64.urlsafe_b64decode(payload))
        if (
            data["expires"] <= time.time()
            or not isinstance(data["user_id"], str)
            or not data["user_id"]
        ):
            raise ValueError("expired")
        return data["user_id"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(401, "authentication_required") from None
