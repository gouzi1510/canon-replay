"""ComfyUI 跨模块共享状态。

**为什么单独开一个文件**（本文件存在的全部理由）：

进度接口 progress.py 需要读「最近一次提交 prompt 的时刻」，用来给
ComfyUI 日志缓冲划一条新鲜度下限；而给这个时刻赋值的是另一个模块
proxy.py（提交 /prompt 的地方）。两侧都在各自模块里`global` 同一个
名字，看起来共享、实际是两个毫不相干的对象——Python 的 `global`
对不存在的名字不会报错，只会默默在当前模块新建一个。

后果是progress.py 永远读到自己的 0.0 → cutoff 恒为 0 → 日志缓冲里
上一轮收尾的「4/4 [01:16<00:00]」永远不会被拦掉，新一轮还在加载
模型时进度条就显示上一轮的完成状态，计时直接造假。

（这个 bug 真实发生过：两个模块各自`global` 同名变量，谁也看不见谁。）

要改这个文件之外的进度逻辑时，请把 proxy 侧的赋值改成
mark_prompt_submitted()，别再回到 proxy.py 里写 global。
"""

import time

# 最近一次成功提交 prompt 的时刻（epoch 秒）。0.0 = 本进程还没提交过。
_last_prompt_at: float = 0.0

# 日志新鲜度窗口：提交后这段时间内产生的日志行才算本轮的。
# 留10 秒余量——ComfyUI 写日志与收到 HTTP 响应之间有延迟，
# 卡太紧会把本轮最早的几行误判成上一轮的。
_FRESH_WINDOW_SEC = 10.0


def mark_prompt_submitted() -> None:
    """proxy侧调用：记下本次提交时刻，作为日志 cutoff 的起点。"""
    global _last_prompt_at
    _last_prompt_at = time.time()


def prompt_cutoff() -> float:
    """progress 侧调用：返回日志新鲜度下限（epoch 秒）。

    从未提交过 prompt（后端重启后接续跑的场景）时返回 0.0，
    调用方据此全部放行。
    """
    if _last_prompt_at <= 0:
        return 0.0
    return time.time() - _FRESH_WINDOW_SEC