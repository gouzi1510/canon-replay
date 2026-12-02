"""模型加载进度用的 SSE 组帧。

与 agent/streaming.py 的 _sse 是两套格式，别混：
    本模块   data: {"event": ..., "data": ...}      —— /api/model/load 的进度条
    agent    event: ...\ndata: {...}                —— 聊天的 token 流
"""

import json
from typing import Any


def sse_frame(event: str, data: dict[str, Any]) -> str:
    """拼一帧进度 SSE。"""
    return f"data: {json.dumps({'event': event, 'data': data}, ensure_ascii=False)}\n\n"
