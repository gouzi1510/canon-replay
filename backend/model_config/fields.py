"""参数元数据：前端滑杆按这份渲染，不再各写一套。

以前温度、重复惩罚、上下文、记忆轮数这四个滑杆的 min/max/step 是**写死在
SettingsView 里**的，后端另有一份 `_validate` 校验范围。两边迟早对不上——
前端拖到能存的值、后端一存就 400，或者反过来悄悄放行。

现在范围只有一个出处：这里。前端从 /api/config/model/schema 拿，
后端保存时也拿同一份去钳制。
"""


FIELDS = [
    {
        "key": "temperature",
        "env": "MODEL_TEMPERATURE",
        "label": "模型温度 temperature",
        "hint": "越低越严谨，越高越发散",
        "min": 0.0,
        "max": 2.0,
        "step": 0.01,
        "digits": 2,
        "scope": "local",   # local=只作用于本地模型 / cloud=只作用于云端 / both
    },
    {
        "key": "repeat_penalty",
        "env": "MODEL_REPEAT_PENALTY",
        "label": "重复惩罚 repeat_penalty",
        "hint": "大于 1 时抑制重复活句",
        "min": 0.5,
        "max": 2.0,
        "step": 0.01,
        "digits": 2,
        "scope": "local",
    },
    {
        "key": "num_ctx",
        "env": "MODEL_NUM_CTX",
        "label": "上下文窗口 num_ctx",
        "hint": "数值越大，能记住的对话越多",
        "min": 8192,
        "max": 131072,
        "step": 1024,
        "digits": 0,
        "scope": "local",
        # 下限 8192 是硬约束：qwen3 系列在过小的窗口下 rope 缩放明显劣化，
        # 出来的句子会开始胡言乱语。绕过 UI 直接打接口也要挡住，所以写在这里。
    },
    {
        "key": "memory_rounds",
        "env": "MEMORY_ROUNDS",
        "label": "记忆填参 memory_rounds",
        "hint": "携带最近多少轮对话作为记忆参与生成",
        "min": 1,
        "max": 100,
        "step": 1,
        "digits": 0,
        "scope": "local",
    },
]

_BY_KEY = {f["key"]: f for f in FIELDS}


def field_specs(scope: str | None = None) -> list[dict]:
    """给前端下发的参数规格；scope 过滤掉不属于当前 provider 的滑杆。"""
    if scope is None:
        return FIELDS
    return [f for f in FIELDS if f.get("scope") in (scope, "both")]
