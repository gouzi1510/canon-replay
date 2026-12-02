"""模型展示名：把模型仓库名换成给人看的中文别名。

## 为什么只做「展示名」不改真名

模型真名要原样进 .env、进模型 API、进 chat 请求——动真名等于让配置和模型对不上号。
所以这里只维护「真名 -> 展示名」的映射，下拉框显示别名，保存的仍是真名。

本文件内所有模型名均为示例占位符，请按自己部署的模型替换。

## 命名约定

- 思考型模型带「思考」后缀，专业版带「专业版」，普通版带「普通版」
- 数字段保留参数量与上下文长度，如 model-9b-96k = 9B / 96k 上下文
- 未登记的模型在 display_name 里按需生成展示名（首字母大写）
"""

# 真名（小写、不含 :latest 标签） -> 展示名（示例数据）
ALIASES = {
    "local-model-9b-instruct": "本地模型-通用9B",
    "local-model-27b-thinking": "本地模型-思考27B",
    "local-model-35b-pro": "本地模型-专业35B",
    "local-model-26b-vision": "本地模型-识图26B",
    "local-model-40b-tool": "本地模型-工具40B",
}

# 下拉框里的排列顺序；表里没有的新模型排在后面、按名称排。
DISPLAY_ORDER = [
    "local-model-9b-instruct",
    "local-model-27b-thinking",
    "local-model-35b-pro",
    "local-model-26b-vision",
    "local-model-40b-tool",
]


def display_name(model: str) -> str:
    """查展示名；没登记的原样返回，但首字母也会大写。"""
    raw = (model or "").split(":")[0].strip()
    hit = ALIASES.get(raw.lower())
    if hit:
        return hit
    return raw[:1].upper() + raw[1:] if raw else ""


# ── 识图（多模态）能力表 ─────────────────────────────────────
# 聊天页的上传按钮只对表内模型显示，后端也会按这张表把关——
# 换了新识图模型时往这里加一行就行，别处不用动。
VISION_MODELS = {
    "local-model-9b-instruct",
    "local-model-26b-vision",
}


def supports_vision(model: str) -> bool:
    """判断模型能否吃图；键口径与 display_name 一致（去 :latest 标签）。"""
    name = (model or "").split(":")[0].strip().lower()
    return name in VISION_MODELS


# ── 下拉黑名单 ─────────────────────────────────────────────
# 注册在模型服务里、但不进网页下拉的模型（如 embedding 模型）。
HIDDEN_MODELS = {
    "embedding-model",
}


def is_hidden(model: str) -> bool:
    """判断模型是否该从网页下拉隐藏；键口径与 display_name 一致（去 :latest）。"""
    name = (model or "").split(":")[0].strip().lower()
    return name in HIDDEN_MODELS


def model_sort_key(model: str) -> tuple[int, str]:
    """下拉排序键：按 DISPLAY_ORDER 定位次，没登记的往后按名称排。"""
    name = (model or "").split(":")[0].strip().lower()
    try:
        return (DISPLAY_ORDER.index(name), name)
    except ValueError:
        return (len(DISPLAY_ORDER), name)
