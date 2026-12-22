"""人像肤色保护（`autograde.protect_portrait`）的 GPU 执行器。

整条链路都在 GPU 驻留缓冲上完成，整图不读回：
  1. `WGSL_PORTRAIT_MASK`：零模型确定性 YCbCr 肤色蒙版（与 `autograde._skin_mask`
     同一阈值/软边），原子计数统计 `m > 0.05` 覆盖率；覆盖率 < 0.2% 视为无肤色，
     直接返回 None（调用方原样保留 graded，不做无意义的模糊/回拉）；
  2. `blur.box_blur_field`（3 遍盒式、边缘复制）≈ CPU 的 PIL 高斯羽化；
  3. `WGSL_PORTRAIT_APPLY`：仅在 mask>0.01 的像素上做 Lab 域肤色回拉 + 中间调自然
     偏白 + headroom 色域收口 + 高光肩部，按羽化蒙版与 graded 混合；其余像素逐字节
     保持 graded 原值（与 CPU 的 active 语义一致）。

口径：
  - Lab 转换 = `colortransfer.rgb_to_lab`（`LAB_WGSL_FUNCS`，同一套矩阵/白点/分段）；
  - 常量（`_PORTRAIT_*` / `_LCH_*` / `_GAMUT_EPS` / `_SHOULDER_*`）从 `autograde` 现取
    现注入 WGSL（`_apply_wgsl()`），不另抄一份避免漂移；
  - 不可用 / 太小 / 无肤色 / 失败返回 None → 调用方回退 CPU 实现（红线：不抛错）。
"""
from __future__ import annotations

import struct

import numpy as np

from .. import autograde
from . import blur as gpu_blur
from . import device, engine, shaders

# 与 `gpu.MIN_PIXELS` 同门槛：小于这个像素数 CPU 直算更便宜。
_MIN_PIXELS = 160_000
# 与 CPU `active = mask > 0.01` 对齐。
_ACTIVE_EPS = 0.01


def _u(dev, payload: bytes):
    return engine.upload(
        dev, payload, dev.wgpu.BufferUsage.UNIFORM | dev.wgpu.BufferUsage.COPY_DST
    )


def _fmt(v) -> str:
    return repr(float(v))


def _apply_wgsl() -> str:
    """把 `autograde` 的现役常量注入 `shaders.WGSL_PORTRAIT_APPLY` 占位符。"""
    repl = {
        "__PT_PROTECT__": _fmt(autograde._PORTRAIT_PROTECT),
        "__PT_FAIR_L__": _fmt(autograde._PORTRAIT_FAIR_L),
        "__PT_FAIR_CHROMA__": _fmt(autograde._PORTRAIT_FAIR_CHROMA),
        "__PT_FAIR_HUE__": _fmt(autograde._PORTRAIT_FAIR_HUE),
        "__PT_HL_FULL__": _fmt(autograde._PORTRAIT_HL_FULL),
        "__PT_HL_SAFE__": _fmt(autograde._PORTRAIT_HL_SAFE),
        "__PT_SH_LO__": _fmt(autograde._PORTRAIT_SH_LO),
        "__PT_SH_HI__": _fmt(autograde._PORTRAIT_SH_HI),
        "__PT_LCH_ITERS__": str(int(autograde._LCH_ITERS)),
        "__PT_LCH_CEIL__": _fmt(autograde._LCH_CEIL),
        "__PT_GAMUT_EPS__": _fmt(autograde._GAMUT_EPS),
        "__PT_SHOULDER_KNEE__": _fmt(autograde._SHOULDER_KNEE),
        "__PT_SHOULDER_TARGET__": _fmt(autograde._SHOULDER_TARGET),
    }
    src = shaders.WGSL_PORTRAIT_APPLY
    for k, v in repl.items():
        src = src.replace(k, v)
    return src


def _mask_and_blur(dev, src_buf, w: int, h: int, hold: list):
    """GPU 肤色蒙版 + 3 遍盒式羽化；覆盖率不足返回 None。"""
    wgpu = dev.wgpu
    n = w * h
    nbytes = n * 4
    storage = wgpu.BufferUsage.STORAGE
    mask_buf = dev.acquire(nbytes, storage)
    cnt_buf = dev.acquire(
        4, storage | wgpu.BufferUsage.COPY_SRC | wgpu.BufferUsage.COPY_DST
    )
    hold.extend([mask_buf, cnt_buf])
    engine.write_buffer(dev, cnt_buf, 0, b"\x00\x00\x00\x00")
    uni = _u(dev, struct.pack("<4I", w, h, 0, 0))
    hold.append(uni)
    engine.run_pass(
        dev, dev.pipeline("portrait_mask", shaders.WGSL_PORTRAIT_MASK),
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": src_buf, "offset": 0, "size": nbytes}},
            {"binding": 2, "resource": {"buffer": mask_buf, "offset": 0, "size": nbytes}},
            {"binding": 3, "resource": {"buffer": cnt_buf, "offset": 0, "size": 4}},
        ],
        engine.dispatch_grid(w, h),
    )
    cnt = int.from_bytes(engine.read_bytes(dev, cnt_buf, 4), "little")
    if cnt / float(n) < autograde._PORTRAIT_MIN_COVERAGE:
        return None
    radius = float(np.clip(min(h, w) * 0.002, 2.0, 12.0))
    r_box = max(1, int(round(radius)))
    out, temps = gpu_blur.box_blur_field(dev, mask_buf, w, h, r_box, 3, "edge")
    hold.extend(temps)
    return out


def apply_portrait_buf(dev, src_buf, graded_buf, h: int, w: int, strength: float,
                       hold: list):
    """在驻留 GPU 缓冲上跑人像肤色保护，返回新结果缓冲（已加入 hold）。

    `src_buf` 是 LUT 前的源图（post-clarity），`graded_buf` 是 LUT 后的图；两者只读，
    结果写入新缓冲（不能原地覆盖：apply pass 同时读 src 与 graded）。
    strength≤0 / 无肤色时返回 None（调用方保持 graded 不变）。
    """
    s = float(max(0.0, min(1.0, float(strength or 0.0))))
    if s <= 1e-6:
        return None
    mask_buf = _mask_and_blur(dev, src_buf, w, h, hold)
    if mask_buf is None:
        return None
    wgpu = dev.wgpu
    n = w * h
    nbytes = n * 4
    dst = dev.acquire(nbytes, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    hold.append(dst)
    uni = _u(dev, struct.pack("<4I4f", w, h, 0, 0, s, 0.0, 0.0, 0.0))
    hold.append(uni)
    engine.run_pass(
        dev, dev.pipeline("portrait_apply", _apply_wgsl()),
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": src_buf, "offset": 0, "size": nbytes}},
            {"binding": 2, "resource": {"buffer": graded_buf, "offset": 0, "size": nbytes}},
            {"binding": 3, "resource": {"buffer": mask_buf, "offset": 0, "size": nbytes}},
            {"binding": 4, "resource": {"buffer": dst, "offset": 0, "size": nbytes}},
        ],
        engine.dispatch_grid(w, h),
    )
    return dst


def protect_portrait_u8(src_u8: np.ndarray, graded_u8: np.ndarray, strength: float = 1.0):
    """GPU 版 `autograde.protect_portrait`；不适用/不可用/失败返回 None（走 CPU）。

    语义与 CPU 对齐：strength=0 或无肤色时返回原 `graded_u8` 对象（no-op）；
    否则返回新的 uint8 RGB 数组。
    """
    if not device.filters_enabled():
        return None
    src = np.ascontiguousarray(src_u8)
    grd = np.ascontiguousarray(graded_u8)
    if src.ndim != 3 or src.shape[2] < 3 or grd.shape[:2] != src.shape[:2]:
        return None
    h, w = src.shape[:2]
    if h < 8 or w < 8 or h * w < _MIN_PIXELS:
        return None
    s = float(max(0.0, min(1.0, float(strength or 0.0))))
    if s <= 1e-6:
        return graded_u8
    if not device.available():
        return None
    try:
        with device.compute_guard("portrait") as dev:
            hold: list = []
            try:
                src_buf = engine.upload(dev, engine.pack_rgba(src[..., :3]))
                grd_buf = engine.upload(dev, engine.pack_rgba(grd[..., :3]))
                hold.extend([src_buf, grd_buf])
                dst = apply_portrait_buf(dev, src_buf, grd_buf, h, w, s, hold)
                if dst is None:
                    return graded_u8
                raw = engine.read_bytes(dev, dst, h * w * 4)
                return engine.unpack_rgb(raw, h, w)
            finally:
                for b in hold:
                    dev.release(b)
    except device.GpuUnavailable:
        return None
    except Exception as e:  # noqa: BLE001
        device.note_failure(e, "portrait")
        return None
