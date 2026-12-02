"""角色面板：把 GM 输出里的结构化段落切出来，独立成一份可查、可存、可注入的状态。

背景：GM 每轮回复都带一段【状态面板】+【关系】+【局势】（旧卡是【好感度】），
外加末尾的【行动选项】。这些内容占了 GM 输出的一定比例（实测多份存档的回复），
而且**整段写进了 memory.store**，于是每轮都要重发给模型——GM 不得不把上一轮
的面板重抄一遍，大部分内容根本没变。这既占上下文预算，又拖慢输出。

所以把它拆成两条轨道：

    正文轨（memory.store）：只留剧情正文。省 30.3% 上下文（实测 13 轮 6607 字）。
    面板轨（本模块）：落盘 backend/date_data/world_books/_panel.json，
        永不截断、可存档、每轮注入回 GM。

面板轨的核心是**合并**：GM 只写变化的那几项（提示词本来就要求"有变化才写"），
后端负责合并成完整快照。这样 GM 偷懒不写时面板依然是上一轮的完整值，
面板永远完整，而 GM 的输出越来越短。

格式识别走**白名单 + 行级切片**，不用全文正则替换——正文里存在
【示例道具】【示例事件】这类**内容标签**，通用匹配会把剧情当面板切掉。

两套格式都要认：
    新格式（稀里糊涂等卡）：【状态面板】+【时间·地点】/【你】/【技能】
                            +【关系】+【局势】，用 ━━━ 分隔
    旧格式卡：            【状态面板】+【好感度】（多行进度条），用 ═══ 分隔
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any

from web_api.core import vault
from web_api.core.paths import BACKEND_DIR

logger = logging.getLogger("canon-replay.worldbook.panel")

# 面板状态与 _state.json 做邻居：那里已经是"世界书运行时状态"的地盘，
# date_data 整个目录不入库，内含个人数据正合适。
PANEL_PATH = os.path.join(BACKEND_DIR, "date_data", "world_books", "_panel.json")

# history 最多留多少条面板快照（面板变更史，前端可以回看）
_HISTORY_LIMIT = 50

# ── 标签白名单 ──────────────────────────────────────────────
#
# 只有下面这些标签才当作"段落边界"。其它【xxx】是正文内容
# （物品名、招式名、任务名），碰它们就是把剧情当面板切了。

# 面板的起始标签
_PANEL_START = "状态面板"

# 面板内部的子标签（新版）
_PANEL_SUBTAGS = ("时间·地点", "你", "技能", "关系", "局势")
# 面板内部的子标签（旧版）
_PANEL_SUBTAGS_OLD = ("好感度",)

# 所有「面板自己的标签」：分隔线后面跟这些，面板段就还没结束
_ALL_PANEL_TAGS = (_PANEL_START,) + _PANEL_SUBTAGS + _PANEL_SUBTAGS_OLD

# 正文段落标签：出现这些说明面板段已经结束
_BODY_TAGS = (
    "行动结算",
    "场景与NPC",
    "新场景与NPC互动",
    "系统提示",
    "系统公告",
    "上一章收束",
    "新章开场",
    "内心OS",
    "行动选项",
    "新的行动选项",
)

# 选项段的起始标签
_OPTION_TAGS = ("行动选项", "新的行动选项")

# 分隔线：━ ═ ─ ── 等，任意 3 个以上
_SEP_RE = re.compile(r"^[━═─—\-]{3,}$")

# 【标签】
_TAG_RE = re.compile(r"【([^】]{1,20})】")

# 「标签：值」里的标签部分（不含括号）
_KV_RE = re.compile(r"^([^：:（）()]{1,12})[：:]\s*(.*)$")


def _has_tag(line: str, names: tuple[str, ...]) -> bool:
    """这一行是否以指定标签开头（只认行首，段落中间出现的同名词不算）。"""
    s = line.strip()
    for name in names:
        if s.startswith(f"【{name}】"):
            return True
    return False


def _tag_at_head(line: str) -> str:
    """取行首的【标签】名；没有就返回空串。"""
    m = re.match(r"^\s*【([^】]{1,20})】", line)
    return m.group(1) if m else ""


def _split_top(text: str, sep: str = "|") -> list[str]:
    """按分隔符切，但不吃掉中文括号里的分隔符。

    GM 写的是「体力：40/100 (精神紧绷导致消耗) | 状态：冷静担当」，
    括号里偶尔也会出现 | —— 那种不能切。
    """
    out: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in text:
        if ch in "（(【":
            depth += 1
        elif ch in "）)】":
            depth = max(0, depth - 1)
        if ch == sep and depth == 0:
            out.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    out.append("".join(buf).strip())
    return [x for x in out if x]


def _norm_key(key: str) -> str:
    """字段名归一：去掉空白与修饰，让「当前时辰」和「时辰」能对上。"""
    k = re.sub(r"\s+", "", key or "")
    k = k.replace("：", "").replace(":", "")
    aliases = {
        "当前时辰": "时间",
        "时辰": "时间",
        "天气": "天气",
        "所在地区": "所在地区",
        "所在地": "所在地区",
        "身份暴露风险": "身份暴露风险",
        "冒险者等级": "冒险者等级",
        "等级": "冒险者等级",
    }
    return aliases.get(k, k)


def _parse_fields(lines: list[str]) -> dict[str, str]:
    """把面板里的「标签：值」行拆成字段字典。

    认三种写法：
        【你】示例角色（身份：示例身份）| 年龄：11岁 | 状态：喉咙干涩
        【时间·地点】时间：清晨 | 天气：阴冷
        当前章节：第一卷 第一章（进度：3.5/4）

    行首标签（【你】/【技能】…）是**归属标记**：后面第一个裸值归它名下
    （【你】示例角色 → 字段「你」= 示例角色）。
    """
    fields: dict[str, str] = {}
    for line in lines:
        s = line.strip()
        if not s or _SEP_RE.match(s):
            continue
        # 行首标签拆出来：【你】xxx → 头="你", 余="xxx"
        head = ""
        rest = s
        m = re.match(r"^【([^】]{1,20})】\s*(.*)$", s)
        if m:
            head = m.group(1)
            rest = m.group(2).strip()
            if head in ("状态面板", "关系", "好感度"):
                # 容器标签：内容另有归属（关系/好感度由 _collect_relation_lines 处理），
                # 这里整行跳过，免得「无相关角色在场」被当成地点。
                continue
        for item in _split_top(rest):
            if not item:
                continue
            km = _KV_RE.match(item)
            if km:
                key = _norm_key(km.group(1))
                val = km.group(2).strip()
                if key and val:
                    fields[key] = val
                continue
            # 「名字（标签：值）」：如 示例角色（身份：示例身份）
            bm = re.match(
                r"^([^（）()]{1,20})[（(]\s*([^（）()]{1,12})[：:]\s*([^）)]{1,60})[）)]$",
                item,
            )
            if bm:
                name, key, val = (
                    bm.group(1).strip(),
                    _norm_key(bm.group(2)),
                    bm.group(3).strip(),
                )
                if name:
                    fields.setdefault("名称", name)
                if key and val:
                    fields[key] = val
                continue
            # 裸值：有行首标签就归它名下，否则当作地点（面板首行通常是地点）
            if head:
                fields.setdefault(head, item)
            elif "地点" not in fields:
                fields["地点"] = item
            else:
                fields.setdefault("_未命名", item)
    return fields


def _split_relation_segments(body: list[str]) -> tuple[list[str], list[str]]:
    """把面板体切成 (关系段行, 其余行)。

    关系段的形态有两种：
        【关系】秦  琴 ▓▓▓░░ 83/100 （护短的大姐）   ← 新格式，同行
        【好感度】                                    ← 旧格式，下一行行开始
        秦  琴 ████████░░ 83/100 （"护短的大姐"）
        示例角色 ███████▎░ 100/100 ✨ [秘密恋人]（…）

    关系段必须单独摘出来：它下面的行没有「标签：值」结构，
    混进字段解析会变成一堆 _未命名 垃圾。
    """
    rel: list[str] = []
    other: list[str] = []
    in_rel = False
    for line in body:
        s = line.strip()
        if not s or _SEP_RE.match(s):
            continue
        tag = _tag_at_head(s)
        if tag in ("关系", "好感度"):
            in_rel = True
            rest = s[len(tag) + 2 :].strip()
            if rest:
                rel.append(rest)
            continue
        if in_rel:
            if tag:
                # 撞到别的段落标签 → 关系段结束，这一行归其余部分
                in_rel = False
                other.append(line)
                continue
            rel.append(s)
            continue
        other.append(line)
    return rel, other


def _parse_relations(lines: list[str]) -> list[dict[str, str]]:
    """解析关系/好感度行。

    ``秦  琴 ████████░░ 83/100 （"护短又爱凑热闹的大姐"）``
    → {name, bar, value, note}
    """
    rels: list[dict[str, str]] = []
    for line in lines:
        s = str(line or "").strip()
        if not s:
            continue
        # 「无相关角色在场」这类占位不是关系
        if len(s) <= 12 and re.match(r"^无", s):
            continue
        # 进度条 + 数值 + 备注
        # 进度条可能用 █ ▓ ▒ ░ 的任意组合，还夹着半格字符（▏▎▍…）——
        # 字符类要全，否则「█▏░░░░░░」会被截成三字符。
        bar = ""
        bm = re.search(r"[█▓▒░▏▎▍▌▋▊▉]{2,}", s)
        if bm:
            bar = bm.group(0)
            s = (s[: bm.start()] + " " + s[bm.end():]).strip()
        num = ""
        nm = re.search(r"(\d+)\s*/\s*(\d+)", s)
        if nm:
            num = nm.group(0)
            s = (s[: nm.start()] + " " + s[nm.end():]).strip()
        note = ""
        pm = re.search(r"[（(]([^）)]{1,120})[）)]", s)
        if pm:
            note = pm.group(1).strip()
            s = (s[: pm.start()] + " " + s[pm.end():]).strip()
        name = re.sub(r"\s+", " ", s).strip(" ：:·-—|")
        if not name:
            continue
        rels.append({"name": name, "bar": bar, "value": num, "note": note})
    return rels


def _collect_tagged_lines(body: list[str], tag: str) -> list[str]:
    """收集某个标签段的内容行（标签后面的同行内容 + 后续续行）。

    【局势】所在地区：xxx | 身份暴露风险：12%   →  一行
    【关系】xxx                              →  一行
    """
    out: list[str] = []
    in_seg = False
    for line in body:
        s = line.strip()
        if not s:
            continue
        head = _tag_at_head(s)
        if head == tag:
            in_seg = True
            rest = s[len(tag) + 2 :].strip()
            if rest:
                out.append(rest)
            continue
        if in_seg:
            if _SEP_RE.match(s) or head:
                in_seg = False
                continue
            out.append(s)
    return out


def _parse_situation(lines: list[str]) -> dict[str, str]:
    """解析【局势】行：所在地区：xxx | 身份暴露风险：12% (..)"""
    out: dict[str, str] = {}
    for line in lines:
        s = line.strip()
        if not s:
            continue
        for item in _split_top(s):
            km = _KV_RE.match(item)
            if km:
                key = _norm_key(km.group(1))
                if key:
                    out[key] = km.group(2).strip()
    return out


def _parse_chapter(fields: dict[str, str]) -> tuple[str, str]:
    """从「当前章节：第一卷 第一章（进度：3.5/4）」抠出章节名与进度。"""
    chapter = ""
    progress = ""
    for key in ("当前章节", "章节", "所在章节"):
        if key in fields:
            val = fields[key]
            pm = re.search(r"[（(]([^）)]*进度[^）)]*)[）)]", val)
            if pm:
                progress = pm.group(1).strip().lstrip("进度:：").strip()
                val = (val[: pm.start()] + val[pm.end():]).strip()
            chapter = val.strip()
            break
    if not chapter:
        for key, val in fields.items():
            if "章节" in key and val:
                chapter = val.strip()
                break
    if not progress:
        pm = re.search(r"进度[：:]\s*([\d.]+\s*/\s*\d+)", " ".join(fields.values()))
        if pm:
            progress = pm.group(1).replace(" ", "")
    return chapter, progress


def _parse_options(lines: list[str]) -> list[dict[str, str]]:
    """解析行动选项。

    新格式：1. **[原地静观其变]** 保持绝对安静...（策略：稳健派）
    旧格式：1. 【趁热打铁：主动索要更难的任务】：既然已经被怀疑了...
    无标题：1. 直接往前走
    """
    opts: list[dict[str, str]] = []
    for line in lines:
        s = line.strip()
        if not s:
            continue
        m = re.match(r"^(\d+)\s*[.、．)）]\s*(.*)$", s)
        if not m:
            continue
        idx = int(m.group(1))
        rest = m.group(2).strip()
        title = ""
        desc = rest
        # **[标题]** 描述
        bm = re.match(r"^\*\*\[([^\]]{1,60})\]\*\*\s*(.*)$", rest)
        if bm:
            title, desc = bm.group(1).strip(), bm.group(2).strip()
        else:
            # 【标题】：描述
            bm = re.match(r"^【([^】]{1,60})】\s*[：:]\s*(.*)$", rest)
            if bm:
                title, desc = bm.group(1).strip(), bm.group(2).strip()
            else:
                bm = re.match(r"^\*\*([^*]{1,60})\*\*\s*[：:]?\s*(.*)$", rest)
                if bm:
                    title, desc = bm.group(1).strip(), bm.group(2).strip()
        opts.append({"index": idx, "title": title, "desc": desc.strip()})
    return opts


def _find_panel_range(lines: list[str]) -> tuple[int, int]:
    """定位面板段：[起始行, 结束行)（闭区间前一个）。

    规则：
    1. 面板从【状态面板】那一行开始（连同它前面紧贴的分隔线）。
    2. 面板内部允许出现【关系】/【局势】/【好感度】这些子标签。
    3. 遇到分隔线后，若下一个非空行是面板子标签 → 仍在面板内；
       否则面板到此结束（分隔线本身归面板，一起删）。
    4. 遇到正文段落标签 → 立即结束。
    """
    start = -1
    for i, line in enumerate(lines):
        if _has_tag(line, (_PANEL_START,)):
            start = i
            # 前面紧贴的分隔线也算面板的一部分（它是面板的顶框）
            if start > 0 and _SEP_RE.match(lines[start - 1].strip()):
                start -= 1
            break
    if start < 0:
        return -1, -1

    end = start
    i = start
    while i < len(lines):
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        if _has_tag(s, _BODY_TAGS):
            break
        if _has_tag(s, _PANEL_SUBTAGS + _PANEL_SUBTAGS_OLD):
            end = i
            i += 1
            continue
        if _SEP_RE.match(s):
            # 分隔线：往后找下一个非空行
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            nxt = lines[j].strip() if j < len(lines) else ""
            if nxt and _tag_at_head(nxt) in _ALL_PANEL_TAGS:
                end = j  # 分隔线后还有面板内容，交给下一轮循环
                i = j + 1
                continue
            end = i  # 分隔线是面板的底框
            break
        end = i
        i += 1
    return start, end


def _find_option_range(lines: list[str]) -> tuple[int, int]:
    """定位选项段：[起始, 结束)（闭区间前一个）。找不到返回 (-1, -1)。

    选项段从【行动选项】/【新的行动选项】那行开始，一直到下一个正文段落标签
    或文末。中间的续行（选项描述换行）都算选项内容。
    """
    start = -1
    for i, line in enumerate(lines):
        if _has_tag(line, _OPTION_TAGS):
            start = i
            break
    if start < 0:
        return -1, -1
    end = start
    i = start + 1
    while i < len(lines):
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        head = _tag_at_head(s)
        if head and head not in _OPTION_TAGS:
            # 撞到别的段落标签 → 选项段结束（这一行不归选项）
            break
        end = i
        i += 1
    return start, end


def parse_reply(text: str) -> tuple[dict[str, Any], str]:
    """从 GM 回复里切出面板。返回 (面板数据, 剥掉面板与选项后的正文)。

    **剥不掉就原样返回**：宁可让面板混在正文里，也不能把剧情搞丢。
    """
    raw = str(text or "")
    if not raw.strip():
        return _empty_panel(), raw

    lines = raw.splitlines()
    p_start, p_end = _find_panel_range(lines)
    if p_start < 0:
        # 没有面板段：可能只有选项（有些轮次 GM 省略面板）
        o_start, o_end = _find_option_range(lines)
        if o_start < 0:
            return _empty_panel(), raw
        panel = _build_panel([], [], [], [])
        panel["options"] = _parse_options(lines[o_start + 1 : o_end + 1])
        panel["options_raw"] = "\n".join(lines[o_start : o_end + 1]).strip()
        keep = lines[:o_start] + lines[o_end + 1 :]
        return panel, _tidy("\n".join(keep))

    panel_lines = lines[p_start : p_end + 1]
    # 面板内部：去掉分隔线，剩下的按标签归类
    body = [ln for ln in panel_lines if not _SEP_RE.match(ln.strip())]
    rel_lines, field_lines = _split_relation_segments(body)
    fields = _parse_fields(field_lines)
    relations = _parse_relations(rel_lines)
    situation = _parse_situation(_collect_tagged_lines(field_lines, "局势"))
    chapter, progress = _parse_chapter(fields)

    # 选项段
    o_start, o_end = _find_option_range(lines)
    options: list[dict[str, str]] = []
    options_raw = ""
    if o_start >= 0:
        options = _parse_options(lines[o_start + 1 : o_end + 1])
        options_raw = "\n".join(lines[o_start : o_end + 1]).strip()

    panel = _build_panel(fields, relations, situation, options)
    panel["chapter"] = chapter
    panel["progress"] = progress
    panel["options_raw"] = options_raw
    panel["raw"] = [ln for ln in panel_lines if ln.strip()]

    # 组装正文：去掉面板段与选项段
    keep: list[str] = []
    skip: set[int] = set()
    if p_start >= 0:
        skip.update(range(p_start, p_end + 1))
    if o_start >= 0:
        skip.update(range(o_start, o_end + 1))
    for i, ln in enumerate(lines):
        if i not in skip:
            keep.append(ln)
    return panel, _tidy("\n".join(keep))


def _empty_panel() -> dict[str, Any]:
    return {
        "fields": {},
        "relations": [],
        "situation": {},
        "chapter": "",
        "progress": "",
        "options": [],
        "options_raw": "",
        "raw": [],
    }


def _build_panel(
    fields: dict[str, str],
    relations: list[dict[str, str]],
    situation: dict[str, str],
    options: list[dict[str, str]],
) -> dict[str, Any]:
    return {
        "fields": fields,
        "relations": relations,
        "situation": situation,
        "chapter": "",
        "progress": "",
        "options": options,
        "options_raw": "",
        "raw": [],
    }


def _tidy(text: str) -> str:
    """收尾：去掉面板残留的空行与连续空行。"""
    out: list[str] = []
    for line in text.splitlines():
        if _SEP_RE.match(line.strip()):
            continue
        out.append(line.rstrip())
    # 连续空行压成一个
    res: list[str] = []
    for line in out:
        if not line.strip() and res and not res[-1].strip():
            continue
        res.append(line)
    return "\n".join(res).strip()


# ── 流式过滤器：边生成边剥面板 ───────────────────────────────


class StreamFilter:
    """SSE 流式版的 parse_reply：token 一边进来一边把面板/选项剔掉。

    **为什么必须有它**：parse_reply 拿到的是完整回复，可以一次性定位面板段；
    但 SSE 是边生成边发的——面板的 token 早吐到前端气泡里了，等 done 再剥，
    用户会看到「面板闪现又被替换」的抖动。所以剥离必须发生在 token 出门之前。

    规则与 parse_reply **完全同一套**（同一批白名单、同样的分隔线前瞻逻辑），
    只是改写成「逐行 + 一行前瞻」的增量判断；空行收敛、分隔线剔除也和
    _tidy 一致——流式吐给前端的正文和最终落库的正文是同一份。

    空行语义（对齐 parse_reply + _tidy 的合成结果）：
    · 面板/选项段**内部**的空行 → 吞（它们在切片范围内）
    · 段落**边界外**的空行 → 留（它们是正文段落间的空行）
    · 连续空行压成一个；开头结尾的空行丢掉（对应 _tidy 的 strip）
    判断要等到下一行才知道归属，所以空行先攒着（pending），随下一行裁决。
    """

    # 状态机三态：正文 / 面板段内 / 选项段内
    _ST_BODY, _ST_PANEL, _ST_OPTS = 0, 1, 2

    def __init__(self) -> None:
        self._state = self._ST_BODY
        self._partial = ""            # 还没收到换行的半行
        self._pending_blank = False   # 攒着的空行（连续空行压成一个）
        self._released_any = False    # 是否吐过正文（决定空行放不放）
        self._open = False            # 上一行还没补换行（懒换行：换行跟着下一行走）
        # 面板段内遇到分隔线：要等下一个非空行才能判断它是「面板底框」
        # 还是「面板中段的框线」。等待 flag 与其间空行的归属一起裁决。
        self._peeking = False
        # 段前空行的记账：面板/选项**前面**的空行按 parse_reply 的切片
        # 规则属于正文（是段落间空行），但它的归属要等段落结束才能落地——
        # 段落后还有正文就放行，段落直接收尾就随 strip() 丢掉。
        self._carry_blank = False
        # parse_reply 只认**第一段**面板 / 第一段选项；第二段起按正文放行
        self._panel_seen = False
        self._options_seen = False

    # -- 对外接口 ------------------------------------------------

    def feed(self, text: str) -> str:
        """喂一段增量，返回**这一段里可以发给前端的正文**（可能为空）。"""
        buf = self._partial + str(text or "")
        parts = buf.split("\n")
        self._partial = parts.pop()  # 最后一段是没写完的行，留给下次
        out: list[str] = []
        for line in parts:
            out.append(self._line(line))
        return "".join(out)

    def flush(self) -> str:
        """回复结束：结算残留的半行。

        结尾不补换行（_tidy 的 strip() 会把拖尾空白去掉，这里天然对齐）；
        攒着的空行与段前记账一并作废。
        """
        out = ""
        if self._partial:
            out += self._line(self._partial)
            self._partial = ""
        self._pending_blank = False
        self._carry_blank = False
        self._open = False
        return out

    # -- 逐行状态机 ----------------------------------------------

    def _emit_text(self, text: str) -> str:
        """放行一行正文（不带换行）：欠的换行与空行补在它前面。

        换行是「行与行之间」的连接符，跟着**下一行**发——这样流末尾
        天然没有拖尾换行，和 _tidy 的 strip() 结果逐字节一致。
        """
        out = ""
        if self._open:
            out += "\n"
            self._open = False
        if self._pending_blank:
            self._pending_blank = False
            if self._released_any:
                out += "\n"
        self._released_any = True
        self._open = True  # 这行还没带换行：欠着，等下一行来补
        return out + text

    def _exit_region(self, content: str, tag: str, sep: bool) -> str:
        """从面板/选项段回到正文态：把段前记账的空行还回 pending。"""
        self._state = self._ST_BODY
        if self._carry_blank:
            self._carry_blank = False
            self._pending_blank = True
        return self._body_line(content, tag, sep)

    def _line(self, content: str) -> str:
        s = content.strip()
        tag = _tag_at_head(s)
        sep = bool(_SEP_RE.match(s))

        # 面板段内的分隔线前瞻：这一非空行来了才能裁决上一条分隔线
        if self._peeking and s:
            self._peeking = False
            if tag in _ALL_PANEL_TAGS:
                # 面板还在继续：分隔线、空行、这一行全在切片范围内 → 吞
                self._pending_blank = False
                return ""
            # 面板到分隔线为止：攒着的空行和这一行都归正文
            return self._exit_region(content, tag, sep)

        if self._state == self._ST_PANEL:
            if self._peeking:
                # 空行跟着分隔线一起等裁决：面板继续 → 在段内吞；
                # 面板结束 → 是段外正文
                if not s:
                    self._pending_blank = True
                return ""
            if sep:
                self._peeking = True
                return ""  # 分隔线本身不进正文；空行归属等下一行
            if tag and tag in _BODY_TAGS:
                # 撞到正文段落标签：面板到此为止，这一行是正文
                return self._exit_region(content, tag, sep)
            if not s:
                self._pending_blank = True  # 空行攒着：段内吞 / 段外留
                return ""
            # 面板内容（字段行/子标签行）：吞，连同之前攒的空行
            self._pending_blank = False
            return ""

        if self._state == self._ST_OPTS:
            if tag and tag not in _OPTION_TAGS:
                # 撞到别的段落标签：选项段结束，这一行是正文
                return self._exit_region(content, tag, sep)
            if not s:
                self._pending_blank = True  # 空行攒着：段内吞 / 段外留
                return ""
            self._pending_blank = False  # 选项内容（条目/分隔线）→ 空行在段内
            return ""

        # 正文态
        return self._body_line(content, tag, sep)

    def _body_line(self, content: str, tag: str, sep: bool) -> str:
        """正文态的一行：决定放行还是吞掉。"""
        if sep:
            # 分隔线一律不进正文（_tidy 也会把它剥掉）；攒着的空行继续攒
            return ""
        if not content.strip():
            self._pending_blank = True
            return ""
        if tag == _PANEL_START and not self._panel_seen:
            # 面板从此行开始。段前空行**先记账不发放**：面板后还有正文，
            # 它就是两段之间的段落空行（段尾补发）；面板直接收尾，
            # 它是拖尾空白（随 strip 丢掉，视觉上不可见）。
            self._panel_seen = True
            self._state = self._ST_PANEL
            self._peeking = False
            self._carry_blank = self._pending_blank
            self._pending_blank = False
            return ""
        if tag in _OPTION_TAGS and not self._options_seen:
            self._options_seen = True
            self._state = self._ST_OPTS
            self._carry_blank = self._pending_blank
            self._pending_blank = False
            return ""
        return self._emit_text(content.rstrip())


# ── 落盘：面板轨 ────────────────────────────────────────────


def _load() -> dict[str, Any]:
    """读面板文件。文件坏了/不存在都回落到空结构。

    **坏文件必须被替换掉**，不能一直烂着——否则每次读写都在跟
    一个解析不了的 JSON 打交道，写出去的新数据也读不回来。
    """
    try:
        data = vault.load_json(PANEL_PATH, default=None)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    return {}


def _write(data: dict[str, Any]) -> None:
    vault.dump_json(PANEL_PATH, data)


def merge_into(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """把新面板合并进旧面板，得到完整快照。

    合并规则（对着「GM 只写变化项」的输出习惯定）：
    - fields / situation：逐键覆盖，GM 没写的键保留旧值。
    - relations：整段替换。GM 写了关系段就是完整列表
      （「无相关角色在场」这种表达必须是整体语义）；没写就整段保留旧的。
    - options：整段替换，但**新轮没写时保留旧值**——options_raw 还兼着
      下一轮注入的「格式锚点」职责（few-shot 断供 = 连环漏写的起点），
      清空它比显示旧选项危害大得多。
    - chapter / progress：有就覆盖。
    """
    merged: dict[str, Any] = {
        "fields": {**(old.get("fields") or {}), **(new.get("fields") or {})},
        "relations": new.get("relations") or old.get("relations") or [],
        "situation": {**(old.get("situation") or {}), **(new.get("situation") or {})},
        "chapter": new.get("chapter") or old.get("chapter") or "",
        "progress": new.get("progress") or old.get("progress") or "",
        "options": new.get("options") or old.get("options") or [],
        "options_raw": new.get("options_raw") or old.get("options_raw") or "",
        "raw": new.get("raw") or old.get("raw") or [],
    }
    return merged


def commit(session_id: str, panel: dict[str, Any]) -> dict[str, Any]:
    """落盘一轮的面板（合并进 current，并追加到 history）。"""
    if not panel or not _panel_has_content(panel):
        return current(session_id)

    data = _load()
    sessions = data.get("sessions")
    if not isinstance(sessions, dict):
        sessions = {}
    entry = sessions.get(session_id)
    if not isinstance(entry, dict):
        entry = {"current": _empty_panel(), "history": []}

    merged = merge_into(entry.get("current") or _empty_panel(), panel)
    entry["current"] = merged
    entry["updated_at"] = time.time()

    history = entry.get("history")
    if not isinstance(history, list):
        history = []
    history.append({"ts": entry["updated_at"], "panel": panel})
    if len(history) > _HISTORY_LIMIT:
        history = history[-_HISTORY_LIMIT:]
    entry["history"] = history

    sessions[session_id] = entry
    data["sessions"] = sessions
    _write(data)
    return merged


def _panel_has_content(panel: dict[str, Any]) -> bool:
    """这一轮到底有没有面板内容（没有就别写盘，也别覆盖旧的）。"""
    if not isinstance(panel, dict):
        return False
    if panel.get("fields") or panel.get("relations") or panel.get("situation"):
        return True
    if panel.get("chapter") or panel.get("progress"):
        return True
    return bool(panel.get("options"))


def current(session_id: str = "web") -> dict[str, Any]:
    """读当前面板快照（没有就返回空壳）。"""
    data = _load()
    entry = (data.get("sessions") or {}).get(session_id)
    if not isinstance(entry, dict):
        return _empty_panel()
    snap = entry.get("current")
    return snap if isinstance(snap, dict) else _empty_panel()


def history(session_id: str = "web") -> list[dict[str, Any]]:
    """读面板变更史（时间倒序用，最新的在前更方便）。"""
    data = _load()
    entry = (data.get("sessions") or {}).get(session_id)
    if not isinstance(entry, dict):
        return []
    hist = entry.get("history")
    if not isinstance(hist, list):
        return []
    return list(reversed(hist))


def snapshot(session_id: str = "web") -> dict[str, Any]:
    """存档用快照：当前面板 + 变更史。"""
    entry = (current(session_id), history(session_id))
    return {"current": entry[0], "history": entry[1]}


def restore(session_id: str, snap: dict[str, Any]) -> None:
    """恢复存档时把面板一起回滚。"""
    if not isinstance(snap, dict):
        return
    data = _load()
    sessions = data.get("sessions")
    if not isinstance(sessions, dict):
        sessions = {}
    entry = sessions.get(session_id)
    if not isinstance(entry, dict):
        entry = {}
    cur = snap.get("current")
    entry["current"] = cur if isinstance(cur, dict) else _empty_panel()
    hist = snap.get("history")
    entry["history"] = hist if isinstance(hist, list) else []
    entry["updated_at"] = time.time()
    sessions[session_id] = entry
    data["sessions"] = sessions
    _write(data)


def clear(session_id: str = "web") -> None:
    """清掉某会话的面板（换卡/重开会话时用）。

    坏文件也照清——清完把干净的结构写回去，下次就能正常读了。
    """
    data = _load()
    sessions = data.get("sessions")
    if not isinstance(sessions, dict):
        sessions = {}
    sessions.pop(session_id, None)
    data["sessions"] = sessions
    _write(data)


def sync_progress(session_id: str, chapter: str, progress: str) -> None:
    """把节点进度同步进面板轨。

    GM 每轮在【系统提示】里报「本章进度：X/N」，plot 状态机会解析落盘；
    但面板轨的 progress 是**独立字段**——只有 GM 写【状态面板】时才更新，
    而 persona 要求「面板有变化才写」，进度就卡死在旧值上（前端横条
    一直显示 0/14，正文里却是 2/14）。这里从 plot 侧把进度推过来，
    两边保持一致。不追加 history：进度不算面板变化，别刷变更史。
    """
    chapter = str(chapter or "").strip()
    progress = str(progress or "").strip()
    if not chapter and not progress:
        return
    data = _load()
    sessions = data.get("sessions")
    if not isinstance(sessions, dict):
        sessions = {}
    entry = sessions.get(session_id)
    if not isinstance(entry, dict):
        entry = {"current": _empty_panel(), "history": []}
    cur = entry.get("current")
    if not isinstance(cur, dict):
        cur = _empty_panel()

    changed = False
    if progress and progress != cur.get("progress"):
        cur["progress"] = progress
        changed = True
    if chapter and chapter != cur.get("chapter"):
        cur["chapter"] = chapter
        changed = True
    if not changed:
        return

    # fields 里的「当前章节」行也同步（current_block 注入时用它拼章节行）
    fields = cur.get("fields")
    if isinstance(fields, dict):
        if chapter:
            fields["当前章节"] = (
                f"{chapter}（进度：{progress}）" if progress else chapter
            )
        elif progress:
            fields["当前章节"] = f"（进度：{progress}）"

    entry["current"] = cur
    entry["updated_at"] = time.time()
    sessions[session_id] = entry
    data["sessions"] = sessions
    _write(data)


# ── 注入：每轮把最新面板喂给 GM ──────────────────────────────


def current_block(session_id: str = "web") -> str:
    """生成注入给 GM 的面板文本。

    **故意沿用 GM 自己的输出标签**（【状态面板】/【关系】/【局势】）——
    模型认得自己写的格式，续写时不会格式漂移。

    面板不存在时返回空串（不注入，别给模型一段空壳）。

    注入里**不含选项**：选项是给玩家看的行动提示，GM 上一轮给过就行，
    下一轮它会自己重新出。带进上下文只是白烧 token。
    （末尾那段【行动选项】是后加的 few-shot 格式锚点，见下方注释。）

    **世界书总开关关闭时整段返回空**：面板 + 选项格式锚点都属于 GM 跑团
    体系，关了世界书就是纯聊天；再注入会把用户自定义人设（例如「自定义人设」）
    又拽回跑团输出格式。开关判断放最前，连 _panel.json 都不用读——否则
    旧面板/旧选项快照会继续当锚点注入，选项卡怎么清都关不掉。
    """
    try:
        from worldbook import store as wb_store

        if not wb_store.is_enabled():
            return ""
    except Exception:  # noqa: BLE001 — 读开关失败不该拖死聊天，按原逻辑走
        pass

    snap = current(session_id)
    if not _panel_has_content(snap):
        return ""

    fields = dict(snap.get("fields") or {})
    # 章节/进度在 fields 里已经有一份（「当前章节：X（进度：3.5/4）」），
    # 别再单独补一遍，模型会以为有两个不同的章节。
    chapter = snap.get("chapter") or ""
    progress = snap.get("progress") or ""

    # 进度对账：plot 状态机（nodes_done）是节点进度的**唯一事实源**。
    # GM 偶尔会自己在面板里写错进度（典型：清空记忆后它以为是新开局，
    # 面板写 0/14，而 plot 状态机还记着已演完 2 个）——merge_into 会把
    # 错的收进来。注入前不校正的话，模型同时收到「状态面板 0/14」和
    # 「剧情进度·必须遵循 2/14」两份矛盾数据，思考里反复纠结烧几千 token。
    # 校正结果同步回面板落盘（前端横条同源），不追加 history。
    if chapter:
        try:
            from worldbook import store as wb_store

            _st = wb_store.plot_state()
            _cur_ch = str(_st.get("current") or "")
            # 面板章 ≠ 状态机章 = 有人绕过了推进闸门（模型硬跳章 / 旧版
            # 换章路径只换了一边）。剧情进度块还在按状态机注入，两边
            # 数据一旦分叉就会重演「15/15 vs 3/15」的矛盾注入——留日志，
            # 修复数据时一眼定位。
            if _cur_ch and chapter != _cur_ch:
                logger.warning(
                    "面板章节与剧情状态机不一致：面板 %r / 状态机 %r"
                    "（章节切换应走 advance_chapter 或世界书设置）",
                    chapter, _cur_ch,
                )
            # nodes_done 只在「归属章 = 当前章」时才可信（章节一换旧计数
            # 作废）；升级前的旧数据没有归属章——计数为 0 才可信，
            # 非 0 的无归属计数可能就是上一个章攒下来的（15/15 卡死 bug）。
            _nodes_ch = str(_st.get("nodes_chapter") or "")
            _count_valid = _nodes_ch == _cur_ch or (
                _nodes_ch == "" and int(_st.get("nodes_done") or 0) == 0
            )
            if _count_valid and _cur_ch == chapter:
                _nodes = int(_st.get("nodes_done") or 0)
                # 分母以**本章真实主节点数**为准，不能抄面板旧值：
                # 卡化后 GM 面板可能还写着旧章「10/11」，只改分子会拼出
                # 「0/11」——作战卡却是「0/7」，矛盾注入重现。
                _real_total = 0
                try:
                    from worldbook import engine as _wb_engine

                    _plan = _wb_engine.parse_chapter_plan(
                        _wb_engine.current_chapter_entry(),
                        wb_store.load_entries(),
                    )
                    _real_total = len(_plan.get("nodes") or [])
                    # 口径迁移期（nodes_basis ≠ 当前章口径）旧计数不可信，
                    # 与作战卡注入同判按 0 呈现
                    _basis = str(_st.get("nodes_basis") or "") or "timeline"
                    if _basis != (_plan.get("node_mode") or "timeline"):
                        _nodes = 0
                except Exception:  # noqa: BLE001 — 拿不到计划退回面板旧分母
                    pass
                _m = re.search(r"(\d+)\s*/\s*(\d+)", str(progress or ""))
                _denom = _real_total or (int(_m.group(2)) if _m else 0)
                # 面板没写进度（GM「有变化才写」，很多轮不写）也要补——
                # 否则前端横条一直停在旧值，正文与面板割裂
                if _denom > 0 and (not _m or int(_m.group(1)) != _nodes or int(_m.group(2)) != _denom):
                    progress = f"{_nodes}/{_denom}"
                    sync_progress(session_id, chapter, progress)
                    # fields 是同步前的内存副本，本地也刷一遍，
                    # 否则这份注入里「当前章节」行还是旧进度
                    fields["当前章节"] = f"{chapter}（进度：{progress}）"
        except Exception:  # noqa: BLE001 — 对账失败不该让注入失败
            pass

    raw_chapter = fields.get("当前章节", "")
    if chapter:
        # raw 里已经含章节名就原样用；不含（只有 progress）才拼一个
        if chapter not in raw_chapter:
            fields["当前章节"] = (
                f"{chapter}（进度：{progress}）" if progress else chapter
            )
    elif raw_chapter:
        pass  # fields 里已有，保留
    else:
        fields.pop("当前章节", None)

    # 局势在 situation 里单独存着，fields 里的同名字段是重复的，去掉
    situation = snap.get("situation") or {}
    for key in situation:
        fields.pop(key, None)

    lines: list[str] = ["【当前状态面板】（系统维护的当前状态）"]
    for key, val in fields.items():
        if key.startswith("_"):
            continue
        lines.append(f"{key}：{val}")

    rels = snap.get("relations") or []
    if rels:
        lines.append("【关系】")
        for r in rels:
            bar = r.get("bar") or ""
            num = r.get("value") or ""
            note = r.get("note") or ""
            tail = f"{bar} {num}".strip()
            tail = f"{tail} （{note}）" if note and tail else (note or tail)
            lines.append(f"{r.get('name', '')} {tail}".rstrip())
    if situation:
        lines.append(
            "【局势】" + " | ".join(f"{k}：{v}" for k, v in situation.items())
        )

    lines.append("")
    lines.append(
        "以上是系统维护的当前状态（上一轮面板已从对话历史中移除，"
        "请以此为准）。只在某一项发生变化时更新那一项，其余不要重写；"
        "没有变化就不要输出状态面板段。"
    )

    # 上一轮的选项原文附在末尾当**格式锚点**。
    #
    # 为什么必须带：选项以前写在正文里，每条记忆的结尾都有【行动选项】，
    # 模型是靠这些 few-shot 示例学会写选项的；抽离后记忆里再也看不到
    # 选项长什么样，4.6B 小模型「靠模仿大于靠指令」，提示词里写再遍
    # 「每轮必写」都会被忽略（实测三轮全部漏写）。带上最近一轮的选项，
    # 模型每轮都有现成的样子可抄，成本只有几百字（不随轮数累积）。
    # 注入时换标签为【新的行动选项】，和正文里要求的输出标签一致。
    options_raw = str(snap.get("options_raw") or "").strip()
    if options_raw:
        # 去掉上一轮自己的标签行，换成注入说明
        body_lines = [
            ln for ln in options_raw.splitlines()
            if not _has_tag(ln, _OPTION_TAGS)
        ]
        while body_lines and not body_lines[0].strip():
            body_lines.pop(0)
        if body_lines:
            lines.append("")
            lines.append(
                "【格式参考·不是玩家的选择】上一轮的【行动选项】长这样：\n"
                "每轮都必须重新输出一组【行动选项】段（2~4 条 + 自定义行动），"
                "格式照这个来，内容按本轮剧情变化重新拟——它是给玩家看的"
                "下一步行动建议，不是本轮回合的既定事实。"
            )
            lines.append("【行动选项】")
            lines.extend(body_lines)
    return "\n".join(lines).strip()
