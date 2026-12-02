"""聊天会话存档：「会话设置」页把当前会话的完整上下文命名存盘、恢复、删除。

背景：聊天上下文住在 memory.store（纯进程内存，且按记忆轮数截断），
重启即空、轮数一多旧消息被挤掉。这里把「此刻智能体真正拿到的全部
上下文」快照成 JSON 落盘（backend/date_data/chat_sessions/，运行时
数据不入库），需要时整体恢复回 memory。

恢复语义：**替换**——web 会话当前内容被清掉、换上存档，不可撤销，
所以前端做了两段式确认。保存语义：同名即覆盖（命名快照，不是流水）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from web_api.core import vault
from web_api.core.paths import BACKEND_DIR
from web_api.core.security import require_auth

router = APIRouter()

# 存档目录挂 date_data：整个目录本来就不入库（内含个人数据），聊天
# 记录同属此类，放这儿不用新开 .gitignore 条目
SESSIONS_DIR = os.path.join(BACKEND_DIR, "date_data", "chat_sessions")

# 网页聊天的固定会话 id（与 chat/routes.py、memory.store 口径一致）
WEB_SESSION = "web"

# ── 压缩上下文机器人的提示词（用户可在「会话存档」页改）──
# 存 date_data：运行时配置，不入库；没有这个文件就用默认值
PROMPT_PATH = os.path.join(BACKEND_DIR, "date_data", "compress_prompt.json")

DEFAULT_COMPRESS_SYSTEM = "你是对话记录压缩器。只输出摘要本身，不要任何开场白、解释或标题。"
DEFAULT_COMPRESS_USER = (
    "请把下面的聊天记录压缩成不超过 {max_chars} 字的摘要。"
    "必须保留：人物关系与称呼、重要决定与承诺、事件因果链、时间地点、未解决的悬念。"
    "忽略：寒暄、重复内容、与主线无关的闲聊。\n\n聊天记录：\n{text}"
)
# 每块摘要的基础字数预算：第 n 块 = base × (n + 1)，越早的块压得越狠。
# 用户可在「压缩上下文机器人」弹窗里改这个基数。
DEFAULT_COMPRESS_MAX_CHARS = 150


def _load_prompt() -> dict[str, Any]:
    """读用户自定义的压缩提示词与字数预算；缺字段/文件坏了都回落到默认值。"""
    base: dict[str, Any] = {
        "system": DEFAULT_COMPRESS_SYSTEM,
        "user": DEFAULT_COMPRESS_USER,
        "max_chars": DEFAULT_COMPRESS_MAX_CHARS,
    }
    data = vault.load_json(PROMPT_PATH, default=None)
    if not isinstance(data, dict):
        return base
    system = str(data.get("system") or "").strip()
    user = str(data.get("user") or "").strip()
    try:
        max_chars = int(data.get("max_chars") or DEFAULT_COMPRESS_MAX_CHARS)
    except (TypeError, ValueError):
        max_chars = DEFAULT_COMPRESS_MAX_CHARS
    return {
        "system": system or DEFAULT_COMPRESS_SYSTEM,
        "user": user or DEFAULT_COMPRESS_USER,
        "max_chars": min(2000, max(20, max_chars)),
    }


def _save_prompt(system: str, user: str, max_chars: int) -> None:
    vault.dump_json(
        PROMPT_PATH,
        {"system": system, "user": user, "max_chars": int(max_chars)},
    )

_NAME_LIMIT = 80
_MSG_LIMIT = 5000
_BODY_LIMIT = 200_000

# 压缩参数：最近 8 条原样保留（紧接着的对话要靠它们续上），
# 更早的按 16 条一块分给模型做摘要——最早的一块压得最狠（「优先压缩最早的文本」）
_KEEP_RECENT = 8
_CHUNK = 16

# 压缩任务锁：sid -> 状态。**锁在进程里而不是前端**——压缩要几分钟，
# 用户切个窗口回来组件早卸载了，本地 ref 全丢；有了这份状态，重新
# 进页面查一下就知道「还在压缩，别再点第二次」。同一时刻只允许一个
# 压缩任务（模型就一个，并发只会互相抢显存）。完成任务保留 10 分钟
# 供前端收尾展示，过期惰性清理。
_compress_jobs: dict[str, dict[str, Any]] = {}
_COMPRESS_KEEP_SEC = 600.0


def _compress_running_sid() -> str:
    for k, v in _compress_jobs.items():
        if v.get("status") == "running":
            return k
    return ""


def _compress_gc() -> None:
    now = time.time()
    for k in [
        k
        for k, v in _compress_jobs.items()
        if v.get("status") != "running" and now - v.get("ended_at", 0.0) > _COMPRESS_KEEP_SEC
    ]:
        _compress_jobs.pop(k, None)


def _slug(name: str) -> str:
    """名字 → 文件名安全的 id。Windows 文件名里这几个字符不能出现。"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned[:60] or "unnamed").strip()


def _path(sid: str) -> str:
    return os.path.join(SESSIONS_DIR, f"{sid}.json")


def _write_record(sid: str, record: dict[str, Any]) -> None:
    """原子落盘一份存档（先 .tmp 再 replace；启用 vault 时写密文）。"""
    vault.dump_json(_path(sid), record)


def _read_pool() -> dict[str, dict[str, Any]]:
    """把整个存档目录读进内存（sid → 原始记录）。

    增量存档要沿着 parent_id 往上追，逐个 _load_archive 会把同一份文件
    反复读好几遍；一次读全，后面全在内存里走。
    """
    out: dict[str, dict[str, Any]] = {}
    try:
        names = os.listdir(SESSIONS_DIR)
    except OSError:
        return out
    for fn in names:
        if not fn.endswith(".json"):
            continue
        try:
            data = vault.load_json(os.path.join(SESSIONS_DIR, fn), default=None)
        except ValueError:
            continue  # 解密失败/半截文件跳过，别让一个坏档带崩整页
        if isinstance(data, dict):
            out[fn[:-5]] = data
    return out


def _full_messages(
    data: dict[str, Any],
    sid: str = "",
    pool: dict[str, dict[str, Any]] | None = None,
    _seen: set[str] | None = None,
) -> list[dict[str, Any]]:
    """把「父档链 + 自己」拼回完整上下文。

    增量存档只在文件里放**新增的那一段**（parent_id 指向上游），所以要拿到
    完整上下文必须往上追。父档被删掉时按「能拼到多少算多少」返回——
    宁可少一段，也不要在恢复时直接 500。
    """
    own = list(data.get("messages") or [])
    pid = str(data.get("parent_id") or "")
    if not pid:
        return own
    if pool is None:
        pool = _read_pool()
    seen = set() if _seen is None else _seen
    # 环 / 异常深的自引用：断在这里，别把请求线程转死
    if pid in seen or len(seen) >= 64:
        return own
    seen.add(pid)
    parent = pool.get(pid)
    if not parent:
        return own
    return _full_messages(parent, pid, pool, seen) + own


def _common_prefix(cur: list[dict[str, Any]], arc: list[dict[str, Any]]) -> int:
    """两段消息从头开始能对上多少条（用 role + 正文比，reasoning 不参与）。

    聊天上下文只会往后追加，所以「重叠」必然是前缀重叠；一旦某条对不上，
    后面再像也不能算——那是两次不同的对话。
    """
    n = min(len(cur), len(arc))
    for i in range(n):
        a, b = cur[i], arc[i]
        if str(a.get("role")) != str(b.get("role")):
            return i
        if str(a.get("content") or "") != str(b.get("content") or ""):
            return i
    return n


def _split_overlap(
    cur: list[dict[str, Any]], skip_sid: str = ""
) -> tuple[int, str, str]:
    """找出「被现有存档覆盖得最多」的那份，返回 (重叠条数, 父档 id, 父档名)。

    skip_sid 是本次要写的目标档：同名覆盖时它自己不能当父档，
    否则新档的 parent_id 会指向自己，读的时候就是死循环。
    """
    best = (0, "", "")
    pool = _read_pool()          # 读一次，所有档都在内存里追链
    for sid, data in pool.items():
        if sid == skip_sid:
            continue
        full = _full_messages(data, sid, pool)
        if not full:
            continue
        k = _common_prefix(cur, full)
        if k > best[0]:
            best = (k, sid, str(data.get("name") or sid))
    return best


def _check_sid(sid: str) -> None:
    """sid 来自 URL，先掐掉路径段：不允许借 id 跳出存档目录。"""
    if not re.fullmatch(r"[^/\\]+", sid or "") or sid in (".", ".."):
        raise HTTPException(status_code=400, detail="无效的存档 id")


async def _current_messages() -> list[dict[str, Any]]:
    """当前 web 会话在智能体记忆里的完整消息（带 reasoning）。"""
    from memory.store import get_messages_full

    return await get_messages_full(WEB_SESSION)


def _list_archives() -> list[dict[str, Any]]:
    """扫目录拼列表（只带摘要）。最新存档排最前。

    count / chars 只算**本档实际存下的那一段**（增量存档不含继承来的部分），
    继承关系单独用 parent_name 报给前端，由它拼成「… 字（继承于 xxx）」。
    """
    pool = _read_pool()
    out: list[dict[str, Any]] = []
    for sid, data in pool.items():
        messages = data.get("messages")
        if not isinstance(messages, list):
            messages = []
        last = messages[-1] if messages else {}
        # 父档名字现查现取：父档被改名后，子档的说明要跟着变，
        # 所以只存 parent_id 就够了，名字以父档文件里的为准
        pid = str(data.get("parent_id") or "")
        pname = ""
        if pid:
            pdata = pool.get(pid) or {}
            pname = str(pdata.get("name") or data.get("parent_name") or pid)
        out.append(
            {
                "id": sid,
                "name": str(data.get("name") or sid),
                "count": len(messages),
                # 字符总量（正文计，reasoning 不算——那是思考过程不是上下文正文）
                "chars": sum(len(str(m.get("content") or "")) for m in messages),
                "saved_at": float(data.get("saved_at") or 0),
                "preview": str(last.get("content") or "")[:80],
                # 增量存档：这一段是从哪份档接过来的
                "parent_id": pid,
                "parent_name": pname,
            }
        )
    out.sort(key=lambda s: -s["saved_at"])
    return out


def _save_archive(
    name: str,
    messages: list[dict[str, Any]],
    parent_id: str = "",
    parent_name: str = "",
    inherited: int = 0,
    panel: dict[str, Any] | None = None,
    plot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "name": name,
        "saved_at": time.time(),
        "messages": messages,
    }
    # 面板快照：角色面板抽离后已经不在消息正文里了（正文是干净的剧情），
    # 存档不带它的话，恢复存档就丢掉了面板——存档必须自带一份。
    if panel:
        record["panel"] = panel
    # plot 快照：剧情状态机（current/done/nodes_done）也是会话状态的一部分。
    # 恢复旧档时只回滚面板不回滚 plot，注入的就是「旧章面板 + 新章进度」
    # 两套矛盾数据，GM 下一轮直接精神分裂。
    if plot:
        record["plot"] = plot
    # 只有真的继承了才写这两个字段，普通存档保持原来的形状
    if parent_id:
        record["parent_id"] = parent_id
        record["parent_name"] = parent_name
    sid = _slug(name)
    _write_record(sid, record)
    if parent_id:
        note = f"已保存「{name}」（新增 {len(messages)} 条，前 {inherited} 条继承自「{parent_name}」）"
    else:
        note = f"已保存「{name}」（{len(messages)} 条消息）"
    return {"ok": True, "id": sid, "message": note}


def _panel_snapshot() -> dict[str, Any]:
    """当前面板快照（存档用）。读失败返回空 dict，不阻断存档。"""
    try:
        from worldbook import panel as worldbook_panel

        return worldbook_panel.snapshot("web")
    except Exception:  # noqa: BLE001 — 面板读不出来不该让存档失败
        return {}


def _plot_snapshot() -> dict[str, Any]:
    """当前剧情状态机快照（存档用）。读失败返回空 dict，不阻断存档。"""
    try:
        from worldbook import store as worldbook_store

        return worldbook_store.plot_state()
    except Exception:  # noqa: BLE001
        return {}


def _restore_plot_from_archive(data: dict[str, Any]) -> None:
    """存档恢复时把剧情状态机一并回滚（与面板轨同进同退）。

    优先用存档自带的 plot 快照；旧档没有快照时从面板快照**推导**：
    current 取面板章节，nodes_done 取进度「X/N」的 X，
    done 按章节顺序重建为 current 之前的章节。
    面板也没有（更老的档）→ 整体归零开新局。
    """
    from worldbook import store as worldbook_store

    snap = data.get("plot")
    if isinstance(snap, dict) and snap:
        worldbook_store.set_plot_state({
            k: snap.get(k) for k in worldbook_store.PLOT_KEYS
        })
        return

    panel = data.get("panel")
    cur = panel.get("current") if isinstance(panel, dict) else None
    cur = cur if isinstance(cur, dict) else {}
    chapter = str(cur.get("chapter") or "").strip()
    if not chapter:
        worldbook_store.reset_plot()
        return

    patch: dict[str, Any] = {"current": chapter}
    m = re.match(r"(\d+)\s*/\s*(\d+)", str(cur.get("progress") or ""))
    if m:
        patch["nodes_done"] = max(0, int(m.group(1)))
        # 推导出的计数归属本章——否则「只增不减」会把别的章攒的数顶回来
        patch["nodes_chapter"] = chapter
    try:
        from worldbook import plot as worldbook_plot

        titles = [
            c["title"]
            for c in worldbook_plot.plot_chapters(worldbook_store.load_entries())
        ]
        if chapter in titles:
            patch["done"] = titles[: titles.index(chapter)]
    except Exception:  # noqa: BLE001 — 章节表拿不到就保留 done 现状
        pass
    worldbook_store.set_plot_state(patch)


def _load_archive(sid: str) -> dict[str, Any]:
    _check_sid(sid)
    path = _path(sid)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="存档不存在（可能已被删除）")
    try:
        data = vault.load_json(path, default=None)
    except ValueError as e:
        raise HTTPException(status_code=500, detail=f"存档解密失败：{e}")
    if not isinstance(data, dict):
        raise HTTPException(status_code=500, detail="存档文件损坏，读不出来")
    data["id"] = sid
    return data


def _delete_archive(sid: str) -> None:
    """删存档。若有子档继承它，先把这段内容接给子档，再删。

    增量存档的链是「子档只存新增」，父档一删，子档就少了前面一大截，
    恢复出来的上下文会凭空截断——这种损坏很难被发现（不报错，只是内容变少）。
    所以删除时把本档的 messages 并进每个子档，让链从本档的上一层重新接上。
    """
    _check_sid(sid)
    path = _path(sid)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="存档不存在（可能已被删除）")

    pool = _read_pool()
    me = pool.get(sid)
    if me is not None:
        my_msgs = list(me.get("messages") or [])
        grand_id = str(me.get("parent_id") or "")
        grand_name = str(me.get("parent_name") or "")
        for cid, child in pool.items():
            if cid == sid or str(child.get("parent_id") or "") != sid:
                continue
            child["messages"] = my_msgs + list(child.get("messages") or [])
            if grand_id:
                child["parent_id"] = grand_id
                child["parent_name"] = grand_name
            else:
                # 本档就是链首：子档从此自成完整档
                child.pop("parent_id", None)
                child.pop("parent_name", None)
            _write_record(cid, child)

    os.remove(path)


# ────────────────────────── 压缩 ──────────────────────────


def _transcript(messages: list[dict[str, Any]]) -> str:
    """把消息列表拼成模型可读的对话文本（reasoning 不进——那是思考过程）。"""
    lines = []
    for m in messages:
        who = "用户" if m.get("role") == "user" else "角色"
        lines.append(f"{who}: {str(m.get('content') or '')}")
    return "\n\n".join(lines)


async def _llm_summarize(text: str, max_chars: int) -> str:
    """用站内当前模型（Ollama / llama.cpp / 云端同一出口）压一段记录成摘要。

    提示词可由「压缩上下文机器人」菜单自定义（见 compress-prompt 接口）：
    用户模板里 {max_chars} 换成该块的字数预算，{text} 换成聊天记录；
    模板里没写 {text} 就把记录接在末尾。
    """
    from model.bot_model import build_bot_model

    conf = _load_prompt()
    user_text = conf["user"].replace("{max_chars}", str(max_chars))
    user_text = (
        user_text.replace("{text}", text)
        if "{text}" in user_text
        else f"{user_text}\n\n聊天记录：\n{text}"
    )

    llm, model_note = build_bot_model()
    logging.getLogger("canon-replay.sessions").info("压缩摘要用模型：%s", model_note)
    resp = await llm.ainvoke(
        [
            ("system", conf["system"]),
            ("user", user_text),
        ]
    )
    content = resp.content
    if isinstance(content, list):  # 个别多模态模型返回分段列表
        content = "".join(str(p) for p in content if isinstance(p, str))
    return str(content).strip()


def _write_archive(name: str, messages: list[dict[str, Any]]) -> tuple[str, str]:
    """按名字落盘，重名自动加序号（压缩生成副本用，不覆盖任何现有档）。

    压缩产物是**完整上下文**（不是增量），所以不带 parent_id：
    它就是一份自足的新档，原档删了也不影响它。
    """
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    candidate = name
    k = 2
    while os.path.isfile(_path(_slug(candidate))):
        candidate = f"{name} {k}"
        k += 1
    sid = _slug(candidate)
    record = {"name": candidate, "saved_at": time.time(), "messages": messages}
    _write_record(sid, record)
    return candidate, sid


def _rename_archive(sid: str, new_name: str) -> dict[str, Any]:
    """改名：换 name 字段；id（文件名）跟着名字走，需要时把文件挪过去。

    目标名字若已映射到另一份存档的文件，直接打回而不是悄悄覆盖——
    「保存」覆盖的是用户自己刚存的那份，「重命名」把别人的档顶掉
    大概率是手滑，让他自己先删才稳。
    """
    _check_sid(sid)
    new_name = new_name.strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="名字不能为空")
    if len(new_name) > _NAME_LIMIT:
        raise HTTPException(status_code=400, detail=f"名字太长（上限 {_NAME_LIMIT} 字符）")

    path = _path(sid)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="存档不存在（可能已被删除）")
    try:
        data = vault.load_json(path, default=None)
    except ValueError as e:
        raise HTTPException(status_code=500, detail=f"存档解密失败：{e}")
    if not isinstance(data, dict):
        raise HTTPException(status_code=500, detail="存档文件损坏，读不出来")

    new_sid = _slug(new_name)
    data["name"] = new_name

    if new_sid != sid and os.path.isfile(_path(new_sid)):
        raise HTTPException(status_code=400, detail=f"已有同名存档「{new_name}」，请换个名字")

    target = _path(new_sid)
    vault.dump_json(target, data)
    if new_sid != sid:
        os.remove(path)
        # 子档的 parent_id 还指着老 id：不跟着改，继承关系就断在这里。
        # 父档的显示名是读列表时现取的，所以只修 id 就够了
        for cid, child in _read_pool().items():
            if str(child.get("parent_id") or "") == sid:
                child["parent_id"] = new_sid
                _write_record(cid, child)
    return {"ok": True, "id": new_sid, "message": f"已重命名为「{new_name}」"}


@router.get("/api/chat/sessions/archives")
async def session_archives_list(_: str = Depends(require_auth)):
    """存档列表（摘要，按保存时间倒序）。"""
    return await asyncio.to_thread(_list_archives)


@router.post("/api/chat/sessions/archives")
async def session_archives_save(body: dict[str, Any], _: str = Depends(require_auth)):
    """把当前会话的全部上下文命名保存（同名覆盖），**与已有存档重叠的部分不重复存**。

    上下文直接从 memory.store 取——那是智能体拼提示词真正用的那份，
    跟聊天页看到的历史同源，不会有「页面一套、模型一套」的偏差。

    增量策略：聊天只会往后接，所以连聊几轮存几次档，内容几乎全是重复的。
    存之前先和现有存档比前缀，命中哪份就只把**后面新增的那段**落盘，
    并记下 parent_id；读列表时显示成「N 条 · M 字（继承于 xxx）」，
    恢复时再沿 parent 链拼回完整上下文（见 _full_messages）。
    """
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="请先给存档起个名字")
    if len(name) > _NAME_LIMIT:
        raise HTTPException(status_code=400, detail=f"名字太长（上限 {_NAME_LIMIT} 字符）")

    messages = await _current_messages()
    if not messages:
        raise HTTPException(status_code=400, detail="当前会话没有可保存的上下文（先聊几句再来）")

    # 兜底截断：防手滑，不防恶意
    trimmed: list[dict[str, Any]] = []
    for m in messages:
        row: dict[str, Any] = {
            "role": str(m.get("role")),
            "content": str(m.get("content") or "")[:_BODY_LIMIT],
        }
        reasoning = str(m.get("reasoning") or "")
        if reasoning:
            row["reasoning"] = reasoning[:_BODY_LIMIT]
        # 该轮的面板（角色面板已从正文抽离，面板是它的唯一载体）
        panel = m.get("panel")
        if isinstance(panel, dict) and panel:
            row["panel"] = panel
        trimmed.append(row)
        if len(trimmed) >= _MSG_LIMIT:
            break

    # 同名覆盖时要把「自己」排除掉：否则新档的 parent_id 会指回自己，成环
    target_sid = await asyncio.to_thread(_slug, name)
    overlap, parent_id, parent_name = await asyncio.to_thread(
        _split_overlap, trimmed, target_sid
    )

    if overlap >= len(trimmed):
        # 一个字都没多：不落盘，也不生成空档
        who = f"「{parent_name}」" if parent_name else "已有存档"
        return {
            "ok": True,
            "id": parent_id,
            "skipped": True,
            "message": f"当前上下文已经完整包含在{who}里，没有新增内容，未重复保存",
        }

    delta = trimmed[overlap:]
    # 面板快照跟存档一起存。增量存档的面板是「当前面板」——
    # 面板本身就是"此刻的状态"，恢复后用户预期也是回到存档时的状态，
    # 所以取当前最新的一份是对的（存档那一刻它就是最新的）。
    return await asyncio.to_thread(
        _save_archive,
        name,
        delta,
        parent_id,
        parent_name,
        overlap,
        _panel_snapshot(),
        _plot_snapshot(),
    )


@router.post("/api/chat/sessions/archives/{sid}/restore")
async def session_archives_restore(sid: str, _: str = Depends(require_auth)):
    """恢复存档：清掉 web 会话当前内容，整份换上存档（不可撤销）。

    恢复后聊天页下次进页面从 /chat/conversations/web 拉历史，
    拉到的就是存档内容；智能体的后续对话也接着这份上下文走。

    增量存档只存了「新增那一段」，所以这里必须沿 parent 链拼回完整上下文，
    否则恢复出来的会是一段没头没尾的对话。
    """
    data = await asyncio.to_thread(_load_archive, sid)
    messages = await asyncio.to_thread(_full_messages, data, sid)
    if not messages:
        raise HTTPException(status_code=500, detail="存档里没有消息，恢复个寂寞")

    from memory.store import clear_user, set_messages

    await clear_user(WEB_SESSION)
    await set_messages(WEB_SESSION, messages)

    # 面板一并回滚：存档带了面板快照就恢复它。
    # 不恢复的话，恢复完的消息是「回到第 5 轮」，面板却还是第 13 轮的——
    # 状态和剧情对不上，GM 下一轮会被误导。
    panel_snap = data.get("panel")
    if isinstance(panel_snap, dict) and panel_snap:
        try:
            from worldbook import panel as worldbook_panel

            await asyncio.to_thread(worldbook_panel.restore, WEB_SESSION, panel_snap)
        except Exception as e:  # noqa: BLE001 — 面板恢复失败不该让整个恢复失败
            logging.getLogger("canon-replay.sessions").warning("面板恢复失败：%s", e)
    else:
        # 更老的档（还没有面板快照机制）：清掉现面板，别让新章状态挂在旧剧情上
        try:
            from worldbook import panel as worldbook_panel

            await asyncio.to_thread(worldbook_panel.clear, WEB_SESSION)
        except Exception as e:  # noqa: BLE001
            logging.getLogger("canon-replay.sessions").warning("面板清理失败：%s", e)

    # 剧情状态机一并回滚（自带快照恢复 / 从面板推导 / 归零），与面板同进同退
    try:
        await asyncio.to_thread(_restore_plot_from_archive, data)
    except Exception as e:  # noqa: BLE001 — plot 回滚失败不该让整个恢复失败
        logging.getLogger("canon-replay.sessions").warning("剧情状态回滚失败：%s", e)

    return {
        "ok": True,
        "message": f"已恢复「{data.get('name') or sid}」（{len(messages)} 条消息），回聊天页即可接着聊",
    }


@router.get("/api/chat/sessions/compress-status")
async def session_compress_status(_: str = Depends(require_auth)):
    """压缩任务状态（前端切窗口回来后恢复「压缩中」锁定 + 进度条用）。"""
    _compress_gc()
    return {
        "running": _compress_running_sid(),
        "jobs": {
            k: {
                "status": v["status"],
                "message": v["message"],
                "chunk": int(v.get("chunk") or 0),
                "total": int(v.get("total") or 0),
            }
            for k, v in _compress_jobs.items()
        },
    }


@router.post("/api/chat/sessions/archives/{sid}/compress-cancel")
async def session_archives_compress_cancel(sid: str, _: str = Depends(require_auth)):
    """取消正在进行的压缩：直接 cancel 那个 asyncio 任务。

    两段式确认在**前端**做（第一次点变「取消压缩？」，再点才真取消）；
    这里只负责动手。任务被取消后状态翻 cancelled，前端轮询收尾。
    """
    job = _compress_jobs.get(sid)
    if not job or job.get("status") != "running":
        return {"ok": False, "message": "没有正在进行的压缩任务"}
    task = job.get("task")
    if task is None or task.done():
        return {"ok": False, "message": "压缩任务已经结束了"}
    task.cancel()
    return {"ok": True, "message": "正在取消压缩…"}


@router.get("/api/chat/sessions/compress-prompt")
async def compress_prompt_get(_: str = Depends(require_auth)):
    """压缩上下文机器人当前用的提示词与字数预算（含默认值，方便前端「恢复默认」）。"""
    conf = _load_prompt()
    return {
        "system": conf["system"],
        "user": conf["user"],
        "max_chars": conf["max_chars"],
        "default_system": DEFAULT_COMPRESS_SYSTEM,
        "default_user": DEFAULT_COMPRESS_USER,
        "default_max_chars": DEFAULT_COMPRESS_MAX_CHARS,
        "placeholders": ["{max_chars}", "{text}"],
    }


@router.put("/api/chat/sessions/compress-prompt")
async def compress_prompt_put(body: dict[str, Any], _: str = Depends(require_auth)):
    """保存自定义压缩提示词与字数预算。system / user 留空、max_chars 缺省 = 回到默认值。"""
    system = str(body.get("system") or "").strip()
    user = str(body.get("user") or "").strip()
    if len(system) > 4000 or len(user) > 8000:
        raise HTTPException(status_code=400, detail="提示词太长了（系统 4000 / 用户 8000 字以内）")
    try:
        max_chars = int(body.get("max_chars") or DEFAULT_COMPRESS_MAX_CHARS)
    except (TypeError, ValueError):
        max_chars = DEFAULT_COMPRESS_MAX_CHARS
    if not 20 <= max_chars <= 2000:
        raise HTTPException(status_code=400, detail="每块字数预算要在 20~2000 之间")
    _save_prompt(
        system or DEFAULT_COMPRESS_SYSTEM,
        user or DEFAULT_COMPRESS_USER,
        max_chars,
    )
    return {"ok": True, **_load_prompt()}


@router.post("/api/chat/sessions/archives/{sid}/compress")
async def session_archives_compress(sid: str, _: str = Depends(require_auth)):
    """用当前模型把存档压成一份精简副本（原档原样保留）。

    策略：最近 8 条原样保留（续对话全靠它们），更早的按 16 条一块
    交给模型做摘要；**最早的一块预算最狠**（150 字封顶），越接近
    现在的块留得越多——细节的价值随时间衰减，正好把上下文预算
    花在最需要的地方。摘要拼成一条「前情提要」放在副本最前面。

    锁：进程内的任务状态表（见 _compress_jobs）。同一份存档压缩中
    再点、或任何压缩进行中又开新的，都打回 running 提示而不是
    悄悄并发——模型只有一个，并发只是互相抢显存。
    """
    _compress_gc()
    running = _compress_running_sid()
    if running == sid:
        return {"ok": False, "running": True, "message": "这份存档正在压缩中，稍等片刻"}
    if running:
        return {"ok": False, "running": True, "message": "已有另一份存档在压缩中，等它跑完再来"}

    data = await asyncio.to_thread(_load_archive, sid)
    # 增量存档只存了新增段，压缩必须拿完整上下文——否则「精简」会把前半段
    # 直接丢掉，压出来的副本比原档还缺内容
    messages = await asyncio.to_thread(_full_messages, data, sid)
    if not isinstance(messages, list) or len(messages) <= _KEEP_RECENT + 2:
        raise HTTPException(status_code=400, detail="存档太短，不值得压缩")

    total_chunks = (len(messages) - _KEEP_RECENT + _CHUNK - 1) // _CHUNK
    _compress_jobs[sid] = {
        "status": "running",
        "message": "",
        "ended_at": 0.0,
        # 任务句柄给「取消」用；chunk/total 给前端进度条
        "task": asyncio.current_task(),
        "chunk": 0,
        "total": total_chunks,
    }
    started = time.time()
    try:
        early = messages[:-_KEEP_RECENT]
        recent = messages[-_KEEP_RECENT:]

        summaries: list[str] = []
        # 每块预算基数可在「压缩上下文机器人」里改：第 n 块 = base × (n + 1)
        base_budget = _load_prompt()["max_chars"]
        for idx, off in enumerate(range(0, len(early), _CHUNK)):
            chunk = early[off : off + _CHUNK]
            # 最早的块压得最狠，往后逐块放宽
            budget = base_budget * (idx + 1)
            try:
                summary = await _llm_summarize(_transcript(chunk), budget)
            except Exception as e:  # noqa: BLE001 — 模型失败要把原因说清
                raise HTTPException(
                    status_code=502,
                    detail=f"压缩到第 {idx + 1}/{total_chunks} 块时模型调用失败：{e}",
                ) from e
            if summary:
                summaries.append(summary)
            # 每完成一块刷一次进度，前端 3 秒轮询拿得到
            _compress_jobs[sid]["chunk"] = idx + 1

        if not summaries:
            raise HTTPException(status_code=502, detail="模型没有产出任何摘要，未生成副本")

        head = {
            "role": "user",
            "content": "【前情提要（由模型压缩生成）】\n" + "\n\n".join(summaries),
        }
        new_messages = [head, *recent]

        orig_name = str(data.get("name") or sid)
        final_name, new_sid = await asyncio.to_thread(
            _write_archive, f"{orig_name}·精简", new_messages
        )
        before = sum(len(str(m.get("content") or "")) for m in messages)
        after = sum(len(str(m.get("content") or "")) for m in new_messages)
        message = (
            f"已生成精简副本「{final_name}」：{before} 字 → {after} 字"
            f"（{len(messages)} 条 → {len(new_messages)} 条，耗时 {time.time() - started:.0f} 秒）"
        )
        _compress_jobs[sid] = {
            "status": "done", "message": message, "ended_at": time.time(),
        }
        return {
            "ok": True,
            "id": new_sid,
            "name": final_name,
            "before_chars": before,
            "after_chars": after,
            "message": message,
        }
    except asyncio.CancelledError:
        # 「取消压缩」：任务被 cancel 打断。状态落 cancelled 让前端轮询
        # 收尾；响应本身发不回去（任务已死），无所谓——没人在等它了
        _compress_jobs[sid] = {
            "status": "cancelled", "message": "已取消压缩", "ended_at": time.time(),
        }
        return {"ok": False, "cancelled": True, "message": "已取消压缩"}
    except HTTPException as e:
        _compress_jobs[sid] = {
            "status": "error", "message": str(e.detail), "ended_at": time.time(),
        }
        raise
    except Exception as e:  # noqa: BLE001 — 意外失败也要解锁并留档原因
        _compress_jobs[sid] = {
            "status": "error", "message": str(e), "ended_at": time.time(),
        }
        raise HTTPException(status_code=500, detail=f"压缩失败：{e}") from e


@router.put("/api/chat/sessions/archives/{sid}/rename")
async def session_archives_rename(sid: str, body: dict[str, Any], _: str = Depends(require_auth)):
    """重命名存档（文件 id 跟着名字走）。"""
    return await asyncio.to_thread(_rename_archive, sid, str(body.get("name") or ""))


@router.delete("/api/chat/sessions/archives/{sid}")
async def session_archives_delete(sid: str, _: str = Depends(require_auth)):
    """删除一份存档（不可恢复）。"""
    await asyncio.to_thread(_delete_archive, sid)
    return {"ok": True, "message": "已删除"}
