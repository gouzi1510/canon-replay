"""剧情章节状态机：确定性闸门 + 节点计数 + 持久化。

和事件分家后的剧情（即将经历的章节）需要一个「读到哪了」的状态：
当前章节是哪章、距离下一章的进度走到百分之多少、哪些章已经完成（打勾）。

（YYYY-MM-DD 移除「评估进度」：原先这里挂了一条 langgraph 流水线
（START → assess → END），让模型通读最近对话、语感判定完成度。事件
节点化之后推进判据只剩一个——**本章时间线节点演满**，进度由
report_nodes_progress 逐轮落盘，再让模型评一遍只会制造第二套真相。
run_assessment / _assess_node / PlotState 等评估机器件整体删除，
POST /api/worldbook/plot/assess 接口同时下线。）

留下的三件套：
1. `_apply_transition`：全项目唯一能改 current/done 的确定性闸门
   （done 只增不减、current 只前进一格、不许跳章后退）；
2. `request_advance`：闸门的操作面——聊天 advance_chapter 工具、
   「图」里的推进按钮、自动推进兜底，全部走它；
3. 节点计数：解析 GM 每轮报的「本章进度：X/N」落盘成 nodes_done，
   演满即触发自动推进；停滞轮数驱动注入侧压力阶梯与幕后应验。

（YYYY-MM-DD 新增 nodes_locked 节点锁：图谱顶部开关，True = 冻结当前
事件的节点推进——报数不落盘、应验停摆、自动与手动切章全挡，聊天照常。
下方四处统一检查：request_advance / report_nodes_progress / fulfill_round
/ note_round，确保没有哪条路径能绕过锁偷偷把节点往前推。）
"""

from __future__ import annotations

import logging
import re
import time

from worldbook import store

logger = logging.getLogger("canon-replay.worldbook.plot")


def plot_chapters(entries: list[dict]) -> list[dict]:
    """剧情条目 → 有序**主线**章节大纲（title/brief/done）。

    支线（parent 非空）挂在所属主线之下，不单独占一个进度节点：
    否则推进闸门会把一条外传也当成「下一章」，进度判定全乱。
    """
    st = store.plot_state()
    done = set(st.get("done") or [])
    ordered = sorted(
        (e for e in entries
         if e.get("category") == "剧情" and not str(e.get("parent") or "").strip()),
        key=lambda e: (e.get("order", 100), e["uid"]),
    )
    return [
        {
            "title": str(e.get("title") or ""),
            "brief": str(e.get("brief") or ""),
            "done": str(e.get("title") or "") in done,
        }
        for e in ordered
        if str(e.get("title") or "")
    ]


def _next_title(current: str, titles: list[str], done: set[str]) -> str:
    """current 之后的第一个未完成章节；没有则返回空串（已到末尾）。"""
    started = False
    for t in titles:
        if t == current:
            started = True
            continue
        if started and t not in done:
            return t
    return ""


def _apply_transition(st: dict, chapters: list[dict], mark_done: list[str], *, advance: bool) -> dict:
    """剧情状态机的**确定性闸门**：本函数之外没有任何代码能直接改 current/done。

    - done 只增不减：mark_done 并入有效章节名；
    - current 只能在「保持」或「前进一格」之间选，绝不允许跳章/后退；
    返回 {"current":..., "done":...}，由调用方写回 store。

    （YYYY-MM-DD 移除 pinned 锁定：节点化之后推进判据变成「节点演满」，
    自动推进本身就是可预期的节拍，不再需要"刹车"这个概念。）
    """
    titles = [c["title"] for c in chapters]
    valid = set(titles)
    done = list(st.get("done") or [])
    for t in mark_done:
        t = str(t or "").strip()
        if t in valid and t not in done:
            done.append(t)
    current = str(st.get("current") or (titles[0] if titles else ""))
    if current not in valid:
        current = next((t for t in titles if t not in set(done)), titles[0] if titles else "")
    new_current = current
    if advance:
        nxt = _next_title(current, titles, set(done))
        if nxt:
            new_current = nxt
    return {"current": new_current, "done": done}


def request_advance(force: bool = False) -> dict:
    """聊天模型 advance_chapter 工具的后端：申请推进到下一章。

    模型判定「当前章核心节点完成」即调用本函数；经 _apply_transition 闸门
    只前进一格，返回更新后的 plot 状态。

    节点闸门（YYYY-MM-DD 审查补）：主节点没演满时拒绝推进，返回
    {"advanced": None, "error": 原因}——注入侧「节点演满才推进」只是
    提示词约束，GM 被时间线走向带跑、或迁移期旧计数钳成假满值时，
    都可能提前申请切章；确定性闸门把这条堵死。force=True 是玩家
    手动「推进到下一章」按钮的显式越权（注入规则本就允许玩家主动
    离开本章），GM 的各条路径一律不带 force。

    节点锁（YYYY-MM-DD）：nodes_locked=True 时连 force 也拒绝——「锁住当前
    事件」是最高优先级的暂停，玩家想走得先手动解锁。
    """
    chapters = plot_chapters(store.load_entries())
    if not chapters:
        raise ValueError("世界书里还没有「剧情」章节，先用剧情条目录入各章")
    st = store.plot_state()
    # 节点锁（YYYY-MM-DD）：「锁住当前事件」优先于一切推进——包括玩家
    # 手动按钮的 force。锁住的语义就是「停在这一幕」，此时越权推进等于
    # 把锁架空。返回 error 让调用方（工具/按钮）拿到明确原因去提示先解锁。
    if st.get("nodes_locked"):
        return {
            "current": str(st.get("current") or ""),
            "advanced": None,
            "at_end": False,
            "just_completed": [],
            "error": "当前事件已锁定，节点停止推进。请先解除锁定（图谱顶部🔒）再推进章节。",
        }
    if not force:
        try:
            plan = _chapter_plan()
            nodes = plan.get("nodes") or []
            if nodes:
                basis = str(st.get("nodes_basis") or "") or "timeline"
                # 与注入侧同判：口径不符（迁移期）旧计数作废按 0 算，
                # 否则 10/11 钳到 7 分母 = 假「7/7 全演完」，闸门形同虚设
                done = 0 if basis != (plan.get("node_mode") or "timeline") else int(st.get("nodes_done") or 0)
                if done < len(nodes):
                    unit = "场" if plan.get("node_mode") == "cards" else "个节点"
                    reason = (
                        f"本章事件节点还没演完（{done}/{len(nodes)} {unit}），不能推进。"
                        f"请接着演第 {done + 1} 个节点，全部演完后再调用 advance_chapter。"
                    )
                    logger.info("推进被节点闸门拦下：%s/%s", done, len(nodes))
                    return {
                        "current": str(st.get("current") or ""),
                        "advanced": None,
                        "at_end": False,
                        "just_completed": [],
                        "error": reason,
                    }
        except Exception as exc:  # noqa: BLE001 — 闸门异常放行，维持旧行为
            logger.warning("推进闸门检查异常（放行）：%s", exc)
    current = st.get("current") or chapters[0]["title"]
    if current not in {c["title"] for c in chapters}:
        current = next(
            (c["title"] for c in chapters if c["title"] not in set(st.get("done") or [])),
            chapters[0]["title"],
        )
    applied = _apply_transition(st, chapters, mark_done=[current], advance=True)
    advanced = applied["current"] != current
    # 没动只可能是「已到末尾」。
    titles = [c["title"] for c in chapters]
    has_next = any(t not in set(applied["done"]) for t in titles if t != applied["current"])
    at_end = (not advanced) and (not has_next)
    merged = store.set_plot_state({
        "current": applied["current"],
        "done": applied["done"],
        "progress": 0,
        # 切到新章 → 节点计数归零，新章从头数；nodes_chapter 同步刷新
        "nodes_done": 0 if advanced else int(st.get("nodes_done") or 0),
        "nodes_chapter": applied["current"],
        # 换章即新局，停滞计数归零（旧章攒下的空转轮数不该催办新章）
        "stall_rounds": 0 if advanced else int(st.get("stall_rounds") or 0),
        "fulfilled": "" if advanced else str(st.get("fulfilled") or ""),
        "assessed_at": time.strftime("%Y-%m-%d %H:%M"),
    })
    merged["advanced"] = applied["current"] if advanced else None
    merged["at_end"] = at_end
    merged["just_completed"] = [current] if advanced else []
    logger.info(
        "advance_chapter：%s → %s%s",
        current,
        applied["current"],
        "（已到末尾）" if at_end else "",
    )
    return merged


# ─────────────────── 节点计数：把「演完了吗」变成可数事实 ───────────────────
#
# 推进判据不能靠模型的语感——它演到 8/10 也可能觉得「差不多了」就推进，
# 或者演完 10 个还恋战不出戏。这里让 GM 每轮在【系统提示】里报一次
# 「本章进度：X/N」（N 由作战卡给出），后端解析后落盘成 nodes_done，
# 下一轮再把「已演完 X 个、还差 N-X 个」喂回给模型。
#
# 注意：nodes_done **只作参考锚点**，不参与推进决策——
# 推进永远是模型调 advance_chapter 工具，后端只做闸门。

# GM 输出里的进度写法：`本章进度：3/14`；退化匹配 `进度：3/14`。
# 冒号可有可无——模型常写成「本章进度 5/14」，要求必须带冒号会漏掉一大半。
# 冒号与数字之间还可能夹着「已演完」这类词——GM 常直接照抄注入里
# 「本章进度：已演完 9/13 个节点」的句式，卡死「只许跟冒号」就永远解析
# 不到，进度看起来「不会自己推进」其实是根本没落盘（YYYY-MM-DD 实测）。
_PROGRESS_RES = (
    re.compile(r"本章进度[^0-9\n]{0,8}(\d+)\s*/\s*(\d+)"),
    re.compile(r"进度[^0-9\n]{0,8}(\d+)\s*/\s*(\d+)"),
)


def parse_nodes_progress(text: str) -> tuple[int, int] | None:
    """从 GM 输出里解析「X/N」形式的节点进度。

    返回 (已演完, 总数)；解析不到返回 None。
    先找「本章进度」（更明确），再退回「进度」（可能命中状态面板那行）。
    """
    s = str(text or "")
    for rx in _PROGRESS_RES:
        m = rx.search(s)
        if not m:
            continue
        try:
            done = max(0, int(m.group(1)))
            total = max(0, int(m.group(2)))
        except (TypeError, ValueError):
            continue
        if total <= 0:
            continue
        # 上限保护：模型偶尔会写 15/14
        return min(done, total), total
    return None


def _chapter_plan() -> dict:
    """当前章的作战卡（已套用「事件卡=主节点」口径，YYYY-MM-DD）。"""
    from worldbook import engine

    entries = store.load_entries()
    return engine.parse_chapter_plan(engine.current_chapter_entry(entries), entries)


def _real_nodes_len() -> int:
    """当前章主节点的真实数量（卡口径=场数，时间线口径=节点数）；
    拿不到（无章/解析失败）返回 0。"""
    try:
        return len(_chapter_plan().get("nodes") or [])
    except Exception:  # noqa: BLE001 — 校验不了就放行，不拖累落盘
        return 0


def report_nodes_progress(text: str) -> tuple[int, int] | None:
    """解析 GM 输出并把节点进度落盘。返回 (已演完, 总数)，解析不到返回 None。

    同步维护 stall_rounds（停滞计数）：本轮节点数没涨 → +1，涨了 → 归零。
    注入侧（engine.story_state_block）据此对「连续兜圈不演事件」发硬催办。

    落盘的分母校验：GM 的「本章进度：X/N」里 N 是从注入的作战卡抄的
    （卡上明写「共 N 个节点」），所以正常情况下 N 必等于本章时间线真实
    节点数。对不上 = 这份报告是**上一章的旧进度**（切章当轮 GM 常还带着
    旧章的 13/13 收尾）或模型自己编的数——忽略它，绝不落盘。否则旧章的
    满值会灌进刚归零的新章计数，注入显示「还差 0 个」，诱导误跳章。
    （真实节点数拿不到时不校验，维持旧行为。）
    """
    # 节点锁（YYYY-MM-DD）：锁住当前事件 = GM 报数也不落盘，计数冻结在
    # 当前值。聊天照常进行，只是节点不再往前走、也不会触发本轮进度横条变化。
    if store.plot_state().get("nodes_locked"):
        logger.info("节点已锁定，本轮进度报告不落盘")
        return None
    parsed = parse_nodes_progress(text)
    if not parsed:
        return None
    done, total = parsed
    # 一次解析同时拿真实节点数与口径（原先 _real_nodes_len + mode 各调
    # 一次 _chapter_plan，同一轮重复解析整章作战卡两遍）
    try:
        plan = _chapter_plan()
        real_total = len(plan.get("nodes") or [])
        mode = plan.get("node_mode") or "timeline"
    except Exception:  # noqa: BLE001 — 解析失败：分母不校验、口径按旧行为
        real_total = 0
        mode = str(store.plot_state().get("nodes_basis") or "") or "timeline"
    if real_total and total != real_total:
        logger.info(
            "节点进度报告分母不符（报 %s/%s，本章实际 %s 个节点），忽略本轮报告",
            done, total, real_total,
        )
        return None
    st = store.plot_state()
    cur = int(st.get("nodes_done") or 0)
    cur_chapter = str(st.get("current") or "").strip()
    nodes_chapter = str(st.get("nodes_chapter") or "").strip()
    # 口径迁移（YYYY-MM-DD 事件卡化）：计数从「时间线节点」改成「事件卡场」
    # 之后，旧 nodes_done 是别的口径攒出来的数（11 分之 5 对 7 分之 ? 没有
    # 意义），和换章同规则作废重数。nodes_basis 为空按 "timeline" 理解
    # （卡化之前只有这一种口径）——旧数据首次落到卡口径即触发迁移。
    effective_basis = str(st.get("nodes_basis") or "") or "timeline"
    basis_switched = effective_basis != mode
    if basis_switched:
        logger.info(
            "节点口径迁移：%s → %s，旧计数 %s 作废",
            effective_basis, mode, cur,
        )
    # 「只增不减」只在**同一章内**成立。章节换了（手动换章/恢复存档/
    # 评估推进等任何路径），旧计数就是别的章攒下来的，必须作废——
    # 否则新章报 3/15 会被旧章攒下的 15 顶回去，面板卡死在 15/15。
    # 归属章缺失（升级前的旧数据）同样视为不匹配：旧计数没有章节背书，
    # 不可信——宁可让计数从本轮报告重新爬，也不能让 15/15 永远卡死。
    switched = (bool(cur_chapter) and cur_chapter != nodes_chapter) or basis_switched
    if switched:
        new_done = done
    else:
        # 同章内模型偶尔漏报或报错数，计数倒退会让「还差几个」忽大忽小
        new_done = max(cur, done)
    # ── 节点锚点核验（YYYY-MM-DD 节点化）：声称「演完了第 cur+1~new_done
    # 个节点」，正文必须命中每个被声称节点至少一个锚点词。GM 对压力阶梯
    # 的合法反抗是「嘴炮跳格」——没演却报完成；核验把这条堵死：谎报整份
    # 作废（当作没报处理——不涨计数、不加停滞？不，谎报比不报更糟，
    # 停滞照加，逼它下一轮面对更硬的指令）。无锚点/拿不到计划一律放行。
    if new_done > cur and not switched:
        try:
            from worldbook import engine

            if not engine.verify_progress_claim(cur, new_done, text):
                logger.info("谎报进度：第 %s~%s 节点未命中锚点，本报告作废", cur + 1, new_done)
                new_done = cur
        except Exception as exc:  # noqa: BLE001 — 核验异常按放行处理
            logger.warning("锚点核验异常（放行）：%s", exc)
    progressed = new_done > cur or switched
    patch: dict = {}
    if new_done != cur or switched:
        patch["nodes_done"] = new_done
        if cur_chapter:
            patch["nodes_chapter"] = cur_chapter
    # 口径标记始终落盘（首次判定时写入，之后与实际一致）
    if st.get("nodes_basis") != mode:
        patch["nodes_basis"] = mode
    patch["stall_rounds"] = 0 if progressed else int(st.get("stall_rounds") or 0) + 1
    if progressed:
        patch["fulfilled"] = ""  # 真演起来了，幕后应验块使命完成
    # 「距下一章 %」跟着节点数走：以前只有手动「评估进度」才更新 progress，
    # 聊天中设置页的横条永远停在旧值，看起来就是「进度不会自己推进」。
    # 封顶 95——100% 意味着「该进下一章了」，那是推进/评估的专属信号，
    # 节点报满时留给 note_round 的自动推进去表达。
    if total > 0:
        patch["progress"] = min(95, round(new_done / total * 100))
    store.set_plot_state(patch)
    return new_done, total


def fulfill_round() -> str | None:
    """停滞到顶后的「幕后应验」：后端代记下一个节点已在幕后发生。

    nodes_done +1、节点文本写入 fulfilled、停滞归零（给 GM 一个新窗口
    去演后果——它继续摆烂就再攒 5 轮应验下一个，事件被稳定推着走）。
    返回被应验的节点文本；没有可应验的节点返回 None。

    事件卡口径下摘要带〔场面N〕标签——应验的是「那场戏」，不是意向句。
    """
    # 节点锁：锁住时幕后应验停摆——否则 GM 摆烂照样被代记下一节点，
    # 「锁住当前事件」就形同虚设（锁的是推进本身，不是某一条路径）。
    if store.plot_state().get("nodes_locked"):
        return None
    try:
        from worldbook import engine

        st = store.plot_state()
        plan = _chapter_plan()
        nodes = plan.get("nodes") or []
        # 与注入侧同判：口径迁移期旧计数作废按 0 算——否则旧口径攒的
        # 10 会直接应验「第 11 场」（钳到 7 = 末场），而注入侧呈现 0/7，
        # GM 收到「已应验末场」却从第 1 场演起，两套事实打架
        _basis = str(st.get("nodes_basis") or "") or "timeline"
        _done = 0 if _basis != (plan.get("node_mode") or "timeline") else int(st.get("nodes_done") or 0)
        idx = max(0, min(_done, len(nodes)))
        if idx >= len(nodes):
            return None
        node = nodes[idx]
        text = str(node.get("text") or "").strip()
        if not text:
            return None
        summary = engine._node_label(node)
        if len(summary) > 60:
            summary = summary[:60] + "……"
        total = len(nodes)
        # 应验 = 系统按当前口径代演一场，计数同时背书当前口径——
        # 迁移期应验后 basis 仍留旧值的话，注入侧继续按 0 呈现，
        # 刚应验的进度下一轮就「凭空消失」
        store.set_plot_state({
            "nodes_done": idx + 1,
            "nodes_chapter": str(st.get("current") or ""),
            "nodes_basis": plan.get("node_mode") or "timeline",
            "fulfilled": summary,
            "stall_rounds": 0,
            "progress": min(95, round((idx + 1) / total * 100)) if total else 0,
        })
        logger.info("幕后应验：第 %s/%s 个节点已代演（%s）", idx + 1, total, summary)
        return summary
    except Exception as exc:  # noqa: BLE001 — 应验失败不该毁掉这轮
        logger.warning("幕后应验失败：%s", exc)
        return None


def note_round(reply: str, allow_advance: bool = True) -> dict:
    """每轮聊天结束后调用：节点进度落盘 + 停滞计数 + 自动推进兜底。

    返回 {"reported": (done,total)|None, "advanced": 新章标题|None, "card": 新章作战卡}。

    allow_advance=False 时只做落盘与停滞计数，不自动推进——用于本轮已经
    走过推进路径（伪工具调用兜底 / 真工具调用）的情况，防一章跳两格。

    自动推进是「模型忘了调 advance_chapter」的确定性兜底：GM 报的**分母与本章
    时间线真实节点数一致**、且**已演完数达到总数**时，后端直接走
    request_advance（闸门不变，仍只前进一格）。
    分母校验防的是模型自己编一个 X/N——它对着一章 13 个节点写 5/5 也能凑巧
    「演完」，只认报上来的分母会误切章。

    幕后应验（YYYY-MM-DD 节点化）：停滞到顶——软任务、催办、陈述式
    强制触发三级指令都压不住——后端直接代记「下一个节点已在幕后发生」：
    nodes_done +1、节点文本写入 fulfilled，下一轮注入【幕后应验】事实块，
    GM 从后果写起。事件一定发生，只是由谁来写。
    「到顶」的轮数随事件忠诚度提前（YYYY-MM-DD）：0 档 5 轮（原样），
    10 档 2 轮——忠诚度越高，跑偏的窗口越短。
    """
    # 节点锁（YYYY-MM-DD）：锁住时这一轮聊天照常结束，但节点链路整体停摆——
    # 不解析报数、不攒停滞、不应验、不自动推进，原样返回。这样锁是「冻结」
    # 而不是「只挡某一条路」：GM 继续演戏，节点数停在锁的那一刻。
    if store.plot_state().get("nodes_locked"):
        logger.info("节点已锁定，本轮不落节点进度/不应验/不推进")
        return {"reported": None, "advanced": None, "card": "", "locked": True}
    from worldbook import engine

    _fulfill_at = engine.pacing_thresholds()[2]
    reported = report_nodes_progress(reply)
    if reported is None:
        # GM 整轮没报进度 = 空转一轮，停滞计数照加（连续两轮 → 注入侧硬催办）
        st = store.plot_state()
        new_stall = int(st.get("stall_rounds") or 0) + 1
        store.set_plot_state({"stall_rounds": new_stall})
        if new_stall >= _fulfill_at and allow_advance:
            fulfill_round()
        return {"reported": None, "advanced": None, "card": ""}
    done, total = reported
    st = store.plot_state()
    if not allow_advance:
        return {"reported": reported, "advanced": None, "card": ""}
    # 报而不进（谎报被打回、或原样重复旧进度）攒到阈值 → 幕后应验。
    if int(st.get("stall_rounds") or 0) >= _fulfill_at:
        fulfill_round()
    # 自动推进的**分母硬校验**：报上来的总数必须等于本章主节点真实数量
    # （卡口径=场数），且已演完数达到总数，才敢代为切章。防的是模型自己
    # 编 X/N——对着一章 13 个节点写 5/5 也凑巧「done>=total」，只认报告
    # 分母就会误跳章。
    real_total = _real_nodes_len()
    if done >= total and (not real_total or total == real_total):
        try:
            # force=True：走到这里的前提是 done>=total 且分母硬校验通过，
            # 节点闸门不该拦自己人（否则口径迁移当轮报满会被误拒）。
            result = request_advance(force=True)
        except Exception as exc:  # noqa: BLE001 — 推进失败不该毁掉这轮
            logger.warning("自动推进兜底失败：%s", exc)
            return {"reported": reported, "advanced": None, "card": ""}
        adv = result.get("advanced")
        if adv:
            card = ""
            try:
                card = engine.chapter_plan_block(adv)
            except Exception as exc:  # noqa: BLE001 — 拿不到卡不该让推进作废
                logger.warning("自动推进兜底：取新章作战卡失败 %s", exc)
            logger.info("节点全部演完（%s/%s），自动推进到 %s", done, total, adv)
            return {"reported": reported, "advanced": adv, "card": card}
    return {"reported": reported, "advanced": None, "card": ""}


def build_advance_tool():
    """造「推进章节」工具给聊天模型调用。模型判定当前章完成即可调用，
    后端走确定性闸门只前进一格。

    返回值里带**新章的作战卡**（目标 + 事件时间线节点 + 事件卡名单）：
    工具返回是模型上下文里权重最高的位置之一，模型当轮就能拿到新章要演什么，
    不用等下一轮注入——否则会出现「切章了但本轮上下文还是旧章」的硬切感。
    """
    from langchain_core.tools import tool

    @tool
    def advance_chapter() -> str:
        """当【当前章节】作战卡里列出的事件节点**全部演出完毕**（本章进度 X/N 的 X=N）时调用。
        这会申请推进到下一章（由剧情状态机校验，只能前进一格，不可跳章、不可后退）。
        剧情时间线只是走向参考、不计数——推进判据只看事件节点清单。
        节点没演满时调用会被系统拒绝，请接着演下一个待演节点，不要提前调用。

        调用成功后，返回内容里会带上**新章节的作战卡**（本章目标、事件时间线节点、
        本章事件卡名单、本章随身剧本）。请接着演新章节的第一幕：先把上一章收尾（【上一章收束】），
        再进入新章（【新章开场】），两段之间要有承接，不要硬切。随身剧本里已给了
        场景与台词参考，直接照着演或改写，不要再查工具。"""
        try:
            result = request_advance()
        except ValueError as exc:
            return str(exc)
        if result.get("at_end"):
            return "已经是最后一章，没有可推进的下一章了。"
        if result.get("advanced"):
            new_title = result["advanced"]
            head = f"已推进到下一章：{new_title}请继续演出新章节的情节。"
            # 把新章作战卡带上：模型当轮就能接着演，不用等下一轮注入
            card = ""
            try:
                from worldbook import engine

                card = engine.chapter_plan_block(new_title)
            except Exception as exc:  # noqa: BLE001 — 拿不到卡不该让推进失败
                logger.warning("取新章作战卡失败：%s", exc)
            if card:
                return (
                    f"{head}\n\n"
                    "按下面的新章节信息接着演，输出里先写【上一章收束】再写【新章开场】：\n"
                    f"{card}"
                )
            return head
        # 闸门拒绝：把具体原因（还差几场、下一个演什么）带回给模型，
        # 比笼统的「未满足条件」更能让它接着演而不是反复试调用
        reason = str(result.get("error") or "").strip()
        return reason or f"当前章节「{result.get('current')}」未满足推进条件，仍留在当前章。"

    return advance_chapter
