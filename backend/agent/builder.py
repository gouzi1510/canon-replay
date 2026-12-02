"""智能体构建与实例缓存。

Agent 是重模块（langgraph + 全部工具），首次调用才构建，之后全进程共用一个实例。
设置页改完模型/人设调 reset_agent()，下一轮对话自然用新实例重建。
"""

from langchain.agents import create_agent

from agent import persona_store
from agent.prompts import ACTIVE_PROMPT
from model.settings import mod, model_supports_tools
from tools.ALL import ALL_TOOLS
from worldbook import engine as worldbook_engine

_agent = None
# 进程内共用的 Agent 实例；None 表示还没建过


def _chat_tools() -> list:
    """按模型能力组装工具表。

    不支持 tools 的模型（实测 local-model-example 这类提示词反推模型）
    挂空列表——Ollama 对带 tools 的请求直接 400，整份聊天死掉。
    支持 tools 的模型额外获得「查世界书」工具（有激活的书才挂，
    提示词里只注入简介，完整设定让模型按需查），以及「推进章节」工具
    （模型判定当前章核心节点完成即可调用，由剧情状态机校验只前进一格）。
    """
    if not model_supports_tools():
        return []
    tools = list(ALL_TOOLS)
    lore_tool = worldbook_engine.build_lookup_tool()
    if lore_tool is not None:
        tools.append(lore_tool)
    # 推进章节工具：世界书有剧情章节时才挂，避免无章节时报错
    from worldbook import plot as worldbook_plot

    if worldbook_plot.plot_chapters(worldbook_plot.store.load_entries()):
        tools.append(worldbook_plot.build_advance_tool())
    return tools


def build_agent():
    """构建并返回GM Agent（CompiledStateGraph）。

    使用方式：agent.invoke({"messages": [("user", "你好")]})

    提示词优先级：persona_store 的运行时覆盖（网页端改的）> ACTIVE_PROMPT 默认值。
    """
    return create_agent(
        model=mod,
        tools=_chat_tools(),
        system_prompt=persona_store.load() or ACTIVE_PROMPT,
    )


def build_agent_no_think():
    """关思考版本的GM Agent（思考跑飞时的兜底重答用）。

    同一人设、同一工具表，只是把模型换成 reasoning=False。用途见
    streaming.py 的「思考跑飞兜底」：有的模型（高上下文模型在 high 档、思考型模型
    在 max 档）会把 num_predict 预算全烧在思考里，正文一个字不吐，
    前端就停在「正在思考」然后收工——重跑一次关思考版本能救回来。

    仅本地来源才有意义：云端/llama.cpp 没有这个思考档位开关。
    构建失败返回 None，调用方按「兜底不可用」处理。
    """
    try:
        from model import settings as model_settings

        if model_settings.SOURCE != "local":
            return None
        plain = model_settings.ollama(model_settings.LOCAL_MODEL, model_settings.OFF)
        return create_agent(
            model=plain,
            tools=_chat_tools(),
            system_prompt=persona_store.load() or ACTIVE_PROMPT,
        )
    except Exception:  # noqa: BLE001 — 兜底构建失败不该影响主流程
        return None


def get_agent():
    """返回进程内共用的 Agent 实例，首次调用时才构建。"""
    global _agent
    if _agent is None:
        _agent = build_agent()
    return _agent


def reset_agent() -> None:
    """丢弃缓存的 Agent，下次调用重建。

    设置页改完模型并热重载后需要走这里，否则网页还在用旧模型的实例。
    """
    global _agent
    _agent = None