"""角色提示词的运行时覆盖层。

构建 Agent 时优先取这里的自定义提示词，没有覆盖就用 agent/prompts.py 的
ACTIVE_PROMPT 默认值。覆盖值持久化在同目录 persona_override.json，
网页端改完调 agent.reset_agent() 即刻热生效，不用重启后端。

只存覆盖值、不存默认值——大段提示词只维护一处，避免两边漂移。
"""
from __future__ import annotations

import os
import threading

from web_api.core import vault

_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "persona_override.json")
_lock = threading.Lock()


def load() -> str | None:
    """读当前覆盖的提示词；没有覆盖（或文件损坏）返回 None，走默认。"""
    try:
        with _lock:
            data = vault.load_json(_PATH, default=None)
        if not isinstance(data, dict):
            return None
        prompt = vault.open_text(data["prompt"]) if "prompt" in data else None
        return prompt if isinstance(prompt, str) and prompt.strip() else None
    except (OSError, ValueError):
        return None


def save(prompt: str) -> None:
    """覆盖角色提示词（空串没有意义，调用方负责校验）。"""
    with _lock:
        vault.dump_json(_PATH, {"prompt": vault.seal_text(prompt)})


def clear() -> None:
    """清除覆盖，回到默认提示词；文件不存在也不用报错。"""
    try:
        with _lock:
            os.remove(_PATH)
    except OSError:
        pass
