'''智能体可用工具清单。

项目已转为**纯网页后端**，原先挂在这儿的几类工具随对应模块一起下线，
这里用注释留档，免得以后看到「工具怎么少了」以为是被误删：

- ~~query / get_books / in_look_book / a_in_look_book / on_data_jiao_yan /
  on_intro~~：查书工具，依赖 MySQL ``example_book`` 库（``db/``）与
  ``tools/example_books.py``，数据库已下线 → 工具一并移除。
  顺带说一句：书的内容本来就在服务端本地文件里，真要看书走网页端
  「学习」页的资料库，不值得为它养一个 MySQL。

- ~~comfyui_status / comfyui_make_photo / comfyui_error_verify / se_se_look~~：
  LLM 侧的 ComfyUI 画图工具（依赖 ``tools/comfyui_tool.py`` + ``comfyui/``）。
  已按需求下线——**不让 LLM 碰 ComfyUI**：画图是耗时分钟级的阻塞同步调用，
  塞进聊天流里会把对话卡成「正在组织回答」僵死观感（工具节点期间零 token）。
  你自己要用画图，走网页端「绘图工作台」（server.py 的 /api/comfy/* 整套还在，
  与本文件无关）。

- ~~def_tool~~：早期实验工具。

保留下来的都是轻量、无外部依赖、秒回的工具。
'''

from .browser import browser
from .weather import tianqi


ALL_TOOLS = [
    tianqi,
    browser,
]

if __name__ == '__main__':
    bb = tianqi.invoke({"lat": 39.9, "lon": 116.4})
    print('北京', bb)
