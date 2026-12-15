"""人脸打光（方向光增益场，FEAT-210）：把 `.pi/relight-probe/relight_probe.py`
探针验证过的 v5 算法落成可复用模块。链路：皮肤掩码 → 单脸低频方向增益
（乘性，只动 Y 通道）→ 高光软压缩 → 暖/冷色温（只在受光侧）→ 羽化 alpha。

设计纪律：
  - **零推理**：人脸分析（SCRFD/BiSeNet 的 FaceAnalysis）由调用方给出并复用
    （磨皮/肤色已经跑过的结果直接拿来用），本模块只做纯像素计算，可离线单测；
  - **乘性增益而不是加法**：光强对成像亮度是乘性关系（irradiance × albedo），
    加法补光会把暗部均匀抬亮、亮部反而压不掉，人脸容易「浮」在背景上；乘性在
    亮部自动收敛、暗部抬升更多，纹理按增益同比例缩放，不会糊；
  - **自动贴合原图光形**：先测脸部当前低频亮度（皮肤掩码内中值），暗脸放行更大
    增益（dark_boost）、亮脸收敛（bright_scale）——逆光/侧光/屏幕光都自适应，
    不做 target/low 替换式重打光（会把原有明暗压平，净亮度几乎不变，探针 v1 教训）；
  - 探针教训（v2/v4）：增益上限 1.50 + 高光 tanh 软压缩兜底，方向场全图统一
    （同一张照片光只有一个方向），否则多人脸各亮各的。
"""
from __future__ import annotations

import math
from typing import Sequence

import numpy as np
from PIL import Image

from . import faceparse, skinretouch

# 方向档位 → 单位光向 (ux, uy)。u 指向「受光侧」，y 轴向下（图像坐标）：
# uy < 0 = 光从上方来。正面档故意给轻微俯角（0,-0.55），符合室内主光的自然习惯。
DIRECTIONS: dict[str, tuple[float, float]] = {
    "c": (0.0, -0.55),
    "l": (-0.95, -0.31),
    "r": (0.95, -0.31),
    "t": (0.0, -1.0),
    "b": (0.0, 0.6),
    "lt": (-0.71, -0.71),
    "rt": (0.71, -0.71),
    "lb": (-0.66, 0.53),
    "rb": (0.66, 0.53),
}

_AUTO_FALLBACK = (0.0, -0.5)


def _box1d_last(a: np.ndarray, r: int) -> np.ndarray:
    """沿最后一维的滑动均值（cumsum 实现，O(n)），边缘用收缩窗口而不是补零。"""
    n = a.shape[-1]
    if r < 1 or n < 2:
        return a
    c = np.cumsum(a, axis=-1, dtype=np.float64)
    pad_hi = c[..., -1:]
    c_lo = np.concatenate([np.zeros_like(pad_hi), c], axis=-1)
    c_hi = np.concatenate([c, pad_hi], axis=-1)
    idx_hi = np.minimum(np.arange(n) + r + 1, n)
    idx_lo = np.maximum(np.arange(n) - r, 0)
    win = c_hi[..., idx_hi] - c_lo[..., idx_lo]
    return (win / (idx_hi - idx_lo)).astype(np.float32)


def low_pass(arr: np.ndarray, sigma: float) -> np.ndarray:
    """近似高斯低通：3 次盒滤波（方差≈sigma²，中心极限定理），sigma 过小原样返回。"""
    if sigma < 0.4:
        return arr
    r = max(1, int(sigma * 0.6))
    out = arr.astype(np.float32)
    # GPU 通路（边缘收缩窗口、 3 遍盒式，与下面 numpy 同口径）；太小时返回 None。
    if out.ndim == 2:
        from .gpu import blur as gpu_blur

        gpu_out = gpu_blur.box3_2d(out, r, mode="shrink")
        if gpu_out is not None:
            return gpu_out
    for _ in range(3):
        out = _box1d_last(_box1d_last(out, r).swapaxes(-1, -2), r).swapaxes(-1, -2)
    return out


def _softclip(y: np.ndarray, knee: float = 235.0, head: float = 20.0) -> np.ndarray:
    """高光软压缩：只压缩超过 knee 的部分为 tanh 渐近，knee 以下原样保留。

    为什么不用硬 clip：乘性增益把受光侧推过 255 时，硬裁剪会在额头/鼻梁切出
    一块块平顶死白；tanh 渐近保住高光过渡（探针 v3 教训）。
    """
    over = np.maximum(y - knee, 0.0)
    return np.minimum(y, knee) + head * np.tanh(over / head)


def eye_center(cls_map: np.ndarray, bbox_roi: tuple[float, float, float, float]) -> tuple[float, float]:
    """光向场锚点：双眼质心（l_eye/r_eye/eye_g 三类并集，戴眼镜也不漂）。

    为什么不用皮肤质心：皮肤掩码含脖颈/耳朵，质心会掉到下巴以下，光向场
    整体偏移；双眼质心才是「脸中心」的稳定代理。解析失败退回检测框中心。
    """
    ids = (faceparse.IDX["l_eye"], faceparse.IDX["r_eye"], faceparse.IDX["eye_g"])
    ys, xs = np.nonzero(np.isin(cls_map, ids))
    if len(xs) >= 8:
        return float(xs.mean()), float(ys.mean())
    x1, y1, x2, y2 = bbox_roi
    return (x1 + x2) / 2.0, (y1 + y2) / 2.0


def auto_light_dir(y: np.ndarray, skin: np.ndarray, cx: float, cy: float) -> tuple[float, float]:
    """按脸部明暗梯度估计现有多光源方向：左半脸 vs 右半脸、上半 vs 下半的低频亮度差。

    返回单位向量（指向更亮的一侧）。差异太小（<2 级灰度）说明光已经均匀，
    退回轻微顶光 —— 此时用户再拉强度也只会得到自然的均匀补光。
    """
    ys, xs = np.nonzero(skin > 0.5)
    if len(xs) < 64:
        return _AUTO_FALLBACK
    lum = y[ys, xs]
    dx = lum[xs >= cx].mean() - lum[xs < cx].mean()
    dy = lum[ys >= cy].mean() - lum[ys < cy].mean()
    n = math.hypot(dx, dy)
    if n < 2.0:
        return _AUTO_FALLBACK
    return dx / n, dy / n


def unify_light_dirs(
    dirs: Sequence[tuple[float, float]], weights: Sequence[float]
) -> tuple[float, float]:
    """全图统一光向：按脸面积加权的向量和再归一化（照片里光只有一个方向）。"""
    vx = sum(u * w for (u, _), w in zip(dirs, weights))
    vy = sum(v * w for (_, v), w in zip(dirs, weights))
    n = math.hypot(vx, vy)
    if n < 1e-6:
        return _AUTO_FALLBACK
    return vx / n, vy / n


def relight_roi(
    arr_roi: np.ndarray,
    cls_map: np.ndarray,
    skin: np.ndarray,
    bbox_roi: tuple[float, float, float, float],
    strength: float,
    light_dir: tuple[float, float],
    temp: float = 0.0,
) -> tuple[np.ndarray, np.ndarray]:
    """单脸打光：返回 (打光后的 ROI 像素, [h,w] 羽化 alpha)。

    arr_roi 为 uint8 RGB；skin 为该 ROI 的 tone_mask（0~1）；bbox_roi 是检测框
    在 ROI 坐标系里的 (x1,y1,x2,y2)，用来推算「脸半径」r（方向场的空间尺度）。
    alpha 全 0 表示该脸没有可用皮肤区，调用方应原样跳过。
    """
    h, w = cls_map.shape
    skinb = skin > 0.5
    if not skinb.any():
        return arr_roi, np.zeros((h, w), np.float32)

    ycbcr = Image.fromarray(arr_roi, "RGB").convert("YCbCr")
    y = np.asarray(ycbcr, dtype=np.float32)[:, :, 0]
    cb = np.asarray(ycbcr, dtype=np.float32)[:, :, 1]
    cr = np.asarray(ycbcr, dtype=np.float32)[:, :, 2]

    # 脸部中值亮度（只统计皮肤区）：暗场景/亮脸自适应的唯一依据
    med = float(np.median(y[skinb]))
    # 暗脸放行更大增益（1.6-med/90 ∈ [1,1.5]），亮脸收敛（(120-med)/80 ∈ [0.35,1]）
    dark_boost = float(np.clip(1.6 - med / 90.0, 1.0, 1.5))
    bright_scale = float(np.clip((120.0 - med) / 80.0, 0.35, 1.0))

    cx, cy = eye_center(cls_map, bbox_roi)
    r = max((bbox_roi[2] - bbox_roi[0]) / 2.0, 8.0)
    ux, uy = light_dir
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    # 沿光向的投影距离（以脸半径归一）：受光侧 lit∈[0,1]，背光侧 dark∈[0,1]
    d = ((xx - cx) * ux + (yy - cy) * uy) / r
    lit = np.clip(d, 0, 1) ** 1.2
    dark = np.clip(-d, 0, 1)

    s = strength * dark_boost * bright_scale
    # 增益 = 受光侧提 +0.32、背光侧微压 -0.10、整体轻填充 +0.15（常数项让
    # 「正面档」也有均匀补光感）；上限 1.50 兜底，防止暗脸被推成高光死白
    gain = np.clip(
        1.0 + s * (0.32 * lit - 0.10 * dark + 0.15 * (0.55 + 0.45 * lit)), 0.85, 1.50
    )
    y_out = _softclip(y * gain)

    # 色温只作用于受光侧（lit_w 是「受光程度」的低频权重）：暖 = cr+/cb-，冷反向。
    # 走 YCbCr 的 Cr/Cb 而不是 RGB 通道乘系数，是为了不把亮度一起扰动。
    if abs(temp) > 1e-3:
        lit_w = low_pass(skinb.astype(np.float32) * lit, r / 6.0)
        cr = cr + temp * 9.0 * strength * lit_w
        cb = cb - temp * 5.0 * strength * lit_w

    y_out = np.clip(y_out, 0, 255).astype(np.uint8)
    cb_out = np.clip(cb, 0, 255).astype(np.uint8)
    cr_out = np.clip(cr, 0, 255).astype(np.uint8)
    rgb = Image.merge(
        "YCbCr",
        [
            Image.fromarray(y_out, "L"),
            Image.fromarray(cb_out, "L"),
            Image.fromarray(cr_out, "L"),
        ],
    ).convert("RGB")

    # alpha = 皮肤掩码高斯羽化 × 6% 边缘渐变坡道：贴回时绝无可见接缝
    alpha = skinretouch._feather(skin, max(1, int(r / 10.0)))
    ramp_x = np.minimum(np.arange(w) / (0.06 * w), (w - 1 - np.arange(w)) / (0.06 * w))
    ramp_y = np.minimum(np.arange(h) / (0.06 * h), (h - 1 - np.arange(h)) / (0.06 * h))
    ramp = np.clip(np.minimum(ramp_y[:, None], ramp_x[None, :]), 0, 1).astype(np.float32)
    return np.asarray(rgb), alpha * ramp


__all__ = [
    "DIRECTIONS",
    "auto_light_dir",
    "eye_center",
    "low_pass",
    "relight_roi",
    "unify_light_dirs",
]
