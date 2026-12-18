"""肤色校正（`skintone.correct_region`）的 GPU 执行器。

分工：
  GPU：u8 RGB → CIELAB（`WGSL_LAB_SPLIT`，与 `colortransfer.rgb_to_lab` 同式）；
  CPU：`region_stats`（L 分位带 + 腐蚀掩码 + 中位数，本来就在小样本上统计）+ 标量
       dh/dax/day/da + 羽化蒙版（PIL 高斯，ROI 上只要十几 ms）；
  GPU：逐像素 Lab 旋转/平移/颊部增量/明度曲线/色域二分收收（8 轮）/ Lab→sRGB/
       按羽化 alpha 贴回 —— 这一段在 CPU 上 24MP 脸框约 570ms。
"""
from __future__ import annotations

import struct

import numpy as np

from .. import skintone
from .. import skinretouch
from . import device, engine, shaders

_MIN_PIXELS = 40_000


def correct_region_u8(rgb_u8, skin_mask, cheek_mask, anchor=None, p=None):
    """GPU 版 `skintone.correct_region`；不满足/不可用/失败返回 None（走 CPU 原实现）。"""
    if p is None or not device.filters_enabled():
        return None
    src = np.ascontiguousarray(rgb_u8)
    if src.ndim != 3 or src.shape[2] < 3:
        return None
    h, w = src.shape[:2]
    if h < 8 or w < 8 or h * w < _MIN_PIXELS:
        return None
    m = np.asarray(skin_mask) > 0
    if not m.any():
        return None
    if not device.available():
        return None
    try:
        with device.compute_guard("skintone") as dev:
            return _run(dev, src[..., :3], skin_mask, cheek_mask, anchor, p)
    except device.GpuUnavailable:
        return None
    except Exception as e:  # noqa: BLE001
        device.note_failure(e, "skintone")
        return None


def _run(dev, rgb, skin_mask, cheek_mask, anchor, p):
    wgpu = dev.wgpu
    h, w = rgb.shape[:2]
    n = w * h
    nbytes = n * 4
    hold: list = []
    try:
        src_buf = engine.upload(dev, engine.pack_rgba(rgb))
        hold.append(src_buf)
        lab_buf = dev.acquire(n * 16, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
        hold.append(lab_buf)
        uni = engine.upload(
            dev, struct.pack("<4I", w, h, 0, 0),
            wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
        )
        hold.append(uni)
        engine.run_pass(
            dev, dev.pipeline("lab_split", shaders.WGSL_LAB_SPLIT),
            [
                {"binding": 0, "resource": {"buffer": uni}},
                {"binding": 1, "resource": {"buffer": src_buf, "offset": 0, "size": nbytes}},
                {"binding": 2, "resource": {"buffer": lab_buf, "offset": 0, "size": n * 16}},
            ],
            engine.dispatch_grid(w, h),
        )
        lab = np.frombuffer(
            engine.read_bytes(dev, lab_buf, n * 16), dtype=np.float32
        ).reshape(h, w, 4)[..., :3].copy()

        # ---- CPU 统计与标量（与 correct_region 逐字同源）----
        cur = skintone.region_stats(lab, skin_mask, cheek_mask)
        if cur is None:
            return None
        if anchor is None:
            anchor = skintone.SkinAnchor(hue=cur["hue"], chroma=cur["chroma"],
                                         cheek_a=cur["cheek_a"])
        dh, dax, day = skintone.correction_amounts(anchor, cur, p)
        da = 0.0
        if p.blush > 1e-3 or anchor.cheek_a != cur["cheek_a"]:
            pred = skintone.predicted_cheek_a(lab, cur["core"], cheek_mask, dh, dax)
            if pred is not None:
                da = (anchor.cheek_a + p.blush) - pred
        if (abs(dh) < 1e-3 and abs(dax) < 1e-3 and abs(day) < 1e-3
                and abs(da) < 1e-3 and abs(p.brighten) < 1e-3
                and abs(p.lift) < 1e-3):
            return None  # CPU 原样返回

        alpha = skinretouch._feather(skin_mask, skintone.FEATHER_RADIUS)
        alpha = (alpha * m_f(skin_mask)).astype(np.float32)
        alpha_buf = engine.storage_f32(dev, alpha)
        hold.append(alpha_buf)
        cheek_on = abs(da) > 1e-3
        if cheek_on:
            cheek_alpha = skintone._cheek_alpha(cheek_mask).astype(np.float32)
            cheek_buf = engine.storage_f32(dev, cheek_alpha)
            hold.append(cheek_buf)
        else:
            cheek_buf = alpha_buf  # 不读取，占位

        t_w = max(0.0, float(p.brighten) / skintone.TONE_SPAN)
        uni2 = engine.upload(
            dev,
            struct.pack(
                "<4I24f",
                w, h, 0, 0,
                float(dh), float(dax), float(day), float(da),
                float(t_w), float(p.brighten), 1.0 if cheek_on else 0.0, 0.0,
                float(skintone.C_LOW), float(skintone.L_SAFE), float(skintone.L_FULL),
                float(skintone.L_DARK_SAFE), float(skintone.L_DARK_FULL),
                float(skintone.WHITEN_GAIN), float(skintone.WHITEN_SHADOW_BOOST),
                float(skintone.WHITE_CHROMA_RATIO), float(skintone._GAMUT_EPS),
                float(p.lift), float(skintone.LIFT_GAIN), float(skintone.L_LIFT_LO),
                float(skintone.L_LIFT_HI), float(skintone.L_LIFT_KNEE),
                float(skintone.L_LIFT_CEIL), 0.0,
            ),
            wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
        )
        hold.append(uni2)
        dst = dev.acquire(nbytes, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
        hold.append(dst)
        engine.run_pass(
            dev, dev.pipeline("skintone_apply", shaders.WGSL_SKINTONE_APPLY),
            [
                {"binding": 0, "resource": {"buffer": uni2}},
                {"binding": 1, "resource": {"buffer": src_buf, "offset": 0, "size": nbytes}},
                {"binding": 2, "resource": {"buffer": lab_buf, "offset": 0, "size": n * 16}},
                {"binding": 3, "resource": {"buffer": alpha_buf, "offset": 0, "size": nbytes}},
                {"binding": 4, "resource": {"buffer": cheek_buf, "offset": 0, "size": nbytes}},
                {"binding": 5, "resource": {"buffer": dst, "offset": 0, "size": nbytes}},
            ],
            engine.dispatch_grid(w, h),
        )
        raw = engine.read_bytes(dev, dst, nbytes)
        return engine.unpack_rgb(raw, h, w)
    finally:
        for b in hold:
            dev.release(b)


def m_f(skin_mask) -> np.ndarray:
    """`skin_mask > 0` 的 float32 布尔乘子（对应 CPU 的 `(alpha * m)`）。"""
    return (np.asarray(skin_mask) > 0).astype(np.float32)
