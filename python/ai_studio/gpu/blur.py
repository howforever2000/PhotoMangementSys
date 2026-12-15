"""通用单通道 f32 盒式模糊（3 遍 ≈ 高斯）：GPU 原语 + numpy 便捷入口。

给这些场景共用（避免每个 ROI/小图算子各写一份 blur）：
  - `clarity` 的 1/4 图细节带（`film_engine.blur` 同口径：边缘复制、3 遍、r=round(sigma*0.9)）；
  - `blemish.blur_f` / `skinretouch` 的祛痘与磨皮模糊（同一套 3 遍盒式）；
  - `relight.low_pass`（边缘收缩窗口，r=max(1, int(sigma*0.6))）。

口径：`mode="edge"` 对应 numpy 的边缘复制填充（窗口宽恒 2r+1）；`mode="shrink"` 对应
边缘收缩窗口（分母是实际窗口长）。两者都在一行/一列一个线程里做滑窗求和。
"""
from __future__ import annotations

import struct

import numpy as np

from . import device, engine, shaders

_MODE = {"edge": 0, "shrink": 1}
# 低于这个像素数不上 GPU：kernel 启动 + 上传/读回的固定成本不划算。
_MIN_PIXELS = 32_768


def _import_wgpu():
    import wgpu  # noqa: F401
    return wgpu


def box_blur_field(dev, src_buf, w: int, h: int, r: int, passes: int = 3,
                   mode: str = "edge"):
    """对驻留 GPU 的 f32 场做 `passes` 次盒模糊（每次 rows → cols）。

    `src_buf` 只读不修改；返回 `(out_buf, temps)`，`temps` 需要调用方 release。
    """
    if r <= 0 or passes <= 0:
        return src_buf, []
    wgpu = dev.wgpu
    mode_id = _MODE.get(mode, 0)
    pipe_rows = dev.pipeline("box_rows", shaders.WGSL_BOX, entry_point="rows")
    pipe_cols = dev.pipeline("box_cols", shaders.WGSL_BOX, entry_point="cols")
    nbytes = w * h * 4
    usage = wgpu.BufferUsage.STORAGE
    uniform = engine.upload(
        dev,
        struct.pack("<4I", w, h, max(1, int(r)), mode_id),
        wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
    )
    buf_a = dev.acquire(nbytes, usage)
    # 输出缓冲带 COPY_SRC：box3_2d 等调用方会直接 read_buffer 读回结果
    buf_b = dev.acquire(nbytes, usage | wgpu.BufferUsage.COPY_SRC)
    cur = src_buf
    dx_rows = ((h + 63) // 64, 1)
    dx_cols = ((w + 63) // 64, 1)
    for _ in range(int(passes)):
        engine.run_pass(
            dev, pipe_rows,
            [
                {"binding": 0, "resource": {"buffer": uniform}},
                {"binding": 1, "resource": {"buffer": cur, "offset": 0, "size": nbytes}},
                {"binding": 2, "resource": {"buffer": buf_a, "offset": 0, "size": nbytes}},
            ],
            dx_rows,
        )
        engine.run_pass(
            dev, pipe_cols,
            [
                {"binding": 0, "resource": {"buffer": uniform}},
                {"binding": 1, "resource": {"buffer": buf_a, "offset": 0, "size": nbytes}},
                {"binding": 2, "resource": {"buffer": buf_b, "offset": 0, "size": nbytes}},
            ],
            dx_cols,
        )
        cur = buf_b
    return buf_b, [uniform, buf_a, buf_b]


def box_blur_field4(dev, src_buf, w: int, h: int, r: int, passes: int = 3):
    """四通道交错（每像素 4 个 f32）的 3 遍盒模糊；`src_buf` 只读，返回 (out, temps)。"""
    if r <= 0 or passes <= 0:
        return src_buf, []
    wgpu = dev.wgpu
    pipe_rows = dev.pipeline("box4_rows", shaders.WGSL_BOX4, entry_point="rows")
    pipe_cols = dev.pipeline("box4_cols", shaders.WGSL_BOX4, entry_point="cols")
    nbytes = w * h * 16
    usage = wgpu.BufferUsage.STORAGE
    uniform = engine.upload(
        dev,
        struct.pack("<4I", w, h, max(1, int(r)), 0),
        wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
    )
    buf_a = dev.acquire(nbytes, usage)
    buf_b = dev.acquire(nbytes, usage)
    cur = src_buf
    dx_rows = ((h + 63) // 64, 1)
    dx_cols = ((w + 63) // 64, 1)
    for _ in range(int(passes)):
        engine.run_pass(
            dev, pipe_rows,
            [
                {"binding": 0, "resource": {"buffer": uniform}},
                {"binding": 1, "resource": {"buffer": cur, "offset": 0, "size": nbytes}},
                {"binding": 2, "resource": {"buffer": buf_a, "offset": 0, "size": nbytes}},
            ],
            dx_rows,
        )
        engine.run_pass(
            dev, pipe_cols,
            [
                {"binding": 0, "resource": {"buffer": uniform}},
                {"binding": 1, "resource": {"buffer": buf_a, "offset": 0, "size": nbytes}},
                {"binding": 2, "resource": {"buffer": buf_b, "offset": 0, "size": nbytes}},
            ],
            dx_cols,
        )
        cur = buf_b
    return buf_b, [uniform, buf_a, buf_b]


def box3_2d(arr: np.ndarray, r: int, mode: str = "edge") -> np.ndarray | None:
    """numpy 2D float 数组 → 3 遍盒模糊 → numpy；不可用 / 太小 / 失败返回 None。"""
    a = np.asarray(arr)
    if a.ndim != 2:
        return None
    h, w = a.shape
    if int(r) <= 0 or h < 4 or w < 4 or h * w < _MIN_PIXELS:
        return None
    if not device.filters_enabled() or not device.available():
        return None
    try:
        with device.compute_guard("box3") as dev:
            src = engine.storage_f32(dev, np.ascontiguousarray(a, dtype=np.float32))
            out, temps = box_blur_field(dev, src, w, h, int(r), 3, mode)
            raw = engine.read_bytes(dev, out, w * h * 4)
            for b in [src, *temps]:
                dev.release(b)
            return np.frombuffer(raw, dtype=np.float32).reshape(h, w).copy()
    except device.GpuUnavailable:
        return None
    except Exception as e:  # noqa: BLE001
        device.note_failure(e, "box3")
        return None
