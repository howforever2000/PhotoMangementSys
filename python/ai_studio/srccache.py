"""解码 / 缩放后的原图缓存（预览高频调用的去重层）。

为什么单独一个模块：
  `preview.render()` 每次滑杆请求都会 `_load_source`（解码 24MP JPEG ~0.5s）与
  `_fit_long_edge`（LANCZOS 缩到 1280 ~0.33s）。这两步只跟**源文件**（路径 +
  mtime_ns + size）、解码方式和**输出长边**有关，与调色参数无关 —— 同一张图反复拖滑杆时
  完全是重复劳动。把这两步的结果缓存起来，1280 预览的单帧耗时可以从 ~1.8s 降到
  ~0.4s（真正的算子与查表部分不变）。

职责边界（单文件单职责）：
  - 只负责「按源文件指纹 + 长边缓存解码 / 缩放后的 PIL Image」；
  - 不参与任何像素算法、不认识计划结构、不碰 HTTP；
  - 读图失败的可读中文翻译仍留在调用方（loader 里），本模块只做缓存调度。

两条缓存：
  - `decoded(path, loader)`：全分辨率解码结果（24MP ≈ 72MB/张，LRU 2 条）。
    用于「必须原分辨率执行」的计划（原图口径 / 含人脸绝对像素闸门算子）。
  - `fitted(path, edge, loader)`：解码后缩到长边 edge 的结果（1280 ≈ 3.3MB/张，
    LRU 6 条）。用于常规滑杆口径，命中时**连解码都省掉**。

失效与隔离：
  - 键含 `mtime_ns:size`：源文件被改 / 被换 → 键变 → 自然失效，不会拿旧图冒充新图。
  - 一律返回 `Image.copy()`：PIL Image 可变，算子链可能原地改它，缓存必须隔离，
    否则第二次请求会读到上一帧被改过的缓冲（颜色越来越偏的静默 bug）。
"""
from __future__ import annotations

import os
import threading
from collections import OrderedDict
from typing import Callable, Optional

from PIL import Image

# 全分辨率原图缓存条数：24MP RGB ≈ 72MB/张，取 2 条（约 144MB 上限）覆盖「当前图 + 上一张」。
_DECODED_MAX = 2
# 缩放后缓存条数：1280px ≈ 3.3MB/张，取 6 条（约 20MB），覆盖来回切图与多档长边。
_FITTED_MAX = 6

_decoded: "OrderedDict[tuple, Image.Image]" = OrderedDict()
_fitted: "OrderedDict[tuple, Image.Image]" = OrderedDict()
_lock = threading.Lock()


def _stamp(path: str) -> str:
    """源文件指纹：取不到（不存在 / 权限）时退化为 '0:0'（此时必然 miss，不冒充新图）。"""
    try:
        st = os.stat(path)
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return "0:0"


def _get(cache: "OrderedDict[tuple, Image.Image]", key: tuple, maxn: int,
         loader: Callable[[], Image.Image]) -> Image.Image:
    """LRU 取图：命中刷新顺序返回副本；未命中则调用 loader 建表再缓存副本。"""
    with _lock:
        hit = cache.get(key)
        if hit is not None:
            cache.move_to_end(key)
            return hit.copy()
    # loader 在锁外执行：解码/缩放可能上百 ms，不能持锁阻塞其它请求。
    img = loader()
    with _lock:
        cache[key] = img
        while len(cache) > maxn:
            cache.popitem(last=False)
    return img.copy()


def decoded(path: str, loader: Callable[[], Image.Image]) -> Image.Image:
    """全分辨率解码结果（按源文件指纹缓存）。返回副本，调用方可安全原地修改。"""
    key = (os.path.abspath(path), _stamp(path), "full")
    return _get(_decoded, key, _DECODED_MAX, loader)


def fitted(path: str, edge: int, loader: Callable[[], Image.Image],
           fit: Optional[Callable[[Image.Image, int], Image.Image]] = None, *,
           draft: bool = False) -> Image.Image:
    """解码并缩到长边 `edge` 的结果（按源文件指纹、长边和解码方式缓存）。返回副本。

    `loader` 默认返回全分辨率解码图，使用 JPEG 草稿解码时传 draft=True 隔离缓存。
    `fit(img, edge)` 负责缩放（缺省用
    `preview._fit_long_edge` 的等价实现）。`edge <= 0` 时不做缩放（等价 decoded）。
    """
    key = (os.path.abspath(path), _stamp(path), int(edge), draft)
    if int(edge) <= 0:
        return decoded(path, loader)

    def _produce() -> Image.Image:
        img = loader()
        if fit is not None:
            return fit(img, int(edge))
        return _fit_long_edge(img, int(edge))

    return _get(_fitted, key, _FITTED_MAX, _produce)


def _fit_long_edge(img: Image.Image, max_edge: int) -> Image.Image:
    """长边缩到 max_edge（只缩不放）。与 preview._fit_long_edge 同口径。

    单独实现一份而不是 import preview：本模块要能脱离 preview 被单测直接调用，
    避免循环依赖（preview 反过来 import srccache）。
    """
    if max_edge <= 0:
        return img
    w, h = img.size
    m = max(w, h)
    if m <= max_edge:
        return img
    s = max_edge / float(m)
    return img.resize((max(1, int(round(w * s))), max(1, int(round(h * s)))), Image.LANCZOS)


def clear() -> None:
    """清空两条缓存（测试 / 内存吃紧时手动释放）。"""
    with _lock:
        _decoded.clear()
        _fitted.clear()


__all__ = ["decoded", "fitted", "clear"]
