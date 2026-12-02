"""运行时小工具：热重置智能体、psutil 预热。"""

import sys

import psutil

_psutil_warmed = False
# psutil.cpu_percent 首次调用返回的是「自进程启动以来的均值」，恒为假 0，
# 必须先空跑一次丢掉它，之后的读数才是区间真实占用。


def psutil_warmup_once() -> None:
    """进程内只预热一次 psutil.cpu_percent（间隔 None，丢弃返回值）。"""
    global _psutil_warmed
    if _psutil_warmed:
        return
    psutil.cpu_percent(interval=None)
    _psutil_warmed = True


def reset_chat_agent() -> None:
    """丢掉已缓存的 Agent，让新模型/新人设在下一轮对话生效。

    Agent 实例绑死了创建时的模型实例，设置页热重载后必须丢掉旧的；
    但为了清缓存把整个 agent 包拖起来（连带 langgraph 与全部工具）不值当，
    所以只动 sys.modules 里已经加载的实例，没加载过就什么都不做。
    """
    module = sys.modules.get("agent.builder")
    if module is not None and hasattr(module, "reset_agent"):
        module.reset_agent()
