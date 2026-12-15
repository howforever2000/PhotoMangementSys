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
    return exposure_for_luma(luma_of(lin), f, ev_bias, norm)


def exposure_for_luma(y_lin: np.ndarray, f: dict, ev_bias: float = 0.0,
                      norm: float = 0.80) -> Tuple[float, dict]:
    """自动曝光归一的「亮度数组」口径（GPU 路径用 1/4 图亮度统计，省一次全分辨率
    遍历；`exposure_for` 就是它的 `luma_of(lin)` 包装，口径完全一致）。"""
    p50 = float(np.percentile(y_lin, 50))
    p995 = float(np.percentile(y_lin, 99.5))
    target_mid = TARGET_MID - 0.014 * f["w_sunset"] - 0.010 * f["w_backlit"]
    s_mid = (target_mid / max(p50, 1e-5)) ** float(norm)
    s_mid *= 2.0 ** ev_bias
    s_hi = 0.95 / max(p995, 1e-5)   # 旧值 0.86：把顶部 0.5% 硬压到 0.86 线性以下，
    #                                 高光段被提前拉进肩部压死区（实测封顶 227/255）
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
def _soft_shoulder(y: np.ndarray, knee: float, slope: float) -> np.ndarray:
    """肩部：knee 以下原样，以上按**固定斜率** slope 接上去，到 1.0 夹住。

    为什么换成线性而不是原来的「渐进饱和」指数式：
      旧式 `knee+(1-knee)*(1-(1+k*t)^(-1/k))` 的渐近线
      `knee+(1-knee)*(1-(1+k)^(-1/k))` **恒小于 1** —— k=1.72 时封顶 0.891=227/255，
      输出空间上方 11% 永远空着（纯白到不了）；斜率还是「先 1 再快速衰减」，
      中高段只剩 0.35~0.45。两头一起掣肘时，实测原图最亮 5% 的层次从 25.4 级
      掉到 6.8 级（剩 27%），云、白裙、浪花糊成一片。

    线性形式把「斜率」变成可以直接声明的量：
      slope = 1.0 → 不压缩（能走到纯白，与基准曲线一致）
      slope < 1.0 → 压缩（胶片肩部味，但层次按斜率线性损失，可预测）
      slope > 1.0 → 拉开（会提前夹到 1.0，适合高光范围窄的图）
    代价是 1.0 处是硬拐点 —— 由下面 `_film_curve_point` 的「高光回归」负责抹平。
    """
    return np.where(y <= knee, y, np.minimum(knee + slope * (y - knee), 1.0))


def _srgb_encode(x: np.ndarray) -> np.ndarray:
    """线性光 → 显示值（sRGB 编码）。用于「高光回归」时算出未调色亮度。"""
    x = np.clip(x, 0.0, 1.0)
    return np.where(x <= 0.0031308, x * 12.92,
                    1.055 * np.power(x, 1.0 / 2.4) - 0.055).astype(np.float32)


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

    # 「高光回归」：在最亮那一小段把胶片曲线逐渐让位于**未调色亮度**，把被肩部
    # 压掉的层次还回来。为什么必须做：肩部无论怎么调（指数、Reinhard、线性）
    # 都只能把最亮 5% 恢复到 10~12 级，而原图是 25.4 级 —— 因为肩部的输入域
    # 本身不够宽，无米之炊。直接让最亮处回到未经调色的分离度，是唯一能真正保住
    # 层次的写法（也是各家胶片滤镜的通用做法）。
    #
    # 权重跑在 `base`（肩部**之前**的值）而不是 `y`：y 已经被压到 0.89 以内，
    # 拿它当自变量的话 smoothstep 永远跑不完，等于没开。base 单调于 E，不会产生条带。
    hr = float(p.get("hi_return", 1.0))
    if hr > 1e-3:
        lo = float(p["knee"])
        w = smoothstep(base, lo, float(p.get("hi_top", 0.97))) * hr
        if float(np.max(w)) > 1e-4:
            y = y * (1.0 - w) + _srgb_encode(E) * w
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
# --------------------------------------------------------------------------- 光晕
# 长度口径：都以「1/4 降采样图的最短边」为基准，因此**跨分辨率一致** ——
# 同一张图缩放后，光晕占画面的比例不变（旧实现按像素基准，缩略图和大图观感不同）。
_HAL_LAMBDA_S = 0.008   # 近场散射：乳剂内光散射的指数衰减长度
_HAL_LAMBDA_H = 0.045   # 远场光晕：片基背反射的弥散半径（≈2.8% 画幅宽）
_HAL_HALO_W = 0.30      # 远场能量权重（其余给近场）
_HAL_GAIN = 0.35        # strength=1.0 时的峰值增量（红通道，float 0~1 域）
_HAL_GLOW_HI = 99.5     # 软阈值的饱和点（亮度分位）
_HAL_GLOW_LO = 0.40     # 起效点 = 饱和亮度 × 本比例
_HAL_POINT_PCT = 99.0   # point 模式的硬阈值分位（旧口径）
# 退化情形：软阈值的百分位在“平坦画面”上是退化的（纯色图里 p99.5 就是画面亮度
# 本身）。这里不靠阈值去猜“有没有高光”，而是靠下面的 `glow - src` 结构性保证：
# 卷积核和恒为 1，纯色场卷积后等于自己，残差恒为 0。
_HAL_MIN_HIGHLIGHT = 0.10   # 起晕点的绝对下限（亮度低于此值不算「亮部」）
_HAL_MIN_PEAK = 1e-4        # 光晕增量的最小可接受峰值（挡住浮点噪声）


def _exp_psf(r2: np.ndarray, lam: float) -> np.ndarray:
    """二维指数核 h(r)=exp(-r/λ)/(2πλ²) 的**解析**傅里叶变换。

    H(f) = (1 + (2πλf)²)^(-3/2)，且 H(0)=1 —— 能量守恒，不需要额外归一化。

    为什么用解析式而不是「数值 FFT 一个核」：核半径可达几十像素，数值核必须开很大的
    支撑窗口才不截断；解析式对大核是零成本，也不引入截断误差。
    """
    return (1.0 + (2.0 * np.pi * lam) ** 2 * r2) ** -1.5


def _halation_source(y: np.ndarray, mode: str) -> np.ndarray:
    """从亮度图取出「会起晕」的那部分（后面要做低频卷积，所以是稠密场）。

    glow（默认）：软阈值。真实胶片上大面积亮部（白裙 / 云 / 窗户）同样会散射；
                  旧实现只取最亮 1% 的像素，等效于「只有点光源才起晕」，
                  8MP 实测光晕峰值只有 0.003~0.013（1~3 个色阶），基本看不见。
    point        ：旧口径，最亮 1% 硬切。想回到「点到为止」的光斑时用它。
    """
    if mode == "point":
        thr = float(np.percentile(y, _HAL_POINT_PCT))
        return np.clip((y - thr) / max(1.0 - thr, 1e-3), 0.0, 1.0) * y

    hi = float(np.percentile(y, _HAL_GLOW_HI))
    lo = max(hi * _HAL_GLOW_LO, _HAL_MIN_HIGHLIGHT)
    if hi <= lo:
        # 稀疏小高光（亮点占画面 <0.5%）时 p99.5 还停在背景亮度上，
        # 拿它当饱和点会一个亮点都点不着火 —— 退回用峰值。
        hi = max(float(y.max()), lo + 1e-3)
    t = np.clip((y - lo) / (hi - lo), 0.0, 1.0)
    # smoothstep：亮部整体缓入，避免硬阈值在过渡带上留一圈硬边
    return (t * t * (3.0 - 2.0 * t)) * y


def _fft_glow(src: np.ndarray, lam_s: float, lam_h: float) -> np.ndarray:
    """频域双指数光晕：一次复数乘法同时施加近场散射与远场背反射。

    空间域要卷积两次，而且指数核没有精确的可分离 FIR 表达（旧实现只能用三次 box
    近似高斯）；频域是两次查解析式 + 一次相加，且成本与核半径无关。
    """
    h, w = src.shape
    # 反射填充：图像不是周期的，不填充会让对边的光「绕回来」。3λ_h 覆盖核的支撑。
    pad = int(min(3.0 * lam_h, 0.5 * min(h, w)))
    p = np.pad(src, pad, mode="reflect") if pad > 0 else src
    ph, pw = p.shape
    fy = np.fft.fftfreq(ph)[:, None]
    fx = np.fft.rfftfreq(pw)[None, :]
    r2 = fy * fy + fx * fx
    psf = (1.0 - _HAL_HALO_W) * _exp_psf(r2, lam_s) + _HAL_HALO_W * _exp_psf(r2, lam_h)
    # rfft2 / irfft2（实数 FFT）比 fft2 省一半内存与时间
    spec = np.fft.rfft2(p)
    spec *= psf
    g = np.fft.irfft2(spec, s=(ph, pw))
    if pad > 0:
        g = g[pad:pad + h, pad:pad + w]
    return g.astype(np.float32)


def add_halation(lin: np.ndarray, strength: float, mode: str = "glow",
                 scale: float = 1.0, warmth: float = 1.0) -> np.ndarray:
    """高光扩散（halation）：亮部向四周扩散出暖色光晕。

    为什么在频域做：光晕是**线性移不变**的卷积 —— 真实胶片就是乳剂内散射（近场）
    加片基背反射（远场）两层指数衰减叠加，而指数核在空间域没有精确的便宜算法。
    频域里二维指数核有解析傅里叶变换，两层叠加只是两次查表加一次相加。

    只对**亮度**做卷积，再乘色偏：光晕本身没有色相细节，逐通道做会多付 3 倍内存
    搬运，没有视觉收益。

    参数：
      strength 配方里的光晕强度（沿用 film_styles.RECIPES 的 0.05~0.22 口径）
      mode     "glow"（默认，大面积亮部也起晕）/ "point"（旧口径，只给最亮 1%）
      scale    用户侧的强度倍数（界面「光晕」滑杆，1.0 = 配方原值）
      warmth   色偏的彩度：0 = 中性白光晕，1 = 暖红（[1.0, 0.42, 0.20]）。
               照片接近无色时必须降下来，否则就是「给黑白片凭空染色」。
    """
    if strength <= 1e-4 or scale <= 1e-4:
        return lin
    h, w = lin.shape[:2]
    if min(h, w) < 8:          # 太小的图没有低频量可言，直接跳过
        return lin

    # 亮度与阈值都在 1/4 图上算：光晕是纯低频量，全分辨率算 percentile 在 12MP 上是
    # 100ms 级开销，换不到任何视觉差异（光晕层峰值差 <0.5%）。
    y_s = _down4(luma_of(lin))
    glow, tint = halation_glow(y_s, h, w, strength, mode, scale, warmth)
    if glow is None:
        return lin
    glow_up = _up4_smooth(glow, h, w)
    return lin + glow_up[..., None] * tint


def halation_glow(y_s: np.ndarray, h: int, w: int, strength: float,
                  mode: str = "glow", scale: float = 1.0,
                  warmth: float = 1.0):
    """1/4 图亮度 → (1/4 图光晕场 float32, 色偏 tint)；没有光晕时返回 (None, None)。

    拆出来给 GPU 路径共用：全分辨率的 `_up4_smooth` 放大那一趟交给 shader（4×4 个
    全分辨率像素的最近邻重复 + 1-2-1 平滑在 GPU 上是零成本），CPU 只算 1/4 图的 FFT。
    口径与 `add_halation` 逐字一致（原实现就是「down4 → 这段 → up4_smooth → 加 tint」）。
    """
    if strength <= 1e-4 or scale <= 1e-4:
        return None, None
    if min(h, w) < 8:
        return None, None
    short = min(h, w) // 4
    src = _halation_source(y_s, mode)
    if float(src.max()) <= 1e-6:
        return None, None      # 画面里没有高光 → 一点都不动（暗部零污染）
    # λ_s 下限取 1.5px（在 1/4 图上）而不是 1px：小图里 0.008×短边 会掉到 1px 以下，
    # 那就是亚像素级的核 —— 近场核比像素还小等价于没卷积，光晕边界会留下硬边。
    lam_s = max(1.5, _HAL_LAMBDA_S * short)
    lam_h = max(1.5 * lam_s, _HAL_LAMBDA_H * short)
    glow = _fft_glow(src, lam_s, lam_h)
    # 只保留「亮处的光漏到暗处」那部分：`glow - src` 在平坦区域恒为 0。
    glow = np.maximum(glow - src, 0.0)
    # 峰值归一：把 strength 定义成「光晕峰值增量」，跨场景亮度一致。
    peak = float(glow.max())
    if peak <= max(_HAL_MIN_PEAK, 0.02 * float(src.max())):
        return None, None
    glow *= (strength * scale * _HAL_GAIN) / peak
    # 色偏随画面彩度收敛：w=0 时是中性白光晕（[1,1,1]），w=1 时是暖红。
    ww = float(np.clip(warmth, 0.0, 1.0))
    tint = np.array([1.0, 1.0 - 0.58 * ww, 1.0 - 0.80 * ww], dtype=np.float32)
    return glow.astype(np.float32), tint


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

    # ③ 分层原理：tone_shading 按明度三段（暗/中/亮）给各自的色相偏移与饱和倍数。
    # 色相偏移先算成逐像素角度（弧度），稍后并入 shift，与 hue_shift 同口径、一起受肤色压制。
    tone_dh = 0.0
    ts = p.get("tone_shading")
    if ts:
        w_sh = 1.0 - smoothstep(L, 0.0, 0.45)
        w_hi = smoothstep(L, 0.55, 1.0)
        w_mid = np.clip(1.0 - w_sh - w_hi, 0.0, 1.0)
        sh_dh, sh_ds = _tone_pair(ts, "shadow")
        mid_dh, mid_ds = _tone_pair(ts, "mid")
        hi_dh, hi_ds = _tone_pair(ts, "high")
        s = s * (1.0 + sh_ds * w_sh + mid_ds * w_mid + hi_ds * w_hi)
        tone_dh = sh_dh * w_sh + mid_dh * w_mid + hi_dh * w_hi

    # ①② 主色 / 互补：按图像检测出的主色相调制彩度（无主色/黑片时 pal 为空整体跳过）。
    #   主色原理：接近主色的保持、远离的降饱（primary_keep）。
    #   互补去灰：接近「主色互补色」的降饱，压掉互补混色导致的灰浊（complement）。
    pal = p.get("_palette")
    if pal:
        pk = float(p.get("primary_keep", 0.0))
        cp = float(p.get("complement", 0.0))
        if pk > 0:
            pw = np.clip(_lookup_hue(_palette_lut(pal, 0.0), h_s), 0.0, 1.0)
            s = s * (1.0 - pk * (1.0 - pw))
        if cp > 0:
            cw = np.clip(_lookup_hue(_palette_lut(pal, 180.0), h_s), 0.0, 1.0)
            s = s * (1.0 - cp * cw)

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
    # ③ 分层：tone_shading 的逐像素色相偏移并入 shift（弧度）
    if np.ndim(tone_dh) == 0:
        if float(tone_dh) != 0.0:
            shift = shift + np.deg2rad(np.float32(tone_dh))
    else:
        shift = shift + np.deg2rad(tone_dh)
    if inner_mask is not None and sp > 0:
        # 色相偏移（hue_shift + tone_shading）的压制随 skin_protect 走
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
def adapt_params(recipe: dict, f: dict, palette: dict | None = None) -> dict:
    """按场景特征连续调参：同一套公式覆盖所有场景。"""
    p = dict(recipe)
    # 图像主色相（逐图统计）随参数带走：`_chroma_core` 的主色/互补调制与 LUT 缓存键都要它。
    if palette and palette.get("hues"):
        p["_palette"] = [(float(h), float(w)) for h, w in zip(palette["hues"], palette["weights"])]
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
    p["knee"] = float(np.clip(recipe["knee"] + 0.04 * f["w_sunset"] + 0.02 * f["w_bluesky"], 0.78, 0.94))
    # `shoulder` 现在是**斜率**（旧版是「饱和快慢」，越大越硬）。去掉旧的
    # clip(...,1.2,2.8) —— 那个下限保证了肩部永远偏硬，配方里写多少都没用。
    p["shoulder"] = float(np.clip(
        recipe["shoulder"] - 0.10 * f["w_backlit"] - 0.05 * f["w_sunset"], 0.30, 1.30))
    # 高光回归强度：逆光 / 落日这类高光面积大的场景需要更彻底（不回归就直接一片白）。
    p["hi_return"] = float(np.clip(recipe.get("hi_return", 1.0), 0.0, 1.0))
    p["hi_top"] = float(np.clip(
        float(recipe.get("hi_top", 0.97)) - 0.05 * f["w_backlit"], 0.90, 0.99))
    p["s_curve"] = float(np.clip(
        recipe.get("s_base", 1.20) + 0.14 * f["w_lowcon"] - 0.06 * f["w_backlit"]
        - 0.03 * f["w_sunset"], 1.05, 1.45))
    p["fog"] = float(np.clip(recipe["fog"] + 0.015 * f["w_night"], 0.0, 0.05))
    p["halation"] = float(np.clip(
        recipe["halation"] * (1.0 + 0.9 * f["w_sunset"] + 0.6 * f["w_night"]), 0.0, 0.35))
    # 光晕染色的彩度：照片越接近无色，越不应凭空引入暖色（与 color_look 同一原则）。
    # 旧实现恒用 [1.0, 0.42, 0.20]；光晕弱（峰值 0.003）时看不出来，换成频域版
    # 变强 3 倍后就是「给黑白片染色」—— test_near_monochrome_photo_gets_no_colour 抓到的。
    p["halation_warmth"] = float(0.15 + 0.85 * smoothstep(
        np.float32(f["sat_mean"]), 0.04, 0.16))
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


def skin_mask_small(lin_s: np.ndarray, p: dict, exp_scale: float) -> np.ndarray:
    """1/4 图线性光（已 clip 到 [0,1]）→ 1/4 图肤色蒙版（未放大）。

    `render_lut` 与 GPU 路径共用：曲线查表 → YCbCr 阈值 + 0.5px 高斯羽化。
    """
    y_s = curve_apply(lin_s, exp_scale, curve_tables(p))
    return _skin_mask_from(y_s, blur=0.5)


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
_FILM_GRID_CACHE: "OrderedDict[tuple, np.ndarray]" = OrderedDict()
_FILM_GRID_CACHE_MAX = 8
_GRADE_GRID_CACHE: "OrderedDict[tuple, np.ndarray]" = OrderedDict()
_GRADE_GRID_CACHE_MAX = 8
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
        q(p.get("primary_keep", 0.0)), q(p.get("complement", 0.0)),
        tuple(q(v) for nm in ("shadow", "mid", "high")
              for v in (p.get("tone_shading") or {}).get(nm, (0.0, 0.0))),
        tuple((q(h), q(w)) for h, w in (p.get("_palette") or ())),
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


def film_lut_grid(p: dict, exp_scale: float, mask_level: float) -> np.ndarray:
    """33³ 胶片 LUT **原表**（float32 display [0,1]，轴序 [r][g][b]）。

    给 GPU 3D 纹理用：硬件三线性直接采 33³，不需要 `_densify` 到 97³。
    与 `film_lut` 共用同一个 `_bake_film_lut` 上游（单一数学口径）。
    """
    key = (_lut_key(p, exp_scale), float(mask_level))
    hit = _FILM_GRID_CACHE.get(key)
    if hit is not None:
        _FILM_GRID_CACHE.move_to_end(key)
        return hit
    grid = _bake_film_lut(p, exp_scale, mask_level)
    _FILM_GRID_CACHE[key] = grid
    while len(_FILM_GRID_CACHE) > _FILM_GRID_CACHE_MAX:
        _FILM_GRID_CACHE.popitem(last=False)
    return grid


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


def _hash_offsets(row: np.ndarray, col: np.ndarray) -> np.ndarray:
    """由像素**坐标**算 [-0.5,0.5) 的三通道抖动偏移。

    用坐标而不是取值做哈希：坐标是 2D 空间量，相邻像素互相独立 → 抖动是 2D 随机噪声，
    能把色阶平台打散成看不见的细噪；若用取值做哈希，会退化成「同一行同相位」的横条，
    反而制造新的条纹。坐标在分块内按全局线性下标还原，故与分块大小无关。
    """
    base = (row.astype(np.uint32) * np.uint32(1973) +
            col.astype(np.uint32) * np.uint32(9277) + np.uint32(26699)).astype(np.uint32)
    h = base.copy()
    h ^= h >> np.uint32(15); h *= np.uint32(0x2C1B3C6D)
    h ^= h >> np.uint32(12); h *= np.uint32(0x297A2D39)
    h ^= h >> np.uint32(15)

    def fr(sh):
        return ((h >> np.uint32(sh)) & np.uint32(0x3FF)).astype(np.float32) / 1024.0 - 0.5
    return np.stack([fr(0), fr(10), fr(20)], axis=1)


def _lookup(lin: np.ndarray, flat: np.ndarray, dither_w: "int | None" = None) -> np.ndarray:
    """对 float 线性 RGB 查稠密表（**抖动后最近邻**），按**像素数**分块。

    `lutcube.apply_cube` 只吃 uint8 sRGB，这里输入是 float 线性光，用不上它的
    256 项索引表，只能现算索引 —— 所以分块把临时数组压进 L3。

    分块按像素数而不是按行数：肤色子集是 (N,1,3) 的窄数组，按 96 行分块会退化成
    每块 96 个像素、14526 次 numpy 调用（实测 770ms，比全图查表还慢一倍）。

    **为什么要抖动而不是纯最近邻**：稠密表只有 `_FILM_DENSE_N`(=97) 级，
    纯最近邻会把平滑渐变（天空/水面）量化成 97 级色阶 → 肉眼可见的分层。查表前给
    坐标加一个 [-0.5,0.5] 格的**按坐标哈希的 2D 抖动**（`_hash_offsets`），等价于对
    量化做抖动：相邻色带的像素在两个相邻表项间交替，空间平均后恢复连续渐变，把
    「整片色阶台阶」换成被颗粒盖住的高频细噪。12MP 仅慢 ~0.2s；三线性插值（8 次
    gather）要 8~10s，太慢。`dither_w` 传入全图宽即开启抖动；缺省（None）为纯最近邻，
    供肤色子集等窄数组使用（保持与整图逐位一致的旧语义）。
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
        f = np.sqrt(np.clip(blk, 0.0, 1.0)) * scale
        if dither_w:
            gi = np.arange(i, j, dtype=np.int64)
            dth = _hash_offsets(gi // dither_w, gi % dither_w)
            idx = np.clip(np.floor(f + dth + 0.5), 0, d - 1).astype(np.int32)
        else:
            idx = np.clip(np.floor(f + 0.5), 0, d - 1).astype(np.int32)
        out[i:j] = np.take(flat, idx[:, 0] * d2 + idx[:, 1] * d + idx[:, 2], axis=0)
    return out.reshape(shape)


# --------------------------------------------------------------------------- 主色检测
# 「主色原理」与「互补去灰」的输入：从图像里找出 3~5 个主色相（按面积×彩度加权）。
# 这些常量决定直方图分辨率、峰间隔与「什么算有色像素」的门槛。
_PALETTE_BINS = 36
_PALETTE_SIGMA = 28.0
_PALETTE_MIN_WEIGHT = 0.05
_PALETTE_MIN_SEP = 40.0
_PALETTE_MIN_CHROMA = 12.0
_PALETTE_MIN_L = 12.0


def _hue_dist_deg(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def analyze_palette(disp_s: np.ndarray, lin_s: np.ndarray, k: int = 4) -> dict:
    """检测图像「主色相」：加权色相直方图 → 取 k 个互不相邻的峰。

    只统计**有色且不暗**的像素（c>12、L>12），用彩度 c 加权（≈面积×饱和度），
    避免把阴影灰/黑白片算成主色。返回 {"hues":[deg...], "weights":[0..1...]}，
    两表等长；无有效主色时返回两张空表（下游据此整体跳过主色/互补调制）。
    """
    lab = _lin_to_lab(np.clip(lin_s, 0.0, 1.0))
    L = lab[..., 0]
    a = lab[..., 1]
    b = lab[..., 2]
    c = np.sqrt(a * a + b * b)
    h = np.degrees(np.arctan2(b, a)) % 360.0
    m = (c > _PALETTE_MIN_CHROMA) & (L > _PALETTE_MIN_L)
    if int(m.sum()) < 50:
        return {"hues": [], "weights": []}
    hh = h[m]
    cc = c[m]
    step = 360.0 / _PALETTE_BINS
    bins = np.clip((hh / step).astype(np.int32), 0, _PALETTE_BINS - 1)
    hist = np.bincount(bins, weights=cc, minlength=_PALETTE_BINS).astype(np.float32)
    tot = float(hist.sum())
    if tot <= 0.0:
        return {"hues": [], "weights": []}
    hist = hist / tot
    # 环形 1-2-1 平滑：一个主色不该被拆进相邻两格
    hist = (np.roll(hist, 1) + 2.0 * hist + np.roll(hist, -1)) / 4.0
    picked: list[float] = []
    for idx in np.argsort(hist)[::-1]:
        if float(hist[idx]) < _PALETTE_MIN_WEIGHT:
            break
        center = float(idx) * step + step * 0.5
        if all(_hue_dist_deg(center, ph) > _PALETTE_MIN_SEP for ph in picked):
            picked.append(center)
            if len(picked) >= k:
                break
    if not picked:
        return {"hues": [], "weights": []}
    # 每个峰 ±30° 内的原始彩度权重和，再归一 → 主色占比
    raw = []
    for ph in picked:
        d = np.abs(((hh - ph + 180.0) % 360.0) - 180.0)
        raw.append(float(cc[d <= 30.0].sum()))
    s = sum(raw) or 1.0
    weights = [float(v / s) for v in raw]
    return {"hues": [float(x) for x in picked], "weights": weights}


def _tone_pair(ts: dict, name: str):
    v = ts.get(name)
    if not v:
        return 0.0, 0.0
    return float(v[0]), float(v[1])


def _palette_lut(pal, offset: float) -> np.ndarray:
    """把主色相（+offset，180 即取互补）展开成 3600 点高斯权重表，供 `_lookup_hue` 查。

    多峰取 `maximum` 合成：一个像素只关心「离最近的主色/互补色多近」，叠加会漏。
    """
    grid = np.linspace(0.0, 360.0, _HUE_LUT_N, endpoint=False, dtype=np.float32)
    out = np.zeros(_HUE_LUT_N, dtype=np.float32)
    for ph, wt in pal:
        d = np.abs(((grid - (float(ph) + float(offset)) + 180.0) % 360.0) - 180.0)
        g = np.exp(-(d * d) / (2.0 * _PALETTE_SIGMA * _PALETTE_SIGMA)) * float(wt)
        out = np.maximum(out, g.astype(np.float32))
    return out


def adapted_params(recipe: dict, stats: dict, look: float = 1.0) -> dict:
    """stats → 适配好的参数 p（含 look 放大与默认键）。

    `render` / `render_lut` / GPU 路径三处共用：以前 render 与 render_lut 各抄一份
    look 放大，再给 GPU 抄第三份就一定会漂移。
    """
    p = adapt_params(recipe, stats["features"], stats.get("palette"))
    lk = float(look)
    if abs(lk - 1.0) > 1e-3:
        # 注意是在**已按场景收敛过的 p** 上放大，不是 recipe 原始值 ——
        # 否则 look != 1.0 时会把 adapt_params 的 color_look 收敛整个抵消掉。
        p["shadow_tint"] = tuple(v * (1.0 + (lk - 1.0) * 2.2) for v in p["shadow_tint"])
        p["high_tint"] = tuple(v * (1.0 + (lk - 1.0) * 2.2) for v in p["high_tint"])
        p["hue_strength"] = float(p["hue_strength"] * (1.0 + (lk - 1.0) * 0.8))
        p["chroma"] = [(h, 1.0 + (v - 1.0) * (1.0 + (lk - 1.0) * 0.9)) for h, v in p["chroma"]]
        p["s_curve"] = float(np.clip(p["s_curve"] * (1.0 + (lk - 1.0) * 0.14), 1.0, 1.6))
        ts = p.get("tone_shading")
        if ts:
            fk = 1.0 + (lk - 1.0) * 0.8
            p["tone_shading"] = {nm: (v[0] * fk, v[1] * fk) for nm, v in ts.items()}
    p.setdefault("skin_protect", 0.0)
    p.setdefault("s_curve", 1.0)
    return p


def grade_lut_grid(preset_id: str, preset: dict, strength: float = 1.0) -> np.ndarray:
    """L2 后调（`apply_grade`）的 33³ LUT 原表（display 域均匀网格，轴序 [r][g][b]）。

    `apply_grade` 是纯逐点函数（分色调 + Lab 降饱和 + 对比 + 抬黑 + 柔光收口），
    在 24MP 上跑一次要 ~7s —— 烘成 33³ 表只要几十 ms，GPU 查一次就是一趟点运算。
    """
    key = (str(preset_id), round(float(strength), 4))
    hit = _GRADE_GRID_CACHE.get(key)
    if hit is not None:
        _GRADE_GRID_CACHE.move_to_end(key)
        return hit
    u = np.linspace(0.0, 1.0, _FILM_LUT_N, dtype=np.float32)
    r, g, b = np.meshgrid(u, u, u, indexing="ij")
    x = np.stack([r, g, b], axis=-1).astype(np.float32)
    out = np.clip(_grade_float(x, preset, float(np.clip(strength, 0.0, 1.4))), 0.0, 1.0)
    grid = np.ascontiguousarray(out, dtype=np.float32)
    _GRADE_GRID_CACHE[key] = grid
    while len(_GRADE_GRID_CACHE) > _GRADE_GRID_CACHE_MAX:
        _GRADE_GRID_CACHE.popitem(last=False)
    return grid


def _param_meta(p: dict) -> dict:
    """render/render_lut 回传的参数快照（JSON 安全）：去掉私有键、元组转列表。"""
    out: dict = {}
    for k, v in p.items():
        if k in ("name", "_palette"):
            continue
        if isinstance(v, tuple):
            out[k] = list(v)
        elif isinstance(v, dict):
            out[k] = {kk: (list(vv) if isinstance(vv, tuple) else vv) for kk, vv in v.items()}
        else:
            out[k] = v
    return out


# --------------------------------------------------------------------------- 渲染
def _analysis_sub(lin_s: np.ndarray, disp_s: np.ndarray, max_pixels: int):
    """分析用子采样：样本数超过 max_pixels 时按同一 stride 降采样（lin/disp 必同 stride）。

    为什么要自适应而非常数 stride：小图（如 1280 预览只有 1.09MP → 1/9 样本 12 万）
    再降会变成几千像素，百分位与 36 桶主色直方图会抖；而 24MP 的 1/9 样本是 267 万，
    逐像素统计（Lab/arctan2/梯度）要 700ms。保证下限样本数后，小图口径与旧版
    逐位一致，大图只降采样「统计噪声本来就很小」的量（实测参数变化 <0.2%）。
    """
    n = lin_s.shape[0] * lin_s.shape[1]
    if n <= max_pixels or n <= 0:
        return lin_s, disp_s
    s = max(2, int(math.ceil(math.sqrt(n / float(max_pixels)))))
    return lin_s[::s, ::s], disp_s[::s, ::s]


def analyze(rgb: np.ndarray) -> dict:
    """每张图只做一次的场景分析（多风格共用，不随风格重复）。

    统计一律在 1/2 抽样图上做：8MP 的 percentile / max-min 占 0.5s，抽样后 0.15s，
    对曝光与权重的实际影响 <0.01 EV（比 clip 门槛小两个数量级）。

    24MP 大图上再把三个统计块各自限到固定样本上限（`_analysis_sub`）：scene_features
    60 万、白平衡 30 万、主色直方图 10 万 —— 24MP 实测 700ms → ~150ms。小图/预览
    样本本来就低于上限，口径与旧版逐位一致。
    """
    return analyze_sample(rgb[::3, ::3])


def analyze_sample(rgb_s: np.ndarray) -> dict:
    """已按 1/3 抽样的 u8（即 `rgb[::3, ::3]`）→ 场景统计。

    GPU 会话从驻留像素缓冲里用 extract_sample kernel 抽同一批像素后直接调它，
    口径与 `analyze(rgb)` 逐位一致（不重抽一次）。
    """
    disp_s = rgb_s.astype(np.float32) / 255.0
    lin_s = decode_u8(rgb_s)
    f_lin, f_disp = _analysis_sub(lin_s, disp_s, 600_000)
    feats = scene_features(f_lin, f_disp)
    w_lin, w_disp = _analysis_sub(lin_s, disp_s, 300_000)
    gains, wb_info = estimate_wb(w_lin, w_disp)
    wb_strength = wb_strength_for(feats, wb_info["cast_stops"])
    p_lin, p_disp = _analysis_sub(lin_s, disp_s, 100_000)
    palette = analyze_palette(p_disp, p_lin)
    return {
        "features": feats,
        "wb": {**wb_info, "strength": round(wb_strength, 3)},
        "wb_gains": gains,
        "wb_strength": wb_strength,
        "palette": palette,
    }


def render(rgb: np.ndarray, recipe: dict, stats: dict, seed: int = 0,
           look: float = 1.0, halation: float = 1.0) -> Tuple[np.ndarray, dict]:
    """渲染一张（uint8 RGB 入、uint8 RGB 出）。

    look：风格强度（轻 0.6 / 标准 1.0 / 浓 1.4）。偏色与对比按乘性放大，
    1.0 时与原配方逐位一致；0.6 更接近写实，1.4 更外放。
    halation：光晕强度倍数（1.0 = 配方原值）。只放大**光晕峰值**，
    不改半径也不改阈值 —— 拖滑杆时是「光晕变亮/变淡」，不是「光晕变大」。
    """
    f = stats["features"]
    gains = stats["wb_gains"]
    wb_strength = stats["wb_strength"]

    lin = decode_u8(rgb)
    p = adapted_params(recipe, stats, look)

    g = 1.0 + (gains - 1.0) * wb_strength
    lin = np.clip(lin * g.astype(np.float32), 0.0, None)

    exp_scale, exp_info = exposure_for(
        lin, f, float(p.get("ev_bias", 0.0)), float(p.get("exp_norm", 0.80)))

    lin = add_halation(lin, float(p["halation"]), str(p.get("halation_mode") or "glow"),
                       halation, float(p.get("halation_warmth", 1.0)))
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
    return out, {"exp": exp_info, "params": _param_meta(p)}


def render_lut(rgb: np.ndarray, recipe: dict, stats: dict, seed: int = 0,
               look: float = 1.0, halation: float = 1.0) -> Tuple[np.ndarray, dict]:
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
    p = adapted_params(recipe, stats, look)

    g = 1.0 + (gains - 1.0) * wb_strength
    lin = np.clip(lin * g.astype(np.float32), 0.0, None)

    exp_scale, exp_info = exposure_for(
        lin, f, float(p.get("ev_bias", 0.0)), float(p.get("exp_norm", 0.80)))

    lin = add_halation(lin, float(p["halation"]), str(p.get("halation_mode") or "glow"),
                       halation, float(p.get("halation_warmth", 1.0)))

    h, w = lin.shape[:2]
    sp = float(p.get("skin_protect", 0.0))
    y = _lookup(lin, film_lut(p, exp_scale, 0.0), dither_w=w)

    if sp > 0:
        # 蒙版在 1/4 图上算：它本来就是 YCbCr 阈值 + 2px 高斯羽化的低频量，
        # 4× 降采样后羽化半径要同比缩到 0.5 才等价。全分辨率算这段是 400ms。
        m_s = skin_mask_small(_down4(np.clip(lin, 0.0, 1.0)), p, exp_scale)
        mask = np.clip(_up4_smooth(m_s, h, w), 0.0, 1.0)
        hot = mask > 0.02
        if hot.any():
            # 只在有肤色的像素上查第二张表 —— 脸通常不到画面 10%，
            # 全图查两次等于白花一倍时间。
            y_hot = _lookup(lin[hot][:, None, :], film_lut(p, exp_scale, 1.0))[:, 0, :]
            y[hot] = y[hot] + (y_hot - y[hot]) * mask[hot][:, None]

    y = add_grain(y, float(p["grain"]), seed)
    out = np.clip(y * 255.0 + 0.5, 0, 255).astype(np.uint8)
    return out, {"exp": exp_info, "params": _param_meta(p)}


def apply_grade(rgb: np.ndarray, preset: dict, strength: float = 1.0) -> np.ndarray:
    """L2 后调层：分色调（阴影/中调/高光）+ 降饱和 + 对比 + 抬黑。

    与风格渲染分开：L1 决定「像不像原厂」，L2 决定「偏色多明显」。
    strength=0 原样返回；1.0 是配方原值。
    """
    s = float(np.clip(strength, 0.0, 1.4))
    if s <= 1e-3:
        return rgb
    x = rgb.astype(np.float32) / 255.0
    x = _grade_float(x, preset, s)
    return np.clip(x * 255.0 + 0.5, 0, 255).astype(np.uint8)


def _grade_float(x: np.ndarray, preset: dict, s: float) -> np.ndarray:
    """`apply_grade` 的浮点核心（display [0,1] 入、出）。

    拆出来给 `grade_lut_grid` 烘 33³ 表用 —— 同一份公式，CPU 逐像素与 GPU 查表
    共用一个上游（与 `curve_tables` / `_bake_film_lut` 同一纪律）。
    """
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
    return x
