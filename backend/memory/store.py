"""会话记忆（短期上下文）。

纯进程内存：{会话: {messages: [{role, content, reasoning, panel}], last_active}}，
不落盘、重启即空——换来的是零 IO 与零延迟。

三条硬约定：
1. 不做自动清理（隔夜再回来的对话凭空消失，比多占几十 MB 内存难接受得多）；
2. 只有模型真正回上话的轮次才写入（用户+助手成对），绝不留下「已读不回」的孤悬消息；
3. reasoning 只给网页回显用，拼上下文时由 get_messages() 剥掉，不回灌模型。

**panel 字段（YYYY-MM-DD 新增）**：GM 每轮回复里的【状态面板】被抽出来
单独存（见 worldbook/panel.py），正文里不再有面板——省 30% 上下文。
抽出来的那份挂在消息上，让「往回翻历史能看到当时的面板」成立。
它只是**回显用**，不参与拼上下文（get_messages 只取 role/content）。
"""


import asyncio
import gc
import logging
import os
import time
from typing import Any, Dict, List, Tuple

logger = logging.getLogger("canon-replay.cache")

# ────────────── 配置项 ──────────────

# 缓存过期时间（秒）：30 分钟未活跃即视为过期（只用于统计展示，
# 不做自动删除——用户明确要求「记忆不要自动清理，我有手动清理」，见头部注释）
CACHE_TTL = 30 * 60

# 记忆轮数的默认值：读不到 qwen_mod 配置时用它
DEFAULT_ROUNDS = 20


def current_rounds() -> int:
    """当前生效的记忆轮数。

    每次调用都重新读qwen_mod 的全局，而不是用导入时算好的常量——
    前端改完「记忆填参」要能立刻生效，不必重启机器人。
    """
    try:
        from model.settings import MEMORY_ROUNDS
        return max(1, int(MEMORY_ROUNDS))
    except Exception:                            # qwen_mod 不在路径上时给个保底值
        try:
            return max(1, int(os.getenv("MEMORY_ROUNDS", DEFAULT_ROUNDS) or DEFAULT_ROUNDS))
        except ValueError:
            return DEFAULT_ROUNDS


# ────────────── 内部存储 ──────────────

# {user_id: {"messages": [{"role","content","reasoning","panel"}], "last_active": 时间戳}}
# reasoning 是助手消息的深度思考文本——只用于网页回显，不回灌模型上下文
# panel 是该轮抽离出的角色面板——同样只用于回显，不回灌模型上下文
_user_cache: Dict[str, dict] = {}
_cache_lock = asyncio.Lock()


# ────────────── 缓存操作 ──────────────


async def get_messages(user_id: str) -> List[Tuple[str, str]]:
    """获取指定用户的对话历史副本（(role, content) 元组），不存在则返回空列表。

    供智能体拼上下文用——深度思考不回灌模型，这里故意剥掉。
    """
    async with _cache_lock:
        entry = _user_cache.get(user_id)
        if not entry:
            return []
        entry["last_active"] = time.time()
        return [(str(m["role"]), str(m["content"])) for m in entry["messages"]]


async def get_messages_full(user_id: str) -> List[dict]:
    """获取带深度思考的完整消息副本，供网页历史接口回显。"""
    async with _cache_lock:
        entry = _user_cache.get(user_id)
        if not entry:
            return []
        entry["last_active"] = time.time()
        return [
            {
                "role": str(m["role"]),
                "content": str(m["content"]),
                "reasoning": str(m.get("reasoning", "") or ""),
                # 该轮抽离出的角色面板（没有就是空 dict，前端按可选处理）
                "panel": m.get("panel") or {},
            }
            for m in entry["messages"]
        ]


async def add_message(
    user_id: str,
    role: str,
    content: str,
    reasoning: str = "",
    panel: dict | None = None,
) -> None:
    """添加一条消息到对应用户的缓存。

    role: "user" | "assistant" | "system"
    reasoning: 助手的深度思考文本（仅回显用，可空）
    panel: 该轮抽离出的角色面板（仅回显用，可空）
    """
    async with _cache_lock:
        if user_id not in _user_cache:
            _user_cache[user_id] = {
                "messages": [],
                "last_active": time.time(),
            }
        entry = _user_cache[user_id]
        entry["messages"].append(
            {
                "role": role,
                "content": content,
                "reasoning": reasoning or "",
                "panel": panel or {},
            }
        )
        # 截断，只保留最近 N 轮（user + assistant 各算一条，所以上限是轮数的两倍）
        entry["messages"] = entry["messages"][-current_rounds() * 2:]
        entry["last_active"] = time.time()


async def set_messages(user_id: str, messages: List[dict]) -> None:
    """整体替换指定会话的消息（「会话设置」页恢复存档专用）。

    故意**不**按轮数截断：用户点名恢复的就是完整存档，截了等于恢复
    出残废上下文；模型那头的长度约束由拼提示词的地方自己兜。
    """
    cleaned = [
        {
            "role": str(m.get("role")),
            "content": str(m.get("content") or ""),
            "reasoning": str(m.get("reasoning") or ""),
            # 面板从存档带回来（存档是消息快照，面板是它的附带物）
            "panel": m.get("panel") or {},
        }
        for m in messages
        if isinstance(m, dict) and m.get("role") in ("user", "assistant", "system")
    ]
    async with _cache_lock:
        _user_cache[user_id] = {
            "messages": cleaned,
            "last_active": time.time(),
        }


async def pop_last(user_id: str, count: int = 1) -> List[dict]:
    """从末尾弹出指定条数的消息并返回（「重新生成」前先摘掉旧的一轮）。

    返回的是被弹出的消息副本（带 role/content/reasoning），弹空了就是空表。
    """
    async with _cache_lock:
        entry = _user_cache.get(user_id)
        if not entry or count <= 0:
            return []
        popped = entry["messages"][-count:]
        entry["messages"] = entry["messages"][:-count]
        entry["last_active"] = time.time()
        return [dict(m) for m in popped]


async def delete_turn(user_id: str, index: int) -> dict[str, Any] | None:
    """删除一轮对话：user + assistant 成对走。

    index 是这一轮里**任意一条**的下标——前端选中 user 气泡或 assistant
    气泡都行，落到的都是同一对。返回 {"deleted": [i, j]}；找不到配对
    （越界/角色不齐）返回 None，让接口层报 404 而不是静默乱删。
    """
    async with _cache_lock:
        entry = _user_cache.get(user_id)
        if not entry:
            return None
        msgs = entry["messages"]
        if index < 0 or index >= len(msgs):
            return None
        if msgs[index]["role"] == "user":
            i, j = index, index + 1
        elif msgs[index]["role"] == "assistant":
            i, j = index - 1, index
        else:
            return None
        if j >= len(msgs) or msgs[i]["role"] != "user" or msgs[j]["role"] != "assistant":
            return None
        del msgs[i : j + 1]
        entry["last_active"] = time.time()
        return {"deleted": [i, j]}


async def delete_turns(user_id: str, indexes: List[int]) -> int:
    """批量删轮：传入若干消息下标（user/assistant 都行，自动配成对），
    一次性从大到小删，避免删一条后面下标全位移。返回删除的轮数。"""
    async with _cache_lock:
        entry = _user_cache.get(user_id)
        if not entry:
            return 0
        msgs = entry["messages"]
        pairs: set = set()
        for idx in indexes:
            if idx < 0 or idx >= len(msgs):
                continue
            if msgs[idx]["role"] == "user":
                i, j = idx, idx + 1
            elif msgs[idx]["role"] == "assistant":
                i, j = idx - 1, idx
            else:
                continue
            if j < len(msgs) and msgs[i]["role"] == "user" and msgs[j]["role"] == "assistant":
                pairs.add((i, j))
        for i, j in sorted(pairs, reverse=True):
            del msgs[i : j + 1]
        if pairs:
            entry["last_active"] = time.time()
        return len(pairs)


async def extend_last_assistant(
    user_id: str,
    extra: str,
    extra_reasoning: str = "",
    panel: dict | None = None,
) -> bool:
    """把续写的内容拼回最后一条 assistant（「续写」专用）。

    不新增消息——上下文里它仍是一条完整的回答；失败（没有可续的
    assistant）返回 False，接口层自行决定兜底。

    面板**整份替换**而不是合并：续写出来的是这一轮的完整状态，
    合并会让上一轮的面板残留项混进来。
    """
    async with _cache_lock:
        entry = _user_cache.get(user_id)
        if not entry or not entry["messages"]:
            return False
        last = entry["messages"][-1]
        if last["role"] != "assistant":
            return False
        last["content"] = str(last.get("content") or "") + extra
        last["reasoning"] = str(last.get("reasoning") or "") + (extra_reasoning or "")
        if panel:
            last["panel"] = panel
        entry["last_active"] = time.time()
        return True


async def dump_all() -> List[dict]:
    """导出全部用户/会话的当前记忆，供网页「上下文查看」面板展示。

    只读快照：**不刷新 last_active**——查看记忆不该给本该过期的缓存续命。
    返回按最近活跃倒序排列，每个会话带完整消息列表。
    """
    async with _cache_lock:
        sessions: List[dict] = []
        for user_id, entry in _user_cache.items():
            messages = [
                {
                    "role": str(m["role"]),
                    "content": str(m["content"]),
                    "reasoning": str(m.get("reasoning", "") or ""),
                    "panel": m.get("panel") or {},
                }
                for m in entry.get("messages", [])
            ]
            sessions.append(
                {
                    "session_id": str(user_id),
                    "last_active": float(entry.get("last_active", 0)),
                    "message_count": len(messages),
                    "messages": messages,
                }
            )
    sessions.sort(key=lambda item: item["last_active"], reverse=True)
    return sessions


async def clear_user(user_id: str) -> bool:
    """手动清理指定用户的缓存，返回是否成功清理。"""
    async with _cache_lock:
        if user_id in _user_cache:
            del _user_cache[user_id]
            logger.info("已清理用户 %s 的缓存", user_id)
            return True
        return False


async def clear_all() -> int:
    """清空全部用户缓存，返回清理的用户数。"""
    async with _cache_lock:
        count = len(_user_cache)
        _user_cache.clear()
        logger.info("已手动清空全部缓存，共 %d 个用户", count)
        return count


async def clear_expired() -> int:
    """清理超过 CACHE_TTL 未活跃的用户缓存，返回清理数量。"""
    now = time.time()
    expired: List[str] = []

    async with _cache_lock:
        for user_id, entry in list(_user_cache.items()):
            if now - entry["last_active"] > CACHE_TTL:
                expired.append(user_id)
        for user_id in expired:
            del _user_cache[user_id]

    if expired:
        logger.info(
            "自动清理 %d 个过期缓存（超过 %d 秒未活跃）", len(expired), CACHE_TTL
        )
    return len(expired)


def get_stats() -> dict:
    """返回当前缓存统计信息（只读，线程不安全仅用于监控）。"""
    now = time.time()
    total_users = len(_user_cache)
    total_messages = sum(len(v["messages"]) for v in _user_cache.values())
    expired_users = sum(
        1 for v in _user_cache.values() if now - v["last_active"] > CACHE_TTL
    )
    return {
        "total_users": total_users,
        "total_messages": total_messages,
        "expired_users": expired_users,
    }


# ────────────── 强制内存回收 ──────────────


def force_gc(generation: int = 2) -> int:
    """强制运行 Python 垃圾回收。

    generation: 0(年轻代) / 1(中年代) / 2(全量)，默认 2
    返回回收前对象数 - 回收后对象数（估算释放量）。
    """
    before = len(gc.get_objects())
    gc.collect(generation)
    after = len(gc.get_objects())
    freed = max(0, before - after)
    logger.info("GC generation=%d 完成，估算释放对象: %d", generation, freed)
    return freed
