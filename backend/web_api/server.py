"""FastAPI 应用装配。

用法：
    WEB_USERNAME=admin WEB_PASSWORD=xxx uvicorn web_api.server:app \
        --host 127.0.0.1 --port 8000

注意：web_api.core.security 支持用 WEB_USERNAME / WEB_PASSWORD 覆盖默认账号口令
（默认 admin / 123456）。未配置也能启动——本地自用免设置；
公开部署前请务必用环境变量改掉默认口令。
"""

from __future__ import annotations

import os
import sys

# 让 model / memory / agent / worldbook / web_api 这些同级包能被 import
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from fastapi import FastAPI  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

from web_api.core.paths import FRONTEND_DIST  # noqa: E402
from web_api.routers import register_routers  # noqa: E402


def create_app() -> FastAPI:
    app = FastAPI(
        title="canon-replay",
        description="原作锚定的章节级互动重演 API",
        version="0.1.0",
    )

    # 前端可能在不同端口调试，放开 CORS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/health", tags=["system"])
    async def health() -> dict:
        """冒烟测试端点：不需要鉴权，返回服务存活状态。"""
        return {"ok": True, "service": "canon-replay"}

    register_routers(app)
    _mount_frontend(app)
    return app


def _mount_frontend(app: FastAPI) -> None:
    """挂载前端静态资源（frontend/dist），并给 SPA 路由一个 fallback。

    前端没构建过（dist 不存在）时静默跳过——只跑 API 也应当能起来。
    """
    if not os.path.isdir(FRONTEND_DIST):
        return
    index = os.path.join(FRONTEND_DIST, "index.html")
    if not os.path.isfile(index):
        return

    assets = os.path.join(FRONTEND_DIST, "assets")
    if os.path.isdir(assets):
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa(full_path: str):
        """SPA fallback：非 /api 路径一律回 index.html，交给前端路由。

        带扩展名的路径（.js/.css/.png）找不到就直接 404——
        否则拼错的静态资源会被当成前端路由返回 index.html，
        浏览器报「Unexpected token '<'」这种看不懂的错。
        """
        if full_path.startswith("api/"):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        candidate = os.path.join(FRONTEND_DIST, full_path)
        if full_path and os.path.isfile(candidate):
            return FileResponse(candidate)
        if "." in os.path.basename(full_path):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        return FileResponse(index)


app = create_app()
