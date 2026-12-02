"""记忆查看与清理（仅超管）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from web_api.core.security import require_super, require_super_clear_memory

router = APIRouter()


@router.get("/api/memory")
async def memory_dump(_: str = Depends(require_super)):
    """智能体当前记忆（仅超级管理员）。

    直接把 clear_memory 里按会话隔离的历史原样吐出来，
    供「上下文查看」面板遍历展示——不做截断、不做摘要，看的就是模型真正拿到的东西。
    """
    from memory.store import current_rounds, dump_all

    sessions = await dump_all()
    return {
        "ok": True,
        "rounds": current_rounds(),
        "total_sessions": len(sessions),
        "total_messages": sum(item["message_count"] for item in sessions),
        "sessions": sessions,
    }


@router.delete("/api/memory")
async def memory_clear(_user: str = Depends(require_super_clear_memory)):
    """清空智能体的全部会话记忆（仅超级管理员）。

    clear_memory 里按会话隔离的历史全部丢弃，不可恢复；
    模型实例不动，下一条消息从零开始攒新记忆。

    注意：面板轨（_panel.json）和剧情状态机（_state.json 的 plot 键）
    必须一起清——三条数据不同步的话，注入给模型的是两套互相矛盾的
    进度（状态面板一套、剧情进度块另一套），小模型会在思考里反复纠结。
    """
    from memory.store import clear_all

    cleared = await clear_all()

    import asyncio

    from worldbook import panel as worldbook_panel
    from worldbook import store as worldbook_store

    await asyncio.to_thread(worldbook_panel.clear, "web")
    await asyncio.to_thread(worldbook_store.reset_plot)
    return {"ok": True, "cleared_sessions": cleared}

