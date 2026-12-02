"""模型切换历史：记录"载入过哪些模型"，供设置页「三横线」列表一键回填。

存 date_data/model_history.json，**只记模型名 / 接口地址 / 提供方**，
绝不落 API Key——历史列表是拿来快速切回去的，不是密钥仓库。

一条 = (provider, model) 唯一。重复保存同一对只更新时间、挪到最前，
不会越攒越多。上限 _MAX_ITEMS 条，超了砍尾部（最久没用的）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

from web_api.core.paths import BACKEND_DIR

HISTORY_PATH = os.path.join(BACKEND_DIR, "date_data", "model_history.json")

_MAX_ITEMS = 40
_FIELDS = ("provider", "model", "base_url", "label", "ts")

_lock = threading.Lock()


def _norm(raw: Any) -> list[dict]:
    """把任意读到的结构收拾成干净的列表（坏数据直接跳过，不让页面炸）。"""
    items: list[dict] = []
    if not isinstance(raw, list):
        return items
    for row in raw:
        if not isinstance(row, dict):
            continue
        provider = str(row.get("provider") or "").strip().lower()
        model = str(row.get("model") or "").strip()
        if not model:
            continue
        if provider not in ("ollama", "llamacpp", "openai"):
            provider = "openai"
        try:
            ts = int(row.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0
        items.append(
            {
                "provider": provider,
                "model": model,
                "base_url": str(row.get("base_url") or "").strip(),
                "label": str(row.get("label") or "").strip(),
                "ts": ts,
            }
        )
    return items


def load() -> list[dict]:
    """全部历史，最新的在前。"""
    try:
        with open(HISTORY_PATH, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return []
    items = _norm(raw.get("items") if isinstance(raw, dict) else raw)
    items.sort(key=lambda x: x["ts"], reverse=True)
    return items[:_MAX_ITEMS]


def _write(items: list[dict]) -> None:
    os.makedirs(os.path.dirname(HISTORY_PATH), exist_ok=True)
    tmp = HISTORY_PATH + ".tmp"
    payload = {"items": items[:_MAX_ITEMS]}
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, HISTORY_PATH)


def record(provider: str, model: str, base_url: str = "", label: str = "") -> list[dict]:
    """记一条（保存成功后调用）。同 (provider, model) 去重后置顶。"""
    provider = (provider or "").strip().lower()
    model = (model or "").strip()
    if not model:
        return load()
    if provider not in ("ollama", "llamacpp", "openai"):
        provider = "openai"
    with _lock:
        items = load()
        items = [
            it
            for it in items
            if not (it["provider"] == provider and it["model"] == model)
        ]
        items.insert(
            0,
            {
                "provider": provider,
                "model": model,
                "base_url": (base_url or "").strip(),
                "label": (label or "").strip(),
                "ts": int(time.time()),
            },
        )
        _write(items)
        return items[:_MAX_ITEMS]


def remove(provider: str, model: str) -> list[dict]:
    """删一条历史（列表里可能要清理错记的条目）。"""
    provider = (provider or "").strip().lower()
    model = (model or "").strip()
    with _lock:
        items = [
            it
            for it in load()
            if not (it["provider"] == provider and it["model"] == model)
        ]
        _write(items)
        return items