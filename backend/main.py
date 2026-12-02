"""启动入口。

    # 1. 安装依赖
    pip install -r requirements.txt

    # 2. 设置凭据（可选：默认账号 admin / 123456）
    #    部署到公网前务必用环境变量覆盖默认值：
    #    Windows PowerShell:
    #      $env:WEB_USERNAME = "admin"
    #      $env:WEB_PASSWORD = "your-password"
    #    macOS / Linux:
    #      export WEB_USERNAME=admin
    #      export WEB_PASSWORD=your-password

    # 3. 启动
    python main.py
    # 或：uvicorn web_api.server:app --host 127.0.0.1 --port 8000

    # 4. 冒烟测试
    curl http://127.0.0.1:8000/api/health
"""

from __future__ import annotations

import os

import uvicorn

from web_api.server import app

HOST = os.getenv("WEB_HOST", "127.0.0.1")
PORT = int(os.getenv("WEB_PORT", "8000"))


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT)
