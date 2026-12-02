"""把GM当前启用的模型同步到 AstrBot 机器人。

## 为什么需要它

GM（网页）和 AstrBot（QQ 机器人）是两套独立程序，各有各的模型配置。
用户在设置页切了模型，机器人那边还停在旧模型上——要么答非所问，要么报
「未找到任何可用的对话模型」。本模块让网页一保存，机器人立刻跟进。

## 同步口径（用户 YYYY-MM-DD 修正）

「AstrBot 的模型配置跟着GM网页走」——网页里有哪些模型，机器人那边就
**全部**列出来；网页当前启用哪个，机器人就默认用哪个。用户在 AstrBot 面板
可以自由切换，不会因为GM只选了一个就只看到一个。

> 早期版本写成「只保留一个」，是把需求理解窄了（用户原话是「跟随网页走的
> 模型配置」）。只留一个的副作用是：AstrBot 面板里只剩一条，想换模型还得
> 回GM改，反而不方便。

## 为什么优先走 HTTP 接口，而不是只写 cmd_config.json

AstrBot 运行期间**以内存里的配置为准**：任何一次面板/接口保存都会把内存整体
写回 `cmd_config.json`，把外部改文件的内容冲掉（YYYY-MM-DD 实测：外部写入 16 条，
一次 POST /providers 之后文件里只剩 2 条）。

所以同步走 AstrBot 自己的接口，内存与磁盘才会一致：
`POST /providers` 逐条建、`PUT /config-profiles/{id}` 设默认。

### 登录态怎么解决

接口要 JWT。启动器生成的账号密码存在 AstrBot 自己的库里，外部拿不到——
但 `cmd_config.json` 里就放着 `dashboard.jwt_secret`，用它按 HS256 自签一个
短期令牌即可（AstrBot 的校验只看 `username` + 签名 + 过期时间，见
`astrbot/dashboard/api/auth.py` 的 `require_dashboard_user`）。不引入 PyJWT 依赖，
标准库 hmac 手搓。

### 接口不可用时

回落成直接写文件（老做法）：机器人重启后生效，仍比不同步强。
两边都失败就静默跳过，绝不抛异常。

## 找不到 AstrBot 时怎么办

静默跳过、返回 None，绝不抛异常。AstrBot 是可选组件——没装、没开、装在别的
盘都是正常状态，不能因为同步失败就让「保存模型」这个核心功能报错。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from pathlib import Path
from typing import Any

# AstrBot 启动器把实例放在用户目录下，**不是**安装目录（安装目录只是程序本体，
# 实例数据全在 ~/.astrbot_launcher）。实测：
#   ~/.astrbot_launcher/instances/<uuid>/core/data/cmd_config.json
# 实例目录名（uuid）每次重装会变，所以按 glob 找，不写死。
_INSTANCES_DIR = Path.home() / ".astrbot_launcher" / "instances"
_ENV_OVERRIDE = "ASTRBOT_CONFIG"

# 与 AstrBot 的 provider 条目对齐：这类 provider 都能走 OpenAI 兼容协议，
# Ollama 的 /v1 正是如此，所以 type 固定为 openai_chat_completion
# （AstrBot 源码 core/provider/manager.py 按 type 找实现类）。
_PROVIDER_SOURCE_ID = "ollama_1"


def config_path() -> Path | None:
    """定位 AstrBot 的 cmd_config.json；找不到返回 None。

    查找顺序：
    1. `ASTRBOT_CONFIG` 环境变量（换机器 / 改目录时不用动代码）
    2. 启动器默认布局下最新的实例

    用 `max(mtime)` 而不是取第一个：多实例时应该跟随**最近动过的**那个，
    那才是用户正在用的。启动器建实例会新建目录，mtime 自然靠前。
    """
    override = os.getenv(_ENV_OVERRIDE, "").strip()
    if override:
        p = Path(override)
        return p if p.is_file() else None

    try:
        candidates = [p for p in _INSTANCES_DIR.glob("*/core/data/cmd_config.json") if p.is_file()]
    except OSError:
        return None
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def _read(path: Path) -> dict[str, Any]:
    """读配置。AstrBot 有两个坑：文件带 UTF-8 BOM，且用的是 CRLF。

    BOM 不处理会直接 JSONDecodeError（`utf-8` 解出来开头是 `\\ufeff`），
    这也是本模块用 `utf-8-sig` 而不是 `utf-8` 的原因。
    """
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write(path: Path, data: dict[str, Any]) -> None:
    """写回配置，保持 AstrBot 自己的格式（BOM + 2 空格缩进）。

    先写临时文件再 replace：同步失败时用户正在编辑的配置不至于变成半截 JSON,
    而那是 AstrBot 启动就会读的文件，坏了等于机器人起不来。
    """
    tmp = path.with_suffix(path.suffix + ".sync_tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8-sig")
    os.replace(tmp, path)


def _model_id(model: str) -> str:
    """把模型真名转成 AstrBot 的 provider id。

    只留字母数字下划线：id 会出现在 AstrBot 的 `/provider <序号>` 输出和日志里，
    带点和连字符不好读，也容易跟 AstrBot 自己的命名撞上。
    """
    raw = model.split(":")[0].lower()
    safe = "".join(c if c.isalnum() else "_" for c in raw).strip("_")
    return f"llm_{safe}"


def _ollama_models(api_base: str) -> list[str]:
    """列出 Ollama 上的全部模型名（带标签，如 `local-model-9b-instruct:latest`）。

    拿不到就返回空列表——调用方退化成「只写当前这一个」，
    绝不能因为列不到模型就让「保存模型」这个核心动作失败。
    """
    host = api_base.rstrip("/")
    if host.endswith("/v1"):
        host = host[: -len("/v1")]
    try:
        import httpx

        # trust_env=False：本机有 http_proxy 时，httpx 默认会把 127.0.0.1
        # 也交给代理，探测结果就是假死（踩过一次，见 memory YYYY-MM-DD）。
        with httpx.Client(timeout=5.0, trust_env=False) as c:
            r = c.get(f"{host}/api/tags")
            r.raise_for_status()
            return [m.get("name", "") for m in r.json().get("models", []) if m.get("name")]
    except Exception:  # noqa: BLE001 - 服务没起 / 版本不支持都按「列不到」处理
        return []


def _entry(model_full: str, api_base: str, *, enable: bool = False) -> dict[str, Any]:
    """一个 Ollama 模型对应的 AstrBot provider 条目。

    `enable` 默认 False：清单要全（面板里能看见 16 个），但**只开网页选中的
    那一个**（用户 YYYY-MM-DD 明确要求「除了我网页选中的模型其他的都关上」）。
    关掉的条目 AstrBot 启动时会跳过，日志里会有 `Provider xxx is disabled,
    skipping`，属正常现象。
    """
    return {
        "id": _model_id(model_full),
        "provider": "ollama",
        "type": "openai_chat_completion",
        "provider_type": "chat_completion",
        "model": model_full,
        "api_base": api_base,
        "key": ["ollama"],
        "enable": enable,
        "proxy": "",
        "custom_headers": {},
        "timeout": 120,
        "provider_source_id": _PROVIDER_SOURCE_ID,
    }


def _sig(items: list[dict[str, Any]]) -> list[tuple]:
    """比对用的指纹：id / 模型名 / 是否启用，顺序敏感。"""
    return [
        (p.get("id"), p.get("model"), bool(p.get("enable", True)))
        for p in items
    ]


def _mint_token(secret: str, username: str, ttl: int = 3600) -> str | None:
    """用 dashboard.jwt_secret 自签一个 HS256 令牌。

    不引 PyJWT：只要 header.payload.signature 三段 base64url，
    标准库 hmac + hashlib 就够，少一个依赖少一处版本冲突。
    """
    if not secret or not username:
        return None

    def _b64(raw: bytes) -> bytes:
        return base64.urlsafe_b64encode(raw).rstrip(b"=")

    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(json.dumps(
        {"username": username, "exp": int(time.time()) + ttl},
        separators=(",", ":"),
    ).encode())
    signing = header + b"." + payload
    sig = _b64(hmac.new(secret.encode(), signing, hashlib.sha256).digest())
    return (signing + b"." + sig).decode()


def _apply_via_api(
    cfg: dict[str, Any], entries: list[dict[str, Any]], pid: str, label: str
) -> str | None:
    """把 provider 清单和默认模型通过 AstrBot 接口落地。

    返回 None 表示接口路线不可用（没起、没密钥、被拒），调用方会回落写文件。
    成功则返回给用户看的说明。
    """
    dash = cfg.get("dashboard") or {}
    token = _mint_token(dash.get("jwt_secret") or "", dash.get("username") or "astrbot")
    if not token:
        return None
    try:
        port = int(dash.get("port") or 6185)
    except (TypeError, ValueError):
        port = 6185

    try:
        import httpx

        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            timeout=30.0,
            trust_env=False,  # 见 _ollama_models：本机有 http_proxy 时不能交给代理
            headers={"Authorization": f"Bearer {token}"},
        ) as c:
            listing = c.get("/api/v1/providers").json()
            cur_items = (listing.get("data") or {}).get("providers", [])
            cur_map = {p.get("id"): p for p in cur_items}
            added = updated = 0
            for e in entries:
                old = cur_map.get(e["id"])
                if old is None:
                    r = c.post("/api/v1/providers", json={"config": e}).json()
                    if r.get("status") != "ok":
                        return None
                    added += 1
                    continue
                # 已存在：只对齐开关状态（清单不用重建，改了反而可能丢字段）
                if bool(old.get("enable", True)) != bool(e["enable"]):
                    r = c.put("/api/v1/providers/by-id", json={
                        "provider_id": e["id"],
                        "config": {**old, **e},
                    }).json()
                    if r.get("status") != "ok":
                        return None
                    updated += 1

            prof = c.get("/api/v1/config-profiles/default").json()
            cur = (prof.get("data") or {}).get("config")
            if not isinstance(cur, dict):
                return None
            others = [
                p for p in (cur.get("provider") or [])
                if p.get("provider_source_id") != _PROVIDER_SOURCE_ID
                and p.get("provider") != "ollama"
            ]
            want = entries + others
            runner_cur = (cur.get("agent_runner") or {}).get("config", {}).get("model", {})
            # 已经是这个清单、且默认模型没变，就别重复写——面板保存很频繁，
            # 每次都整体覆写配置既没必要也有风险。
            if _sig(cur.get("provider") or []) == _sig(want) and runner_cur.get("provider_id") == pid:
                return f"机器人已跟随网页的 {len(entries)} 个模型"

            cur["provider"] = want
            runner = cur.setdefault("agent_runner", {}).setdefault("config", {})
            runner.setdefault("model", {})["provider_id"] = pid
            # 注意：这里发的是配置本身，不能再包一层 {"config": ...}
            # ——ConfigContentRequest 是 OpenModel，包一层会让 agent_runner 校验失败。
            r = c.put("/api/v1/config-profiles/default", json=cur).json()
            if r.get("status") != "ok":
                return None
    except Exception:  # noqa: BLE001 - 没起 / 端口变 / 网络问题都走回落
        return None

    return (
        f"机器人已跟随网页的 {len(entries)} 个模型，默认 {label}"
        f"（只开启这一个；新增 {added} 条，改开关 {updated} 条）"
    )


def sync(model: str, *, api_base: str | None = None) -> str | None:
    """让 AstrBot 的模型清单与GM网页一致。

    - 把 Ollama 上的**全部**模型登记成 AstrBot 的 provider（面板里能一个个看到）
    - `agent_runner` 的默认模型指向 `model`（网页当前启用的那个）

    model 传GM的真名（如 `local-model-9b-instruct`），本函数补 `:latest`——
    AstrBot 与 Ollama 的 `/v1/models` 对齐，那边报的名字带标签。

    返回给人看的说明（「已同步」/「AstrBot 未安装」），不抛异常。
    调用方（模型保存接口）把这句话原样返回给前端，用户就知道机器人跟没跟上。
    """
    path = config_path()
    if path is None:
        return None

    name = model.split(":")[0].strip()
    if not name:
        return None
    full = model.strip() if ":" in model else f"{name}:latest"

    try:
        cfg = _read(path)
    except (OSError, json.JSONDecodeError):
        return None

    # 地址沿用 AstrBot 已配置的 ollama_1，而不是另读一次 .env：
    # 机器人连的可能是别的 Ollama 实例（比如局域网里的），拿GM的地址覆盖
    # 会把本来能用的机器人弄坏。实在找不到才回落到传入值。
    for src in cfg.get("provider_sources") or []:
        if src.get("id") == _PROVIDER_SOURCE_ID:
            api_base = src.get("api_base") or api_base
            break
    api_base = api_base or "http://127.0.0.1:11434/v1"

    # 网页的模型清单 = Ollama 的 /api/tags。列不到就退化成只有当前这一个，
    # 至少保证机器人有模型可用。
    models = _ollama_models(api_base)
    if not models:
        models = [full]
    elif name not in [m.split(":")[0] for m in models]:
        models = [*models, full]

    # 只有网页选中的那个开，其余一律关（用户 YYYY-MM-DD 要求）
    entries = [_entry(m, api_base, enable=(m.split(":")[0] == name)) for m in models]
    ids = {e["id"] for e in entries}
    pid = _model_id(full)

    # 先走接口：只有这样才能保证内存与磁盘一致（写文件会被内存覆盖）。
    via_api = _apply_via_api(cfg, entries, pid, name)
    if via_api:
        return via_api

    # 接口不可用 → 回落写文件，机器人重启后生效。
    # 非 Ollama 的 provider（云端模型等）原样留着——那是用户在 AstrBot 面板
    # 自己配的，本模块没资格删。同 id 的以本次为准，避免重复条目。
    existing = cfg.get("provider") or []
    others = [
        p for p in existing
        if p.get("provider_source_id") != _PROVIDER_SOURCE_ID
        and p.get("provider") != "ollama"
        and p.get("id") not in ids
    ]
    want = entries + others

    runner_now = (cfg.get("agent_runner") or {}).get("config", {}).get("model", {})
    if _sig(existing) == _sig(want) and runner_now.get("provider_id") == pid:
        return f"机器人已跟随网页的 {len(entries)} 个模型"

    cfg["provider"] = want
    runner = cfg.setdefault("agent_runner", {}).setdefault("config", {})
    runner.setdefault("model", {})["provider_id"] = pid

    try:
        _write(path, cfg)
    except OSError:
        return None
    return f"机器人已同步 {len(entries)} 个模型，默认 {name}"


def current() -> dict[str, Any] | None:
    """机器人现在用的是哪个模型（只读，给设置页展示用）。没有 AstrBot 返回 None。"""
    path = config_path()
    if path is None:
        return None
    try:
        cfg = _read(path)
    except (OSError, json.JSONDecodeError):
        return None
    pid = (cfg.get("agent_runner") or {}).get("config", {}).get("model", {}).get("provider_id", "")
    for p in cfg.get("provider") or []:
        if p.get("id") == pid:
            return {"model": p.get("model", ""), "enabled": p.get("enable", True)}
    return None
