"""传输载荷加密：AES-256-GCM，前后端共享同一把密钥。

为什么还要这层（有了 HTTPS 也不是多余）：
- HTTPS 只保护「浏览器 <-> 边缘节点」。经 Cloudflare 隧道 / 反向代理 / 日志
  采集时，正文在服务端与中间代理里仍是明文。这层让聊天正文在离开浏览器前
  就变成密文，服务端解密后立刻喂模型，回程再加密——链路上的监控者、代理
  访问日志只看到 ENC1: 开头的密文。

边界说明（别误当成微信那种端到端）：
- 模型必须读到明文才能生成，所以服务端是可信端点；这层防的是「链路旁观者」，
  不防拿到服务端密钥的人。真正的 E2EE 在 LLM 推理场景做不到。
- 前置条件是 HTTPS：前端 JS 里会内嵌这把密钥，JS 若走明文 HTTP 下发，
  密钥也会一起被抓走。所以必须与 HTTPS 同时启用才有意义。

密钥：backend/.transport_key（base64 的 32 字节，不入库）。删掉即全局降级为
明文透传，是紧急降级开关。信封格式 ``ENC1:`` + base64url(nonce12 + ct+tag)，
和前端 src/crypto.ts 严格对应。
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_KEY_PATH = _BACKEND_DIR / ".transport_key"
_MAGIC = "ENC1:"


def enabled() -> bool:
    try:
        key = _KEY_PATH.read_text(encoding="ascii").strip()
        return bool(key) and len(base64.urlsafe_b64decode(key)) == 32
    except (OSError, ValueError):
        return False


def _key() -> bytes | None:
    try:
        key = _KEY_PATH.read_text(encoding="ascii").strip()
    except OSError:
        return None
    if not key:
        return None
    try:
        raw = base64.urlsafe_b64decode(key)
    except ValueError:
        return None
    return raw if len(raw) == 32 else None


def seal_text(text: str) -> str:
    """明文字符串 -> 信封；未启用/非字符串时原样返回。"""
    k = _key()
    if k is None or not isinstance(text, str):
        return text
    nonce = os.urandom(12)
    ct = AESGCM(k).encrypt(nonce, text.encode("utf-8"), None)
    return _MAGIC + base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def open_text(text: str) -> str:
    """信封 -> 明文；无 ENC1: 前缀的明文原样返回（兼容旧客户端/降级）。"""
    if not isinstance(text, str) or not text.startswith(_MAGIC):
        return text
    k = _key()
    if k is None:
        raise ValueError("收到加密载荷，但 .transport_key 不存在或无效，无法解密")
    try:
        blob = base64.urlsafe_b64decode(text[len(_MAGIC):].encode("ascii"))
        return AESGCM(k).decrypt(blob[:12], blob[12:], None).decode("utf-8")
    except Exception as e:  # noqa: BLE001 — 解密失败统一转成明确错误
        raise ValueError(f"载荷解密失败：{e}") from e


def seal_json(obj: Any) -> str:
    """把整个 JSON 对象封成一个字符串（SSE / REST 响应用）。"""
    return seal_text(json.dumps(obj, ensure_ascii=False))


def open_json(text: str) -> Any:
    return json.loads(open_text(text))


def wrap(obj: Any) -> dict[str, Any]:
    """响应信封：{"__enc": "ENC1:..."}；未启用时返回原对象。"""
    if not enabled():
        return obj
    return {"__enc": seal_json(obj)}


def unwrap(data: Any) -> Any:
    """响应解封：见 __enc 就解，否则原样（兼容未加密的客户端/接口）。"""
    if isinstance(data, dict) and "__enc" in data:
        return open_json(data["__enc"])
    return data
