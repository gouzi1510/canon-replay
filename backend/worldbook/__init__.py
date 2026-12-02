"""世界书（World Book / Lorebook）包。

世界书 = 聊天时可按关键词触发的背景设定资料库：
角色 / 地区 / 世界观 / 事件四类条目，提示词里只露简介，
完整内容存 JSON 文件，命中才注入（或由模型用工具查全量）。

- store.py： books 的 JSON 落盘与激活状态（backend/date_data/world_books/）
- engine.py：关键词扫描引擎 + 注入文本组装 + 查设定工具
"""
