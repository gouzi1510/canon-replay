"""路由注册中心。

只挂载本仓库实际迁移过来的路由；缺失的网站业务路由不在此注册，
避免启动即 ImportError。新增路由时在这里加一行即可。
"""

from __future__ import annotations

from fastapi import FastAPI


def register_routers(app: FastAPI) -> None:
    """把所有可用路由挂到 app 上。"""
    # 聊天（流式生成 / 会话存档）
    from web_api.routers.chat import routes as chat_routes
    from web_api.routers.chat import sessions as chat_sessions

    # 设置 / 记忆 / 人设
    from web_api.routers import auth, memory_api, model_settings, persona

    # 世界书（路由本体住在 worldbook 包内）
    from worldbook.router import router as worldbook_router

    for router in (
        auth.router,          # 登录 / 身份 / 临时账号（其余接口的 token 来源）
        chat_routes.router,
        chat_sessions.router,
        memory_api.router,
        model_settings.router,
        persona.router,
        worldbook_router,
    ):
        app.include_router(router)
