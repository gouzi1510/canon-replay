"""浏览器自动化工具：把 vercel-labs/agent-browser CLI 包成 langchain 工具。

agent-browser 是一个常驻 daemon 的浏览器自动化 CLI（open / snapshot /
click / type / screenshot / close 等）。本模块让智能体在聊天里能真正
打开网页、读取 JS 渲染后的内容、截图、点击和填表。

## 为什么不调 .cmd / shim

Windows 上 npm 生成的 `agent-browser.cmd` 会交给 cmd.exe 解析，URL 里的
`&` `|` `>` 会被当成管道或重定向，参数直接被吃掉。这里优先执行包内自带的
native 可执行文件 `bin/agent-browser-win32-x64.exe`，参数原样传递，没有
任何 shell 解析。

## 路径解析顺序

1. 环境变量 `AGENT_BROWSER_BIN`（显式指定，优先级最高）
2. PATH 里的 `agent-browser`
3. managed node 目录下的 `bin/agent-browser-win32-x64.exe`
4. `%APPDATA%/npm` 下的同一路径
5. 最后才退到 `agent-browser.js`（用 node 执行）

后端由 `start_backend_only.bat` 启动时，PATH 里通常没有 `.workbuddy` 的
managed node 目录，所以第 3 条是实际最常走的分支，必须保留。

## daemon 与 close

CLI 首次 `open` 会拉起常驻 daemon 并启动 Chromium；同一会话内多次
open/click/snapshot 复用同一个浏览器（cookie、登录态保留）。整个任务
结束时必须调用 `action="close"`，否则会留下僵尸 daemon 和 Chromium 进程。
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import tempfile
import uuid

from langchain_core.tools import tool

_MAX_OUTPUT = 12000

_ALLOWED = {
    "open", "snapshot", "screenshot", "click", "dblclick", "type", "fill",
    "press", "hover", "focus", "check", "uncheck", "select", "scroll",
    "scrollintoview", "wait", "eval", "close",
}

_NEED_TARGET = {
    "open", "click", "dblclick", "hover", "focus", "check", "uncheck",
    "scrollintoview", "press", "eval",
}
_NEED_TEXT = {"type", "fill", "select"}

_TIMEOUT = {
    "open": 180,
    "wait": 180,
    "snapshot": 90,
    "screenshot": 90,
    "close": 30,
}
_DEFAULT_TIMEOUT = 90


def _candidates():
    """按优先级产出可能的 agent-browser 可执行路径。

    顺序很重要：包内 native exe 必须排在 PATH 的 `.cmd` shim 前面。
    `.cmd` 会被 Windows 交给 cmd.exe，URL 里的 & | > 会被当成语法解析，
    参数直接被吃掉；native exe 是 CreateProcess 直启，参数原样传递。
    """
    env = (os.environ.get("AGENT_BROWSER_BIN") or "").strip()
    if env:
        yield env

    home = os.path.expanduser("~")

    # ① 包内 native exe 优先（无 shell 解析）
    native_patterns = [
        os.path.join(
            home, ".workbuddy", "binaries", "node", "versions", "*",
            "node_modules", "agent-browser", "bin", "agent-browser-win32-x64.exe",
        ),
        os.path.join(
            os.environ.get("APPDATA", ""), "npm", "node_modules",
            "agent-browser", "bin", "agent-browser-win32-x64.exe",
        ),
    ]
    for pattern in native_patterns:
        for path in sorted(glob.glob(pattern), reverse=True):
            yield path

    # ② PATH 里的 shim（多数是 .cmd，会经 cmd.exe，放后面兜底）
    for name in ("agent-browser", "agent-browser.exe"):
        found = shutil.which(name)
        if found:
            yield found

    # ③ 最后才是 JS launcher（需要 node）
    js_patterns = [
        os.path.join(
            home, ".workbuddy", "binaries", "node", "versions", "*",
            "node_modules", "agent-browser", "bin", "agent-browser.js",
        ),
    ]
    for pattern in js_patterns:
        for path in sorted(glob.glob(pattern), reverse=True):
            yield path


def _resolve():
    """返回命令前缀（list）；找不到返回 None。"""
    for path in _candidates():
        if not path or not os.path.exists(path):
            continue
        if path.lower().endswith(".js"):
            node = shutil.which("node")
            if not node:
                guess = os.path.abspath(
                    os.path.join(os.path.dirname(path), "..", "..", "..", "node.exe")
                )
                if os.path.exists(guess):
                    node = guess
            if node:
                return [node, path]
            continue
        return [path]
    return None


def _read_text(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _cleanup(*paths: str) -> None:
    for path in paths:
        try:
            os.remove(path)
        except OSError:
            # daemon 可能仍持有句柄删不掉，留给系统临时目录自己清
            pass


def _build_args(action: str, target: str, text: str) -> list[str]:
    if action == "snapshot":
        return ["snapshot", "-i"] if target.strip().lower() in ("-i", "i", "interactive") else ["snapshot"]
    if action == "screenshot":
        return ["screenshot", target] if target.strip() else ["screenshot"]
    if action == "scroll":
        args = ["scroll", target or "down"]
        if text.strip():
            args.append(text.strip())
        return args
    if action == "wait":
        return ["wait", target] if target.strip() else ["wait", "1500"]
    if action in _NEED_TEXT:
        return [action, target, text]
    if action in _NEED_TARGET:
        return [action, target]
    return [action]


@tool
def browser(action: str, target: str = "", text: str = "") -> str:
    """用真实浏览器操作网页（基于 agent-browser CLI）。适合需要 JS 渲染、点击、填表、截图、读取动态页面的场景。

    action（必填）：
      - open        打开网址，target 传完整 URL，如 https://example.com。首次会启动浏览器，较慢。
      - snapshot    读取当前页面为文本；target 传 "i" 可获得带元素编号的交互快照。
      - screenshot  截图，target 可传保存路径（留空由 CLI 决定，默认落在系统临时目录）。
      - click       点击元素，target 传 CSS 选择器或 @编号。
      - dblclick    双击元素，target 传选择器。
      - type        输入文本，target 传选择器，text 传内容（追加，不覆盖）。
      - fill        清空后填入，target 传选择器，text 传内容。
      - press       按键，target 传键名，如 Enter、Escape、Control+a。
      - hover       悬停元素，target 传选择器。
      - scroll      滚动，target 传方向 up/down/left/right，text 可传像素数。
      - wait        等待，target 传选择器或毫秒数，如 2000。
      - eval        执行 JS 并返回结果，target 传 JS 代码。
      - close       关闭浏览器。任务结束时必须调用，否则留下后台进程。

    典型流程：open → snapshot(target="i") → click/type → snapshot → close。
    同一任务内不要中途 close，浏览器会话（登录态、cookie）会保持；整个任务做完再 close。
    """
    act = (action or "").strip().lower()
    if act not in _ALLOWED:
        return f"不支持的操作 {action!r}。可用：{', '.join(sorted(_ALLOWED))}"

    target = target or ""
    text = text or ""

    if act in _NEED_TARGET and not target.strip():
        return f"action={act} 需要 target 参数"
    if act in _NEED_TEXT and not target.strip():
        return f"action={act} 需要 target（选择器）参数"

    prefix = _resolve()
    if not prefix:
        return (
            "找不到 agent-browser 可执行文件。请确认已安装：npm install -g agent-browser，"
            "或设置环境变量 AGENT_BROWSER_BIN 指向 bin/agent-browser-win32-x64.exe"
        )

    args = _build_args(act, target, text)
    timeout = _TIMEOUT.get(act, _DEFAULT_TIMEOUT)

    # 输出必须落到临时文件，不能用 capture_output：
    # open 会拉起常驻 daemon，而 daemon 继承了 pipe 的写端且永不关闭，
    # communicate() 会一直等 EOF，整个工具调用被卡死（实测 SIGTERM）。
    # 普通文件没有 EOF 语义，父进程退出即可返回。
    stamp = uuid.uuid4().hex
    out_path = os.path.join(tempfile.gettempdir(), f"agent-browser-{stamp}.out")
    err_path = os.path.join(tempfile.gettempdir(), f"agent-browser-{stamp}.err")

    try:
        with open(out_path, "wb") as f_out, open(err_path, "wb") as f_err:
            proc = subprocess.run(
                [*prefix, *args],
                stdin=subprocess.DEVNULL,
                stdout=f_out,
                stderr=f_err,
                timeout=timeout,
                cwd=tempfile.gettempdir(),
            )
    except subprocess.TimeoutExpired:
        _cleanup(out_path, err_path)
        return (
            f"agent-browser {act} 超时（{timeout}s）。"
            "页面可能一直不加载，可直接 close 后重试。"
        )
    except OSError as exc:
        _cleanup(out_path, err_path)
        return f"启动 agent-browser 失败：{exc}"

    out = _read_text(out_path).strip()
    err = _read_text(err_path).strip()
    _cleanup(out_path, err_path)

    if proc.returncode != 0:
        detail = err or out or f"退出码 {proc.returncode}"
        return f"agent-browser {act} 失败：{detail[:2000]}"

    result = out or err or "（无输出，退出码 0）"
    if len(result) > _MAX_OUTPUT:
        result = result[:_MAX_OUTPUT] + f"\n...（已截断，原长 {len(result)} 字符）"
    if act != "close":
        result += "\n\n[提示] 任务结束后记得调用 browser(action='close') 关闭浏览器。"
    return result


if __name__ == "__main__":
    print(_resolve())
    print(browser.invoke({"action": "close"}))
