# -*- coding: utf-8 -*-
"""示例角色卡的坐标系与工具函数。

这是脱敏后的中性示例配置：3 卷、每卷 5 章、共 15 章。
实际使用时按自己的书修改 VOL_ORDER / VOL_CHAPTERS / SRC_RANGE / CARD_NAME / PROMPT，
或整体替换本文件；ch_key / POS / span_keys 等算法函数是通用的，不用改。
"""
import re

VOL_ORDER = ["第一卷", "第二卷", "第三卷"]
VOL_CN = {1: "一", 2: "二", 3: "三"}

# 每卷章数（与各卷 PLOTS 数量必须一致，构建时校验）
VOL_CHAPTERS = {1: 5, 2: 5, 3: 5}

# 每卷对应的原著章节号（闭区间，构建脚本用它检查覆盖）
SRC_RANGE = {
    1: (1, 5),
    2: (6, 10),
    3: (11, 15),
}


def ch_key(v, i):
    return "v%d_c%02d" % (v, i)


ALL_KEYS = []
for _v in (1, 2, 3):
    for _i in range(1, VOL_CHAPTERS[_v] + 1):
        ALL_KEYS.append(ch_key(_v, _i))

POS = {k: n for n, k in enumerate(ALL_KEYS)}


def vol_of_key(k):
    return int(k[1])


def idx_of_key(k):
    return int(k.split("_c")[1])


def next_key(k):
    i = POS[k]
    return ALL_KEYS[i + 1] if i + 1 < len(ALL_KEYS) else None


def first_key_of_vol(v):
    return ch_key(v, 1)


def last_key_of_vol(v):
    return ch_key(v, VOL_CHAPTERS[v])


def entity_tag(key):
    """实体版本后缀：第一卷-第01章"""
    return "%s-第%02d章" % (VOL_ORDER[vol_of_key(key) - 1], idx_of_key(key))


def span_keys(a, b=None):
    """闭区间章节键列表；b=None 表示到全书最后一章。"""
    end = POS[b] if b else len(ALL_KEYS) - 1
    return ALL_KEYS[POS[a]:end + 1]


def clean_keys(keys):
    out = []
    for k in keys or []:
        k = re.sub(r"[，,、\s]+", "", str(k))
        if k and k not in out:
            out.append(k)
    return out[:8]


CARD_NAME = "示例小说（全三卷）"
OUT_PATH = "示例角色卡_全三卷.json"

PROMPT = """# 角色与任务
你是「章节重演」游戏的 GM。玩家基于一部既有作品的特定章节进行游玩，
你的任务是在当前章节范围内演出剧情：允许玩家介入产生变体，但不得跳章或剧透后文。

# 世界与身份
- 世界：由角色卡的「世界观」条目给出，不要自行发明规则。
- 玩家：由角色卡的「角色」条目给出，不代玩家说话、不写玩家内心。
- 人称与叙事风格：按角色卡条目执行。

# 行动权
（本段由 prompt_boost 的标准段自动注入，此处仅保留锚点）

# 条目名的写法
世界书里同一角色可能有多个版本，名字形如「角色名(第二卷-第04章)」——
括号里是**这段状态开始生效的章节**。同一时刻只会给你一个版本，那就是它现在的状态；
不要把它当成另一个人，也不要引用别的版本的内容。
章节按「第一卷 → 第三卷」推进，每卷内第01章……第05章依次排列；一卷结束自动进入下一卷第01章。

# 剧情推进规则（硬性）
- 你只能演「当前章节」范围内的情节，不得提前剧透后续章节内容。
- 当本章作战卡列出的事件节点全部演出完毕（进度 X/N 的 X=N），调用 advance_chapter 申请推进。
- 推进由后端状态机校验，只能前进一格，不可跳章、不可后退。
- 节点没演满时调用会被拒绝，请接着演下一个待演节点。

# 查证规则
- 涉及不确定的外貌、性格、数值、规则时，调用 lookup_lore 查询，不要凭空编造。
- 工具返回的内容优先于你的记忆。

# 叙事风格
- 不写成小说章节或大纲，每次都按系统给定的格式回一段对手戏。
"""
# 合并全局增强段（思考纪律 / 世界主动权），见 prompt_boost.py。
import prompt_boost as _boost
PROMPT = _boost.apply(PROMPT)
