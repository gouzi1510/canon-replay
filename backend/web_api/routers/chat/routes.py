"""网页版聊天的接口层。

流式生成与连接是解耦的：生成跑独立 asyncio.Task，把事件投进队列并实时同步到
任务缓冲；SSE 连接只是观察窗口。前端断线/刷新/切页面都不会打断生成，回来
从 /api/chat/task 取完整结果——这是「回复被截断」的解药。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from web_api.core import cipher
from web_api.core.security import require_auth

router = APIRouter()


# ──────────────────────────网页版聊天 ──────────────────────────

# 聊天附图：只认 png/jpeg/webp 的 dataURL（base64 段允许空白符，解出来再验）
import base64
import re as _re

_IMAGE_DURL_RE = _re.compile(
    r"^data:image/(png|jpeg|jpg|webp);base64,([A-Za-z0-9+/=\r\n]+)$"
)
_IMAGE_MAX_BYTES = 8 * 1024 * 1024  # 解码后 8MB 封顶，9B 模型的视觉塔吃不下更大的


def _parse_chat_image(image: str) -> tuple[str, str]:
    """校验聊天附图，返回 (mime, base64)。不合格直接 400，别让垃圾进智能体。"""
    m = _IMAGE_DURL_RE.match((image or "").strip())
    if not m:
        raise HTTPException(
            status_code=400,
            detail="图片格式不支持：只接受 png / jpeg / webp 的 base64 dataURL",
        )
    mime = "image/jpeg" if m.group(1) == "jpg" else f"image/{m.group(1)}"
    try:
        raw = base64.b64decode(m.group(2), validate=True)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="图片 base64 数据损坏") from e
    if len(raw) > _IMAGE_MAX_BYTES:
        raise HTTPException(status_code=400, detail="图片太大（解码后超过 8MB）")

    # 识图闸门：能力表只此一份（model_config/names.py 的 VISION_MODELS）。
    # 前端隐藏按钮只是体验层，这里是真正的防线——绕过 UI 直打接口也进不来
    from model import settings  # 延迟导入：建模慢，别拖慢服务启动
    from model_config.names import supports_vision

    cur = settings.current()
    # 三种来源（Ollama / llama.cpp / 云端）的当前模型名由 active_model 统一给出，
    # 别再各自 if 一遍——加起来的地方漏一处就会「明明换了模型仍报不支持识图」
    model_name = str(cur.get("active_model") or "")
    if not supports_vision(model_name):
        raise HTTPException(
            status_code=400,
            detail=f"当前模型（{model_name or '未知'}）不支持识图，"
                   f"请先在设置页切换到支持识图的模型（如 本地模型-通用9B）",
        )
    return mime, m.group(2)


class ChatBody(BaseModel):
    # 带图发送时允许空文本（后端补默认提问语），所以不再 min_length=1
    question: str = Field(default="")
    # 图片 dataURL（data:image/png;base64,...），仅识图模型可用
    image: str | None = None
    # 会话 id 用来隔离记忆；不传就用固定值，等于单会话
    session_id: str = Field(default="web")
    # normal=普通对话；continue=续写（不加用户消息，增量拼回最后一条回答）
    mode: str = Field(default="normal")


class StopBody(BaseModel):
    session_id: str = Field(default="web")


# 进行中的聊天任务：session_id -> 生成任务（asyncio.Task）。
# 「停止」按钮调 /api/chat/stop 时直接 cancel 它——不能指望客户端断开
# 连接来传播取消：走 Cloudflare 等反代时，客户端断开根本不会立刻传到源站，
# 表现就是「点了停止，后端和 Ollama 还在闷头生成」。
_chat_tasks: dict[str, asyncio.Task] = {}

# 网页生成任务缓冲：session_id -> 实时状态。
# **这是「页面刷新 / 网络波动截断回复」的解药**：生成跑在独立任务里，
# SSE 连接只是观察窗口——刷新、断网、切后台都不会打断生成，内容
# 实时落在这里；前端恢复时来 GET /api/chat/task 取，完整不缺角。
# done/error 后保留 _WEB_GEN_KEEP_SEC 秒供前端拉取，新任务开始时覆盖。
_web_gen: dict[str, dict[str, Any]] = {}
_WEB_GEN_KEEP_SEC = 600.0


def _web_gen_snapshot(session_id: str) -> dict[str, Any] | None:
    """取一份生成任务快照；完成超过保留期或不存在时返回 None（惰性清理）。"""
    st = _web_gen.get(session_id)
    if st is None:
        return None
    if st.get("status") in ("done", "error"):
        if time.time() - st.get("ended_at", 0.0) > _WEB_GEN_KEEP_SEC:
            _web_gen.pop(session_id, None)
            return None
    return {
        "status": st["status"],
        "question": st.get("question", ""),
        "content": st.get("content", ""),
        "reasoning": st.get("reasoning", ""),
        "error": st.get("error", ""),
    }


@router.get("/api/chat/task")
async def chat_task(session_id: str = "web", _: str = Depends(require_auth)):
    """查询某会话正在进行的（或刚完成的）生成任务状态。

    前端在两种情况下靠它兜底：① 页面刷新/切走时有未收完的回复，
    回来轮询到 done 再拉历史；② 生成中途断网，SSE 断了但后台还在
    生成——轮询到 done 直接拿完整内容，不用重发问题重新生成。
    """
    return cipher.wrap({"task": _web_gen_snapshot(session_id)})


@router.post("/api/chat/stop")
async def chat_stop(body: StopBody, _: str = Depends(require_auth)):
    """主动叫停指定会话正在进行的生成。

    cancel 的是**生产者任务**（不是 SSE 响应任务）：stream_reply 收到
    CancelledError 直接放弃这一轮、不写记忆（用户点停止 = 丢弃），
    缓冲随即标记 done，SSE 也会收到结束事件收尾。
    """
    task = _chat_tasks.pop(body.session_id, None)
    if task is not None and not task.done():
        task.cancel()
        return {"ok": True, "stopped": True}
    return {"ok": True, "stopped": False}


@router.post("/api/chat/stream")
async def chat_stream(body: ChatBody, _: str = Depends(require_auth)):
    """网页版流式对话：直连智能体，不经过 run_tool 的 QQ 流程。

    **生成与连接解耦**（生产者-消费者）：agent 的流式生成跑在独立
    asyncio.Task 里，把事件投进队列并实时同步到 _web_gen 缓冲；SSE
    response 只是个消费者。以前两者绑死——刷新页面/网络波动把连接
    一掐，生成跟着被 cancel，回复就截断了；现在连接断了生成照跑，
    前端恢复时从缓冲或记忆里拿完整内容。
    """
    from agent.streaming import _sse, stream_reply  # 延迟导入：建模慢，别拖慢服务启动

    # 传输加密：前端把 question/image 封成 ENC1: 信封；这里解封。
    # 明文请求（旧客户端/降级）不带前缀，open_text 原样返回，兼容。
    question = cipher.open_text(body.question).strip()
    if body.image:
        body.image = cipher.open_text(body.image)
    image_meta: tuple[str, str] | None = None
    if body.image:
        image_meta = _parse_chat_image(body.image)
        if not question:
            question = "请看这张图片"  # 只发图不打字的默认提问语
    if not question:
        raise HTTPException(status_code=400, detail="消息不能为空")

    session_id = body.session_id
    queue: asyncio.Queue = asyncio.Queue()
    buf = _web_gen[session_id] = {
        "status": "running", "question": question,
        "content": "", "reasoning": "", "error": "", "ended_at": 0.0,
    }

    async def produce() -> None:
        """生产者：独立任务跑完整轮生成，连接死活与它无关。"""
        task = asyncio.current_task()
        if task is not None:
            _chat_tasks[session_id] = task
        try:
            async for event, data in stream_reply(
                session_id, question, image=image_meta, mode=body.mode
            ):
                if event == "token":
                    buf["content"] += str(data.get("content", ""))
                elif event == "reasoning":
                    buf["reasoning"] += str(data.get("content", ""))
                queue.put_nowait((event, data))
            buf["status"] = "done"
        except asyncio.CancelledError:
            # 「停止」按钮：stream_reply 不落记忆（没回上话的轮次不存），
            # 缓冲里保留已生成的半截给前端收尾展示
            buf["status"] = "done"
        except Exception as e:  # noqa: BLE001 — 缓冲里也要留下失败原因
            buf["status"] = "error"
            buf["error"] = str(e)
        finally:
            buf["ended_at"] = time.time()
            if _chat_tasks.get(session_id) is task:
                _chat_tasks.pop(session_id, None)
            queue.put_nowait(("__end__", {}))

    produce_task = asyncio.create_task(produce())

    async def gen():
        # status 全部由 stream_reply 透传：开场白 + 中途的「正在动用工具/
        # 工具跑完了」——工具节点期间 token 断流，这些状态是用户判断
        # 「没死机」的唯一线索，绝不能跳。以前无脑跳 status 是因为
        # 那会儿除了开场白没有别的状态可发
        try:
            while True:
                event, data = await queue.get()
                if event == "__end__":
                    break
                yield _sse(event, data)
                if event == "error":
                    break
        finally:
            # 连接断开（刷新/断网）只结束消费者；生产者自己跑完并落记忆。
            # 故意**不** cancel produce_task——这正是本次修复的核心。
            pass

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/api/chat/messages/delete-turn")
async def chat_delete_turn(body: dict, _: str = Depends(require_auth)):
    """删除一轮对话：user + assistant 成对走（「删除消息」工具）。

    body.index 是这一轮里任意一条消息在记忆里的下标——前端选中
    user 气泡或 assistant 气泡都行，落到的都是同一对。找不到配对
    打 404，绝不静默乱删。
    """
    from memory.store import delete_turn

    try:
        index = int(body.get("index", -1))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="index 必须是整数")
    result = await delete_turn("web", index)
    if result is None:
        raise HTTPException(status_code=404, detail="找不到这一轮对话（可能已被删除）")
    return {"ok": True, **result, "message": "已删除这一轮对话"}


@router.post("/api/chat/regenerate-prepare")
async def chat_regenerate_prepare(_: str = Depends(require_auth)):
    """「重新生成」第一步：把最后一轮（user+assistant）从记忆里摘掉，
    返回当时的提问文本——前端拿它原样再走一遍 /chat/stream，流式管线
    会把这条提问重新写回记忆，等于同一问题换个回答。

    图片轮的附图本体不在记忆里（只存了「［图片］」标记），重新生成
    时无法附图，这里把标记剥掉如实降级。
    """
    from memory.store import get_messages_full, pop_last

    full = await get_messages_full("web")
    if len(full) < 2 or full[-2]["role"] != "user" or full[-1]["role"] != "assistant":
        raise HTTPException(status_code=400, detail="没有可重新生成的轮次")
    popped = await pop_last("web", 2)
    question = str(popped[0]["content"])
    if question.endswith("［图片］"):
        question = question[: -len("［图片］")]
    return cipher.wrap({"ok": True, "question": question})


@router.post("/api/chat/messages/delete-batch")
async def chat_delete_batch(body: dict, _: str = Depends(require_auth)):
    """批量删轮（「上下文查看」面板的多选删除）。

    body.session_id 缺省 web；body.indexes 是若干消息下标（user/assistant
    都行，后端自动配成对）。一次请求一趟锁删完，不怕下标位移。
    """
    from memory.store import delete_turns

    session_id = str(body.get("session_id") or "web")
    raw = body.get("indexes")
    if not isinstance(raw, list) or not raw:
        raise HTTPException(status_code=400, detail="indexes 不能为空")
    try:
        indexes = [int(i) for i in raw]
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="indexes 必须是整数数组")
    deleted = await delete_turns(session_id, indexes)
    if not deleted:
        raise HTTPException(status_code=404, detail="没有可删除的轮次（可能已被删除）")
    return {"ok": True, "deleted": deleted, "message": f"已删除 {deleted} 轮对话"}


@router.get("/api/chat/conversations")
async def chat_conversations(_: str = Depends(require_auth)):
    """会话列表。

    网页版目前只有一个连续会话（记忆存在 clear_memory 里），
    所以返回单条；等以后真做了多会话表再扩展。
    """
    return {
        "items": [
            {
                "id": "web",
                "title": "GM",
                "updated_at": _now_iso(),
            }
        ]
    }


@router.get("/api/chat/conversations/{conversation_id}")
async def chat_conversation_detail(conversation_id: str, _: str = Depends(require_auth)):
    """单个会话的完整消息列表——前端进页面/切回来时恢复历史用。

    **这个接口以前漏了**：前端 openConversation() 一直在打
    /chat/conversations/web，打到不存在的路由上必 404，于是每次
    进页面都恢复失败、只剩一句欢迎语——表现就是「切个窗口回来
    对话记录全没了」。记忆本来就在 clear_memory 里躺着，只是没人读。

    记忆是纯内存缓存（30 分钟不活跃会被定时清理），所以这里读到的
    就是「最近还在活跃」的那批消息，跟智能体实际上下文一致。
    """
    if conversation_id != "web":
        raise HTTPException(status_code=404, detail="会话不存在")

    from memory.store import get_messages_full

    history = await get_messages_full("web")
    return cipher.wrap({
        "id": "web",
        "title": "GM",
        "updated_at": _now_iso(),
        # clear_memory 只存 role/content/reasoning，没有时间戳——给 0 占位，
        # 前端的 timestamp 只用于排序兜底，气泡上不显示。
        # reasoning 是深度思考文本，切页面回来靠它恢复「深度思考」块
        "messages": [
            {
                "role": m["role"],
                "content": m["content"],
                "reasoning": m.get("reasoning", ""),
                # 该轮抽离出的角色面板（历史面板——往回翻能看到当时的状态）
                "panel": m.get("panel") or {},
                "timestamp": 0,
            }
            for m in history
        ],
        # 当前面板（面板轨的最新快照）。消息里的 panel 是「那一轮」的，
        # 这个是「现在」的——进页面就能显示，不用等下一轮。
        "panel": _current_panel(),
    })


def _current_panel() -> dict:
    """当前角色面板（面板轨快照）。读失败就返回空壳，别把接口搞挂。

    世界书关闭 = 纯聊天：不回显 GM 面板 / 行动选项的旧快照，否则用户
    换成人设「自定义人设」、关掉世界书后，进页面还是一屏跑团状态。
    """
    try:
        from worldbook import panel as worldbook_panel
        from worldbook import store as worldbook_store

        if not worldbook_store.is_enabled():
            return {}
        return worldbook_panel.current("web")
    except Exception:  # noqa: BLE001 — 面板读不出来不该让历史接口 500
        return {}


@router.get("/api/chat/panel")
async def chat_panel(_: str = Depends(require_auth)):
    """当前角色面板（最新完整快照 + 变更史）。

    面板是独立于消息流的状态（worldbook/panel.py），所以它有自己的接口：
    前端进页面拉一次就能显示当前状态，不必等下一轮 GM 输出。
    """
    try:
        from worldbook import panel as worldbook_panel
        from worldbook import store as worldbook_store

        if not worldbook_store.is_enabled():
            # 世界书关闭：连面板变更史一起停，纯聊天页面不该有 GM 残留
            return {"ok": True, "panel": {}, "history": []}
        return {
            "ok": True,
            "panel": _current_panel(),
            "history": worldbook_panel.history("web"),
        }
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"读取面板失败：{e}")


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()
