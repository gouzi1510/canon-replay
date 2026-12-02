"""模型配置与出厂。

一份 DEFAULT 表管所有可调项（模型名、温度、上下文、思考开关、生成上限…），
从 backend/.env 读进模块级全局；网页端「模型设置」页调 reload() 热切换，
不用重启后端。ChatOllama 实例统一从 ollama() 出厂。
"""
import os
import sys
import warnings
from pathlib import Path

from dotenv import load_dotenv
from langchain.chat_models import init_chat_model
from langchain_ollama import ChatOllama
from openai import OpenAI

from model_config import DEFAULTS as DEFAULT, OFF, ON, levels_for, llamacpp_conf, normalize_think, resolve_think

# .env 的绝对路径：在 backend/ 下，也就是**这个包（backend/model/）的上一级**。
# 写相对路径是重灾区——python-dotenv 找不到文件时静默失败、不报错，
# 于是所有配置悄悄退回DEFAULT：症状是「设置页保存成功、磁盘也变了，
# 但内存里还是旧模型」，或者云端模型莫名 Missing credentials。
# 搬包的时候这里必须跟着多退一级 dirname。
#
# **全项目唯一定义处**：web_api/config_store.py 直接 import 这个常量，
# 不再自己数一遍目录层级。数错任何一边都是静默失败（见 config_store 里的说明），
# 而 python-dotenv 找不到文件不会报错——这是本项目最阴的一类 bug。
# 保持为 Path 类型：config_store 那边要调 .read_text() / .write_text()，
# 转成 str 过去会直接 AttributeError。
_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"

load_dotenv(str(_ENV_PATH))
if not _ENV_PATH.is_file():  # 静默失败要改成大声失败：宁可启动失败也不要带着默认值裸跑
    warnings.warn(f"找不到配置文件 {_ENV_PATH}，模型配置将全部退回默认值", RuntimeWarning, stacklevel=1)

os.environ["LANGSMITH_TRACING"] = "false"        # 本地不需要 LangSmith 云端追踪，避免上传报 403
os.environ["LANGCHAIN_TRACING_V2"] = "false"

# 默认值表搬到了 model_config/defaults.py —— 这里是全项目唯一定义处，
# web_api/config_store.py 也从那儿读，别再在本文件里数一遍。


def _v(k, d=""):                                 # 读一条配置，空值回落默认值
    val = (os.getenv(k) or "").strip()
    return ("" if val.startswith("#") else val) or DEFAULT.get(k, d)
    # 上面这层防护：dotenv 有时把「键=  # 注释」的注释读成值，# 开头一律当空


def _on(k):                                      # 读布尔开关，true/1/yes/on 都算开
    return _v(k).lower() in ("true", "1", "yes", "on")


def _load_config():                                # 把配置读进模块全局，供启动与热重载共用
    """读取一遍 .env / 环境变量并写入模块级全局变量。

    抽成函数是为了让 reload() 能原样重跑一遍，
    避免启动路径和热重载路径各写一份、以后改一处漏一处。
    """
    global TEMPERATURE, CTEMPERATURE, TOP_P, REPEAT, NUM_CTX, KEEP_ALIVE
    global OLLAMA_HOST, LOCAL_MODEL, LOCAL_MODEL_BIG, CLOUD_MODEL
    global CLOUD_API_KEY, CLOUD_API_URL, SOURCE, THINK, PROMPT_NAME
    global CHECK_CONNECT, MEMORY_ROUNDS, NUM_PREDICT, client
    global LLAMACPP_HOST, LLAMACPP_MODEL

    TEMPERATURE = float(_v("MODEL_TEMPERATURE"))     # 本地模型温度，越大越跳脱
    CTEMPERATURE = float(_v("CLOUD_TEMPERATURE"))    # 云端模型温度
    TOP_P = float(_v("MODEL_TOP_P"))                 # 本地核采样
    REPEAT = float(_v("MODEL_REPEAT_PENALTY"))       # 重复惩罚，防车轱辘话
    NUM_CTX = int(_v("MODEL_NUM_CTX"))               # 上下文窗口，留足思考空间
    KEEP_ALIVE = _v("MODEL_KEEP_ALIVE")              # 模型常驻显存时长，0=用完立刻卸载
    OLLAMA_HOST = _v("OLLAMA_HOST").rstrip("/")      # 本地 ollama 服务地址
    LOCAL_MODEL = _v("LOCAL_MODEL")                  # 本地主力模型名
    LOCAL_MODEL_BIG = _v("LOCAL_MODEL_BIG")          # 本地备选大模型名
    CLOUD_MODEL = _v("CLOUD_MODEL")                  # 云端模型名
    # 云端 key / 地址留空则沿用 .env 里已有的 api / yuan
    CLOUD_API_KEY = _v("CLOUD_API_KEY") or os.getenv("api", "")
    CLOUD_API_URL = _v("CLOUD_API_URL") or os.getenv("yuan", "")
    SOURCE = _v("MODEL_SOURCE").lower()              # 当前用哪个：local=Ollama / llamacpp / cloud=云端
    # llama.cpp 的 llama-server 只提供 OpenAI 兼容端点，没有 Ollama 那套
    # /api/show、/api/ps，也就没有显存卸载和档位探测——只留地址和模型别名
    LLAMACPP_HOST = _v("LLAMACPP_HOST").rstrip("/")
    LLAMACPP_MODEL = _v("LLAMACPP_MODEL")
    THINK = normalize_think(_v("THINK"))            # 深度思考档位：off/on/low/medium/high/max
    PROMPT_NAME = _v("PROMPT_NAME")                  # 提示词方案名，切换用
    CHECK_CONNECT = _v("CHECK_CONNECT")              # 连接检查地址，留空则用当前所选模型自检
    MEMORY_ROUNDS = int(_v("MEMORY_ROUNDS") or 20)    # 携带最近多少轮对话参与生成
    NUM_PREDICT = int(_v("MODEL_NUM_PREDICT") or 8192)  # 单次生成 token 上限，防无限输出

    client = OpenAI(base_url=OLLAMA_HOST + "/v1/", api_key="ollama")


_load_config()                                      # 导入即读一次，保持原有启动行为


# 模型思考能力探测缓存：模型名 -> 是否支持 thinking。
# Ollama /api/show 的 capabilities 里没有 'thinking' 的模型（local-model-example
# 这类提示词反推模型就是），构造时硬传 reasoning=true 会被 Ollama
# 400 "does not support thinking" 整份拒收——表现为「模型明明在本地，
# 一聊天就失败」。探测一次缓存住，自动降级，用户切模型不用管 .env 的 THINK。
_THINK_SUPPORT: dict[str, bool] = {}


def _model_supports_thinking(name: str) -> bool:
    """探测 Ollama 模型是否支持 thinking；探测失败默认支持（让 Ollama 自己报错）。"""
    if name in _THINK_SUPPORT:
        return _THINK_SUPPORT[name]
    ok = True
    try:
        import httpx

        r = httpx.post(f"{OLLAMA_HOST}/api/show", json={"model": name}, timeout=5)
        if r.status_code == 200:
            ok = "thinking" in (r.json().get("capabilities") or [])
    except Exception:  # noqa: BLE001 — 探测不了就不拦，按原样传
        pass
    _THINK_SUPPORT[name] = ok
    return ok


# 模型工具能力探测缓存：模型名 -> 是否支持 tools。
# 与上面 thinking 是同一类坑、同一套解法：agent 默认挂 ALL_TOOLS（天气），
# 遇到 capabilities 里没有 'tools' 的模型（实测 local-model-example
# 就是，8 个本地模型里只有它不支持），Ollama 直接 400
# "does not support tools" 整份拒收——表现为「模型在本地、一聊天就失败」。
# 探测一次缓存住，不支持就构建不带工具的 agent：宁可少个天气功能，
# 也别让整个聊天瘫掉（YYYY-MM-DD 用户实测踩到）。
_TOOL_SUPPORT: dict[str, bool] = {}


def _model_supports_tools(name: str) -> bool:
    """探测 Ollama 模型是否支持 tools；探测失败默认支持（让 Ollama 自己报错）。"""
    if name in _TOOL_SUPPORT:
        return _TOOL_SUPPORT[name]
    ok = True
    try:
        import httpx

        r = httpx.post(f"{OLLAMA_HOST}/api/show", json={"model": name}, timeout=5)
        if r.status_code == 200:
            ok = "tools" in (r.json().get("capabilities") or [])
    except Exception:  # noqa: BLE001 — 探测不了就不拦，按原样挂工具
        pass
    _TOOL_SUPPORT[name] = ok
    return ok


def model_supports_tools() -> bool:
    """当前生效的模型支不支持 tools（对外入口，带缓存）。

    云端模型一律返回 True：工具支持由服务方决定，本地探测不到，
    别因为猜错就把用户的功能砍了。
    """
    if SOURCE != "local":
        return True
    return _model_supports_tools(LOCAL_MODEL)


def ollama(name, think):                        # 本地模型统一出厂口
    """必须走 ollama 原生接口，OpenAI 兼容端点(/v1)不透传 think 参数，开关会失效。"""
    level = resolve_think(name, think)          # 钳到该模型真正支持的档位
    if level != OFF and not _model_supports_thinking(name):
        # 模型压根没有思考能力（capabilities 里没有 thinking），降级而不是硬闯——
        # Ollama 对这类模型直接 400，整份请求死掉，前端只看到一句「调用失败」。
        level = OFF
    # Ollama 只认 JSON 布尔：off/开必须传 True/False，档位才传字符串。
    # 传字符串 "true" 会被 400 拒（实测），所以这里必须分清。
    reasoning = False if level == OFF else (True if level == ON else level)
    return ChatOllama(
        model=name,                              # 模型名
        base_url=OLLAMA_HOST,                    # 本地 ollama 服务
        temperature=TEMPERATURE,                 # 温度
        top_p=TOP_P,                             # 核采样
        repeat_penalty=REPEAT,                   # 重复惩罚
        num_ctx=NUM_CTX,                         # 上下文窗口
        reasoning=reasoning,                     # 深度思考档位，由 THINK 决定（会按模型钳制）
        keep_alive=KEEP_ALIVE,                   # 常驻显存时长
        num_predict=NUM_PREDICT,                 # 单次生成上限，防模型不吐结束符时无限跑
        validate_model_on_init=False,            # 启动不校验，省一次网络往返
    )


def qwen():                                      # 云端模型
    # 默认关深度思考：qwen3/千问系走 enable_thinking 开关（DashScope 兼容模式），
    # deepseek-chat 本来就不思考、不吃这个参数（服务端忽略，不报错）。
    # 思考链会让首字延迟暴涨，聊天页默认要的是快；要思考就换 reasoner 模型名。
    return init_chat_model(
        model=CLOUD_MODEL,                       # 云端模型名
        model_provider="openai",                 # OpenAI 兼容协议
        api_key=CLOUD_API_KEY,                   # key
        base_url=CLOUD_API_URL,                  # 接口地址
        temperature=CTEMPERATURE,                # 温度
        extra_body={"enable_thinking": False},   # 关深度思考（认这参数的云端才生效）
    )


def llamacpp():                                  # 本地 llama.cpp（llama-server）
    """llama-server 只暴露 OpenAI 兼容端点，按云端那套协议接。

    与 qwen() 的差别：
    - 地址固定本机，模型别名由 llama-server 启动时的 --alias 决定，
      所以配置里存的是一个「别名」而不是 Ollama 那种仓库名
    - llama-server 不校验鉴权，但 OpenAI SDK 要求 api_key 非空，给个占位值
    - num_ctx / repeat_penalty 是 llama-server 启动参数，请求里传了也没用，
      这里不传——免得用户以为滑杆能改上下文
    - 温度反过来：它既是启动参数也是请求参数，请求里的那个才作数。
      值从该模型的 configh/<别名>.json 现读（每个模型自己一份，不同上下文
      长度的模型不该共用 .env 里那个全局温度）。读不到才回落到 MODEL_TEMPERATURE。

    **实际连的端口以「正在跑的进程」为准**：.env 里那个地址是「下次启动该用哪个
    端口」，可后端重启、用户改端口之后，还在跑的那个实例往往停在别的端口上。
    这时如果死认 .env，就会满显存却连不上（用户 YYYY-MM-DD 报的正是这个）。
    所以这里先用进程把活着的实例认回来，认不到才用配置里的地址。
    """
    global LLAMACPP_HOST

    live = llamacpp_conf.running_host(LLAMACPP_HOST)
    if live:
        LLAMACPP_HOST = live
    temperature = llamacpp_conf.temperature_of(LLAMACPP_MODEL)
    return init_chat_model(
        model=LLAMACPP_MODEL or "local-model",
        model_provider="openai",
        api_key="llama",
        base_url=f"{LLAMACPP_HOST}/v1",
        temperature=TEMPERATURE if temperature is None else temperature,
    )


def wen():                                       # 本地主力模型
    """create_agent(model=...) 要的是 ChatModel 实例，不能用 OpenAI client 直接传。"""
    return ollama(LOCAL_MODEL, THINK)


def build_model():                               # 按 MODEL_SOURCE 造出当前该用的那个模型
    if SOURCE == "llamacpp":
        return llamacpp()
    return wen() if SOURCE == "local" else qwen()


def active_model() -> str:                       # 当前真正在用的模型名（三种来源同一口径）
    if SOURCE == "llamacpp":
        return LLAMACPP_MODEL
    return LOCAL_MODEL if SOURCE == "local" else CLOUD_MODEL


def current():                                   # 返回当前生效的配置，给前端面板读
    # cloud_api_key 只给「是否已配置」这个结论，不把密钥明文往外传
    return {"source": SOURCE, "local_model": LOCAL_MODEL, "cloud_model": CLOUD_MODEL,
            "llamacpp_model": LLAMACPP_MODEL, "llamacpp_host": LLAMACPP_HOST,
            "active_model": active_model(),
            "temperature": TEMPERATURE, "cloud_temperature": CTEMPERATURE, "top_p": TOP_P,
            "repeat_penalty": REPEAT, "num_ctx": NUM_CTX, "keep_alive": KEEP_ALIVE,
            "ollama_host": OLLAMA_HOST, "think": THINK,
            "think_levels": levels_for(LOCAL_MODEL),   # 前端只列该模型真支持的档位
            "prompt_name": PROMPT_NAME,
            "check_connect": CHECK_CONNECT, "memory_rounds": MEMORY_ROUNDS,
            "num_predict": NUM_PREDICT,
            "cloud_api_url": CLOUD_API_URL, "cloud_api_key": bool(CLOUD_API_KEY)}


def reload(env_path: str = ""):                  # 改完 .env 后重新读一遍并重建模型实例
    """热重载：让前端保存的模型设置立刻生效，不必重启机器人。

    做三件事：
    1. 用 override=True 重新载入 .env（否则已存在的环境变量会盖住新值）
    2. 重跑 _load_config() 刷新模块全局
    3. 重建 mod，并把新实例同步给已持有旧引用的调用方

    env_path 留空就用 _ENV_PATH（绝对路径）。传相对路径要小心当前工作目录，
    见 _ENV_PATH 上面的注释——这里踩过一次「静默读不到文件」的坑。

    返回重建后的配置字典，供接口直接回给前端。
    """
    global mod
    old = mod
    load_dotenv(env_path or str(_ENV_PATH), override=True)   # 必须 override，否则旧值优先
    _load_config()
    mod = build_model()
    # 把新实例还给所有还攥着旧引用的模块（agent/builder.py 在 import 时
    # `from model.settings import mod`，拿到的就是那个旧对象）。不还回去，
    # 设置页改温度/深度思考/上下文全都只写在 .env 上，模型压根没收到——
    # 表现为「参数保存成功、界面也变了，就是不生效」。
    # 按「值是不是那个旧对象」来认模块，不写死模块名：重命名、拆包都不会再漏。
    for module in list(sys.modules.values()):
        try:
            if getattr(module, "mod", None) is old:
                module.mod = mod
        except Exception:  # noqa: BLE001 — 个别模块的 __getattr__ 可能抛异常，跳过即可
            continue
    return current()


mod = build_model()                              # 按 MODEL_SOURCE 决定当前用本地还是云端
