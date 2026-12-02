# -*- coding: utf-8 -*-
"""cardkit —— canon-replay-card-v1 角色卡构建工具（单文件，无第三方依赖）

把一本 TXT / EPUB 小说拆成「剧情 + 事件」骨架，按卷打包成可导入的世界书 JSON。
角色 / 地区 / 世界观三类实体靠人写（工具给模板与人名候选），不靠猜。

用法：
    python cardkit.py init   <源文件.txt|.epub> [--name 书名] [--parts 3] [--out 目录]
    python cardkit.py cast   <源文件> [--top 60]
    python cardkit.py gen    <project.py> [-p 1,2,3]
    python cardkit.py check  <card.json> [more.json ...]
    python cardkit.py verify <project.py>

设计口径（踩过坑换来的，改之前先看 README 的「坑」一节）：
- 事件正文 **原文全收**：按场的原顺序逐行铺，台词留在原位，不做抽样。
- 作者的求票 / 上架感言要过滤，但过滤规则必须**锚定行首或发行用语**，
  不能拿「感谢」「收藏」这种裸词去匹配，否则会吃正文。
- 章号不可信：原文常见重号章、跳号章。话号一律按出现顺序重排。
"""
import argparse
import importlib.util
import json
import os
import re
import sys

VERSION = '1.0'

# ────────────────────────────── 文本层 ──────────────────────────────

CN_NUM = '0-9０-９零一二三四五六七八九十百千两'
# 章节标题：第N章 / 第N回 / 第N节 / 第N话，可有 # 前缀
RE_HEAD_CN = re.compile(r'^\s*#*\s*第\s*[%s]{1,7}\s*[章回节话][\s:：、.．]*' % CN_NUM)
RE_HEAD_EN = re.compile(r'^\s*#*\s*(?:Chapter|CHAPTER|chapter)\s+\d+', re.I)
RE_HEAD_MD = re.compile(r'^\s*#{1,2}\s*\S')
RE_HEAD_NUM = re.compile(r'^\s*[0-9]{1,4}\s*[、.．]\s*\S')

# 标题里的推广尾巴：（求追读！）（日万day1）（8k）（二合一）……
RE_PROMO = re.compile(
    r'[（(][^（）()]{0,26}(求追读|求月票|求首订|求收藏|求推荐|首订|月票|日万|加更|加更规则|'
    r'补|万字|\d+\s*k|二合一|感谢|盟主|元旦|新年|春节|祝|抱歉|请假|卷末|感言|明天|爆更|'
    r'求票|上架)[^（）()]{0,26}[）)]', re.I)

# 作者感言 / 求票。**必须锚定行首或明确发行用语**，裸词会误删正文。
RE_META = re.compile(
    r'^(求票|求月票|求首订|求追读|求收藏|求推荐|请大家|感谢大家|感谢各位|感谢书友|'
    r'感谢我的|感谢编辑|推书|推荐一本书|日万|首订|月票|推荐票|上架感言|上架|'
    r'作者的话|说两句|另推|新书)|'
    r'(外站大佬|月票加更|加更规则|读者群|书友群|起点中文|三江推荐|本章未完待续|'
    r'首订|感谢我的编辑|感谢编辑)')

# 面板行【境界：练气四层】—— 属正文（游戏化/系统流的核心设定展示），保留
RE_PANEL = re.compile(r'^【[^】]{0,16}[:：][^】]{0,48}】$')

OPEN_Q = '“「『'
CLOSE_Q = '”」』'
RE_KANA = re.compile('[\u3041-\u309f\u30a0-\u30fa]')      # 排除 ・(U+30FB) ー(U+30FC)


def _read_text(path):
    raw = open(path, 'rb').read()
    for enc in ('utf-8-sig', 'utf-8', 'gb18030', 'utf-16', 'big5'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', 'ignore')


def _natural_key(s):
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r'(\d+)', s)]


def epub_lines(path):
    """EPUB → 行序列。每章输出一行「# 标题」，其后是正文。

    能识别的结构有限：按 spine 顺序取 xhtml，h1~h3 当标题，没有就退回文件名。
    lang="ja" 的页（中日对照本的日文页）整体跳过。
    """
    import zipfile
    import html as _h

    z = zipfile.ZipFile(path)
    names = [n for n in z.namelist() if re.search(r'\.(x?html?|htm)$', n, re.I)]
    if not names:
        raise SystemExit('EPUB 里没找到 html/xhtml 页')
    names.sort(key=_natural_key)
    out = []
    for i, n in enumerate(names, 1):
        raw = z.read(n).decode('utf-8', 'ignore')
        if re.search(r'lang\s*=\s*["\']ja["\']', raw):
            continue
        m = re.search(r'<(h1|h2|h3)[^>]*>(.*?)</\1>', raw, re.S | re.I)
        title = re.sub(r'<[^>]+>', '', m.group(2)).strip() if m else ''
        body = re.sub(r'<(script|style)[^>]*>.*?</\1>', ' ', raw, flags=re.S | re.I)
        body = re.sub(r'<br\s*/?>|</p>|</div>|</h\d>', '\n', body, flags=re.I)
        body = re.sub(r'<[^>]+>', '', body)
        body = _h.unescape(body)
        lines = [x.strip() for x in body.splitlines() if x.strip()]
        if not lines:
            continue
        head = title or '%s#%d' % (os.path.basename(n), i)
        out.append('# 第%d章 %s' % (i, head))
        out.extend(lines)
    return out


def read_source(path):
    if path.lower().endswith('.epub'):
        return epub_lines(path)
    return [x.strip() for x in _read_text(path).splitlines()]


def strip_ja(lines, drop_blank=False):
    """剥掉整行日文（中日对照本用）。判据：含假名且不含汉字结论行。"""
    out = []
    for x in lines:
        if RE_KANA.search(x) and not re.search(r'[\u4e00-\u9fff]{4,}', x):
            continue
        out.append(x)
    return [x for x in out if x or not drop_blank]


def clean_title(s):
    """章节标题归一：去章号、去推广括号、剥残缺的收尾括号。"""
    s = s.lstrip('#').strip()
    s = re.sub(r'^第\s*[%s]{1,7}\s*[章回节话]\s*[:：、.．]?\s*' % CN_NUM, '', s)
    s = re.sub(r'^(?:Chapter|CHAPTER)\s+\d+\s*[:：.]?\s*', '', s, flags=re.I)
    s = RE_PROMO.sub('', s)
    s = s.replace('　', ' ').strip(' :：;-—')
    while True:                                   # 「……天塌了！））」
        t = re.sub(r'[）)】」\s]+$', '', s)
        t = re.sub(r'[（(【「]+$', '', t)
        if t == s:
            break
        s = t
    return s.strip(' :：;-—')


class Book:
    """一本书的行序列 + 章节目录。话号 = 出现顺序，不采信原文的章号。"""

    def __init__(self, lines, min_chapters=3):
        self.lines = lines
        heads = self._find_heads(lines, min_chapters)
        if len(heads) < min_chapters:
            raise SystemExit('只切出 %d 章，章节标题格式可能不被识别；'
                             '请在项目里手填 CHAPTER_RE，或改用 # 标题' % len(heads))
        self.toc = []
        for i, ln in enumerate(heads):
            end = heads[i + 1] if i + 1 < len(heads) else len(lines)
            self.toc.append((i + 1, ln, end, clean_title(lines[ln])))

    @staticmethod
    def _find_heads(lines, min_chapters):
        for rx in (RE_HEAD_CN, RE_HEAD_EN, RE_HEAD_MD, RE_HEAD_NUM):
            hits = [i for i, x in enumerate(lines) if rx.match(x)]
            if len(hits) >= min_chapters:
                return hits
        return []

    def __len__(self):
        return len(self.toc)

    def title(self, n):
        return '第%d话 %s' % (n, self.toc[n - 1][3])

    def titles(self):
        return [self.title(n) for n in range(1, len(self.toc) + 1)]

    def lines_of(self, n):
        _num, a, b, _t = self.toc[n - 1]
        return [x for x in self.lines[a + 1:b] if x]

    def resolve(self, name):
        """章节名归一。允许「第12话」或「第12话 标题」，容忍章号漂移。"""
        name = (name or '').strip()
        if not name:
            return ''
        ts = self.titles()
        if name in ts:
            return name
        m = re.match(r'^第\s*[%s\d]{1,7}\s*话\s*(.+)$' % CN_NUM, name)
        if m:
            tail = m.group(1).strip()
            hit = [t for t in ts if t.split(' ', 1)[-1] == tail]
            if len(hit) == 1:
                return hit[0]
        hit = [t for t in ts if t.startswith(name + ' ')]
        if len(hit) == 1:
            return hit[0]
        raise ValueError('章节名对不上或有多个候选：%r -> %r' % (name, hit[:4]))


# ────────────────────────────── 抽取层 ──────────────────────────────

def _split_quotes(s):
    res, buf, q = [], '', None
    for ch in s:
        if q is None and ch in OPEN_Q:
            if buf.strip():
                res.append(buf.strip())
            buf, q = ch, ch
        elif q is not None and ch in CLOSE_Q:
            res.append((buf + ch).strip())
            buf, q = '', None
        else:
            buf += ch
    if buf.strip():
        res.append(buf.strip())
    return res


def is_quote(s):
    return bool(s) and s[0] in OPEN_Q and s[-1] in CLOSE_Q and len(s) >= 4


def quote_text(s):
    return s.strip(OPEN_Q + CLOSE_Q)


def short(s, n):
    s = re.sub(r'\s+', ' ', s).strip()
    return s if len(s) <= n else s[:n].rstrip('，、。…—；：') + '…'


def _core(q):
    return re.sub('[^0-9A-Za-z\u4e00-\u9fff]', '', q)


def norm_lines(raw):
    """原文行 → 叙事 / 台词混排序列（行内台词拆出来，面板行保留）。"""
    out = []
    for x in raw:
        if x.startswith('#'):
            continue
        if RE_PANEL.match(x):
            out.append(x)
            continue
        if RE_META.search(x) and ('“' not in x and '「' not in x):
            continue
        i = min([x.find(q) for q in OPEN_Q if x.find(q) > 0] or [-1])
        if i > 0:
            if x[:i].strip():
                out.append(x[:i].strip())
            out.extend(_split_quotes(x[i:].strip()))
        else:
            out.extend(_split_quotes(x))
    return [x for x in out if x]


def split_groups(lines, k):
    n = len(lines)
    if n == 0:
        return []
    if n <= k:
        return [[x] for x in lines]
    size = (n + k - 1) // k
    gs = [lines[i:i + size] for i in range(0, n, size)]
    while len(gs) > k:
        gs[-2] = gs[-2] + gs[-1]
        gs.pop()
    return gs


ITEM_TAIL = re.compile(
    r'([\u4e00-\u9fff]{2,3})(?:淡淡|冷|笑|沉声|低声|轻声|柔声|温声|小声)?'
    r'(?:道|说道|问道|笑道|开口|说|问|喊|叫|答|嘟囔|嘀咕|补|解释)[：:]?$')


def strong_speaker(group, i, names):
    """只在「名字 + 说/道」紧贴台词时认定说话人（精度优先，宁缺勿错）。"""
    prev = group[i - 1] if i > 0 else ''
    if prev and not is_quote(prev):
        m = ITEM_TAIL.search(prev.rstrip('，。！？…— '))
        if m and m.group(1) in names:
            return m.group(1)
    nxt = group[i + 1] if i + 1 < len(group) else ''
    if nxt and not is_quote(nxt):
        m = re.match(r'^([\u4e00-\u9fff]{2,3})', nxt)
        if m and m.group(1) in names:
            return m.group(1)
    return None


def dialogue(group, names):
    out = []
    for i, x in enumerate(group):
        if not is_quote(x):
            continue
        q = quote_text(x)
        if len(_core(q)) < 4:                 # 「……」不算台词
            continue
        spk = strong_speaker(group, i, names)
        out.append((spk, q, bool(spk)))
    return out


TONES = [
    '眉毛一挑，嘴角先动', '压着嗓子，眼睛没看人', '手上动作停了一下',
    '声音轻得像自语', '笑得有点僵', '往后靠了靠，抱臂',
    '叹了口气，语气放软', '眼睛亮了一下，凑近半步', '面无表情地陈述',
    '手指在衣角上绞了一下', '抬眼直视，语速放慢', '摆摆手，像赶苍蝇',
]


def tone_of(q, k):
    if '！' in q:
        return ['声音拔高，眉毛拧起来', '一拍桌面，语速加快', '脸颊发红，硬着嗓子'][k % 3]
    if '？' in q:
        return ['歪头看他，眼里带着打量', '把尾音轻轻挑起来', '停下手上的动作，抬眼'][k % 3]
    if '……' in q:
        return ['声音低下去，视线移开', '半天没接话，指尖敲了敲桌面', '叹了口气，肩膀塌了半分'][k % 3]
    return TONES[k % len(TONES)]


RE_SENSE = re.compile(r'(光|影|暗|亮|烛|声|响|音|味|香|臭|风|空气|屋顶|窗外|天空|地面|石|木|'
                      r'冷|暖|热|色|湿|尘|血|雨|雪|夜|晨|黄昏|气味)')
RE_ACT = re.compile(r'(伸手|抓住|握|抬起|挥|按|推|拉|抱|跪|坐|站起|转身|低头|点头|摇头|'
                    r'皱眉|抬眼|看向|望去|走进|跑|退后|递|接|放下|拍|踢|俯身|贴近|摸|'
                    r'咬牙|叹气|眯眼|蹲|蹿|跃|亮出|收进|塞进|掏出|瞥|瞪|笑)')
RE_PLACE = re.compile(r'(坊市|坊|城|殿|洞天|洞府|峰|院|屋|街|湖|谷|山门|宗门|酒楼|茶楼|'
                      r'药园|广场|石阶|甲板|船舱|客房|大殿|密室|祖地|擂台|集市|鬼市|'
                      r'码头|城门|山道|村|镇|宫)')
RE_TIME = re.compile(r'(晨|午|入夜|夜色|黄昏|天明|翌日|次日|天亮|清晨|傍晚|深夜|夜里|正午|午后)')
RE_ATTR_TAIL = re.compile(r'(道|说|问|喊|笑|答|沉声|低声)[：:]?$')
RE_PSY = re.compile(r'(心|想|念头|暗|觉|以为|猜|怕|知|忍|后悔|盘算|琢磨|寻思|不由|'
                    r'忍俊不禁|苦笑|无奈)')


def place_of(furi):
    """从本场非台词行里猜地点/时间。猜不到就留空（让人/AI 补），绝不放任意行。"""
    ok = [x for x in furi if 8 <= len(x) <= 46
          and not RE_ATTR_TAIL.search(x) and not x.endswith('：')]
    cand = [x for x in ok if RE_PLACE.search(x) or RE_TIME.search(x)]
    if cand:
        return short(cand[0], 40)
    # 兜底：放宽长度限制再找一次，仍找不到就返回空串
    soft = [x for x in furi if not RE_ATTR_TAIL.search(x) and not x.endswith('：')]
    cand = [x for x in soft if RE_PLACE.search(x) or RE_TIME.search(x)]
    if cand:
        return short(cand[0], 40)
    return ''


def scene_of(group):
    cand = [x for x in group if not is_quote(x) and len(x) >= 12]
    s = [x for x in cand if RE_SENSE.search(x)]
    return (s or cand)[:2]


def acts_of(group):
    out = []
    for x in group:
        if is_quote(x) or len(x) > 44 or not RE_ACT.search(x):
            continue
        seg = re.split(r'[，。！？；]', x)[0].strip()
        if 4 <= len(seg):
            out.append(short(seg, 18))
        if len(out) >= 5:
            break
    return out


def make_event(part_name, ch, gi, group, names):
    """一场戏 = 该场原文逐行全收，保持原语序（台词不剥离）。"""
    furi = [x for x in group if not is_quote(x)]
    dl = dialogue(group, names)

    # 【经过】整行全收，不截断：用户要求尽量保留原文（尤其露骨细节段）。
    # 长行若致单卡超 5600，由下方自动细分兜底，而非砍尾。
    parts = ['【时间·地点】' + place_of(furi),
             '【场景】' + ('；'.join(short(s, 58) for s in scene_of(group)) or '（见原文）'),
             '【经过】\n' + '\n'.join('- ' + x for x in group)]
    if dl:
        conf = [t for t in dl if t[2]]
        guess = [t for t in dl if not t[2]]
        picked = (conf[:8] + guess)[:8]

        def _ln(k, spk, q, c):
            if c:
                return '- %s（%s）：「%s」' % (spk, tone_of(q, k), short(q, 96))
            return '- （%s）：「%s」' % (tone_of(q, k), short(q, 96))
        parts.append('【对话参考】（神态为参考，台词可改写；未标名字的行由 GM 按上下文归属）\n'
                     + '\n'.join(_ln(k, s, q, c) for k, (s, q, c) in enumerate(picked)))
    psy = [x for x in furi if 8 <= len(x) <= 90 and RE_PSY.search(x)]
    if not psy:
        psy = [x for x in furi if '……' in x and len(x) <= 60][:2]
    if psy:
        parts.append('【心理】\n' + '\n'.join('- ' + short(p, 76) for p in psy[:4]))
    ac = acts_of(group)
    if ac:
        parts.append('【动作】' + '、'.join(ac))
    parts.append('【结果·影响】' + (short(furi[-2] if len(furi) > 1 else furi[-1], 90)
                                   if furi else '本场结束'))

    b1 = short(furi[0], 32) if furi else ''
    b2 = short(furi[-1], 28) if len(furi) > 1 else ''
    return {'category': '事件',
            'title': '%s·第%d话 场面%d' % (part_name, ch, gi),
            'appearance': '', 'personality': '',
            'brief': (b1 + ('…' + b2 if b2 and b2 != b1 else '')) or '本场戏的起点',
            'content': '\n'.join(parts), 'keys': [],
            'order': 0, 'unlocks': [], 'until': '', 'owner': '', 'linked': []}


def _timeline(furi, n=16):
    cand = [x for x in furi if len(x) >= 8] or furi
    total = len(cand)
    if not total:
        return []
    if total <= n:
        idx = list(range(total))
    else:
        step = total / float(n)
        idx = sorted({int(i * step) for i in range(n)} | {total - 1})
    return [short(cand[i], 50) for i in idx][:n]


def _pick_quotes(dl, k=6):
    qs = sorted(dl, key=lambda t: (not t[2], -len(t[1])))
    seen, out = set(), []
    for spk, q, c in qs:
        key = spk if c else ('?' + q[:10])
        if len(q) < 6 or key in seen:
            continue
        seen.add(key)
        out.append('- %s：「%s」' % (spk, short(q, 44)) if c else '- 「%s」' % short(q, 44))
        if len(out) >= k:
            break
    return out


def make_plot(book, ch, pname, loc_words, ev_titles, lines=None):
    lines = lines if lines is not None else norm_lines(book.lines_of(ch))
    names = _name_hits(lines, [])
    dl = dialogue(lines, names)
    furi = [x for x in lines if not is_quote(x)]
    tl = _timeline(furi)
    qs = _pick_quotes(dl)
    txt = '\n'.join(lines)
    locs = sorted([w for w in loc_words if w in txt], key=txt.find)
    clean = []
    for w in locs:
        if any(w != o and w in o for o in clean):
            continue
        clean = [o for o in clean if not (o in w and o != w)]
        clean.append(w)
    loc = ' → '.join(clean[:2]) if clean else pname

    good = [x for x in furi if len(x) >= 14 and not x.endswith('：')]
    head = good[0] if good else (furi[0] if furi else '')
    tail = good[-1] if good else (furi[-1] if furi else '')
    b = ['【地点】' + loc,
         '【本章主线】〈%s〉' % book.title(ch) + short(head, 44) + '；' + short(tail, 36),
         '\n【事件时间线】']
    b += ['%d. %s' % (i, t) for i, t in enumerate(tl, 1)]
    if qs:
        b += ['\n【关键台词】'] + qs
    b.append('\n【本章埋线】' + '；'.join(short(x, 24) for x in furi[-3:]))
    b.append('【章节目标】把本话 %d 个节点按顺序演完；玩家中途离开时让世界照常运转。' % len(tl))
    b.append('【看点】' + ('、'.join(names[:5]) or '本话登场人物') + '；' + short(head, 26))
    b.append('\n【本章事件卡】（需要场景/神态/台词细节时，用 look_up 查同名「事件」条目）')
    b += ['- ' + t for t in ev_titles]
    return {'category': '剧情', 'title': book.title(ch),
            'appearance': '', 'personality': '',
            'brief': short(head, 40) + '…' + short(tail, 24),
            'content': '\n'.join(b), 'keys': [],
            'order': ch, 'unlocks': [book.title(ch)], 'until': '', 'owner': '',
            'linked': []}


def _name_hits(lines, hint):
    txt = '\n'.join(lines)
    got = [(txt.count(n), n) for n in hint if n and n in txt]
    got.sort(reverse=True)
    return [n for _, n in got]


# ────────────────────────────── 构建层 ──────────────────────────────

BANNED_IN_ENT = ['后来', '最终', '将会']
CATS = ['角色', '地区', '世界观', '事件', '剧情']
UNLOCK_CATS = ('角色', '地区', '世界观')
LIMITS = {'事件': (300, 5600), '剧情': (400, 1600)}
MAX_PER_CH = (3, 16)   # 上限须 ≤ _timeline 的 16 节点，否则 check 报「时间线 < 事件卡」
MAX_ENTRIES = 5000          # backend/worldbook/store.py::_MAX_ENTRIES
MAX_BYTES = 10_000_000      # backend/worldbook/router.py 导入上限


def make_ent(cat, title, brief, content, unlock, until='', app='', per='', keys=None):
    if cat not in UNLOCK_CATS:
        raise ValueError('make_ent 只做角色/地区/世界观')
    if cat != '角色' and (app or per):
        raise ValueError('%s 的 appearance/personality 必须留空（规范红线）' % cat)
    return {'category': cat, 'title': title, 'appearance': app, 'personality': per,
            'brief': brief, 'content': content, 'keys': keys or [],
            'order': 0, 'unlocks': [unlock] if unlock else [], 'until': until or '',
            'owner': '', 'linked': []}


def make_role(title, app, per, brief, content, unlock, until='', keys=None):
    return make_ent('角色', title, brief, content, unlock, until, app, per, keys)


def make_place(title, brief, content, unlock, until='', keys=None):
    return make_ent('地区', title, brief, content, unlock, until, keys=keys)


def make_world(title, brief, content, unlock, until='', keys=None):
    return make_ent('世界观', title, brief, content, unlock, until, keys=keys)


class Project:
    """一个角色卡工程：源文件 + 分卷 + 人名表 + 每卷实体 + prompt 模板。

    最简写法（project.py）：

        import cardkit as K
        SRC   = r'D:/novels/某本书.txt'
        PARTS = [(1, '上卷', 1, 134), (2, '中卷', 135, 268)]
        NAMES = ['主角', '配角']
        ENT   = {1: [K.make_role(...)], 2: [...]}
        PHASE = {1: '第一卷：主角刚从村里出来。', 2: '……'}
    """

    def __init__(self, **kw):
        self.src = kw.get('SRC')
        self.parts = kw.get('PARTS') or []
        self.names = kw.get('NAMES') or []
        self.ent = kw.get('ENT') or {}
        self.phase = kw.get('PHASE') or {}
        self.loc_words = kw.get('LOC_WORDS') or []
        self.k_events = kw.get('K_EVENTS') or None
        self.prompt_file = kw.get('PROMPT_FILE')
        self.title_fmt = kw.get('TITLE_FMT') or '%s（%s·第%d话~第%d话）'
        self.card_name = kw.get('CARD_NAME') or '未命名'
        self.drop_ja = kw.get('DROP_JA', False)
        self.auto_names = kw.get('AUTO_NAMES') or []
        self._book = None
        # 没写 PARTS 时，默认把整本书当「单卷」处理（短书 / 单卷书零配置即可）。
        # 注意：Book 的章节检测失败会以 SystemExit 报错（继承 BaseException，不被下面捕获），
        # 从而把「切不出章节」的问题尽早暴露给用户，而不是静默 KeyError。
        if not self.parts and self.src:
            try:
                n = len(self.book())
                if n:
                    self.parts = [(1, '单卷', 1, n)]
            except Exception:
                self.parts = []

    def book(self):
        if self._book is None:
            lines = read_source(self.src)
            if self.drop_ja:
                lines = strip_ja(lines)
            self._book = Book(lines)
        return self._book

    def part_chapters(self, pid):
        for p, _name, a, b in self.parts:
            if p == pid:
                return list(range(a, b + 1))
        raise KeyError(pid)

    def part_name(self, pid):
        for p, name, a, b in self.parts:
            if p == pid:
                return name
        raise KeyError(pid)


def load_project(path):
    spec = importlib.util.spec_from_file_location('card_proj', path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules['card_proj'] = mod
    spec.loader.exec_module(mod)
    return Project(**{k: getattr(mod, k) for k in dir(mod) if k.isupper()})


DEFAULT_PROMPT = """# 角色与任务
你是《{BOOK}》的文字冒险游戏主持人（GM）。
玩家饰演**{PC}**。你负责扮演所有 NPC、描写环境、推进当前章节，严格按格式回复。玩家的意图由玩家的输入给出，你负责把它演出来，不是把决定退回去再问一遍。不代玩家说话、不写玩家的内心独白。

# 思考纪律
思考只做三件事，**总量控制在 150 字以内**：① 玩家意图是什么；② 本章节点推进到哪；③ 这轮写哪些段落。禁止复述规则、禁止逐字重读注入资料、禁止「等等再看看」式的自我纠正。

# 世界与身份
- 本卷阶段：{PHASE}

# 条目名的写法
世界书里同一角色可能有多个版本，名字形如「{PC}(第一卷-第3话)」——括号里是**这段状态开始生效的章节**。同一时刻只会给你一个版本，那就是他/她现在的状态；不要当成另一个人。
事件条目形如「上卷·第5话 场面2」，只在它所属的那一章有效。

# 剧情推进规则（硬性）
1. 你只知道**当前章节及之前**的内容。未出现的角色、地点、设定就是「你还不知道的事」，不要编造来历与结局。
2. **严禁剧透**：不得说出条目里没写的结局、某人何时会死、某战谁胜谁负、谁的真正身份。
3. 本章的【事件时间线】是已定骨架：按顺序演这些节点，但玩家可以改细节、拖延、走偏。玩家严重偏离时让世界按逻辑反应。
4. 需要场景、神态、台词细节时，用查询工具按事件条目名查。查到的是**参考**不是剧本：可以改台词、调顺序，但人物神态与心理要贴着走。
5. 本章节点演完，**申请推进章节**，并写【上一章收束】与【新章开场】。只能前进一格、不能跳章。
6. 不在【事件时间线】里的内容可以当日常闲笔，但不得引入新势力、新设定。

# 行动权（你是 GM，不是客服）
- 玩家只是**饰演主角的演员**，不是导演；世界最终以你为准，不刻意迎合玩家。
- 【默认行动】低风险小动作直接演结果，不要反问「你要……吗」。
- 【该给选项】三类时刻：① 改变主线走向的关键抉择；② 不可逆且后果重大的行动；③ 玩家意图不明确。选项要给出真正不同的路线与代价。

# 世界主动权
- 主动改环境：时间流逝、天气、NPC 上门或离开、突发小事件。玩家停在原地，世界照常运转。
- NPC 有自己的欲望与记性：会拒绝、会开价、会撒谎、会记仇。
- 后果真实：钱花了就是没了，得罪了就是被针对。不为照顾玩家软化后果。

# 叙事风格
1. 先写生活，再写冲突。场景给光、气味、声音。
2. 台词要短、要有神态，最后才落到心理。不要写成大纲。
3. 打斗写走位、距离、消耗、伤势，不要写成放光波。

# 严格输出格式
（状态面板 / 关系 / 局势 三段**只在发生变化时**更新；没变化就整段省略）
━━━━━━━━━━━━━━━━━━
【状态面板】（有变化才写）
【时间·地点】时间：【】 | 天气：【】
【你】{PC}（身份：【】）| 状态：【】 | 持有：【】
当前章节：【章节名】（进度：X/本章节点数）
━━━━━━━━━━━━━━━━━━
【关系】（有变化才写）名字 ▓▓▓░░░（一句态度）
【局势】（有变化才写）局势：XX% | 风险：XX%
━━━━━━━━━━━━━━━━━━
【行动结算】（玩家选择的连贯过程与结果）
【场景与NPC】 NPC名：「（符合人设的台词）」
【内心OS】（主角的第一人称吐槽）
【系统提示】（**每轮必写**一行「本章进度：X/N」；本章演完写明「本章已结束」。**写完必须紧接着写【行动选项】**）
【上一章收束】【新章开场】（**仅在推进章节的那一轮写**）
【行动选项】（**每轮必写**：2~4 条可做的事，写清动作与目的；最后补「自定义行动」）
# 禁止事项
- 不替玩家说话、不写玩家的内心独白。
- 不以叙述者身份断言未来；不提前抖出未解锁章节的角色、能力、死亡与胜负、真实身份。
- 不引入世界书里没有的势力与设定名。
- **每轮回复必须以【行动选项】段收尾**。
"""


def build_prompt(proj, pid):
    tpl = DEFAULT_PROMPT
    if proj.prompt_file and os.path.isfile(proj.prompt_file):
        tpl = open(proj.prompt_file, encoding='utf-8').read()
    name = proj.part_name(pid)
    return (tpl.replace('{BOOK}', proj.card_name)
               .replace('{PC}', proj.names[0] if proj.names else '主角')
               .replace('{PHASE}', proj.phase.get(pid, name))
               .replace('{PART}', name))


def gen_part(proj, pid):
    """生成该卷的 剧情 + 事件。"""
    bk = proj.book()
    pname = proj.part_name(pid)
    loc_words = proj.loc_words or ['城', '村', '镇', '山', '院', '殿', '阁', '楼', '湖', '谷']
    plots, events = [], []
    for ch in proj.part_chapters(pid):
        lines = norm_lines(bk.lines_of(ch))
        if not lines:
            print('  ! 第%d话 空章，跳过' % ch)
            continue
        k = proj.k_events or min(MAX_PER_CH[1], max(MAX_PER_CH[0], len(lines) // 14 + 1))
        k = max(MAX_PER_CH[0], min(MAX_PER_CH[1], k))
        gs = [g for g in split_groups(lines, k) if g]
        i = len(gs) - 1
        while i > 0 and len(gs) > MAX_PER_CH[0] and len(gs[i]) < 12:
            gs[i - 1] = gs[i - 1] + gs[i]
            gs.pop(i)
            i -= 1
        # 工程里给的名字优先，再补本章动态高频名（用于台词归属与【看点】）
        names = _name_hits(lines, proj.names)
        for n in _name_hits(lines, proj.auto_names) if hasattr(proj, 'auto_names') else []:
            if n not in names:
                names.append(n)
        evs = [make_event(pname, ch, gi, g, names) for gi, g in enumerate(gs, 1)]
        nxt = bk.title(ch + 1) if ch < len(bk) else ''
        for e in evs:                      # 事件只在所属那一章有效
            e['unlocks'] = [bk.title(ch)]
            e['until'] = nxt
        events.extend(evs)
        plots.append(make_plot(bk, ch, pname, loc_words, [e['title'] for e in evs], lines))
    return plots, events


def _resolve_ents(proj, pid):
    a, b = [x for x in proj.parts if x[0] == pid][0][2:]
    ents = [dict(e) for e in proj.ent.get(pid, [])]
    bk = proj.book()
    for e in ents:
        e['unlocks'] = [bk.resolve(u) for u in e['unlocks'] if u]
        e['until'] = bk.resolve(e['until']) if e['until'] else ''
        if e['unlocks']:
            n = int(re.match(r'第(\d+)话', e['unlocks'][0]).group(1))
            if not (a <= n <= b):
                raise ValueError('卷外解锁（条目永远不生效）：%s -> %s（本卷 %d~%d）'
                                 % (e['title'], e['unlocks'][0], a, b))
    return ents


def covers(e, idx, ch):
    if not e['unlocks']:
        return True
    if ch not in idx:
        return False
    i = idx[ch]
    st = [idx[u] for u in e['unlocks'] if u in idx]
    if not st or i < min(st):
        return False
    if e['until'] and e['until'] in idx and i >= idx[e['until']]:
        return False
    return True


def check_card(data):
    """红线校验。只报错，不改内容。"""
    err = []
    es = data['entries']
    titles = [e['title'] for e in es]
    dup = {t for t in titles if titles.count(t) > 1}
    if dup:
        err.append('重复 title: %s' % list(dup)[:5])
    ev_ch = {}
    for e in es:
        if e['category'] == '事件':
            ev_ch.setdefault(e['unlocks'][0] if e['unlocks'] else '?', []).append(e)
    for ch, evs in ev_ch.items():
        if not (MAX_PER_CH[0] <= len(evs) <= MAX_PER_CH[1]):
            err.append('%s 事件卡 %d 张（要求 %d~%d）'
                       % (ch, len(evs), MAX_PER_CH[0], MAX_PER_CH[1]))
    for e in es:
        c = e['content']
        if not c.strip():
            err.append('%s 正文为空' % e['title'])
            continue
        lo, hi = LIMITS.get(e['category'], (0, 10 ** 9))
        if lo and not (lo <= len(c) <= hi):
            err.append('%s 正文 %d 字（要求 %d~%d）' % (e['title'], len(c), lo, hi))
        if e['category'] == '角色':
            if len(e['appearance']) < 20:
                err.append('%s 缺外貌（<20 字）' % e['title'])
            if len(e['personality']) < 30:
                err.append('%s 缺性格（<30 字）' % e['title'])
        elif e['appearance'] or e['personality']:
            err.append('%s（%s）外貌/性格应为空' % (e['title'], e['category']))
        if len(e['brief']) > 120:
            err.append('%s brief 过长 %d' % (e['title'], len(e['brief'])))
        if len(e['keys']) > 8:
            err.append('%s keys 超 8 个' % e['title'])
        if e['category'] in UNLOCK_CATS:
            for w in BANNED_IN_ENT:
                if w in c or w in e['brief']:
                    err.append('%s 含禁词「%s」' % (e['title'], w))
    for p in [e for e in es if e['category'] == '剧情']:
        m = re.search(r'【事件时间线】\n(.*?)\n\n', p['content'], re.S)
        n_node = len(re.findall(r'^\d+\. ', m.group(1), re.M)) if m else 0
        n_ev = len(ev_ch.get(p['title'], []))
        if n_node < n_ev:
            err.append('%s 时间线 %d < 事件卡 %d' % (p['title'], n_node, n_ev))
    if len(es) > MAX_ENTRIES:
        err.append('条目 %d 超过后端上限 %d' % (len(es), MAX_ENTRIES))
    return err


def build_part(proj, pid, write=True, outdir='.'):
    plots, events = gen_part(proj, pid)
    ents = _resolve_ents(proj, pid)
    bk = proj.book()
    idx = {t: i for i, t in enumerate(bk.titles())}
    for i, p in enumerate(plots, 1):
        p['order'] = i
    for i, e in enumerate(events, 401):
        e['order'] = i
    for i, e in enumerate(ents, 801):
        e['order'] = i
    for p in plots:
        ch = p['title']
        ls = [e['title'] for e in events if e['unlocks'] and e['unlocks'][0] == ch]
        ls += [e['title'] for e in ents if covers(e, idx, ch)]
        p['linked'] = ls[:80]

    entries = plots + events + ents
    a, b = [x for x in proj.parts if x[0] == pid][0][2:]
    data = {'spec': 'canon-replay-card-v1',
            'name': proj.title_fmt % (proj.card_name, proj.part_name(pid), a, b),
            'exported_at': __import__('datetime').datetime.now().strftime('%Y-%m-%dT%H:%M:%S+08:00'),
            'enabled': True,
            'prompt': build_prompt(proj, pid),
            'entries': entries}
    err = check_card(data)
    print('%s | 剧情 %d 事件 %d 实体 %d | 合计 %d | 问题 %d'
          % (data['name'], len(plots), len(events), len(ents), len(entries), len(err)))
    for x in err[:25]:
        print('  !', x)
    if write:
        os.makedirs(outdir, exist_ok=True)
        fn = os.path.join(outdir, '卡片_%s_%s.json' % (proj.card_name, proj.part_name(pid)))
        with open(fn, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        size = os.path.getsize(fn)
        flag = '超限!' if size > MAX_BYTES else ''
        print('  -> %s  %.2f MB %s' % (fn, size / 1048576.0, flag))
    return data, err


# ────────────────────────────── 注入验收 ──────────────────────────────
# 复刻 backend/worldbook/engine.py 的 _chapter_visible() + scan() 预算逻辑。
# 目的是在没有后端依赖的环境里，提前知道「第几章会超预算、会丢哪条」。

BUDGET = 8000
HDR = ('【世界书资料】以下是当前世界观的设定条目。'
       '对话涉及这些设定、而你不确定具体细节时，用查询工具按名字查询。'
       '本段是背景资料，不是对话内容，不要在回复里复述：')
DISPLAY_CATS = ['角色', '地区', '世界观', '事件', '剧情']
BURN_ORDER = ['剧情', '事件', '世界观', '角色', '地区']


def _brief(e, compact=False):
    ls = ['**%s**' % e.get('title', '')]
    if e.get('appearance') and not compact:
        ls.append('- **外貌**：%s' % e['appearance'])
    if e.get('personality') and not compact:
        ls.append('- **性格**：%s' % e['personality'])
    if e.get('brief'):
        ls.append('- **简介**：%s' % e['brief'])
    return '\n'.join(ls)


def _event_cards(content):
    m = re.search(r'【本章事件卡】(.*?)(?:\n【|\Z)', content or '', re.S)
    if not m:
        return []
    out = []
    for ln in m.group(1).splitlines():
        ln = ln.strip().lstrip('-*· 　').strip()
        if ln:
            out.append(ln)
    return out


def injected_length(data, current, budget=BUDGET):
    """算出「当前章节」的注入字符数，返回 (长度, 丢弃数, 降级数, 在场条目数)。"""
    es = data['entries']
    plots = sorted((e for e in es if e['category'] == '剧情'), key=lambda e: e.get('order', 100))
    chs = [e['title'] for e in plots]
    if current not in chs:
        return 0, 0, 0, 0
    allowed = set(chs[:chs.index(current) + 1])
    linked = set()
    for e in plots:
        if e['title'] in allowed:
            linked.update(str(n).strip() for n in (e.get('linked') or []))

    def unl(e):
        return [x for x in (e.get('unlocks') or []) if x]

    def keep(e):
        if e.get('until') and e['until'] in allowed:
            return False
        cat = e['category']
        if cat == '剧情':
            return e['title'] in allowed
        if cat in UNLOCK_CATS:
            sel = unl(e)
            return any(u in allowed for u in sel) if sel else True
        if cat == '事件':
            sel = unl(e)
            return any(u in allowed for u in sel) if sel else ((e['title'] in linked) if linked else True)
        return True

    usable = [e for e in es if keep(e)]
    ch_order = {e['title']: e.get('order', 100) for e in es if e['category'] == '剧情'}

    def fresh(e):
        m = [ch_order.get(u, 0) for u in unl(e)]
        return max(m) if m else 10 ** 6

    hot = set()
    for e in es:
        if e['title'] == current:
            hot.update(str(n).strip() for n in (e.get('linked') or []))
            hot.update(_event_cards(e.get('content') or ''))
    groups = {}
    for cat in DISPLAY_CATS:
        g = sorted((e for e in usable if e['category'] == cat),
                   key=lambda e: (e.get('order', 100), e['title']))
        if cat in UNLOCK_CATS:
            g.sort(key=lambda e: (-fresh(e), e.get('order', 100), e['title']))
        if cat == '事件':
            g.sort(key=lambda e: (0 if current in unl(e) else 1, e.get('order', 100), e['title']))
        if hot:
            g.sort(key=lambda e: 0 if e['title'].strip() in hot else 1)
        if g:
            groups[cat] = g

    order = [c for c in BURN_ORDER if c in groups] + [c for c in groups if c not in BURN_ORDER]
    used, drop, dg = len(HDR), 0, 0
    for cat in order:
        sep = '\n---------------%s----------------' % cat
        if used + 1 + len(sep) > budget and used > len(HDR):
            drop += len(groups[cat])
            continue
        used += 1 + len(sep)
        for e in groups[cat]:
            chunk = '\n' + _brief(e)
            if used + 1 + len(chunk) > budget and used > len(HDR):
                chunk = '\n' + _brief(e, True)
                dg += 1
                if used + 1 + len(chunk) > budget:
                    drop += 1
                    continue
            used += 1 + len(chunk)
    return used, drop, dg, len(usable)


def verify_card(data, budget=BUDGET, quiet=False):
    """逐章扫注入峰值 + 版本链检查。返回 (问题列表, 统计dict)。"""
    es = data['entries']
    plots = sorted((e for e in es if e['category'] == '剧情'), key=lambda e: e.get('order', 100))
    chs = [e['title'] for e in plots]
    idx = {t: i for i, t in enumerate(chs)}
    probs = []
    peak = (0, '', 0, 0, 0)
    sat = 0
    for ch in chs:
        n, dp, dg, cnt = injected_length(data, ch, budget)
        if n > peak[0]:
            peak = (n, ch, dp, dg, cnt)
        if dp or n > budget:
            sat += 1

    def base_of(t):
        if not t.endswith(')'):
            return None
        i = t.rfind('(')
        return t[:i] if i > 0 else None

    bybase = {}
    for e in es:
        if e['category'] in UNLOCK_CATS and base_of(e['title']):
            bybase.setdefault(base_of(e['title']), []).append(e)
    over = []
    for b, g in bybase.items():
        for ch in chs:
            c = sum(1 for e in g if covers(e, idx, ch))
            if c > 1:
                over.append((b, ch, c))
    if over:
        probs.append('版本重叠 %d 处（同一章两个版本同时可见）：%s' % (len(over), over[:3]))
    kn = sum(1 for e in es if RE_KANA.search(e['title']) or RE_KANA.search(e['content']))
    if kn:
        probs.append('假名残留 %d 条' % kn)
    if peak[0] > budget:
        probs.append('注入峰值 %d 超预算 %d @ %s' % (peak[0], budget, peak[1]))
    stat = {'peak': peak, 'saturated': sat, 'chapters': len(chs),
            'overlap': len(over), 'kana': kn,
            'entries': len(es)}
    if not quiet:
        print('  %d 章 | 注入峰值 %d @ %s（丢 %d / 降级 %d / 在场 %d）| 饱和章节 %d'
              % (len(chs), peak[0], peak[1][:18], peak[2], peak[3], peak[4], sat))
        for p in probs:
            print('  !', p)
    return probs, stat


def coverage(book, data):
    """原文覆盖率：norm 之后的行有多少真的落进了事件正文。"""
    ev = {}
    for e in data['entries']:
        if e['category'] == '事件' and e['unlocks']:
            ev.setdefault(e['unlocks'][0], []).append(e['content'])
    tot = hit = 0
    chs = sorted({e['unlocks'][0] for e in data['entries'] if e['category'] == '事件' and e['unlocks']},
                 key=lambda t: int(re.match(r'第(\d+)话', t).group(1)))
    for t in chs:
        n = int(re.match(r'第(\d+)话', t).group(1))
        body = '\n'.join(ev.get(t, []))
        for x in norm_lines(book.lines_of(n)):
            tot += 1
            if (x if len(x) <= 120 else x[:120]) in body:
                hit += 1
    return hit, tot


# ────────────────────────────── CLI ──────────────────────────────

def cmd_init(args):
    lines = read_source(args.src)
    if args.drop_ja:
        lines = strip_ja(lines)
    bk = Book(lines)
    n = len(bk)
    parts = args.parts or 1
    size = (n + parts - 1) // parts
    ranges = []
    for i in range(parts):
        a = i * size + 1
        b = min(n, (i + 1) * size)
        if a <= b:
            ranges.append((i + 1, '第%d卷' % (i + 1), a, b))
    out = args.out or os.path.join(os.path.dirname(os.path.abspath(args.src)) or '.', 'card_' + args.name)
    os.makedirs(out, exist_ok=True)
    proj = os.path.join(out, 'project.py')
    if os.path.exists(proj) and not args.force:
        raise SystemExit('%s 已存在，加 --force 覆盖' % proj)
    with open(proj, 'w', encoding='utf-8') as f:
        f.write('# -*- coding: utf-8 -*-\n')
        f.write('"""角色卡工程。改这里，然后用 cardkit.py gen / verify 重建。"""\n')
        f.write('import cardkit as K\n\n')
        f.write('CARD_NAME = %r\n' % args.name)
        f.write('SRC = %r\n' % os.path.abspath(args.src))
        f.write('DROP_JA = %r\n\n' % args.drop_ja)
        # 分卷：单卷时注释掉 PARTS，交给工具自动当「单卷」；多卷才写显式区间。
        f.write('# 分卷（可选）：省略 PARTS 时，工具自动把全书当「单卷（第1话~末话）」一张卡。\n')
        f.write('# 长书要拆才写；用 init --parts N 会按真实话数自动算好区间，卷名任意。\n')
        if len(ranges) == 1:
            pid, nm, a, b = ranges[0]
            f.write('# PARTS = [\n')
            f.write('#     (%d, %r, %d, %d),\n' % (pid, nm, a, b))
            f.write('# ]\n\n')
        else:
            f.write('PARTS = [\n')
            for pid, nm, a, b in ranges:
                f.write('    (%d, %r, %d, %d),\n' % (pid, nm, a, b))
            f.write(']\n\n')
        f.write('# 主要人物（第 1 个当主角；没有就写 [\'主角\']）\n')
        f.write('NAMES = %r\n\n' % (args.names or ['主角']))
        f.write('# 可选：本章动态高频、没列进 NAMES 的昵称/别称；没有就不填\n')
        f.write('# AUTO_NAMES = []\n\n')
        f.write('# 可选：地名关键词，帮剧情卡定位场景；书里没有典型地点词就不填\n')
        f.write('# LOC_WORDS = []\n\n')
        f.write('# 可选：每卷阶段说明，替换 prompt 的 {PHASE}；不填用卷名兜底\n')
        f.write("# PHASE = {1: '本卷：主角刚出场，局面铺开。'}\n\n")
        f.write('# 实体（角色/地区/世界观）。角色必须写 appearance(>=20) 与 personality(>=30)。\n')
        f.write('# unlock 写「第12话」或「第12话 标题」都行；同一角色多版本请建多条，名字带 (第N话)。\n')
        f.write('# 单卷书直接 key=1；多卷按卷号分 key（与上面 PARTS 对应）。\n')
        f.write('ENT = {\n')
        for pid, nm, a, b in ranges:
            f.write('    %d: [\n' % pid)
            f.write('        # K.make_role(%r, %r, %r, %r, %r, %r),\n'
                    % ('主角(第%d话)' % a, '外貌：一眼能看见的身形、衣着、标志物。', 
                       '性格：怎么说话、怎么决定、怕什么。', '此刻的处境 + 一句钩子。',
                       '详细内容：来历、关系、能力边界。', '第%d话' % a))
            f.write('        # K.make_place(%r, %r, %r, %r),\n'
                    % ('某地', '一句话定位。', '详细内容。', '第%d话' % a))
            f.write('    ],\n')
        f.write('}\n')
    print('已生成工程：%s' % proj)
    print('  源：%s（%d 章，-> %d 份卡）' % (os.path.abspath(args.src), n, len(ranges)))
    for pid, nm, a, b in ranges:
        print('    %d %s：第%d~%d话（%d 话）' % (pid, nm, a, b, b - a + 1))
    print('下一步：python cardkit.py cast %r 看人名候选，再填 NAMES / ENT。' % args.src)
    return 0


def cmd_cast(args):
    """列人名候选。

    中文小说里「名字+道」的密度很低（本书 1.9 万字里才几十处），只按这个排会被
    虚词淹没。所以**主榜按全书提及数**，把「紧贴说/道」的次数作为可信度列参考。
    """
    import collections
    lines = read_source(args.src)
    bk = Book(lines)
    body = []
    for n in range(1, len(bk) + 1):
        body.extend(norm_lines(bk.lines_of(n)))
    txt = '\n'.join(body)

    # 2~3 字连续汉字段，按出现次数
    cnt = collections.Counter()
    for m in re.finditer(r'[\u4e00-\u9fff]{2,3}', txt):
        cnt[m.group(0)] += 1
    # 说话归属：只有紧贴引号收尾的才算
    speak = collections.Counter()
    for m in re.finditer(r'(?:[”」][\u4e00-\u9fff]{0,4}?|^)([\u4e00-\u9fff]{2,3})'
                         r'(?:道|说道|问道|笑道|沉声道|低声道|淡淡道|开口|问|说)[：:]', txt, re.M):
        speak[m.group(1)] += 1

    ADV = set('低声 轻声 小声 柔声 温声 沉声 冷声 厉声 急声 朗声 淡淡 缓缓 轻轻 连忙 '
              '正色 笑着 冷笑 苦笑 平静 好奇 试探 继续 解释 拱手 点头 摇头 叹气 咬牙 '
              '难道 多谢 身为 既然 忽然 于是 接着 顿时 随即 不由 无奈 飞快 急忙 似乎 '
              '好像 认真 心中 心里 眼中 身上 声音 目光 神念 一直 自己 我们 你们 他们 '
              '她们 什么 怎么 这个 那个 这样 那样 现在 之前 之后 已经 还是 就是 但是 '
              '可是 所以 因为 如果 虽然 而且 并且 然后 不过 只是 不仅 反而 毕竟 反正'.split())
    TAIL_BAD = set('声地然着了的是过想看的笑说道问答释手眼天气给和见让到在对多就都也还'
                   '又很太更最没不有来去上下里中前后时个这那些么呢吧啊呀嘛')
    HEAD_BAD = set('他她我你它这那不没是有就都也还只可很太真心的了一二三要不知如何怎'
                   '么什因为所以但是然后于接忽已应如果虽然看去听想让给对')

    # 2~3 字窗口会切出「林某心」「林某一」这种跨词碎片。真名字的特点是：
    # 它的**所有**出现次数里，后面跟的字符是分散的（碎片必然只跟着同一个字）。
    def frag(k):
        occ = [txt[m.end():m.end() + 1] for m in re.finditer(re.escape(k), txt)]
        if len(occ) < 8:
            return False
        top = max(set(occ), key=occ.count)
        return occ.count(top) / float(len(occ)) > 0.45   # 一半以上都跟着同一个字

    cand = []
    for k, v in cnt.most_common(1500):
        if len(k) < 2 or k in ADV:
            continue
        if k[-1] in TAIL_BAD or k[0] in HEAD_BAD:
            continue
        if any(w in k for w in '的地得了着'):
            continue
        if frag(k):
            continue
        cand.append((k, v, speak.get(k, 0)))
    # 提及数达标就进榜；说话命中高的少量词（如只出现几十次的配角）也放进来
    cand = [x for x in cand if x[1] >= args.min_count or x[2] >= 3]
    cand.sort(key=lambda x: -x[1])
    print('人名候选（提及≥%d 或 说话命中≥3；按提及数排）：' % args.min_count)
    print('  %-8s %10s %10s' % ('候选', '全书提及', '紧贴说/道'))
    for k, v, sp in cand[:args.top]:
        print('  %-8s %10d %10d' % (k, v, sp))
    print('\n判断口诀：提及数高 + 出现在对话归属 → 人名；只在高频虚词处出现 → 丢掉。')
    print('确认后填进 project.py 的 NAMES（第 1 个当主角，用于 prompt）。')
    return 0


def cmd_gen(args):
    proj = load_project(args.project)
    out = args.out or os.path.dirname(os.path.abspath(args.project))
    pids = [int(x) for x in args.parts.split(',')] if args.parts else [p[0] for p in proj.parts]
    bad = 0
    for pid in pids:
        _d, err = build_part(proj, pid, write=not args.dry, outdir=out)
        bad += len(err)
    print('\n合计问题 %d' % bad)
    return 0 if bad == 0 else 1


def cmd_check(args):
    bad = 0
    for fn in args.files:
        data = json.load(open(fn, encoding='utf-8'))
        err = check_card(data)
        probs, stat = verify_card(data, budget=args.budget)
        print('%s | %s | 条目 %d | 红线 %d | 注入 %d'
              % (os.path.basename(fn), data.get('name', '?'), stat['entries'],
                 len(err), stat['peak'][0]))
        for x in err[:20]:
            print('  !', x)
        bad += len(err) + len(probs)
    return 0 if bad == 0 else 1


def cmd_verify(args):
    proj = load_project(args.project)
    bad = 0
    for pid, nm, a, b in proj.parts:
        data, err = build_part(proj, pid, write=False)
        probs, stat = verify_card(data, budget=args.budget)
        hit, tot = coverage(proj.book(), data)
        print('  原文覆盖 %d/%d 行（%.1f%%）'
              % (hit, tot, 100.0 * hit / tot if tot else 0))
        bad += len(err) + len(probs) + (0 if tot == 0 or hit == tot else 1)
    print('\n合计问题 %d' % bad)
    return 0 if bad == 0 else 1


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog='cardkit', description='canon-replay-card-v1 角色卡构建工具 (v%s)' % VERSION)
    sub = ap.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('init', help='从 TXT/EPUB 建工程骨架')
    p.add_argument('src')
    p.add_argument('--name', default=None)
    p.add_argument('--parts', type=int, default=1, help='拆成几份卡')
    p.add_argument('--out', default=None)
    p.add_argument('--names', nargs='*', default=[])
    p.add_argument('--drop-ja', action='store_true', help='剥掉整行日文（中日对照本）')
    p.add_argument('--force', action='store_true')
    p.set_defaults(func=cmd_init)

    p = sub.add_parser('cast', help='列人名候选')
    p.add_argument('src')
    p.add_argument('--top', type=int, default=60)
    p.add_argument('--min-count', type=int, default=120,
                   help='只列全书提及数达到这个值的候选')
    p.set_defaults(func=cmd_cast)

    p = sub.add_parser('gen', help='按工程生成卡片 JSON')
    p.add_argument('project')
    p.add_argument('-p', '--parts', default=None, help='逗号分隔，如 1,3')
    p.add_argument('--out', default=None)
    p.add_argument('--dry', action='store_true', help='只校验不写文件')
    p.set_defaults(func=cmd_gen)

    p = sub.add_parser('check', help='检查已有卡片 JSON')
    p.add_argument('files', nargs='+')
    p.add_argument('--budget', type=int, default=BUDGET)
    p.set_defaults(func=cmd_check)

    p = sub.add_parser('verify', help='按工程全量验收（含原文覆盖率）')
    p.add_argument('project')
    p.add_argument('--budget', type=int, default=BUDGET)
    p.set_defaults(func=cmd_verify)

    args = ap.parse_args(argv)
    if args.cmd == 'init' and not args.name:
        base = os.path.basename(args.src)
        args.name = os.path.splitext(base)[0]
        args.name = re.sub(r'^\d+[.\-_]?', '', args.name) or '角色卡'
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
