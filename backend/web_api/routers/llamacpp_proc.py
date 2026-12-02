"""llama.cpp 的 llama-server 进程管控。

设置页「服务提供方」选 llama.cpp 后，模型名不再是随便填的字符串，
而是 `configh/` 下的一个配置：每个 <name>.json 描述一个 GGUF 该怎么起
（模型路径、上下文、卸载层数、采样参数、mmproj）。

「保存并切换」时本模块用那份配置拼命令行、拉起 llama-server，
再轮询 /v1/models 等到它就绪——所以用户在设置页选一下，
11444 上跑的就是他选的那个模型，不需要另外开命令行窗口。

设计取舍：
- 只服务一个模型：llama-server 一次只加载一个 GGUF，切模型必须重启进程，
  这和 Ollama 的按需加载不是一回事，不要在别处假设能并发
- 端口固定 11444：与 config_store 的 FIXED_LLAMACPP_HOST 一致，改这里要同步改那边
- 只认自己拉起的进程：11444 被外部 llama-server 占着时不去 kill（可能是用户
  手动开的），直接报错让用户自己关；但若外部跑的恰好就是要的那个模型，算成功

「生成参数」为什么存在 configh 里、而不是像 Ollama 那样全塞 .env：
num_ctx / repeat_penalty / 思考 / 草稿头都是 llama-server 的**启动参数**，
而每个 GGUF 的原生窗口、采样脾气各不相同（128K 的 local-model-9b-instruct
和 48K 的 local-model-35b-pro 共用一个全局滑杆必然有一个是错的）。所以这些值
跟着模型走，写进那份 <name>.json；只有 memory_rounds 仍是后端侧的历史条数，
留在 .env。temperature 是唯一例外：请求级也传一份（见 model/settings.py 的
llamacpp()），改完即时生效，不必等模型重载。
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from model_config import llamacpp_conf
from model_config.names import model_sort_key
from web_api.core.paths import PROJECT_ROOT
from web_api.core.security import require_auth, require_super_msg

# 端口必须与 web_api/config_store.py 的 FIXED_LLAMACPP_HOST 保持一致。
# 用 11444 而不是 llama.cpp 默认的 8080：8080 是各类本地服务（代理、酒馆插件、
# 别的 llama-server）的重灾区，撞上就得手动去关别人的进程。
PORT = 11444
HOST = f"http://127.0.0.1:{PORT}"

# configh 目录与环境变量覆盖都归 model_config/llamacpp_conf.py 管——
# model/settings.py 造 ChatModel 时也要读这些配置（取温度），
# 那边不能 import web_api，所以读取逻辑放在两边都能用的地方
#
# llama-server 可执行文件默认取项目内的 llama.cpp/llama-server.exe，
# 换机器 / 换盘符时用环境变量 LLAMACPP_SERVER 覆盖，不用改代码。
# 每次调用现读环境变量，不是 import 时定死——测试脚本会临时指到别处。
_DEFAULT_SERVER = os.path.join(PROJECT_ROOT, "llama.cpp", "llama-server.exe")

_lock = threading.Lock()
_proc: subprocess.Popen | None = None
_proc_model = ""
_log_handle = None

require_super_llamacpp = require_super_msg("只有超级管理员可以启停 llama.cpp 模型")


def conf_dir() -> Path:
    return llamacpp_conf.conf_dir()


def server_exe() -> Path:
    return Path(os.getenv("LLAMACPP_SERVER") or _DEFAULT_SERVER)


# ───────────────────────── configh 读取 ─────────────────────────


def load_configs() -> list[dict[str, Any]]:
    """读出 configh 下所有 <name>.json。坏文件跳过，别让一个手滑的逗号搞崩列表。"""
    items: list[dict[str, Any]] = []
    d = conf_dir()
    if not d.is_dir():
        return items
    for path in sorted(d.glob("*.json")):
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(cfg, dict) or not cfg.get("model"):
            continue
        cfg.setdefault("name", path.stem)
        cfg["config_file"] = str(path)
        items.append(cfg)
    # 顺序必须跟着 model_config/names.py 的 DISPLAY_ORDER 走，与 Ollama 那份下拉
    # 一致。不排就是文件名序（local-model-9b-instruct / local-model-27b-thinking /
    # local-model-35b-pro …），和用户手排的位次表完全对不上——
    # 同一页面上两个提供方各排一套，看着就是乱的
    items.sort(key=lambda c: model_sort_key(str(c.get("name") or "")))
    return items


def get_config(name: str) -> dict[str, Any] | None:
    for cfg in load_configs():
        if cfg.get("name") == name:
            return cfg
    return None


def served_models() -> list[str]:
    """11444 上 llama-server 当前服务的模型别名；没起来就是空列表。

    **只认配置里的端口**，故意不跟着进程走：`ensure_running` 用它判断
    「我要的那个模型是不是已经在本端口服务」，跟着进程走会以为切好了、
    实际还停在别的端口上（换端口永远不收敛）。要「现在能连谁」用 live_endpoint()。
    """
    try:
        r = httpx.get(f"{HOST}/v1/models", timeout=2.0)
        r.raise_for_status()
        return [str(m.get("id") or "") for m in r.json().get("data", []) if m.get("id")]
    except Exception:  # noqa: BLE001 — 服务没起是常态
        return []


def live_endpoint() -> tuple[str, list[str]]:
    """「现在真能连的」地址 + 它服务的别名清单。

    .env 里那个地址是「下次启动该用哪个端口」；实际在跑的实例可能停在别处
    （改过端口、或者后端重启后留下的老实例）。聊天页/酒馆要连谁、
    「模型算不算加载好」，都得以这个函数的结论为准——否则就是
    「显存占满了，界面却说未加载」。
    """
    host = llamacpp_conf.running_host(HOST) or HOST
    try:
        r = httpx.get(f"{host}/v1/models", timeout=3.0)
        r.raise_for_status()
        return host, [str(m.get("id") or "") for m in r.json().get("data", []) if m.get("id")]
    except Exception:  # noqa: BLE001 — 没起来/还在加载权重都算「没有可用模型」
        return host, []


def status() -> dict[str, Any]:
    """现在有没有 llama-server 在跑、跑的是哪个模型、在哪个端口上。

    「在跑」以**进程**为准，不以端口为准：我们自己起的那个在 PORT 上，
    但用户改过端口、或者上一轮后端没清干净，都会留下停在别的端口上的实例。
    只探端口的话，那种实例会被报成「未运行」，而它正占着显存。
    """
    served = served_models()
    procs = llamacpp_conf.running_servers()
    alive = _proc is not None and _proc.poll() is None
    # 端口上有应答就用它；端口没应答但有进程，就把进程里的端口/别名认回来
    live_port = PORT
    model = served[0] if served else ""
    if not served and procs:
        live_port = procs[0]["port"]
        model = procs[0]["alias"] or model
    # pid 要报「正在服务的那一个」，不能随手拿列表第一个——两个实例并存时
    # （改端口后旧的还赖在 8080）会报成别人的 pid，排查时按它杀错进程
    live = next((p for p in procs if p["port"] == live_port), None)
    return {
        "running": bool(served) or bool(procs),
        "model": model,
        "port": live_port,
        # 端口对不上：多半是上一轮遗留的实例，界面上要说清楚，别让人以为 11444 在服务
        "port_mismatch": bool(procs) and not served,
        # 还多出来的实例（不止一个 llama-server 在跑）：它们白占显存，
        # 下一次「保存并切换」/「停止」会把它们一并收掉
        "extra_ports": sorted(p["port"] for p in procs if p["port"] != live_port),
        "pid": _proc.pid if alive else (live["pid"] if live else None),
        "managed": alive and _proc_model in served,
        "config_dir": str(conf_dir()),
        "server_exe": str(server_exe()),
    }


# ───────────────────────── 可调参数（设置页「生成参数」那五个滑杆）─────────────────────────

# configh 里的 think 取值与 Ollama 的 THINK 是同一套词汇（model_config/thinking.py），
# 这样设置页两种提供方可以共用同一排档位格子，不用为 llama.cpp 另起一套叫法。
# "auto" 是「配置里没写」时的默认：不传旗标，让 llama-server 按模型模板自己判断，
# 保持本次改动生成的那 13 份老配置的行为不变。
THINK_VALUES = ("off", "on", "low", "medium", "high", "max")

# 改动这几个键必须重启 llama-server 才生效（它们都是启动参数）。
# temperature 不算：它是请求级参数，model/settings.py 的 llamacpp() 每次都从
# configh 里现读并随请求下发，改完立刻生效——不必为一个滑杆重载 20GB 权重。
_STARTUP_KEYS = ("ctx", "repeat_penalty", "think", "draft_enabled")


def needs_restart(changed: list[str]) -> bool:
    """这批改动里有没有必须重启才生效的启动参数。"""
    return any(k in _STARTUP_KEYS for k in changed)


def params_of(name: str) -> dict[str, Any] | None:
    """把某份 configh 翻译成设置页「生成参数」要的形状（键名与 Ollama 那边一致）。"""
    cfg = get_config(name)
    if cfg is None:
        return None
    think = str(cfg.get("think") or "auto").lower()
    return {
        "temperature": cfg.get("temperature"),
        "repeat_penalty": cfg.get("repeat_penalty"),
        "num_ctx": cfg.get("ctx"),
        # 老配置没有 think 键 → auto：视为开着思考但用模板默认力度
        "reasoning": think != "off",
        "think_level": think if think in THINK_VALUES else "on",
        # 只有配了 draft 的模型（local-model-9b-instruct / local-model-35b-pro）才有这个开关
        "draft": bool(cfg.get("draft")),
        "draft_enabled": bool(cfg.get("draft_enabled", False)),
    }


def write_params(name: str, params: dict[str, Any]) -> list[str]:
    """把设置页提交的生成参数写回 configh/<name>.json，返回真正改动的键。

    只动传进来的那几项，其余字段（模型路径、ngl、mmproj…）原样写回——
    这些 JSON 是用户手改过的，任何「顺手规范化」都可能把他的调整抹掉。
    """
    cfg = get_config(name)
    if cfg is None:
        raise KeyError(name)
    path = Path(str(cfg["config_file"]))
    # load_configs 会往 cfg 里塞一个 config_file 指针，写回文件前必须摘掉
    data = {k: v for k, v in cfg.items() if k != "config_file"}
    changed: list[str] = []

    def put(key: str, value) -> None:
        if value is None or data.get(key) == value:
            return
        data[key] = value
        changed.append(key)

    if params.get("temperature") is not None:
        put("temperature", round(float(params["temperature"]), 4))
    if params.get("repeat_penalty") is not None:
        put("repeat_penalty", round(float(params["repeat_penalty"]), 4))
    if params.get("num_ctx") is not None:
        put("ctx", int(params["num_ctx"]))
    # 没配草稿头的模型不接受这个键，免得留下一份「有 draft_enabled 却没有 draft」
    # 的配置误导后来看文件的人
    if params.get("draft_enabled") is not None and data.get("draft"):
        put("draft_enabled", bool(params["draft_enabled"]))

    level = params.get("think_level")
    reasoning = params.get("reasoning")
    if level is not None or reasoning is not None:
        want = str(level if level is not None else ("on" if reasoning else "off")).lower()
        if want not in THINK_VALUES:
            want = "on"
        # auto 与 on 等价（都不指定力度、交给模板）：老配置没有 think 键，
        # 前端会把它读成「开 + 默认力度」再原样提交回来。别为这种同义转换写文件，
        # 更别为此触发一次 20GB 权重的重载
        if not (str(data.get("think") or "auto").lower() == "auto" and want == "on"):
            put("think", want)

    if changed:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return changed


# ───────────────────────── 命令行拼装 ─────────────────────────

# 配置里这些键对应 llama-server 的采样参数旗标
_SAMPLING_FLAGS = (
    ("temperature", "--temp"),
    ("top_p", "--top-p"),
    ("top_k", "--top-k"),
    ("min_p", "--min-p"),
    ("repeat_penalty", "--repeat-penalty"),
)


def build_command(cfg: dict[str, Any]) -> list[str]:
    args = [
        str(server_exe()),
        "-m", str(cfg["model"]),
        # --alias 决定 /v1/models 报出来的名字，必须和设置页里存的值一致，
        # 否则「连得上但模型对不上」——自检会一直报不一致
        "--alias", str(cfg["name"]),
        "--host", "127.0.0.1", "--port", str(PORT),
        "-c", str(cfg.get("ctx") or 32768),
        "-ngl", str(cfg.get("ngl") or 99),
        "-t", str(cfg.get("threads") or 8),
    ]
    if cfg.get("flash_attn"):
        args += ["-fa", "on"]
    # tool calling 必须靠 --jinja，缺了智能体的工具调用会被 llama-server 拒
    if cfg.get("jinja"):
        args += ["--jinja"]
    if cfg.get("mmproj"):
        args += ["--mmproj", str(cfg["mmproj"])]
    # 深度思考：llama-server 用 --reasoning 开关 + --reasoning-effort 档位。
    # effort 是喂给 chat template 的（模板不认就自动忽略，不会报错），
    # 所以这里可以放心把设置页那四档原样传下去。
    # 配置里没有 think 键（auto）时什么都不传，保持老配置的行为。
    think = str(cfg.get("think") or "auto").lower()
    if think == "off":
        args += ["--reasoning", "off"]
    elif think in ("low", "medium", "high", "max"):
        args += ["--reasoning", "on", "--reasoning-effort", think]
    elif think == "on":
        args += ["--reasoning", "on"]
    # MTP 草稿模型（推测解码）：draft 配了路径且 draft_enabled 明确为真才挂。
    # 默认关：在 16G 显存上开草稿是负收益（草稿头被挤到 CPU），
    # 所以这是个「确认有收益再打开」的开关，不是配了路径就生效。
    if cfg.get("draft") and cfg.get("draft_enabled", False):
        args += [
            "-md", str(cfg["draft"]),
            # 草稿模型也全量上 GPU，放 CPU 上猜得比主模型还慢，等于白配
            "-ngld", str(cfg.get("draft_ngl", cfg.get("ngl") or 99)),
            # **必须显式指定类型**：这版 llama.cpp 默认 spec-type=none，
            # 光给 -md 会走成 draft-simple，MTP 头拿不到主模型的 hidden state，
            # 直接 GGML_ASSERT(ubatch->embd_state) 崩在 llama-graph.cpp
            "--spec-type", str(cfg.get("spec_type") or "draft-mtp"),
        ]
        for key, flag in (
            ("draft_n_max", "--spec-draft-n-max"),   # 每轮最多猜几个 token（默认 3）
            ("draft_n_min", "--spec-draft-n-min"),   # 少于这个数就不用草稿结果
            ("draft_p_min", "--spec-draft-p-min"),   # 接受概率下限（贪心解码用）
        ):
            value = cfg.get(key)
            if value is not None:
                args += [flag, str(value)]
    for key, flag in _SAMPLING_FLAGS:
        value = cfg.get(key)
        if value is not None:
            args += [flag, str(value)]
    args += [str(a) for a in (cfg.get("extra_args") or [])]
    return args


# ───────────────────────── 启停 ─────────────────────────


def _kill_llama_procs() -> bool:
    """杀掉本机**所有** llama-server 进程，返回有没有杀到东西。

    为什么按进程杀、不按端口杀：上一版是「找出占着 11444 的那个 pid 再杀」，
    结果用户把端口从 8080 改到 11444 之后，还停在 8080 上的那个实例彻底失控——
    界面上是「未运行」，显存里却实打实躺着 12.7G，聊天也连不上。
    端口只是它的一个参数，进程才是它本身，所以这里以进程名为准。

    只认进程名里带 `llama-server` 的：宁可漏杀，也不能把用户别的程序带走。
    """
    targets = [p["pid"] for p in llamacpp_conf.running_servers()]
    if not targets:
        return False
    try:
        import psutil
    except ImportError:
        return False

    for pid in targets:
        try:
            proc = psutil.Process(pid)
            if "llama-server" not in (proc.name() or "").lower():
                continue
            proc.terminate()
        except Exception:  # noqa: BLE001 — 进程刚好退了也算达成目的
            continue

    # TerminateProcess 是异步的：不等它松手就起新进程，端口会 bind 失败
    deadline = time.time() + 15
    while time.time() < deadline and llamacpp_conf.running_servers():
        time.sleep(0.3)
    # 还赖着不走的强杀（显存占着不放，等不起）
    for p in llamacpp_conf.running_servers():
        try:
            psutil.Process(p["pid"]).kill()
        except Exception:  # noqa: BLE001
            continue

    for _ in range(40):
        if not served_models():
            break
        time.sleep(0.25)
    return True


def _stop_locked() -> bool:
    """掐掉 llama-server（自己那份优先，其次按进程名清理遗留实例）。调用方需持锁。"""
    global _proc, _proc_model
    stopped = False
    if _proc is not None:
        if _proc.poll() is None:
            _proc.terminate()
            try:
                _proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                _proc.kill()
            stopped = True
        _proc = None
    _proc_model = ""
    # 自己那份句柄丢了（后端重启过）或者还有别的实例在跑：按进程名全收掉，
    # 不管是哪个端口上的——它们都是本程序的模型服务，不该并存
    if served_models() or llamacpp_conf.running_servers():
        stopped = _kill_llama_procs() or stopped
    # TerminateProcess 是异步生效的：不等到端口松手就起新进程会 bind 失败
    for _ in range(40):
        if not served_models():
            break
        time.sleep(0.25)
    return stopped


def stop() -> bool:
    with _lock:
        return _stop_locked()


def ensure_running(name: str, timeout: float = 360.0, force_restart: bool = False) -> dict[str, Any]:
    """确保 11444 上跑的正是 <name> 这个模型；不是就重启成它。

    force_restart=True 时即使跑的就是它也要重启——上下文/重复惩罚/思考/草稿头
    都是 llama-server 的启动参数，改完只能靠重载进程生效。

    返回 {ok, message, ...}，不抛异常——调用方（保存配置）需要把失败原因
    原样展示给用户，而不是让整个保存接口 500。
    """
    global _proc, _proc_model, _log_handle

    with _lock:
        cfg = get_config(name)
        if cfg is None:
            return {"ok": False, "message": f"configh 里找不到 {name}.json"}
        model_path = Path(str(cfg["model"]))
        if not model_path.is_file():
            return {"ok": False, "message": f"模型文件不存在：{model_path}"}
        if not server_exe().is_file():
            return {"ok": False, "message": f"llama-server 不存在：{server_exe()}"}

        served = served_models()
        if name in served and not force_restart:
            # 已经在对的位置：可能是自己起的，也可能是上一轮后端留下的，都算成功
            return {"ok": True, "message": f"{name} 已在运行", "model": name,
                    "managed": _proc is not None and _proc.poll() is None}

        # 切模型 / 改启动参数 = 先注销前一个。自己起的、以及上一轮后端遗留的孤儿进程一并停掉
        # （_stop_locked 里带按端口清理的兜底）。
        # 早先这里只认 _proc，导致两件事：① 切第二个模型时永远报「已被另一个占用」；
        # ② 后端重启过之后切回 Ollama，旧进程杀不掉、显存一直占着。
        _stop_locked()
        if served_models():
            return {
                "ok": False,
                "message": f"{PORT} 被占用且无法释放（{', '.join(served_models())}），"
                           f"不是本程序起的 llama-server，请手动关掉后再切换",
            }

        log_dir = conf_dir() / ".logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{name}.log"
        try:
            _log_handle = open(log_path, "w", encoding="utf-8", buffering=1)
            _proc = subprocess.Popen(
                build_command(cfg),
                cwd=str(server_exe().parent),      # 相对路径的 dll 全靠这个 cwd
                stdout=_log_handle,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as e:
            return {"ok": False, "message": f"启动 llama-server 失败：{e}"}

        _proc_model = name
        deadline = time.time() + timeout
        while time.time() < deadline:
            if _proc.poll() is not None:          # 进程自己退了：多半是显存不够/路径不对
                code = _proc.returncode
                tail = _log_tail(log_path)
                _proc = None
                _proc_model = ""
                return {"ok": False,
                        "message": f"llama-server 启动后立刻退出（退出码 {code}）。"
                                   f"日志末尾：{tail}"}
            if name in served_models():
                return {"ok": True, "message": f"{name} 已启动", "model": name,
                        "managed": True, "log": str(log_path)}
            time.sleep(0.5)

        return {"ok": False,
                "message": f"等了 {int(timeout)} 秒 {name} 还没就绪，进程还在但没应答。"
                           f"日志：{log_path}"}


def _log_tail(path: Path, lines: int = 6) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return " | ".join(l.strip() for l in text[-lines:] if l.strip()) or "(空)"
    except OSError:
        return "(读不到日志)"


# 以前这里挂了 @atexit 把 llama-server 一起带走。现在**故意不挂**：
#
# 一重启后端模型就被卸掉，用户得重新点「保存并切换」再等一分钟加载，
# 而这中间它既不能被连接、也说不清到底在不在跑——「重启就检查不到进程、
# 连不上也不能对话」就是这么来的（YYYY-MM-DD 用户报的问题）。
#
# 现在的口径：llama-server 是**常驻的模型服务**，生命周期跟着模型走，
# 不跟着后端进程走。启动时用 llamacpp_conf.running_host() 把它认回来；
# 真正的清理只发生在用户明确要求的时候——「停止 llama.cpp」按钮、
# 切到 Ollama/云端、或者改到必须重启的启动参数。


# ───────────────────────── 路由 ─────────────────────────

router = APIRouter()


class StartBody(BaseModel):
    name: str


@router.get("/api/config/llamacpp")
def list_llamacpp(_: str = Depends(require_auth)) -> dict[str, Any]:
    """configh 里有哪些模型、现在跑的是哪个、各自的生成参数是什么。"""
    models = [
        {"name": c["name"], "ctx": c.get("ctx"), "model_file": Path(str(c["model"])).name,
         "mmproj": bool(c.get("mmproj")), "draft": bool(c.get("draft")),
         "draft_enabled": bool(c.get("draft_enabled", False))}
        for c in load_configs()
    ]
    # 设置页切模型时要把滑杆换成那个模型自己的值，一次带回去省一趟往返
    params = {m["name"]: params_of(m["name"]) for m in models}
    return {"ok": True, "models": models, "model_params": params, **status()}


@router.post("/api/config/llamacpp/start")
def start_llamacpp(body: StartBody, _: str = Depends(require_super_llamacpp)) -> dict[str, Any]:
    """把指定模型拉起来（已有别的在跑会先停掉）。"""
    result = ensure_running(body.name.strip())
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message") or "启动失败")
    return {**result, **status()}


@router.post("/api/config/llamacpp/stop")
def stop_llamacpp(_: str = Depends(require_super_llamacpp)) -> dict[str, Any]:
    stop()
    return {"ok": True, **status()}
