"""局部层次（`clarity.apply_clarity`）与 `clarity.midband_ratio` 的 GPU 执行器。

分工（与胶片同一纪律：全分辨率只走 GPU，CPU 只碰 1/4 图）：
  GPU 第 1 趟：全分辨率 u8 → 1/4 图 rgb（与 `_down4` 同口径的 4×4 块平均）
  GPU 第 2 步：1/4 图亮度 `ls` → 两尺度 3 遍盒模糊 → 细节带 `band`
  CPU 小图段（仅 apply 且 protect_skin 时）：`_skin_mask_from`（PIL GaussianBlur）
  GPU 第 3 趟：全分辨率合成（delta 按 `_up4_smooth` 同款整数插值放大、暗部/高光/
              肤色权重、亮度比例回乘、暗部兜底、高光收口、打包）

两个入口（与 lut_apply 同构）：
  - `apply_clarity_u8` / `midband_ratio_u8`：单算子调用（自己上传/读回一次）；
  - `apply_clarity_buf` / `midband_ratio_buf`：GPU 会话内部用 —— 直接在驻留缓冲上跑。
"""
from __future__ import annotations

import struct

import numpy as np

from .. import clarity as clarity_mod
from .. import film_engine as fe
from . import blur as gpu_blur
from . import device, engine, shaders

_MIN_PIXELS = 160_000


def apply_clarity_u8(img_u8: np.ndarray, strength: float,
                     protect_skin: bool = True) -> np.ndarray | None:
    if not device.filters_enabled():
        return None
    img = np.ascontiguousarray(img_u8)
    if img.ndim != 3 or img.shape[2] < 3:
        return None
    h, w = img.shape[:2]
    s = float(np.clip(strength, 0.0, 1.0))
    if s <= 1e-3:
        return None  # CPU 直接原样返回，没必要上 GPU
    if h < 8 or w < 8 or h * w < _MIN_PIXELS:
        return None
    if not device.available():
        return None
    try:
        with device.compute_guard("clarity") as dev:
            return _run(dev, img[..., :3], s, bool(protect_skin))
    except device.GpuUnavailable:
        return None
    except Exception as e:  # noqa: BLE001
        device.note_failure(e, "clarity")
        return None


def midband_ratio_u8(img_u8: np.ndarray) -> float | None:
    """GPU 版 `clarity.midband_ratio`；不可用 / 太小 / 失败返回 None（CPU 走原实现）。"""
    if not device.filters_enabled():
        return None
    img = np.ascontiguousarray(img_u8)
    if img.ndim != 3 or img.shape[2] < 3:
        return None
    h, w = img.shape[:2]
    if h < 8 or w < 8 or h * w < _MIN_PIXELS:
        return None
    if not device.available():
        return None
    try:
        with device.compute_guard("midband") as dev:
            return _run_ratio(dev, img[..., :3])
    except device.GpuUnavailable:
        return None
    except Exception as e:  # noqa: BLE001
        device.note_failure(e, "midband")
        return None


def apply_clarity_buf(dev, src_buf, h: int, w: int, s: float, protect: bool,
                      dst_buf, hold: list) -> None:
    """GPU 会话内部：把驻留 `src_buf` 做局部层次写入 `dst_buf`（不读回整图）。"""
    wgpu = dev.wgpu
    h4, w4 = h // 4, w // 4
    nbytes = h * w * 4
    small_bytes = w4 * h4 * 16
    small = dev.acquire(small_bytes, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    hold.append(small)
    _down4_pass(dev, w, h, wgpu, src_buf, nbytes, small, small_bytes, hold)
    ls_buf, band_buf, nsmall = _small_ls_band(
        dev, w, h, wgpu, small, small_bytes, hold
    )

    if protect:
        small_np = np.frombuffer(
            engine.read_bytes(dev, small, small_bytes), dtype=np.float32
        ).reshape(h4, w4, 4)[..., :3].copy()
        mask = fe._skin_mask_from(small_np)
        mask_res = engine.storage_f32(dev, mask.astype(np.float32))
        hold.append(mask_res)
        mask_size = nsmall * 4
    else:
        dummy = dev.acquire(1024, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_DST)
        engine.write_buffer(dev, dummy, 0, b"\x00" * 1024)
        hold.append(dummy)
        mask_res, mask_size = dummy, 1024

    pipe = dev.pipeline("clarity_apply", shaders.WGSL_CLARITY_APPLY)
    uni = engine.upload(
        dev,
        struct.pack(
            "<4I4fI3I",
            w, h, w4, h4,
            s * clarity_mod._GAIN, clarity_mod._SHADOW_FLOOR,
            clarity_mod._HIGHLIGHT_CEIL, clarity_mod._SKIN_DAMP,
            1 if protect else 0, 0, 0, 0,
        ),
        wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
    )
    hold.append(uni)
    engine.run_pass(
        dev, pipe,
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": src_buf, "offset": 0, "size": nbytes}},
            {"binding": 2, "resource": {"buffer": dst_buf, "offset": 0, "size": nbytes}},
            {"binding": 3, "resource": {"buffer": band_buf, "offset": 0, "size": nsmall * 4}},
            {"binding": 4, "resource": {"buffer": mask_res, "offset": 0, "size": mask_size}},
        ],
        engine.dispatch_grid(w, h),
    )


def midband_ratio_buf(dev, src_buf, h: int, w: int, hold: list) -> float:
    """GPU 会话内部：直接对驻留缓冲算 `midband_ratio`（只回读两张 1/4 图）。"""
    wgpu = dev.wgpu
    h4, w4 = h // 4, w // 4
    nbytes = h * w * 4
    small_bytes = w4 * h4 * 16
    small = dev.acquire(small_bytes, wgpu.BufferUsage.STORAGE)
    hold.append(small)
    _down4_pass(dev, w, h, wgpu, src_buf, nbytes, small, small_bytes, hold)
    ls_buf, band_buf, nsmall = _small_ls_band(
        dev, w, h, wgpu, small, small_bytes, hold
    )
    ls = np.frombuffer(engine.read_bytes(dev, ls_buf, nsmall * 4), dtype=np.float32)
    band = np.frombuffer(engine.read_bytes(dev, band_buf, nsmall * 4), dtype=np.float32)
    if band.size == 0:
        return 0.0
    return float(np.abs(band).mean() / max(float(ls.mean()), clarity_mod._AUTO_LUM_FLOOR))


def _small_ls_band(dev, w: int, h: int, wgpu, small, small_bytes: int, hold: list):
    """在驻留的 1/4 图 `small` 上算 ls 与 band（GPU）；返回 (ls_buf, band_buf, nsmall)。"""
    h4, w4 = h // 4, w // 4
    nsmall = w4 * h4
    ls_buf = dev.acquire(nsmall * 4, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    hold.append(ls_buf)
    pipe_ls = dev.pipeline("clarity_ls", shaders.WGSL_CLARITY_LS)
    uni_ls = engine.upload(
        dev, struct.pack("<2I", w4, h4),
        wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
    )
    hold.append(uni_ls)
    engine.run_pass(
        dev, pipe_ls,
        [
            {"binding": 0, "resource": {"buffer": uni_ls}},
            {"binding": 1, "resource": {"buffer": small, "offset": 0, "size": small_bytes}},
            {"binding": 2, "resource": {"buffer": ls_buf, "offset": 0, "size": nsmall * 4}},
        ],
        engine.dispatch_grid(w4, h4),
    )
    # 半径与 clarity._detail_band 同口径（基于 1/4 图短边，blur 内 r=round(sigma*0.9)）
    short4 = float(min(h4, w4))
    r_base = max(1, int(round(max(1.0, clarity_mod._SIGMA_FINE * short4) * 0.9)))
    r_mid = max(1, int(round(max(3.0, clarity_mod._SIGMA_MID * short4) * 0.9)))
    base_buf, t1 = gpu_blur.box_blur_field(dev, ls_buf, w4, h4, r_base, 3, "edge")
    mid_buf, t2 = gpu_blur.box_blur_field(dev, ls_buf, w4, h4, r_mid, 3, "edge")
    hold.extend(t1)
    hold.extend(t2)
    band_buf = dev.acquire(nsmall * 4, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    hold.append(band_buf)
    pipe_band = dev.pipeline("clarity_band", shaders.WGSL_BAND_MIX)
    uni_bm = engine.upload(
        dev, struct.pack("<4I", nsmall, 0, 0, 0),
        wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
    )
    hold.append(uni_bm)
    engine.run_pass(
        dev, pipe_band,
        [
            {"binding": 0, "resource": {"buffer": uni_bm}},
            {"binding": 1, "resource": {"buffer": ls_buf, "offset": 0, "size": nsmall * 4}},
            {"binding": 2, "resource": {"buffer": base_buf, "offset": 0, "size": nsmall * 4}},
            {"binding": 3, "resource": {"buffer": mid_buf, "offset": 0, "size": nsmall * 4}},
            {"binding": 4, "resource": {"buffer": band_buf, "offset": 0, "size": nsmall * 4}},
        ],
        ((nsmall + 63) // 64, 1),
    )
    return ls_buf, band_buf, nsmall


def _down4_pass(dev, w: int, h: int, wgpu, src_buf, nbytes: int, small,
                small_bytes: int, hold: list) -> None:
    w4, h4 = w // 4, h // 4
    pipe_down = dev.pipeline("clarity_down", shaders.WGSL_CLARITY_DOWN)
    uni_d = engine.upload(
        dev, struct.pack("<4I", w, h, w4, h4),
        wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
    )
    hold.append(uni_d)
    engine.run_pass(
        dev, pipe_down,
        [
            {"binding": 0, "resource": {"buffer": uni_d}},
            {"binding": 1, "resource": {"buffer": src_buf, "offset": 0, "size": nbytes}},
            {"binding": 2, "resource": {"buffer": small, "offset": 0, "size": small_bytes}},
        ],
        engine.dispatch_grid(w4, h4),
    )


def _run(dev, rgb: np.ndarray, s: float, protect: bool) -> np.ndarray:
    wgpu = dev.wgpu
    h, w = rgb.shape[:2]
    nbytes = h * w * 4
    hold: list = []
    try:
        src = engine.upload(dev, engine.pack_rgba(rgb))
        hold.append(src)
        dst = dev.acquire(nbytes, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
        hold.append(dst)
        apply_clarity_buf(dev, src, h, w, s, protect, dst, hold)
        raw = engine.read_bytes(dev, dst, nbytes)
    finally:
        for b in hold:
            dev.release(b)
    return engine.unpack_rgb(raw, h, w)


def _run_ratio(dev, rgb: np.ndarray) -> float:
    wgpu = dev.wgpu
    h, w = rgb.shape[:2]
    nbytes = h * w * 4
    hold: list = []
    try:
        src = engine.upload(dev, engine.pack_rgba(rgb))
        hold.append(src)
        return midband_ratio_buf(dev, src, h, w, hold)
    finally:
        for b in hold:
            dev.release(b)
