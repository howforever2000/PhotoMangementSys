"""量「层次感」：光晕到底吃掉了多少局部对比度。

层次感不是玄学，摄影里可以用两个量表达：
  1) 局部对比度 —— 高频细节还剩多少。用「原图减去自身的大半径模糊」的**标准差**衡量；
     光晕本质是往画面里加一层低频，会把高频的反差压小。
  2) 影调分离 —— 亮/中/暗三段还分得开吗。用三段各自的均值 + 全局 p95-p5 跨度衡量；
     光晕把暗部抬亮 → 三段的间距被压缩。

跑法：同一张图，只改 halation（0 = 关掉，1.0 = 配方原值，1.8 = 滑杆拉到 180%），
其余全部一致，逐项对照。这是判断「层次变差是不是光晕造成的」的直接证据。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
from PIL import Image

from ai_studio import film_render

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STYLE = "provia_base"          # 富士自然，halation 配方值 0.10


def _box(a: np.ndarray, r: int) -> np.ndarray:
    """大半径均值模糊（积分图，O(1)/像素），用来拿「低频基底」。"""
    pad = np.pad(a, r, mode="reflect")
    c = np.cumsum(np.cumsum(pad, axis=0), axis=1)
    c = np.pad(c, ((1, 0), (1, 0)))
    k = 2 * r + 1
    s = c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]
    return s / (k * k)


def _luma(img: np.ndarray) -> np.ndarray:
    x = img.astype(np.float32) / 255.0
    return 0.2126 * x[..., 0] + 0.7152 * x[..., 1] + 0.0722 * x[..., 2]


def _metrics(img: np.ndarray) -> dict:
    y = _luma(img)
    hp = y - _box(y, 12)                     # 局部细节层
    mid = (y > 0.30) & (y < 0.72)            # 中间调掩膜（层次感主要看这里）
    sh = y < 0.25                            # 暗部掩膜
    return {
        "局部细节σ(全图)": float(hp.std()) * 255.0,
        "局部细节σ(中间调)": float(hp[mid].std()) * 255.0 if mid.any() else 0.0,
        "中间调均值": float(y[mid].mean()) * 255.0 if mid.any() else 0.0,
        "暗部均值": float(y[sh].mean()) * 255.0 if sh.any() else 0.0,
        "全局p95-p5跨度": float(np.percentile(y, 95) - np.percentile(y, 5)) * 255.0,
        "暗部占比%": float(sh.mean()) * 100.0,
        "中间调占比%": float(mid.mean()) * 100.0,
    }


def _lake(h: int = 900, w: int = 680) -> np.ndarray:
    """按附件照片的亮度布局合成：上部亮天空 + 中部带波纹的水面 + 小块白裙。

    亮度分布刻意贴近原片（天空 luma≈0.75 占 25%，水面 0.35~0.55 占 45%，
    白裙/浪花 ≈0.95 占 5%，暗部（屋檐/岩石）0.05~0.2 占 25%），
    这样「水面被光晕抬平」的过程能被如实复现。
    """
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    img = np.zeros((h, w, 3), dtype=np.float32)

    sky = np.clip(1.0 - yy / (h * 0.42), 0, 1) ** 0.6          # 上 42% 是天空
    water = (yy > h * 0.28) & (yy < h * 0.86)
    img[..., 2] += sky * 0.72 + 0.12                            # 蓝
    img[..., 1] += sky * 0.66 + 0.22                            # 绿
    img[..., 0] += sky * 0.48 + 0.30                            # 红
    # 水面：正弦波纹，明暗幅度 ±0.09 —— 这就是我们要保住的那个层次
    ripple = 0.09 * np.sin(yy * 0.34 + 2.4 * np.sin(xx * 0.05)) * np.exp(-((yy - h * 0.57) / (h * 0.30)) ** 2)
    win = water.astype(np.float32)
    img[..., 0] += win * (0.16 + ripple * 0.7)
    img[..., 1] += win * (0.34 + ripple * 0.9)
    img[..., 2] += win * (0.42 + ripple * 1.1)
    # 白裙：人形位置的小块高光
    skirt = ((xx - w * 0.56) ** 2 / (w * 0.07) ** 2 + (yy - h * 0.72) ** 2 / (h * 0.11) ** 2) < 1
    img[skirt] = 0.93
    # 浪花：水面下部一条白沫
    foam = (np.abs(yy - h * 0.80) < h * 0.018) & (xx < w * 0.5)
    img[foam] = 0.97
    # 屋檐：左上角暗块
    roof = (yy < h * 0.22) & (xx < w * 0.55)
    img[roof] = img[roof] * 0.18
    return np.clip(img * 255.0 + 0.5, 0, 255).astype(np.uint8)


def main() -> int:
    out = os.path.join(REPO, "_ab_out", "layering")
    os.makedirs(out, exist_ok=True)
    sources = []
    p = os.path.join(REPO, "night_city.jpg")
    if os.path.isfile(p):
        sources.append(("night", np.asarray(Image.open(p).convert("RGB"), dtype=np.uint8)))
    sources.append(("lake", _lake()))

    for name, arr in sources:
        print(f"\n[{name}] {arr.shape[1]}x{arr.shape[0]}  style={STYLE}")
        base = _metrics(arr)
        print(f"  原图       局部σ(中)={base['局部细节σ(中间调)']:5.2f}  "
              f"暗部均值={base['暗部均值']:5.1f}  中调均值={base['中间调均值']:5.1f}  "
              f"跨度={base['全局p95-p5跨度']:5.1f}")
        prev = None
        for hv in (0.0, 0.5, 1.0, 1.8):
            img, _ = film_render.apply(
                arr, {"style": STYLE, "engine": "film", "halation": hv})
            Image.fromarray(img).save(os.path.join(out, f"{name}_h{hv:.1f}.jpg"), quality=95)
            m = _metrics(img)
            line = (f"  halation={hv:<4} 局部σ(中)={m['局部细节σ(中间调)']:5.2f}  "
                    f"暗部均值={m['暗部均值']:5.1f}  中调均值={m['中间调均值']:5.1f}  "
                    f"跨度={m['全局p95-p5跨度']:5.1f}")
            if prev is not None:
                dl = (m["局部细节σ(中间调)"] / prev["局部细节σ(中间调)"] - 1) * 100
                ds = m["暗部均值"] - prev["暗部均值"]
                line += f"   |局部细节 {dl:+5.1f}%  暗部 {ds:+5.1f} 级"
            print(line)
            prev = m

    print(f"\n对比图已写到 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
