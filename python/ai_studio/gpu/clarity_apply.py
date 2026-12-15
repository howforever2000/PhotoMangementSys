"""局部层次（`clarity.apply_clarity`）与 `clarity.midband_ratio` 的 GPU 执行器。

分工（与胶片同一纪律：全分辨率只走 GPU，CPU 只碰 1/4 图）：
  GPU 第 1 趟：全分辨率 u8 → 1/4 图 rgb（与 `_down4` 同口径的 4×4 块平均）
  GPU 第 2 步：1/4 图亮度 `ls` → 两尺度 3 遍盒模糊 → 细节带 `band`
  CPU 小图段（仅 apply 且 protect_skin 时）：`_skin_mask_from`（PIL GaussianBlur）
  GPU 第 3 趟：全分辨率合成（delta 按 `_up4_smooth` 同款整数插值放大、暗部/高光/
              肤色权重、亮度比例回乘、暗部兜底、高光收口、打包）

`midband_ratio`（`clarity.auto_strength` 的自适应强度依据）复用同一套第 1~2 步，
只回读 `ls` / `band` 两张 1/4 图算 `|band|.mean() / max(ls.mean(), 0.35)`，避免在
CPU 上做全图 float 转换 + 12 趟盒模糊（24MP 约 200ms）。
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


def _small_ls_band(dev, w: int, h: int, wgpu, small, small_bytes: int,
                   extra: list, blur_temps: list):
    """在驻留的 1/4 图 `small` 上算 ls 与 band（GPU）；返回 (ls_buf, band_buf, nsmall)。"""
    h4, w4 = h // 4, w // 4
    nsmall = w4 * h4
    ls_buf = dev.acquire(nsmall * 4, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    pipe_ls = dev.pipeline("clarity_ls", shaders.WGSL_CLARITY_LS)
    uni_ls = engine.upload(
        dev, struct.pack("<2I", w4, h4),
        wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
    )
    extra.append(uni_ls)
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
    blur_temps.extend(t1)
    blur_temps.extend(t2)
    band_buf = dev.acquire(nsmall * 4, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    pipe_band = dev.pipeline("clarity_band", shaders.WGSL_BAND_MIX)
    uni_bm = engine.upload(
        dev, struct.pack("<4I", nsmall, 0, 0, 0),
        wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
    )
    extra.append(uni_bm)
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


def _down4_pass(dev, w: int, h: int, wgpu, src, nbytes: int, small, small_bytes: int,
                extra: list) -> None:
    w4, h4 = w // 4, h // 4
    pipe_down = dev.pipeline("clarity_down", shaders.WGSL_CLARITY_DOWN)
    uni_d = engine.upload(
        dev, struct.pack("<4I", w, h, w4, h4),
        wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
    )
    extra.append(uni_d)
    engine.run_pass(
        dev, pipe_down,
        [
            {"binding": 0, "resource": {"buffer": uni_d}},
            {"binding": 1, "resource": {"buffer": src, "offset": 0, "size": nbytes}},
            {"binding": 2, "resource": {"buffer": small, "offset": 0, "size": small_bytes}},
        ],
        engine.dispatch_grid(w4, h4),
    )


def _run(dev, rgb: np.ndarray, s: float, protect: bool) -> np.ndarray:
    wgpu = dev.wgpu
    h, w = rgb.shape[:2]
    h4, w4 = h // 4, w // 4
    n_px = h * w
    nbytes = n_px * 4
    small_bytes = w4 * h4 * 16

    src = engine.upload(dev, engine.pack_rgba(rgb))
    small = dev.acquire(small_bytes, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    band_buf = mask_buf = dummy = ls_buf = None
    blur_temps: list = []
    extra = []
    try:
        _down4_pass(dev, w, h, wgpu, src, nbytes, small, small_bytes, extra)
        ls_buf, band_buf, nsmall = _small_ls_band(
            dev, w, h, wgpu, small, small_bytes, extra, blur_temps
        )

        # ---- CPU 小图段：肤色掩码（PIL GaussianBlur 口径，保持与旧路径一致）----
        if protect:
            small_np = np.frombuffer(
                engine.read_bytes(dev, small, small_bytes), dtype=np.float32
            ).reshape(h4, w4, 4)[..., :3].copy()
            mask = fe._skin_mask_from(small_np)
            mask_buf = engine.storage_f32(dev, mask.astype(np.float32))

        # ---- 第 2 趟：全分辨率合成 ----
        dummy = dev.acquire(1024, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_DST)
        engine.write_buffer(dev, dummy, 0, b"\x00" * 1024)
        extra.append(dummy)
        mask_res = mask_buf if mask_buf is not None else dummy
        mask_size = w4 * h4 * 4 if mask_buf is not None else 1024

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
        extra.append(uni)
        dst = engine.pixel_buffer(dev, n_px, wgpu.BufferUsage.COPY_SRC)
        extra.append(dst)
        engine.run_pass(
            dev, pipe,
            [
                {"binding": 0, "resource": {"buffer": uni}},
                {"binding": 1, "resource": {"buffer": src, "offset": 0, "size": nbytes}},
                {"binding": 2, "resource": {"buffer": dst, "offset": 0, "size": nbytes}},
                {"binding": 3, "resource": {"buffer": band_buf, "offset": 0, "size": nsmall * 4}},
                {"binding": 4, "resource": {"buffer": mask_res, "offset": 0, "size": mask_size}},
            ],
            engine.dispatch_grid(w, h),
        )
        raw = engine.read_bytes(dev, dst, nbytes)
        return engine.unpack_rgb(raw, h, w)
    finally:
        for b in (src, small, ls_buf, band_buf, mask_buf, *blur_temps, *extra):
            if b is not None:
                dev.release(b)


def _run_ratio(dev, rgb: np.ndarray) -> float:
    wgpu = dev.wgpu
    h, w = rgb.shape[:2]
    h4, w4 = h // 4, w // 4
    n_px = h * w
    nbytes = n_px * 4
    small_bytes = w4 * h4 * 16

    src = engine.upload(dev, engine.pack_rgba(rgb))
    small = dev.acquire(small_bytes, wgpu.BufferUsage.STORAGE)
    ls_buf = band_buf = None
    blur_temps: list = []
    extra = []
    try:
        _down4_pass(dev, w, h, wgpu, src, nbytes, small, small_bytes, extra)
        ls_buf, band_buf, nsmall = _small_ls_band(
            dev, w, h, wgpu, small, small_bytes, extra, blur_temps
        )
        ls = np.frombuffer(engine.read_bytes(dev, ls_buf, nsmall * 4), dtype=np.float32)
        band = np.frombuffer(engine.read_bytes(dev, band_buf, nsmall * 4), dtype=np.float32)
        if band.size == 0:
            return 0.0
        mean_ls = float(ls.mean())
        return float(np.abs(band).mean() / max(mean_ls, clarity_mod._AUTO_LUM_FLOOR))
    finally:
        for b in (src, small, ls_buf, band_buf, *blur_temps, *extra):
            if b is not None:
                dev.release(b)
