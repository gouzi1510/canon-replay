"""模型配置参数的唯一定义处。

原来这张表塞在 model/settings.py 里（DEFAULT = {...}），一格两格地长到
二十多项，读代码的人得在参数解析的逻辑里翻默认值。这里把它搬出来，
拆成三块各自负责：

    defaults.py  一张 DEFAULTS 表（键 -> 默认值字符串），设置页「恢复默认」按它写回
    fields.py    每个参数的元数据（标签、范围、步进、单位），前端滑杆照它渲染
    thinking.py  深度思考档位：每个模型支持哪几档，以及归一化/降级规则
    names.py     模型展示名：下拉框里给人看的中文别名，保存的仍是真名
    llamacpp_conf.py  llama.cpp 的 configh/*.json 读取器（model/ 与 web_api/ 共用）

model/settings.py 从这里读，web_api 只读这里的元数据往前端下发——
**默认值只有这一处**，别再在别处数一遍。
"""

from model_config import llamacpp_conf
from model_config.defaults import DEFAULTS, DEFAULT
from model_config.fields import FIELDS, field_specs
from model_config.names import (
    ALIASES,
    DISPLAY_ORDER,
    HIDDEN_MODELS,
    display_name,
    is_hidden,
    model_sort_key,
)
from model_config.thinking import (
    THINK_LEVELS,
    THINK_LABELS,
    OFF,
    ON,
    levels_for,
    normalize_think,
    resolve_think,
)

__all__ = [
    "DEFAULTS",
    "DEFAULT",
    "FIELDS",
    "OFF",
    "ON",
    "THINK_LEVELS",
    "THINK_LABELS",
    "ALIASES",
    "DISPLAY_ORDER",
    "HIDDEN_MODELS",
    "field_specs",
    "display_name",
    "is_hidden",
    "model_sort_key",
    "levels_for",
    "llamacpp_conf",
    "normalize_think",
    "resolve_think",
]