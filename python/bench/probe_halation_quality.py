"""光晕的三项质量探针：跨分辨率一致 / 4px 块状伪影 / 上采样路线对比。

这三个问题是频域改法最容易引入的隐性缺陷，肉眼看小图看不出来：

  1. **跨分辨率一致**：同一张图放大后，光晕的**相对半径**（以画面宽度的比例计）
     必须不变。量的是「光晕能量在径向距离上的 50% / 10% 回落点」。
  2. **4px 块状伪影**：光晕在 1/4 图上算完要放大 4 倍。如果放大只做最近邻，
     每隔 4 个像素会有台阶。量的是「水平/垂直一阶差分在 stride-4 边界上的
     均值」与「非边界处的均值」之比 —— 比值接近 1 就是没有周期性台阶。
  3. **上采样路线对比**：`_up4_smooth`（现用）vs `_up2_smooth` 串联（更平滑）
     的耗时与块状指标，用数据决定留哪个。

用法：python bench/probe_halation_quality.py
"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
from PIL import Image

from ai_studio import film_engine

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SRC = os.path.join(REPO, "night_city.jpg")


def _glow_of(img: Image.Image, s: float = 0.15) -> np.ndarray:
    lin = film_engine.decode_u8(np.asarray(img.convert("RGB"), dtype=np.uint8))
    return film_engine.add_halation(lin, s)[..., 0] - lin[..., 0]


def _radial_falloff(glow: np.ndarray) -> tuple[float, float]:
    """以辉光质心为中心的径向能量分布，返回 (50% 半径, 10% 半径) / 画面宽。"""
    h, w = glow.shape
    g = np.maximum(glow, 0.0).astype(np.float64)
    tot = g.sum()
    if tot <= 0:
        return 0.0, 0.0
    yy, xx = np.mgrid[0:h, 0:w]
    cy = float((g * yy).sum() / tot)
    cx = float((g * xx).sum() / tot)
    r = np.hypot(yy - cy, xx - cx)
    bins = np.arange(0.0, max(h, w) / 2.0, 1.0)
    idx = np.digitize(r.ravel(), bins).astype(np.int32) - 1
    ok = (idx >= 0) & (idx < len(bins))
    energy = np.bincount(idx[ok], weights=g.ravel()[ok], minlength=len(bins))
    cum = np.cumsum(energy) / tot
    r50 = bins[int(np.searchsorted(cum, 0.50))]
    r10 = bins[int(np.searchsorted(cum, 0.90))]   # 累计 90% = 剩余 10% 的回落点
    return r50 / w, r10 / w


def _block_ratio(glow: np.ndarray, stride: int = 4) -> float:
    """stride 边界处的一阶差分均值 / 非边界处均值。≈1 = 无周期性台阶。"""
    g = glow.astype(np.float32)
    dx = np.abs(np.diff(g, axis=1))
    on = dx[:, stride - 1::stride]
    off = np.delete(dx, np.s_[stride - 1::stride], axis=1)
    a, b = float(on.mean()), float(off.mean())
    return a / b if b > 1e-12 else 1.0


def _block_report(glow: np.ndarray, stride: int = 4) -> dict:
    """块状伪影的**绝对**幅度（换算成 8bit 色阶）。

    光晕是极低频场，绝对台阶才是判据：比值再大，只要台阶 <0.5/255 就落在 8bit
    量化之下，看不出来。只看比值会误判。
    """
    g = glow.astype(np.float32)
    dx = np.abs(np.diff(g, axis=1))
    on = dx[:, stride - 1::stride]
    off = np.delete(dx, np.s_[stride - 1::stride], axis=1)
    return {
        "ratio": float(on.mean()) / max(float(off.mean()), 1e-12),
        "step8": float(on.mean()) * 255.0,          # 边界处的平均跳变（色阶）
        "extra8": float(on.mean() - off.mean()) * 255.0,  # 台阶比周围多出来的部分
    }


def main() -> int:
    img = Image.open(SRC).convert("RGB")
    big = img.resize((img.width * 3, img.height * 3), Image.LANCZOS)
    print(f"native {img.width}x{img.height} / big {big.width}x{big.height}\n")

    print("[1] 跨分辨率一致性（理想：两行的相对半径接近）")
    for label, im in (("native", img), ("big", big)):
        glow = _glow_of(im)
        r50, r10 = _radial_falloff(glow)
        print(f"  {label:<7} {im.width}x{im.height}  r50={r50 * 100:5.2f}%  回落点={r10 * 100:5.2f}% (占画面宽)")

    print("\n[2] 4px 块状伪影（比值≈1 理想；绝对台阶 <0.5 色阶就落在 8bit 量化之下）")
    for label, im in (("native", img), ("big", big)):
        glow_h = _glow_of(im)
        for axis, arr in (("水平", glow_h), ("垂直", glow_h.T)):
            r = _block_report(arr, 4)
            print(f"  {label:<7} {axis} 比值 {r['ratio']:.3f}  "
                  f"跳变 {r['step8']:.3f} 色阶  多出 {r['extra8']:.3f} 色阶")

    print("\n[3] 上采样路线对比（8MP 口径）")
    big8 = img.resize((4000, 3000), Image.LANCZOS)
    lin8 = film_engine.decode_u8(np.asarray(big8, dtype=np.uint8))
    short = min(lin8.shape[:2]) // 4
    y_s = film_engine._down4(film_engine.luma_of(lin8))
    src = film_engine._halation_source(y_s, "glow")
    lam_s = max(2.0, film_engine._HAL_LAMBDA_S * short)
    lam_h = max(1.5 * lam_s, film_engine._HAL_LAMBDA_H * short)
    glow_s = film_engine._fft_glow(src, lam_s, lam_h)
    glow_s *= 1.0 / max(float(glow_s.max()), 1e-6)
    h, w = lin8.shape[:2]

    def _two_step(a: np.ndarray) -> np.ndarray:
        hh, ww = min(h, a.shape[0] * 2), min(w, a.shape[1] * 2)
        return film_engine._up2_smooth(film_engine._up2_smooth(a, hh, ww), h, w)

    for name, fn in (("_up4_smooth", lambda a: film_engine._up4_smooth(a, h, w)),
                     ("_up2_smooth x2", _two_step)):
        fn(glow_s)                                   # 预热
        t0 = time.perf_counter()
        g = fn(glow_s)
        dt = (time.perf_counter() - t0) * 1000.0
        rh = _block_report(g, 4)
        rv = _block_report(g.T, 4)
        print(f"  {name:<15} {dt:7.1f} ms  水平 比值 {rh['ratio']:.3f} 台阶 {rh['extra8']:.3f}色阶"
              f"  垂直 比值 {rv['ratio']:.3f} 台阶 {rv['extra8']:.3f}色阶")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
