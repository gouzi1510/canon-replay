"""后台机器人的模型出口：角色/地区/世界观/事件 四个提取机器人 + 压缩上下文机器人。

聊天的正文走 build_model()（模型设置页选的那个）；这五个是后台杂活，
用哪个模型单独定：

  - 本地：跟站内当前模型走（build_model()，Ollama / llama.cpp / .env 云端）
  - 云端：自己填的 OpenAI 兼容接口（模型名 + API Key + URL）。
    和 .env 里的 CLOUD_* 完全无关——那是聊天页的云端配置，这里改了不影响聊天。

配置存 date_data/bot_model.json（运行时配置，不入库）。

**默认云端**，但三项没填齐时自动回落站内模型：宁可按本地跑慢一点，
也别让一次润色/压缩直接 500。回落这件事必须让用户看得见（返回说明文字），
否则「明明选了云端怎么还在跑本地」这种问题查都没法查。
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any

from web_api.core.paths import BACKEND_DIR

CONF_PATH = os.path.join(BACKEND_DIR, "date_data", "bot_model.json")

# 只允许这几个键，多的一律丢弃（写盘前过滤，别把不相干的东西塞进配置文件）
_FIELDS = ("source", "cloud_model", "cloud_api_key", "cloud_api_url")

_lock = threading.Lock()      # save 是读改写三步，并发保存会互相覆盖


def load() -> dict[str, str]:
    """读配置；文件不存在/损坏时按默认值补齐，永远返回四个键。"""
    data: dict[str, str] = {
        "source": "cloud",
        "cloud_model": "",
        "cloud_api_key": "",
        "cloud_api_url": "",
    }
    try:
        with open(CONF_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raw = {}
    if isinstance(raw, dict):
        for key in _FIELDS:
            val = raw.get(key)
            data[key] = val.strip() if isinstance(val, str) else ""
    if data["source"] not in ("cloud", "local"):
        data["source"] = "cloud"
    return data


def save(patch: dict[str, Any]) -> dict[str, str]:
    """合并保存（只更新传入的键）。source 只认 cloud/local。"""
    with _lock:
        data = load()
        for key in _FIELDS:
            if key in patch:
                val = patch[key]
                data[key] = val.strip() if isinstance(val, str) else ""
        if data["source"] not in ("cloud", "local"):
            data["source"] = "cloud"

        os.makedirs(os.path.dirname(CONF_PATH), exist_ok=True)
        tmp = CONF_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONF_PATH)
        return data


def cloud_ready(cfg: dict[str, str] | None = None) -> bool:
    """云端三件套（模型名 / Key / URL）是否填齐。"""
    cfg = cfg or load()
    return bool(cfg["cloud_model"] and cfg["cloud_api_key"] and cfg["cloud_api_url"])


def build_bot_model() -> tuple[Any, str]:
    """给后台机器人造一个可用的 ChatModel，返回 (实例, 说明文字)。

    说明文字用来交代「实际用的谁」，调用方记进日志或拼进消息——
    云端配置不全时回落了本地，这个事实必须露出来。
    """
    # 局部导入：model.settings 在 import 时会读 .env，放函数里可以省掉无谓的启动开销
    from model.settings import CTEMPERATURE, active_model, build_model
    from langchain.chat_models import init_chat_model

    cfg = load()
    if cfg["source"] == "cloud" and cloud_ready(cfg):
        # 默认关深度思考：后台杂活（提取/润色/缝合/压缩）要的是稳定的 JSON，
        # 思考链只拖时长还容易在正文里带脏字符。qwen3/千问系认 enable_thinking；
        # deepseek-chat 本来就不思考、服务端会忽略这个参数，不报错。
        llm = init_chat_model(
            model=cfg["cloud_model"],
            model_provider="openai",           # OpenAI 兼容协议（DeepSeek/百炼/硅基流动都走这个）
            api_key=cfg["cloud_api_key"],
            base_url=cfg["cloud_api_url"],
            temperature=CTEMPERATURE,
            extra_body={"enable_thinking": False},
        )
        return llm, f"云端模型 {cfg['cloud_model']}（{cfg['cloud_api_url']}）"

    fallback = build_model()
    if cfg["source"] == "cloud":
        return fallback, f"站内模型 {active_model()}（云端三件套没填齐，自动回落）"
    return fallback, f"站内模型 {active_model()}"
