#!/usr/bin/env python
"""canon-replay 一键启动器。

双击 `启动.bat`（Windows）或 `python start.py` 即可把整套服务拉起来。

它替你做的四件事：
    1. 找可用的 Python 解释器（项目 venv → WorkBuddy 托管 venv → 系统 python）
    2. 体检依赖：缺什么就装什么（用同一个解释器的 pip，装进它自己的环境）
    3. 前端产物过期就重新构建（src 比 dist 新时自动 npm run build）
    4. 起服务 → 轮询 /api/health → 通了就打开浏览器

设计取向：**尽量不打扰**。
    - 已经能跑（依赖齐、dist 新、端口已有健康服务）就直接开浏览器，不重装不重建。
    - 只有真的缺东西才动手装，且装之前先把要装什么打印出来。
    - 任何一步失败都给出「怎么办」的具体命令，而不是抛一个栈。

环境变量（都有内置默认值，不设也能跑）：
    WEB_USERNAME  默认 admin
    WEB_PASSWORD  默认 123456
    WEB_HOST      默认 127.0.0.1
    WEB_PORT      默认 8000
    CANON_REPLAY_OPEN_BROWSER=0 可关掉自动开浏览器
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"
DIST = FRONTEND / "dist"

HOST = os.getenv("WEB_HOST", "127.0.0.1")
PORT = int(os.getenv("WEB_PORT", "8000"))
BASE = f"http://{HOST}:{PORT}"
OPEN_BROWSER = os.getenv("CANON_REPLAY_OPEN_BROWSER", "1") != "0"

# 依赖体检清单：模块名 → pip 包名（不同名的才需要映射）
REQUIRED = {
    "fastapi": "fastapi",
    "uvicorn": "uvicorn[standard]",
    "pydantic": "pydantic",
    "multipart": "python-multipart",
    "langchain": "langchain",
    "langchain_core": "langchain-core",
    "langchain_ollama": "langchain-ollama",
    "langchain_openai": "langchain-openai",
    "openai": "openai",
    "httpx": "httpx",
    "requests": "requests",
    "psutil": "psutil",
    "cryptography": "cryptography",
    "av": "av",
    "PIL": "pillow",
    "dotenv": "python-dotenv",
}

IS_WIN = os.name == "nt"


# ───────────────────────────── 输出小工具 ─────────────────────────────

def say(msg: str = "") -> None:
    print(msg, flush=True)


def step(n: int, total: int, msg: str) -> None:
    say(f"[{n}/{total}] {msg}")


def fail(msg: str, hint: str = "") -> None:
    say("")
    say(f"✗ {msg}")
    if hint:
        say(f"  → {hint}")
    sys.exit(1)


# ────────────────────────── 1. 找 Python ──────────────────────────

def find_python() -> tuple[str, str, bool]:
    """返回 (解释器路径, 来源说明, 依赖是否已齐)。优先用项目自己的 venv。"""
    candidates: list[tuple[str, str]] = []

    # 项目内 venv（.venv / venv）
    for name in (".venv", "venv"):
        for sub in ("Scripts/python.exe", "bin/python"):
            p = ROOT / name / sub
            if p.is_file():
                candidates.append((str(p), f"项目 venv（{name}）"))

    # WorkBuddy 托管 venv
    managed = Path.home() / ".workbuddy" / "binaries" / "python" / "envs" / "default"
    for sub in ("Scripts/python.exe", "bin/python"):
        p = managed / sub
        if p.is_file():
            candidates.append((str(p), "WorkBuddy 托管 venv"))

    # 系统 python
    for exe in ("python", "python3"):
        found = shutil.which(exe)
        if found:
            candidates.append((found, f"系统 {exe}"))

    if not candidates:
        fail(
            "找不到 Python 解释器",
            "去 https://www.python.org/downloads/ 装一个 3.10+ 的版本，"
            "或用 WorkBuddy 托管的运行时",
        )

    # 逐个试：依赖已装齐的解释器优先（说明它能直接跑起来）
    for path, origin in candidates:
        if python_has_deps(path):
            return path, origin, True

    # 都没有依赖：挑一个建项目 .venv，不污染系统 Python
    base = candidates[0][0]
    venv_py = ensure_project_venv(base)
    if venv_py:
        return venv_py, "项目 .venv（新建）", False

    # 建不了 venv，退而求其次用第一个能跑起来的，装依赖时会提示
    return candidates[0][0], f"{candidates[0][1]}（依赖未安装，将自动安装）", False


def python_has_deps(py: str) -> bool:
    """快速判断这个解释器是否已装齐关键依赖。"""
    code = (
        "import importlib.util, json, sys\n"
        "mods = json.loads(sys.argv[1])\n"
        "sys.exit(0 if all(importlib.util.find_spec(m) for m in mods) else 1)\n"
    )
    try:
        r = subprocess.run(
            [py, "-c", code, json.dumps(list(REQUIRED))],
            capture_output=True, timeout=60,
        )
        return r.returncode == 0
    except Exception:
        return False


def ensure_project_venv(base_py: str) -> str | None:
    """依赖不齐时，在项目里建一个 .venv 并返回它的解释器路径。

    **不往系统 Python 里装**——用户的全局环境不该被一个项目污染，
    何况不少发行版的 python 是 externally-managed，pip install 会直接报错。
    """
    venv_dir = ROOT / ".venv"
    if venv_dir.exists():
        for sub in ("Scripts/python.exe", "bin/python"):
            p = venv_dir / sub
            if p.is_file():
                return str(p)
        return None
    say("  未找到装齐依赖的 Python，在项目里建 .venv …")
    try:
        r = subprocess.run([base_py, "-m", "venv", str(venv_dir)], capture_output=True)
    except Exception as e:  # noqa: BLE001
        say(f"  ✗ 创建 venv 失败：{e}")
        return None
    if r.returncode != 0:
        say("  ✗ 创建 venv 失败")
        return None
    for sub in ("Scripts/python.exe", "bin/python"):
        p = venv_dir / sub
        if p.is_file():
            return str(p)
    return None


def missing_modules(py: str) -> list[str]:
    """列出该解释器里缺哪些依赖模块（在子进程里查，避免污染当前进程）。"""
    code = (
        "import importlib.util, json, sys\n"
        "mods = json.loads(sys.argv[1])\n"
        "print(json.dumps([m for m in mods if importlib.util.find_spec(m) is None]))\n"
    )
    try:
        r = subprocess.run(
            [py, "-c", code, json.dumps(list(REQUIRED))],
            capture_output=True, text=True, timeout=60,
        )
        return json.loads(r.stdout.strip() or "[]")
    except Exception:
        return []


def pip_install(py: str, packages: list[str]) -> bool:
    """用指定解释器的 pip 安装依赖（装进它自己的环境，不污染系统）。"""
    cmd = [py, "-m", "pip", "install", "--disable-pip-version-check", *packages]
    say(f"  正在安装：{', '.join(packages)}")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
    except Exception as e:  # noqa: BLE001
        say(f"  ✗ 安装命令启动失败：{e}")
        return False
    if r.returncode != 0:
        say(f"  ✗ 安装失败（退出码 {r.returncode}）")
        tail = (r.stdout or "")[-800:] + (r.stderr or "")[-800:]
        say("  " + tail.replace("\n", "\n  "))
        return False
    say("  ✓ 安装完成")
    return True


# ────────────────────────── 2. 端口占用检查 ──────────────────────────

def health_ok(timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(f"{BASE}/api/health", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def port_in_use() -> bool:
    """端口有没有被占用（不论占用者是谁）。

    只做 TCP 连接探测，不发任何数据——发数据可能把对方的 backlog 占满，
    让随后的健康检查超时。
    """
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.8)
        return s.connect_ex((HOST, PORT)) == 0


def port_hint() -> str:
    """给「端口被占」场景的换端口命令（按平台给对语法）。"""
    alt = PORT + 10
    if IS_WIN:
        return f"set WEB_PORT={alt} && python start.py"
    return f"WEB_PORT={alt} python start.py"


# ────────────────────────── 3. 前端构建判定 ──────────────────────────

def frontend_stale() -> bool:
    """src / 下的文件比 dist 里的产物新 → 需要重建。

    判据：dist 不存在，或 src 下任一文件 mtime 晚于 dist/index.html。
    """
    index = DIST / "index.html"
    if not index.is_file():
        return True
    newest_src = 0.0
    for base in (FRONTEND / "src", FRONTEND / "index.html", FRONTEND / "vite.config.ts"):
        if base.is_file():
            newest_src = max(newest_src, base.stat().st_mtime)
        elif base.is_dir():
            for p in base.rglob("*"):
                if p.is_file() and p.suffix in (".ts", ".vue", ".css", ".json"):
                    newest_src = max(newest_src, p.stat().st_mtime)
    return newest_src > index.stat().st_mtime


def build_frontend() -> bool:
    """跑 npm run build。用系统 node（Windows 上 managed node 常被占用锁）。"""
    npm = shutil.which("npm")
    if not npm:
        say("  ✗ 找不到 npm，跳过前端构建")
        say("    → 装 Node.js 18+ 后在 frontend/ 目录执行：npm install && npm run build")
        return False
    if not (FRONTEND / "node_modules").is_dir():
        say("  首次运行，先装前端依赖（npm install）…")
        r = subprocess.run([npm, "install", "--ignore-scripts"], cwd=FRONTEND)
        if r.returncode != 0:
            say("  ✗ npm install 失败")
            return False
    say("  正在构建前端…")
    r = subprocess.run([npm, "run", "build"], cwd=FRONTEND)
    if r.returncode != 0:
        say("  ✗ 前端构建失败")
        return False
    return True


# ────────────────────────── 4. 启动服务 ──────────────────────────

def prepare_env_file() -> None:
    """backend/.env 不存在就从 .env.example 复制一份。"""
    env = BACKEND / ".env"
    example = BACKEND / ".env.example"
    if not env.is_file():
        if example.is_file():
            shutil.copyfile(example, env)
            say(f"  已生成 {env.name}（内容取自 .env.example，请按需修改模型名）")
        else:
            say("  ! 没有 .env.example，模型配置将全部退回内置默认值")


def main() -> None:
    total = 5
    say("=" * 58)
    say("  canon-replay · 一键启动")
    say("=" * 58)
    say("")

    # ── 1. 解释器 ──
    step(1, total, "查找 Python 解释器…")
    py, origin, deps_ok = find_python()
    say(f"  ✓ {py}")
    say(f"    来源：{origin}")

    # ── 2. 依赖 ──
    step(2, total, "检查依赖…")
    missing = missing_modules(py)

    if missing:
        pkgs = []
        for m in missing:
            pkg = REQUIRED.get(m, m)
            if pkg not in pkgs:
                pkgs.append(pkg)
        if not pip_install(py, pkgs):
            fail(
                "依赖安装失败，服务无法启动",
                f"手动执行：{py} -m pip install " + " ".join(pkgs),
            )
    else:
        say("  ✓ 依赖齐全")

    # ── 3. 配置文件 ──
    step(3, total, "准备配置文件…")
    prepare_env_file()

    # ── 4. 前端 ──
    step(4, total, "检查前端产物…")
    if frontend_stale():
        say("  产物过期或缺失，重新构建…")
        if not build_frontend():
            say("  ! 前端未就绪，仍会启动后端（API 可用，页面会提示缺资源）")
    else:
        say("  ✓ 产物已是最新")

    # ── 5. 起服务 ──
    step(5, total, "启动服务…")

    # 顺序很关键：**先探端口占用，再探健康**。
    # 反过来的话，若端口被一个不响应 HTTP 的程序占着，
    # health_ok() 的那次请求会挂到超时并占满对方的 listen backlog，
    # 随后的 connect_ex 拿 WSAEWOULDBLOCK，误判成「端口没被占」。
    if port_in_use():
        if health_ok():
            say(f"  ✓ 已有健康服务在 {BASE}，直接打开浏览器")
            if OPEN_BROWSER:
                webbrowser.open(BASE)
            say("")
            say(f"  控制台：{BASE}")
            return
        fail(
            f"端口 {PORT} 已被别的程序占用（不是 canon-replay 服务）",
            f"换个端口：{port_hint()}",
        )

    env = os.environ.copy()
    env.setdefault("WEB_USERNAME", "admin")
    env.setdefault("WEB_PASSWORD", "123456")
    env.setdefault("WEB_HOST", HOST)
    env.setdefault("WEB_PORT", str(PORT))
    env["PYTHONUNBUFFERED"] = "1"

    say(f"  后端监听 {BASE}")
    say("  停止服务：按 Ctrl+C")
    say("")
    say("─" * 58)

    proc = subprocess.Popen(
        [py, "main.py"], cwd=BACKEND, env=env,
    )

    # 等服务起来再开浏览器
    for _ in range(60):
        if proc.poll() is not None:
            fail(
                f"服务进程提前退出（退出码 {proc.returncode}）",
                "直接跑 backend/main.py 看完整报错",
            )
        if health_ok(timeout=1.0):
            break
        time.sleep(0.5)
    else:
        say("  ! 服务启动超时，仍在继续等待…")

    if health_ok():
        say("")
        say("=" * 58)
        say(f"  ✓ 已就绪：{BASE}")
        say(f"    账号：admin   口令：{env.get('WEB_PASSWORD')}")
        say("=" * 58)
        if OPEN_BROWSER:
            webbrowser.open(BASE)

    try:
        proc.wait()
    except KeyboardInterrupt:
        say("")
        say("已停止。")


if __name__ == "__main__":
    main()
