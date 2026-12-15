"""GPU 会话用：从驻留像素缓冲抽步进小样（与 numpy 的 `img[::stride, ::stride]` 同像素）。"""
from __future__ import annotations

import struct

import numpy as np

from . import engine, shaders


def extract_sample_u8(dev, src_buf, h: int, w: int, stride: int, hold: list) -> np.ndarray:
    """返回 `(ceil(h/s), ceil(w/s), 3)` uint8 的小图。tembuf/uniform 记入 hold 统一释放。"""
    s = max(1, int(stride))
    sh = (h + s - 1) // s
    sw = (w + s - 1) // s
    wgpu = dev.wgpu
    dst = dev.acquire(sw * sh * 4, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    hold.append(dst)
    uni = engine.upload(
        dev, struct.pack("<4I", sw, sh, s, w),
        wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
    )
    hold.append(uni)
    engine.run_pass(
        dev,
        dev.pipeline("extract_sample", shaders.WGSL_EXTRACT_SAMPLE),
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {
                "buffer": src_buf, "offset": 0, "size": h * w * 4}},
            {"binding": 2, "resource": {"buffer": dst, "offset": 0, "size": sw * sh * 4}},
        ],
        engine.dispatch_grid(sw, sh),
    )
    raw = engine.read_bytes(dev, dst, sw * sh * 4)
    return engine.unpack_rgb(raw, sh, sw)
