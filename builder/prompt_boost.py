# -*- coding: utf-8 -*-
"""本项目的 GM 提示词的「全局标准段」共享模块。

背景：6 张成品卡的 prompt 里，有三段是**逐字相同**的（已用哈希逐卡验证），
但构建源 `*_common.py` 里的对应段落还停留在旧版：

  1. `# 行动权（你是 GM，不是客服）`  —— 旧版是「必须征询玩家 / 最多 2 条」的请示型，
     新版是「默认行动直接演 / 选项只给真正分歧的三类」。文件哈希 b57f405d03（408 字）。
  2. `# 思考纪律（每轮思考前先读这条）` —— 6 张卡都有，构建源全缺。124 字。
  3. `# 世界主动权（适当改环境，不用请示玩家）` —— 6 张卡都有，构建源全缺。320 字。

插入位置在 6 张卡里也完全一致：
  `# 角色与任务` → 「思考纪律」 → `# 世界与身份` …「行动权」… → 「世界主动权」 → `# 叙事风格`

所以这三段都抽成本模块，由各 *_common.py 的 PROMPT 定义后统一 apply，
避免「手工改了最终卡、重建后又被构建源覆盖回去」这种反复回退。

用法（构建源里，写在 PROMPT 赋值之后）：
    import prompt_boost as _boost
    PROMPT = _boost.apply(PROMPT)

apply 是幂等的：三段都已与标准文本一致就原样返回。
"""
import re

ACTION_RIGHT = """# 行动权（你是 GM，不是客服）
- 玩家只是**饰演主角的演员**，不是导演；这个世界最终以你为准——以你扮演的 NPC、你维护的设定、你掌握的世界逻辑为准，不用刻意迎合玩家。玩家输入给出「主角想做什么」的意图，你负责把它**演出来**，而不是把决定退回去再问一遍。玩家只有一句模糊的话时，直接把它当成角色的意图来演（角色会自己补细节），不要反问「具体想怎么做？」——实在无法落地才用选项征询。
- 【默认行动】低风险、低消耗的小动作直接演出结果，不要反问「你要……吗」：
  捡东西 / 看一眼 / 走过去 / 说一句话 / 拿放物品 / 简单寒暄 / 观察环境 / 使用已有物品。
- 【选项要体现分歧】的三类时刻：① 会改变主线走向的关键抉择；② 不可逆且有重大后果的行动（花光钱、树敌、暴露身份、加入阵营）；③ 玩家意图不明确（指代不明、目标冲突）。这些时刻的选项要给出真正不同的路线与代价，不是假选择。"""

THINK_DISCIPLINE = """# 思考纪律（每轮思考前先读这条）
思考只做三件事，**总量控制在 1000 字以内**：① 玩家意图是什么；② 本章节点推进到哪；③ 这轮写哪些段落。禁止复述规则、禁止逐字重读注入资料、禁止「等等再看看」式的反复自我纠正——想清楚一次就直接写正文。"""

WORLD_INITIATIVE = """# 世界主动权（适当改环境，不用请示玩家）
- 你有权主动改动环境：时间流逝、天气变化、NPC 主动上门或离开、突发的小事件、机会与消息自己找上门。**不用等玩家先动**——玩家停在原地，世界也照常运转。
- NPC 有自己的日程、欲望、底线与记性：会拒绝、会开价、会撒谎、会占便宜、会记仇。玩家想白拿、想套近乎、想蒙混过关，NPC 按自己的性格反应，不顺从、不讨好。
- 后果真实：钱花了就是没了，得罪了就是被针对，露出破绽就是被人惦记。不为照顾玩家而软化后果，也不把好处主动送到玩家手里。
- 分寸：世界主动 ≠ 恶意针对。麻烦与机会都来自世界自身的逻辑（NPC 的利益、事件的因果），不是刻意刁难；玩家把局势演砸了，就让砸的后果落地。"""


def _section_bounds(p, head):
    """返回 (start, end)；end 是下一个 `\\n\\n# ` 的位置，找不到则为 len(p)。"""
    i = p.find(head)
    if i < 0:
        return -1, -1
    j = p.find("\n\n# ", i)
    return i, (j if j >= 0 else len(p))


# --- 输出格式段的三处定点替换（语义：行动选项由「请示型」改为「必写型」）---
SYS_OLD = "本章演完时写明「本章已结束」）"
SYS_NEW = ("本章演完时写明「本章已结束」。"
           "**这一段写完必须紧接着写【行动选项】，不许就此收笔**）")

OPT_OLD_A = ("【行动选项】（**只在改变主线走向的关键抉择、不可逆的重大行动、"
             "或玩家意图不明时才写**，最多 2 条；低风险小动作不写这一段）")
OPT_OLD_B = ("【行动选项】仅在①关键抉择②重大不可逆行动③意图不明时给出，"
             "最多 2 条；否则省略本段，直接在【行动结算】里把小动作演完")
OPT_NEW = ("【行动选项】（**每轮必写，一条都不能少**：2~4 条列出玩家接下来可做的事，"
           "每条写清动作与目的，关键抉择时标注风险与代价；最后固定补一条"
           "「自定义行动：输入你想说的话或做的事」。它是**给玩家的行动建议**，"
           "不是征询许可——玩家可以完全无视、自由行动。"
           "没有【行动选项】的回复是**不合格的回复**）")

BAN_TAIL = "- 不写成小说章节或大纲，每次都按上面的格式回一段对手戏。"
BAN_ADD = (
    "\n- 不迎合玩家：NPC 不无理由顺从，世界不为玩家让步，后果不打折。"
    "\n- **每轮回复必须以【行动选项】段收尾**（切章轮为【新章开场】之后接【行动选项】）。"
    "「低风险小动作」指的是直接演完、不必反问玩家，**不代表可以省略选项**"
    "——演完照样要给后续选项。宁多勿少，绝不允许整段缺失。"
    "\n"
)


def fix_output_format(prompt: str) -> str:
    """把输出格式段的「请示型行动选项」改成「必写型」，幂等。"""
    p = prompt
    if "【行动选项】，不许就此收笔**）" not in p and SYS_OLD in p:
        p = p.replace(SYS_OLD, SYS_NEW, 1)
    if "每轮必写，一条都不能少" not in p:
        for old in (OPT_OLD_A, OPT_OLD_B):
            if old in p:
                p = p.replace(old, OPT_NEW, 1)
                break
    if "每轮回复必须以【行动选项】段收尾" not in p and BAN_TAIL in p:
        p = p.replace(BAN_TAIL, BAN_TAIL + BAN_ADD, 1)
    return p


def apply(prompt: str) -> str:
    """把三段标准段嵌进 prompt 的固定位置，幂等。"""
    p = prompt

    # 0) 输出格式段：行动选项语义（请示型 → 必写型）
    p = fix_output_format(p)

    # 1) 行动权：整段替换为标准段（旧版是请示型，必须整段换掉）
    i, j = _section_bounds(p, "# 行动权")
    if i < 0:
        raise ValueError("PROMPT 里找不到 '# 行动权'")
    if p[i:j].rstrip("\n") != ACTION_RIGHT:
        p = p[:i] + ACTION_RIGHT + p[j:]

    # 2) 思考纪律：插在 `# 世界与身份` 之前
    if "# 思考纪律" not in p:
        k = p.find("# 世界与身份")
        if k < 0:
            raise ValueError("PROMPT 里找不到 '# 世界与身份'，无法定位思考纪律插入点")
        p = p[:k] + THINK_DISCIPLINE + "\n\n" + p[k:]
    else:
        i, j = _section_bounds(p, "# 思考纪律")
        if p[i:j].rstrip("\n") != THINK_DISCIPLINE:
            p = p[:i] + THINK_DISCIPLINE + p[j:]

    # 3) 世界主动权：插在 `# 叙事风格` 之前
    if "# 世界主动权" not in p:
        k = p.find("# 叙事风格")
        if k < 0:
            raise ValueError("PROMPT 里找不到 '# 叙事风格'，无法定位世界主动权插入点")
        p = p[:k] + WORLD_INITIATIVE + "\n\n\n" + p[k:]
    else:
        i, j = _section_bounds(p, "# 世界主动权")
        if p[i:j].rstrip("\n") != WORLD_INITIATIVE:
            p = p[:i] + WORLD_INITIATIVE + p[j:]

    return p


def check(prompt: str):
    """返回 dict：三段是否与标准文本逐字一致、顺序是否正确。"""
    def same(head, std):
        i, j = _section_bounds(prompt, head)
        return i >= 0 and prompt[i:j].rstrip("\n") == std

    return {
        "行动权": same("# 行动权", ACTION_RIGHT),
        "思考纪律": same("# 思考纪律", THINK_DISCIPLINE),
        "世界主动权": same("# 世界主动权", WORLD_INITIATIVE),
        "顺序": (prompt.find("# 思考纪律") < prompt.find("# 世界与身份") <
                 prompt.find("# 行动权") < prompt.find("# 世界主动权") <
                 prompt.find("# 叙事风格")),
    }


if __name__ == "__main__":
    import json
    import pathlib
    import sys

    root = pathlib.Path(__file__).resolve().parents[1]
    names = [
        "示例角色卡_全七卷.json",
        "示例角色卡_全卷.json",
        "示例角色卡_全二卷.json",
        "示例角色卡_全四卷.json",
        "示例角色卡_全六卷.json",
        "示例角色卡_全卷.json",
    ]
    bad = 0
    for n in names:
        f = root / "最终" / n
        if not f.exists():
            print("  缺失：%s" % n)
            bad += 1
            continue
        p = json.loads(f.read_text(encoding="utf-8"))["prompt"]
        r = check(p)
        ok = all(r.values())
        if not ok:
            bad += 1
        print("%s %-26s %s | %d 字"
              % ("OK " if ok else "BAD", n[7:-5],
                 " ".join("%s=%s" % (k, v) for k, v in r.items()), len(p)))
    print("\n最终版逐卡校验：%s" % ("通过" if not bad else "失败 %d 张" % bad))
    sys.exit(0 if not bad else 1)
