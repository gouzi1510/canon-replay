"""默认配置表：键 -> 默认值字符串。

「恢复默认」按钮就是把这份表写回 .env，所以改默认值只需要改这里。
值一律用字符串（跟 .env 的形态对齐），解析在 model/settings.py 里做——
别在这里写 int()/float()，一旦某个默认值写错格式，加载时才会炸，
不如等解析那一步统一报错。

MODEL_NUM_PREDICT 是硬上限：部分改造模型偶发「不吐结束符」，
可能一路生成到很长把显卡吃满、后续请求全排队。
有它兜底，最坏情况也就是回答被截断（done_reason=length），不至于拖垮服务。

下面的模型名均为示例占位符，请按自己部署的模型替换。
"""

DEFAULTS = {
    # ── 本地（Ollama）──
    "LOCAL_MODEL": "local-model-9b-instruct",
    "LOCAL_MODEL_BIG": "local-model-27b-thinking",
    "OLLAMA_HOST": "http://127.0.0.1:11434",
    "MODEL_TEMPERATURE": "0.7",
    "MODEL_TOP_P": "0.9",
    "MODEL_REPEAT_PENALTY": "1.1",
    "MODEL_NUM_CTX": "32768",
    "MODEL_KEEP_ALIVE": "10m",
    "MODEL_NUM_PREDICT": "8192",

    # ── 本地 llama.cpp（llama-server 的 OpenAI 兼容端点）──
    # 上下文/重复惩罚这类参数是 llama-server 启动时定的，这里只管端口和模型别名
    "LLAMACPP_HOST": "http://127.0.0.1:11444",
    # 默认模型：配置目录里必须有同名 json，
    # 否则「恢复默认」后模型名对不上任何配置，设置页会显示成一个选不中的空值
    "LLAMACPP_MODEL": "local-model-9b-instruct",

    # ── 云端（OpenAI 兼容）──
    "MODEL_SOURCE": "local",
    "CLOUD_MODEL": "cloud-model-example",
    "CLOUD_API_KEY": "",
    "CLOUD_API_URL": "",
    "CLOUD_TEMPERATURE": "0.7",

    # ── 智能体行为 ──
    "THINK": "on",          # 深度思考：off=关 / on=开（用模型默认力度）/ low|medium|high|max
    "MEMORY_ROUNDS": "20",  # 携带最近多少轮对话参与生成（1 轮 = 2 条消息）
    "PROMPT_NAME": "default",
    "CHECK_CONNECT": "",
    "RESTORE_DEFAULT": "false",
}

DEFAULT = DEFAULTS  # 旧名字，model/settings.py 和 web_api 都还在用
