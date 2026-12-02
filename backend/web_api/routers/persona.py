"""角色提示词的读取/覆盖/恢复（运行时热切换，不用重启后端）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from agent import persona_store
from web_api.core.runtime import reset_chat_agent
from web_api.core.security import (
    require_super_persona_read,
    require_super_persona_reset,
    require_super_persona_write,
)

router = APIRouter()


class PersonaBody(BaseModel):
    prompt: str = Field(min_length=1, max_length=20000)


@router.get("/api/persona")
def get_persona(_user: str = Depends(require_super_persona_read)) -> dict[str, Any]:
    """提示词状态。按需求不回提示词内容，只回当前用的是默认还是自定义。"""
    from agent import persona_store

    return {"custom": persona_store.load() is not None}


@router.put("/api/persona")
def set_persona(body: PersonaBody, _user: str = Depends(require_super_persona_write)) -> dict[str, Any]:
    """覆盖角色提示词并热重建 Agent，下一条消息即用新人设，无需重启。"""
    from agent import persona_store

    if not body.prompt.strip():
        raise HTTPException(status_code=422, detail="提示词不能为空")
    persona_store.save(body.prompt)
    reset_chat_agent()
    return {"ok": True, "custom": True}


@router.delete("/api/persona")
def restore_persona(_user: str = Depends(require_super_persona_reset)) -> dict[str, Any]:
    """清除覆盖，恢复 example_agent 里内置的默认提示词。"""
    from agent import persona_store

    persona_store.clear()
    reset_chat_agent()
    return {"ok": True, "custom": False}

