# canon-replay 代码资产复制清单

> **复制原则**：从本地项目提取核心模块，随后完成**彻底数据脱敏**（凭据、路径、人设、业务数据均已清理）。
> **复制时间**：YYYY-MM-DD（脱敏时具体日期统一泛化）
> **规模**：55 个文件，约 704 KB。
> **定位**：这是"原作锚定的章节级互动重演"的**核心代码资产集合**，不是可直接运行的完整网站。

---

## 一、复制了什么

### A. 章节重演核心 — `backend/worldbook/`（6 个文件）

| 文件 | 来源 | 大小 | 作用 |
|---|---|---|---|
| `__init__.py` | `backend/worldbook/__init__.py` | 448 B | 包入口 |
| `engine.py` | 同上 | 69 KB | **主引擎**：`scan()` 生命周期过滤、8000 字预算分配、`hot` 本章点名保活、`freshness` 版本新鲜度、`context_block()` 按章缓存、`build_lookup_tool()` 按需检索 |
| `plot.py` | 同上 | 27 KB | **章节状态机**：`_apply_transition()` 确定性闸门（done 只增、current 只前进一格、不可跳章/后退）、`advance_chapter` 工具、本章作战卡 |
| `panel.py` | 同上 | 45 KB | **面板轨**：`StreamFilter` 三态增量状态机、边生成边剔除结构化段落、`_panel.json` 独立落盘、流式输出与落库正文逐字节一致 |
| `store.py` | 同上 | 24 KB | 单本书存储层：条目 CRUD、原子写、`_state.json` 剧情状态、mtime 缓存、五类目常量 |
| `router.py` | 同上 | 48 KB | 世界书 HTTP API：条目 CRUD、角色卡导入导出、润色/合并、剧情推进 |

### B. 会话记忆 — `backend/memory/`（2 个文件）

| 文件 | 作用 |
|---|---|
| `__init__.py` | 包入口 |
| `store.py` | 纯内存会话缓存：轮次截断、`get_messages()` 剥 reasoning、成对删轮次、续写、存档恢复；reasoning 不回灌模型 |

### C. Agent 构建与流式 — `backend/agent/`（6 个文件）

| 文件 | 作用 |
|---|---|
| `builder.py` | `create_agent` 构建、工具按模型能力组装、进程内单例缓存、关思考兜底 |
| `streaming.py` | 双通道 `astream(messages, updates)`、产出 status/reasoning/token/done/error、工具节点前后状态播报 |
| `persona_store.py` | 人设覆盖值持久化与热生效 |
| `prompts.py` | 已替换为中性的「章节重演 GM」系统提示词，不含具体人设或成人内容 |
| `cli.py` | 命令行调试入口 |
| `__init__.py` | 包入口 |

### D. 模型工厂 — `backend/model/`（4 个）+ `backend/model_config/`（6 个）

- `settings.py`：Ollama / OpenAI / llama.cpp 三路工厂、think 档位钳制、能力探测降级、`reload()` 热重载归还旧引用
- `bot_model.py`：后台杂活独立模型配置，缺失自动回落
- `model_history.py`：模型切换历史（明确不落 API Key）
- `model_config/*`：`defaults.py` / `fields.py` / `llamacpp_conf.py` / `names.py` / `thinking.py` — 纯配置数据层，不碰 FastAPI

### E. LLM 工具 — `backend/tools/`（3 个文件）

- `ALL.py`：`ALL_TOOLS` 注册表
- `browser.py`：agent-browser CLI 包装（17 种动作白名单、native exe 优先）
- `weather.py`：Open-Meteo 天气查询（`ALL.py` 依赖它，缺失会 ImportError）

### F. Web API 基础设施 — `backend/web_api/`（19 个文件）

- `core/`（11 个）：`cipher.py`（AES-256-GCM 传输信封）、`vault.py`（Fernet 落盘加密）、`sse.py`、`paths.py`、`runtime.py`、`ollama.py`、`comfy_state.py`、`video_thumbs.py`、`astrbot_sync.py`、`security.py`、`__init__.py`
- `routers/`（7 个）：`chat/routes.py`、`chat/sessions.py`、`memory_api.py`、`persona.py`、`model_settings.py`、`auth.py`、`llamacpp_proc.py`
- 根级：`config_store.py`（`.env` 读写与前端字段映射）、`server.py`（应用装配 + 前端静态挂载）、`__init__.py`

### G. 卡片生成器 — `cardkit/`（5 个文件）

- `cardkit.py`：1214 行单文件、纯标准库 CLI，切章 → 抽取 → 生成 → 校验 → 验收
- `README.md` / `AI操作手册.md` / `template_project.py` / `快速开始.txt`：完整文档与模板

### H. 第一代构建/校验器 — `builder/`（5 个文件）

- `gl_build.py`：构建 + `validate()` + `simulate()` 逐章注入模拟 + 版本链归一
- `gl_common.py`：章节坐标系与 prompt
- `gl_check.py`：单卷自检
- `gl_extract.py`：切章提取
- `prompt_boost.py`：prompt 标准段幂等注入与防回退

### I. 独立工具（1 个文件）

- `ollama_tap.py`：Ollama 流量镜像代理，纯标准库，逐条记录 SSE/工具调用

---

## 二、没有复制什么（及原因）

| 未复制 | 原因 |
|---|---|
| `backend/web_api/routers/` 其余模块（auth、crypto_key、sbs、spa、media、comfy、runtime、llamacpp_proc、game、add_app 等） | 属于网站业务外围，与章节重演核心无关 |
| `backend/web_api/routers/__init__.py` | 会 import 所有未迁移的路由模块，复制后必然 ImportError |
| `backend/main.py`、`web_api/server.py`、`launcher.py` | 启动装配层，依赖未迁移模块；当前集合不是可直接运行的服务 |
| `backend/add_app/`（APK 去广工具） | 独立产品，应单独建仓库 `apk-aderaser` |
| `backend/game/`、`backend/sbs/`、`backend/date_data/` | 小游戏、共享文件夹数据、用户隐私数据 |
| `backend/certs/`、`.env`、`.vault_key`、`.transport_key`、`.token_secret` | 密钥与证书，绝不能入库 |
| `角色卡/最终/`、`工程/`、`_build/*_txt/`、`_*_v*.py` | 小说原文与具体角色数据，受版权保护且部分含成人向内容 |
| `SillyTavern-1.17.0/`、`android/`、`frontend/` | 上游项目、未实现的模板壳、业务前端 |
| `.workbuddy/`、`tmp_scraper/`、各类 `.log` | 私人工作记录、临时抓取脚本、运行日志 |

---

## 三、脱敏处理记录（均已完成）

1. **凭据**：`security.py` 原含硬编码兜底账号与口令（源项目的真实私人凭据），已删除并替换为中性默认账号 `admin` / `123456`；同时保留 `WEB_USERNAME` / `WEB_PASSWORD` 环境变量覆盖能力——本地自用免设置，公开部署前用环境变量改掉默认口令即可。临时账号用户名改为中性默认值 `guest`。
2. **路径与业务数据**：`llamacpp_conf.py` 的默认目录改为项目内相对路径；`gl_extract.py` 改为命令行参数；`prompt_boost.py` 的扫描根目录改为相对路径；`gl_common.py` / `gl_build.py` / `gl_check.py` 的小说专属常量（卷数、原著章区间、卡名、章节 PROMPT、主角名）已替换为中性示例（3 卷 × 5 章）；`prompts.py` 整体替换为不含成人内容的 GM 提示词；散落的具体业务名称已批量替换为中性词。
3. **依赖已声明**：根目录 `requirements.txt` 已写入全部依赖（fastapi、uvicorn[standard]、python-multipart、pydantic、pydantic-settings、python-dotenv、langchain、langchain-core、langchain-ollama、langchain-openai、openai、httpx、psutil、websockets、cryptography、av、pillow）；其中 `cryptography` 原靠传递依赖存活，现已显式声明。

4. **彻底审阅补做**：用户质疑"是否逐行脱敏"后，补做全局扫描 + 两组逐文件审阅 + 严格复查。整体重写三个模型配置表为中性示例（保留全部函数逻辑），24 个文件做精准替换，旧版 boost 模块文件重命名为 `prompt_boost.py`，卡规范代号改为 `canon-replay-card-v1`。最终：严格敏感标识扫描 0 命中，`compileall` 全通过，项目内 import 自洽（缺失 0）。

---

## 四、前端（`frontend/`）

前端为**从零新建**，不是复制——源项目的前端未迁移过来。

- **技术栈**：Vue 3 + Vite 5 + TypeScript + Pinia + vue-router（与后端 Python 栈无耦合，纯静态产物）
- **页面**：登录页 + 模型设置 / 聊天对话 / 会话存档 / 世界书 四个页面，合计 4 个视图文件 + 1 个登录视图
- **关键实现**：
  - `src/api.ts` 统一封装请求，注入 `Authorization: Bearer <token>`；**403 = 未登录**（原地提示）、**401 = 登录失效**（清 token 跳登录页），与 `web_api/core/security.py` 的约定一一对应
  - `src/api.ts` 的 `unwrap()` 兼容后端的传输加密信封 `{"__enc": "ENC1:..."}`（`web_api/core/cipher.py`），未启用时后端直接返回明文，两种都吃得下
  - 聊天页用 `fetch` + `ReadableStream` 读 `POST /api/chat/stream` 的 SSE（`EventSource` 只支持 GET，用不了），自行切 `event:/data:` 帧
  - 世界书条目编辑、剧情进度、AI 润色预览后落库，全部按后端契约实现
- **品牌名统一为 `canon-replay`**：源项目自带的品牌标识（角色名式函数名与品牌文案）已一并清除，`backend/agent/` 下的相关函数改名为 `build_agent` / `build_agent_no_think`
- **静态资源挂载**：`backend/web_api/server.py` 的 `_mount_frontend()` 按 `FRONTEND_DIST` 挂 `StaticFiles`，并加了 SPA fallback（带扩展名的路径找不到直接 404，避免把拼错的静态资源当路由返回 index.html）

---

## 五、一键启动（`start.py` + `start.bat` + `start.sh`）

启动器是**从零新建**的，不属于原项目。

- `start.py`：跨平台主逻辑，五步——找解释器 → 体检依赖 → 备 `.env` → 判前端是否过期并重建 → 起服务并开浏览器
- `start.bat`：Windows 双击入口（纯 ASCII 内容，避开中文 .bat 在 GBK 代码页 cmd 里乱码的坑；自动找 Python，失败时给下载链接）
- `start.sh`：macOS / Linux 入口

几个刻意的设计：

- **不往系统 Python 里装依赖**。依赖不齐时在项目里建 `.venv`（`ensure_project_venv()`）——用户的全局环境不该被一个项目污染，何况不少发行版的 python 是 externally-managed，`pip install` 会直接报错
- **已有健康服务时只开浏览器**，不重复起进程（`health_ok()` 先探 `/api/health`）
- **端口被别的程序占用**（占用但 `/api/health` 不通）会明确报错并给出换端口的命令，不静默重试
- **前端过期判据**是 `src/` 下任一文件 mtime 晚于 `dist/index.html`，避免每次都无意义重建

---

## 六、当前状态与依赖关系

- **目录结构保持原样**，所以 `from web_api.core.paths import ...`、`from worldbook import engine` 等 import 路径不变。
- **最小启动层已补齐**：新建了精简的 `backend/main.py` / `web_api/server.py` / `web_api/routers/__init__.py`，注册 7 个路由（登录 / 聊天 / 存档 / 模型设置 / 记忆 / 人设 / 世界书）并提供 `/api/health`；原项目的 `launcher.py` 及业务外围路由仍未迁移。
- **可独立运行的部分**：`cardkit/`（纯标准库，Python 3.9+）、`ollama_tap.py`（纯标准库）、`builder/` 各脚本（需按原工程配置路径）、`frontend/`（`npm run dev` 独立开发，`npm run build` 产物由后端挂载）。
- **补齐的缺口**：`tools/weather.py`（源项目 `tools/ALL.py` 依赖它，缺失会导致启动 ImportError）、`web_api/config_store.py`、`web_api/routers/llamacpp_proc.py`、`web_api/routers/auth.py`、`web_api/__init__.py`、`backend/.env.example`、`.gitignore`。
- **验证结果**：`compileall` 全通过；项目内 import 自洽（缺失 0）；严格敏感标识扫描 0 命中；品牌名与硬编码盘符复扫 0 命中；`requirements.txt` 全部依赖在隔离 venv 安装成功。**实际启动冒烟已完成**：`/api/health` 200、`/api/auth/login` 200、19 个业务读接口全部 200、SPA 根路径与 `/assets/*` 均 200；前端 `vue-tsc --noEmit` 类型检查通过、`vite build` 构建成功（产物 178KB）。**一键启动器三条路径均已实测**：正常启动（自动装依赖 → 备 .env → 判前端 → 起服务 → 健康检查通过）、已在运行（只开浏览器不重复起进程）、前端过期（自动 `npm run build` 重建）。
- **下一步建议**：填好 `backend/.env`（模型名 / 云端接口）后双击 `start.bat`；随后再拆出 `canon-replay-schema` 与 `canon-replay-engine` 两个独立仓库。

---

*本清单记录了一次只读提取与后续脱敏改造；源目录未被修改。*
