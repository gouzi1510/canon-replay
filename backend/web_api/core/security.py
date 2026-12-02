"""鉴权：令牌、5 小时临时账号、超管校验。

约定（全项目统一，改这里就够）：
    没带 token      → 403「请先登录」
    token 坏了/过期 → 401（真会话死亡）
    仅超管可用      → 403，永远不用 401
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from typing import Any

from fastapi import Depends, Header, HTTPException

from web_api.core.paths import BACKEND_DIR, PROJECT_ROOT, TOKEN_SECRET_PATH

# ────────────────────────────── 鉴权 ──────────────────────────────


# 账号口令：优先从环境变量读取；未配置时回落到内置默认账号。
#
# 环境变量（推荐部署方式，可覆盖默认值）：
#     WEB_USERNAME / WEB_PASSWORD / WEB_SUPER_USER
#
# 内置默认值是给「本地自用/开箱即跑」准备的，公开部署前务必用环境变量覆盖。
_USERNAME = os.getenv("WEB_USERNAME", "").strip() or "admin"
_PASSWORD = os.getenv("WEB_PASSWORD", "").strip() or "123456"
if not _USERNAME or not _PASSWORD:  # pragma: no cover - 兜底后不可达，保留防御
    raise RuntimeError(
        "WEB_USERNAME / WEB_PASSWORD 配置为空，无法启动。"
        "请设置这两个环境变量后重试。"
    )

# 超级管理员账号：只有它能打开「上下文查看」（智能体记忆）。
# 默认就是登录用的那个账号，可用 WEB_SUPER_USER 另指一个。
_SUPER_USER = os.getenv("WEB_SUPER_USER") or _USERNAME

# 令牌改成 HMAC 签名的自校验格式，不再存内存：
# 重启后端不再把所有人踢下线（此前令牌在进程内，重启即全灭，用户莫名掉登录）。
# 结构：<base64url(payload)>.<hmac_sha256(body)>，payload 里带账号与过期时间。
TOKEN_TTL = 24 * 3600          # 令牌有效期 24 小时
_SECRET_PATH = TOKEN_SECRET_PATH


def _token_secret() -> bytes:
    """读签名密钥；没有就生成一份并落盘，之后重启也用同一把。"""
    try:
        with open(_SECRET_PATH, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        if raw:
            return bytes.fromhex(raw)
    except (OSError, ValueError):
        pass
    raw = secrets.token_hex(32)
    try:
        with open(_SECRET_PATH, "w", encoding="utf-8") as f:
            f.write(raw)
    except OSError:
        pass  # 落盘失败就退化为「每次重启换密钥」，至少本次进程内可用
    return bytes.fromhex(raw)

# ───────── 5 小时临时账号 ─────────
# 给访客的临时通行证：账号固定、密码随机、到期自动作废。
# 只存加盐哈希，明文密码只在生成的那一次回给前端。
TEMP_USERNAME = os.getenv("WEB_TEMP_USER") or "guest"
TEMP_TTL = 5 * 3600                       # 存活 5 小时
TEMP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
_temp: dict[str, Any] = {"salt": "", "hash": "", "created": 0.0, "exp": 0.0}


def _temp_hash(salt: str, pwd: str) -> str:
    """加盐哈希，避免明文密码留在内存里。"""
    return hashlib.sha256(f"{salt}:{pwd}".encode("utf-8")).hexdigest()


def _temp_password() -> str:
    """8 位随机密码（去掉了 0/o/O/1/l/I 这类容易看错的字符）。"""
    return "".join(secrets.choice(TEMP_ALPHABET) for _ in range(8))


def _temp_view() -> dict[str, Any]:
    """对外信息：active / 过期时间，绝不回明文密码。"""
    active = bool(_temp["hash"]) and _temp["exp"] > time.time()
    return {
        "ok": True,
        "active": active,
        "username": TEMP_USERNAME,
        "created_at": _temp["created"] or None,
        "expires_at": _temp["exp"] or None,
    }


def _same(a: str, b: str) -> bool:
    """恒定时间比较，且对非 ASCII 输入安全。

    secrets.compare_digest 只接受全 ASCII 的 str，遇中文直接 TypeError——
    用户名框里填一个汉字提交登录，接口就 500。统一转 bytes 再比，
    长度不同时仍走 compare_digest，不泄露时序信息。
    """
    return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _temp_match(username: str, password: str) -> bool:
    """登录用：账号、口令、有效期三项都对才算通过。"""
    if not _same(username, TEMP_USERNAME):
        return False
    if not _temp["hash"] or _temp["exp"] <= time.time():
        return False
    return _same(_temp_hash(_temp["salt"], password), _temp["hash"])


def _temp_remaining() -> float:
    """临时凭据还剩多少秒，过期返回 0。"""
    return max(0.0, _temp["exp"] - time.time())




def _issue_token(username: str, ttl: float = TOKEN_TTL) -> str:
    """签发 HMAC 签名令牌。

    ttl 可单独指定：临时账号的令牌要跟着凭据一起到期，
    否则凭据 5 小时作废了，令牌还活着 24 小时。
    """
    payload = json.dumps(
        {"u": username, "e": round(time.time() + ttl, 3)},
        separators=(",", ":"),
    )
    body = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")
    sig = hmac.new(_token_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def _verify_token(token: str) -> str:
    """校验签名令牌，通过返回账号名，失败抛 401。

    临时账号的令牌额外要求凭据仍然有效——作废临时账号时它的令牌即刻全灭，
    不需要再维护吊销表。
    """
    body, _, sig = token.partition(".")
    if not body or not sig:
        raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录")
    expect = hmac.new(_token_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not secrets.compare_digest(sig, expect):
        raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录")
    try:
        payload = json.loads(base64.urlsafe_b64decode(body.encode("ascii")))
        username = str(payload.get("u", ""))
        exp = float(payload.get("e", 0))
    except (ValueError, TypeError):
        raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录")
    if exp < time.time():
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
    if username == TEMP_USERNAME and not (_temp["hash"] and _temp["exp"] > time.time()):
        raise HTTPException(status_code=401, detail="临时账号已失效，请重新登录")
    return username


def require_auth(
    authorization: str = Header(default=""),
    token: str | None = None,
) -> str:
    """校验 Bearer token。两种失败用不同状态码，前端行为完全不同：

    - 压根没带 token（未登录）→ **403「请先登录」**。此时没有什么会话需要清理，
      前端不该把人踢回首页，而应在原地把这句话显示出来（聊天页等位置有展示位）。
      若用 401，前端拦截器会当成「会话失效」——又清登录态又弹回首页，
      对一个从未登录的人纯属误伤。
    - 带了 token 但坏了/过期了 → **401**。这是真的会话死亡，前端清登录态、
      弹回首页、提示重新登录，都是应有行为。

    `token` 查询参数是给 `<img>` / `<video>` 用的：标签发不了自定义请求头，
    只能把 token 拼在 URL 上。Authorization 头优先，两者都缺才算未登录。
    """
    raw = authorization.removeprefix("Bearer ").strip() or (token or "").strip()
    if not raw:
        raise HTTPException(status_code=403, detail="请先登录")
    return _verify_token(raw)


def current_user(
    authorization: str = Header(default=""),
    token: str | None = None,
) -> str:
    """当前登录账号（拿不到就抛 403）。

    **token 查询参数必须一路透传到这层**：有些超管接口的结果是 `<img>` /
    `<video>` 的 src，标签发不了自定义请求头，只能把 token 拼在URL 上
    （见 require_auth 的说明与前端 api.ts 的 withToken）。
    早先这里只接 Authorization 头，于是「仅超管」的依赖链
    （require_super_msg → current_user）完全不支持查询参数——
    /api/comfy/view 走 `?token=` 拿图会一律 403「请先登录」，
    而它带头的调用却正常，表现为「超管的图有时出不来」。
    """
    return require_auth(authorization, token)


def is_super(username: str) -> bool:
    """是否超级管理员。"""
    return bool(username) and _same(username, _SUPER_USER)


def require_super_msg(message: str):
    """按接口定制文案的「仅超管」依赖工厂。

    返回 403 而不是 401：401 会被前端拦截器当成「登录失效」直接踢回登录页，
    这里只是权限不够，不该清掉登录态。
    文案必须说清是哪个功能——早期所有超管接口共用一句「查看智能体记忆」，
    点系统监控报「记忆」权限，用户只会一脸懵。

    依赖 current_user，由它接收 Authorization 头与 token 查询参数两者。
    """
    def _dep(user: str = Depends(current_user)) -> str:
        if not is_super(user):
            raise HTTPException(status_code=403, detail=message)
        return user

    return _dep


# 智能体记忆：查看与清除分开说，一个是读一个是毁
require_super = require_super_msg("只有超级管理员可以查看智能体记忆")
require_super_clear_memory = require_super_msg("只有超级管理员可以清除智能体记忆")
require_super_stats = require_super_msg("只有超级管理员可以查看系统运行状态")
require_super_persona_read = require_super_msg("只有超级管理员可以查看角色提示词")
require_super_persona_write = require_super_msg("只有超级管理员可以修改角色提示词")
require_super_persona_reset = require_super_msg("只有超级管理员可以恢复默认提示词")
require_super_unload = require_super_msg("只有超级管理员可以注销模型")
require_super_ollama = require_super_msg("只有超级管理员可以重启 Ollama")
# WorkBuddy 客户端自身的启停：会杀掉用户正在用的桌面端（含当前这次对话），
# 文案要说清是「WorkBuddy 客户端」，别报成「重启 Ollama」那种不相干的。
require_super_workbuddy = require_super_msg("只有超级管理员可以启停 WorkBuddy 客户端")
# 其它聊天前端的启停：会拉起/杀掉 node 进程，与 WorkBuddy 同级的重操作
require_super_tavern = require_super_msg("只有超级管理员可以启停酒馆")
# QQ 机器人（AstrBot + NapCat）：会拉起/杀掉 python 与 QQ 进程，
# 而且 NapCat 一旦登录就是拿用户的 QQ 号在说话，权限必须与酒馆同级收紧
require_super_bot = require_super_msg("只有超级管理员可以启停 QQ 机器人")


def require_super_temp(user: str = Depends(current_user)) -> str:
    """临时账号相关的接口单独拎出来的权限校验，报错文案要说清楚是临时账号。"""
    if not is_super(user):
        raise HTTPException(status_code=403, detail="只有超级管理员可以生成临时账号")
    return user


require_super_comfy = require_super_msg("只有超级管理员可以使用绘图功能")

# 共享文件夹（sbs）：上传/删除/建目录共用。文案说清是「共享文件夹」，
# 不能复用上面那句绘图功能的（用户上传时看到「绘图功能」只会一脸懵）。
require_super_sbs = require_super_msg("只有超级管理员可以上传或删除共享文件夹的文件")

# APK 去广工具（add_app/app_tool）：会拉起 apktool/JVM 反编译重打包，
# 吃内存吃磁盘还可能产出改过的 APK，属于「重的、有副作用的」操作，
# 不能像门面卡片那样公开——列表/下载读接口公开，执行入口限超管。
require_super_app_tool = require_super_msg("只有超级管理员可以使用 APK 去广工具")
