"""登录、身份、5 小时临时账号。"""

from __future__ import annotations

import secrets
import time
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field

from web_api.core.security import (
    TEMP_TTL,
    TEMP_USERNAME,
    _PASSWORD,
    _USERNAME,
    _issue_token,
    _temp,
    _temp_hash,
    _temp_match,
    _temp_password,
    _temp_remaining,
    _temp_view,
    _same,
    _verify_token,
    current_user,
    is_super,
    require_super_temp,
)

router = APIRouter()


class LoginBody(BaseModel):
    username: str = Field(default="")
    password: str = Field(default="")


# ────────────────────────────── 登录 ──────────────────────────────


@router.post("/api/auth/login")
def login(body: LoginBody = Body(...)) -> dict[str, Any]:
    """校验口令并签发 token：先认管理员，再认 5 小时临时账号。"""
    if _same(body.username, _USERNAME) and _same(body.password, _PASSWORD):
        return {
            "token": _issue_token(body.username),
            "username": body.username,
            "is_super": is_super(body.username),
        }
    # 临时账号：令牌有效期跟凭据剩余时间一致，凭据一作废令牌立刻跟着死
    if _temp_match(body.username, body.password):
        return {
            "token": _issue_token(TEMP_USERNAME, ttl=_temp_remaining()),
            "username": TEMP_USERNAME,
            "is_super": False,
        }
    # 用 401 + detail，前端 api.ts 对登录接口的 401 有专门处理，不会误清会话
    raise HTTPException(status_code=401, detail="token 或 key 错误")


@router.get("/api/auth/me")
def whoami(user: str = Depends(current_user)) -> dict[str, Any]:
    """回读当前登录身份。

    前端靠它决定要不要显示「上下文查看」——不用把 is_super 塞进 localStorage，
    后端才是唯一权威，免得本地那份被改一改就绕过了。
    """
    return {"ok": True, "username": user, "is_super": is_super(user)}


# ────────────────────────── 临时账号读写 ──────────────────────────


@router.post("/api/auth/temp")
def issue_temp(_user: str = Depends(require_super_temp)) -> dict[str, Any]:
    """生成一个 5 小时有效的临时账号，明文密码只在这一次返回。

    已有未过期且未作废的临时账号时不允许重复生成，必须先显式作废。
    """
    if _temp["hash"] and _temp["exp"] > time.time():
        raise HTTPException(status_code=409, detail="临时账号仍有效，请先作废再生成新的")
    pwd = _temp_password()
    salt = secrets.token_urlsafe(16)
    now = time.time()
    _temp.update(salt=salt, hash=_temp_hash(salt, pwd), created=now, exp=now + TEMP_TTL)
    return {**_temp_view(), "password": pwd}


@router.get("/api/auth/temp")
def get_temp(_user: str = Depends(require_super_temp)) -> dict[str, Any]:
    """回读当前临时账号状态（不含明文密码），用于刷新页面后恢复倒计时。"""
    return _temp_view()


@router.delete("/api/auth/temp")
def revoke_temp(_user: str = Depends(require_super_temp)) -> dict[str, Any]:
    """立即作废。

    凭据清掉后，临时账号的签名令牌在 _verify_token 里会因「凭据已失效」
    被整体拒绝，不需要单独维护吊销表。
    """
    _temp.update(salt="", hash="", created=0.0, exp=0.0)
    return {"ok": True}

