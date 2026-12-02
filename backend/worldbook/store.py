"""世界书存储：单本全局书，backend/date_data/world_books/worldbook.json。

UI 是「左边四组名单、右边三层导入表单」，没有多书管理——所以存储
也就是一个条目数组，整存整取。写入走 tmp + replace 原子替换，
进程内按 mtime 缓存，聊天注入时零重复 IO。

条目五分类：角色 / 地区 / 世界观 / 事件 / 剧情（CATEGORIES，前后端共用口径）。
剧情和事件的分工：事件是玩家**已经经历**的事情，剧情是**即将经历**的章节
（一条 = 一章）；章节进度（当前章 / 完成打勾 / 距下一章进度）存在 _state.json
的 plot 键里，由 plot.py 的 langgraph 状态机评估推进。
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from web_api.core import vault
from web_api.core.paths import BACKEND_DIR

WORLDBOOK_DIR = os.path.join(BACKEND_DIR, "date_data", "world_books")
BOOK_PATH = os.path.join(WORLDBOOK_DIR, "worldbook.json")
STATE_PATH = os.path.join(WORLDBOOK_DIR, "_state.json")

CATEGORIES = ("角色", "地区", "世界观", "事件", "剧情")

# 单卡上限。全卷《示例小说》一张卡是 数百条，500 会在导入时静默砍掉
# 末尾若干条（恰好是末卷的实体条目），所以留一档余量到 800。
# YYYY-MM：《示例小说》全 多卷体量 ~4000 条（若干剧情 / 大量事件），
# 上限提到 5000。注入峰值不受影响（可见性按 unlocks/until 逐章判定）。
_MAX_ENTRIES = 5000
_ENTRY_TEXT_LIMIT = 20_000

_cache: tuple[float, list[dict]] | None = None
_state_cache: tuple[float, dict] | None = None


# ────────────── 总开关 + 书名 + 剧情进度 ──────────────

# 剧情进度状态（_state.json 的 plot 键）：langgraph 状态机的持久层。
# current = 当前章节标题；done = 已完成（打勾）章节标题列表；
# progress = 距下一章进度 0-100；assessed_at = 上次评估时间；
# nodes_done = 当前章已演完的事件时间线节点数（YYYY-MM-DD 新增，
#   让 GM 每轮知道「还差几个节点」——推进判据从语感变成数字锚点）；
# nodes_chapter = nodes_done 所属的章节名。计数「只增不减」的前提是
#   同一章内——章节一换旧计数必须作废，否则新章报 3/14 会被旧章攒下
#   的 15 顶回去，面板永远显示上一章的进度（15/15 异常就是这么来的）。
# stall_rounds = 当前章连续「没演完任何新节点」的轮数（YYYY-MM-DD 新增）。
#   GM 报的节点数没涨 → +1；涨了 → 归零。注入侧据此催办：连续 ≥2 轮空转
#   说明剧情正在跑偏，作战卡里会加一条硬指令「本轮必须演第 X 个节点」。
#   ≥3 轮升级为「事件已在进行」（陈述语气）；≥5 轮走幕后应验（YYYY-MM-DD 节点化）。
# fulfilled = 幕后应验的节点文本（YYYY-MM-DD 节点化新增）。停滞到顶时
#   后端直接代记「这个事件已在幕后发生」，下一轮注入【幕后应验】事实块，
#   GM 从后果写起——事件一定发生，只是由谁来写。GM 正常演出进度、
#   章节推进、换章或清档时清空。
# loyalty = 事件忠诚度 0~10（YYYY-MM-DD 新增，默认 0 = 现状不变）。
#   用户滑杆：值越高剧情越贴事件时间线——催办/应验阈值提前、注入指令
#   变硬、下一节点的事件卡全文直接注入。是**用户偏好**不是进度，
#   reset_plot（清记忆/换卡）不重置它。
# nodes_basis = nodes_done 计数的口径（YYYY-MM-DD 事件卡化新增）：
#   "cards" = 按【本章事件卡】场数计，"timeline" = 按剧情时间线节点计，
#   "" = 旧数据/未判。口径一变（时间线→卡、或换卡后模式不同），旧计数
#   就是别的口径攒出来的数，report_nodes_progress 会作废重数（同换章）。
#   reset_plot 清它——新书重新判口径。
# node_source = 用户手动选的主节点来源（YYYY-MM-DD 新增，世界书页开关）：
#   ""/"auto" = 自动（原行为：有【本章事件卡】名单就用 cards，否则 timeline）；
#   "cards" = 强制用事件卡；"timeline" = 强制用剧情【事件时间线】节点。
#   与 nodes_basis（记账口径）不同：这是**用户偏好**，切了以后旧计数作废
#   （口径变了），reset_plot 保留它（跟 loyalty 一样是偏好不是进度）。
# nodes_locked = 节点推进锁（YYYY-MM-DD 新增，聊天图谱顶部开关）：True = 冻结
#   当前事件的节点计数与推进（GM 报数不落盘、幕后应验停摆、自动/手动切章全挡），
#   聊天照常演，只是节点不再往前走。旧 pinned 键已废弃，_norm_plot 忽略即可。
# pace = 叙事节奏卡（YYYY-MM-DD 新增，世界书页四档按钮）：
#   "normal" 正常（默认，与旧行为逐字节一致）/ "slow" 慢节奏（只走小事，
#   推进极慢、不催办）/ "mid" 中节奏（一轮一场，明显在推进）/ "fast" 快节奏
#   （直接给结果，别铺陈、纯推进）。注入侧加【叙事节奏】纪律块，
#   并把催办/应验阈值一起挪（慢=拉长、快=收紧）。
#   与 loyalty 同为**用户偏好**：reset_plot 不动它，换书各自独立（存本书 _state.json）。
PACE_LEVELS = ("normal", "slow", "mid", "fast")

PLOT_KEYS = (
    "current", "done", "progress", "assessed_at",
    "nodes_done", "nodes_chapter", "stall_rounds", "fulfilled",
    "loyalty", "nodes_basis", "node_source", "nodes_locked", "pace",
)


def _norm_plot(raw: Any) -> dict:
    data = raw if isinstance(raw, dict) else {}
    done_raw = data.get("done")
    done: list[str] = []
    if isinstance(done_raw, list):
        for t in done_raw:
            t = str(t or "").strip()
            if t and t not in done:
                done.append(t)
    try:
        progress = max(0, min(100, int(data.get("progress") or 0)))
    except (TypeError, ValueError):
        progress = 0
    try:
        nodes_done = max(0, int(data.get("nodes_done") or 0))
    except (TypeError, ValueError):
        nodes_done = 0
    try:
        stall_rounds = max(0, int(data.get("stall_rounds") or 0))
    except (TypeError, ValueError):
        stall_rounds = 0
    try:
        loyalty = max(0, min(10, int(data.get("loyalty") or 0)))
    except (TypeError, ValueError):
        loyalty = 0
    return {
        "current": str(data.get("current") or "").strip(),
        "done": done,
        "progress": progress,
        "assessed_at": str(data.get("assessed_at") or "").strip(),
        "nodes_done": nodes_done,
        "nodes_chapter": str(data.get("nodes_chapter") or "").strip(),
        "stall_rounds": stall_rounds,
        # 幕后应验的节点文本；注入侧读到即消费（显示一轮后清空）。
        "fulfilled": str(data.get("fulfilled") or "").strip()[:200],
        # 事件忠诚度（用户偏好，0~10）：reset_plot 不动它。
        "loyalty": loyalty,
        # 节点计数口径（YYYY-MM-DD 事件卡化）："" = 旧数据/未判。
        "nodes_basis": (
            str(data.get("nodes_basis") or "").strip()
            if str(data.get("nodes_basis") or "").strip() in ("cards", "timeline")
            else ""
        ),
        # 主节点来源开关（YYYY-MM-DD）：auto=自动判断（默认），
        # cards=强制事件卡，timeline=强制剧情时间线。
        "node_source": (
            str(data.get("node_source") or "").strip()
            if str(data.get("node_source") or "").strip() in ("auto", "cards", "timeline")
            else "auto"
        ),
        # 节点推进锁（YYYY-MM-DD）：True=冻结当前章节点计数与推进；
        # bool 容错（旧数据缺键 / 手改 json 写 "false" 字符串都按 False 起）。
        "nodes_locked": data.get("nodes_locked") is True or (
            isinstance(data.get("nodes_locked"), str)
            and str(data.get("nodes_locked")).strip().lower() in ("true", "1", "yes")
        ),
        # 叙事节奏（YYYY-MM-DD，用户偏好）：normal/slow/mid/fast，未知值回落 normal。
        "pace": (
            str(data.get("pace") or "").strip()
            if str(data.get("pace") or "").strip() in PACE_LEVELS
            else "normal"
        ),
    }


def _load_state() -> dict:
    """_state.json：总开关 + 世界书名称 + 剧情进度（current/done/progress）。"""
    global _state_cache
    try:
        mtime = os.path.getmtime(STATE_PATH)
    except OSError:
        return {"enabled": False, "name": "", "plot": _norm_plot(None)}
    if _state_cache is None or _state_cache[0] != mtime:
        try:
            data = vault.load_json(STATE_PATH, default={})
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        _state_cache = (mtime, {
            "enabled": bool(data.get("enabled")),
            "name": str(data.get("name") or "").strip(),
            "plot": _norm_plot(data.get("plot")),
        })
    return _state_cache[1]


def is_enabled() -> bool:
    """世界书总开关。**默认关闭**——手动填条目不自动开启，
    导入角色卡 JSON 时才自动打开；防止只想填提示词的人被莫名注入。"""
    return bool(_load_state()["enabled"])


def _write_state(payload: dict) -> None:
    """原子写 _state.json 并同步内存缓存。

    payload 必须在调用前拼好——open("w") 会先截断文件，这时再去
    _load_state() 读名字就可能把空文件读回来（书名丢掉的真凶）。
    """
    global _state_cache
    _ensure_dir()
    vault.dump_json(STATE_PATH, payload, indent=None)
    _state_cache = (os.path.getmtime(STATE_PATH), dict(payload))


def set_enabled(value: bool) -> None:
    cur = _load_state()
    _write_state({"enabled": bool(value), "name": cur["name"], "plot": cur["plot"]})


def book_name() -> str:
    """世界书名称：导入时的文件名（可编辑），导出角色卡时用作下载文件名。"""
    return str(_load_state()["name"])


def set_book_name(name: str) -> str:
    cleaned = str(name or "").strip()[:80]
    cur = _load_state()
    _write_state({"enabled": is_enabled(), "name": cleaned, "plot": cur["plot"]})
    return cleaned


def plot_state() -> dict:
    """剧情进度状态（current/done/progress/assessed_at）。"""
    return dict(_load_state()["plot"])


def set_plot_state(patch: dict) -> dict:
    """合并写入剧情进度（只认 PLOT_KEYS 里的键），返回规范化后的全量状态。"""
    cur = _load_state()
    merged = _norm_plot({
        **cur["plot"],
        **{k: v for k, v in (patch or {}).items() if k in PLOT_KEYS},
    })
    _write_state({"enabled": cur["enabled"], "name": cur["name"], "plot": merged})
    return merged


def reset_plot() -> dict:
    """剧情进度整体归零（清空记忆 / 换卡 / 清空世界书 = 开新局）。

    current 留空 → 下次注入/评估自动回落到第一个未完成章节；
    消息记忆、面板轨、plot 状态机是三条独立数据，「清记忆」类操作
    必须三条同清，否则注入给模型的是两套互相矛盾的进度。
    """
    return set_plot_state({
        "current": "",
        "done": [],
        "progress": 0,
        "assessed_at": "",
        "nodes_done": 0,
        "nodes_chapter": "",
        "stall_rounds": 0,
        "fulfilled": "",
        "nodes_basis": "",
        # 开新局即解锁：锁是「锁住当前事件」，换了局不该把锁带过去
        "nodes_locked": False,
    })


def _ensure_dir() -> None:
    os.makedirs(WORLDBOOK_DIR, exist_ok=True)


def _clip(text: Any, limit: int = _ENTRY_TEXT_LIMIT) -> str:
    return str(text or "")[:limit]


def _norm_order(raw: Any) -> int:
    """排序序号：缺省 100；0 是合法值（cardkit 实体卡从 0 起编号），
    不能走 `or 100` ——那会把 0 吞成 100，实体顺序全乱。"""
    val = raw.get("order")
    if val is None:
        return 100
    try:
        return int(val)
    except (TypeError, ValueError):
        return 100


def norm_entry(raw: dict, uid: int) -> dict:
    """任意来路的条目收敛成标准形态（手编 / AI 提取 / 旧文件都走这里）。

    简介拆三份：appearance（外貌）/ personality（性格）/ brief（其他简介），
    注入时按 Markdown 列表格式化：**名字** + - **外貌**：……
    """
    category = str(raw.get("category") or "世界观")
    if category not in CATEGORIES:
        category = "世界观"
    keys_raw = raw.get("keys") or []
    if isinstance(keys_raw, str):
        keys_raw = re.split(r"[,，、;；\s]+", keys_raw)
    keys = []
    for k in keys_raw:
        k = str(k or "").strip()
        if k and k not in keys:
            keys.append(k)
    # 隶属章节（多继承）：任一选中章节解锁即注入（= 从最早选中的章节起一直有效）。
    # unlock 是旧版单选字段：迁移进 unlocks，保留第一个作镜像（旧导出卡/旧前端兼容）。
    unlocks = _norm_chapter_names(
        raw.get("unlocks") if raw.get("unlocks") is not None else raw.get("unlock")
    )
    return {
        "uid": int(uid),
        "category": category,
        "title": _clip(raw.get("title"), 120).strip() or f"未命名条目 {uid}",
        "appearance": _clip(raw.get("appearance"), 500).strip(),
        "personality": _clip(raw.get("personality"), 500).strip(),
        "brief": _clip(raw.get("brief"), 500).strip(),
        "content": _clip(raw.get("content")),
        "keys": keys[:8],
        "constant": bool(raw.get("constant")),
        "enabled": bool(raw.get("enabled", True)),
        # 排序序号：事件按注册先后自增（前端 nextEventOrder 取 max+1），
        # 列表/注入都按它排；0 合法（cardkit 实体），缺省才回落 100。
        "order": _norm_order(raw),
        # 剧情专用：支线章节隶属的主线章节标题，空串 = 自己是主线章节。
        # 剧情专用：linked = 本章相关条目名（角色/地区/世界观/事件/其它章节名），
        #   只有列进来的才跟着这一章解锁，空 = 该章不额外放行任何条目。
        # 不写进这里就会被 norm_entry 静默丢掉（保存/导入/导出都走它）。
        "parent": _clip(raw.get("parent"), 120).strip(),
        "unlock": unlocks[0] if unlocks else "",
        "unlocks": unlocks,
        # 失效章节：剧情推进到这一章起，该条目不再注入（空 = 一直有效）。
        # 用于「角色随剧情变状态」——同一角色按 名字(第X卷-第X章) 建多条，
        # 上一条 until 指向下一条的 unlock，任何时刻只有一条在场。
        "until": _clip(raw.get("until"), 120).strip(),
        "linked": _norm_linked(raw.get("linked")),
        # 条目隶属：玩家 = 跟人走，无视章节常驻注入；剧本 = 跟剧情章节走（按
        # unlock/linked 规则）。空串 = 旧数据，按剧本处理。目前事件表单在用。
        "owner": (_clip(raw.get("owner"), 10).strip() if _clip(raw.get("owner"), 10).strip() in ("玩家", "剧本") else ""),
    }


def _norm_chapter_names(raw: Any) -> list[str]:
    """隶属章节名单（多继承）：字符串按分隔符拆、列表直接收；去重去空限量。

    接收 unlocks（新）或 unlock（旧单选迁移）。顺序即勾选顺序，注入判定
    只看「任一选中章节已解锁」，与顺序无关；镜像字段 unlock 取第一个。
    """
    if isinstance(raw, str):
        raw = re.split(r"[,，、;；\n]+", raw)
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        name = _clip(item, 120).strip()
        if name and name not in out:
            out.append(name)
    # 全卷有 数十章，一个跨卷常驻条目的 unlocks 最多会挂到 63 章。
    # 旧的 40 上限会在导入时静默砍掉尾部章节（面板勾选状态丢失），放宽到 80。
    return out[:80]


def _norm_linked(raw: Any) -> list[str]:
    """「相关条目」名单：去重、去空、限量。

    剧情条目按名字挂接其它条目。名字上限与 title 一致（120 字），
    条数卡 80 是因为一章最多也就挂几十个角色/地点，再多就是误操作了。
    """
    if isinstance(raw, str):
        raw = re.split(r"[,，、;；\n]+", raw)
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        name = _clip(item, 120).strip()
        if name and name not in out:
            out.append(name)
    return out[:80]


def load_entries() -> list[dict]:
    """全部条目（带 mtime 缓存）。文件不存在 = 空书，不报错。"""
    global _cache
    try:
        mtime = os.path.getmtime(BOOK_PATH)
    except OSError:
        return []
    if _cache is None or _cache[0] != mtime:
        try:
            data = vault.load_json(BOOK_PATH, default=[])
        except ValueError:
            data = []
        raw_list = data.get("entries") if isinstance(data, dict) else data
        entries = [
            norm_entry(raw, i + 1)
            for i, raw in enumerate((raw_list or [])[:_MAX_ENTRIES])
            if isinstance(raw, dict)
        ]
        _cache = (mtime, entries)
    return _cache[1]


def save_entries(entries: list[dict]) -> list[dict]:
    """整表保存（重排 uid、逐条规范化），返回规范化后的条目。"""
    global _cache
    _ensure_dir()
    norm = [
        norm_entry(raw, i + 1)
        for i, raw in enumerate(entries[:_MAX_ENTRIES])
        if isinstance(raw, dict)
    ]
    vault.dump_json(BOOK_PATH, {"entries": norm})
    _cache = (os.path.getmtime(BOOK_PATH), norm)
    return norm


# ────────────── 「提取机器人」+「润色机器人」的提示词 ──────────────
# 每个类目一套规则，AI 润色/提取时按套喂给模型；用户可在世界书页
# 点「角色机器人」等入口查看与修改。存 date_data，运行时配置不入库。

PROMPTS_PATH = os.path.join(WORLDBOOK_DIR, "extract_prompts.json")

# 润色机器人：控制整次润色的共同要求（输出几条、什么算新信息、JSON 格式等），
# 和四套抽取规则分开编辑，但存在同一个文件里
POLISH_KEY = "润色"

DEFAULT_EXTRACT_PROMPTS: dict[str, str] = {
    "角色": (
        "出场或被提到的所有人物（含只出现名字的次要角色）。"
        "每个人都要给 appearance（外貌：年龄、身形、衣着、标志性特征）、"
        "personality（性格：脾气、说话方式、行为习惯）、"
        "brief（简介：身份 + 与主角/其他角色的关系 + 关键特征）、"
        "content（具体细节：分条罗列已知设定、经历、能力、伏笔）。"
        "对话里完全没写外貌或性格时，该项写「未提及」，不要编。"
    ),
    "地区": (
        "地点、场景、门派/城市/宅院所在地等。appearance 与 personality 留空；"
        "brief 写它是什么地方、谁的地盘、氛围；content 写地理细节、进入方式、重要场所。"
    ),
    "世界观": (
        "世界规则、势力组织、功法/修炼体系、身份等级、货币与物品体系等设定。"
        "appearance 与 personality 留空；brief 概括这条设定是什么；"
        "content 分条写清规则、限制、已知例子。"
    ),
    "事件": (
        "重要剧情事件、任务、约定、冲突、伏笔。appearance 与 personality 留空；"
        "brief 写事件概要（发生了什么、结果如何）；content 写时间地点、参与人物、经过与影响。"
        "注意：事件是玩家**已经经历**的事情，还没发生的剧情归「剧情」套。"
    ),
    "剧情": (
        "即将经历的剧情章节：一条 = 一章，按故事推进顺序组织。"
        "title 用章节名（如「第二章 示例事件」，带序号好排序）；"
        "appearance 与 personality 留空；brief 写本章剧情走向的概括（发生了什么、要去哪）；"
        "content 分条写本章的关键节点、出场人物、目标与悬念；"
        "related 用逗号分隔列出**本章会出场的人物、会去的地点、用到的设定和会发生的事件**，"
        "名字要与角色/地区/世界观/事件各套里的 title 完全一致（这一项决定哪些设定跟着本章解锁）。"
        "只整理对话或现有条目里能推断出的章节走向，推断不出来的不要编。"
    ),
}

# 润色机器人的共同要求：从 _build_polish_prompt 挪进来变成可编辑项。
# 「现有目录 / 选中的对话 / 四套规则」这三段是程序拼的脚手架，不在这里。
DEFAULT_POLISH_PROMPT: str = (
    "共同要求：\n"
    "1. 【已有条目】目录里已有的名字，**只有对话里出现了它原本没有的新信息**时才输出，"
    "把新信息合并进去润色；对话里没提到、或提到但没有新内容，一律不要输出。"
    "这条最容易做错：不要把目录里的条目照着抄一遍；\n"
    "2. 【新增条目】目录里没有的，按上面各套规则从对话里完整抽取；\n"
    "3. 只写对话或现有目录里出现过的信息，严禁编造；\n"
    "4. 外貌/性格各 ≤200 字；简介 60~200 字；具体细节分条，可以长一些；\n"
    "5. title 用对话里的正式称呼，不要加「角色」「地点」之类前缀；\n"
    "6. 只输出本次对话确实新增或确有变化的内容，宁可少几条，也不要为了凑数重复已有条目；\n"
    "7. **每个条目都必须有 content（具体细节）**，用字符串、多条之间换行分隔，"
    "不要输出成数组或对象；content 至少 2 条细节，不要只把 brief 抄一遍；\n"
    "8. 严格输出 JSON（五套并列）：\n"
    '{"角色":[{"title":"...","appearance":"...","personality":"...","brief":"...","content":"..."}],'
    '"地区":[...],"世界观":[...],"事件":[...],'
    '"剧情":[{"title":"...","brief":"...","content":"...","related":"本章会出场/涉及的条目名，'
    '用逗号分隔，必须与上面几套里的 title 完全一致"}]}\n'
    "9. 剧情的 related 只列**这一章确实会出场**的角色、会去的地点、会用到的设定和会发生的事件，"
    "不要为了凑数把全世界都塞进去；不确定就不列。"
)


def load_extract_prompts() -> dict[str, str]:
    """读四类提取提示词 + 润色提示词；缺项/文件坏了按默认值补齐。"""
    stored: dict[str, str] = {}
    try:
        data = vault.load_json(PROMPTS_PATH, default=None)
        if isinstance(data, dict):
            for key in (*CATEGORIES, POLISH_KEY):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    stored[key] = val.strip()
    except ValueError:
        pass
    result = {cat: stored.get(cat) or DEFAULT_EXTRACT_PROMPTS[cat] for cat in CATEGORIES}
    result[POLISH_KEY] = stored.get(POLISH_KEY) or DEFAULT_POLISH_PROMPT
    return result


def save_extract_prompt(category: str, text: str) -> dict[str, str]:
    """保存某一类的提示词（留空 = 回到默认值），返回保存后的全量。

    category 是四类目之一，或 POLISH_KEY（润色机器人的共同要求）。
    """
    if category not in CATEGORIES and category != POLISH_KEY:
        raise ValueError(f"未知类目：{category}")
    current = load_extract_prompts()
    default = DEFAULT_EXTRACT_PROMPTS.get(category) or DEFAULT_POLISH_PROMPT
    current[category] = text.strip() or default
    _ensure_dir()
    vault.dump_json(PROMPTS_PATH, current)
    return current
