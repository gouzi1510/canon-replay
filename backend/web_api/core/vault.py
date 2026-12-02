"""落盘加密层：把含对话内容的 JSON 以 Fernet 密文写盘。

设计要点（改这里前先读）：
- 密钥只在 backend/.vault_key（不入库）。删掉这个文件 = 全站退回明文读写，
  是加密出问题时的紧急降级开关；绝不把密钥写进代码或 .env。
- 密文格式：文件开头 ``LLZ1:`` + base64(Fernet token)。load_json 见到这个
  前缀才解密；没有前缀就当**旧明文** JSON 读——已有存档不用迁移也能打开，
  下次保存时自动变成密文（渐进加密，不需要停机批处理）。
- 原子写：先写 .tmp 再 os.replace，和原来的存档逻辑一致，断电不留半个文件。
- 读写失败都抛 ValueError，不静默吞：宁可让存档接口报错，也不要把密文
  当明文 JSON 返回给用户（那会显示成一堆 base64）。
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_KEY_PATH = _BACKEND_DIR / ".vault_key"
_MAGIC = b"LLZ1:"


def enabled() -> bool:
    """密钥文件存在且非空 = 落盘加密已启用。"""
    try:
        return bool(_KEY_PATH.read_text(encoding="utf-8").strip())
    except OSError:
        return False


def _fernet() -> Fernet | None:
    try:
        key = _KEY_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not key:
        return None
    return Fernet(key.encode("ascii"))


def seal_bytes(raw: bytes) -> bytes:
    """明文字节 -> 密文字节（未启用时原样返回）。"""
    f = _fernet()
    if f is None:
        return raw
    return _MAGIC + base64.b64encode(f.encrypt(raw))


def open_bytes(raw: bytes) -> bytes:
    """密文字节 -> 明文；无 LLZ1: 前缀的旧明文原样返回。"""
    if not raw.startswith(_MAGIC):
        return raw
    f = _fernet()
    if f is None:
        raise ValueError("这是加密存档，但 .vault_key 不存在或为空，无法解密")
    try:
        return f.decrypt(base64.b64decode(raw[len(_MAGIC):]))
    except (InvalidToken, ValueError) as e:
        raise ValueError(f"存档解密失败（密钥不匹配或文件损坏）：{e}") from e


def seal_text(text: str) -> str:
    """给字符串用的封装（人设提示词等单个字符串字段）。"""
    raw = seal_bytes(text.encode("utf-8"))
    if raw.startswith(_MAGIC):
        return raw.decode("ascii")
    return text


def open_text(text: str) -> str:
    if not isinstance(text, str):
        return str(text)
    raw = text.encode("utf-8") if not text.startswith("LLZ1:") else text.encode("ascii")
    return open_bytes(raw).decode("utf-8")


def dump_json(path: str | os.PathLike, obj: Any, *, indent: int = 2) -> None:
    """原子写 JSON；启用加密时写密文。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = seal_bytes(json.dumps(obj, ensure_ascii=False, indent=indent).encode("utf-8"))
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, p)


def load_json(path: str | os.PathLike, default: Any = None) -> Any:
    """读 JSON；自动识别密文/旧明文。文件不存在返回 default。"""
    p = Path(path)
    try:
        raw = p.read_bytes()
    except OSError:
        return default
    return json.loads(open_bytes(raw).decode("utf-8"))
