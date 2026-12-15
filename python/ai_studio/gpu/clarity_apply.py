"""局部层次（`clarity.apply_clarity`）的 GPU 执行器。

分工（与胶片同一纪律：全分辨率只走 GPU，CPU 只碰 1/4 图）：
  GPU 第 1 趟：全分辨率 u8 → 1/4 图 rgb（与 `_down4` 同口径的 4×4 块平均）
  CPU 小图段：`ls` / `_detail_band`（两次 3×盒模糊）/ `_skin_mask_from` —— 都在
              1/4 图上，24MP 时只有 150 万像素，实测百毫秒量级
  GPU 第 2 趟：全分辨率合成（delta 按 `_up4_smooth` 同款整数插值放大、暗部/高光/
              肤色权重、亮度比例回乘、暗部兜底、高光收口、打包）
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


def _run(dev, rgb: np.ndarray, s: float, protect: bool) -> np.ndarray:
    wgpu = dev.wgpu
    h, w = rgb.shape[:2]
    h4, w4 = h // 4, w // 4
    n_px = h * w
    nbytes = n_px * 4
    small_bytes = w4 * h4 * 16

    src = engine.upload(dev, engine.pack_rgba(rgb))
    small = dev.acquire(small_bytes, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    band_buf = mask_buf = dummy = None
    ls_buf = None
    blur_temps: list = []
    extra = []
    try:
        # ---- 第 1 趟：全分辨率 u8 → 1/4 图 rgb ----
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

        # ---- 第 2 步（GPU）：1/4 图亮度 → 两个尺度盒模糊 → 细节带 ----
        # CPU 旧路径在 1/4 图上做 12 趟 cumsum 盒模糊（24MP 时 ~156ms），这里全在 GPU。
        nsmall = w4 * h4
        ls_buf = dev.acquire(nsmall * 4, wgpu.BufferUsage.STORAGE)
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
        band_buf = dev.acquire(nsmall * 4, wgpu.BufferUsage.STORAGE)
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

        # ---- CPU 小图段：肤色掩码（PIL GaussianBlur 口径，保持与旧路径一致）----
        if protect:
            small_np = np.frombuffer(
                engine.read_bytes(dev, small, small_bytes), dtype=np.float32
            ).reshape(h4, w4, 4)[..., :3].copy()
            mask = fe._skin_mask_from(small_np)
            mask_buf = engine.storage_f32(dev, mask.astype(np.float32))

        # ---- 第 2 趟：全分辨率合成 ----
        dummy = dev.acquire(1024, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_DST)
        dev.queue.write_buffer(dummy, 0, b"\x00" * 1024)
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
                {"binding": 3, "resource": {"buffer": band_buf, "offset": 0, "size": w4 * h4 * 4}},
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
