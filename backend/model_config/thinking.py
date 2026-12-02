"""深度思考档位：哪些模型吃哪几档，以及归一化与降级规则。

## 为什么要分级

部分模型服务里 `think` 不只是开关，还接受 low / medium / high / max。
但不是每个模型都吃全部档位：实测用 400 拒收的方式就能筛出来
（`invalid think value`）。下表是示例数据，请按自己实测结果替换。

## 三个必须记住的坑

1. **`think` 传字符串 "true"/"false" 可能被拒**（有些服务只认 JSON 布尔），
   所以「开/关」优先传布尔值，「档位」才传字符串。
2. **等级是思考预算上限，不是字数控制**：同一次请求不同档位的字数并不严格单调。
   别拿它当「让它想 N 字」的旋钮。
3. **不支持等级的模型收到 high 可能整份请求被拒**（不是忽略），
   所以前端要按模型只列它支持的档位，后端也要兜一道钳制。
"""

OFF = "off"   # 关闭深度思考
ON = "on"     # 开启，但用模型默认力度

THINK_LEVELS = ["low", "medium", "high", "max"]

THINK_LABELS = {
    "low": "低",
    "medium": "中",
    "high": "高",
    "max": "极致",
}

# 模型名（小写，不含 :latest） -> 支持的档位。空列表 = 压根不支持思考。
# 示例数据，请按自己部署的模型实测后替换。
_LEVELS_BY_MODEL = {
    "local-model-9b-instruct": ["low", "medium", "high", "max"],
    "local-model-27b-thinking": ["low", "medium"],
    "local-model-35b-pro": ["low", "medium", "high", "max"],
    "local-model-26b-vision": ["low", "medium", "high", "max"],
    "local-model-40b-tool": [],
}

# 表里没登记的模型：默认按「支持思考」处理，给全部档位。
# 宁可选少了也不能选错——选了模型不吃的档位，服务可能把整份请求拒掉。
_FALLBACK_LEVELS = ["low", "medium", "high", "max"]

_TRUE_WORDS = {"true", "1", "yes", "on"}
_FALSE_WORDS = {"false", "0", "no", "off"}


def normalize_think(value) -> str:
    """把 .env / 接口里的各种写法归一成 off / on / low / medium / high / max。

    老配置里的 THINK=true|false 必须还能读——升级后不该突然变行为。
    """
    text = str(value or "").strip().lower()
    if text in _FALSE_WORDS or not text:
        return OFF
    if text in _TRUE_WORDS:
        return ON
    if text in THINK_LEVELS:
        return text
    return ON  # 认不出来的值退回「开」，总比静默关掉思考好


def levels_for(model: str) -> list[str]:
    """查某个模型支持哪几档（查不到就按保守的默认档位给）。"""
    name = (model or "").split(":")[0].strip().lower()
    if not name:
        return []
    return _LEVELS_BY_MODEL.get(name, _FALLBACK_LEVELS)


def resolve_think(model: str, value) -> str:
    """把配置值钳到该模型真正支持的范围里。

    - 模型不支持思考 → off
    - 模型不支持这个档位 → 往下退到它支持的最高一档（总比整份请求被拒掉好）
    """
    level = normalize_think(value)
    supported = levels_for(model)
    if level == OFF:
        return OFF
    if not supported:
        return OFF
    if level == ON:
        return ON          # 布尔「开」任何支持思考的模型都认
    if level in supported:
        return level
    below = [lv for lv in THINK_LEVELS if lv in supported and lv != "max" and THINK_LEVELS.index(lv) <= THINK_LEVELS.index(level)]
    return below[-1] if below else ON
