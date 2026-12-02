# canon-replay

**原作锚定的章节级互动重演** — based on a source novel, replay a specific chapter with player agency.

这是一个从本地项目提取并**完成彻底数据脱敏**的**核心代码资产集合**。它不是一个可直接运行的网站，而是围绕"拿一本书的特定章节做游玩式重演"这套思路抽出来的引擎、状态机、卡片生成器和工具层。

详细的复制来源与排除说明见 [COPY_MANIFEST.md](COPY_MANIFEST.md)。

## 目录

```
canon-replay/
├── backend/
│   ├── main.py            启动入口（uvicorn）
│   ├── worldbook/         章节重演核心：生命周期过滤、预算分层注入、状态机闸门、面板轨
│   ├── memory/            会话记忆环形缓存
│   ├── agent/             Agent 构建与双通道流式输出
│   ├── model/ + model_config/   模型工厂与配置数据层
│   ├── tools/             LLM 工具（天气、浏览器自动化）
│   └── web_api/           FastAPI 应用、路由、鉴权、加密、SSE
├── frontend/              Vue 3 + Vite + TS 控制台（4 个页面 + 登录页）
├── cardkit/             纯标准库角色卡生成器（CLI，可独立运行）
├── builder/             第一代构建/校验器（含注入预算模拟）
└── ollama_tap.py        Ollama 流量镜像代理（纯标准库，可独立运行）
```

## 核心机制

1. **章节锚点**：`plot_state.current` 决定当前演到哪一章；`unlocks`/`until` 控制条目可见性，后文设定不会提前泄出。
2. **分层注入**：常驻上下文只放 `brief`；事件正文 `content` 不占注入预算，靠 `lookup_lore` 工具按需查询。
3. **确定性闸门**：模型只能"申请"推进章节，`_apply_transition()` 保证 done 只增、current 只前进一格、不可跳章或后退。
4. **预算保活**：固定 8000 字预算，按类目烧；本章点名（`hot`）和 `freshness` 优先保留，超预算先丢"用不上的"条目。
5. **面板轨**：`StreamFilter` 增量剔除结构化段落，保证流式输出与落库正文逐字节一致。

## 状态

- **数据脱敏已完成**：凭据、私人路径、小说/角色/模型业务数据、具体人设、logger 代号、带日期记录均已清理；严格敏感标识扫描 0 命中，`compileall` 全通过，项目内 import 自洽。
- 依赖清单见根目录 `requirements.txt`（`cryptography`、`requests` 已显式声明）。
- **最小启动层已补齐**：`backend/main.py` + `web_api/server.py` + `web_api/routers/__init__.py`，注册 7 个路由（登录 / 聊天 / 存档 / 模型设置 / 记忆 / 人设 / 世界书），提供 `/api/health` 冒烟端点。
- **前端已完成**：`frontend/`（Vue 3 + Vite + TS + Pinia + vue-router），构建产物由后端 `StaticFiles` 挂载，含 SPA fallback。
- 启动凭据：默认 **admin / 123456**（`security.py` 兜底），可用环境变量 `WEB_USERNAME` / `WEB_PASSWORD` / `WEB_SUPER_USER` 覆盖；**公开部署前务必改掉默认口令**。
- `cardkit/` 与 `ollama_tap.py` 可独立运行。

## 运行

### 一键启动

| 平台 | 操作 |
| --- | --- |
| Windows | **双击 `start.bat`** |
| macOS / Linux | `./start.sh` |
| 任意平台 | `python start.py` |

启动器会自己把该做的都做完：

1. 找可用的 Python（项目 `.venv` → WorkBuddy 托管 venv → 系统 python）；依赖不齐就在项目里建 `.venv` 装好，**不污染系统 Python**
2. 体检 16 个运行依赖，缺什么装什么
3. `backend/.env` 不存在就自动从 `.env.example` 复制一份
4. 前端产物过期（`src/` 比 `dist/` 新）就自动 `npm run build`
5. 起服务 → 轮询 `/api/health` → 通了自动开浏览器

已经在跑的话，再执行一次只会打开浏览器，不会重复起进程。

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `WEB_USERNAME` | `admin` | 登录账号 |
| `WEB_PASSWORD` | `123456` | 登录口令 |
| `WEB_HOST` | `127.0.0.1` | 监听地址（要局域网访问改成 `0.0.0.0`） |
| `WEB_PORT` | `8000` | 监听端口 |
| `CANON_REPLAY_OPEN_BROWSER` | `1` | 设 `0` 可不开浏览器 |

### 手动启动

```bash
# 1. 装依赖
pip install -r requirements.txt

# 2. 准备配置（模型与接口，不含账号口令）
cp backend/.env.example backend/.env
#    编辑 backend/.env 填模型名 / 云端接口

# 3. 构建前端（产物自动被后端挂载）
cd frontend && npm install && npm run build && cd ..

# 4. 启动
python backend/main.py
#    → http://127.0.0.1:8000

#    公开部署时务必覆盖默认口令：
#    export WEB_USERNAME=你的账号
#    export WEB_PASSWORD=你的口令
```

前端开发模式（热更新，代理到后端 8000）：

```bash
cd frontend && npm run dev      # → http://127.0.0.1:5173
```

## 前端页面

| 页面 | 覆盖接口 |
| --- | --- |
| 模型设置 | `/api/config/model` 读写、`/api/config/models`、`/api/config/model/{schema,test,reset,history}`、`/api/config/bot-model` |
| 聊天对话 | `/api/chat/stream`（SSE）、`/api/chat/task`、`/api/chat/stop`、`/api/chat/conversations`、`/api/chat/panel`、`/api/chat/messages/delete-turn`、`/api/chat/regenerate-prepare` |
| 会话存档 | `/api/chat/sessions/archives` 增删改查、`/{sid}/restore`、`/{sid}/compress`、`/api/chat/sessions/compress-{status,prompt}` |
| 世界书 | `/api/worldbook/*` 全系列（条目 / 开关 / 改名 / 导入导出 / 书库 / AI 润色 / 缝合 / 剧情进度 / 图谱 / 提示词） |

鉴权约定与后端一一对应：**403 = 未登录**（原地提示，不清状态）、**401 = 登录失效**（清 token 跳登录页）。

## 与酒馆世界书的区别

酒馆的 World Info 是**被动关键词触发的文本注入**；本项目是**章节状态机 + 主动工具检索**。两者上位思想相同（把外部知识塞进 LLM 上下文），但技术路线不同：前者是检索问题，后者是状态机 + 检索问题。
