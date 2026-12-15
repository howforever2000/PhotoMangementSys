"""人脸液化重采样（`facewarp._remap`）的 GPU 版：位移场在 CPU 算，反向双线性采样在 GPU。"""
from __future__ import annotations

import struct

import numpy as np

from . import device, engine, shaders

_MIN_PIXELS = 40_000


def remap_u8(roi: np.ndarray, dx: np.ndarray, dy: np.ndarray):
    """GPU 版 `facewarp._remap`；不可用 / 太小时返回 None。"""
    if not device.filters_enabled():
        return None
    src = np.ascontiguousarray(roi)
    if src.ndim != 3 or src.shape[2] < 3 or dx.ndim != 2 or dy.ndim != 2:
        return None
    h, w = src.shape[:2]
    if dx.shape != (h, w) or dy.shape != (h, w):
        return None
    if h < 4 or w < 4 or h * w < _MIN_PIXELS:
        return None
    if not device.available():
        return None
    try:
        with device.compute_guard("remap") as dev:
            wgpu = dev.wgpu
            n = w * h
            nbytes = n * 4
            hold: list = []
            try:
                src_buf = engine.upload(dev, engine.pack_rgba(src[..., :3]))
                dx_buf = engine.storage_f32(dev, np.ascontiguousarray(dx, dtype=np.float32))
                dy_buf = engine.storage_f32(dev, np.ascontiguousarray(dy, dtype=np.float32))
                dst = dev.acquire(nbytes, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
                uni = engine.upload(
                    dev, struct.pack("<4I", w, h, 0, 0),
                    wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
                )
                hold.extend([src_buf, dx_buf, dy_buf, dst, uni])
                engine.run_pass(
                    dev, dev.pipeline("remap", shaders.WGSL_REMAP),
                    [
                        {"binding": 0, "resource": {"buffer": uni}},
                        {"binding": 1, "resource": {"buffer": src_buf, "offset": 0, "size": nbytes}},
                        {"binding": 2, "resource": {"buffer": dx_buf, "offset": 0, "size": nbytes}},
                        {"binding": 3, "resource": {"buffer": dy_buf, "offset": 0, "size": nbytes}},
                        {"binding": 4, "resource": {"buffer": dst, "offset": 0, "size": nbytes}},
                    ],
                    engine.dispatch_grid(w, h),
                )
                raw = engine.read_bytes(dev, dst, nbytes)
            finally:
                for b in hold:
                    dev.release(b)
            return engine.unpack_rgb(raw, h, w)
    except device.GpuUnavailable:
        return None
    except Exception as e:  # noqa: BLE001
        device.note_failure(e, "remap")
        return None
