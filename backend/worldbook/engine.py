"""世界书触发引擎：简介常驻提示词 + 查细节工具。

两件事：
1. context_block()：把全部启用条目的**名字+简介**（格式化）拼成一段
   「世界书资料」，垫到本次模型调用的最前面——没有触发词、不做关键词
   扫描，名字和简介始终在提示词里。只进当次调用、不落记忆。
2. query_entries(keyword) + build_lookup_tool()：提示词里只有简介，
   AI 需要具体细节时自己调 lookup_lore 工具按名字来查，这就是两级结构。

预算约束：本地模型 num_ctx 有限，注入总量封顶，超了按 order 优先级截断。
"""

from __future__ import annotations

import logging
import os
import re

from langchain_core.tools import tool

from worldbook import store

logger = logging.getLogger("canon-replay.worldbook.engine")

# 支持「隶属于某章才出现」的类目。与前端 canUnlock() 同口径。
UNLOCK_CATEGORIES = ("角色", "地区", "世界观")

# 注入总预算（字符）：超过就按 order 优先级丢弃尾部条目。
# 世界书最常见的翻车就是注入失控把对话历史挤出 num_ctx。
# YYYY-MM-DD 由 3000 提到 8000：原值下角色组（6500+ 字）一家吃满，
# 地区/世界观/剧情连一条都进不去。本地模型 num_ctx 紧的话调回 3000~5000。
_TOTAL_BUDGET = 8000

_HEADER = (
    "【世界书资料】以下是当前世界观的设定条目。"
    "对话涉及这些设定、而你不确定具体细节时，用 lookup_lore 工具按名字查询。"
    "本段是背景资料，不是对话内容，不要在回复里复述："
)

# ── 按章缓存（方案五）────────────────────────────────────────────
# 缓存键: (当前章标题, 世界书文件 mtime, 条目数)
# mtime 变了说明用户改了世界书，必须重算——否则改了条目却不生效。
_ctx_cache: tuple[tuple, str] | None = None


def _book_mtime() -> float:
    """世界书文件的修改时间（拿不到就返回 0，缓存每次都失效——安全）。"""
    try:
        return os.path.getmtime(store.BOOK_PATH)
    except OSError:
        return 0.0


def format_entry_brief(e: dict, compact: bool = False) -> str:
    """条目简介段格式化：**名字** + Markdown 字段列表（空字段跳过）。

    compact=True 是预算不够时的降级形态：只留名字与简介，舍掉外貌/性格。
    一个条目的「简介」是检索与决策的关键，外貌性格可以靠 lookup_lore 再查；
    整条消失则连名字都看不到，等于这张卡不存在。
    """
    lines = [f"**{e.get('title', '')}**"]
    if e.get("appearance") and not compact:
        lines.append(f"- **外貌**：{e['appearance']}")
    if e.get("personality") and not compact:
        lines.append(f"- **性格**：{e['personality']}")
    if e.get("brief"):
        lines.append(f"- **简介**：{e['brief']}")
    return "\n".join(lines)


# ────────────────────── 章节解析：从剧情条目的 content 里抽「本章作战卡」 ──────────────────────
#
# 角色卡的剧情条目 content 是七段式固定结构：
#   【地点】【本章主线】【事件时间线】【关键台词】【本章埋线】【章节目标】【看点】
#   【本章事件卡】（事件条目的名字清单）
#
# 但 context_block() 只注入 brief（一句 30 字概要）——【章节目标】与
# 【事件时间线】躺在 content 里，模型永远看不见。于是 GM 提示词里那句
# 「【章节目标】达成后…」在模型那边是**空指**（判据断链），「节点演完了吗」
# 也无从判断（只能靠语感）→ 章节不自动推进、过渡生硬。
#
# 这里把这两段（外加事件卡名单）解析出来，交给 story_state_block() 注入，
# 让模型每轮都拿到「本章演什么、演到什么程度算完、细节去哪查」。

# 段名 → 解析器取值的正则。段名必须与角色卡里的写法一致。
_SEG_PATTERNS = {
    "地点": r"【地点】\s*(.+?)(?=\n【|\n\n|\Z)",
    "主线": r"【本章主线】\s*(.+?)(?=\n【|\n\n|\Z)",
    "目标": r"【章节目标】\s*(.+?)(?=\n【|\n\n|\Z)",
    "看点": r"【看点】\s*(.+?)(?=\n【|\n\n|\Z)",
}
# 事件时间线：编号行（1. 2. 3. …），整段取出来再逐行拆
_TL_PATTERN = r"【事件时间线】\s*(.+?)(?=\n【|\n\n|\Z)"
# 本章事件卡：`- 事件名` 的清单
_CARDS_PATTERN = r"【本章事件卡】[^\n]*\n(.+?)(?=\n【|\n\n|\Z)"


def _seg(content: str, key: str) -> str:
    """按段名从 content 里抽一段纯文本（去掉首尾空白与多余换行）。"""
    m = re.search(_SEG_PATTERNS[key], content or "", re.S)
    if not m:
        return ""
    return re.sub(r"\s+", " ", m.group(1)).strip()


def _node_from_body(body: str) -> dict:
    """把一个节点行拆成结构化节点。

    作者写法（可选后缀）：
      1. 深夜示例道具渗进窗缝（触发：她入住示例地点｜可拦：警觉封窗→示例角色改强攻｜后果：卧底局开局｜锚点：示例道具、示例地点）
    四段都是可选的：纯文本行照样是合法节点（trigger/block/outcome 为空，
    anchors 由系统自动抽取）——旧卡不用重灌，新写法渐进增强。
    """
    node = {"text": body, "trigger": "", "block": "", "outcome": "", "declared": []}
    m = re.search(
        r"[（(]\s*((?:触发|可拦|后果|锚点)[：:][^（()）]*(?:[|｜]\s*(?:触发|可拦|后果|锚点)[：:][^（()）]*)*)\s*[）)]\s*$",
        body,
    )
    if not m:
        return node
    node["text"] = body[: m.start()].strip()
    for part in re.split(r"[|｜]", m.group(1)):
        key, _, val = part.partition("：")
        if not val and ":" in part:
            key, _, val = part.partition(":")
        key = key.strip()
        val = val.strip()
        if key == "触发":
            node["trigger"] = val
        elif key == "可拦":
            node["block"] = val
        elif key == "后果":
            node["outcome"] = val
        elif key == "锚点":
            node["declared"] = [
                x.strip() for x in re.split(r"[、，,;；]", val) if x.strip()
            ]
    return node


def parse_timeline_nodes(content: str) -> list[dict]:
    """【事件时间线】→ 结构化节点列表（见 _node_from_body）。"""
    m = re.search(_TL_PATTERN, content or "", re.S)
    if not m:
        return []
    nodes = []
    for raw in m.group(1).splitlines():
        line = raw.strip()
        if not line:
            continue
        hit = re.match(r"^\d+[.、)]\s*(.+)$", line)
        nodes.append(_node_from_body((hit.group(1) if hit else line).strip()))
    return [n for n in nodes if n["text"]]


def parse_timeline(content: str) -> list[str]:
    """抽【事件时间线】的节点列表（纯文本口径，多处消费方在用）。"""
    return [n["text"] for n in parse_timeline_nodes(content)]


# ─────────────────── 事件忠诚度：压力阶梯的总调节旋钮 ───────────────────
#
# 用户滑杆 0~10（默认 0 = 与旧行为逐字节一致）。值越高剧情越贴事件时间线：
#   旋钮一：催办/强制/应验的停滞阈值提前（跑偏苗头刚冒头就摁住）；
#   旋钮二：注入指令变硬（每轮点名下一节点 + 偏离拉回 + 限制闲笔）；
#   旋钮三：下一节点对应的事件卡全文直接注入（参考多了自然贴着演）。
# 全部复用现有「停滞计数 → 催办 → 幕后应验」链路，不新增状态机。


def loyalty_level() -> int:
    """当前事件忠诚度（0~10）。读失败按 0——增强项不该拖死注入。"""
    try:
        return max(0, min(10, int(store.plot_state().get("loyalty") or 0)))
    except Exception:  # noqa: BLE001
        return 0


def loyalty_thresholds(level: int) -> tuple[int, int, int]:
    """(催办轮数, 强制触发轮数, 幕后应验轮数)。

    0 档 = (2, 3, 5)，与 YYYY-MM-DD 节点化以来的行为完全一致；
    10 档 = (1, 1, 2)：第一轮空转就催、当轮就按「事件已在进行」写、
    连续两轮没进展后端直接代演。中间线性插值，强制档永远 ≥ 催办档。
    """
    lv = max(0, min(10, int(level)))
    warn = 2 if lv < 5 else 1
    force = max(warn, 3 - (lv * 2 // 10))
    fulfill = max(2, 5 - (lv * 3 // 10))
    return warn, force, fulfill


# ─────────────────── 叙事节奏卡：慢/中/快四档（YYYY-MM-DD） ───────────────────
#
# 与「事件忠诚度」正交：忠诚度管**贴不贴线**（跑偏就摁回来），节奏管
# **一步走多大**（是磨一场戏，还是直接给结果）。四档：
#   normal 正常——不加任何额外指令，与旧行为逐字节一致；
#   slow   慢——只在小事上走，事件推进极慢，允许闲笔、允许一轮不推进；
#   mid    中——一轮演完一场/一个节点，明显在推进；
#   fast   快——直接给结果，砍铺陈、砍过渡，纯推进。
# 阈值联动：slow 把催办/强制/应验整体往后挪（不催你演事件），fast 往前挪。
PACE_SHIFT = {
    "slow": (3, 3, 4),
    "mid": (0, 0, 0),
    "normal": (0, 0, 0),
    "fast": (-1, -1, -1),
}


def pace_level() -> str:
    """当前叙事节奏（normal/slow/mid/fast）。读失败按 normal。"""
    try:
        v = str(store.plot_state().get("pace") or "normal").strip()
        return v if v in PACE_SHIFT else "normal"
    except Exception:  # noqa: BLE001
        return "normal"


def pacing_thresholds() -> tuple[int, int, int]:
    """(催办, 强制, 应验) 轮数 = 忠诚度阈值 + 节奏位移。

    两个调用方（注入侧 story_state_block、落盘侧 plot.note_round 的
    幕后代演判定）必须走同一个函数——各算各的会出现「注入在催、后端
    已经代演过了」这种两套真相。
    """
    warn, force, fulfill = loyalty_thresholds(loyalty_level())
    dw, df, dfu = PACE_SHIFT.get(pace_level(), (0, 0, 0))
    warn = max(1, warn + dw)
    force = max(warn, force + df)
    return warn, force, max(2, fulfill + dfu)


def _pace_block() -> str:
    """注入侧的【叙事节奏】纪律块；normal 档返回空串（不改旧行为）。"""
    pace = pace_level()
    if pace == "slow":
        return (
            "【叙事节奏·慢】本轮**不要**急着把事件演完，也不要把节点往前推。\n"
            "- 镜头只放在很小的事情上：一句闲话、一顿饭、换件衣服、系鞋带、看雨、"
            "数钱、擦剑、被人多看一眼。\n"
            "- 一场戏允许只发生一件事，甚至一件都不发生——写氛围、写身体的小动作、"
            "写两个人谁也不肯先开口。\n"
            "- 【系统提示】里照旧报「本章进度：X/N」，但 X 多数轮次**不必增长**；"
            "只有真正演出一个完整节点后才 +1。\n"
            "- 禁止：跳时间、跳场景、用「几天后」一笔带过、替玩家总结发生了什么。\n"
        )
    if pace == "mid":
        return (
            "【叙事节奏·中】本轮要**明显在推进**剧情。\n"
            "- 一场戏 = 一个事件节点：开场落地 → 中段起冲突 → 结尾给结果，一轮走完。\n"
            "- 允许必要的过渡与铺垫，但过渡不超过全文三成；不要在一个画面上反复磨。\n"
            "- 【系统提示】里的「本章进度：X/N」本轮应当比上一轮 +1"
            "（演完就报，没演完照实报）。\n"
        )
    if pace == "fast":
        return (
            "【叙事节奏·快】本轮**直接给结果，不铺陈**。\n"
            "- 跳过过程描写：不写怎么走、怎么等、怎么准备，只写发生了什么、结果是什么、"
            "谁付出了什么代价。\n"
            "- 允许一轮跨过多个节点：交代完一个事件立刻接下一个事件的开头，"
            "用结果推动结果。\n"
            "- 台词只留信息量与态度，砍掉寒暄；心理只写一句最要紧的。\n"
            "- 【系统提示】里的「本章进度：X/N」按实际跨过的节点数如实报"
            "（可以一次 +2、+3）。\n"
            "- 禁止：慢镜头、环境长描写、复盘式独白、把已经发生的事再讲一遍。\n"
        )
    return ""


def _loyalty_card_fulltext(plan: dict, nodes_done: int | None, level: int) -> str:
    """高忠诚度时把「下一个待演节点」对应的事件卡全文抽出来。

    事件卡口径（node_mode="cards"）：节点自带卡名，直接取全文，零歧义。
    时间线口径：节点文本里撞事件卡名（全名或剥括号基名），撞不上就退而
    取本章第一张还没演过的卡。全文截 1200 字——注入预算有限，长卡
    截尾部（【结果·影响】在末尾，截掉的是最不影响开演的部分）。
    低档（<4）不注入全文，维持随身剧本口径。
    """
    if level < 4:
        return ""
    nodes = plan.get("nodes") or []
    done = 0 if nodes_done is None else max(0, min(int(nodes_done), len(nodes)))
    if done >= len(nodes):
        return ""
    nxt = nodes[done]
    nxt_text = str(nxt.get("text") or "")
    cards = plan.get("cards") or []
    if not cards:
        return ""
    try:
        by_title = {str(e.get("title") or ""): e for e in store.load_entries()}
    except Exception:  # noqa: BLE001
        return ""
    picked = None
    if nxt.get("card"):
        # 事件卡口径：节点就是卡，按卡名精确取
        picked = by_title.get(str(nxt["card"]))
    if picked is None:
        for name in cards:
            base = re.sub(r"[（(][^（）()]*[)）]\s*$", "", name).strip()
            if (name and name in nxt_text) or (base and base in nxt_text):
                picked = by_title.get(name)
                if picked:
                    break
    if picked is None:
        # 撞不上名字：取名单里第一张有正文的卡兜底（宁给多不给少）
        for name in cards:
            e = by_title.get(name)
            if e and str(e.get("content") or "").strip():
                picked = e
                break
    if not picked:
        return ""
    content = str(picked.get("content") or "").strip()
    if not content:
        return ""
    if len(content) > 1200:
        content = content[:1200] + "……（后文略，需要时用 lookup_lore 查全卡）"
    title = str(picked.get("title") or "")
    return (
        f"【下一节点·事件卡全文】「{title}」——本轮要演的节点就出自这张卡，"
        "场景、台词、心理、结果都照它来，不要自己另编一套：\n" + content
    )


# ─────────────────── 节点锚点：把「演没演到」变成可核验事实 ───────────────────
#
# 「事件是底色」的前提是后端能分辨节点真演了还是被嘴了。每个节点抽一组
# 锚点词（作者声明 > 节点里的引号短语 > 世界书实体名撞车），报进度那轮的
# 正文必须命中锚点，否则视为谎报——计数不涨、停滞照加，逼着真演。
# 抽不到锚点的节点不校验（宁松勿枉）；即使误拦，压力阶梯的幕后应验会
# 自愈——最多晚几轮，事件不会丢。

_POOL_CACHE: tuple[float, tuple[str, ...]] | None = None


def _name_pool() -> tuple[str, ...]:
    """世界书实体名池：条目 title（含剥括号后缀的基名）+ keys。

    与 _ctx_cache 同思路按 mtime 缓存——每轮报进度都全量重排 3000 个
    名字没必要。名字取 2~14 字；带括号的版本名同时收全名和基名
    （「示例角色(第二卷-第一章)」与「示例角色」都能撞）。
    """
    global _POOL_CACHE
    key = _book_mtime()
    if _POOL_CACHE is not None and _POOL_CACHE[0] == key:
        return _POOL_CACHE[1]
    names: set[str] = set()
    try:
        entries = store.load_entries()
    except Exception:  # noqa: BLE001 — 池子造不出来就退化为无锚点校验
        _POOL_CACHE = (key, ())
        return ()
    for e in entries:
        title = str(e.get("title") or "").strip()
        cands = {title}
        base = re.sub(r"[（(][^（）()]*[)）]\s*$", "", title).strip()
        if base:
            cands.add(base)
        for k in e.get("keys") or []:
            k = str(k or "").strip()
            if k:
                cands.add(k)
        for n in cands:
            if 2 <= len(n) <= 14:
                names.add(n)
    pool = tuple(sorted(names, key=len, reverse=True))
    _POOL_CACHE = (key, pool)
    return pool


def extract_node_anchors(node: dict, all_nodes: list[dict]) -> list[str]:
    """一个节点的锚点词：作者声明 ∪ 引号短语 ∪ 世界书名，去掉全章通用词。

    「示例角色」出现在本章 13 个节点里的 10 个——它验证不了任何事，剔除；
    但作者显式声明的锚点无条件保留（那是作者的判断，不是统计的）。

    事件卡节点（YYYY-MM-DD 卡化）：描述文本只有场景首句 60 字，锚点改从
    **卡全文**撞名——GM 真演了这场戏，卡里的角色/道具/地名必然出现在正文，
    核验比时间线句更硬。
    """
    text = node.get("text") or ""
    anchors: list[str] = []
    for a in node.get("declared") or []:
        if a and a not in anchors:
            anchors.append(a)
    # 卡口径的扫描文本/通用词统计文本：节点描述只有场景首句 60 字，
    # 锚点与「全章通用词」判定都得基于卡全文，否则主角名这类每场必现的
    # 词滤不掉——GM 只要提到主角就算「演到了」，核验形同虚设。
    scan_text = text
    stat_text = text
    if node.get("card"):
        try:
            ce = _entry_by_title(str(node["card"]))
            if ce:
                full = str(ce.get("content") or "")
                scan_text = f"{text}\n{full}"
                stat_text = scan_text
        except Exception:  # noqa: BLE001 — 拿不到卡全文就退回节点文本
            pass
    for q in re.findall(r"[「『“]([^」』”]{2,12})[」』”]", scan_text):
        q = q.strip()
        if q and q not in anchors:
            anchors.append(q)
    for name in _name_pool():
        if len(anchors) >= 6:
            break
        if name in scan_text and name not in anchors:
            anchors.append(name)
    if len(anchors) > 1:
        # 通用词判定：某锚点出现在 ≥60% 节点的卡全文里 = 验证不了任何事。
        # 其它节点的全文按书 mtime 缓存（一轮核验最多 7 节点 × 1252 条目，
        # 不缓存就是每节点线性扫全书）
        stat_texts = _node_stat_texts(all_nodes)
        total = max(1, len(stat_texts))
        generic = {
            a
            for a in anchors
            if a not in (node.get("declared") or [])
            and sum(1 for t in stat_texts if a in t) / total >= 0.6
        }
        anchors = [a for a in anchors if a not in generic]
    return anchors


_STAT_CACHE: tuple[float, str, tuple[str, ...]] | None = None


def _entry_by_title(title: str) -> dict | None:
    """按标题取条目（线性扫，load_entries 自带 mtime 缓存）。"""
    return next(
        (e for e in store.load_entries() if str(e.get("title") or "") == title),
        None,
    )


def _node_stat_texts(all_nodes: list[dict]) -> tuple[str, ...]:
    """每个节点的「通用词统计文本」：卡节点=描述+卡全文，否则=描述。
    按 (书 mtime, 节点指纹) 缓存——同一章反复核验不重复解析全书；
    指纹取首尾节点文本+数量，换章即使节点数相同也不会撞缓存。"""
    global _STAT_CACHE
    sig = f"{len(all_nodes)}|{all_nodes[0].get('text', '') if all_nodes else ''}|{all_nodes[-1].get('card', '') if all_nodes else ''}"
    key = (_book_mtime(), sig)
    if _STAT_CACHE is not None and _STAT_CACHE[0] == key[0] and _STAT_CACHE[1] == key[1]:
        return _STAT_CACHE[2]
    texts: list[str] = []
    for n in all_nodes:
        t = str(n.get("text") or "")
        if n.get("card"):
            try:
                ce = _entry_by_title(str(n["card"]))
                if ce:
                    t = f"{t}\n{ce.get('content') or ''}"
            except Exception:  # noqa: BLE001
                pass
        texts.append(t)
    out = tuple(texts)
    _STAT_CACHE = (key[0], key[1], out)
    return out


def verify_progress_claim(old_done: int, new_done: int, reply: str) -> bool:
    """GM 报「进度从 old_done 涨到 new_done」，正文是否真演到了？

    逐节点核验：被声称演完的每个节点，锚点命中其一即算演到；
    无锚点节点放行。任何一个被声称的节点没演到 → 整份声明作废。
    拿不到当前章计划（异常/无章）一律放行——校验是增强，不是闸门。
    """
    try:
        entry = current_chapter_entry()
        plan = parse_chapter_plan(entry, store.load_entries())
        nodes = plan.get("nodes") or []
        if not nodes:
            return True
        lo = max(0, int(old_done))
        hi = min(len(nodes), int(new_done))
        for i in range(lo, hi):
            anchors = extract_node_anchors(nodes[i], nodes)
            if anchors and not any(a in reply for a in anchors):
                logger.info(
                    "节点锚点核验未过：第 %s 个节点（锚点 %s）在正文里一个都没出现",
                    i + 1, "、".join(anchors[:3]),
                )
                return False
        return True
    except Exception as exc:  # noqa: BLE001 — 校验失败按放行处理，不拖累落盘
        logger.warning("节点锚点核验异常（放行）：%s", exc)
        return True


def parse_event_cards(content: str) -> list[str]:
    """抽【本章事件卡】的事件条目名清单（给 lookup_lore 用）。"""
    m = re.search(_CARDS_PATTERN, content or "", re.S)
    if not m:
        return []
    cards = []
    for raw in m.group(1).splitlines():
        line = raw.strip().lstrip("-*·•").strip()
        if line:
            cards.append(line)
    return cards


# ─────────────────── 主节点口径（YYYY-MM-DD 方案A → YYYY-MM-DD 事件卡化） ───────────────────
#
# 用户定调：剧情【事件时间线】只是「估计一个大概走向」，事件卡才是
# 剧情的**具象化**。所以推进判据的主节点从时间线句换成事件卡：
#   - 有【本章事件卡】名单且卡名能解析到事件条目 → 主节点=事件卡（node_mode="cards"）
#   - 手工卡没写名单 / 名字全对不上 → 回退时间线节点（node_mode="timeline"，旧行为）
# 计数/✔/谎报核验/幕后应验/忠诚度全文注入全部跟着 plan["nodes"] 走，
# 时间线降级为作战卡里的「大致走向」次要参考（不计数）。

def card_tag(name: str) -> str:
    """事件卡名的短标签：取最后一个「·」之后的部分。
    「上卷·示例地点·第1话 场面1」→「第1话 场面1」（保留话号，多话书里
    光「场面1」会跨话重名）；「示例地点·场面3」→「场面3」。
    画布与作战卡用它标识节点出自哪张卡（全名太长会刷屏）。"""
    n = str(name or "").strip()
    if not n:
        return ""
    return n.rsplit("·", 1)[-1].strip() or n


def _card_node_desc(entry: dict) -> str:
    """事件卡节点的描述文字：【场景】首句优先，退而取简介首句。
    场景是「此刻正在发生什么」，最贴近节点语义；截 60 字防刷屏。"""
    content = str(entry.get("content") or "")
    scene = _card_seg(content, "场景") if content else ""
    src = scene or str(entry.get("brief") or "").strip()
    if not src:
        return str(entry.get("title") or "").strip()
    # 首句：按中英文句读切第一段
    first = re.split(r"[。；;！!？?]", src, 1)[0].strip("，,、 ")
    out = first or src
    return out[:60] + "……" if len(out) > 60 else out


def _apply_card_nodes(plan: dict, entries: list[dict]) -> None:
    """就地把【本章事件卡】名单转成主节点（见上方口径注释）。
    一张都解析不到时保持时间线节点不动（手工卡兼容）。"""
    cards = plan.get("cards") or []
    if not cards:
        return
    by_title = {str(e.get("title") or ""): e for e in entries}
    nodes: list[dict] = []
    for name in cards:
        e = by_title.get(name)
        if not e or e.get("category") != "事件":
            continue
        nodes.append({
            "text": _card_node_desc(e),
            "card": name,
            "trigger": "", "block": "", "outcome": "", "declared": [],
        })
    if nodes:
        plan["tl_nodes"] = plan.get("nodes") or []
        plan["nodes"] = nodes
        plan["node_mode"] = "cards"
        # 卡生成的剧情里【章节目标】写死的是时间线拍数（「把本话 11 个节点
        # 按顺序演完」）——推进判据换成事件卡场数后这句必须跟着改，否则 GM
        # 照目标报 11/N，分母校验永远不过，进度永远不落盘。
        goal = plan.get("goal") or ""
        if goal:
            plan["goal"] = re.sub(r"\d+\s*个节点", f"{len(nodes)} 个节点", goal)


# 事件卡（事件类条目）的正文是另一套固定结构：
#   【时间·地点】【场景】【经过】【对话参考】【心理】【动作】【结果·影响】
#
# YYYY-MM-DD 实测：这七段**从未被注入过**——scan() 只给一句 brief（约 37 字），
# GM 手里只有「示例卷·示例事件：五天走出房门的复健……」这一行摘要，
# 要台词、场景、心理只能自己编。于是「过渡生硬」「GM 台词没味道」
# 「查资料要来回好几轮」全都落到这上面。
#
# 这里把【场景】与【对话参考】抽出来，作为**本章作战卡的随身剧本**，
# 直接跟在事件卡名单后面注入——省掉一次工具往返，GM 也有台词可念。
_CARD_SEG_PATTERNS = {
    "场景": r"【场景】\s*(.+?)(?=\n【|\n\n|\Z)",
    "对话参考": r"【对话参考】\s*(.+?)(?=\n【|\n\n|\Z)",
    "心理": r"【心理】\s*(.+?)(?=\n【|\n\n|\Z)",
    "结果": r"【结果·影响】\s*(.+?)(?=\n【|\n\n|\Z)",
}


def _card_seg(content: str, key: str) -> str:
    """抽事件卡正文里的一段（保留换行——对话参考是逐行台词列表）。"""
    m = re.search(_CARD_SEG_PATTERNS[key], content or "", re.S)
    if not m:
        return ""
    return m.group(1).strip()


def parse_card_script(entry: dict | None) -> dict:
    """把一个**事件**条目解析成「随身剧本」：场景 + 台词 + 心理 + 结果。

    只抽这四段，不抽【经过】——经过是「剧情摘要」，和事件时间线重复；
    【时间·地点】【动作】也已由作战卡与节点清单覆盖。四段合计约
    300~600 字，是「能直接开演」与「只有一句摘要」之间的差别。
    """
    if not entry:
        return {}
    content = str(entry.get("content") or "")
    if not content:
        return {}
    script = {
        "title": str(entry.get("title") or ""),
        "scene": _card_seg(content, "场景"),
        "dialog": _card_seg(content, "对话参考"),
        "mind": _card_seg(content, "心理"),
        "result": _card_seg(content, "结果"),
    }
    if not (script["scene"] or script["dialog"]):
        return {}
    return script


def render_card_script(script: dict, indent: str = "  ") -> str:
    """渲染一张事件卡的随身剧本。"""
    out = [f"{indent}【{script.get('title', '')}】"]
    if script.get("scene"):
        out.append(f"{indent}  场景：{script['scene']}")
    if script.get("dialog"):
        # 对话参考是多行台词，逐行缩进，GM 能直接照着念/改
        lines = [ln.strip() for ln in script["dialog"].splitlines() if ln.strip()]
        if lines:
            out.append(f"{indent}  台词参考：")
            out.extend(f"{indent}    {ln}" for ln in lines)
    if script.get("mind"):
        out.append(f"{indent}  心理：{script['mind']}")
    if script.get("result"):
        out.append(f"{indent}  结果·影响：{script['result']}")
    return "\n".join(out)


def parse_chapter_plan(entry: dict | None, entries: list[dict] | None = None) -> dict:
    """把一个剧情条目解析成「本章作战卡」。

    返回 {"title","goal","timeline","nodes","cards","place","mainline","highlights"}，
    任何一段抽不到就是空串/空列表（不抛异常——解析失败不该拖死聊天）。

    entries 传全量世界书条目时启用「事件卡=主节点」口径（见 _apply_card_nodes）：
    有【本章事件卡】名单就把 plan["nodes"] 换成事件卡节点、时间线挪进
    plan["tl_nodes"] 作次要参考；不传（老调用方）则维持纯时间线节点，行为不变。
    """
    if not entry:
        return {}
    content = str(entry.get("content") or "")
    plan = {
        "title": str(entry.get("title") or ""),
        "goal": _seg(content, "目标"),
        "timeline": parse_timeline(content),
        # 结构化节点（YYYY-MM-DD 节点化）：text/trigger/block/outcome/anchors。
        # timeline 保留纯文本口径——老消费方（进度上报句式等）不动。
        "nodes": parse_timeline_nodes(content),
        "cards": parse_event_cards(content),
        "scripts": [],  # 事件卡随身剧本（由 attach_scripts 填充）
        "place": _seg(content, "地点"),
        "mainline": _seg(content, "主线"),
        "highlights": _seg(content, "看点"),
        "brief": str(entry.get("brief") or ""),
        # 主节点口径：默认时间线；传入 entries 且卡名可解析时改判 "cards"
        "node_mode": "timeline",
        "tl_nodes": [],
    }
    # 主节点来源开关（YYYY-MM-DD 世界书页）：用户可强制选事件卡或剧情时间线。
    # 在 parse 内部统一读开关，9 个调用点无需各自传参、口径全自动一致。
    # auto（默认）= 原行为：有解析得到的【本章事件卡】名单就用 cards；
    # cards/timeline = 强制，即使是手工卡也照用户选的来。
    _source = "auto"
    try:
        _source = str(store.plot_state().get("node_source") or "auto").strip() or "auto"
    except Exception:  # noqa: BLE001 — 读不到状态就退回自动，不影响解析
        pass
    if entries is not None and _source != "timeline":
        # cards/auto 都走卡化；_apply_card_nodes 内部已处理「一张都解析不到
        # 就保持时间线节点」的容错——强制 cards 但无卡时自然回退 timeline，
        # 不硬标口径（否则分母是时间线数、口径标 cards，切章会错位）。
        _apply_card_nodes(plan, entries)
    return plan


def attach_scripts(plan: dict, entries: list[dict] | None = None) -> dict:
    """给作战卡里的事件卡名单补上「随身剧本」（场景/台词/心理/结果）。

    YYYY-MM-DD 方案五：原设计是「事件卡名单给 GM，细节靠 lookup_lore 现查」。
    实测发现 GM 为了演一场戏要来回查 2~3 次工具，每次都是一轮完整的
    推理延迟——这正是「节奏慢」的第二个来源（第一个是固定输出格式）。
    而事件卡正文里【场景】【对话参考】【心理】【结果·影响】四段合计
    只有 300~600 字（每章 4~6 张卡 ≈ 714 字均值），完全塞得进上下文。
    所以直接把剧本带上：GM 不用查工具，当场就能念台词、铺场景。

    查不到的事件卡（名字对不上）静默跳过——不猜、不报错。
    """
    if not plan:
        return plan
    items = entries if entries is not None else store.load_entries()
    by_title = {str(e.get("title") or ""): e for e in items}
    scripts = []
    for name in plan.get("cards") or []:
        entry = by_title.get(name)
        if not entry:
            continue
        script = parse_card_script(entry)
        if script:
            scripts.append(script)
    plan["scripts"] = scripts
    return plan


def current_chapter_entry(entries: list[dict] | None = None) -> dict | None:
    """当前章节对应的剧情条目（主线，不含支线）。

    支线挂在主线之下、不占进度节点，所以这里只认 parent 为空的。
    """
    items = entries if entries is not None else store.load_entries()
    st = store.plot_state()
    current = str(st.get("current") or "")
    if not current:
        return None
    plots = [
        e for e in items
        if e.get("category") == "剧情" and not str(e.get("parent") or "").strip()
    ]
    for e in plots:
        if str(e.get("title") or "") == current:
            return e
    return None


def chapter_plan_block(title: str | None = None) -> str:
    """给指定章节（默认当前章）生成「本章作战卡」文本。

    切章时 advance_chapter 工具的返回值会带上**新章**的作战卡——
    工具返回是模型上下文里权重最高的位置之一，比用户消息前缀里的静态
    说明更容易被遵守，模型当轮就能拿到新章要演什么。
    """
    entries = store.load_entries()
    if title:
        plots = [
            e for e in entries
            if e.get("category") == "剧情"
            and not str(e.get("parent") or "").strip()
            and str(e.get("title") or "") == title
        ]
        entry = plots[0] if plots else None
    else:
        entry = current_chapter_entry(entries)
    plan = parse_chapter_plan(entry, entries)
    if not plan:
        return ""
    attach_scripts(plan, entries)
    # nodes_done=0：新章作战卡也带 ✔/进度/下一个待演/即将到来——
    # 工具返回是模型上下文里权重最高的位置，切章当轮就该拿到完整任务清单。
    return render_plan(plan, nodes_done=0)


def _node_line(node: dict, idx: int, done: bool) -> list[str]:
    """一个节点渲染成 1~2 行：正文行（事件卡节点带〔卡标签〕）+ 剧本要素行。"""
    mark = " ✔" if done else ""
    tag = f"〔{card_tag(node['card'])}〕" if node.get("card") else ""
    out = [f"  {idx}. {tag}{node['text']}{mark}"]
    extras = []
    if node.get("trigger"):
        extras.append(f"触发：{node['trigger']}")
    if node.get("block"):
        extras.append(f"可拦：{node['block']}")
    if node.get("outcome"):
        extras.append(f"后果：{node['outcome']}")
    if extras:
        out.append("     （" + "｜".join(extras) + "）")
    return out


def _node_label(node: dict) -> str:
    """节点的行内称呼：有卡带〔卡标签〕，没卡就是文本本身。"""
    tag = f"〔{card_tag(node['card'])}〕" if node.get("card") else ""
    return f"{tag}{node['text']}"


def render_plan(plan: dict, nodes_done: int | None = None) -> str:
    """把解析结果渲染成给模型看的作战卡文本。

    nodes_done 给了就把「已演完 X 个、还差 N-X 个」写进去——
    推进判据从「模型语感」变成「可数事实」（方案二）。

    YYYY-MM-DD 事件卡化：node_mode="cards" 时主节点就是事件卡清单（每条
    带〔场面N〕标签），剧情时间线降级为「大致走向」次要参考、不计数；
    手工卡（node_mode="timeline"）维持原样，时间线即节点。
    """
    if not plan:
        return ""
    lines = [f"【本章作战卡】"]
    if plan.get("title"):
        lines.append(f"- 当前章节：{plan['title']}")
    if plan.get("goal"):
        lines.append(f"- 本章目标：{plan['goal']}")
    if plan.get("place"):
        lines.append(f"- 本章场景：{plan['place']}")
    nodes = plan.get("nodes") or []
    cards_mode = plan.get("node_mode") == "cards"
    if nodes:
        done = 0 if nodes_done is None else max(0, min(int(nodes_done), len(nodes)))
        if cards_mode:
            lines.append(
                f"- 本章事件节点（共 {len(nodes)} 场，按序演出；每场出自一张事件卡，"
                "细节以随身剧本/事件卡为准。玩家可以改变方式、拖延或走偏——"
                "但**这场戏的后果是世界的既定走向**，能改变它发生的方式，"
                "不能让它不发生）："
            )
        else:
            lines.append(
                f"- 本章事件时间线（共 {len(nodes)} 个节点，按序演出；"
                "玩家可以改变细节、拖延或走偏——但**节点的后果是世界的既定走向**，"
                "玩家能改变它发生的方式，不能让它不发生）："
            )
        for i, node in enumerate(nodes, 1):
            lines.extend(_node_line(node, i, i <= done))
        if nodes_done is not None:
            remain = len(nodes) - done
            unit = "场" if cards_mode else "个节点"
            lines.append(
                f"- 本章进度：已演完 {done}/{len(nodes)} {unit}，还差 {remain} 个"
                f"（你在【系统提示】里报「本章进度：{done}/{len(nodes)}」，系统会核验并记录）"
            )
            if done < len(nodes):
                # 「下一个待演节点」是防跑偏的抓手：光给整条时间线，小模型
                # 会挑着演、绕着演，日常闲笔越写越欢，节点却一个不推进。
                # 点名「本轮必须演第 N 个」，它才有明确的当前任务。
                nxt = nodes[done]
                hint = ""
                if nxt.get("trigger"):
                    hint = f"（触发条件：{nxt['trigger']}）"
                card_hint = (
                    f"（出自事件卡「{nxt['card']}」，台词场景心理全在随身剧本里）"
                    if cards_mode and nxt.get("card") else ""
                )
                lines.append(
                    f"- **下一个待演节点（本轮的当前任务）**：{_node_label(nxt)}{hint}{card_hint}"
                    "——本轮正文必须演出这个节点（至少推进它一大截），"
                    "不要停留在已演完的节点上反复兜圈。"
                )
            # 即将到来：后面 1~2 个节点提前透给 GM 做铺垫（风声/传闻/脚印），
            # 事件发生时才有「命中感」而不是空降。只透给 GM，严禁说破给玩家。
            upcoming = nodes[done + 1 : done + 3]
            if upcoming:
                lines.append("- 即将到来（只做氛围铺垫，别剧透给玩家）：")
                for j, node in enumerate(upcoming, done + 2):
                    lines.append(f"  · 第{j}{unit}：{_node_label(node)}")
        # 次要参考：事件卡口径下，剧情时间线只作「大概走向」对照，不计数。
        tl_nodes = plan.get("tl_nodes") or []
        if cards_mode and tl_nodes:
            lines.append("- 剧情走向参考（剧情时间线，只供把握节奏，**不计数、不作为推进判据**）：")
            for i, node in enumerate(tl_nodes, 1):
                lines.append(f"  {i}. {node['text']}")
    else:
        lines.append("- 本章事件节点：（未提供）")
    cards = plan.get("cards") or []
    scripts = plan.get("scripts") or []
    if cards and not cards_mode:
        # 时间线口径下事件卡名单仍是独立清单（卡没解析成节点，名字要给 lookup 用）
        lines.append("- 本章事件卡：")
        lines.append("  " + "、".join(cards))
    if scripts:
        # 随身剧本：场景/台词/心理/结果直接给 GM。
        # 没有它，GM 每演一场戏都要先调 lookup_lore 查一遍——
        # 一次工具调用就是一轮完整推理延迟，「节奏慢」由此而来。
        lines.append("")
        lines.append("【本章随身剧本】以下是本章几张关键事件卡的场景与台词，直接照着演或改写，不要再查工具：")
        for script in scripts:
            lines.append(render_card_script(script))
    elif cards:
        lines.append("- 需要台词/神态/场景细节时，用 lookup_lore 查上面这些事件卡名。")
    return "\n".join(lines)


def _chapter_visible(entries: list[dict]) -> list[dict]:
    """按当前剧情章节过滤条目（scan 与 lookup_lore 都过这一层）。

    三类规则共用一套「章节是否已解锁」的判定：
    - 剧情主线：排在**当前章节之后**的不注入（未播出的剧情属于剧透）；
    - 剧情支线：跟随它隶属的主线，主线可见它才可见；
    - 角色 / 地区 / 世界观：若填了 unlock（隶属章节），**推进到该章及以后才出现**，
      没填的始终出现（老数据不受影响）。
    - 剧情 **linked**（相关条目）：列在已解锁章节的相关名单里的条目，**不看
      unlock、无条件放行**。「这章会出场的人 / 会去的地方」由作者显式点名，
      不用再靠把 unlock 精确填到某一章来碰运气。
    - 事件：默认不做解锁限制；只有被已解锁章节点名为「相关」时才算那章的，
      否则它属于后面的剧情，一并挡住（防止事件把后文内容提前泄出来）。
    - **until（失效章节）**：推进到这一章及以后，该条不再注入。与 unlock 对称，
      用来做「角色随剧情变状态」——同一角色按 名字(第X卷-第X章) 建多条，
      上一条的 until 指向下一条的 unlock。linked 点名的条目仍然无条件放行。

    支线章节名也能填进 unlock——会映射到它所属的主线来判定。
    章节名对不上时两种方向：unlock/unlocks 一律判「未解锁」（宁可不出现，
    也不让后文状态提前泄出）；until 判「未到」（旧版本照常退场，免得挂死）。
    两个全局放行条件：没设过当前章节 / 当前章节名已失效。
    """
    current = store.plot_state().get("current")
    if not current:
        return entries
    plot_entries = [e for e in entries if e.get("category") == "剧情"]
    ordered = sorted(
        (e for e in plot_entries if not e.get("parent")),
        key=lambda e: (e.get("order", 100), e["uid"]),
    )
    titles = [str(e.get("title") or "") for e in ordered]
    if current not in titles:
        return entries
    allowed = set(titles[: titles.index(current) + 1])
    all_mains = set(titles)
    # 支线章节名 → 所属主线章节名
    branch_to_main = {
        str(e.get("title") or ""): str(e.get("parent") or "").strip()
        for e in plot_entries if str(e.get("parent") or "").strip()
    }

    def chapter_unlocked(name: str, strict: bool = False) -> bool:
        """章节是否已推进到。

        strict=False（until 用）：章节名失效时返回 True，让条目照常退场，
        避免改名后一堆旧版本永远挂着。
        strict=True（unlock/unlocks 用）：章节名失效时返回 False，宁可先不出现，
        也不能让「第五卷才该登场」的版本在第一章就漏出来。多卷长卡里
        unlocks 会横跨全书 数十章，只要有一处章节名对不上，fail-open 就会
        把结局状态提前塞进提示词。
        """
        if name in all_mains:
            return name in allowed
        main = branch_to_main.get(name)
        if main:  # 挂在支线上的，跟着支线所属主线解锁
            return main in all_mains and main in allowed
        return not strict

    # 已解锁章节显式点名的「相关条目」。只认已解锁的章节——
    # 后面章节的相关名单不能提前生效，否则等于剧透。
    linked: set[str] = set()
    for e in plot_entries:
        title = str(e.get("title") or "")
        if not title or not chapter_unlocked(title):
            continue
        for name in e.get("linked") or []:
            linked.add(str(name or "").strip())

    def retired(e: dict) -> bool:
        """until（失效章节）已到 → 这一条不再注入。

        和 unlock 对称：unlock 是「从这一章开始出现」，until 是「到这一章就不用了」。
        同一角色按 名字(第X卷-第X章) 拆成多条状态版本时，上一条的 until 指向
        下一条的 unlock，任何时刻只有一条在场，避免五个示例角色同时进提示词。
        """
        until = str(e.get("until") or "").strip()
        return bool(until) and chapter_unlocked(until)

    def entry_unlocks(e: dict) -> list[str]:
        """条目的隶属章节名单（多继承）。unlocks 列表优先，旧单选 unlock 兜底。"""
        vals = e.get("unlocks")
        if isinstance(vals, list):
            out = [str(v or "").strip() for v in vals]
            out = [v for v in out if v]
            if out:
                return out
        legacy = str(e.get("unlock") or "").strip()
        return [legacy] if legacy else []

    def keep(e: dict) -> bool:
        # 「隶属于 玩家」= 跟人走：不因章节推进退场，但仍要从它登场的章节才开始。
        # 否则第六章才出场的贴身宦官，会在第一章就把「示例剧情线索」
        # 全泄出来。没填隶属章节的（事件表单里的「玩家」事件）仍然无条件常驻。
        #
        # 但 until 必须照吃：多卷长卡里同一个我方角色会有「第二卷-序章」和
        # 「第二卷-第八章」两个版本，如果 owner 无视 until，两版会同时进提示词，
        # LLM 拿到互相矛盾的状态。owner 豁免的是「离场」，不是「版本接力」。
        if str(e.get("owner") or "").strip() == "玩家":
            sel = entry_unlocks(e)
            if sel and not any(chapter_unlocked(u, strict=True) for u in sel):
                return False
            return not retired(e)
        cat = e.get("category")
        title = str(e.get("title") or "").strip()
        # until 放在所有类目判断之前：作者显式写了「这一章起它就不在了」，
        # 比「被某章点名」更硬，也比类目默认规则更硬。否则同名多版本会同时
        # 在场，LLM 会拿到互相矛盾的状态（既重伤又痊愈、既孙女又相国）。
        # 剧情条目同样吃这一条：数十章的章节梗概若不失效，会一路累积把
        # 注入预算吃光（每章多 70 字 × 剩余章数）。
        if retired(e):
            return False
        if cat == "剧情":
            parent = str(e.get("parent") or "").strip()
            if parent:
                return chapter_unlocked(parent)
            return title in allowed
        if cat in UNLOCK_CATEGORIES:
            sel = entry_unlocks(e)
            # 多继承：任一选中章节已解锁即注入（= 从最早选中的章节起一直有效）
            if sel:
                # 有隶属章节的条目，linked 不能越过章节把它拉进来。
                # 否则「示例角色(第二卷-第八章)」会在第七章就被本章 linked 点名，
                # 和「示例角色(第一卷-终章)」同时在场——LLM 拿到两个互相矛盾的状态。
                return any(chapter_unlocked(u, strict=True) for u in sel)
            # 没填章节的（老数据 / 常驻设定）才吃 linked 放行
            if title and title in linked:
                return True
            return True
        if cat == "事件":
            # 显式填了隶属章节就按章节走（作者意图优先于 linked 点名）；
            # 没填则维持原规则：有 linked 集合时被点名才放行，防剧透
            sel = entry_unlocks(e)
            if sel:
                return any(chapter_unlocked(u, strict=True) for u in sel)
            return (title in linked) if linked else True
        return True

    return [e for e in entries if keep(e)]


def scan(entries: list[dict]) -> str:
    """全部启用条目按类目分组 → 组装注入文本。空库返回空串。

    输出形如（类目固定顺序，组内按 order/uid 排）：
    ---------------角色----------------
    **吕布**
    - **外貌**：帅

    条目先过 _chapter_visible：未解锁的剧情章节、以及还没到隶属章节的
    角色/地区/世界观都不注入。
    """
    usable = [e for e in _chapter_visible(entries) if e.get("enabled")]
    if not usable:
        return ""

    current = store.plot_state().get("current")
    # 章节名 → 全局顺序，用来判断「哪个版本更靠后」
    ch_order = {
        str(e.get("title") or ""): e.get("order", 100)
        for e in entries if e.get("category") == "剧情"
    }

    def freshness(e: dict) -> int:
        """条目的「最新程度」：它隶属的章节里最靠后的那一章。

        多卷长卡里，同一个角色可能同时挂着「第一卷-第六章」的老版本
        （我方常驻，没写 stop）和「第三卷-第二章」的新版本。老版本的
        unlocks 只到很前面，freshness 低；新版本一直延伸到当前卷，freshness 高。
        预算不够时按 freshness 从高到低留，先丢掉过期的老版本。
        """
        marks = [ch_order.get(str(u or "").strip(), 0)
                 for u in (e.get("unlocks") or [e.get("unlock")])]
        # 没填隶属章节的＝全书通用规则（世界观为主），永远最先保留
        return max(marks) if marks else 10 ** 6

    # 本章「点名」集合：当前章 linked 里写名的条目 + 本章事件卡名。
    # 这批是作者明确说「这一章要出场/要演」的东西，相关度最高——
    # 预算一紧时它们必须活到最后，其余的先走。
    hot: set[str] = set()
    if current:
        for e in entries:
            if str(e.get("title") or "") != current:
                continue
            for name in (e.get("linked") or []):
                hot.add(str(name or "").strip())
        cur_entry = next(
            (e for e in entries if str(e.get("title") or "") == current), None
        )
        if cur_entry is not None:
            hot.update(parse_event_cards(cur_entry.get("content") or ""))

    def relevance(e: dict) -> int:
        """0 = 本章点名（最相关），1 = 其他。"""
        return 0 if str(e.get("title") or "").strip() in hot else 1

    groups = {}
    for cat in store.CATEGORIES:
        group = sorted(
            (e for e in usable if e.get("category") == cat),
            key=lambda e: (e.get("order", 100), e["uid"]),
        )
        if cat in UNLOCK_CATEGORIES:
            group.sort(key=lambda e: (-freshness(e), e.get("order", 100), e["uid"]))
        if cat == "事件" and current:
            # 本章的事件卡排在同类最前：事件组按时间排，本章的永远在最后，
            # 预算一紧就先被丢——而「本章要演的那几场戏」恰恰是最该留的。
            group.sort(key=lambda e: (
                0 if current in (e.get("unlocks") or [e.get("unlock")]) else 1,
                e.get("order", 100), e["uid"],
            ))
        if hot:
            # 本章点名的条目排同类最前（稳定排序，不打乱上面的分层）。
            # YYYY-MM-DD 方案五：预算吃紧时先丢「本章用不上的」，
            # 而不是先丢「这一章要出场的人」。
            group.sort(key=relevance)
        if group:
            groups[cat] = group

    # 预算分配顺序 ≠ 输出顺序。按「剧情 → 事件 → 世界观 → 角色 → 地区」烧预算：
    # 剧情（本章梗概）与本章事件卡是 GM 最需要的一段，规则类世界观次之；
    # 角色/地区数量最多、最容易被降级压缩，放最后。按 display 顺序烧预算的话，
    # 本章剧情条目永远排在最后，一旦前面吃满就先被丢掉，等于把「这一章要演什么」删了。
    order = [c for c in ("剧情", "事件", "世界观", "角色", "地区") if c in groups]
    order += [c for c in groups if c not in order]

    rendered: dict[str, list[str]] = {}
    used = len(_HEADER)
    truncated = False
    for cat in order:
        # 段落自带前导 \n 保留原来的空行排版；最后 "\n".join(parts)
        # 还会在每两个 part 之间再插一个 \n，预算必须把这一个也算上，
        # 否则 used 比实际输出短几十字符（每个 part 差 1）。
        sep = f"\n---------------{cat}----------------"
        if used + 1 + len(sep) > _TOTAL_BUDGET and used > len(_HEADER):
            truncated = True
            continue
        block = [sep]
        used += 1 + len(sep)
        for e in groups[cat]:
            chunk = "\n" + format_entry_brief(e)
            if used + 1 + len(chunk) > _TOTAL_BUDGET and used > len(_HEADER):
                # 先降级再放弃：舍掉外貌/性格，只留名字与简介。
                # 老逻辑在这里直接 continue，条目整条消失——对一张 300+ 条目的
                # 全卷卡来说，等于随机让某些角色「不存在」，比少写两行更糟。
                chunk = "\n" + format_entry_brief(e, compact=True)
                if used + 1 + len(chunk) > _TOTAL_BUDGET:
                    # 连名字+简介都塞不下，才真的跳过这一条
                    truncated = True
                    continue
            block.append(chunk)
            used += 1 + len(chunk)
        rendered[cat] = block

    parts = [_HEADER]
    for cat in store.CATEGORIES:  # 输出仍按类目固定顺序
        parts.extend(rendered.get(cat, []))
    if truncated:
        parts.append("\n（其余条目因篇幅限制未注入）")
    return "\n".join(parts)


def context_block() -> str:
    """聊天管线入口。总开关没开 / 空库 / 出错都返回空串，绝不拖死聊天。

    YYYY-MM-DD（方案五）：加**按章缓存**。同一章内反复调用时直接复用
    上次拼好的字符串，省掉全量扫描 + 排序 + 拼接。
    缓存键 = (当前章, 世界书文件 mtime, 条目数)——任一变化就重算，
    不会拿到过期内容。
    """
    if not store.is_enabled():
        return ""
    entries = store.load_entries()
    if not entries:
        return ""
    global _ctx_cache
    current = str(store.plot_state().get("current") or "")
    key = (current, _book_mtime(), len(entries))
    if _ctx_cache and _ctx_cache[0] == key:
        return _ctx_cache[1]
    try:
        text = scan(entries)
    except Exception:
        return ""
    _ctx_cache = (key, text)
    return text


def story_state_block() -> str:
    """聊天用的「硬章节锚点 + 本章作战卡」。

    与 context_block（世界书 soft 过滤）不同，这段是给模型的**硬约束指令**，
    是「模型太依赖上下文、不肯推进/切章没用」的根治手段——让模型始终清楚
    「自己站在剧情哪一步」，并且有一个被状态机校验过的、低摩擦的推进通道。

    YYYY-MM-DD：接入本章作战卡。此前这里只给「当前章节 + 一句概要」，
    而【章节目标】与【事件时间线】躺在剧情条目的 content 里、从未注入——
    GM 提示词让 GM「用【章节目标】达成后…」，可它手里根本没有这个字段，
    判据断链 → 章节永远不自动推进。现在把目标、节点清单、事件卡名单
    一并给出，模型才有判据决定何时调 advance_chapter。
    """
    st = store.plot_state()
    current = st.get("current")
    if not current:
        return ""
    entries = store.load_entries()
    plot_entries = [
        e for e in entries
        if e.get("category") == "剧情" and not str(e.get("parent") or "").strip()
    ]
    ordered = sorted(plot_entries, key=lambda e: (e.get("order", 100), e["uid"]))
    cur = next((e for e in ordered if str(e.get("title") or "") == current), None)
    if cur is None:
        return ""
    done = st.get("done") or []
    done_list = "、".join(done) if done else "（暂无）"
    plan = parse_chapter_plan(cur, entries)
    attach_scripts(plan, entries)

    parts = [
        "【剧情进度·必须遵循】",
        f"- 当前章节：{current}",
    ]
    if plan.get("mainline"):
        parts.append(f"- 本章概要：{plan['mainline']}")
    elif plan.get("brief"):
        parts.append(f"- 本章概要：{plan['brief']}")
    parts.append(f"- 已完成章节：{done_list}")
    # 节点锁（YYYY-MM-DD）：锁住时抽掉「调 advance_chapter」这条指令——
    # 否则 GM 每轮都被催着推进，工具又会被闸门拒绝，来回空转。
    if st.get("nodes_locked"):
        parts.append(
            "规则：玩家已锁住当前事件（节点推进暂停）——继续在「当前章节」范围内"
            "自由演出，但**不得调用 advance_chapter**，也**不要在【系统提示】里报进度**"
            "（报了系统也不会记录）。留在当前章，等玩家解锁后恢复常规推进。"
        )
    else:
        parts.append(
            "规则：你只能推进「当前章节」范围内的情节，不得提前剧透后续章节内容。"
            "当你判断当前章节的核心情节节点已经完成、准备好进入下一章时，调用 "
            "advance_chapter 工具申请推进（由剧情状态机校验，只能前进一格，不可跳章）。"
            "未调用该工具前，请停留在当前章节继续演出。"
        )

    # 作战卡：目标 + 主节点清单（事件卡口径）+ 随身剧本。
    # 放在进度锚点之后——先告诉它「站在哪」，再告诉它「本章要演什么」。
    #
    # 口径迁移防误推（YYYY-MM-DD 事件卡化）：旧 nodes_done 是按时间线攒的
    # （如 10/11），钳到卡分母会变成「7/7 全演完」——GM 照抄就误切章。
    # 计数口径与当前主节点口径不符（含旧数据未标记）时，注入侧按 0 呈现，
    # 等本轮 GM 按卡口径重新报数后自然恢复（report_nodes_progress 同判）。
    _basis = str(st.get("nodes_basis") or "") or "timeline"
    _stale_basis = _basis != (plan.get("node_mode") or "timeline")
    nodes_done_eff = 0 if _stale_basis else st.get("nodes_done")
    card = render_plan(plan, nodes_done=nodes_done_eff)
    if card:
        parts.append("")
        parts.append(card)
        if st.get("nodes_locked"):
            parts.append(
                "【事件锁定·节点冻结】玩家锁住了当前事件：上面列出的节点进度已冻结，"
                "不要求你报进度、也不会记录进度。继续把当前这一幕演足（可以把节点里的"
                "场面、台词、后果都展开），但不要调用 advance_chapter——它会因锁定被拒绝。"
                "需要换章时由玩家在图谱顶部解锁后再推进。"
            )
        else:
            parts.append(
                "推进判据：上面列出的本章事件节点全部演出完毕后即调用 advance_chapter。"
                "节点没演满时调用会被系统拒绝——剧情时间线只是走向参考，走完它不算演完。"
                "若玩家明确表示要离开本章（换地方、换目标、结束当前行动），"
                "不要硬留玩家兜圈：收束当前场面，并提示玩家可用聊天页的「推进到下一章」按钮离开。"
                "每轮在【系统提示】里写一行「本章进度：X/N」（X=已演完的节点数，N=节点总数），"
                f"系统会记录下来供下一轮参考。当前共 {len(plan.get('nodes') or [])} "
                + ("场。" if plan.get("node_mode") == "cards" else "个节点。")
            )
    # ── 事件压力阶梯：停滞越久，注入指令从「任务」升级成「事实」──────
    # 0~1 轮：软任务（作战卡里的「下一个待演节点」），命令语气。
    # ≥2 轮：催办——点名节点 + 要求拉回。
    # ≥3 轮：强制触发——换成陈述语气。实测小模型敢违抗「你必须演」，
    #        但不敢无视「这事已经发生了」——注入框的定位是系统事实，
    #        说成既成事实它就只剩接后果可写。
    # ≥5 轮：幕后应验——note_round 直接代记 nodes_done+1，本轮注入
    #        「已应验」事实块，GM 从后果写起。事件一定发生，只是由谁写。
    # 事件忠诚度（YYYY-MM-DD）：上面三档阈值随滑杆提前（0 档 = 2/3/5
    # 原样）；≥4 档额外注入下一节点的事件卡全文；≥7 档每轮都带
    # 「贴着时间线演」的硬约束。全部是注入侧增强，不动推进闸门。
    try:
        lv = loyalty_level()
        # 阈值 = 忠诚度 + 叙事节奏位移（YYYY-MM-DD）：慢节奏往后挪则不催，
        # 快节奏往前挪则催得紧。与 plot.note_round 的幕后应验走同一函数。
        warn_at, force_at, _fulfill_at = pacing_thresholds()
        nodes_now = plan.get("nodes") or []
        # 锁住期间 stall 冻结按 0 呈现：否则锁定前攒的高停滞值会让注入
        # 一直发「事件已在进行 / 停滞警告」催办，和「锁住当前事件」打架。
        stall = 0 if st.get("nodes_locked") else int(st.get("stall_rounds") or 0)
        # 与上方作战卡同口径：迁移期按 0 呈现（nodes_done_eff），压力阶梯
        # 从第 1 场点名，GM 报数后下一轮即恢复真实进度。
        done_now = max(0, min(int(nodes_done_eff or 0), len(nodes_now)))
        nxt = nodes_now[done_now] if done_now < len(nodes_now) else None
        if nxt is not None and stall >= force_at:
            outcome = f"其后果（世界的既定走向）：{nxt['outcome']}。" if nxt.get("outcome") else ""
            parts.append(
                f"【事件已在进行】「{_node_label(nxt)}」不是待办，是世界正在发生的事——"
                f"它将在本轮**开场第一句**就已砸到主角头上，从它发生的那一刻写起，"
                f"演出主角与在场 NPC 的即时反应。{outcome}"
                "不要写事件之前的日常，不要绕开它。"
            )
        elif nxt is not None and stall >= warn_at:
            parts.append(
                f"⚠ 停滞警告（连续 {stall} 轮没有演完任何新节点）："
                f"剧情正在跑偏。本轮**必须**推进「第 {done_now + 1} 个节点」："
                f"{_node_label(nxt)}\n"
                "把它演出来（哪怕玩家绕开，也要让世界按剧情逻辑把它拉回这个节点："
                "NPC 主动上门、事件找上头、时间自然推进），不要继续停留在旧节点的日常。"
            )
        # 高忠诚度硬约束：不等停滞攒够，每轮都重申「贴着时间线演」。
        # 对话一多小模型靠模仿上下文里的闲笔越写越欢，光靠事后催办
        # 拉不回来——把约束放在每轮注入里，闲笔刚冒头就有对照。
        if lv >= 7 and nxt is not None:
            parts.append(
                f"【事件忠诚度 {lv}/10·硬约束】本轮正文必须贴着事件节点演："
                f"当前任务是第 {done_now + 1} 个节点「{_node_label(nxt)}」。"
                "玩家偏离时不要顺着偏——让 NPC 主动提起、让事件找上门、"
                "让时间自然推进，把场面拉回这个节点。与节点无关的日常闲笔"
                "最多一两句带过，不许整段铺开。"
            )
        # 参考事件量：高忠诚度把下一节点的事件卡全文直接带上，
        # GM 不用调 lookup_lore，台词场景心理结果都有现成的可贴。
        fulltext = _loyalty_card_fulltext(plan, nodes_done_eff, lv)
        if fulltext:
            parts.append("")
            parts.append(fulltext)
        fulfilled = str(st.get("fulfilled") or "").strip()
        if fulfilled and not st.get("nodes_locked"):
            parts.append(
                f"【幕后应验·既成事实】上一轮系统已在幕后演完：「{fulfilled}」\n"
                "它已经发生、写入记录。你的开场**不要重播这场事件**，"
                "直接从它的后果写起（旁人反应、局面变化、主角的应对账目）。"
            )
            # 一次性消费：事实块只示警一轮。GM 从后果写起即可；再摆烂
            # 攒满停滞会应验下一个节点，事件始终被推着走。
            try:
                store.set_plot_state({"fulfilled": ""})
            except Exception:  # noqa: BLE001 — 清除失败只是多显示一轮
                pass
    except Exception:  # noqa: BLE001 — 催办失败不该拖死注入
        pass
    # 叙事节奏纪律块（YYYY-MM-DD）：放最后——指令类内容压轴，模型对
    # 末尾的约束最敏感。normal 档返回空串，与旧注入逐字节一致。
    try:
        pace_block = _pace_block()
        if pace_block:
            parts.append("")
            parts.append(pace_block)
    except Exception:  # noqa: BLE001 — 节奏块异常不该毁掉整份注入
        pass
    return "\n".join(parts)


def query_entries(keyword: str) -> str:
    """按关键词查条目**具体细节**（lookup_lore 工具的后端）。

    匹配范围：名字 > 关键词 > 简介 > 细节正文（任一子串命中即算）。
    返回组装好的纯文本，可能多条；查不到返回空串。
    剧情章节同样先过 _chapter_visible——「不加载到提示词和世界书」
    两头都要堵住，不能提示词里没有、lookup 一查又把后面的章节吐出来。
    """
    entries = _chapter_visible(store.load_entries())
    kw = (keyword or "").strip().lower()
    if not entries or not kw:
        return ""
    found = []
    for e in entries:
        if not e.get("enabled"):
            continue
        hay = " ".join(
            [e.get("title", ""), e.get("brief", ""), *(e.get("keys") or [])]
        ).lower()
        if kw in hay or kw in (e.get("content") or "").lower():
            found.append(e)
    found.sort(key=lambda e: (e.get("order", 100), e["uid"]))
    out = []
    for e in found[:5]:  # 一次最多回 5 条，防某个泛词把上下文灌爆
        body = format_entry_brief(e)
        if e.get("content"):
            body += f"\n\n【具体细节】\n{e['content']}"
        out.append(body)
    return "\n\n".join(out)


def build_lookup_tool():
    """造「查世界书」工具。总开关没开或库里没有启用条目时返回 None。"""
    if not store.is_enabled():
        return None
    if not any(e.get("enabled") for e in store.load_entries()):
        return None

    @tool
    def lookup_lore(keyword: str) -> str:
        """查询世界书中的完整设定细节。输入人物、地点、事件、世界观规则的名称或关键词，
        返回对应条目的具体细节（外貌、性格、数值、规则等）。
        当对话涉及你不确定的设定时使用。"""
        result = query_entries(keyword)
        return result or f"世界书中没有找到与「{keyword}」相关的条目。"

    return lookup_lore
