""".env 读写与「前端字段 ↔ .env 键」的映射。

前端设置页的字段名（provider / temperature / num_ctx…）和 .env 里的键名
（MODEL_SOURCE / MODEL_TEMPERATURE / MODEL_NUM_CTX…）并不一致，
所有翻译集中放在这里，改映射只需动这一个文件。

设计要点：
- 写 .env 时逐行替换，保留原有行尾注释和空行，不打乱用户手写的排版
- 键不存在时追加到文件末尾的模型配置段，而不是塞到文件最顶上
- 值的分隔用「第一个 #」，且只认前面有空格或行首的 #，
  避免把 URL 里的 # 片段（https://x/#anchor）误当成注释
"""

from __future__ import annotations

import os
import re
import threading

from model_config import OFF, ON, normalize_think
from model_config.names import supports_vision

# .env 的绝对路径由 model/settings.py 单一定义，这里直接复用。
#
# 为什么是「它」而不是各算一遍：qwen_mod（原 model.settings）按「自己所在
# 目录的上一级」拼这个路径，本文件早先也独立算了一遍同样的东西。两处
# 都指向 backend/.env，但**数错任何一边都是静默失败**——python-dotenv
# 找不到文件不报错，于是配置悄悄退回DEFAULT，症状是「设置页保存成功、
# 磁盘也变了，但内存里还是旧模型」，极难查。
#
# 依赖方向是安全的：model.settings 不 import 任何 web_api 包，且它对
# web_api 的引用（本文件第 136 行）都写在函数体内做延迟导入，
# 所以这里顶层 import 不会构成循环依赖。
from model.settings import _ENV_PATH as ENV_PATH

# 写文件时用锁串行化：两个请求同时保存会互相覆盖
_write_lock = threading.Lock()

# 匹配行首注释用的模型段标题，写新键时插到它后面
_SECTION_HINT = "#---模型配置"

# 只认「行首 #」或「空白 + #」才算注释，URL 里的 # 不会被误伤
_COMMENT_RE = re.compile(r"(?:^|\s)#")


# ───────────────────────────── .env 基础读写 ─────────────────────────────


def load_env_text() -> str:
    """读出 .env 全文；文件不存在时返回空串而不是抛错。"""
    try:
        return ENV_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _split_key(line: str) -> tuple[str, str] | None:
    """把一行拆成 (键, 原键名部分)，不是赋值行就返回 None。"""
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None
    return stripped.split("=", 1)[0].strip(), line


def _split_value_comment(line: str) -> tuple[str, str]:
    """拆出 (值, 行尾注释)。只认前面有空白的 # 或行首 #。"""
    raw = line.split("=", 1)[1] if "=" in line else ""
    m = _COMMENT_RE.search(raw)
    if not m:
        return raw.strip(), ""
    return raw[: m.start()].strip(), raw[m.start():].rstrip()


def read_env() -> dict[str, str]:
    """读出 .env 里所有键的纯值（去掉注释）。

    值的解析规则与 qwen_mod._v 保持一致：以 # 开头的一律当空值，
    空值再由 qwen_mod 回落到 DEFAULT。
    """
    out: dict[str, str] = {}
    for line in load_env_text().splitlines():
        parsed = _split_key(line)
        if not parsed:
            continue
        key, _ = parsed
        value, _ = _split_value_comment(line)
        out[key] = "" if value.startswith("#") else value
    return out


def update_env(values: dict[str, str]) -> list[str]:
    """把 values 写进 .env，返回真正发生变化的键。

    逐行替换保注释；文件里没有的键追加到模型配置段末尾。
    """
    if not values:
        return []

    with _write_lock:
        lines = load_env_text().splitlines()
        seen: set[str] = set()
        changed: list[str] = []

        for i, line in enumerate(lines):
            parsed = _split_key(line)
            if not parsed:
                continue
            key, _ = parsed
            if key not in values:
                continue

            seen.add(key)
            old_value, comment = _split_value_comment(line)
            new_value = values[key]
            if old_value == new_value:
                continue                      # 值没变就不动，避免无谓改写文件

            lines[i] = f"{key}={new_value}{comment}" if comment else f"{key}={new_value}"
            changed.append(key)

        # .env 里没有的键，插到模型配置段下面；找不到段就追加到文件末尾
        pending = {k: v for k, v in values.items() if k not in seen}
        if pending:
            anchor = _find_section(lines)
            block = [f"{k}={v}" for k, v in pending.items()]
            insert_at = len(lines) if anchor is None else anchor + 1
            lines[insert_at:insert_at] = block
            changed.extend(pending)

        ENV_PATH.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")

    return changed


def _find_section(lines: list[str]) -> int | None:
    """找到模型配置段的起始行号，找不到返回 None。"""
    for i, line in enumerate(lines):
        if line.strip().startswith(_SECTION_HINT):
            return i
    return None


def reset_defaults() -> list[str]:
    """把模型段恢复成 qwen_mod.DEFAULT 里的默认值，返回被改动的键。"""
    from model.settings import DEFAULT

    current = read_env()
    # 只恢复这些模型键，.env 里的数据库、QQ、ComfyUI 配置一律不碰
    restore = {k: DEFAULT[k] for k in DEFAULT if current.get(k, None) != DEFAULT[k]}
    return update_env(restore) if restore else []


# ──────────────────── 前端字段 ↔ .env 键的映射 ────────────────────

# 前端 provider 取值 → .env MODEL_SOURCE 取值
SOURCE_BY_PROVIDER = {"ollama": "local", "llamacpp": "llamacpp", "openai": "cloud"}
# 反向映射，用于读取时告诉前端当前用的是哪种接入方式
PROVIDER_BY_SOURCE = {"local": "ollama", "llamacpp": "llamacpp", "cloud": "openai"}

# 本地 Ollama 的地址固定，前端只读展示，后端也只认这一个值
FIXED_OLLAMA_HOST = "http://127.0.0.1:11434"
# 本地 llama-server 同理，端口固定 11444（避开 8080 这个常被本地服务撞的端口）
FIXED_LLAMACPP_HOST = "http://127.0.0.1:11444"

# 这两种都是「跑在本机的模型」，温度共用 MODEL_TEMPERATURE，
# 只有模型名和地址各存各的键——Ollama 的仓库名与 GGUF 的别名不是一回事，
# 共用 LOCAL_MODEL 会在切换时把名字写串。
LOCAL_PROVIDERS = {"ollama", "llamacpp"}


def active_model(env: dict[str, str]) -> str:
    """按 MODEL_SOURCE 取出当前生效的模型名。

    纯读 env 字典、不碰 model.settings——那个模块 import 即加载模型，
    改个「查名字」的调用不值得付 70 秒。
    """
    source = (env.get("MODEL_SOURCE") or "local").strip().lower()
    if source == "llamacpp":
        return (env.get("LLAMACPP_MODEL") or "").strip()
    if source == "cloud":
        return (env.get("CLOUD_MODEL") or "").strip()
    return (env.get("LOCAL_MODEL") or "").strip()


def to_payload(current: dict) -> dict:
    """把后端当前生效的配置整理成前端设置页要的形状。

    只回传前端表单里有的字段；api_key 只回传「有没有配」，绝不回传明文。
    """
    source = str(current.get("source", "local")).lower()
    provider = PROVIDER_BY_SOURCE.get(source, "ollama")
    is_local = provider in LOCAL_PROVIDERS
    if provider == "llamacpp":
        model = current.get("llamacpp_model")
        base_url = current.get("llamacpp_host")
    elif provider == "ollama":
        model = current.get("local_model")
        base_url = current.get("ollama_host")
    else:
        model = current.get("cloud_model")
        base_url = current.get("cloud_api_url")

    return {
        "provider": provider,
        # 本地看本地模型名，云端看云端模型名
        "model": model,
        "base_url": base_url,
        "has_api_key": bool(current.get("cloud_api_key")),
        # 温度也随提供方走：云端模式下要显示 CLOUD_TEMPERATURE，
        # 否则前端会把本地温度当成云端温度显示，保存时又写回本地，两个值互相串
        "temperature": current.get("temperature") if is_local else current.get("cloud_temperature"),
        "repeat_penalty": current.get("repeat_penalty"),
        "num_ctx": current.get("num_ctx"),
        "memory_rounds": current.get("memory_rounds"),
        # 思考这次给三样东西：开关（老前端只要这个）、当前档位、该模型支持的档位。
        # 前端据此渲染档位滑杆，并且只列出真支持的档位——选了模型不吃的档位，
        # Ollama 会把整份请求 400 掉，不是忽略而是直接失败。
        "reasoning": normalize_think(current.get("think")) != OFF,
        "think_level": normalize_think(current.get("think")),
        "think_levels": current.get("think_levels") or [],
        # 识图能力：聊天页据此决定是否显示图片上传按钮。
        # 能力表在 model_config/names.py 的 VISION_MODELS，只此一处维护
        "vision": supports_vision(str(model or "")),
    }


def to_env(payload: dict) -> dict[str, str]:
    """把前端提交的配置翻译成 .env 键值。

    温度按provider 分别写进 MODEL_TEMPERATURE / CLOUD_TEMPERATURE，
    这样切到云端时用的是云端自己的温度，不会被本地的值串味。
    """
    provider = str(payload.get("provider", "ollama")).lower()
    if provider not in SOURCE_BY_PROVIDER:
        raise ValueError(f"不支持的服务提供方：{provider}")
    is_local = provider in LOCAL_PROVIDERS
    is_llamacpp = provider == "llamacpp"

    values: dict[str, str] = {"MODEL_SOURCE": SOURCE_BY_PROVIDER[provider]}

    model = str(payload.get("model") or "").strip()
    if model:
        key = "LLAMACPP_MODEL" if is_llamacpp else ("LOCAL_MODEL" if is_local else "CLOUD_MODEL")
        values[key] = model

    # 本地地址固定，不接受前端传值，避免被改成打不通的地址
    values["OLLAMA_HOST"] = FIXED_OLLAMA_HOST
    values["LLAMACPP_HOST"] = FIXED_LLAMACPP_HOST
    if not is_local:
        base_url = str(payload.get("base_url") or "").strip()
        if base_url:
            values["CLOUD_API_URL"] = base_url
        # api_key 为空表示「保持原样」，前端不会用空串覆盖已有密钥
        api_key = str(payload.get("api_key") or "").strip()
        if api_key:
            values["CLOUD_API_KEY"] = api_key

    # 温度：本地和云端各写各的键
    temp = payload.get("temperature")
    if temp is not None:
        values["MODEL_TEMPERATURE" if is_local else "CLOUD_TEMPERATURE"] = _num(temp)

    for field, key in (
        ("repeat_penalty", "MODEL_REPEAT_PENALTY"),
        ("num_ctx", "MODEL_NUM_CTX"),
        ("memory_rounds", "MEMORY_ROUNDS"),
    ):
        raw = payload.get(field)
        if raw is not None:
            values[key] = _num(raw)

    # 档位优先（think_level）；老前端只发 reasoning 布尔也照样接得住
    level = payload.get("think_level")
    if level is not None:
        values["THINK"] = normalize_think(level)
    elif payload.get("reasoning") is not None:
        values["THINK"] = ON if payload["reasoning"] else OFF

    return values


def _num(value) -> str:
    """数字统一转成 .env 友好的字符串：整数不带小数点，浮点保留必要精度。"""
    f = float(value)
    return str(int(f)) if f.is_integer() else repr(round(f, 4)).rstrip("0").rstrip(".")


def env_path_display() -> str:
    """给前端展示用的 .env 绝对路径，确认改的是哪个文件。"""
    return str(ENV_PATH)


def env_file_exists() -> bool:
    return os.path.isfile(ENV_PATH)