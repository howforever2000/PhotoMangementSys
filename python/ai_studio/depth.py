"""Shared relative inverse depth for local editing. No metric distance inference."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import threading
import time

import cv2
import numpy as np
from PIL import Image

from . import config, depth_effects, gpu_lock, localmodels
from .logutil import log
from .renderopts import EMPTY

MODEL = "depth_anything_v2_small.onnx"
# 28 ViT patches on the long edge. Only store small maps, never full-size RGB images.
EDGE = 392
_lock = threading.Lock()
_maps: OrderedDict[bytes, np.ndarray] = OrderedDict()


def clear() -> None:
    with _lock:
        _maps.clear()


def prepare(img: Image.Image) -> np.ndarray:
    """FP32 RGB NCHW, preserve aspect ratio to the nearest patch (14 px)."""
    scale = EDGE / max(img.size)
    size = tuple(max(4, round(d * scale / 14)) * 14 for d in img.size)
    rgb = img.resize(size, Image.Resampling.BICUBIC, reducing_gap=2.0)
    x = np.asarray(rgb, dtype=np.float32) / 255.0
    x -= np.array([.485, .456, .406], dtype=np.float32)
    x /= np.array([.229, .224, .225], dtype=np.float32)
    return np.ascontiguousarray(x.transpose(2, 0, 1)[None])


def _predict(x: np.ndarray) -> np.ndarray:
    if not config.local_model_ready(MODEL):
        raise FileNotFoundError("请在模型管理中下载或重新下载 Depth Anything V2 Small 深度模型")
    path = config.local_model_path(MODEL)
    t0 = time.perf_counter()
    session = localmodels.get_session(path, intra=4)
    t1 = time.perf_counter()
    feed = {"pixel_values": x}
    try:
        raw = gpu_lock.run(session, feed)[0]
    except Exception:
        if not gpu_lock.is_gpu(session):
            raise
        log("深度估计 GPU 推理失败，改用 CPU 重试")
        session = localmodels.get_session(path, intra=4, cpu_only=True)
        raw = gpu_lock.run(session, feed)[0]
    log(f"深度估计 provider={session.get_providers()[0]} shape={x.shape} "
        f"session_ms={(t1-t0)*1000:.1f} run_ms={(time.perf_counter()-t1)*1000:.1f}")
    if raw.shape != (1, *x.shape[2:]):
        raise ValueError("深度模型输出尺寸不匹配")
    return raw[0]


def refine(img: Image.Image, raw: np.ndarray) -> np.ndarray:
    """Robust near=1 normalization and a guided filter bounded to 1280 px."""
    if not np.isfinite(raw).all():
        raise ValueError("深度模型输出非有限值")
    lo, hi = np.percentile(raw, [1, 99])
    if hi - lo < 1e-6:
        return np.full((img.height, img.width), .5, np.float32)
    small = np.clip((raw - lo) / (hi - lo), 0, 1).astype(np.float32)
    scale = min(1., 1280 / max(img.size))
    size = tuple(max(1, round(d * scale)) for d in img.size)
    thumb = img if size == img.size else img.resize(size, Image.Resampling.BILINEAR, reducing_gap=2.0)
    guide = np.asarray(thumb.convert("L"), np.float32) / 255.
    z = cv2.resize(small, size, interpolation=cv2.INTER_CUBIC)
    # Local linear fit to luma. Regularization limits texture transfer onto flat surfaces.
    radius = max(2, round(max(size) / 150))
    kernel = (radius * 2 + 1,) * 2
    def mean(a):
        return cv2.blur(a, kernel)
    mu, mz = mean(guide), mean(z)
    a = (mean(guide * z) - mu * mz) / (mean(guide * guide) - mu * mu + .0025)
    near = np.clip(mean(a) * guide + mean(mz - a * mu), 0, 1)
    return near if size == img.size else cv2.resize(near, img.size, interpolation=cv2.INTER_LINEAR)


def estimate(img: Image.Image) -> np.ndarray:
    x = prepare(img)
    # Content identity includes upstream edits, independent of file names and slider state.
    key = hashlib.blake2b(x, digest_size=16).digest() + str(x.shape).encode()
    with _lock:
        raw = _maps.get(key)
        if raw is None:
            raw = _predict(x)
            if not np.isfinite(raw).all():
                raise ValueError("深度模型输出非有限值")
            _maps[key] = raw
            if len(_maps) > 6:
                _maps.popitem(last=False)
        else:
            _maps.move_to_end(key)
    return refine(img, raw)


def mesh(path: str, max_edge: int | None = None, cells: int = 36) -> dict:
    """3D 打光台用的 2.5D 网格：当前照片的 near 粗网格（0..1000 量化，近 1000 远 0）。

    为什么单开一条链路：3D 台只要几十格量级的粗深度图铺曲面，不需要全分辨率细化后的
    near 图。推断结果复用 `estimate`（按输入张量做 LRU 缓存），与同图的预览重打光共享；
    读图口径用预览的 JPEG draft（≤1024 解码），所以小图/草稿路径不会多解码一次原图。
    """
    from . import preview  # 惰性：preview 侧的模块级导入会把 depth 卷进循环导入

    edge = 1024 if not max_edge or max_edge <= 0 else max(256, min(1024, int(max_edge)))
    near = estimate(preview.load_draft(path, edge))
    h, w = near.shape
    scale = min(1.0, cells / float(max(h, w)))
    gw, gh = max(2, int(round(w * scale))), max(2, int(round(h * scale)))
    small = cv2.resize(near, (gw, gh), interpolation=cv2.INTER_AREA)
    quant = np.rint(np.clip(small, 0.0, 1.0) * 1000.0).astype(np.int32)
    return {"width": gw, "height": gh, "near": quant.ravel().tolist()}


def _near(img, ctx):
    cached = ctx.scratch.get("depth") if ctx is not EMPTY else None
    if cached is not None and cached.shape == (img.height, img.width):
        return cached
    near = estimate(img)
    if ctx is not EMPTY:
        ctx.scratch["depth"] = near
    return near


def scene_relight(img, params, providers, ctx=EMPTY):
    if params.get("intensity") == 0:
        return img
    return depth_effects.relight(img, _near(img, ctx), params)


def depth_bokeh(img, params, providers, ctx=EMPTY):
    if params.get("strength") == 0:
        return img
    return depth_effects.bokeh(img, _near(img, ctx), params)


OPERATORS = {"scene_relight": scene_relight, "depth_bokeh": depth_bokeh}
