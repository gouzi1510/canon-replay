"""网页聊天的流式回复。

从智能体 astream 里逐块取出「深度思考」与「正文」两类增量，编成 SSE 事件吐出去：
status（开场白与工具节点状态）/ reasoning / token / done / error。

工具节点跑起来时 token 会断流（耗时工具更是分钟级静默），所以工具调用前后各报一次
状态，否则前端只能对着「正在组织回答」干等，以为页面死了。
"""

import asyncio
import json
import logging
import re

from agent.builder import get_agent, build_agent_no_think
from memory.store import add_message, extend_last_assistant, get_messages
from web_api.core import cipher

logger = logging.getLogger("canon-replay.agent.streaming")

def _sse(event: str, data: dict) -> str:
    """拼一个 SSE 事件块。

    data 里不能带换行（JSON 里的 \\n 会被转义，没问题），
    这里统一用 \\n\\n 收尾，前端按空行切块。

    启用传输加密时，把整个 data 对象封成 ENC1: 字符串（外层仍是 event:/data:
    两行文本帧，事件名不加密——前端要先靠它识别 done/error）。前端 crypto.ts
    的 openObj 解封；未启用时保持原明文 JSON，兼容旧客户端。
    """
    if cipher.enabled():
        # 外层必须是合法 JSON，前端 dispatchBlock 才能先 JSON.parse；
        # 解出 __enc 后再走 Web Crypto 解密（见 src/crypto.ts openText）。
        payload = json.dumps({"__enc": cipher.seal_json(data)}, ensure_ascii=False)
    else:
        payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


def _message_to_plain(content) -> str:
    """把智能体返回的消息内容压成纯文本。

    LangChain 的 content 可能是 str，也可能是「内容块」列表
    （多模态模型会返回 [{type:'text',...}, ...]），两种都要处理。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        return "".join(parts)
    return str(content or "")


def _pick_content(message) -> str:
    """从一条消息里取出文本内容。

    message 正常是 LangChain 的 BaseMessage（有 .content 属性），
    但 astream 也可能给出 dict，两种形态都要兼容——
    直接写 message.content 遇到 dict 会抛 AttributeError，把整条流打断。
    """
    if isinstance(message, dict):
        return _message_to_plain(message.get("content"))
    return _message_to_plain(getattr(message, "content", message))


# LangChain 里 AI 消息的 type/role 取值（各版本命名略有差异，都列上）
_AI_ROLES = {"ai", "ai_message", "aimessage", "aimessagechunk", "assistant"}


def _worldbook_active() -> bool:
    """世界书总开关。关掉时整条 GM 体系（面板注入 / 行动选项兜底）停用。

    开关只管「跑团模式」：关了就是纯聊天，用户自定义人设说了算，不能再有
    【当前状态面板】、【行动选项】格式锚点或补生成的跑团选项。
    """
    try:
        from worldbook import store

        return bool(store.is_enabled())
    except Exception:  # noqa: BLE001 — 读开关失败不拖死聊天，按「未启用」处理
        return False


# ── 【行动选项】漏写兜底 ────────────────────────────────────────────
# 4.6B 小模型偶发整轮漏写【行动选项】（连格式锚点都堵不住的那种随机违规），
# 而选项是玩家操作入口，缺了就没法玩。提示词层面已到极限，这里做工程兜底：
# 本轮解析不出选项 → 用同一模型定向补一次「只生成选项段」的小请求。
_FB_OPTIONS_SYSTEM = (
    "你是跑团 GM 的行动选项生成器。只输出一个【行动选项】段，"
    "不要输出任何解释、前言或别的段落。"
)


async def _fallback_options(clean_reply: str) -> dict:
    """GM 漏写选项时的定向补生成。返回 parse_reply 解出的面板片段（含
    options / options_raw），失败返回空 dict——兜底失败不影响主回复。

    世界书关闭时直接返回空：这段硬编码的「你是跑团 GM 的行动选项生成器」
    不读 persona_override，纯聊天时补它等于凭空塞一套别人的提示词。
    """
    if not _worldbook_active():
        return {}
    try:
        from worldbook import panel as worldbook_panel

        tail = str(clean_reply or "").strip()[-800:]
        if not tail:
            return {}
        prompt = (
            "下面是 GM 本轮回复的结尾。请据此为玩家生成**下一轮**的行动选项。\n\n"
            f"{tail}\n\n"
            "【要求】\n"
            "1. 第一行就是【行动选项】，然后 2~4 条选项，最后加一条自定义行动；\n"
            "2. 每条格式严格照抄这个样子：\n"
            "1. **[八个子以内的标题]** 一句话描述该做什么。（策略：……；代价：……）\n"
            "3. 选项针对上面结尾时的局势给出下一步建议，不要照抄已经发生过的事；\n"
            "4. 除【行动选项】段以外一个字都不要输出。"
        )
        from model.bot_model import build_bot_model

        llm, _note = build_bot_model()
        resp = await llm.ainvoke([("system", _FB_OPTIONS_SYSTEM), ("user", prompt)])
        text = _message_to_plain(getattr(resp, "content", resp))
        fb_panel, _clean = worldbook_panel.parse_reply(text)
        if fb_panel.get("options"):
            logger.info(
                "选项兜底：GM 漏写【行动选项】，已补生成 %d 条",
                len(fb_panel["options"]),
            )
            return fb_panel
    except Exception as exc:  # noqa: BLE001 — 兜底失败不该影响主回复
        logger.warning("选项兜底失败：%s", exc)
    return {}


_REASONING_KEYS = ("reasoning_content", "reasoning")


def _pick_reasoning(message) -> str:
    """取出这条 AI 消息的「深度思考」文本。

    ChatOllama 在 reasoning=True（即 .env 的 THINK=true）时，会把模型的思考过程
    单独放进 additional_kwargs['reasoning_content']，正文里不含思考标签，
    所以只能从这里取——正文那条 content 是拿不到思考内容的。
    """
    if message is None:
        return ""
    if isinstance(message, dict):
        extra = message.get("additional_kwargs") or {}
    else:
        extra = getattr(message, "additional_kwargs", None) or {}
    if not isinstance(extra, dict):
        return ""
    for key in _REASONING_KEYS:
        value = extra.get(key)
        if value:
            return _message_to_plain(value)
    return ""


# GM 把工具调用写进正文时的各种写法（都是「假装调用」，不是真调用）：
#   advance_chapter() / advance_chapter() 工具 / 【调用 advance_chapter】
#   调用 advance_chapter / advance_chapter 工具 / advance_chapter 工具调用
_FAKE_TOOL_RES = (
    re.compile(r"advance_chapter\s*\(\s*\)"),
    re.compile(r"advance_chapter\s*工具"),
    re.compile(r"(?:调用|使用|执行)\s*advance_chapter"),
    re.compile(r"advance_chapter\s*函数"),
)


async def _repair_fake_tool_call(reply: str) -> tuple[str, bool]:
    """识别「把工具调用写进正文」的情况，替模型补上真实调用。

    返回 (处理后的回复, 本轮是否真的推进了章节)。调用方据此决定要不要
    再走 note_round 的自动推进兜底——两条路径同时开火会一章跳两格。

    小模型（尤其 4B~8B 的本地模型）有个稳定失效模式：它理解了
    「要调用 advance_chapter」，但没发出真正的 tool_call，而是把这行
    **当普通文字写进回复**——比如结尾一句「advance_chapter()」。
    章节因此永远不推进，而模型自己以为已经推进了，还会在
    【系统提示】里写「本章已结束」，把玩家骗得团团转。

    这里做两件事：
    1. 认出这类文本 → 真的去调一次 advance_chapter；
    2. 把模型写的那行伪调用**换成**工具返回的新章信息（作战卡 + 随身剧本），
       让 GM 当轮就能接着演新章——等价于方案三的「切章后当轮重算注入」，
       但由后端兜底，不依赖模型自己发对工具。

    没有这种文本、或推进失败（末章 / 条件未满足）时，原样返回 (reply, False)。
    """
    if not reply or "advance_chapter" not in reply:
        return reply, False
    if not any(rx.search(reply) for rx in _FAKE_TOOL_RES):
        return reply, False

    from worldbook import plot as worldbook_plot

    try:
        result = worldbook_plot.request_advance()
    except Exception as exc:  # noqa: BLE001 — 推进失败不该毁掉这轮回复
        logger.warning("假装工具调用：推进失败 %s", exc)
        return reply, False

    if not result.get("advanced"):
        # 推进被拒（末章 / 未满足条件）：把伪调用行换成拒绝原因，
        # 别让「advance_chapter()」这行裸奔给玩家看。
        reason = str(result.get("error") or "").strip()
        if result.get("at_end"):
            reason = "已经是最后一章，没有可推进的下一章了。"
        elif not reason:
            reason = "章节推进条件未满足，仍留在当前章。"
        return _strip_fake_calls(reply) + f"\n{reason}", False

    new_title = result["advanced"]
    card = ""
    try:
        from worldbook import engine as worldbook_engine

        card = worldbook_engine.chapter_plan_block(new_title)
    except Exception as exc:  # noqa: BLE001 — 拿不到卡不该让推进作废
        logger.warning("假装工具调用：取新章作战卡失败 %s", exc)

    tail = f"\n\n【新章开场】已推进到下一章：{new_title}\n"
    if card:
        tail += card + "\n"
    tail += "请接着演新章节的第一幕。"
    logger.info("兜底：模型把工具调用写进正文，已代为推进到 %s", new_title)
    return _strip_fake_calls(reply) + tail, True


def _strip_fake_calls(reply: str) -> str:
    """去掉正文里那行伪工具调用（连同它所在的独立行）。"""
    kept = []
    for ln in reply.splitlines():
        if any(rx.search(ln) for rx in _FAKE_TOOL_RES):
            continue
        kept.append(ln)
    return "\n".join(kept).strip()


async def stream_reply(
    session_id: str,
    question: str,
    image: tuple[str, str] | None = None,
    mode: str = "normal",
):
    """网页版流式对话：产出 (event, data) 供 SSE 逐条下发。

    事件：status（开场，接口层会跳过重复的那条）
          reasoning（模型的深度思考增量，THINK=false 时不会出现）
          token（正文增量）/ done / error

    image 是 (mime, base64) 二元组（接口层已验过格式与识图能力表），
    只发图不打字时 question 已由接口层补了默认提问语。

    mode="continue"（续写）：不把 question 当用户发言——往历史尾部
    追加一条内部续写指令让模型接着最后一条 assistant 往下写，生成完
    把增量**拼回那条 assistant**（不新增消息、不留内部指令在上下文里）。

    与 QQ 侧的差别只有两处：不带 QQ 号、不做图片下载转 file://，
    其余（人设、工具、记忆轮数）完全一致。
    """
    agent = get_agent()

    # 取出该会话的历史并追加本次提问。
    # 带图时用户消息升级成多模态内容块：v1 标准 image 块（base64 键），
    # langchain-ollama 与 langchain-openai 都认这套；source_type/data 是
    # v0 旧键，一并带上保平安（两个键同值，谁认哪个都一样）。
    history = await get_messages(session_id)
    if mode == "continue":
        if not history or history[-1][0] != "assistant":
            yield "error", {"message": "最后一条不是GM的回答，没法续写"}
            return
        # 内部指令只进这一次模型调用的上下文，绝不落记忆
        history.append(
            (
                "user",
                "（系统内部指令：请接着你上面最后一条回答，从中断处直接继续往下写。"
                "不要重复已有内容，不要重新开头，不要加任何说明，直接续写正文。）",
            )
        )
    else:
        if image:
            mime, b64 = image
            user_content: str | list = [
                {"type": "text", "text": question},
                {
                    "type": "image",
                    "source_type": "base64",
                    "data": b64,
                    "base64": b64,
                    "mime_type": mime,
                },
            ]
        else:
            user_content = question
        history.append(("user", user_content))

    # 世界书注入：启用条目的名字+简介拼成一段资料。**不能插成第二条
    # system**——Ollama 模型的 Jinja 模板要求 system 只能有一条且在最前，
    # 多一条直接 500「System message must be at the beginning」。
    # 所以并进本轮用户消息的正文前面；只进模型、不落记忆，出错不拖死聊天。
    #
    # 前缀 = 剧情硬锚点（当前章节/本章概要/推进规则）在前，世界书资料在后。
    # 硬锚点让模型始终清楚「站在剧情哪一步」并拥有一个被状态机校验的推进通道，
    # 是「模型不肯推进章节 / 手动切章没用」的根治手段；两段都并进同一前缀。
    #
    # 面板注释放最前：GM 的【状态面板】已从对话历史里抽走了，
    # 它得从别处知道「当前状态是什么」——否则每轮都要重新推断，
    # 或者干脆把面板重新写一遍（那是白烧 token）。
    # 世界书关闭 = 纯聊天：整段系统注入（面板 / 剧情作战卡 / 世界书条目）都不
    # 拼进玩家消息，旧面板与旧选项快照也就没机会继续把自定义人设拽回 GM 格式。
    wb_active = _worldbook_active()
    try:
        from worldbook import engine
        from worldbook import panel as worldbook_panel

        if not wb_active:
            wb_block = ""
            story_block = ""
            panel_block = ""
        else:
            wb_block = await asyncio.to_thread(engine.context_block)
            story_block = await asyncio.to_thread(engine.story_state_block)
            panel_block = await asyncio.to_thread(worldbook_panel.current_block, session_id)
    except Exception:
        wb_block = ""
        story_block = ""
        panel_block = ""
    prefix = ""
    if panel_block:
        prefix += panel_block + "\n\n"
    if story_block:
        prefix += story_block + "\n\n"
    if wb_block:
        prefix += wb_block
    if prefix and history and history[-1][0] == "user":
        # 明确的边界框：小模型分不清「注入资料」和「玩家发言」——实测它会
        # 把注入里的选项锚点当成玩家选的行动，在思考里反复纠结烧掉几千
        # token（甚至照着旧选项演）。框起来 + 玩家输入加标注，一刀两断。
        last_content = history[-1][1]
        wrapped = (
            "════════ 系统注入·本轮资料开始（以下是系统维护的资料，不是玩家发言）════════\n"
            f"{prefix}\n"
            "════════ 系统注入结束 ════════"
        )
        if isinstance(last_content, list):  # 多模态块：资料作为第一个 text 块
            history[-1] = ("user", [{"type": "text", "text": wrapped}, *last_content])
        else:
            history[-1] = ("user", f"{wrapped}\n\n【玩家输入】{last_content}")

    yield "status", {"message": "GM正在思考…"}

    reply = ""
    reasoning = ""
    # 流式面板过滤器：token 出门前把面板/选项段剔掉。
    # 没有它，面板文字会先流进前端气泡、done 时再被替换——
    # 用户会看到「面板闪现又被抽走」的抖动，剥离就失去了意义。
    # 规则与 parse_reply 完全同一套（已做逐字节一致性验证）。
    panel_filter = None
    try:
        from worldbook import panel as worldbook_panel

        panel_filter = worldbook_panel.StreamFilter()
    except Exception:  # noqa: BLE001 — 过滤器挂了就退回原始流，聊天不能停
        panel_filter = None
    streamed_parts: list[str] = []  # 流式产物的累积（一致性哨兵用）
    try:
        # 双通道流：messages 管逐字 token（模型每生成一个 token 就 yield 一个
        # AIMessageChunk，之前用 values 模式是假流式），updates 用来感知工具
        # 节点——工具一跑（画图分钟级）token 就断流，不吭声的话前端永远僵在
        # 「正在组织回答」，看起来跟死机一样，其实是模型在等工具回来。
        _tool_announced = False
        # 本轮是否真的执行过 advance_chapter（真工具调用）。执行过的话，
        # 章已经切了；GM 收尾常还带着旧章的「13/13」进度句，若放任
        # note_round 的自动推进再开一火，一章会跳两格。
        advance_tool_ran = False
        async for mode, payload in agent.astream(
            {"messages": history}, stream_mode=["messages", "updates"]
        ):
            if mode == "updates":
                if isinstance(payload, dict) and "tools" in payload:
                    yield "status", {"message": "工具跑完了，GM正在组织回答…"}
                    try:
                        for tm in (payload["tools"].get("messages") or []):
                            if getattr(tm, "name", "") == "advance_chapter":
                                advance_tool_ran = True
                    except Exception:  # noqa: BLE001 — 探测失败按没跑处理
                        pass
                continue

            chunk, _meta = payload
            # 只关心模型产出的 AI 块；工具消息、人类消息都不关我们事。
            # 注意 .type 在 chunk 上是类名字符串（'AIMessageChunk'），必须 lower 后比对，
            # 否则一个块都进不来——表现就是全程无输出、最后甩一句「走神」兜底。
            if getattr(chunk, "type", "").lower() not in _AI_ROLES:
                continue

            # 模型决定调工具：立刻吭一声。RP 模型时不时幻觉出工具调用，
            # 用户得知道「卡住」其实是在等工具，而不是前端死了
            if getattr(chunk, "tool_call_chunks", None) and not _tool_announced:
                _tool_announced = True
                yield "status", {"message": "GM正在动用工具（画图/查资料可能要等一会）…"}

            # 深度思考：和正文分两条事件下发，前端把它放进气泡里的「深度思考」块。
            # ChatOllama 在 THINK=true 时把思考增量放在 additional_kwargs['reasoning_content']。
            thinking = _pick_reasoning(chunk)
            if thinking:
                # 同时兼容「增量」与「累计快照」两种语义：是快照就只推新增的一截，避免整段重发
                delta = (
                    thinking[len(reasoning):]
                    if thinking.startswith(reasoning)
                    else thinking
                )
                if delta:
                    reasoning += delta
                    yield "reasoning", {"content": delta}

            text = _pick_content(chunk)
            if text:
                _tool_announced = False   # 正文恢复，下次再调工具要重新吭声
                delta = text[len(reply):] if text.startswith(reply) else text
                if delta:
                    reply += delta
                    # 面板/选项段在流式层就地剔除：前端气泡里从头到尾
                    # 都不会出现面板文字（与最终落库的正文逐字节一致）
                    emitted = panel_filter.feed(delta) if panel_filter else delta
                    if emitted:
                        streamed_parts.append(emitted)
                        yield "token", {"content": emitted}

        if not reply:
            # 模型一个字正文都没吐（只出了段思考就收工 / 工具调用翻车）。
            # 兜底文本只给前端收尾展示，**绝不落记忆**——存进去就是往上下文
            # 里灌「走神」垃圾，后面每一轮都读得到，直接把对话带沟里
            #
            # ── 思考跑飞兜底 ────────────────────────────────────────
            # 实测有两个稳定失效模式：部分模型在 high 档
            # 思考吃掉全部 num_predict（思考很长 / 正文 0 字、done=length）；
            # 另一些模型在 max 档陷入规划清单循环。共同表现就是「卡在思考里结束」。
            # 有思考却没正文 → 用关思考的同一人设重跑一次，把正文捞回来。
            if reasoning.strip():
                retry_agent = build_agent_no_think()
                if retry_agent is not None:
                    yield "status", {"message": "思考跑飞了，GM关掉深度思考重答一次…"}
                    try:
                        if panel_filter is not None:
                            panel_filter = worldbook_panel.StreamFilter()
                        async for chunk, _m in retry_agent.astream(
                            {"messages": history}, stream_mode="messages"
                        ):
                            if getattr(chunk, "type", "").lower() not in _AI_ROLES:
                                continue
                            text = _pick_content(chunk)
                            if not text:
                                continue
                            delta = text[len(reply):] if text.startswith(reply) else text
                            if delta:
                                reply += delta
                                emitted = panel_filter.feed(delta) if panel_filter else delta
                                if emitted:
                                    streamed_parts.append(emitted)
                                    yield "token", {"content": emitted}
                        logger.info("思考跑飞兜底：关思考重答成功，正文 %d 字", len(reply))
                    except Exception as exc:  # noqa: BLE001 — 兜底失败仍要能收尾
                        logger.warning("思考跑飞兜底失败：%s", exc)
            if not reply:
                yield "done", {"content": "……GM走神了，再说一次好不好？"}
                return

        # ── 「假装调用工具」的兜底 ──────────────────────────────────
        # 小模型有个稳定的失效模式：它**把工具调用写进正文**，比如
        # 「advance_chapter()」当成普通文字输出，而不是发出真正的工具调用。
        # 结果是章节永远不推进——这正是「llm 不会自动跳转章节」的一个真实成因。
        # 这里识别这种文本，替它把调用补上，并把新章信息接在后面。
        # 注意顺序：兜底在 flush **之前**——追加的新章卡片要接在正文
        # 换行之后（flush 会把「欠的换行」作废，先 flush 再喂就会粘行）。
        repaired = False
        advanced_this_round = False
        try:
            raw_reply = reply
            reply, advanced_this_round = await _repair_fake_tool_call(reply)
            repaired = reply != raw_reply
            if repaired and panel_filter is not None:
                # 兜底追加的新章卡片也要过过滤器发给前端（【新章开场】是
                # 正文段标签，过滤器会放行）——不然推进成功玩家却看不见
                tail_delta = reply[len(raw_reply):]
                tail_out = panel_filter.feed(tail_delta)
                if tail_out:
                    streamed_parts.append(tail_out)
                    yield "token", {"content": tail_out}
        except Exception as exc:  # noqa: BLE001 — 兜底失败不该让这轮回复消失
            logger.warning("假装工具调用兜底失败：%s", exc)

        # 节点进度上报 + 停滞计数 + 自动推进兜底：GM 在【系统提示】里写
        # 「本章进度：X/N」，这里解析落盘，下一轮注入时告诉它「还差几个、
        # 下一个该演哪个节点」。节点全部演完而 GM 忘了调 advance_chapter
        # 时，后端直接代为推进（闸门不变，只前进一格）。
        # 放在 flush **之前**：自动推进追加的新章信息要能流给前端。
        # 本轮已经推进过（真工具调用 / 伪调用兜底）就整段跳过——GM 收尾
        # 报的进度句属于**旧章**，落进刚归零的新章会把计数灌满、触发二次
        # 误推进；推进路径自己已把 nodes_done/stall_rounds 归零，无需再记。
        # 同时把进度**同步进面板轨**：面板 progress 是独立字段，GM 现在按
        # 「有变化才写面板」的规矩很多轮不写面板，不同步的话前端横条的
        # 进度条就卡死在旧值上（正文 2/14、面板 0/14 的割裂就是这么来的）。
        try:
            from worldbook import panel as worldbook_panel
            from worldbook import plot as worldbook_plot
            from worldbook import store as worldbook_store

            if advanced_this_round or advance_tool_ran:
                logger.info("本轮已推进章节，跳过节点进度落盘（防旧章进度灌入新章）")
            else:
                outcome = worldbook_plot.note_round(reply)
                reported = outcome.get("reported")
                adv = outcome.get("advanced")
                if reported and not adv:
                    # 只有「没切章」才把 X/N 同步进面板轨——切章当轮
                    # reported 是旧章的满值，配 note_round 之后读到的
                    # 新章名会把「新章 13/13」写进面板，误导下一轮。
                    logger.info(
                        "章节节点进度：%s/%s（已落盘）", reported[0], reported[1]
                    )
                    cur_chapter = ""
                    try:
                        cur_chapter = str(
                            worldbook_store.plot_state().get("current") or ""
                        )
                    except Exception:  # noqa: BLE001 — 章节名拿不到不拖累进度同步
                        cur_chapter = ""
                    worldbook_panel.sync_progress(
                        session_id, cur_chapter, f"{reported[0]}/{reported[1]}"
                    )
                if adv:
                    tail = f"\n\n【新章开场】本章节点已全部演完，系统已推进到下一章：{adv}\n"
                    card = str(outcome.get("card") or "")
                    if card:
                        tail += card + "\n"
                    tail += "请接着演新章节的第一幕。"
                    reply += tail
                    if panel_filter is not None:
                        tail_out = panel_filter.feed(tail)
                        if tail_out:
                            streamed_parts.append(tail_out)
                            yield "token", {"content": tail_out}
                    else:
                        yield "token", {"content": tail}
                    repaired = True  # 追加过新章卡片，跳过流式一致性哨兵
                    # 新章的进度同步（章已切换，sync_progress 用旧章名会把面板章写歪）。
                    # progress 必须显式写「0/N」：空串不会覆盖旧值（sync_progress
                    # 只认非空），面板会残留旧章满值「7/7」配新章名——下轮 GM
                    # 照抄面板报满，又触发一次误推进。
                    try:
                        _new_total = 0
                        try:
                            from worldbook import engine as _wb_engine

                            _new_total = len(
                                (_wb_engine.parse_chapter_plan(
                                    _wb_engine.current_chapter_entry(),
                                    worldbook_store.load_entries(),
                                ).get("nodes") or [])
                            )
                        except Exception:  # noqa: BLE001 — 拿不到分母就只换章名
                            pass
                        worldbook_panel.sync_progress(
                            session_id, adv, f"0/{_new_total}" if _new_total else ""
                        )
                    except Exception:  # noqa: BLE001
                        pass
        except Exception as exc:  # noqa: BLE001 — 进度上报失败不该影响聊天
            logger.warning("节点进度上报失败：%s", exc)

        # 流收尾：结算过滤器里残留的半行（此后不再有正文，欠的换行作废）
        if panel_filter is not None:
            tail = panel_filter.flush()
            if tail:
                streamed_parts.append(tail)
                yield "token", {"content": tail}

        # ── 角色面板抽离 ───────────────────────────────────────────
        # GM 每轮都带一段【状态面板】+【关系】+【局势】+【行动选项】，
        # 占输出的 12%~26%，而且整段进了上下文 → GM 每轮重抄一遍上一轮的面板。
        # 这里把它切出来：
        #   · 正文只留剧情（落记忆、进 prompt 的都变干净，省 30% 上下文）
        #   · 面板单独落盘（worldbook/panel.py，永不截断、可存档）
        #   · 单独发一个 panel 事件，前端渲染成面板卡片 + 可点选项
        # 解析失败就原样保留（宁可面板混在正文里，也不能把剧情搞丢）。
        panel_data: dict = {}
        clean_reply = reply
        try:
            from worldbook import panel as worldbook_panel

            panel_data, clean_reply = worldbook_panel.parse_reply(reply)
            # 一致性哨兵：流式剥离与离线解析应当产出同一份正文。
            # 不一致说明格式跑出了语料覆盖的范围——落库仍以离线解析为准，
            # 但必须留下日志，别让「前端看到的」和「存下来的」悄悄分叉。
            # （兜底修复过的回复跳过：伪调用行已流给前端但会被剥离，
            #   新章卡片是追加的，两边本来就不该逐字节相等。）
            if panel_filter is not None and not repaired:
                streamed_text = "".join(streamed_parts)
                if streamed_text != clean_reply:
                    logger.warning(
                        "流式剥离与离线解析不一致（流式 %d 字 / 离线 %d 字），"
                        "落库以离线解析为准",
                        len(streamed_text), len(clean_reply),
                    )
            if not wb_active:
                # 世界书关闭 = 纯聊天：模型就算照着历史惯性又写了【状态面板】
                # /【行动选项】，也只保留剥离后的干净正文——面板不落盘、
                # 不发 panel 事件（前端不出现选项卡）、不补生成选项。
                panel_data = {}
            else:
                # 选项兜底：4.6B 偶发整轮漏写【行动选项】（锚点也堵不住的随机违规），
                # 缺了选项玩家就没法操作。这里定向补一次小生成，解析进面板轨——
                # 正文不动（选项本来就不属于正文轨），前端照常从 panel 事件拿选项卡。
                if not panel_data.get("options"):
                    yield "status", {"message": "GM忘了给行动选项，正在补上…"}
                    fb_panel = await _fallback_options(clean_reply)
                    if fb_panel:
                        panel_data["options"] = fb_panel.get("options") or []
                        panel_data["options_raw"] = fb_panel.get("options_raw") or ""
                if worldbook_panel._panel_has_content(panel_data):
                    merged = await asyncio.to_thread(
                        worldbook_panel.commit, session_id, panel_data
                    )
                    # 发的是**合并后**的完整面板（GM 可能只写了变化项）
                    yield "panel", {
                        "fields": merged.get("fields") or {},
                        "relations": merged.get("relations") or [],
                        "situation": merged.get("situation") or {},
                        "chapter": merged.get("chapter") or "",
                        "progress": merged.get("progress") or "",
                        "options": panel_data.get("options") or [],
                    }
                    logger.info(
                        "面板已抽离：%d 字段 / %d 关系 / %d 选项，正文 %d → %d 字",
                        len(merged.get("fields") or {}),
                        len(merged.get("relations") or []),
                        len(panel_data.get("options") or []),
                        len(reply),
                        len(clean_reply),
                    )
        except Exception as exc:  # noqa: BLE001 — 面板失败不该影响聊天
            logger.warning("面板抽离失败：%s", exc)
            panel_data = {}
            clean_reply = reply

        # 写回记忆：用户这条 + 助手回复（连同深度思考，供网页切页面回来回显）。
        # 图片本体不入记忆（memory 只存文本）：落库的是问题文本加「［图片］」
        # 标记，后续轮次的上下文里它就是一条普通文本消息——识图能力是
        # 「看一眼就过」，不做跨轮视觉记忆，这点和大多数聊天产品一致。
        # 没有正文的轮次永远走不到这——上下文里不存在「已读不回」的孤悬消息
        if mode == "continue":
            # 续写：增量拼回最后一条 assistant，不新增消息。
            # 极端情况（生成期间那一条被删了）退回普通落库，别把续写弄丢
            saved = await extend_last_assistant(
                session_id, clean_reply, reasoning, panel_data
            )
            if not saved:
                await add_message(session_id, "user", question)
                await add_message(
                    session_id, "assistant", clean_reply,
                    reasoning=reasoning, panel=panel_data,
                )
        else:
            await add_message(
                session_id, "user", question + ("［图片］" if image else "")
            )
            await add_message(
                session_id, "assistant", clean_reply,
                reasoning=reasoning, panel=panel_data,
            )

        yield "done", {"content": clean_reply}

    except asyncio.CancelledError:
        # 只有「停止」按钮会走到这（切页面/断网已经不 cancel 生成了）。
        # 按约定：模型没回上话的轮次**不落记忆**——宁可这轮在记忆里
        # 整个蒸发，也不留下一条没有回复的孤悬用户消息，否则上下文里
        # GM看起来像「已读不回」。用户点停止 = 主动丢弃这一轮。
        raise
    except Exception as e:  # noqa: BLE001 — 任何异常都要变成 error 事件，不能让流断掉
        yield "error", {"message": f"智能体调用失败：{e}"}

