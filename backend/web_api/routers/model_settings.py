"""模型设置的读写、重置、模型列表与连通性自检。"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from model import bot_model, settings
from model_config import FIELDS, THINK_LABELS, THINK_LEVELS, display_name, field_specs, is_hidden, levels_for, model_sort_key
from web_api import config_store as cs
from web_api.core import astrbot_sync
from web_api.core.ollama import loaded_models, ollama_host, unload_model
from web_api.core.runtime import reset_chat_agent
from web_api.core.security import require_auth, require_super_msg
from web_api.routers import llamacpp_proc

router = APIRouter()

logger = logging.getLogger("canon-replay.model_settings")

# 模型设置的写接口会改 .env、卸载显存里的模型、重建 Agent——
# 临时账号（5 小时访客）不该有这个权限。读接口保留 require_auth，
# 前端非超管拿到 403 时按「无权限」展示即可。
require_super_model_write = require_super_msg("只有超级管理员可以修改模型设置")

# llama.cpp 模式下这些参数不进 .env，而是写进该模型的 configh/<name>.json。
# 前端字段名 → configh 键名的翻译在 llamacpp_proc.write_params 里
# （num_ctx → ctx，reasoning/think_level → think，其余同名）。
_LLAMACPP_CONF_FIELDS = ("temperature", "repeat_penalty", "num_ctx",
                         "reasoning", "think_level", "draft_enabled")


class ModelConfigBody(BaseModel):
    """前端设置页提交的配置。

    全部字段可选：只提交改动的那几项也能存，
    这样局部保存不会把没传的字段清空。
    """
    provider: str | None = None
    model: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    temperature: float | None = None
    repeat_penalty: float | None = None
    num_ctx: int | None = None
    memory_rounds: int | None = None
    reasoning: bool | None = None      # 老前端只发开关
    think_level: str | None = None     # 档位：off / on / low / medium / high / max
    # 只有 llama.cpp 用得上：configh 里配了草稿头（MTP）的模型才有这项
    draft_enabled: bool | None = None


# ────────────────────────── 模型配置读写 ──────────────────────────


def _with_llamacpp_params(payload: dict[str, Any]) -> dict[str, Any]:
    """llama.cpp 模式下，把上下文/重复惩罚/思考/草稿头换成那份 configh 里的值。

    .env 里同样有这几个键，但那是给 Ollama 用的；llama-server 的对应参数是
    启动时定死的，真实生效值在 <name>.json 里。前端必须看到后者，
    否则会出现「滑杆显示 32K、实际跑 131K」这种对不上的假象。
    """
    if payload.get("provider") != "llamacpp":
        return payload
    params = llamacpp_proc.params_of(str(payload.get("model") or ""))
    if not params:
        return payload
    for field in ("temperature", "repeat_penalty", "num_ctx"):
        if params.get(field) is not None:
            payload[field] = params[field]
    payload.update({
        "reasoning": params["reasoning"],
        "think_level": params["think_level"],
        # 四个档位在 llama.cpp 侧都能用（--reasoning-effort），不必按模型锁格子
        "think_levels": list(THINK_LEVELS),
        "draft_available": params["draft"],
        "draft_enabled": params["draft_enabled"],
    })
    return payload


@router.get("/api/config/model")
def get_model(_: str = Depends(require_auth)) -> dict[str, Any]:
    """返回当前生效的模型配置。

    数据取自 qwen_mod 的内存全局，而不是直接读 .env——
    这样前端看到的就是机器人此刻真正在用的参数。
    """
    return _with_llamacpp_params(cs.to_payload(settings.current()))


@router.put("/api/config/model")
def put_model(body: ModelConfigBody, _: str = Depends(require_super_model_write)) -> dict[str, Any]:
    """保存模型设置。流程：校验 → 写 configh（llama.cpp）→ 写 .env → 热重载 → 回读。

    **不启动模型**。llama.cpp 那边的 llama-server 由聊天页 / 其它页面的
    「加载模型」（POST /api/model/load）负责拉起，与 Ollama「按需加载」同一个节奏：
    保存是改配置，加载才是占显存。

    回读而不是直接回显提交值：这样即便 .env 写入被上面的兜底规则改了
    （比如本地地址被强制固定），前端也能看到后端真正采纳的配置。
    """
    payload = body.model_dump(exclude_none=True)

    if not payload:
        raise HTTPException(status_code=400, detail="没有需要保存的字段")

    _validate(payload)

    # 记下切换前的模型，稍后要把旧模型从显存里清走。
    # 注意不能拿 settings.LOCAL_MODEL 跟它自己比——那时模块全局还没刷新，
    # 一定相等，判断会永远为假。得看这次提交的 model 字段。
    prev_source = settings.SOURCE
    prev_model = settings.LOCAL_MODEL
    next_model = str(payload.get("model") or "").strip()
    next_provider = str(payload.get("provider") or "").lower()
    # 从 Ollama 切走（换到 llama.cpp / 云端）也要把那模型从显存里腾出来，
    # 否则新的不加载、旧的还赖着，显存被白白占掉
    leaving_ollama = prev_source == "local" and next_provider in ("llamacpp", "openai")
    switching_model = leaving_ollama or bool(
        prev_source == "local" and next_model and next_model != prev_model
    )

    try:
        # llama.cpp 的五个生成参数全部按模型存在 configh 里，一件都不写 .env——
        # 那份是 Ollama 的，写进去两边会互相串味（用户在 llama 里把重复惩罚
        # 调到 1.22，切回 Ollama 就莫名变成 1.22）。
        env_payload = payload
        if next_provider == "llamacpp":
            env_payload = {k: v for k, v in payload.items()
                           if k not in _LLAMACPP_CONF_FIELDS}
        values = cs.to_env(env_payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    # 生成参数**先**落盘：温度是请求级参数，settings.reload() 重建 ChatModel 时
    # 会从 configh 里现读，晚一步写就等于这次保存的温度不生效。
    llama_changed: list[str] = []
    if next_provider == "llamacpp":
        try:
            llama_changed = llamacpp_proc.write_params(
                next_model or settings.LLAMACPP_MODEL,
                {k: payload[k] for k in _LLAMACPP_CONF_FIELDS if payload.get(k) is not None},
            )
        except KeyError:
            # configh 里压根没有这个名字：再往下写 .env 只会留下「配置指向一个
            # 不存在的模型」，下次加载才报错，那时已经看不出是哪一步错了
            raise HTTPException(
                status_code=400,
                detail=f"configh 里没有模型「{next_model}」，生成参数未保存",
            ) from None
        except OSError as e:
            raise HTTPException(status_code=500, detail=f"写入 configh 失败：{e}") from e

    try:
        changed = cs.update_env(values)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"配置文件写入失败：{e}") from e

    # 顺序很重要：**先把旧模型卸载掉，再重建实例**。
    # 反过来的话新模型可能已经开始加载，旧的还赖在显存里，两边挤在一起。
    # 只改了温度这类参数时 switching_model 为假，不卸——免得白丢一次加载。
    unloaded: list[str] = []
    if switching_model and unload_model(prev_model):
        unloaded.append(prev_model)

    # llama.cpp 是一个进程一个模型，但**保存配置不等于启动模型**——这一点和
    # Ollama 保持一致：保存只把参数写进 configh 和 .env，真正把权重搬进显存
    # 是聊天页 / 其它页面那个「加载模型」（POST /api/model/load）的事。
    #
    # 以前这里同步调 ensure_running，点一次保存要等 20~30 秒（加载 20GB 权重），
    # 按钮整段时间卡在「保存中…」——而用户可能只是想改个温度。
    llamacpp_info: dict[str, Any] | None = None
    if next_provider == "llamacpp":
        llamacpp_info = {"ok": True, "started": False, "changed": llama_changed}
        # 改到启动参数（上下文 / 重复惩罚 / 思考 / 草稿头）时，正在跑的那个进程
        # 已经和配置对不上了。这里只**停掉**它、不重新拉起：
        # 停掉后 /api/model/loaded 立刻变 false，聊天页就把「发送」换成「加载模型」，
        # 用户点一下才会带着新参数重载。不停的话 loaded 一直 true、按钮不出现，
        # 改过的参数永远没机会生效。
        # 温度不在 needs_restart 里——它是请求级参数（model/settings.py 的
        # llamacpp() 每次都从 configh 现读并随请求下发），改它不必重载进程。
        if llamacpp_proc.needs_restart(llama_changed):
            llamacpp_info["stopped"] = llamacpp_proc.stop()
    elif next_provider in ("ollama", "openai"):
        # 切到 llama.cpp 之外就把它清掉，别白占显存跟 Ollama 抢。
        # 不判断「之前是不是 llama.cpp」：后端重启过的话 .env 记忆与内存可能不同步，
        # 而且上一轮遗留的 llama-server（不管停在哪个端口）都要一并收掉。
        # 局部保存（没带 provider）不会走到这里，不会误杀。
        llamacpp_proc.stop()

    # 热重载失败不回滚 .env：文件已经是新值了，
    # 只是内存里的模型没能重建，如实报错让用户知道要重启
    try:
        current = settings.reload()
        # 模型换了，之前缓存的 Agent 还绑着旧模型，一并丢弃让它下次重建
        reset_chat_agent()
    except Exception as e:  # noqa: BLE001 - 任何重建失败都要挡住，不能让接口 500 掉配置
        raise HTTPException(
            status_code=500,
            detail=f"配置已写入 {cs.env_path_display()}，但重建模型实例失败：{e}；重启机器人后生效",
        ) from e

    # 机器人（AstrBot）跟着网页走：网页启用哪个模型，机器人就只留那一个。
    # 只同步 Ollama 提供方——llama.cpp 的模型不在 Ollama 的 /v1 上，
    # 云端模型用的是别的 api_base，硬同步只会让机器人连不上。
    # 失败/没装 AstrBot 都只是返回 None，不影响本次保存（见 astrbot_sync 的说明）。
    # 注意读 settings 的模块全局而不是 current：reload() 返回的是配置字典，
    # 而 SOURCE / LOCAL_MODEL 是 load_dotenv 之后刷新的模块级变量。
    astrbot_note = None
    if settings.SOURCE == "local" and settings.LOCAL_MODEL:
        astrbot_note = astrbot_sync.sync(settings.LOCAL_MODEL,
                                         api_base=f"{ollama_host()}/v1")

    # 记入「载入过的模型」历史（只记名字/接口/提供方，绝不存 key）：
    # 成功保存才记——保存失败还留一条，点回去只会又错一遍。
    # **只记 API 接入**（YYYY-MM-DD 用户定口径）：本地模型走 Ollama 下拉 /
    # configh 清单，本来就有列表可挑，历史只给手填名字+长接口地址的云端用。
    # 接口地址的键名注意：current() 里没有 base_url，云端叫 cloud_api_url。
    try:
        from model import model_history

        hist_provider = str(payload.get("provider") or next_provider or "").strip().lower()
        if hist_provider == "openai":
            hist_url = str(payload.get("base_url") or current.get("cloud_api_url") or "").strip()
            model_history.record(
                provider=hist_provider,
                model=next_model or str(current.get("active_model") or ""),
                base_url=hist_url,
            )
    except Exception:  # noqa: BLE001 - 历史记不上不能影响保存本身
        logger.warning("记录模型历史失败", exc_info=True)

    return {
        "ok": True,
        "changed": changed,
        "unloaded": unloaded,
        "llamacpp": llamacpp_info,
        "astrbot": astrbot_note,
        "config": _with_llamacpp_params(cs.to_payload(current)),
    }



def _validate(p: dict[str, Any]) -> None:
    """保存前的取值范围校验，尽量在写文件之前挡住明显错误。

    范围不再写死在这儿，而是从 model_config/fields.py 读——前端滑杆也从那儿
    渲染，两边共用一份，绕 UI 直接打接口也拦得住。
    """
    for spec in FIELDS:
        key = spec["key"]
        if key not in p:
            continue
        value = p[key]
        if not isinstance(value, (int, float)) or not spec["min"] <= value <= spec["max"]:
            raise HTTPException(
                status_code=400,
                detail=f"{spec['label']} 需在 {spec['min']} ~ {spec['max']} 之间",
            )
    if "model" in p and not str(p["model"]).strip():
        raise HTTPException(status_code=400, detail="模型名称不能为空")


@router.post("/api/config/model/reset")
def reset_model(_: str = Depends(require_super_model_write)) -> dict[str, Any]:
    """把模型配置恢复成默认值并热重载。"""
    prev_source = settings.SOURCE
    prev_model = settings.LOCAL_MODEL

    try:
        cs.reset_defaults()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"配置文件写入失败：{e}") from e

    # 与保存接口同一套顺序：先卸旧模型，再重建实例
    unloaded: list[str] = []
    if prev_source == "local" and unload_model(prev_model):
        unloaded.append(prev_model)

    try:
        current = settings.reload()
        reset_chat_agent()      # 同上：默认模型也换了，Agent 要跟着重建
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"恢复默认后重建模型失败：{e}") from e

    # 默认是 Ollama，llama-server 没必要继续占着显存（含上一轮遗留的孤儿进程）
    if settings.SOURCE != "llamacpp":
        llamacpp_proc.stop()

    return {"ok": True, "unloaded": unloaded, "config": cs.to_payload(current)}


@router.get("/api/config/models")
def list_models(provider: str = "ollama", _: str = Depends(require_auth)) -> dict[str, Any]:
    """列出本机可用的模型，方便前端做下拉选择。

    - `provider=ollama`（默认）：走 Ollama 的 /api/tags，带档位与中文展示名
    - `provider=llamacpp`：configh/ 下每份 <name>.json 都是一个可一键拉起的模型。
      思考档位在 llama.cpp 侧靠 --reasoning-effort 落地，四档都能用，
      所以这里不像 Ollama 那样按模型逐个锁格子。

    服务没起来时不算错误：返回 ok=False 加提示，前端据此禁用下拉即可。
    """
    if provider == "llamacpp":
        # llama.cpp 的模型清单不再是「服务里正在跑的那个」，而是 configh/ 下的配置：
        # 每个 <name>.json 就是一个可以一键拉起来的模型
        configs = llamacpp_proc.load_configs()
        # 下拉黑名单（names.py::HIDDEN_MODELS）：embedding 之类的辅助模型不进网页下拉
        names = [c["name"] for c in configs if not is_hidden(str(c.get("name") or ""))]
        return {"ok": True, "provider": "llamacpp", "base_url": cs.FIXED_LLAMACPP_HOST,
                "models": names,
                "model_levels": {n: list(THINK_LEVELS) for n in names},
                "model_names": {n: display_name(n) for n in names},
                # 设置页切模型时要把滑杆换成那个模型自己的值，一次带回去省一趟往返
                "model_params": {n: llamacpp_proc.params_of(n) for n in names},
                **llamacpp_proc.status()}

    host = cs.FIXED_OLLAMA_HOST
    try:
        r = httpx.get(f"{host}/api/tags", timeout=5.0)
        r.raise_for_status()
        # 下拉黑名单（names.py::HIDDEN_MODELS）：embedding 模型不进网页下拉
        names = [m.get("name", "") for m in r.json().get("models", [])
                 if m.get("name") and not is_hidden(m.get("name", ""))]
        # 按下拉展示顺序排（用户手排的位次表，见 model_config/names.py 的
        # DISPLAY_ORDER）：设置页下拉、其它任何拿这份列表的地方都同一个序
        names.sort(key=model_sort_key)
        # models 保持字符串数组（前端下拉直接吃，别在这里改结构），
        # 档位另开一张表：前端切模型时据此锁定/解锁滑杆格子
        # 键去掉 :latest 之类标签：前端下拉里的值常常不带标签，
        # 带标签当键会查不中（表现是「切了模型但档位锁没变」），口径与 levels_for 一致
        levels = {n.split(":")[0]: levels_for(n) for n in names}
        # 展示名同口径去标签当键：下拉里显示中文别名，选中值仍是真名
        disp = {n.split(":")[0]: display_name(n) for n in names}
        return {"ok": True, "provider": "ollama", "base_url": host,
                "models": names, "model_levels": levels, "model_names": disp}
    except Exception as e:  # noqa: BLE001 - 本地服务没起是常态，按「拿不到列表」处理
        return {"ok": False, "provider": "ollama", "base_url": host, "models": [],
                "model_names": {},
                "message": f"连不上本地 Ollama（{host}）：{e}"}


# ────────────── 「载入过的模型」历史 ──────────────
# 设置页模型名称旁的「三横线」列表：点一条把模型名 + 接口地址填回表单。
# 存 date_data/model_history.json，只记名字/接口/提供方，**不记 API Key**。


@router.get("/api/config/model/history")
def get_model_history(_: str = Depends(require_auth)) -> dict[str, Any]:
    from model import model_history as mh

    return {"ok": True, "items": mh.load()}


@router.post("/api/config/model/history/remove")
def remove_model_history(body: dict, _: str = Depends(require_super_model_write)) -> dict[str, Any]:
    from model import model_history as mh

    items = mh.remove(str(body.get("provider") or ""), str(body.get("model") or ""))
    return {"ok": True, "items": items}


@router.get("/api/config/model/schema")
def model_schema(_: str = Depends(require_auth)) -> dict[str, Any]:
    """参数规格：滑杆范围、步进、档位标签与顺序。

    前端照这份渲染，后端保存时也照这份钳制（见 _validate）——
    范围只有 model_config/fields.py 一个出处，两边不会再对不上。
    """
    return {
        "fields": field_specs(),
        "think_levels": THINK_LEVELS,      # 顺序即滑杆从左到右的顺序
        "think_labels": THINK_LABELS,      # low -> 低 / medium -> 中 …
    }


@router.post("/api/config/model/test")
def test_model(_: str = Depends(require_auth)) -> dict[str, Any]:
    """连通性自检：按当前提供方各探一次，只报结果不改任何配置。"""
    cfg = settings.current()
    source = str(cfg.get("source", "local")).lower()

    if source == "local":
        host, name = cfg["ollama_host"], cfg["local_model"]
        try:
            r = httpx.get(f"{host}/api/tags", timeout=5.0)
            r.raise_for_status()
            installed = [m.get("name", "") for m in r.json().get("models", [])]
            # Ollama 的模型名常带 :latest，配置里常常不写，得宽松匹配
            hit = any(m == name or m.split(":")[0] == name.split(":")[0] for m in installed)
            return {
                "ok": hit, "provider": "ollama", "base_url": host, "model": name,
                "message": "连接正常" if hit
                else f"已连上 {host}，但本地没装 {name}（请先 ollama pull）",
            }
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "provider": "ollama", "base_url": host, "model": name,
                    "message": f"连不上 {host}：{e}"}

    if source == "llamacpp":
        host, name = cfg["llamacpp_host"], cfg["llamacpp_model"]
        try:
            r = httpx.get(f"{host}/v1/models", timeout=5.0)
            r.raise_for_status()
            served = [m.get("id", "") for m in r.json().get("data", [])]
            # llama-server 只服务一个模型，名字对不上多半是别名没设成配置里的值
            hit = any(m == name for m in served)
            return {
                "ok": bool(served), "provider": "llamacpp", "base_url": host, "model": name,
                "message": "连接正常" if hit
                else (f"已连上 {host}，但服务里的模型是 {', '.join(served)}，与配置的 {name} 不一致"
                      if served else f"已连上 {host}，但服务还没加载模型"),
            }
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "provider": "llamacpp", "base_url": host, "model": name,
                    "message": f"连不上 {host}：{e}"}

    url = str(cfg.get("cloud_api_url") or "").strip()
    if not url:
        return {"ok": False, "provider": "openai", "base_url": "", "model": cfg.get("cloud_model"),
                "message": "未配置接口地址"}
    # 用 qwen_mod 里已解析好的密钥（CLOUD_API_KEY 可能来自 .env 的 api 行），
    # 不能直接读 os.environ，否则 key 是回退来的时就发不出 Authorization 了
    key = getattr(settings, "CLOUD_API_KEY", "")
    try:
        r = httpx.get(f"{url.rstrip('/')}/models", timeout=8.0,
                      headers={"Authorization": f"Bearer {key}"} if key else {})
        return {
            "ok": r.status_code < 400, "provider": "openai", "base_url": url,
            "model": cfg.get("cloud_model"),
            "message": "连接正常" if r.status_code < 400 else f"服务返回 HTTP {r.status_code}",
        }
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "provider": "openai", "base_url": url,
                "model": cfg.get("cloud_model"), "message": f"连不上 {url}：{e}"}


# ────────────────────── 后台机器人模型出口（世界书页配置） ──────────────────────


@router.get("/api/config/bot-model")
def get_bot_model_config(_: str = Depends(require_auth)) -> dict[str, Any]:
    """读后台机器人的模型出口配置。

    worldbook 的四个提取机器人（角色/地区/世界观/事件）和压缩上下文机器人
    共用这一份。cloud_ready 告诉前端「云端三件套填齐没」——没填齐但选了云端时，
    实际会回落站内模型，这个状态必须露出来。
    """
    cfg = bot_model.load()
    # API Key 不回显（与聊天云端密钥同一约定）：只告诉前端「是否已配置」。
    # cloud_ready 必须用打码前的真值算，否则打过 key 也会被误判成未填齐。
    ready = bot_model.cloud_ready(cfg)
    return {**cfg, "cloud_api_key": "", "has_api_key": bool(cfg.get("cloud_api_key")), "cloud_ready": ready}


@router.put("/api/config/bot-model")
def put_bot_model_config(body: dict, _: str = Depends(require_auth)) -> dict[str, Any]:
    """保存后台机器人的模型出口配置（合并写，只更新传入的键）。

    这里不碰 .env 也不重建聊天 Agent——它只影响世界书润色/提取和压缩摘要，
    保存即生效（下次调用时 build_bot_model() 现读现建）。
    """
    data = bot_model.save(body or {})
    ready = bot_model.cloud_ready(data)
    return {"ok": True, **data, "cloud_api_key": "", "has_api_key": bool(data.get("cloud_api_key")), "cloud_ready": ready}

