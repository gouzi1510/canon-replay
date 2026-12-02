"""世界书管理接口（挂在「世界书」页下）。

条目读写、总开关、角色卡导出/导入/清理。条目全部用户手输——
左名单 + 内联三层表单；导入的角色卡 JSON 会同时接管提示词
（persona_store）和世界书，并自动启用。

路由本体住 worldbook/ 包里（功能的代码都收在自己的文件夹），
注册时从 web_api/routers/__init__.py 挂一行即可。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from agent import persona_store
from agent.builder import reset_agent
from agent.prompts import ACTIVE_PROMPT
from web_api.core.security import require_auth
from web_api.core.paths import BACKEND_DIR
from worldbook import engine, plot, store

logger = logging.getLogger("canon-replay.worldbook")

router = APIRouter()

# 角色卡导出格式标记（导入时校验用）
CARD_SPEC = "canon-replay-card-v1"


class EntriesBody(BaseModel):
    entries: list[dict] = Field(default_factory=list)


class EnabledBody(BaseModel):
    enabled: bool


@router.get("/api/worldbook/entries")
async def get_entries(_: None = Depends(require_auth)):
    return {
        "entries": store.load_entries(),
        "enabled": store.is_enabled(),
        "name": store.book_name(),
        "version": book_version(),
    }


@router.get("/api/worldbook/version")
async def get_version(_: None = Depends(require_auth)):
    """世界书版本指纹：给前端做缓存校验的轻量接口（不回条目）。

    条目库 1.3MB / 数百条，以前每次切进世界书页都全量重拉一遍。
    前端先问版本、版本没变就不拉条目。指纹只取 worldbook.json 的
    mtime + 条目数——**故意不含 _state.json**：剧情状态机每轮聊天都
    写 _state.json（stall_rounds/nodes_done），带上它等于每聊一轮缓存
    作废，白设。enabled/书名的改动都经前端自己的写接口（保存即作废
    缓存），跨设备改这两个字段的滞后属于可接受的小概率陈旧。
    """
    return {"version": book_version()}


def book_version() -> str:
    """版本指纹：worldbook.json 的 mtime + 条目数（load_entries 走 mtime 缓存）。"""
    try:
        mt = os.path.getmtime(store.BOOK_PATH)
    except OSError:
        mt = 0.0
    return f"{mt:.6f}:{len(store.load_entries())}"


class NameBody(BaseModel):
    name: str = ""


@router.put("/api/worldbook/name")
async def put_name(body: NameBody, _: None = Depends(require_auth)):
    """改世界书名称（导出角色卡 / 复制链接时的下载文件名）。"""
    return {"ok": True, "name": store.set_book_name(body.name)}


@router.put("/api/worldbook/entries")
async def put_entries(body: EntriesBody, _: None = Depends(require_auth)):
    saved = store.save_entries(body.entries)
    reset_agent()  # 库从空变非空（或反之）时，lookup_lore 工具的挂载要跟着变
    return {"entries": saved}


@router.post("/api/worldbook/enabled")
async def set_enabled(body: EnabledBody, _: None = Depends(require_auth)):
    store.set_enabled(body.enabled)
    reset_agent()  # 开关决定简介注入和 lookup_lore 工具挂载
    return {"ok": True, "enabled": body.enabled}


def _clear_panel_safe() -> None:
    """清掉 web 会话的面板轨（换卡/清书时用）。失败不阻断主流程。"""
    try:
        from worldbook import panel

        panel.clear("web")
    except Exception as exc:  # noqa: BLE001
        logger.warning("清空面板轨失败：%s", exc)


@router.post("/api/worldbook/clear")
async def clear_worldbook(_: None = Depends(require_auth)):
    """清空全部条目并关闭世界书（回到「只用人设提示词」的干净状态）。"""
    store.save_entries([])
    store.set_enabled(False)
    store.set_book_name("")  # 名字也一并清掉，下次导入重新取文件名
    # 剧情进度与面板是「某一本书的会话状态」——书没了状态也得归零，
    # 否则换书后注入的还是旧书章节和旧进度，模型拿到的是矛盾数据。
    store.reset_plot()
    _clear_panel_safe()
    reset_agent()
    return {"ok": True}


@router.get("/api/worldbook/export")
async def export_card(download: int = 0, _: None = Depends(require_auth)):
    """导出角色卡：提示词 + 世界书条目打包成一个 JSON。

    带 `download=1` 时以**附件**形式回给浏览器（Content-Disposition），
    前端不再用 blob 本地拼文件——那样只有在导出的那台设备上能拿到文件，
    手机/其他设备点按钮什么都不会发生。改成直链后，链接发到浏览器中打开
    也能直接下载。鉴权照旧走 token 查询参数（与二维码接口同一套）。
    """
    card = {
        "spec": CARD_SPEC,
        "name": store.book_name(),
        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "prompt": persona_store.load() or "",
        "entries": store.load_entries(),
        "enabled": store.is_enabled(),
    }
    if not download:
        return card

    body = json.dumps(card, ensure_ascii=False, indent=2).encode("utf-8")
    # 文件名用世界书名称（导入时的文件名，可编辑）；没起名才回落到日期默认
    base = store.book_name() or f"章节重演卡_{time.strftime('%Y-%m-%d')}"
    name = f"{base}.json"
    # 中文文件名必须用 RFC 5987 的 filename* 编码，直接塞 filename= 会乱码；
    # 前面再给个 ASCII 兜底给不认 filename* 的老浏览器
    return Response(
        content=body,
        media_type="application/json",
        headers={
            "Content-Disposition": (
                'attachment; filename="canon-replay-card.json"; '
                f"filename*=UTF-8''{quote(name)}"
            ),
            "Cache-Control": "no-store",
        },
    )


@router.post("/api/worldbook/import")
async def import_card(file: UploadFile, _: None = Depends(require_auth)):
    """导入角色卡 JSON：提示词即刻接管人设，世界书条目替换 + 自动启用。"""
    raw = await file.read()
    # 多卷《示例小说》成品 较大体积（正文 较大体积 不可压缩），放宽到 10MB；
    # 条目数另有 store._MAX_ENTRIES=5000 兜底，超体积的畸形文件依旧被这一条拦住。
    if len(raw) > 10_000_000:
        raise HTTPException(status_code=400, detail="文件过大（上限 10MB）")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="不是有效的 JSON 文件")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="JSON 结构不对，需要对象")
    if data.get("spec") != CARD_SPEC:
        raise HTTPException(
            status_code=400,
            detail=f"不是章节重演卡（spec 应为 {CARD_SPEC}，收到 {data.get('spec')!r}）",
        )

    prompt = data.get("prompt")
    entries = data.get("entries")
    if not isinstance(prompt, str) or not prompt.strip():
        raise HTTPException(status_code=400, detail="卡里没有有效的提示词")
    if not isinstance(entries, list):
        raise HTTPException(status_code=400, detail="卡里没有世界书条目列表")

    persona_store.save(prompt.strip())
    saved = store.save_entries(entries)
    store.set_enabled(True)  # 导入即自动启用
    # 世界书名称跟着卡走：卡里带 name 用卡的，否则取上传文件名（去扩展名）
    card_name = str(data.get("name") or "").strip()
    if not card_name and file.filename:
        card_name = os.path.splitext(file.filename)[0].strip()
    store.set_book_name(card_name)
    # 换卡 = 开新局：旧卡攒的剧情进度和面板对新卡全是噪声，
    # 留着只会让注入出现「新卡章节 + 旧卡进度」的矛盾数据。
    store.reset_plot()
    _clear_panel_safe()
    reset_agent()
    logger.info("导入角色卡 %s：%d 条条目，提示词 %d 字", file.filename, len(saved), len(prompt))
    return {"ok": True, "entry_count": len(saved), "prompt_len": len(prompt), "name": store.book_name()}


# ────────────── 内置书库：backend/date_data/book/ 下的角色卡 ──────────────
# 用户把成品卡都堆在这个目录里，前端「三横线」钮展开成列表直接挑，
# 不用每次走系统文件选择器（手机上加个文件很麻烦）。
#
# YYYY-MM-DD 起支持**目录**：一本书拆成多卷（示例小说/示例小说_第五卷…）时，
# 把 json 全部塞进同名文件夹，列表里当一条「目录」显示（条目数=各文件之和），
# 点它 = 按文件名顺序合并加载（提示词取第一份非空的，条目按 title 去重）。
# 默认卡了 2MB 拆分上限，多卷拆分才是常态，目录这条路必须能走。

LIBRARY_DIR = os.path.join(BACKEND_DIR, "date_data", "book")


class LibraryLoadBody(BaseModel):
    file: str


def _library_target(name: str) -> tuple[str, list[str]]:
    """书库条目名 → (kind, 文件绝对路径列表)。

    只允许取书库目录下的 .json 或**直接子目录里的 .json**，
    挡住 ../ 之类的路径穿越；目录递归深度卡 2 层（子目录/再一层），
    防止有人把整个角色卡工程目录塞进来扫出一堆无关 json。
    """
    raw = str(name or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or ".." in raw.split("/"):
        raise HTTPException(status_code=400, detail="文件名不合法")
    parts = [p for p in raw.split("/") if p and p != "."]
    if not parts or len(parts) > 2:
        raise HTTPException(status_code=400, detail="文件名不合法")
    path = os.path.join(LIBRARY_DIR, *parts)
    real = os.path.realpath(path)
    if not real.startswith(os.path.realpath(LIBRARY_DIR) + os.sep):
        raise HTTPException(status_code=400, detail="文件名不合法")

    if os.path.isfile(real):
        if not real.lower().endswith(".json"):
            raise HTTPException(status_code=400, detail="文件名不合法")
        return "file", [real]

    if os.path.isdir(real):
        files: list[str] = []
        # 目录内一层 + 再一层（够覆盖「书/卷/*.json」和「书/*.json」两种摆法）
        for dirpath, dirnames, filenames in os.walk(real):
            depth = os.path.relpath(dirpath, real).count(os.sep)
            if depth > 1:
                dirnames[:] = []
                continue
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for fn in sorted(filenames):
                if fn.lower().endswith(".json") and not fn.startswith("."):
                    files.append(os.path.join(dirpath, fn))
        if not files:
            raise HTTPException(status_code=404, detail="这个目录里没有 json 卡")
        return "dir", files

    raise HTTPException(status_code=404, detail="书库里没有这个文件或目录")


def _count_entries_fast(path: str) -> int:
    """读卡里的条目数。走 json.loads（C 实现，6.7MB 的 多卷卡约 25ms），
    别自己逐字符扫——同样一遍 Python 循环慢 7 倍，纯属负优化。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (ValueError, OSError, UnicodeDecodeError):
        return 0
    entries = data.get("entries") if isinstance(data, dict) else None
    return len(entries) if isinstance(entries, list) else 0


@router.get("/api/worldbook/library")
async def list_library(_: None = Depends(require_auth)):
    """列出书库里的角色卡：文件（.json）与目录（多卷合并）两类。

    条目数是流式扫一遍文件里 "entries" 数组的条数，不整份 json.loads——
    多卷的灵山卡 6.7MB，18 个文件全解析要好几秒，前端列表会卡住。
    目录只统计条目数与总大小，条目内容加载时才合并。
    """
    current = store.book_name()
    items: list[dict] = []
    if os.path.isdir(LIBRARY_DIR):
        for fn in sorted(os.listdir(LIBRARY_DIR)):
            path = os.path.join(LIBRARY_DIR, fn)
            if os.path.isfile(path) and fn.lower().endswith(".json"):
                title = os.path.splitext(fn)[0]
                size = 0
                count = 0
                try:
                    size = os.path.getsize(path)
                    count = _count_entries_fast(path)
                except OSError:
                    pass
                items.append({
                    "kind": "file",
                    "file": fn,
                    "title": title,
                    "size": size,
                    "entries": count,
                    "current": bool(current) and current == title,
                })
            elif os.path.isdir(path) and not fn.startswith("."):
                files: list[str] = []
                for dirpath, dirnames, filenames in os.walk(path):
                    depth = os.path.relpath(dirpath, path).count(os.sep)
                    if depth > 1:
                        dirnames[:] = []
                        continue
                    dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
                    for sub in sorted(filenames):
                        if sub.lower().endswith(".json") and not sub.startswith("."):
                            files.append(os.path.join(dirpath, sub))
                if not files:  # 空目录/没有 json 的目录不占列表
                    continue
                size = 0
                count = 0
                for fp in files:
                    try:
                        size += os.path.getsize(fp)
                        count += _count_entries_fast(fp)
                    except OSError:
                        pass
                items.append({
                    "kind": "dir",
                    "file": fn,
                    "title": fn,
                    "size": size,
                    "entries": count,
                    "files": len(files),
                    "current": bool(current) and current == fn,
                })
    # 目录排在文件前面（多卷本就是主战场），同类按名字
    items.sort(key=lambda it: (0 if it["kind"] == "dir" else 1, it["title"]))
    return {"dir": LIBRARY_DIR, "items": items, "current": current}


@router.post("/api/worldbook/library/load")
async def load_from_library(body: LibraryLoadBody, _: None = Depends(require_auth)):
    """从书库加载一张卡（文件或目录）：与上传导入同一条处理链。

    目录 = 多卷合集：按文件名顺序读全部 json，条目依次拼接后按
    (category, title) 去重（同名保留第一份——多卷卡常自带重复的公共
    世界观条目）；提示词取第一份非空的（同一张卡拆出来的各卷 prompt 相同）。
    """
    kind, paths = _library_target(body.file)
    total_size = 0
    for p in paths:
        try:
            total_size += os.path.getsize(p)
        except OSError:
            pass
    if total_size > 40_000_000:
        raise HTTPException(status_code=400, detail="卡过大（目录合计上限 40MB）")

    prompt = ""
    declared_name = ""
    merged: list[dict] = []
    used: list[str] = []
    seen: set[tuple[str, str]] = set()
    skipped = 0
    for p in paths:
        try:
            with open(p, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (ValueError, OSError, UnicodeDecodeError):
            if kind == "file":
                raise HTTPException(status_code=400, detail="不是有效的 JSON 文件")
            logger.warning("书库目录里跳过坏文件：%s", p)
            continue
        if not isinstance(data, dict):
            if kind == "file":
                raise HTTPException(status_code=400, detail="JSON 结构不对，需要对象")
            continue
        if data.get("spec") != CARD_SPEC:
            if kind == "file":
                raise HTTPException(
                    status_code=400,
                    detail=f"不是章节重演卡（spec 应为 {CARD_SPEC}，收到 {data.get('spec')!r}）",
                )
            logger.warning("书库目录里跳过非角色卡：%s", p)
            continue
        if not prompt:
            cand = data.get("prompt")
            if isinstance(cand, str) and cand.strip():
                prompt = cand.strip()
        # 卡自带的 name 优先（与上传导入同口径）；目录则用目录名当书名
        if not declared_name:
            declared_name = str(data.get("name") or "").strip()
        entries = data.get("entries")
        if not isinstance(entries, list):
            continue
        for e in entries:
            if not isinstance(e, dict):
                continue
            key = (str(e.get("category") or ""), str(e.get("title") or ""))
            if key in seen:
                skipped += 1
                continue
            seen.add(key)
            merged.append(e)
        used.append(os.path.basename(p))

    if not prompt:
        raise HTTPException(status_code=400, detail="卡里没有有效的提示词")
    if not merged:
        raise HTTPException(status_code=400, detail="卡里没有世界书条目列表")

    persona_store.save(prompt)
    saved = store.save_entries(merged)
    store.set_enabled(True)
    if kind == "dir":
        # 书名 = 请求里的顶层目录名（不取具体卷文件名）
        card_name = str(body.file or "").strip().replace("\\", "/").split("/")[0] or "未命名目录"
    else:
        card_name = declared_name or os.path.splitext(os.path.basename(paths[0]))[0]
    store.set_book_name(card_name)
    store.reset_plot()
    _clear_panel_safe()
    reset_agent()
    logger.info(
        "书库加载角色卡 %s（%s）：%d 个文件，%d 条条目（去重跳过 %d），提示词 %d 字",
        body.file, kind, len(used), len(saved), skipped, len(prompt),
    )
    return {
        "ok": True,
        "entry_count": len(saved),
        "prompt_len": len(prompt),
        "name": card_name,
        "kind": kind,
        "files": len(used),
        "dedup": skipped,
    }


@router.get("/api/worldbook/extract-prompts")
async def get_extract_prompts(_: None = Depends(require_auth)):
    """四类提取机器人 + 润色机器人的提示词（含默认值，方便前端「恢复默认」）。"""
    return {
        "prompts": store.load_extract_prompts(),
        "defaults": {
            **store.DEFAULT_EXTRACT_PROMPTS,
            store.POLISH_KEY: store.DEFAULT_POLISH_PROMPT,
        },
        "categories": [*store.CATEGORIES, store.POLISH_KEY],
    }


class ExtractPromptBody(BaseModel):
    category: str
    prompt: str = ""


@router.put("/api/worldbook/extract-prompts")
async def put_extract_prompt(body: ExtractPromptBody, _: None = Depends(require_auth)):
    """保存某一类的提取提示词（含润色机器人）；prompt 留空 = 恢复该类默认值。"""
    if body.category not in store.CATEGORIES and body.category != store.POLISH_KEY:
        raise HTTPException(status_code=400, detail=f"未知类目：{body.category}")
    if len(body.prompt) > 6000:
        raise HTTPException(status_code=400, detail="提示词太长了（6000 字以内）")
    saved = store.save_extract_prompt(body.category, body.prompt)
    logger.info("提取提示词已更新：%s", body.category)
    return {"ok": True, "prompts": saved}


@router.get("/api/worldbook/prompt-preview")
async def prompt_preview(_: None = Depends(require_auth)):
    """「提示词查看」：当前 LLM 实际拿到的上下文（前两段）。

    对话历史刻意不返回——太占格子，页面只看人设与世界书两段。
    """
    system_prompt = persona_store.load() or ACTIVE_PROMPT
    wb_block = engine.context_block()
    return {
        "system_prompt": system_prompt,
        "worldbook_block": wb_block,
        "has_lookup_tool": engine.build_lookup_tool() is not None,
    }


class PolishBody(BaseModel):
    # 选中要抽取的对话轮次（聊天页当前上下文里的第几轮，从 0 开始）
    round_indexes: list[int] = Field(default_factory=list)
    # 只抽这一类（表单里点润色，新建的是角色就只抽角色）；空 = 全套抽
    category: str = ""


class MergeBody(BaseModel):
    """缝合润色的入参：库里现有版本 + 润色版本，让模型合并。

    field 为空 = 整条合并（四个字段都出）；指定字段名 = 只缝那一个字段。
    """
    category: str
    title: str
    field: str = ""
    existing: dict = Field(default_factory=dict)
    polished: dict = Field(default_factory=dict)


# 润色：总量卡一道，避免把整本聊天记录塞给模型
_POLISH_TOTAL = 14000

_POLISH_SYSTEM = (
    "你是世界书条目编辑助手。你只输出一个 JSON 对象，不要任何解释、前言或代码块标记。"
)


def _rounds(messages: list[dict]) -> list[dict]:
    """把消息流按「一问一答」切成轮次（assistant 连续多条会并进同一轮）。"""
    rounds: list[dict] = []
    cur: dict | None = None
    for m in messages:
        role = str(m.get("role") or "")
        content = str(m.get("content") or "")
        if role == "user":
            if cur is not None:
                rounds.append(cur)
            cur = {"user": content, "assistant": ""}
        elif role == "assistant":
            if cur is None:
                rounds.append({"user": "", "assistant": content})
            else:
                cur["assistant"] += content
                rounds.append(cur)
                cur = None
        # system / 其它角色不进轮次
    if cur is not None:
        rounds.append(cur)
    return rounds


@router.get("/api/worldbook/polish-sources")
async def polish_sources(_: None = Depends(require_auth)):
    """AI 润色的可选来源：聊天页当前上下文，按轮返回摘要。"""
    from memory.store import get_messages_full
    from web_api.routers.chat.sessions import WEB_SESSION

    msgs = await get_messages_full(WEB_SESSION)
    out = []
    for i, r in enumerate(_rounds(msgs)):
        chars = len(r["user"]) + len(r["assistant"])
        out.append(
            {
                "index": i,
                # 预览给足 400 字：弹窗要能看出这一轮聊了什么再决定选不选
                "q": r["user"][:400],
                "a": r["assistant"][:400],
                "chars": chars,
            }
        )
    return {"rounds": out}


# ── 四套抽取规则来自 store.load_extract_prompts()：每类一套，用户可在
#    「角色/地区/世界观/事件 机器人」弹窗里查看与修改（默认值见 store） ──


def _catalog(entries: list[dict]) -> str:
    """现有条目目录（分类 + 名字 + 简介摘要）：让模型分清「已有（合并润色）」和「新增」。"""
    lines: list[str] = []
    for cat in store.CATEGORIES:
        names = []
        for e in entries:
            if (e.get("category") or "") != cat:
                continue
            title = str(e.get("title") or "").strip()
            if not title:
                continue
            brief = str(e.get("brief") or "").strip().replace("\n", " ")
            names.append(f"{title}（{brief[:30]}）" if brief else title)
        lines.append(f"{cat}：{'、'.join(names) if names else '（空）'}")
    return "\n".join(lines)


def _build_polish_prompt(
    rules: dict[str, str],
    catalog: str,
    transcript: str,
    cats: tuple[str, ...] = store.CATEGORIES,
) -> str:
    """拼润色的 user 消息：目录 + 对话 + 抽取规则 + 润色机器人的共同要求。

    共同要求来自 store（用户可在世界书页「润色机器人」里改），
    默认值见 store.DEFAULT_POLISH_PROMPT。cats 限定本次整理哪几套——
    表单里按类目润色时只给一类，提示词里也要说死，不然模型照样四套全输出。
    """
    sets = "\n".join(f"- 【{cat}】{rules.get(cat, '')}" for cat in cats)
    scope = (
        f"按下面**这一套**规则整理（{cats[0]}）"
        if len(cats) == 1
        else f"按下面**{len(cats)}套**规则分别整理，一套都不能省（该套没内容就给空数组）"
    )
    text = (
        "【现有世界书目录】\n"
        f"{catalog}\n\n"
        "【选中的对话】\n"
        f"{transcript}\n\n"
        f"【任务】\n通读上面的对话，{scope}：\n"
        f"{sets}\n\n"
        + (rules.get(store.POLISH_KEY) or store.DEFAULT_POLISH_PROMPT)
    )
    if len(cats) == 1:
        # 单类目时收口：共同要求第 8 条的四套 JSON 模板容易被照抄，
        # 这里追加一段明确的范围限定，模型对「最后一条指令」最服帖
        text += (
            f"\n\n【本次范围】只整理「{cats[0]}」一套：JSON 里只保留「{cats[0]}」一个键，"
            f'即 {{"{cats[0]}":[...]}}，其它套一律不要输出。'
        )
    return text


def _parse_json_block(text: str) -> dict:
    """模型偶尔会包 ```json 或带客套话：截出第一个完整的 {...} 再解析。"""
    s = text.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[-1]
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("没有 JSON 对象")
    return json.loads(s[start : end + 1])


def _as_text(val: object) -> str:
    """把模型给的字段值转成一段文本。

    **必须容忍数组**：提示词里写「分条罗列」，模型就常把 content 输出成
    ["细节一", "细节二"]。早期这里只认 str，非字符串一律当空串，
    结果「具体细节」永远是（空）——界面上看着像根本没生成。
    对象同理，展开成「键：值」逐行。
    """
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        return "\n".join(t for t in (_as_text(x) for x in val) if t)
    if isinstance(val, dict):
        rows = [(str(k), _as_text(v)) for k, v in val.items()]
        return "\n".join(f"{k}：{v}" for k, v in rows if v)
    if isinstance(val, (int, float)):
        return str(val)
    return ""


def _clean_title(val: object) -> str:
    """标题取第一行，并剥掉模型爱加的包裹符。

    模型很爱把事件写成「【示例事件】」——名字里带括号，之后按名字
    检索、拼提示词都要跟着转义，索性入库前剥掉一层。
    """
    text = _as_text(val)
    if not text:
        return ""
    first = text.splitlines()[0].strip()
    m = re.fullmatch(r"[【\[「『《〈(（]\s*(.+?)\s*[】\]」』》〉)）]", first)
    return m.group(1).strip() if m else first


# 模型会把字段名复读进字段值里（appearance: "外貌：未详细提及…"），
# 前端展示时自己会加「外貌：」前缀，不剥就是「外貌：外貌：…」。
# 中英冒号都认；只剥一次，剥完的正文原样保留。
_FIELD_OF = {"appearance": ("外貌", "外表"), "personality": ("性格",),
             "brief": ("简介",), "content": ("具体细节", "细节")}


def _strip_label(field: str, text: str) -> str:
    for name in _FIELD_OF.get(field, ()):
        for colon in ("：", ":"):
            head = f"{name}{colon}"
            if text.startswith(head):
                return text[len(head):].lstrip()
    return text


def _to_sets(parsed: dict, cats: tuple[str, ...] = store.CATEGORIES) -> tuple[list[dict], int]:
    """模型解析出的 JSON → 前端要的结构（顺手清洗脏数据）。

    做四件清洗，都是踩过的：
      1. 字段值可能是数组/对象（「分条罗列」会诱发），用 _as_text 摊平成文本；
      2. 标题可能被模型包一层【】；
      3. 整条全空的（模型偶尔给空对象占位）直接丢掉，别让它进世界书；
      4. 剧情条目模型可能顺带给一个 related（本章涉及哪些角色/地点/事件），
         拆成名字数组塞进 linked。名字必须对得上现有条目，对不上的直接丢——
         留着只会在 UI 里显示成一堆「已失效」，反而干扰作者。
    非「角色」的两项固定清空——地区和事件没有外貌性格，留着只会污染检索。
    cats 限定整理哪几套：表单按类目润色时只给一类，其它套直接忽略。
    """
    known = {str(e.get("title") or "").strip() for e in store.load_entries()}
    sets: list[dict] = []
    count = 0
    for cat in cats:
        raw = parsed.get(cat)
        if not isinstance(raw, list):
            continue
        entries: list[dict] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            title = _clean_title(item.get("title"))
            if not title or title in seen:
                continue

            fields = {k: _strip_label(k, _as_text(item.get(k))) for k in
                      ("appearance", "personality", "brief", "content")}
            if not any(fields.values()):
                continue
            seen.add(title)

            is_role = cat == "角色"
            entry = {
                "category": cat,
                "title": title,
                "appearance": fields["appearance"] if is_role else "",
                "personality": fields["personality"] if is_role else "",
                "brief": fields["brief"],
                "content": fields["content"],
            }
            if cat == "剧情":
                entry["linked"] = _linked_names(item.get("related"), known)
            entries.append(entry)
        if entries:
            sets.append({"category": cat, "entries": entries})
            count += len(entries)
    return sets, count


def _linked_names(raw: object, known: set[str]) -> list[str]:
    """把模型给的 related 收成「现有条目里确实存在的名字」列表。"""
    text = _as_text(raw)
    names: list[str] = []
    for part in re.split(r"[,，、;；\n/]+", text):
        name = _clean_title(part)
        if name and name in known and name not in names:
            names.append(name)
    return names[:40]


@router.post("/api/worldbook/polish")
async def polish_entry(body: PolishBody, _: None = Depends(require_auth)):
    """AI 润色（全局）：从选中对话里识别所有实体，按角色/地区/世界观/事件/剧情分组输出。

    只返回结果，落库由前端确认后统一保存。
    """
    from memory.store import get_messages_full
    from model.bot_model import build_bot_model
    from web_api.routers.chat.sessions import WEB_SESSION

    if not body.round_indexes:
        raise HTTPException(status_code=400, detail="至少选一轮对话")

    # 表单里按类目润色：新建的是角色就只抽角色，地区就只抽地区
    cats: tuple[str, ...] = store.CATEGORIES
    if body.category:
        if body.category not in store.CATEGORIES:
            raise HTTPException(status_code=400, detail=f"未知类目：{body.category}")
        cats = (body.category,)

    rounds = _rounds(await get_messages_full(WEB_SESSION))
    chunks: list[str] = []
    total = 0
    for idx in body.round_indexes:
        if idx < 0 or idx >= len(rounds):
            continue
        r = rounds[idx]
        piece = f"【第 {idx + 1} 轮】\n用户：{r['user']}\n角色：{r['assistant']}"
        if total + len(piece) > _POLISH_TOTAL:
            piece = piece[: max(0, _POLISH_TOTAL - total)]
        if not piece:
            break
        chunks.append(piece)
        total += len(piece)
        if total >= _POLISH_TOTAL:
            break
    if not chunks:
        raise HTTPException(status_code=400, detail="选中的轮次没有内容，先说几句话再润色")

    catalog = _catalog(store.load_entries())
    rules = store.load_extract_prompts()
    llm, model_note = build_bot_model()
    logger.info("润色用模型：%s", model_note)
    try:
        resp = await llm.ainvoke(
            [
                ("system", _POLISH_SYSTEM),
                ("user", _build_polish_prompt(rules, catalog, "\n\n".join(chunks), cats)),
            ]
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("润色调用模型失败：%s", exc)
        raise HTTPException(status_code=502, detail=f"模型调用失败：{exc}")

    content = resp.content
    if isinstance(content, list):  # 多模态模型会回分段列表
        content = "".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in content
        )
    try:
        parsed = _parse_json_block(str(content))
    except (ValueError, json.JSONDecodeError):
        logger.warning("润色返回无法解析：%s", str(content)[:200])
        raise HTTPException(status_code=502, detail="模型没有返回可解析的结果，再试一次")

    sets, count = _to_sets(parsed, cats)
    if not sets:
        raise HTTPException(status_code=502, detail="模型没有识别出任何条目，再试一次")

    logger.info("润色完成：%d 套 / %d 条（%d 轮对话，类目：%s）",
                len(sets), count, len(chunks), "、".join(cats))
    return {"ok": True, "sets": sets}


_MERGE_PROMPT = """下面是同一个世界书条目（可能只给一个字段）的两个版本。
请把两边合并成更好的版本：

1. 两边的**事实细节一条都不能丢**：现有版本里已有的设定、润色版本里新增的描写都要保留。
2. 两边说法冲突时，取更具体、更符合对话内容的那个，不要凭空编造两边都没有的设定。
3. 语气自然融合，不要机械拼接，也不要出现「现有版本」「润色版本」这类字样。
4. 字段值一律是字符串，不要数组/对象；具体细节用换行分条；不要写「外貌：」这类字段名前缀。"""

# 字段名 → 中文标签（提示词和清洗共用）
_FIELD_NAMES = {"appearance": "外貌", "personality": "性格",
                "brief": "简介", "content": "具体细节"}


@router.post("/api/worldbook/polish-merge")
async def polish_merge(body: MergeBody, _: None = Depends(require_auth)):
    """缝合润色：现有条目 × 润色版本 → 模型合并，前端确认后落库。

    field 指定字段名时只合并那一个字段（对比窗口是按行操作的）；
    为空时整条合并。只返回结果不写库——落库永远由前端确认。
    """
    from model.bot_model import build_bot_model

    if body.field and body.field not in _FIELD_NAMES:
        raise HTTPException(status_code=400, detail=f"未知字段：{body.field}")
    keys = [body.field] if body.field else list(_FIELD_NAMES)

    def _fmt(version: dict, label: str) -> str:
        rows = []
        for k in keys:
            text = _as_text(version.get(k))
            if text:
                rows.append(f"{_FIELD_NAMES[k]}：{text}")
        return f"【{label}】\n" + ("\n".join(rows) if rows else "（空）")

    if not any(_as_text(v.get(k)) for v in (body.existing, body.polished) for k in keys):
        raise HTTPException(status_code=400, detail="两边的这个字段都是空的，没东西可合并")

    keys_line = "、".join(_FIELD_NAMES[k] for k in keys)
    json_example = "{" + ", ".join(f'"{k}": "..."' for k in keys) + "}"
    prompt = (
        f"条目类别：{body.category}\n条目名称：{body.title}\n\n"
        f"{_fmt(body.existing, '现有版本')}\n\n{_fmt(body.polished, '润色版本')}\n\n"
        f"{_MERGE_PROMPT}\n\n"
        f"只输出一个 JSON 对象，键为 {keys_line}，不要任何解释或代码块标记：\n{json_example}"
    )

    llm, model_note = build_bot_model()
    logger.info("缝合润色用模型：%s（%s / %s / %s）",
                model_note, body.category, body.title, body.field or "整条")
    try:
        resp = await llm.ainvoke([("system", _POLISH_SYSTEM), ("user", prompt)])
    except Exception as exc:  # noqa: BLE001
        logger.warning("缝合润色调用模型失败：%s", exc)
        raise HTTPException(status_code=502, detail=f"模型调用失败：{exc}")

    content = resp.content
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in content
        )
    try:
        parsed = _parse_json_block(str(content))
    except (ValueError, json.JSONDecodeError):
        logger.warning("缝合润色返回无法解析：%s", str(content)[:200])
        raise HTTPException(status_code=502, detail="模型没有返回可解析的结果，再试一次")

    # 和 _to_sets 同一套清洗：摊平数组/对象、剥字段名前缀；只取请求的字段
    fields = {k: (_strip_label(k, _as_text(parsed.get(k))) if k in keys else "")
              for k in _FIELD_NAMES}
    if body.category != "角色":
        fields["appearance"] = ""
        fields["personality"] = ""
    if not any(fields[k] for k in keys):
        raise HTTPException(status_code=502, detail="模型返回的合并结果全是空的，再试一次")

    logger.info("缝合润色完成：%s / %s", body.category, body.title)
    return {"ok": True, "entry": {"category": body.category, "title": body.title, **fields}}


# ── 剧情进度：章节列表 / 当前章节 / 完成打勾 / langgraph 评估 ──
# 事件是已经经历的，剧情（一条=一章）是即将经历的。当前章节之后的
# 章节不进提示词也不进 lookup（engine._chapter_visible 两头过滤）。


class PlotStateBody(BaseModel):
    """手动调整剧情进度：current 选当前章节，done 整表覆盖（多选完成）。

    loyalty = 事件忠诚度 0~10（YYYY-MM-DD）：用户滑杆，值越高剧情越贴
    事件时间线。None = 本次不改（与 current/done 同语义）。
    node_source = 主节点来源（YYYY-MM-DD）：auto=自动判断（有事件卡名单
    就用卡）、cards=强制事件卡、timeline=强制剧情时间线。None = 不改。
    nodes_locked = 节点推进锁（YYYY-MM-DD）：True=锁住当前事件（节点冻结、
    不许推进），False=解锁。None = 不改。手动换章自动解锁。
    pace = 叙事节奏卡（YYYY-MM-DD）：normal/slow/mid/fast，None = 不改。
    存本书 plot 状态（随世界书走），注入侧据此加节奏纪律并挪催办阈值。
    """

    current: str | None = None
    done: list[str] | None = None
    loyalty: int | None = Field(default=None, ge=0, le=10)
    node_source: str | None = None
    nodes_locked: bool | None = None
    pace: str | None = None


@router.get("/api/worldbook/plot")
async def get_plot(_: None = Depends(require_auth)):
    return store.plot_state()


@router.put("/api/worldbook/plot")
async def put_plot(body: PlotStateBody, _: None = Depends(require_auth)):
    patch: dict = {}
    if body.current is not None:
        patch["current"] = body.current.strip()[:120]
    if body.done is not None:
        seen: list[str] = []
        for t in body.done:
            t = str(t or "").strip()[:120]
            if t and t not in seen:
                seen.append(t)
        patch["done"] = seen
    if body.loyalty is not None:
        patch["loyalty"] = max(0, min(10, int(body.loyalty)))
    source_changed = False
    if body.node_source is not None:
        src = str(body.node_source or "").strip()
        if src not in ("auto", "cards", "timeline"):
            raise HTTPException(status_code=400, detail="节点来源只能是 auto / cards / timeline")
        old_src = str(store.plot_state().get("node_source") or "auto")
        source_changed = src != old_src
        patch["node_source"] = src
    if body.nodes_locked is not None:
        patch["nodes_locked"] = bool(body.nodes_locked)
    if body.pace is not None:
        pace = str(body.pace or "").strip()
        if pace not in store.PACE_LEVELS:
            raise HTTPException(
                status_code=400,
                detail="叙事节奏只能是 normal / slow / mid / fast",
            )
        patch["pace"] = pace
    merged = store.set_plot_state(patch)
    # 切换节点来源 = 换了计数口径：旧 nodes_done 是另一组节点攒的，
    # 不归零会被 GM 照抄报满数、误判本章已演完 → 清空计数与口径标记。
    if source_changed:
        store.set_plot_state({
            "nodes_done": 0,
            "nodes_basis": "",
            "stall_rounds": 0,
            "fulfilled": "",
        })
        merged = store.plot_state()
    # 手动换章：节点计数是「某一章攒下来的」，章换了必须归零并改归属——
    # 否则新章报 3/15 会被旧章攒下的数顶回去（只增不减的前提是同一章）。
    if patch.get("current") is not None:
        st = store.plot_state()
        if str(st.get("nodes_chapter") or "") != str(patch["current"]):
            store.set_plot_state({
                "nodes_done": 0,
                "nodes_chapter": str(patch["current"]),
                # 口径标记一并清：旧章的 basis 留给新章会被误判「同口径」，
                # 新章首次报数不触发迁移判定（计数 0 无害，但标记要干净）
                "nodes_basis": "",
                "stall_rounds": 0,
                "fulfilled": "",
                # 手动换章 = 离开被锁的那一幕：锁随章走，自动解开
                "nodes_locked": False,
            })
            merged = store.plot_state()
    return merged


@router.get("/api/worldbook/plot/graph")
async def get_plot_graph(_: None = Depends(require_auth)):
    """剧情图谱：主线章节列表 + 当前章的事件节点（聊天页「图」视图的数据源）。

    章节给标题/概要/完成态；当前章额外给结构化主节点（YYYY-MM-DD 事件卡化：
    有【本章事件卡】名单时节点=事件卡场，带 card/卡标签与走向参考 tl_nodes；
    手工卡回退时间线节点），含 ✔ 已演标记，前端渲染成 Dify 风格节点画布。
    """
    from worldbook import engine

    entries = store.load_entries()
    chapters = plot.plot_chapters(entries)
    st = store.plot_state()
    current = str(st.get("current") or "")
    cur_entry = engine.current_chapter_entry(entries)
    plan = engine.parse_chapter_plan(cur_entry, entries) if cur_entry else {}
    nodes = plan.get("nodes") or []
    # 口径迁移期与注入侧同判（engine.story_state_block）：旧口径攒的计数
    # （如 10/11）钳到卡分母会显示「7/7 全✔」，和作战卡注入的 0/7 打架，
    # 玩家照图谱点「推进」就误切章。口径不符按 0 呈现，GM 报数后自然恢复。
    _basis = str(st.get("nodes_basis") or "") or "timeline"
    _stale = _basis != (plan.get("node_mode") or "timeline")
    done_nodes = 0 if _stale else max(0, min(int(st.get("nodes_done") or 0), len(nodes)))
    return {
        "current": current,
        "done": st.get("done") or [],
        "nodes_done": done_nodes,
        "stall_rounds": int(st.get("stall_rounds") or 0),
        "fulfilled": str(st.get("fulfilled") or ""),
        "nodes_locked": bool(st.get("nodes_locked")),
        "chapters": chapters,
        "chapter_title": plan.get("title") or current,
        "goal": plan.get("goal") or "",
        "node_mode": plan.get("node_mode") or "timeline",
        "nodes": [
            {
                "index": i + 1,
                "text": n.get("text") or "",
                "card": n.get("card") or "",
                "card_tag": engine.card_tag(n.get("card") or "") if n.get("card") else "",
                "trigger": n.get("trigger") or "",
                "block": n.get("block") or "",
                "outcome": n.get("outcome") or "",
                "done": i < done_nodes,
                "next": i == done_nodes,
            }
            for i, n in enumerate(nodes)
        ],
        # 次要参考：卡口径下的剧情时间线（走向对照，不计数）
        "timeline": [n.get("text") or "" for n in (plan.get("tl_nodes") or [])],
    }


class PlotNodesBody(BaseModel):
    """手动设置当前章已演完的节点数（画布点选节点即跳到这里）。"""

    nodes_done: int


@router.put("/api/worldbook/plot/nodes")
async def put_plot_nodes(body: PlotNodesBody, _: None = Depends(require_auth)):
    """手动改节点计数：点画布上的节点 = 声明「演到第 X 个」。

    与换章同规则：计数归属当前章，同时把停滞/应验状态归零——
    玩家手动定位进度等于开新窗口，旧章攒下的空转轮数不该继续催办。
    """
    from worldbook import engine

    st = store.plot_state()
    # 节点锁：锁住时连手动点画布定位也拒绝——锁的是「节点停在当前位置」，
    # 手动定位同样是改节点数，放过去就等于没有锁（前端也会禁用点选）。
    if st.get("nodes_locked"):
        raise HTTPException(status_code=400, detail="当前事件已锁定，无法定位节点。请先解除锁定。")
    entries_all = store.load_entries()
    cur_entry = engine.current_chapter_entry(entries_all)
    plan = engine.parse_chapter_plan(cur_entry, entries_all) if cur_entry else {}
    total = len(plan.get("nodes") or [])
    if not total:
        raise HTTPException(status_code=400, detail="当前章节没有事件节点")
    n = max(0, min(int(body.nodes_done or 0), total))
    merged = store.set_plot_state({
        "nodes_done": n,
        "nodes_chapter": str(st.get("current") or ""),
        # 手动定位 = 玩家按当前口径重新背书计数：迁移期点一下画布
        # 即完成口径确认，不必等 GM 报数（否则图谱显示 0 却落旧口径，
        # 下一轮注入又按 stale 归零，玩家白点）
        "nodes_basis": plan.get("node_mode") or "timeline",
        "stall_rounds": 0,
        "fulfilled": "",
        "progress": min(95, round(n / total * 100)),
    })
    # 面板轨同步：聊天页折叠条的进度显示走 panel.progress（不是 plot.progress），
    # 不同步的话手动定位完节点，条上还是旧数字，要到下轮 GM 才追平。
    try:
        from worldbook import panel as wb_panel

        wb_panel.sync_progress("web", str(st.get("current") or ""), f"{n}/{total}")
    except Exception as exc:  # noqa: BLE001 — 同步失败不拖累定位本身
        logger.warning("节点定位后面板同步失败：%s", exc)
    logger.info("手动设置节点进度：%s/%s", n, total)
    return merged


# 「评估进度」接口（POST /api/worldbook/plot/assess）已于 YYYY-MM-DD 下线：
# 事件节点化后推进判据唯一（本章节点演满 → 自动推进 / advance_chapter 工具 /
# 推进按钮），langgraph 语感评估是第二套真相，与其留着打架不如整体拆除。


@router.post("/api/worldbook/plot/advance")
async def advance_plot(_: None = Depends(require_auth)):
    """聊天模型 advance_chapter 工具 / 前端手动触发的「推进到下一章」。

    走 plot._apply_transition 确定性闸门：只能前进一格，不许跳章或后退。
    force=True：这是玩家手动按钮的显式意志（注入规则允许玩家主动离开
    本章），越过「节点演满」闸门；GM 的工具/兜底路径不带 force，照拦。
    """
    try:
        return plot.request_advance(force=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.warning("剧情推进失败：%s", exc)
        raise HTTPException(status_code=502, detail=f"推进失败：{exc}")


