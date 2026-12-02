"""视频首帧抽帧 + 元信息探测：媒体库与共享文件夹共用的核心。

原来这两套逻辑住在 routers/media/ 下（thumbs.py 抽帧、probe.py 探时长、
video.py 是 PyAV 导入守卫）。共享文件夹（routers/sbs.py）也要首帧预览，
再抄一遍就等于两处各养一份会漂移的实现——抽到 core/ 下共用。

## 三条实测得来的设计（本地 4K 大文件验证）

1. **抽帧不 seek，取首帧**。seek 到 10% 处耗时是首帧的 200 倍
   （3.5GB/4K 文件 seek 要 56s，首帧只要 0.23s）——长 GOP 文件从关键帧
   解到目标位置极慢，而首帧永远是 O(1)。首帧是黑屏时最多再往后试几帧。
2. **必须缓存**。按「路径+mtime+size」哈希命名缓存文件，改了视频自然失效。
3. **PyAV 缺失只影响预览**。抽不到帧调用方收到异常，自己决定降级成占位图标，
   不该让整个功能 500。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from typing import Any

from web_api.core.paths import BACKEND_DIR

# PyAV 是可选依赖：import 失败只影响缩略图与元信息，不影响文件下载/播放
try:
    import av  # type: ignore

    HAVE_AV = True
except Exception:  # pragma: no cover - 环境缺库时走降级
    av = None  # type: ignore
    HAVE_AV = False

# 常见视频格式：不在此列的扩展名不做首帧预览、不做时长角标
VIDEO_EXTS = {
    ".mp4", ".m4v", ".mov", ".f4v", ".mkv", ".webm", ".ogv",
    ".avi", ".divx", ".wmv", ".asf", ".flv", ".mpeg", ".mpg",
    ".mpe", ".vob", ".ts", ".m2ts", ".mts", ".3gp", ".3g2", ".rm", ".rmvb",
}

# 图片格式：缩略图直接用原图（<img> 自己会缩放），gif 保持动图原样喂
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico"}

# PIL 的 LANCZOS 缩放（PyAV 解出的帧就是 PIL Image），拿不到就退化成默认插值
try:
    from PIL.Image import Resampling as _PILResampling

    _LANCZOS = _PILResampling.LANCZOS
except Exception:  # pragma: no cover
    _LANCZOS = 1

# 缩略图磁盘缓存目录（媒体库与共享盘共用一份缓存，键带绝对路径不会串）
THUMB_DIR = os.path.join(BACKEND_DIR, ".thumb_cache")
_THUMB_WIDTH = 480          # 列表卡片宽度上限，16:9 足够清晰又不至于太大
_THUMB_QUALITY = 72
# 抽帧并发上限：解码吃 CPU 和磁盘，同时开太多反而拖慢整体（还有 226 个视频的目录）
_THUMB_SEMAPHORE = asyncio.Semaphore(3)
# 同一路径的并发请求合并成一次（列表滚动会同时要多个卡片图）
_THUMB_LOCKS: dict[str, asyncio.Lock] = {}

# 元信息内存缓存：key 含 mtime+size，文件换了自动重探
_META_CACHE: dict[str, dict[str, Any]] = {}
_META_SEMAPHORE = asyncio.Semaphore(4)


def kind_for(name: str) -> str:
    """按扩展名分类：video / image / other（目录由调用方自己判）。"""
    ext = os.path.splitext(name or "")[1].lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    return "other"


def thumb_cache_path(target: str) -> str:
    """缓存文件路径：路径+mtime+size 哈希，文件改了自动换新图。"""
    try:
        stat = os.stat(target)
        stamp = f"{target}|{stat.st_mtime_ns}|{stat.st_size}"
    except OSError:
        stamp = target
    digest = hashlib.sha1(stamp.encode("utf-8", "replace")).hexdigest()[:24]
    return os.path.join(THUMB_DIR, f"{digest}.jpg")


def _fit_16x9(image: Any) -> Any:
    """居中裁成 16:9。"""
    target_ratio = 16 / 9
    ratio = image.width / image.height
    if abs(ratio - target_ratio) < 0.02:
        return image
    if ratio > target_ratio:
        # 太宽：裁左右
        new_width = int(image.height * target_ratio)
        left = (image.width - new_width) // 2
        return image.crop((left, 0, left + new_width, image.height))
    # 太高：裁上下（顶部保留，视频开头一般在这里）
    new_height = int(image.width / target_ratio)
    return image.crop((0, 0, image.width, new_height))


def _extract_thumb(target: str, out_path: str) -> None:
    """用 PyAV 解出第一张「看得见」的帧，缩放后存成 JPEG。

    同步函数，跑在线程池里（解码是 CPU 密集的阻塞操作）。
    """
    if not HAVE_AV:
        raise RuntimeError("PyAV 不可用")
    with av.open(target) as container:
        if not container.streams.video:
            raise RuntimeError("文件里没有视频轨")
        stream = container.streams.video[0]
        # 按显示尺寸等比缩到 _THUMB_WIDTH 高以内
        width = stream.codec_context.width or 0
        height = stream.codec_context.height or 0

        frame = None
        # 最多试 6 帧：跳过纯黑/花屏的片头，首帧够用就立刻停
        for index, decoded in enumerate(container.decode(video=0)):
            frame = decoded
            if index >= 5:
                break
            try:
                probe = decoded.to_image().convert("L")
                # 平均亮度 > 12 视为有内容；太暗说明是黑场，继续往后找
                if sum(probe.getdata()) / max(1, probe.width * probe.height) > 12:
                    break
            except Exception:
                # 这一帧解不出来就当它不可用，继续试下一帧
                continue
        if frame is None:
            raise RuntimeError("没能解出任何帧")

        image = frame.to_image()
        if width and height:
            # 封面按 16:9 裁切（视频多半是这个比例），避免列表里高低不齐
            image = _fit_16x9(image)
        if image.width > _THUMB_WIDTH:
            image = image.resize(
                (_THUMB_WIDTH, max(1, round(image.height * _THUMB_WIDTH / image.width))),
                _LANCZOS,
            )
        os.makedirs(THUMB_DIR, exist_ok=True)
        image.convert("RGB").save(out_path, format="JPEG", quality=_THUMB_QUALITY)


async def video_thumb(target: str) -> bytes:
    """取视频首帧 JPEG 字节（带磁盘缓存 + 并发合并）。

    抽帧失败会抛异常，由调用方决定降级（返回 422 或前端占位图标）——
    预览图是锦上添花，不能因为它把整个功能搞挂。
    """
    if not HAVE_AV:
        raise RuntimeError("PyAV 不可用")
    cache_path = thumb_cache_path(target)
    if os.path.isfile(cache_path) and os.path.getsize(cache_path) > 0:
        # 用 with 读完再关，别写成 open(...).read()——那是缓存命中的高频路径，
        # 句柄会随每次列表滚动稳定泄漏，跑久了 eventually Too many open files。
        # 顺带兜住 OSError：缓存文件正被写坏时抛异常，让调用方回 422。
        try:
            with open(cache_path, "rb") as handle:
                return handle.read()
        except OSError as err:
            raise RuntimeError(f"无法读取预览图：{err}") from err

    # 同一路径并发时只抽一次，其余等锁复用结果
    lock = _THUMB_LOCKS.setdefault(cache_path, asyncio.Lock())
    async with _THUMB_SEMAPHORE, lock:
        if not (os.path.isfile(cache_path) and os.path.getsize(cache_path) > 0):
            try:
                # 解码阻塞，放线程池，别占着事件循环
                await asyncio.to_thread(_extract_thumb, target, cache_path)
            finally:
                # 锁用完就清掉，别让 _THUMB_LOCKS 无限增长
                _THUMB_LOCKS.pop(cache_path, None)

    with open(cache_path, "rb") as handle:
        return handle.read()


def _probe_meta(target: str) -> dict[str, Any]:
    """读容器头取时长/分辨率，失败返回空 dict（前端隐藏这两项即可）。"""
    if not HAVE_AV:
        return {}
    try:
        with av.open(target) as container:
            stream = container.streams.video[0] if container.streams.video else None
            duration = 0.0
            if container.duration:
                duration = float(container.duration / av.time_base)
            elif stream is not None and stream.duration and stream.time_base:
                duration = float(stream.duration * stream.time_base)
            width = int(stream.codec_context.width) if stream else 0
            height = int(stream.codec_context.height) if stream else 0
            return {"duration": round(duration, 1), "width": width, "height": height}
    except Exception:
        return {}


async def video_meta(target: str) -> dict[str, Any]:
    """带缓存的元信息探测；key 含 mtime，文件换了自动重探。"""
    try:
        stat = os.stat(target)
        key = f"{target}|{stat.st_mtime_ns}|{stat.st_size}"
    except OSError:
        return {}
    if key in _META_CACHE:
        return _META_CACHE[key]
    async with _META_SEMAPHORE:
        if key not in _META_CACHE:
            meta = await asyncio.to_thread(_probe_meta, target)
            # 元信息不变（文件没动）时复用旧条目，避免目录反复进出无限增长
            for old_key in [k for k in _META_CACHE if k.split("|")[0] == target]:
                _META_CACHE.pop(old_key, None)
            _META_CACHE[key] = meta
    return _META_CACHE.get(key, {})
