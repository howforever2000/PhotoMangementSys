"""参数化自适应胶片渲染引擎（纯 numpy，不依赖 opencv）。

为什么单独一个模块、且必须纯 numpy：
  1. 打包版 ai-server.exe 的 `excludes` 里有 `cv2`（见 python/ai-studio.spec），
     产品代码里加 `import cv2` 会直接让打包后的胶片模拟不可用；
  2. Lab 用的矩阵常量复用 `colortransfer`（同样是纯 numpy 实现），避免两套色彩口径。

管线（与 lab/adaptive_film 的验证脚本同源，差别只在实现层做了查表化）：
  场景统计 → 白平衡（只补色偏）→ 自动曝光归一 → 光晕 → 胶片曲线（LUT）
  → 分区色相/彩度重建 → 层间串色 → 分色调 → 色域压缩 → 颗粒 → 高光收口

硬约束（来自方案 v2 的验收线）：
  - 高光截断 ≤0.5%：`soft_limit` 把最亮通道压到 0.984 以下，逐通道 clamp 不会产生 254；
  - 同一风格跨场景亮度稳定（p50σ ≤0.02）：曝光归一是部分归一（0.8 次幂）+ 高光上限；
  - 强度可调且连续：`look` 对偏色/色相/彩度/对比做**乘性**放大，1.0 = 原配方。
"""
from __future__ import annotations

import math
from collections import OrderedDict
from typing import Any, Dict, Tuple

import numpy as np

from .colortransfer import _D, _M, _MINV, _WHITE

LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)

# 自动曝光目标中灰：0.190 是 lab 实测出来的（0.235 会把阴天高光一起抬白）
TARGET_MID = 0.190
LOWCON_GAMMA = 0.12

# 曲线查表：sqrt(E) 域 16k 点、逐通道。实测与逐像素幂函数的最大误差 <1e-5，
# 而单张 8MP 的曲线耗时从 2.4s 降到 0.5s 量级。
_CURVE_N = 16384
_CURVE_EMAX = 6.0
_CURVE_UMAX = math.sqrt(_CURVE_EMAX)


# --------------------------------------------------------------------------- sRGB 查表
def _build_srgb_tables(n: int = 65536) -> Tuple[np.ndarray, np.ndarray]:
    """sqrt 域 64k 的 sRGB 正/反变换表（float→float 的高频调用走这里）。

    为什么按 sqrt(x) 采样：sRGB 曲线在 0 附近斜率大，按 x 均匀采样会在暗部丢精度；
    sqrt 域等距采样把相对误差压到 1e-6 量级，且索引只要一次 sqrt + 一次 take。

    两张表都以「自己定义域」的 sqrt 为索引：
      dec：索引 sqrt(显示值) → 线性光；
      enc：索引 sqrt(线性光) → 显示值。
    """
    u = np.linspace(0.0, 1.0, n, dtype=np.float32)
    x = (u * u).astype(np.float32)
    dec = np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4)
    enc = np.where(x <= 0.0031308, x * 12.92, 1.055 * np.power(x, 1.0 / 2.4) - 0.055)
    return np.clip(dec, 0.0, 1.0).astype(np.float32), np.clip(enc, 0.0, 1.0).astype(np.float32)


_DEC_TAB, _ENC_TAB = _build_srgb_tables()


def _build_dec8() -> np.ndarray:
    """uint8 → 线性光的 256 项**精确**表（不走 sqrt 近似：8bit 输入只有 256 个值）。"""
    x = np.arange(256, dtype=np.float32) / 255.0
    lin = np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4)
    return lin.astype(np.float32)


_DEC8 = _build_dec8()


def _idx(x: np.ndarray) -> np.ndarray:
    u = np.sqrt(np.clip(x, 0.0, 1.0), dtype=np.float32)
    return np.clip(u * (len(_DEC_TAB) - 1), 0, len(_DEC_TAB) - 1).astype(np.uint16)


def srgb_decode(x: np.ndarray) -> np.ndarray:
    return _DEC_TAB[_idx(x)]


def srgb_encode(x: np.ndarray) -> np.ndarray:
    return _ENC_TAB[_idx(x)]


def decode_u8(rgb: np.ndarray) -> np.ndarray:
    """uint8 RGB → 线性光 float32（精确查表）。"""
    return _DEC8[rgb]


# --------------------------------------------------------------------------- 小工具
def luma_of(rgb: np.ndarray) -> np.ndarray:
    return rgb @ LUMA


def smoothstep(x: np.ndarray, a: float, b: float) -> np.ndarray:
    if a == b:
        return np.zeros_like(x) if b < a else np.ones_like(x)
    t = np.clip((x - a) / (b - a), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _box(a: np.ndarray, r: int, axis: int) -> np.ndarray:
    """沿一个轴的均值模糊（滑窗 + 前缀和，O(n)）。小图上做三次≈高斯。"""
    if r <= 0:
        return a
    width = 2 * r + 1
    pad = [(0, 0)] * a.ndim
    pad[axis] = (r, r)
    p = np.pad(a, pad, mode="edge")
    cs = np.cumsum(p, axis=axis, dtype=np.float32)
    cs_shape = list(cs.shape)
    cs_shape[axis] = 1
    cs0 = np.concatenate([np.zeros(cs_shape, np.float32), cs], axis=axis)
    n = a.shape[axis]
    if axis == 0:
        out = (cs0[width:width + n] - cs0[0:n]) / float(width)
    else:
        out = (cs0[:, width:width + n] - cs0[:, 0:n]) / float(width)
    return out


def blur(a: np.ndarray, sigma: float) -> np.ndarray:
    r = max(1, int(round(sigma * 0.9)))
    for _ in range(3):
        a = _box(a, r, 0)
        a = _box(a, r, 1)
    return a


def _down2(a: np.ndarray) -> np.ndarray:
    """2× 块平均。用 4 个切片相加而不是 reshape+mean：numpy 的 reduce 在 8MP 上
    要 0.44s，切片加法只要 0.12s（省下的是 reduce 的临时缓冲与第二次遍历）。"""
    h, w = a.shape[:2]
    h2, w2 = h // 2, w // 2
    if h2 < 1 or w2 < 1:
        return a
    a = a[: h2 * 2, : w2 * 2]
    out = a[0::2, 0::2] + a[1::2, 0::2]
    out += a[0::2, 1::2]
    out += a[1::2, 1::2]
    out *= 0.25
    return out


def _up2_smooth(a: np.ndarray, out_h: int, out_w: int) -> np.ndarray:
    """2× 最近邻放大 + 3 抽头平滑（色度是低频量，放大后再补一次平滑就够）。"""
    a = np.repeat(np.repeat(a, 2, axis=0), 2, axis=1)
    pad_h, pad_w = out_h - a.shape[0], out_w - a.shape[1]
    if pad_h > 0 or pad_w > 0:
        pad = ((0, max(0, pad_h)), (0, max(0, pad_w))) + ((0, 0),) * (a.ndim - 2)
        a = np.pad(a, pad, mode="edge")
    a = a[:out_h, :out_w]
    p0 = np.pad(a, ((1, 1), (0, 0)) + ((0, 0),) * (a.ndim - 2), mode="edge")
    a = 0.25 * p0[:-2] + 0.5 * p0[1:-1] + 0.25 * p0[2:]
    p1 = np.pad(a, ((0, 0), (1, 1)) + ((0, 0),) * (a.ndim - 2), mode="edge")
    return 0.25 * p1[:, :-2] + 0.5 * p1[:, 1:-1] + 0.25 * p1[:, 2:]


def _down4(a: np.ndarray) -> np.ndarray:
    """4× 块平均降采样（光晕只需要低频）。"""
    return _down2(_down2(a))


def _up4_smooth(a: np.ndarray, out_h: int, out_w: int) -> np.ndarray:
    """4× 最近邻放大 + 3 抽头平滑（比双线性索引快，且光晕/颗粒都不需要严格插值）。"""
    a = np.repeat(np.repeat(a, 4, axis=0), 4, axis=1)
    pad_h, pad_w = out_h - a.shape[0], out_w - a.shape[1]
    if pad_h > 0 or pad_w > 0:
        pad = ((0, max(0, pad_h)), (0, max(0, pad_w))) + ((0, 0),) * (a.ndim - 2)
        a = np.pad(a, pad, mode="edge")
    a = a[:out_h, :out_w]
    p0 = np.pad(a, ((1, 1), (0, 0)) + ((0, 0),) * (a.ndim - 2), mode="edge")
    a = 0.25 * p0[:-2] + 0.5 * p0[1:-1] + 0.25 * p0[2:]
    p1 = np.pad(a, ((0, 0), (1, 1)) + ((0, 0),) * (a.ndim - 2), mode="edge")
    return 0.25 * p1[:, :-2] + 0.5 * p1[:, 1:-1] + 0.25 * p1[:, 2:]


# --------------------------------------------------------------------------- 场景统计
def scene_features(lin: np.ndarray, disp: np.ndarray) -> dict:
    """统计 8 个场景信号并折算成 5 个连续权重（不做 if/else 硬切）。"""
    h, w = disp.shape[:2]
    y_disp = luma_of(disp)
    y_lin = luma_of(lin)

    p1, p5, p25, p50, p75, p95, p99 = np.percentile(y_lin, [1, 5, 25, 50, 75, 95, 99])
    d1, d5, d25, d50, d75, d95, d99 = np.percentile(y_disp, [1, 5, 25, 50, 75, 95, 99])

    contrast_stops = float(math.log2((p95 + 1e-5) / (p5 + 1e-5)))

    mx = disp.max(axis=2)
    mn = disp.min(axis=2)
    sat_mean = float(np.mean((mx - mn) / np.maximum(mx, 1e-4)))

    top = disp[: max(2, h // 3)]
    top_warmth = float(np.mean(top[..., 0] - top[..., 2]))
    top_green = float(np.mean(top[..., 1] - top[..., 2]))

    top_half = disp[: max(2, h // 2)]
    sky_mask = (top_half[..., 2] > top_half[..., 0] * 1.10) & (
        top_half[..., 2] > top_half[..., 1] * 1.05
    )
    sky_frac = float(sky_mask.mean())

    high_frac = float((y_disp > 0.92).mean())
    low_frac = float((y_disp < 0.07).mean())

    # 肤色占比：YCbCr 近似（与 cv2 的 YCrCb 同口径，但纯 numpy）
    y8 = y_disp
    cb = 0.5 + 0.564 * (disp[..., 2] - y8)
    cr = 0.5 + 0.713 * (disp[..., 0] - y8)
    skin = (y8 > 0.30) & (y8 < 0.85) & (cr > 0.56) & (cr < 0.70) & (cb > 0.40) & (cb < 0.53)
    skin_frac = float(skin.mean())

    hi_mask = y_disp > np.percentile(y_disp, 92)
    hi_rgb = disp[hi_mask]
    hi_warmth = float(np.mean(hi_rgb[:, 0] - hi_rgb[:, 2])) if hi_rgb.size else 0.0

    w_sunset = float(smoothstep(np.float32(hi_warmth), 0.08, 0.22))
    w_night = float(1.0 - smoothstep(np.float32(d75), 0.12, 0.30))
    w_backlit = float(smoothstep(np.float32(contrast_stops), 6.2, 9.2))
    w_bluesky = float(smoothstep(np.float32(sky_frac), 0.30, 0.65))
    w_lowcon = float(1.0 - smoothstep(np.float32(contrast_stops), 1.6, 3.4))
    w_skin = float(smoothstep(np.float32(skin_frac), 0.02, 0.15))

    dominant = max(
        [("日落/黄金时刻", w_sunset), ("强蓝天/高饱和", w_bluesky), ("逆光/大光比", w_backlit),
         ("低对比/阴天", w_lowcon), ("夜景/暗调", w_night)],
        key=lambda t: t[1],
    )
    label = dominant[0] if dominant[1] > 0.35 else "常规日光"

    return {
        "p1": float(p1), "p5": float(p5), "p25": float(p25), "p50": float(p50),
        "p75": float(p75), "p95": float(p95), "p99": float(p99),
        "d5": float(d5), "d50": float(d50), "d75": float(d75), "d95": float(d95),
        "contrast_stops": contrast_stops, "sat_mean": sat_mean,
        "top_warmth": top_warmth, "top_green": top_green, "hi_warmth": hi_warmth,
        "sky_frac": sky_frac, "high_frac": high_frac, "low_frac": low_frac,
        "skin_frac": skin_frac,
        "w_sunset": w_sunset, "w_night": w_night, "w_backlit": w_backlit,
        "w_bluesky": w_bluesky, "w_lowcon": w_lowcon, "w_skin": w_skin,
        "label": label,
    }


def estimate_wb(lin: np.ndarray, disp: np.ndarray) -> Tuple[np.ndarray, dict]:
    """灰世界 + 低梯度约束：只用「平坦、中亮、近中性」的像素估白点。

    用全图灰世界会把夕阳/蓝天本身当色偏校掉；这里先筛掉高饱和与高梯度，
    再把强度按场景（日落/蓝天）减权（见 wb_strength_for）。
    """
    y = luma_of(disp)
    gray = 0.299 * disp[..., 0] + 0.587 * disp[..., 1] + 0.114 * disp[..., 2]
    gx = np.zeros_like(gray)
    gy = np.zeros_like(gray)
    gx[:, 1:-1] = (gray[:, 2:] - gray[:, :-2]) * 0.5
    gy[1:-1, :] = (gray[2:, :] - gray[:-2, :]) * 0.5
    grad = np.sqrt(gx * gx + gy * gy)

    mx = disp.max(axis=2)
    mn = disp.min(axis=2)
    sat = (mx - mn) / np.maximum(mx, 1e-4)

    grad_thr = np.percentile(grad, 55)
    lo, hi = np.percentile(y, 25), np.percentile(y, 96)
    mask = (grad < grad_thr) & (y > lo) & (y < hi) & (sat < 0.30)
    if int(mask.sum()) < 2000:
        mask = (y > lo) & (y < hi) & (sat < 0.45)
    if int(mask.sum()) < 1000:
        return np.ones(3, dtype=np.float32), {"gains": [1.0, 1.0, 1.0], "cast_stops": 0.0}

    mean_rgb = lin[mask].reshape(-1, 3).mean(axis=0) + 1e-6
    luma_mean = float(mean_rgb @ LUMA)
    gains = np.clip(luma_mean / mean_rgb, 0.90, 1.12).astype(np.float32)
    gains = gains / float(gains @ LUMA)
    dev = float(np.max(np.abs(np.log2(gains))))
    return gains, {"gains": [float(g) for g in gains], "cast_stops": dev}


def wb_strength_for(f: dict, cast_stops: float) -> float:
    s = 0.18 + 0.55 * float(smoothstep(np.float32(cast_stops), 0.12, 0.50))
    s *= 1.0 - 0.55 * f["w_sunset"]
    s *= 1.0 - 0.35 * f["w_bluesky"]
    s += 0.05 * f["w_lowcon"] + 0.05 * f["w_skin"]
    return float(np.clip(s, 0.0, 0.75))


def exposure_for(lin: np.ndarray, f: dict, ev_bias: float = 0.0,
                 norm: float = 0.80) -> Tuple[float, dict]:
    """自动曝光归一。

    `norm` 是「归一力度」指数：1.0 = 把中灰完全拉到目标值（最像相机测光），
    0 = 完全不动原图曝光。默认 0.80 是 lab 实测出来的老口径；新版 4 套风格
    用 0.5 左右 —— 滤镜的职责是给「颜色与反差的风味」，不是替用户重新曝光，
    归一太狠会把明亮的日光片整体压暗 7%（实测），那不叫自然。
    """
    y_lin = luma_of(lin)
    p50 = float(np.percentile(y_lin, 50))
    p995 = float(np.percentile(y_lin, 99.5))
    target_mid = TARGET_MID - 0.014 * f["w_sunset"] - 0.010 * f["w_backlit"]
    s_mid = (target_mid / max(p50, 1e-5)) ** float(norm)
    s_mid *= 2.0 ** ev_bias
    s_hi = 0.86 / max(p995, 1e-5)
    scale = min(s_mid, s_hi)
    if f["w_night"] > 0.4:
        scale = min(scale, 1.8)
    scale = float(np.clip(scale, 0.30, 4.0))
    return scale, {
        "scale": scale, "stops": float(math.log2(scale)),
        "s_mid": float(s_mid), "s_hi": float(s_hi),
        "limited_by": "高光" if s_hi < s_mid else "中灰",
    }


# --------------------------------------------------------------------------- 曲线
def _soft_shoulder(y: np.ndarray, knee: float, k: float) -> np.ndarray:
    t = np.maximum(y - knee, 0.0) / (1.0 - knee)
    g = 1.0 - np.power(1.0 + k * t, -1.0 / k)
    return np.where(y <= knee, y, knee + (1.0 - knee) * g)


def _contrast_s(y: np.ndarray, p: float) -> np.ndarray:
    if abs(p - 1.0) < 1e-4:
        return y
    yp = np.power(np.clip(y, 1e-6, 1.0), p)
    yn = np.power(np.clip(1.0 - y, 1e-6, 1.0), p)
    return yp / (yp + yn)


def _film_curve_point(E: np.ndarray, p: dict) -> np.ndarray:
    pivot = float(p["pivot"])
    cg = np.array(p.get("ch_gamma", (1.0, 1.0, 1.0)), dtype=np.float32)
    cp = np.array(p.get("ch_pivot", (0.0, 0.0, 0.0)), dtype=np.float32)
    base = 0.5 * np.power(E / (pivot * (2.0 ** cp)), 1.0 / (float(p["gamma"]) * cg))
    base = _contrast_s(base, float(p.get("s_curve", 1.0)))
    y = _soft_shoulder(base, float(p["knee"]), float(p["shoulder"]))
    y = float(p["fog"]) + (1.0 - float(p["fog"])) * np.clip(y, 0.0, 1.0)
    return y


def curve_tables(p: dict) -> np.ndarray:
    """建 3×16384 的曲线表（sqrt(E) 域）；返回 shape (3, n)。"""
    u = np.linspace(0.0, _CURVE_UMAX, _CURVE_N, dtype=np.float32)
    E = (u * u).astype(np.float32)
    tabs = np.empty((3, _CURVE_N), dtype=np.float32)
    work = np.zeros((_CURVE_N, 3), dtype=np.float32)
    for c in range(3):
        work[:] = 0.0
        work[:, c] = E
        tabs[c] = _film_curve_point(work, p)[:, c]
    return tabs


def curve_apply(lin: np.ndarray, exp_scale: float, tabs: np.ndarray) -> np.ndarray:
    E = np.maximum(lin * exp_scale, 1e-7)
    u = np.sqrt(E, dtype=np.float32)
    idx = np.clip(u / _CURVE_UMAX * (_CURVE_N - 1), 0, _CURVE_N - 1).astype(np.uint16)
    out = np.empty_like(lin)
    for c in range(3):
        out[..., c] = np.take(tabs[c], idx[..., c])
    return out


# --------------------------------------------------------------------------- 光学 / 色彩
def add_halation(lin: np.ndarray, strength: float) -> np.ndarray:
    """高光扩散：阈值以上的亮部做暖色光晕。

    只对**亮度**做一次降采样→模糊→放大，再乘固定色偏（红橙）。光晕本身没有色相细节，
    逐通道放大会多付 3 倍内存搬运，没有视觉收益。
    """
    if strength <= 1e-4:
        return lin
    y = luma_of(lin)
    thr = np.percentile(y, 99.0)
    m = np.clip((y - thr) / max(1.0 - thr, 1e-3), 0.0, 1.0)
    src = (y * m).astype(np.float32)
    h, w = lin.shape[:2]
    small = _down4(src)
    sigma = max(1.0, 0.010 * min(small.shape[:2]))
    glow = blur(small, sigma)
    glow = _up4_smooth(glow, h, w)
    tint = np.array([1.0, 0.42, 0.20], dtype=np.float32)
    return lin + glow[..., None] * tint * (strength * 1.4)


def add_grain(y: np.ndarray, amount: float, seed: int) -> np.ndarray:
    """亮度相关颗粒：中间调最强、纯黑纯白最弱；半分辨率生成再放大，颗粒成团且省时。"""
    if amount <= 1e-4:
        return y
    h, w = y.shape[:2]
    hh, ww = max(1, h // 2), max(1, w // 2)
    rng = np.random.default_rng(seed)
    n = rng.normal(0.0, 1.0, (hh, ww)).astype(np.float32)
    n /= max(float(n.std()), 1e-6)
    n = _up4_smooth(n[..., None], h, w)[..., 0]
    l = luma_of(y)
    weight = 4.0 * l * (1.0 - l)
    return y + (n * weight)[..., None] * (amount * 0.055)

def _rgb01_to_lab(rgb: np.ndarray) -> np.ndarray:
    """显示域 float[0,1] → CIELAB（numpy 实现，口径与 colortransfer 一致）。"""
    lin = srgb_decode(rgb)
    xyz = (lin.astype(np.float32) @ _M.T) / _WHITE
    f = np.where(xyz > _D ** 3, np.cbrt(xyz), xyz / (3 * _D * _D) + 4.0 / 29.0)
    L = 116.0 * f[..., 1] - 16.0
    a = 500.0 * (f[..., 0] - f[..., 1])
    b = 200.0 * (f[..., 1] - f[..., 2])
    return np.stack([L, a, b], axis=-1).astype(np.float32)


def _lin_to_lab(lin: np.ndarray) -> np.ndarray:
    """线性光 → CIELAB（白平衡后的原图正好在这一层，省掉一次 encode+decode）。"""
    xyz = (lin.astype(np.float32) @ _M.T) / _WHITE
    f = np.where(xyz > _D ** 3, np.cbrt(xyz), xyz / (3 * _D * _D) + 4.0 / 29.0)
    L = 116.0 * f[..., 1] - 16.0
    a = 500.0 * (f[..., 0] - f[..., 1])
    b = 200.0 * (f[..., 1] - f[..., 2])
    return np.stack([L, a, b], axis=-1).astype(np.float32)


def _lab_to_rgb01(lab: np.ndarray) -> np.ndarray:
    L, a, b = lab[..., 0], lab[..., 1], lab[..., 2]
    fy = (L + 16.0) / 116.0
    fx = fy + a / 500.0
    fz = fy - b / 200.0
    # `fx ** 3` 换成连乘：numpy 的 power 要走通用幂函数（log+exp），在半分辨率 float32
    # 上比 `x*x*x` 慢一倍以上，而结果只差最后一位。三个通道同理。
    lin_f = lambda f: np.where(f > _D, f * f * f, 3 * _D * _D * (f - 4.0 / 29.0))
    xyz = np.stack([lin_f(fx), lin_f(fy), lin_f(fz)], axis=-1) * _WHITE
    lin = xyz @ _MINV.T
    return srgb_encode(np.clip(lin, 0.0, 1.0))


def _hue_table(h_deg: np.ndarray, ctrl) -> np.ndarray:
    xs = np.array([c[0] for c in ctrl], dtype=np.float32)
    ys = np.array([c[1] for c in ctrl], dtype=np.float32)
    return np.interp(h_deg, xs, ys, period=360.0).astype(np.float32)


_HUE_LUT_N = 3600  # 0.1° 一格：插值表按色相角展开成定长表，之后只做 np.take


def _hue_lut(ctrl) -> np.ndarray:
    xs = np.array([c[0] for c in ctrl], dtype=np.float32)
    ys = np.array([c[1] for c in ctrl], dtype=np.float32)
    grid = np.linspace(0.0, 360.0, _HUE_LUT_N, endpoint=False, dtype=np.float32)
    return np.interp(grid, xs, ys, period=360.0).astype(np.float32)


def _lookup_hue(lut: np.ndarray, h_s: np.ndarray) -> np.ndarray:
    hd = np.degrees(h_s) % 360.0
    idx = np.clip(hd * (_HUE_LUT_N / 360.0), 0, _HUE_LUT_N - 1).astype(np.uint16)
    return np.take(lut, idx)


def _chroma_core(y: np.ndarray, lin_src: np.ndarray, p: dict, inner_mask) -> np.ndarray:
    """`apply_chroma` 的**逐像素内核**：不降采样，输入输出同尺寸。

    抽出来的原因：烘 3D LUT 时要在 33³ 的立方体上跑同一条色彩链，而立方体上做
    `_down2` / `_up2_smooth` 没有意义（会把网格点当邻居混起来）。所以把数学部分
    与「半分辨率」这个工程取舍解耦，`apply_chroma` 保留原样调用它。
    """
    lab_o = _rgb01_to_lab(y)
    lab_s = _lin_to_lab(lin_src)

    a_o, b_o = lab_o[..., 1], lab_o[..., 2]
    a_s, b_s = lab_s[..., 1], lab_s[..., 2]
    c_o = np.sqrt(a_o ** 2 + b_o ** 2)
    c_s = np.sqrt(a_s ** 2 + b_s ** 2)
    h_o = np.arctan2(b_o, a_o)
    h_s = np.arctan2(b_s, a_s)

    L = lab_o[..., 0] / 100.0
    s = float(p["sat"]) * (1.0 - float(p["sat_hi"]) * smoothstep(L, 0.72, 1.0))
    s = s * (1.0 + 0.10 * (1.0 - smoothstep(L, 0.15, 0.55)))
    vib = float(p.get("vibrance", 0.0))
    s = s * (1.0 + vib * (1.0 - smoothstep(c_s, 8.0, 55.0)))

    chroma_tab = p.get("chroma")
    if chroma_tab:
        s = s * _lookup_hue(_hue_lut(chroma_tab), h_s)

    sp = float(p.get("skin_protect", 0.0))
    if inner_mask is not None and sp > 0:
        # 肤色保护 = 把「风格彩度系数」拉回 **1.0（原图彩度）**，而不是拉向 0。
        # 旧实现写成 `s * (1 - sp*mask)`：那是在脸上**减饱和**（实测 2383 肤色
        # 彩度比 0.818），与「保护」正好相反。sp=0.55 时旧式等价于拉向 0.45。
        k = np.clip(sp * inner_mask, 0.0, 1.0)
        s = s + (1.0 - s) * k

    shift = np.zeros_like(h_o)
    hue_ctrl = p.get("hue_shift")
    if hue_ctrl:
        shift = np.deg2rad(_lookup_hue(_hue_lut(hue_ctrl), h_s)) \
            * float(p.get("hue_strength", 0.0))
        if inner_mask is not None and sp > 0:
            # 色相偏移的压制随 skin_protect 走（0.55 → 0.80，与旧写死的 0.8 等价）
            damp = float(np.clip(sp * 1.45, 0.0, 0.95))
            shift = shift * (1.0 - damp * inner_mask)

    target = c_s * s
    wgt = smoothstep(c_s, 3.0, 12.0)
    c_new = c_o + (target - c_o) * wgt

    h_t = h_s + shift
    dh = np.arctan2(np.sin(h_t - h_o), np.cos(h_t - h_o))
    h_new = h_o + dh * wgt

    lab_new = lab_o.copy()
    lab_new[..., 1] = c_new * np.cos(h_new)
    lab_new[..., 2] = c_new * np.sin(h_new)
    return _lab_to_rgb01(lab_new)


def apply_chroma(y: np.ndarray, lin_src: np.ndarray, p: dict, skin_mask) -> np.ndarray:
    """用「原图彩度 × 风格系数」重建彩度，再按 Lab 色相分区做风格偏移。

    与 lab 版同口径，但为速度做了两处工程取舍：
      1. **半分辨率**：CIELAB 的 a/b 是低频量，在 1/2 图上算「彩度/色相改动量」，
         再把 RGB 增量放大回全图。明度完全走全图，细节不受影响；
      2. 源色相直接从**线性光**算 Lab，省一次 encode→decode；指纹式的
         「分区彩度比」折进这里的 s（按源色相查表），省掉渲染后再做一次 Lab 往返。

    数学部分在 `_chroma_core`，本函数只负责降采样 / 放大。
    """
    h, w = y.shape[:2]
    y_s = _down2(np.clip(y, 0.0, 1.0))
    ls_s = _down2(np.clip(lin_src, 0.0, 1.0))
    inner_mask = _down2(skin_mask) if skin_mask is not None else None
    rgb_new = _chroma_core(y_s, ls_s, p, inner_mask)
    return y + _up2_smooth(rgb_new - y_s, h, w)


def compress_gamut(y: np.ndarray, rounds: int = 10, pull: float = 0.82) -> np.ndarray:
    """越界像素朝亮度轴收彩度。

    优化：绝大多数图只有零点几个百分点的像素越界（蓝天最亮处），
    只在**越界像素列表**上迭代，避免每轮对 8MP 全图做 3 次比较 + where；
    越界比例大（>12.5%）时才走全图路径，两条路径结果一致。
    """
    flat = y.reshape(-1, 3)
    bad = ((flat[:, 0] < 0.0) | (flat[:, 0] > 1.0) | (flat[:, 1] < 0.0)
           | (flat[:, 1] > 1.0) | (flat[:, 2] < 0.0) | (flat[:, 2] > 1.0))
    n_bad = int(bad.sum())
    if n_bad == 0:
        return np.clip(y, 0.0, 1.0)
    if n_bad * 8 < flat.shape[0]:
        idx = np.nonzero(bad)[0]
        sub = flat[idx]
        l = sub @ LUMA
        for _ in range(rounds):
            b2 = (sub < 0.0) | (sub > 1.0)
            if not b2.any():
                break
            sub = np.where(b2, l[:, None] + (sub - l[:, None]) * pull, sub)
        flat[idx] = sub
        return np.clip(flat.reshape(y.shape), 0.0, 1.0)

    l = luma_of(y)[..., None]
    for _ in range(rounds):
        bad2 = (y < 0.0) | (y > 1.0)
        if not bad2.any():
            break
        y = np.where(bad2, l + (y - l) * pull, y)
    return np.clip(y, 0.0, 1.0)


def soft_limit(y: np.ndarray, start: float = 0.96, ceil: float = 0.984) -> np.ndarray:
    m = np.maximum(np.maximum(y[..., 0], y[..., 1]), y[..., 2])[..., None]
    over = m > start
    if not over.any():
        return y
    t = np.maximum(m - start, 0.0) / (ceil - start)
    m_new = start + (ceil - start) * (1.0 - np.exp(-t))
    scale = np.where(over, m_new / np.maximum(m, 1e-6), 1.0)
    return y * scale


# --------------------------------------------------------------------------- 参数
def adapt_params(recipe: dict, f: dict) -> dict:
    """按场景特征连续调参：同一套公式覆盖所有场景。"""
    p = dict(recipe)
    cs = f["contrast_stops"]

    p["gamma"] = float(np.clip(
        recipe["gamma"] + 0.40 * max(0.0, cs - 6.0) + LOWCON_GAMMA * max(0.0, 5.0 - cs),
        2.05, 3.45,
    ))
    p["sat"] = float(np.clip(
        recipe["sat"] * (1.0 - 0.10 * smoothstep(np.float32(f["sat_mean"]), 0.26, 0.52))
        * (1.0 + 0.12 * (1.0 - smoothstep(np.float32(f["sat_mean"]), 0.10, 0.32))),
        0.35, 1.15,
    ))
    p["knee"] = float(np.clip(recipe["knee"] + 0.04 * f["w_sunset"] + 0.02 * f["w_bluesky"], 0.80, 0.90))
    p["shoulder"] = float(np.clip(
        recipe["shoulder"] + 0.5 * f["w_backlit"] + 0.25 * f["w_sunset"], 1.2, 2.8))
    p["s_curve"] = float(np.clip(
        recipe.get("s_base", 1.20) + 0.14 * f["w_lowcon"] - 0.06 * f["w_backlit"]
        - 0.03 * f["w_sunset"], 1.05, 1.45))
    p["fog"] = float(np.clip(recipe["fog"] + 0.015 * f["w_night"], 0.0, 0.05))
    p["halation"] = float(np.clip(
        recipe["halation"] * (1.0 + 0.9 * f["w_sunset"] + 0.6 * f["w_night"]), 0.0, 0.35))
    p["grain"] = float(np.clip(
        recipe["grain"] * (1.0 + 0.5 * f["w_night"]) * (1.0 - 0.35 * f["w_bluesky"]), 0.0, 0.12))
    p["sat_hi"] = float(np.clip(recipe["sat_hi"] + 0.20 * f["w_sunset"], 0.2, 0.85))
    # 肤色保护：配方自带 skin_protect 时按配方走（只随场景做 ±10% 的微调）。
    # 旧实现写死 `0.55 * w_skin`，而 w_skin 是**整幅画面的肤色占比**（smoothstep 2%~15%）
    # —— 小脸（占画面 5%）几乎拿不到保护，人像滤镜最该保护的那类照片反而裸奔。
    # 保护强度现在由逐像素蒙版承担，画面占比只做微调。
    #
    # 微调幅度从 ±25% 收到 ±10%：±25% 时真实照片（脸占 4.3%）只能拿到声明值的 76%，
    # 复古胶片 nc_neg 实测脸彩度比 0.876 —— 合成人像（脸占大半）测不出这个问题，
    # 单测全绿但真实小脸仍然被减饱和。收到 ±10% 后小脸至少拿到 90%。
    if "skin_protect" in recipe:
        p["skin_protect"] = float(np.clip(
            float(recipe["skin_protect"]) * (0.90 + 0.10 * f["w_skin"]), 0.0, 0.85))
    else:
        p["skin_protect"] = float(np.clip(0.55 * f["w_skin"], 0.0, 0.55))
    p["pivot"] = float(recipe["pivot"])

    # 色彩风格的场景收敛：照片本身越接近无色（黑白 / 极低饱和），越不该硬塞颜色。
    # `color_look` 声明这套风格「有多依赖照片里已有的颜色」：0 = 不收敛（老配方默认）。
    color_look = float(recipe.get("color_look", 0.0))
    if color_look > 0:
        k = 1.0 - color_look * float(1.0 - smoothstep(np.float32(f["sat_mean"]), 0.04, 0.16))
        if k < 0.999:
            p["hue_strength"] = float(p.get("hue_strength", 0.0)) * k
            if recipe.get("chroma"):
                p["chroma"] = [(h, 1.0 + (v - 1.0) * k) for h, v in recipe["chroma"]]
            p["shadow_tint"] = tuple(v * k for v in p["shadow_tint"])
            p["high_tint"] = tuple(v * k for v in p["high_tint"])
    return p


def _skin_mask_from(y: np.ndarray, blur: float = 2.0) -> np.ndarray:
    """显示域判定肤色 → 羽化。只在 w_skin>0 时才走到这里。

    `blur` 是**当前分辨率下**的高斯半径：在 1/4 图上算蒙版时要传 0.5，
    才能得到与全分辨率 2.0 相同的羽化宽度（4× 降采样后 2.0px ≈ 0.5px）。
    """
    from PIL import Image, ImageFilter

    y8 = luma_of(y)
    cb = 0.5 + 0.564 * (y[..., 2] - y8)
    cr = 0.5 + 0.713 * (y[..., 0] - y8)
    m = ((y8 > 0.30) & (y8 < 0.85) & (cr > 0.56) & (cr < 0.70) & (cb > 0.40) & (cb < 0.53))
    m8 = (m.astype(np.float32) * 255.0)
    img = Image.fromarray(m8.astype(np.uint8), mode="L").filter(ImageFilter.GaussianBlur(blur))
    return np.asarray(img, dtype=np.float32) / 255.0


# --------------------------------------------------------------------------- 3D LUT 烘焙
#
# 胶片链里「曲线 → 彩度/色相 → 串色 → 分色调 → 色域压缩 → 柔光收口」这六步的输出
# **只取决于该像素自己的线性 RGB**，与邻居无关。这类函数可以在一张小网格上预先算一遍，
# 运行时每个像素只做一次三线性查表 —— 不是近似换速度，是把 30~40 趟全分辨率遍历
# 压成 1~2 趟。8MP 实测这一段 3208ms → 约 600ms。
#
# 唯一不是「RGB 的函数」的输入是肤色蒙版（它带空间羽化）。做法是烘**两张表**：
# 蒙版 0（全额吃风格）与蒙版 1（全额保护），运行时按蒙版混合。
_FILM_LUT_N = 33
_FILM_DENSE_N = 97
_FILM_LUT_CACHE: "OrderedDict[tuple, np.ndarray]" = OrderedDict()
_FILM_LUT_CACHE_MAX = 16
# 查表按**像素数**分块：8MP 全图一次 gather 要开 96MB 临时数组，直接掉到内存带宽上；
# 每块控制在 ~10MB 以内才能让稠密表（10.9MB）留在 L3 里。
_FILM_CHUNK_PIXELS = 320_000


def _lut_key(p: dict, exp_scale: float) -> tuple:
    """把影响逐像素链的参数折成可哈希键。

    表只跟参数有关、跟照片无关，所以拖滑杆时只有第一次建表，之后都是秒回。
    """
    def q(v) -> float:
        return round(float(v), 5)

    return (
        q(p["gamma"]), q(p["knee"]), q(p["shoulder"]), q(p["fog"]), q(p["s_curve"]),
        q(p["sat"]), q(p["sat_hi"]), q(p.get("vibrance", 0.0)), q(p["crosstalk"]),
        tuple(q(v) for v in p["ch_gamma"]), tuple(q(v) for v in p["ch_pivot"]),
        tuple((q(h), q(v)) for h, v in (p.get("chroma") or ())),
        tuple((q(h), q(v)) for h, v in (p.get("hue_shift") or ())),
        q(p.get("hue_strength", 0.0)),
        tuple(q(v) for v in p["shadow_tint"]), tuple(q(v) for v in p["high_tint"]),
        q(p.get("skin_protect", 0.0)), q(p["pivot"]), q(exp_scale),
    )


def _pointwise_chain(lin: np.ndarray, p: dict, exp_scale: float, tabs: np.ndarray,
                     inner_mask) -> np.ndarray:
    """线性 RGB → 胶片输出（不含颗粒）。`inner_mask` 是标量或逐像素图，None = 不保护。

    与 `render()` 里对应的那一段逐字同口径，只是把「半分辨率 + 放大」换成点函数。
    """
    y = curve_apply(lin, exp_scale, tabs)
    y = _chroma_core(np.clip(y, 0.0, 1.0), np.clip(lin, 0.0, 1.0), p, inner_mask)

    sp = float(p.get("skin_protect", 0.0))
    skin_w = None
    if inner_mask is not None and sp > 0:
        # 1 = 全额吃风格，0 = 完全保护
        skin_w = 1.0 - np.clip(sp * inner_mask, 0.0, 1.0)

    c = float(p["crosstalk"])
    Mx = np.full((3, 3), c / 2.0, dtype=np.float32)
    np.fill_diagonal(Mx, 1.0 - c)
    y_ct = y @ Mx.T
    y = y_ct if skin_w is None else y + (y_ct - y) * skin_w

    l = luma_of(y)[..., None]
    sh = np.array(p["shadow_tint"], dtype=np.float32)
    hi = np.array(p["high_tint"], dtype=np.float32)
    l2 = l * l
    tint = sh * (1.0 - 2.0 * l + l2) + hi * l2
    y = y + (tint if skin_w is None else tint * skin_w)

    return soft_limit(compress_gamut(y))


def _bake_film_lut(p: dict, exp_scale: float, mask_level: float) -> np.ndarray:
    """在 33³ 网格上跑一遍逐像素链，返回 (N,N,N,3) float32，轴序 [r,g,b]。

    **网格按 u = sqrt(lin) 展开，不是按 lin**。这是必须的：线性光下均匀分格，
    第一格就已经是显示域的 0.19，暗部几乎没有分辨率 —— 实测按 lin 展开时
    暗部误差 p99 达 9 级、死黑从 0.008% 涨到 0.276%。u 域与 `curve_apply`
    自己的查表域一致，暗部和高光都能分到足够的格。
    """
    u = np.linspace(0.0, 1.0, _FILM_LUT_N, dtype=np.float32)
    r, g, b = np.meshgrid(u, u, u, indexing="ij")
    lin = np.stack([r * r, g * g, b * b], axis=-1)
    inner = np.float32(mask_level) if mask_level > 0 else None
    out = _pointwise_chain(lin, p, exp_scale, curve_tables(p), inner)
    return np.ascontiguousarray(out, dtype=np.float32)


def _densify(lut: np.ndarray, n: int, d: int) -> np.ndarray:
    """把 n³ 的 LUT 三线性重采样成 d³ 的扁平常量表（轴序 [r,g,b]，坐标顺序 [r,g,b]）。

    三线性插值是**可分离**的：沿每个轴各做一次线性插值，结果与 8 次 gather 的
    写法逐位等价，但只需 3 趟。实测 8-gather 写法 600ms，分离式约 20ms。
    """
    line = np.linspace(0.0, n - 1, d, dtype=np.float32)
    i0 = np.clip(np.floor(line), 0, n - 1).astype(np.int32)
    i1 = np.minimum(i0 + 1, n - 1)
    f = (line - i0).astype(np.float32)
    out = lut
    for ax in range(3):
        shape = [1, 1, 1, 1]  # 末维是 RGB，插值只沿前三个轴
        shape[ax] = d
        a = np.take(out, i0, axis=ax)
        out = a + (np.take(out, i1, axis=ax) - a) * f.reshape(shape)
    return np.ascontiguousarray(out.reshape(-1, 3), dtype=np.float32)


def film_lut(p: dict, exp_scale: float, mask_level: float) -> np.ndarray:
    """带 LRU 的取表入口，返回**稠密**扁平常量表 (d³,3)。

    直接返回稠密表而不是 33³ 源表：查表时 8 次 gather（朴素三线性）在 8MP 上
    实测 3432ms，比它替掉的 6 个逐像素阶段（3208ms）还慢；稠密表 + 单次 gather
    约 390ms，且 10.9MB 的表能整个留在 L3 里。
    """
    key = (_lut_key(p, exp_scale), float(mask_level))
    hit = _FILM_LUT_CACHE.get(key)
    if hit is not None:
        _FILM_LUT_CACHE.move_to_end(key)
        return hit
    flat = _densify(_bake_film_lut(p, exp_scale, mask_level), _FILM_LUT_N, _FILM_DENSE_N)
    _FILM_LUT_CACHE[key] = flat
    while len(_FILM_LUT_CACHE) > _FILM_LUT_CACHE_MAX:
        _FILM_LUT_CACHE.popitem(last=False)
    return flat


def _lookup(lin: np.ndarray, flat: np.ndarray) -> np.ndarray:
    """对 float 线性 RGB 查稠密表（最近邻），按**像素数**分块。

    `lutcube.apply_cube` 只吃 uint8 sRGB，这里输入是 float 线性光，用不上它的
    256 项索引表，只能现算索引 —— 所以分块把临时数组压进 L3。

    分块按像素数而不是按行数：肤色子集是 (N,1,3) 的窄数组，按 96 行分块会退化成
    每块 96 个像素、14526 次 numpy 调用（实测 770ms，比全图查表还慢一倍）。
    """
    d = _FILM_DENSE_N
    d2 = d * d
    shape = lin.shape
    px = lin.reshape(-1, 3)
    n = px.shape[0]
    out = np.empty((n, 3), dtype=np.float32)
    scale = np.float32(d - 1)
    for i in range(0, n, _FILM_CHUNK_PIXELS):
        j = min(i + _FILM_CHUNK_PIXELS, n)
        blk = px[i:j]
        idx = np.clip(np.sqrt(np.clip(blk, 0.0, 1.0)) * scale + 0.5, 0, d - 1).astype(np.int32)
        out[i:j] = np.take(flat, idx[:, 0] * d2 + idx[:, 1] * d + idx[:, 2], axis=0)
    return out.reshape(shape)


# --------------------------------------------------------------------------- 渲染
def analyze(rgb: np.ndarray) -> dict:
    """每张图只做一次的场景分析（多风格共用，不随风格重复）。

    统计一律在 1/2 抽样图上做：8MP 的 percentile / max-min 占 0.5s，抽样后 0.15s，
    对曝光与权重的实际影响 <0.01 EV（比 clip 门槛小两个数量级）。
    """
    rgb_s = rgb[::3, ::3]
    disp_s = rgb_s.astype(np.float32) / 255.0
    lin_s = decode_u8(rgb_s)
    feats = scene_features(lin_s, disp_s)
    gains, wb_info = estimate_wb(lin_s, disp_s)
    wb_strength = wb_strength_for(feats, wb_info["cast_stops"])
    return {
        "features": feats,
        "wb": {**wb_info, "strength": round(wb_strength, 3)},
        "wb_gains": gains,
        "wb_strength": wb_strength,
    }


def render(rgb: np.ndarray, recipe: dict, stats: dict, seed: int = 0,
           look: float = 1.0) -> Tuple[np.ndarray, dict]:
    """渲染一张（uint8 RGB 入、uint8 RGB 出）。

    look：风格强度（轻 0.6 / 标准 1.0 / 浓 1.4）。偏色与对比按乘性放大，
    1.0 时与原配方逐位一致；0.6 更接近写实，1.4 更外放。
    """
    f = stats["features"]
    gains = stats["wb_gains"]
    wb_strength = stats["wb_strength"]

    lin = decode_u8(rgb)
    p = adapt_params(recipe, f)

    lk = float(look)
    if abs(lk - 1.0) > 1e-3:
        # 注意是在**已按场景收敛过的 p** 上放大，不是 recipe 原始值 ——
        # 否则 look != 1.0 时会把 adapt_params 的 color_look 收敛整个抵消掉。
        p["shadow_tint"] = tuple(v * (1.0 + (lk - 1.0) * 2.2) for v in p["shadow_tint"])
        p["high_tint"] = tuple(v * (1.0 + (lk - 1.0) * 2.2) for v in p["high_tint"])
        p["hue_strength"] = float(p["hue_strength"] * (1.0 + (lk - 1.0) * 0.8))
        p["chroma"] = [(h, 1.0 + (v - 1.0) * (1.0 + (lk - 1.0) * 0.9)) for h, v in p["chroma"]]
        p["s_curve"] = float(np.clip(p["s_curve"] * (1.0 + (lk - 1.0) * 0.14), 1.0, 1.6))

    p.setdefault("skin_protect", 0.0)
    p.setdefault("s_curve", 1.0)

    g = 1.0 + (gains - 1.0) * wb_strength
    lin = np.clip(lin * g.astype(np.float32), 0.0, None)

    exp_scale, exp_info = exposure_for(
        lin, f, float(p.get("ev_bias", 0.0)), float(p.get("exp_norm", 0.80)))

    lin = add_halation(lin, float(p["halation"]))
    y = curve_apply(lin, exp_scale, curve_tables(p))

    skin_mask = None
    skin_w = None
    sp = float(p.get("skin_protect", 0.0))
    if sp > 0:
        skin_mask = _skin_mask_from(y)
        # 1 = 全额吃风格，0 = 完全保护。串色与分色调层也按它衰减 ——
        # 旧实现只在 apply_chroma 里保护肤色，青橙/暖高光这类**分色调**照样染脸。
        skin_w = (1.0 - np.clip(sp * skin_mask, 0.0, 1.0))[..., None]

    y = apply_chroma(y, lin, p, skin_mask)

    c = float(p["crosstalk"])
    Mx = np.full((3, 3), c / 2.0, dtype=np.float32)
    np.fill_diagonal(Mx, 1.0 - c)
    y_ct = y @ Mx.T
    y = y_ct if skin_w is None else y + (y_ct - y) * skin_w

    l = luma_of(y)[..., None]
    sh = np.array(p["shadow_tint"], dtype=np.float32)
    hi = np.array(p["high_tint"], dtype=np.float32)
    # `(1-l)**2` 与 `l**2` 都换成连乘：numpy 的 `**` 走通用幂函数，全分辨率 float32
    # 上比 `x*x` 慢得多（实测这段 482ms 里有相当一部分是它）。
    l2 = l * l
    tint = sh * (1.0 - 2.0 * l + l2) + hi * l2
    y = y + (tint if skin_w is None else tint * skin_w)

    y = compress_gamut(y)
    y = add_grain(y, float(p["grain"]), seed)
    y = soft_limit(y)
    out = np.clip(y * 255.0 + 0.5, 0, 255).astype(np.uint8)
    return out, {"exp": exp_info, "params": {k: (list(v) if isinstance(v, tuple) else v)
                                            for k, v in p.items() if k != "name"}}


def render_lut(rgb: np.ndarray, recipe: dict, stats: dict, seed: int = 0,
               look: float = 1.0) -> Tuple[np.ndarray, dict]:
    """`render()` 的查表版：逐像素链走 3D LUT，其余环节（统计 / 白平衡 / 曝光 / 光晕 /
    肤色蒙版 / 颗粒）逐字不变。

    与 `render()` 的两处口径差别，都来自「把逐像素链换成查表」本身：
      1. **彩度不再半分辨率**：查表是点函数，没有降采样这一步，色度边缘比旧路径更准；
      2. **肤色保护按蒙版线性混合两张表**：蒙版 0（全额吃风格）与蒙版 1（全额保护）。
         严格说输出对蒙版不是线性的（Lab→RGB 非线性），但两端的色差本来就小，
         实测混合误差远小于查表自身的插值误差。
    """
    f = stats["features"]
    gains = stats["wb_gains"]
    wb_strength = stats["wb_strength"]

    lin = decode_u8(rgb)
    p = adapt_params(recipe, f)

    lk = float(look)
    if abs(lk - 1.0) > 1e-3:
        p["shadow_tint"] = tuple(v * (1.0 + (lk - 1.0) * 2.2) for v in p["shadow_tint"])
        p["high_tint"] = tuple(v * (1.0 + (lk - 1.0) * 2.2) for v in p["high_tint"])
        p["hue_strength"] = float(p["hue_strength"] * (1.0 + (lk - 1.0) * 0.8))
        p["chroma"] = [(h, 1.0 + (v - 1.0) * (1.0 + (lk - 1.0) * 0.9)) for h, v in p["chroma"]]
        p["s_curve"] = float(np.clip(p["s_curve"] * (1.0 + (lk - 1.0) * 0.14), 1.0, 1.6))

    p.setdefault("skin_protect", 0.0)
    p.setdefault("s_curve", 1.0)

    g = 1.0 + (gains - 1.0) * wb_strength
    lin = np.clip(lin * g.astype(np.float32), 0.0, None)

    exp_scale, exp_info = exposure_for(
        lin, f, float(p.get("ev_bias", 0.0)), float(p.get("exp_norm", 0.80)))

    lin = add_halation(lin, float(p["halation"]))

    h, w = lin.shape[:2]
    sp = float(p.get("skin_protect", 0.0))
    y = _lookup(lin, film_lut(p, exp_scale, 0.0))

    if sp > 0:
        # 蒙版在 1/4 图上算：它本来就是 YCbCr 阈值 + 2px 高斯羽化的低频量，
        # 4× 降采样后羽化半径要同比缩到 0.5 才等价。全分辨率算这段是 400ms。
        lin_s = _down4(np.clip(lin, 0.0, 1.0))
        y_s = curve_apply(lin_s, exp_scale, curve_tables(p))
        m_s = _skin_mask_from(y_s, blur=0.5)
        mask = np.clip(_up4_smooth(m_s, h, w), 0.0, 1.0)
        hot = mask > 0.02
        if hot.any():
            # 只在有肤色的像素上查第二张表 —— 脸通常不到画面 10%，
            # 全图查两次等于白花一倍时间。
            y_hot = _lookup(lin[hot][:, None, :], film_lut(p, exp_scale, 1.0))[:, 0, :]
            y[hot] = y[hot] + (y_hot - y[hot]) * mask[hot][:, None]

    y = add_grain(y, float(p["grain"]), seed)
    out = np.clip(y * 255.0 + 0.5, 0, 255).astype(np.uint8)
    return out, {"exp": exp_info, "params": {k: (list(v) if isinstance(v, tuple) else v)
                                            for k, v in p.items() if k != "name"}}


def apply_grade(rgb: np.ndarray, preset: dict, strength: float = 1.0) -> np.ndarray:
    """L2 后调层：分色调（阴影/中调/高光）+ 降饱和 + 对比 + 抬黑。

    与风格渲染分开：L1 决定「像不像原厂」，L2 决定「偏色多明显」。
    strength=0 原样返回；1.0 是配方原值。
    """
    s = float(np.clip(strength, 0.0, 1.4))
    if s <= 1e-3:
        return rgb
    x = rgb.astype(np.float32) / 255.0
    l = luma_of(x)
    for zone, w in (("shadow", (1.0 - l) ** 2), ("mid", 4.0 * l * (1.0 - l)), ("high", l ** 2)):
        x = x + np.array(preset[zone], np.float32) * (w[..., None] * s)
    x = np.clip(x + float(preset["fog"]) * s, 0.0, None)

    sat = 1.0 + (float(preset["sat"]) - 1.0) * s
    if abs(sat - 1.0) > 1e-4:
        lab = _rgb01_to_lab(np.clip(x, 0.0, 1.0))
        lab[..., 1] *= sat
        lab[..., 2] *= sat
        x = _lab_to_rgb01(lab)

    k = 1.0 + (float(preset["contrast"]) - 1.0) * s
    x = np.clip(0.5 + (x - 0.5) * k, 0.0, None)
    x = compress_gamut(np.clip(x, 0.0, 1.2))
    x = soft_limit(x)
    return np.clip(x * 255.0 + 0.5, 0, 255).astype(np.uint8)
