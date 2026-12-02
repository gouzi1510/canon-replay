# -*- coding: utf-8 -*-
"""单卷自检：python gl_check.py N
只检查第 N 卷的三个数据模块（gl_vN_plots.py / gl_vN_events.py / gl_vN_ents.py），
不依赖其他卷是否已写完。
"""
import importlib
import os
import re
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from gl_common import VOL_CHAPTERS, ch_key, SRC_RANGE, POS, ALL_KEYS, entity_tag

SEVEN = ["【时间·地点】", "【场景】", "【经过】】【对话参考】".replace("】【", "】\n【"),
         "【对话参考】", "【心理】", "【动作】", "【结果·影响】"]
SEVEN = ["【时间·地点】", "【场景】", "【经过】", "【对话参考】", "【心理】", "【动作】", "【结果·影响】"]


def load(mod, attr):
    p = os.path.join(HERE, mod + ".py")
    if not os.path.exists(p):
        print("缺文件：%s.py" % mod)
        return []
    m = importlib.import_module(mod)
    return getattr(m, attr, [])


def main():
    if len(sys.argv) < 2:
        print("用法：python gl_check.py N")
        return 2
    v = int(sys.argv[1])
    n_ch = VOL_CHAPTERS[v]
    plots = load("gl_v%d_plots" % v, "PLOTS")
    events = load("gl_v%d_events" % v, "EVENTS")
    ents = load("gl_v%d_ents" % v, "ENTS")
    err, warn = [], []

    want = [ch_key(v, i) for i in range(1, n_ch + 1)]
    got = [p.get("ch") for p in plots]
    if sorted(got) != sorted(want):
        err.append("章节键不对：期望 %s，实为 %s" % (want, got))
    if len(set(got)) != len(got):
        err.append("章节键重复")

    srcs = []
    for p in plots:
        s = p.get("src")
        if not isinstance(s, (list, tuple)) or len(s) != 2:
            err.append("%s 缺 src=[起,止]" % p.get("ch"))
            continue
        srcs.extend(range(int(s[0]), int(s[1]) + 1))
        if int(s[1]) < int(s[0]):
            err.append("%s 的 src 反了" % p.get("ch"))
    lo, hi = SRC_RANGE[v]
    if srcs:
        if min(srcs) != lo or max(srcs) != hi:
            err.append("原著章覆盖 %d~%d，应为 %d~%d" % (min(srcs), max(srcs), lo, hi))
        if sorted(srcs) != list(range(lo, hi + 1)):
            miss = sorted(set(range(lo, hi + 1)) - set(srcs))
            dup = [x for x, c in Counter(srcs).items() if c > 1]
            if miss:
                err.append("漏原著章：%s" % miss[:20])
            if dup:
                err.append("重复原著章：%s" % sorted(dup)[:20])

    tl_min = {}
    for p in plots:
        k = p.get("ch")
        t = p.get("title", "")
        if not re.match(r"^第[一二三四五六七]卷 第\d{2}章 .+。$", t):
            err.append("%s 标题格式不对：%s" % (k, t))
        tl = p.get("timeline") or []
        tl_min[k] = len(tl)
        if len(tl) < 6:
            err.append("%s 时间线只有 %d 条（至少 6）" % (k, len(tl)))
        for s in tl:
            if len(s) > 60:
                err.append("%s 有时间线节点超 60 字：%s" % (k, s[:30]))
        if len(p.get("main", "")) >= 120:
            err.append("%s 的 main（brief）>=120 字" % k)
        if len(p.get("quotes") or []) < 2:
            err.append("%s 关键台词少于 2 句" % k)
        for f in ("place", "main", "seeds", "goal", "highlights"):
            if not p.get(f):
                err.append("%s 缺字段 %s" % (k, f))

    by_ch = {}
    for e in events:
        by_ch.setdefault(e.get("ch"), []).append(e)
    for k in want:
        evs = by_ch.get(k, [])
        if not (3 <= len(evs) <= 6):
            err.append("%s 有 %d 张事件卡（要求 3~6）" % (k, len(evs)))
        if len(evs) > tl_min.get(k, 0):
            err.append("%s 事件卡 %d > 时间线 %d" % (k, len(evs), tl_min.get(k, 0)))

    seen = set()
    for e in events:
        t = e.get("title", "")
        if t in seen:
            err.append("事件标题重复：%s" % t)
        seen.add(t)
        if not re.match(r"^第[一二三四五六七]卷·.{2,14}$", t):
            err.append("事件标题格式不对：%s" % t)
        c = e.get("content", "")
        for seg in SEVEN:
            if seg not in c:
                err.append("%s 缺 %s" % (t, seg))
        dlg = c.split("【对话参考】", 1)[-1].split("【心理】", 1)[0]
        lines = [l for l in dlg.splitlines() if l.strip().startswith("-")]
        if len(lines) < 2:
            err.append("%s 的【对话参考】不足 2 句" % t)
        for l in lines:
            if "（" not in l:
                err.append("%s 有对话缺括号神态：%s" % (t, l[:36]))
        if not (330 <= len(c) <= 780):
            err.append("%s 的 content %d 字（330~780）" % (t, len(c)))
        nv = len(re.findall(r"^- ", c.split("【经过】", 1)[-1].split("【对话参考】", 1)[0], re.M))
        if nv < 3:
            err.append("%s 的【经过】只有 %d 个节点" % (t, nv))
        if len(e.get("brief", "")) >= 70:
            warn.append("%s 的 brief %d 字（建议 <=60）" % (t, len(e.get("brief", ""))))

    names = Counter()
    for e in ents:
        b = e.get("base")
        names[b] += 1
        if e.get("global"):
            if e.get("ver"):
                err.append("常驻条目 %s 不应写 ver" % b)
        else:
            ver = e.get("ver")
            if ver not in POS:
                err.append("%s 的 ver 非法：%s" % (b, ver))
            elif int(ver[1]) != v:
                err.append("%s 的 ver 不在第 %d 卷：%s" % (b, v, ver))
        cat = e.get("category")
        if cat not in ("角色", "地区", "世界观"):
            err.append("%s 的 category 非法：%s" % (b, cat))
        if cat == "角色":
            if not (40 <= len(e.get("appearance", "")) <= 100):
                warn.append("%s 的 appearance %d 字（40~90）" % (b, len(e.get("appearance", ""))))
            if not (50 <= len(e.get("personality", "")) <= 140):
                warn.append("%s 的 personality %d 字（60~130）" % (b, len(e.get("personality", ""))))
        if not (35 <= len(e.get("brief", "")) <= 75):
            warn.append("%s 的 brief %d 字（40~70）" % (b, len(e.get("brief", ""))))
        if not (120 <= len(e.get("content", "")) <= 460):
            warn.append("%s 的 content %d 字（150~400）" % (b, len(e.get("content", ""))))
        for w in ("后来", "最终", "将会"):
            if w in e.get("content", ""):
                err.append("%s 的 content 含剧透词「%s」" % (b, w))
        if len(e.get("keys") or []) > 8:
            err.append("%s 的 keys 超 8 个" % b)
        if e.get("owner") and not e.get("ver"):
            err.append("%s 设了 owner 却没有 ver" % b)

    if not names:
        err.append("没有任何实体条目")

    bases = ["主角", "同伴"]
    for b in bases:
        if b not in names:
            err.append("缺主角实体：%s" % b)
    if not any(e.get("category") == "世界观" and e.get("global") for e in ents) and v == 1:
        warn.append("第 1 卷建议至少 2 条常驻世界观（global）")

    print("=" * 60)
    print("第%d卷：剧情 %d / 事件 %d / 实体 %d（%d 个 base）" % (
        v, len(plots), len(events), len(ents), len(names)))
    if err:
        print("❌ 错误 %d 条：" % len(err))
        for x in err[:60]:
            print("  ! " + x)
        if len(err) > 60:
            print("  ... 另有 %d 条" % (len(err) - 60))
    if warn:
        print("⚠ 提示 %d 条：" % len(warn))
        for x in warn[:25]:
            print("  ~ " + x)
    if not err:
        print("✅ 第%d卷自检通过" % v)
    return 0 if not err else 1


if __name__ == "__main__":
    sys.exit(main())
