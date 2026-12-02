"""模型设置接口包。

给前端「模型设置」页提供配置读写能力：
- 读写 .env（保留原有注释与排版，只改值）
- 把前端字段翻译成 .env 里的键
- 改完调用 qwen_mod.reload() 让新配置立即生效

启动：python -m web_api（默认 127.0.0.1:8000）
"""

from .config_store import (
    ENV_PATH,
    load_env_text,
    read_env,
    update_env,
    reset_defaults,
)

__all__ = ["ENV_PATH", "load_env_text", "read_env", "update_env", "reset_defaults"]
