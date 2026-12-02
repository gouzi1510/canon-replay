"""项目路径常量。

集中在一处，避免各模块各算一遍 dirname（算错一次就是「配置读不到、
静默退回默认值」这类阴间 bug）。
"""

import os

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PROJECT_ROOT = os.path.dirname(BACKEND_DIR)

TOKEN_SECRET_PATH = os.path.join(BACKEND_DIR, "web_api", ".token_secret")
FRONTEND_DIST = os.getenv("WEB_FRONTEND_DIST") or os.path.join(PROJECT_ROOT, "frontend", "dist")
