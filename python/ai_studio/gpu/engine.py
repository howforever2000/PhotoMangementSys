"""GPU 计算通用胶水：像素打包 / 上传 / dispatch / 读回 / 小工具。

所有「怎么算」在各 kernel 模块里；这里只放「怎么把数据搬上搬下」，
避免每个模块各写一份 buffer / bind group 样板。

线程纪律（2026-12-16）：设备不是线程安全的，但**只有单个设备原语需要串行** —
upload / dispatch+submit / read_buffer 各自用 `device.COMPUTE_LOCK` 包一小段。
CPU 侧的重活（pack_rgba / unpack_rgb / FFT / LUT 烘焙 / PIL 蒙版）留在锁外，
否则批处理里 6~8 个 worker 会被整段串行化。
"""
from __future__ import annotations

import math

import numpy as np

from . import device as _device_mod

# workgroup 尺寸：与 shader 里的 @workgroup_size(8, 8, 1) 对齐。
WG_X = 8
WG_Y = 8


def pack_rgba(rgb_u8: np.ndarray) -> bytes:
    """(H,W,3) uint8 → packed RGBA bytes（alpha 恒 255）。纯 CPU，不需要锁。"""
    rgb = np.ascontiguousarray(rgb_u8)
    if rgb.ndim != 3 or rgb.shape[2] < 3:
        raise ValueError(f"期望 (H,W,3) RGB，收到 {rgb.shape}")
    h, w = rgb.shape[:2]
    buf = np.empty((h, w, 4), dtype=np.uint8)
    buf[..., :3] = rgb[..., :3]
    buf[..., 3] = 255
    return buf.tobytes()


def unpack_rgb(raw: bytes, h: int, w: int) -> np.ndarray:
    """packed RGBA bytes → (H,W,3) uint8（C 连续、可写）。纯 CPU，不需要锁。"""
    arr = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 4)
    return np.ascontiguousarray(arr[..., :3])


def dispatch_grid(w: int, h: int) -> tuple[int, int]:
    return (max(1, math.ceil(w / WG_X)), max(1, math.ceil(h / WG_Y)))


def upload(dev, payload: bytes, usage=None):
    """创建一块 COPY_DST buffer 并写入 payload（设备调用，持锁）。"""
    wgpu = dev.wgpu
    if usage is None:
        usage = wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_DST
    buf = dev.acquire(len(payload) or 4, usage)
    with _device_mod.COMPUTE_LOCK:
        dev.queue.write_buffer(buf, 0, payload)
    return buf


def write_buffer(dev, buf, offset: int, payload: bytes) -> None:
    with _device_mod.COMPUTE_LOCK:
        dev.queue.write_buffer(buf, offset, payload)


def storage_f32(dev, arr: np.ndarray):
    """f32 数组 → STORAGE buffer（自动 C 连续）。"""
    return upload(dev, np.ascontiguousarray(arr, dtype=np.float32).tobytes())


def storage_u32(dev, arr: np.ndarray):
    wgpu = dev.wgpu
    return upload(
        dev,
        np.ascontiguousarray(arr, dtype=np.uint32).tobytes(),
        wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_DST,
    )


def run_pass(dev, pipe, bind_entries, dispatch_xy) -> None:
    """建 bind group → 编码一个 compute pass → submit（设备调用，持锁）。

    bind_entries：wgpu 的 entries 列表（含 binding/resource）；buffer 的 size 自行给全。
    submit 在锁内完成，保证同一算子的多趟 pass 入队顺序与其它 worker 不交叉破坏语义。
    """
    dx, dy = dispatch_xy
    with _device_mod.COMPUTE_LOCK:
        bg = dev.device.create_bind_group(
            layout=pipe.get_bind_group_layout(0),
            entries=bind_entries,
        )
        enc = dev.device.create_command_encoder()
        cp = enc.begin_compute_pass()
        cp.set_pipeline(pipe)
        cp.set_bind_group(0, bg)
        cp.dispatch_workgroups(dx, dy, 1)
        cp.end()
        dev.queue.submit([enc.finish()])


def read_bytes(dev, buf, nbytes: int) -> bytes:
    with _device_mod.COMPUTE_LOCK:
        raw = dev.queue.read_buffer(buf)
        return bytes(raw[:nbytes])


def pixel_buffer(dev, n_pixels: int, extra_usage=0):
    """按像素创建 buffer（4 bytes/px）。读入用 STORAGE|COPY_DST，输出加 COPY_SRC。"""
    return dev.acquire(n_pixels * 4, dev.wgpu.BufferUsage.STORAGE | extra_usage)
