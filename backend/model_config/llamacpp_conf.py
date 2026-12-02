"""configh/*.json 的最小读取器。

llama.cpp 的每个模型有一份 `<name>.json` 描述它怎么起（GGUF 路径、上下文、
采样、草稿头…）。这些文件被两边同时需要：

- `web_api/routers/llamacpp_proc.py` —— 拼命令行、拉起进程、写回设置页改的参数
- `model/settings.py` —— 造 ChatModel 时要读**温度**（它是请求级参数，
  必须每次请求都带上，而不是只在启动时定一次）

第二个用途把读取逻辑卡在了依赖方向上：model/ 不能 import web_api/。
所以读取放在这里（纯 json + pathlib，不碰 FastAPI），两边各取所需。

目录默认是项目内的 `llama.cpp/configh`，可用 LLAMACPP_CONF_DIR 覆盖
（换机器 / 换盘符时不用改代码）。注意是**每次调用现读环境变量**，
不是 import 时定死——测试脚本会临时指到别处。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DEFAULT_CONF_DIR = Path(__file__).resolve().parents[2] / "llama.cpp" / "configh"


def conf_dir() -> Path:
    return Path(os.getenv("LLAMACPP_CONF_DIR") or DEFAULT_CONF_DIR)


def config_path(name: str) -> Path:
    return conf_dir() / f"{name}.json"


def read(name: str) -> dict[str, Any] | None:
    """读某份配置；文件不存在或不是合法 JSON 都返回 None（调用方自己兜底）。"""
    if not name:
        return None
    try:
        cfg = json.loads(config_path(name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return cfg if isinstance(cfg, dict) else None


def temperature_of(name: str) -> float | None:
    """取某个模型的采样温度；没配就是 None，让调用方回落到全局默认。"""
    cfg = read(name)
    if not cfg:
        return None
    value = cfg.get("temperature")
    return float(value) if isinstance(value, (int, float)) else None


# ───────────────────── 认回「已经在跑的」llama-server ─────────────────────

# llama-server 不带 --port 时的默认端口
DEFAULT_PORT = 8080


def running_servers() -> list[dict[str, Any]]:
    """扫出本机所有 llama-server 进程：`[{pid, port, alias}]`。

    为什么按进程扫、而不是只去探一个固定端口：端口只是它的一个命令行参数，
    进程才是它本身。端口一改（或上一轮遗留的实例还停在旧端口上），只认端口的
    做法就会把它当成「不存在」——而它照样占着十几 G 显存。症状就是
    「界面显示未运行、聊天连不上、显存却是满的」（YYYY-MM-DD 用户实测踩到）。

    psutil 是后端既有依赖；拿不到进程列表（权限等）就返回空，让调用方当没跑。
    """
    try:
        import psutil
    except ImportError:
        return []
    found: list[dict[str, Any]] = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if "llama-server" not in name:
                continue
            cmd = proc.info.get("cmdline") or []
            port, alias = DEFAULT_PORT, ""
            for i, arg in enumerate(cmd):
                nxt = cmd[i + 1] if i + 1 < len(cmd) else ""
                if arg == "--port" and nxt.isdigit():
                    port = int(nxt)
                elif arg == "--alias":
                    alias = nxt
            found.append({"pid": proc.info["pid"], "port": port, "alias": alias})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return found


def running_host(prefer: str = "") -> str | None:
    """给「现在真能连上的」llama-server 地址；一个都没跑就是 None。

    prefer 是配置里写的地址：它对应的端口上确实有实例就优先认它，
    否则退到扫到的第一个——宁可连去别的端口，也别让用户对着满显存干瞪眼。
    """
    servers = running_servers()
    if not servers:
        return None
    want = (prefer or "").rstrip("/")
    if want:
        for s in servers:
            if want.endswith(f":{s['port']}"):
                return want
    return f"http://127.0.0.1:{servers[0]['port']}"
