# -*- coding: utf-8 -*-
"""示例角色卡（全三卷）的构建 / 校验 / 逐章模拟。

数据来源（每个模块导出 PLOTS / EVENTS / ENTS）：
  gl_v1_plots.py  gl_v1_events.py  gl_v1_ents.py  ……gl_v7_*

口径（与《角色卡编写规范.md》一致）：
  1. 实体 unlocks = 覆盖区间的每一章（连续、一章不漏），until = 下一版登场章；
     最后一版没写 to 的，默认在本卷末章退场（防止老设定挂到终章）。
  2. 每章剧情 linked = 本章可见的全部实体 + 本章全部事件卡；
  3. 剧情 / 事件自身 unlocks=[本章]；剧情 until = 本卷结束后第一章（按卷失效）；
  4. 事件 until = 下一章。
"""
import importlib
import json
import os
import re
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gl_common import (
    VOL_ORDER, VOL_CHAPTERS, ALL_KEYS, POS, CARD_NAME, OUT_PATH, PROMPT,
    SRC_RANGE, ch_key, vol_of_key, idx_of_key, next_key, span_keys, entity_tag,
    last_key_of_vol, clean_keys,
)

PLOT_TEMPLATE = """【地点】{place}
【本章主线】{main}

【事件时间线】
{timeline}

【关键台词】
{quotes}

【本章埋线】{seeds}
【章节目标】{goal}
【看点】{highlights}

【本章事件卡】（需要场景/神态/台词细节时，用 lookup_lore 查同名「事件」条目）
{evlist}"""

SEVEN = ["【时间·地点】", "【场景】", "【经过】", "【对话参考】", "【心理】", "【动作】", "【结果·影响】"]
CATS = ("角色", "地区", "世界观", "事件", "剧情")
VOLS = (1, 2, 3)


def _opt(mod):
    if not os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), mod + ".py")):
        return []
    m = importlib.import_module(mod)
    for attr in ("PLOTS", "EVENTS", "ENTS"):
        if hasattr(m, attr):
            return getattr(m, attr)
    return []


def load_data():
    plots, events, ents = [], [], []
    for v in VOLS:
        plots.extend(_opt("gl_v%d_plots" % v))
        plots.extend(_opt("gl_v%d_plots_b" % v))
        events.extend(_opt("gl_v%d_events" % v))
        events.extend(_opt("gl_v%d_events_b" % v))
        ents.extend(_opt("gl_v%d_ents" % v))
        ents.extend(_opt("gl_v%d_ents_b" % v))
    return plots, events, ents


def build_chapter_index(plots, errors):
    by_key = {}
    for p in plots:
        k = p["ch"]
        if k in by_key:
            errors.append("[章节] 重复章节键 %s" % k)
        by_key[k] = p
    for v in VOLS:
        want = [ch_key(v, i) for i in range(1, VOL_CHAPTERS[v] + 1)]
        got = sorted([k for k in by_key if vol_of_key(k) == v], key=lambda x: POS[x])
        if got != want:
            errors.append("[章节] 第%d卷章数不对：期望 %d，实为 %d（%s）" % (v, len(want), len(got), got))
    for k in by_key:
        if k not in POS:
            errors.append("[章节] 未知章节键 %s" % k)
    # 原著章覆盖：每卷的 src 区间必须首尾相接、不重不漏
    for v in VOLS:
        lo, hi = SRC_RANGE[v]
        srcs = []
        for k in sorted([x for x in by_key if vol_of_key(x) == v], key=lambda x: POS[x]):
            s = by_key[k].get("src")
            if not isinstance(s, (list, tuple)) or len(s) != 2:
                errors.append("[原著章] %s 缺 src=[起,止]" % k)
                continue
            srcs.extend(range(s[0], s[1] + 1))
        if srcs:
            if srcs[0] != lo or srcs[-1] != hi:
                errors.append("[原著章] 第%d卷覆盖 %d~%d，应为 %d~%d" % (v, srcs[0], srcs[-1], lo, hi))
            if sorted(srcs) != list(range(lo, hi + 1)):
                miss = sorted(set(range(lo, hi + 1)) - set(srcs))
                dup = [x for x, n in Counter(srcs).items() if n > 1]
                if miss:
                    errors.append("[原著章] 第%d卷漏了 %s" % (v, miss[:20]))
                if dup:
                    errors.append("[原著章] 第%d卷重复 %s" % (v, sorted(dup)[:20]))
    titles = {k: p["title"] for k, p in by_key.items()}
    dup = [t for t, n in Counter(titles.values()).items() if n > 1]
    if dup:
        errors.append("[章节] 章节标题重复：%s" % dup)
    for k, t in titles.items():
        if not re.match(r"^第[一二三四五六七]卷 第\d{2}章 .+。$", t):
            errors.append("[命名] %s 的标题不合格式：%s" % (k, t))
    return by_key, titles


def ent_title(e):
    if e.get("global"):
        return e["base"]
    return "%s(%s)" % (e["base"], entity_tag(e["ver"]))


def chapter_titles(keys, titles):
    """把章节键列表换成章节标题列表（unlocks 坐标系，一字不差）。"""
    return [titles[k] for k in keys if k in titles]


def normalize_ents(ents, titles, errors):
    groups = defaultdict(list)
    for e in ents:
        if e.get("global"):
            continue
        if "ver" not in e or e["ver"] not in POS:
            errors.append("[实体] '%s' 的 ver 非法：%s" % (e.get("base"), e.get("ver")))
            continue
        groups[(e["category"], e["base"])].append(e)

    out = []
    for e in ents:
        d = dict(e)
        d["title"] = ent_title(d)
        d["keys"] = clean_keys(d.get("keys"))
        if d.get("global"):
            d["_unlocks"], d["_until"] = [], ""
            out.append(d)
            continue
        vs = sorted(groups[(d["category"], d["base"])], key=lambda x: POS[x["ver"]])
        me = next((x for x in vs if x["ver"] == d["ver"]), None)
        if me is None:
            continue
        i = vs.index(me)
        nxt = vs[i + 1]["ver"] if i + 1 < len(vs) else None
        end = e.get("to") or (last_key_of_vol(vol_of_key(d["ver"])))
        if POS[end] < POS[d["ver"]]:
            errors.append("[实体] '%s' 的 to 早于 ver" % d["title"])
            end = d["ver"]
        # 大事记（keep）与普通条目一样按卷失效：从发生章生效到本卷末章，
        # 下一卷起由 until 退场。只有终卷（无后续章节）的条目才会留空 until。
        # 规范口径：「大事记一条都不能常驻」，常驻只留给 global 规则。
        if nxt:
            prev = ALL_KEYS[POS[nxt] - 1]
            if POS[prev] < POS[d["ver"]]:
                errors.append("[实体] '%s' 与下一版同章" % d["title"])
                prev = d["ver"]
            d["_unlocks"] = span_keys(d["ver"], prev)
            d["_until"] = titles.get(nxt, "")
        else:
            d["_unlocks"] = span_keys(d["ver"], end)
            nk = next_key(end)
            d["_until"] = titles.get(nk, "") if nk else ""
        out.append(d)

    # 版本链检查：同一 base 若两版区间重叠
    for (cat, base), vs in groups.items():
        vs2 = sorted(vs, key=lambda x: POS[x["ver"]])
        seen = {}
        for x in vs2:
            nd = next(z for z in out if z["base"] == base and z.get("ver") == x["ver"] and z["category"] == cat)
            for k in nd["_unlocks"]:
                if k in seen:
                    errors.append("[版本链] '%s' 与 '%s' 在 %s 同时生效" % (nd["title"], seen[k], k))
                    break
                seen[k] = nd["title"]
    return out


def build_entries(plots, events, ents, titles, errors):
    entries = []
    ev_by_ch = defaultdict(list)
    for e in events:
        ev_by_ch[e["ch"]].append(e)
    plot_by_key = {p["ch"]: p for p in plots}

    for k in ALL_KEYS:
        if k not in plot_by_key:
            continue
        p = plot_by_key[k]
        evs = ev_by_ch.get(k, [])
        if not (3 <= len(evs) <= 6):
            errors.append("[事件数] %s 有 %d 张事件卡（要求 3~6）" % (k, len(evs)))
        ev_titles = [x["title"] for x in evs]

        visible = []
        for e in ents:
            if e.get("global"):
                visible.append(e["title"])
            elif k in e["_unlocks"]:
                visible.append(e["title"])
        rank = {"角色": 0, "地区": 1, "世界观": 2}
        by_title = {e["title"]: e for e in ents}
        visible = sorted(set(visible), key=lambda n: (rank.get(by_title[n]["category"], 9), by_title[n].get("_order", 0), n))

        v = vol_of_key(k)
        nk = next_key(last_key_of_vol(v))
        until = titles.get(nk, "") if nk else ""

        timeline = "\n".join("%d. %s" % (i, s) for i, s in enumerate(p["timeline"], 1))
        content = PLOT_TEMPLATE.format(
            place=p["place"], main=p["main"], timeline=timeline,
            quotes="\n".join(p["quotes"]), seeds=p["seeds"], goal=p["goal"],
            highlights=p["highlights"],
            evlist="\n".join("- " + t for t in ev_titles),
        )
        entries.append(make_entry(
            category="剧情", title=p["title"], brief=p["main"], content=content,
            order=POS[k] + 1, unlocks=[p["title"]], until=until,
            linked=visible + ev_titles,
        ))

    ev_order = 601
    for k in ALL_KEYS:
        for e in ev_by_ch.get(k, []):
            nk = next_key(k)
            entries.append(make_entry(
                category="事件", title=e["title"], brief=e["brief"], content=e["content"],
                keys=clean_keys(e.get("keys")), order=ev_order,
                unlocks=[titles[k]], until=titles[nk] if nk else "",
            ))
            ev_order += 1

    base = {"角色": 100, "地区": 400, "世界观": 500}
    seq = defaultdict(int)
    for e in ents:
        o = base.get(e["category"], 900) + seq[e["category"]]
        seq[e["category"]] += 1
        entries.append(make_entry(
            category=e["category"], title=e["title"],
            appearance=e.get("appearance", ""), personality=e.get("personality", ""),
            brief=e["brief"], content=e.get("content", ""), keys=e["keys"],
            order=o, unlocks=chapter_titles(e["_unlocks"], titles), until=e["_until"],
            owner=e.get("owner", ""),
        ))
    return entries, ev_by_ch


def make_entry(**kw):
    e = {
        "category": "", "title": "", "appearance": "", "personality": "",
        "brief": "", "content": "", "keys": [], "constant": False,
        "enabled": True, "order": 0, "parent": "", "unlock": "",
        "unlocks": [], "until": "", "owner": "", "linked": [],
    }
    e.update(kw)
    e["unlock"] = e["unlocks"][0] if e["unlocks"] else ""
    return e


def validate(entries, plots, events, ents, titles, errors):
    tset = set(titles.values())
    all_titles = [e["title"] for e in entries]
    dup = [t for t, n in Counter(all_titles).items() if n > 1]
    if dup:
        errors.append("[唯一性] 重复 title：%s" % dup[:10])
    tset_all = set(all_titles)
    maxlen = {"title": 120, "appearance": 500, "personality": 500, "brief": 500,
              "content": 20000, "until": 120, "owner": 10}

    for e in entries:
        for f, lim in maxlen.items():
            if len(str(e.get(f, ""))) > lim:
                errors.append("[长度] '%s' 的 %s 超 %d（%d）" % (e["title"][:30], f, lim, len(str(e.get(f, "")))))
        if len(e["brief"]) >= 120:
            errors.append("[brief] '%s' 超 120 字（%d）" % (e["title"][:30], len(e["brief"])))
        if len(e["keys"]) > 8:
            errors.append("[keys] '%s' 超过 8 个" % e["title"][:30])
        if len(e["linked"]) > 80:
            errors.append("[linked] '%s' 超过 80 个（%d）" % (e["title"][:30], len(e["linked"])))
        if len(e["unlocks"]) > 80:
            errors.append("[unlocks] '%s' 超过 80 章" % e["title"][:30])
        for n in e["linked"]:
            if n not in tset_all:
                errors.append("[linked] '%s' 指向不存在条目 '%s'" % (e["title"][:30], n))
        for n in e["unlocks"]:
            if n not in tset:
                errors.append("[unlocks] '%s' 指向不存在的章节 '%s'" % (e["title"][:30], n))
        if e["until"] and e["until"] not in tset:
            errors.append("[until] '%s' 指向不存在的章节 '%s'" % (e["title"][:30], e["until"]))

        if e["category"] == "事件":
            c = e["content"]
            for seg in SEVEN:
                if seg not in c:
                    errors.append("[七段] '%s' 缺 %s" % (e["title"], seg))
            dlg = c.split("【对话参考】", 1)[-1].split("【心理】", 1)[0]
            lines = [l for l in dlg.splitlines() if l.strip().startswith("-")]
            if len(lines) < 2:
                errors.append("[对话] '%s' 的【对话参考】不足 2 句" % e["title"])
            for l in lines:
                if "（" not in l:
                    errors.append("[神态] '%s' 有对话行缺括号神态：%s" % (e["title"], l[:40]))
            if not (300 <= len(c) <= 900):
                errors.append("[字数] '%s' 的 content %d 字（330~756 为合格区间）" % (e["title"], len(c)))
            n_p = len(re.findall(r"^- ", c.split("【经过】", 1)[-1].split("【对话参考】", 1)[0], re.M))
            if n_p < 3:
                errors.append("[经过] '%s' 的【经过】只有 %d 个节点" % (e["title"], n_p))

        if e["category"] in ("角色", "地区", "世界观"):
            for w in ("后来", "最终", "将会"):
                if w in e["content"]:
                    errors.append("[剧透] '%s' 的 content 含「%s」" % (e["title"], w))
            if e["category"] != "事件" and not e["content"]:
                errors.append("[内容] '%s' 的 content 为空" % e["title"])
            if e["category"] == "角色" and not (e["appearance"] and e["personality"]):
                errors.append("[角色] '%s' 缺 appearance / personality" % e["title"])

    plot_by_key = {p["ch"]: p for p in plots}
    entry_by_title = {e["title"]: e for e in entries}
    ev_by_ch = defaultdict(list)
    for x in events:
        ev_by_ch[x["ch"]].append(x)
    for k in ALL_KEYS:
        p = plot_by_key.get(k)
        if not p:
            continue
        evs = ev_by_ch.get(k, [])
        pe = entry_by_title[p["title"]]
        listed = re.findall(r"^- (.+)$", pe["content"].split("【本章事件卡】")[-1], re.M)
        if listed != [x["title"] for x in evs]:
            errors.append("[事件索引] %s 的【本章事件卡】与事件数据不一致" % k)
        n_tl = len(re.findall(r"^\d+\. ", pe["content"].split("【事件时间线】")[-1].split("【关键台词】")[0], re.M))
        if n_tl < len(evs):
            errors.append("[时间线] %s 时间线节点 %d < 事件卡 %d" % (k, n_tl, len(evs)))
        if n_tl < 6:
            errors.append("[时间线] %s 只有 %d 个节点（每章至少 6）" % (k, n_tl))
        if len(p.get("quotes", [])) < 2:
            errors.append("[台词] %s 少于 2 句" % k)
        for f in ("place", "main", "seeds", "goal", "highlights"):
            if not p.get(f):
                errors.append("[字段] %s 缺 %s" % (k, f))
        if len(pe["content"]) < 400:
            errors.append("[剧情] %s 的 content 只有 %d 字（要求 >= 400）" % (k, len(pe["content"])))

    # 大事记：unlocks 必须非空（从发生章起，防止第一卷就剧透）；
    # 且不能常驻 —— 除终卷外都要有 until（规范 §3.3 坑四：老设定别挂到终章）。
    last_title = titles.get(ALL_KEYS[-1], "")
    for e in entries:
        if e["category"] == "世界观" and re.search(r"\(第[一二三四五六七]卷-第\d+章\)$", e["title"]):
            if not e["unlocks"]:
                errors.append("[大事记] '%s' 的 unlocks 为空" % e["title"])
            if not e["until"] and last_title not in e["unlocks"]:
                errors.append("[大事记] '%s' 常驻了（缺 until）" % e["title"])

    if len(entries) >= 800:
        errors.append("[规模] 条目数 %d >= 800" % len(entries))


def simulate(entries, titles):
    by_cat = {c: [] for c in CATS}
    for e in entries:
        by_cat[e["category"]].append(e)
    plots = sorted(by_cat["剧情"], key=lambda e: e["order"])
    order_titles = [e["title"] for e in plots]
    pos_of = {t: i for i, t in enumerate(order_titles)}

    rows, peak, conflicts, degraded = [], 0, 0, 0
    for i, cur in enumerate(order_titles):
        vis = []
        for e in entries:
            u = e["until"]
            if u:
                if u not in pos_of or pos_of[u] <= i:
                    continue
            cat = e["category"]
            if cat == "剧情":
                if pos_of.get(e["title"], 10 ** 6) <= i:
                    vis.append(e)
            elif cat == "事件":
                if e["unlocks"] and e["unlocks"][0] in order_titles[:i + 1]:
                    vis.append(e)
            else:
                if not e["unlocks"] or any(x in order_titles[:i + 1] for x in e["unlocks"]):
                    vis.append(e)
        bases = defaultdict(list)
        for e in vis:
            if e["category"] in ("角色", "地区"):
                b = re.sub(r"\(第[一二三四五六七]卷-第\d+章\)$", "", e["title"])
                bases[b].append(e["title"])
        conflicts += sum(1 for b, v in bases.items() if len(v) > 1)
        total = 0
        for e in vis:
            s = "**%s**\n" % e["title"]
            if e["appearance"]:
                s += "- **外貌**：%s\n" % e["appearance"]
            if e["personality"]:
                s += "- **性格**：%s\n" % e["personality"]
            if e["brief"]:
                s += "- **简介**：%s\n" % e["brief"]
            total += len(s)
        if total > 6000:
            degraded += 1
        peak = max(peak, total)
        rows.append((cur, total, len(vis), Counter(e["category"] for e in vis)))
    return rows, peak, conflicts, degraded


def main():
    errors = []
    plots, events, ents = load_data()
    if not plots:
        print("还没有任何数据模块。")
        return 1
    by_key, titles = build_chapter_index(plots, errors)
    ents = normalize_ents(ents, titles, errors)
    for n, e in enumerate(ents):
        e["_order"] = n
    entries, ev_by_ch = build_entries(plots, events, ents, titles, errors)
    validate(entries, plots, events, ents, titles, errors)

    print("=" * 72)
    print("剧情 %d 章 / 事件 %d 张 / 实体 %d 条 / 总条目 %d" % (
        len(plots), len(events), len(ents), len(entries)))
    print("类目：%s" % dict(Counter(e["category"] for e in entries)))
    print("=" * 72)
    if errors:
        print("校验发现 %d 个问题：" % len(errors))
        for x in errors[:80]:
            print("  ! " + x)
        if len(errors) > 80:
            print("  ... 另有 %d 条" % (len(errors) - 80))
    else:
        print("校验通过：0 个问题")

    rows, peak, conflicts, degraded = simulate(entries, titles)
    print("-" * 72)
    for i, (cur, total, n, c) in enumerate(rows):
        print("  %-34s %5d 字 | %2d 条 | 剧%d 事%d 角%d 地%d 世%d" % (
            cur, total, n, c["剧情"], c["事件"], c["角色"], c["地区"], c["世界观"]))
    print("  峰值注入：%d / 8000｜版本冲突：%d｜超 6000 章数：%d" % (peak, conflicts, degraded))

    if errors:
        print("\n*** 有校验错误，未写出文件 ***")
        return 1
    card = {
        "spec": "canon-replay-card-v1",
        "name": CARD_NAME,
        "exported_at": __import__("datetime").datetime.now(
            __import__("datetime").timezone(__import__("datetime").timedelta(hours=8))
        ).isoformat(timespec="seconds"),
        "enabled": True,
        "prompt": PROMPT,
        "entries": entries,
    }
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(card, f, ensure_ascii=False, indent=2)
    size = os.path.getsize(OUT_PATH)
    print("\n已写出：%s" % OUT_PATH)
    print("文件 %.2f MB（上限 5 MB）｜prompt %d 字" % (size / 1024 / 1024, len(PROMPT)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
