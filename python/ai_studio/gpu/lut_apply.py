"""通用 3D LUT 查表（GPU 版 `lutcube.apply_cube` 的像素段）。

为什么 GPU 版直接采样 33³ 纹理而不是学 CPU 建 97³ 稠密表：
  - 硬件三线性采样一条指令取 8 个 texel 并插值，天然没有 97 级量化色阶，
    所以既不需要稠密化（0.2~0.9s/张）也不需要抖动；实测对齐误差在 8bit 量化量级；
  - 只支持 display-domain sRGB 输入/输出（与 `lutcube.apply_cube` 同口径：
    LUT 坐标就是 u8/255，轴序 [b][g][r]）。

两个入口：
  - `apply_lut_u8`：单算子调用（自己上传/读回一次）；
  - `apply_lut_buf`：GPU 会话内部用 —— 在驻留缓冲 `src_buf` 上查表写入 `dst_buf`，零往返。
"""
from __future__ import annotations

import hashlib
import struct

import numpy as np

from . import device, engine, shaders

_MIN_PIXELS = 160_000


def _digest_key(lut: np.ndarray) -> str:
    h = hashlib.sha1()
    h.update(str(lut.shape).encode("ascii"))
    h.update(np.ascontiguousarray(lut, dtype=np.float32).tobytes())
    return "lut:" + h.hexdigest()[:24]


def apply_lut_u8(
    img_u8: np.ndarray,
    lut: np.ndarray,
    n: int,
    strength: float = 1.0,
    key: str | None = None,
) -> np.ndarray | None:
    """套用 LUT（display 域 sRGB，轴序 [b][g][r]）；不可用/失败返回 None。"""
    if not device.filters_enabled():
        return None
    img = np.ascontiguousarray(img_u8)
    if img.ndim != 3 or img.shape[2] < 3:
        return None
    h, w = img.shape[:2]
    if h < 8 or w < 8 or h * w < _MIN_PIXELS:
        return None
    if int(lut.shape[0]) != int(n) or lut.ndim != 4 or lut.shape[3] < 3:
        return None
    if not device.available():
        return None
    try:
        with device.compute_guard("lut_apply") as dev:
            return _run(dev, img, lut, int(n), float(strength), key)
    except device.GpuUnavailable:
        return None
    except Exception as e:  # noqa: BLE001 —— 失败只降级，不影响业务
        device.note_failure(e, "lut_apply")
        return None


def apply_lut_buf(dev, src_buf, h: int, w: int, lut: np.ndarray, n: int,
                  strength: float, key: str | None, dst_buf, hold: list) -> None:
    """把驻留 `src_buf` 查 LUT 结果写入 `dst_buf`（GPU 会话内部用，不读回）。"""
    wgpu = dev.wgpu
    nbytes = h * w * 4
    n = int(n)
    tex_key = key or _digest_key(lut)
    # 纹理轴序：write_texture 数据按 [z][y][x] 排列；lutcube 的 LUT 数组本来就是
    # [b][g][r]（z=b, y=g, x=r），直接喂。
    tex = dev.lut_texture(tex_key, np.asarray(lut, dtype=np.float32)[..., :3])
    pipe = dev.pipeline("lut_apply", shaders.WGSL_LUT_APPLY)
    uniform = engine.upload(
        dev,
        struct.pack("<4I4f", w, h, n, 0, float(strength), 0.0, 0.0, 0.0),
        wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
    )
    hold.append(uniform)
    engine.run_pass(
        dev,
        pipe,
        [
            {"binding": 0, "resource": {"buffer": uniform}},
            {"binding": 1, "resource": {"buffer": src_buf, "offset": 0, "size": nbytes}},
            {"binding": 2, "resource": {"buffer": dst_buf, "offset": 0, "size": nbytes}},
            {"binding": 3, "resource": tex["view"]},
            {"binding": 4, "resource": dev.sampler()},
        ],
        engine.dispatch_grid(w, h),
    )


def _run(dev, img: np.ndarray, lut: np.ndarray, n: int, strength: float, key):
    wgpu = dev.wgpu
    h, w = img.shape[:2]
    nbytes = h * w * 4
    hold: list = []
    try:
        src = engine.upload(dev, engine.pack_rgba(img[..., :3]))
        hold.append(src)
        dst = dev.acquire(nbytes, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
        hold.append(dst)
        apply_lut_buf(dev, src, h, w, lut, n, strength, key, dst, hold)
        raw = engine.read_bytes(dev, dst, nbytes)
    finally:
        for b in hold:
            dev.release(b)
    return engine.unpack_rgb(raw, h, w)
