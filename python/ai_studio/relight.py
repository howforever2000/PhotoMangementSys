"""人脸打光（自然柔光方向增益场，FEAT-210）：在线性光空间给每张脸补光。

链路：皮肤掩码 / 脸中心 → 低频椭圆穹顶方向场（wrap + softplus，无硬折点）→
脸部曝光自适应 EV（暗脸多补、亮脸收敛）→ 线性 RGB 指数增益 → 高光 headroom
软肩压缩（不硬 clip、不偏色）→ 宽羽化 alpha 贴回。

设计纪律：
  - **零推理**：人脸分析（SCRFD/BiSeNet 的 FaceAnalysis）由调用方给出并复用
    （磨皮/肤色已经跑过的结果直接拿来用），本模块只做纯像素计算，可离线单测；
  - **线性光乘性增益**：光强对成像是乘性关系（irradiance × albedo），在线性域
    做指数增益，暗部抬得多、亮部自动收敛；高光用 headroom 压缩保色相；
  - **方向场全图统一**：同一张照片光只有一个方向，多人脸按面积加权统一；
  - **曝光自适应**：只统计皮肤区中值亮度，暗场景/逆光补光更足，亮脸收敛；
  - 旧实现的 sRGB YCbCr 折点增益 + 皮肤掩码羽化贴回已废弃：贴回边界可见光圈、
    人物打光通道几乎不可见，且暗部/高光容易分层。
"""
from __future__ import annotations

import math
from typing import Sequence

import cv2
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


def _softplus(x: np.ndarray, k: float = 0.06) -> np.ndarray:
    """平滑 softplus：给穹顶光向场一条连续渐近，无可见折点 / 等高线环。"""
    y = x / k
    return np.where(y > 30.0, x, k * np.log1p(np.exp(np.minimum(y, 30.0)))).astype(np.float32)


def _smoothstep(lo: float, hi: float, x: np.ndarray) -> np.ndarray:
    """支持 lo > hi（反向渐变：内部 1、外部 0）。"""
    t = np.clip((x - lo) / (hi - lo), 0.0, 1.0)
    return (t * t * (3.0 - 2.0 * t)).astype(np.float32)


# sRGB uint8 ↔ 线性光查表：线性域乘法 / 高光压缩后编码回 sRGB。
_SRGB8 = np.arange(256, dtype=np.float32) / 255.0
_LINEAR_LUT = np.where(
    _SRGB8 <= 0.04045, _SRGB8 / 12.92, ((_SRGB8 + 0.055) / 1.055) ** 2.4
).astype(np.float32)
_LIN16 = np.linspace(0.0, 1.0, 65536, dtype=np.float32)
_SRGB_LUT = np.clip(
    np.rint(
        np.where(
            _LIN16 <= 0.0031308, _LIN16 * 12.92, 1.055 * _LIN16 ** (1.0 / 2.4) - 0.055
        )
        * 255.0
    ),
    0,
    255,
).astype(np.uint8)


def _encode_linear(lin: np.ndarray) -> np.ndarray:
    """线性 [0,1] → sRGB uint8（原地 clip 后 16-bit 查表）。"""
    np.clip(lin, 0.0, 1.0, out=lin)
    return _SRGB_LUT[np.rint(lin * 65535.0).astype(np.uint16)]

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
    """单脸打光：返回 (打光后的 ROI 像素, [h,w] 宽羽化 alpha)。

    arr_roi 为 uint8 RGB；skin 为该 ROI 的 tone_mask（0~1）；bbox_roi 是检测框
    在 ROI 坐标系里的 (x1,y1,x2,y2)，用来推算「脸半径」r（方向场的空间尺度）。
    增益场是线性光域的乘性 EV：柔和椭圆穹顶法线（wrap+softplus）→ 方向 shape，
    外加暗脸自适应的轻微 fill；外圈 smoothstep(1.72, 0.88, r) 宽羽化，
    边缘 ramp 归零，贴回不会出现光圈边缘。alpha 全 0 表示没有可用皮肤区。
    """
    h, w = cls_map.shape
    zero = np.zeros((h, w), np.float32)
    if arr_roi.shape[:2] != (h, w):
        return arr_roi, zero
    skin_arr = np.asarray(skin, np.float32)
    if skin_arr.shape != (h, w):
        return arr_roi, zero
    skinb = skin_arr > 0.5
    if not skinb.any():
        return arr_roi, zero
    strength = float(np.clip(strength, 0.0, 1.6))
    if strength <= 1e-3:
        return arr_roi, zero

    cx, cy = eye_center(cls_map, bbox_roi)
    x1, y1, x2, y2 = bbox_roi
    rx = max((x2 - x1) / 2.0, 6.0)
    ry = max((y2 - y1) / 2.0, 6.0)
    # 低分辨率光场网格（≤384）：先算平滑法线/E V 场再双线性上采样，避免逐像素噪声。
    fh = int(min(384, max(8, h)))
    fw = int(min(384, max(8, round(w * fh / max(h, 1)))))
    xs = (np.arange(fw, dtype=np.float32) + 0.5) * (w / fw) - 0.5
    ys = (np.arange(fh, dtype=np.float32) + 0.5) * (h / fh) - 0.5
    NX = ((xs - cx) / rx)[None, :]
    NY = ((ys - cy) / ry)[:, None]
    r2 = NX * NX + NY * NY
    r = np.sqrt(r2)
    # 椭圆穹顶法线：脸部像朝镜头鼓起的柔和曲面，方向受光面沿 light_dir 抬升。
    nz = np.sqrt(np.clip(1.0 - 0.72 * r2, 0.06, 1.0))
    inv = 1.0 / np.sqrt(NX * NX + NY * NY + nz * nz + 1e-6)
    ux, uy = float(light_dir[0]), float(light_dir[1])
    lx, ly, lz = ux * 0.84, uy * 0.84, 0.72
    ln = math.sqrt(lx * lx + ly * ly + lz * lz) or 1.0
    lx, ly, lz = lx / ln, ly / ln, lz / ln
    ndl = (NX * inv) * lx + (NY * inv) * ly + (nz * inv) * lz
    wrap = 0.42
    wl = _softplus((ndl + wrap) / (1.0 + wrap), 0.06)
    inner = r <= 1.0
    center = float(wl[inner].mean()) if inner.any() else float(wl.mean())
    shape = np.tanh((wl - center) / 0.36).astype(np.float32)
    # 脸部曝光自适应（只统计皮肤区）：暗脸补光更足，亮脸收敛。
    arrf = arr_roi.astype(np.float32)
    luma255 = arrf[..., 0] * 0.2126 + arrf[..., 1] * 0.7152 + arrf[..., 2] * 0.0722
    med = float(np.median(luma255[skinb]))
    dim = float(1.0 - _smoothstep(75.0, 150.0, med))
    ev_fill = strength * (0.10 + 0.30 * dim)
    ev_dir_amp = strength * (0.22 + 0.12 * dim)
    mask = _smoothstep(1.72, 0.88, r).astype(np.float32)
    ev = mask * (ev_fill + ev_dir_amp * shape)
    gain = np.exp2(ev).astype(np.float32)
    # 色温：线性域轻微通道偏移，只作用在受光区域。
    t_grid = (float(temp) * strength * mask * (0.45 + 0.55 * wl)).astype(np.float32)
    gain_r = gain * (1.0 + 0.10 * t_grid)
    gain_b = gain * (1.0 - 0.10 * t_grid)

    def _up(a: np.ndarray) -> np.ndarray:
        return cv2.resize(a.astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR)

    gr = _up(gain_r)[..., None]
    gg = _up(gain)[..., None]
    gb = _up(gain_b)[..., None]
    alpha = np.clip(_up(mask), 0.0, 1.0)
    # 6% 边缘渐变坡道：ROI 边界 alpha 必为 0，贴回时绝无接缝。
    ramp_x = np.minimum(np.arange(w) / (0.06 * w), (w - 1 - np.arange(w)) / (0.06 * w))
    ramp_y = np.minimum(np.arange(h) / (0.06 * h), (h - 1 - np.arange(h)) / (0.06 * h))
    ramp = np.clip(np.minimum(ramp_y[:, None], ramp_x[None, :]), 0, 1).astype(np.float32)
    alpha = (alpha * ramp).astype(np.float32)

    rgb_u8 = np.ascontiguousarray(arr_roi, dtype=np.uint8)
    out = np.empty_like(rgb_u8)
    tile = 512
    for y0 in range(0, h, tile):
        ys1 = slice(y0, min(h, y0 + tile))
        lin = _LINEAR_LUT[rgb_u8[ys1]]
        gain3 = np.concatenate([gr[ys1], gg[ys1], gb[ys1]], axis=-1)
        lit = lin * gain3
        # 高光软肩（headroom 压缩）：提亮部分按剩余空间等比收敛，色相不漂、
        # 不硬切 sRGB 255；暗部负向增量原样保留。
        extra = lit - lin
        pos = np.maximum(extra, 0.0)
        neg = np.minimum(extra, 0.0)
        head = 1.0 - np.max(lin, axis=-1, keepdims=True)
        emax = np.max(pos, axis=-1, keepdims=True)
        k = head / (head + emax + 1e-6)
        lin_out = lin + neg + pos * k
        out[ys1] = _encode_linear(lin_out.astype(np.float32))
    return out, alpha


__all__ = [
    "DIRECTIONS",
    "auto_light_dir",
    "eye_center",
    "low_pass",
    "relight_roi",
    "unify_light_dirs",
]
