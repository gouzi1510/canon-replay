"""Ollama 服务地址。

四个模块都要用（模型加载、模型状态、Ollama 进程管控、系统状态、ComfyUI 预检），
所以收在 core 里只读一次 .env，别处别再各读一遍。
"""

from web_api import config_store as cs

import httpx

_DEFAULT_HOST = "http://127.0.0.1:11434"


def ollama_host() -> str:
    """从 .env 读 Ollama 地址（纯文件读取，无副作用）。"""
    return cs.read_env().get("OLLAMA_HOST", "").strip() or _DEFAULT_HOST
def loaded_models() -> set[str]:
    """当前蹲在显存里的模型名（去掉 :latest 便于比较），拿不到就返回空集。"""
    try:
        host = ollama_host()
        resp = httpx.get(f"{host}/api/ps", timeout=4.0)
        names = {m.get("name", "") for m in resp.json().get("models", [])}
        return {n.split(":")[0] for n in names if n}
    except Exception:  # noqa: BLE001
        return set()


def unload_model(name: str) -> bool:
    """让 Ollama 立刻把指定模型从显存/内存里释放掉。

    keep_alive=0 是 Ollama 的卸载姿势，但有两个**必须**注意的坑（都是实测踩出来的）：

    1. 请求里一定要带 prompt（空串即可）。少了它 Ollama 会把这次请求当成
       「用空输入自由生成」，实测能一路吐到 6 万多个 token 停不下来，把显卡占满、
       后续请求全部排队卡死。
    2. 再配一个 num_predict=1 兜底，保证最多只生成 1 个 token 就收尾。
       这样 Ollama 会直接回 done_reason="unload"，几毫秒完成、不产 token。

    另外先查 /api/ps：模型本来就不在显存里就别发请求了 ——
    否则等于「为了卸载它，先把它加载一遍」，纯属倒忙。

    失败一律吞掉返回 False——卸载只是优化，不能因为它把保存配置搞挂。
    """
    name = (name or "").strip()
    if not name:
        return False
    if name.split(":")[0] not in loaded_models():
        return False
    try:
        host = ollama_host()
        resp = httpx.post(
            f"{host}/api/generate",
            json={
                "model": name,
                "keep_alive": 0,
                "prompt": "",
                "num_predict": 1,
                "stream": False,
            },
            timeout=60.0,
        )
        return resp.status_code == 200
    except Exception:  # noqa: BLE001 - Ollama 没开也不该挡住保存
        return False


