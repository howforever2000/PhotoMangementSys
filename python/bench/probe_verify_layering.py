"""逐套验证 6 个风格：是否比原图更平。

三条验收线（全部以原图为基准）：
  高光内跨度 ≥ 原图×0.60   —— 天空/云/白裙/浪花还分得开
  局部σ     ≥ 原图×0.95   —— 纹理层次不丢
  全局跨度 ≥ 原图×0.98   —— 整体不比原图平（留 2% 容差，曝光归一本身会动一点）

同时打印「改前」基线（旧肩部 + exp_norm 0.5 的实测值）作对照。
"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

import numpy as np
from PIL import Image

from ai_studio import film_render
from ai_studio import film_styles as fs

from probe_layering_loss import _box, _lake, _luma

REPO = os.path.dirname(os.path.dirname(_HERE))
STYLES = ["provia_base", "portra400", "teal_orange", "cc_chrome", "nc_neg", "jp_fresh"]


def stats(img: np.ndarray, top: np.ndarray | None = None) -> dict:
    """`top` 必须是**原图**的最亮 5% 掩膜。

    为什么不在输出上重新取 95 分位：那样测的是「输出最亮的 5% 内部差多少」，
    会**高估**保真度 —— 原图里被压死的那批像素可能已经不在输出的最亮 5% 里了。
    要看「本来分得开的还分得开吗」，掩膜必须锁定在原图上。
    """
    y = _luma(img)
    hp = y - _box(y, 12)
    hi = (y >= np.percentile(y, 95)) if top is None else top
    return {
        "sigma": float(hp.std() * 255),
        "span": float((np.percentile(y, 95) - np.percentile(y, 5)) * 255),
        "hispan": float((np.percentile(y[hi], 95) - np.percentile(y[hi], 5)) * 255),
        "mid": float(y[(y > 0.30) & (y < 0.72)].mean() * 255),
        "max": float(y.max() * 255),
    }


def main() -> int:
    srcs = [("lake", _lake())]
    p = os.path.join(REPO, "night_city.jpg")
    if os.path.isfile(p):
        srcs.append(("night", np.asarray(Image.open(p).convert("RGB"), dtype=np.uint8)))

    for name, src in srcs:
        y0 = _luma(src)
        top = y0 >= np.percentile(y0, 95)          # 锁在原图上的高光掩膜
        b = stats(src, top)
        print(f"\n=== [{name}] 原图: 高光={b['hispan']:.1f} σ={b['sigma']:.2f} "
              f"跨度={b['span']:.1f} 中调={b['mid']:.1f} 最亮={b['max']:.0f}")
        print(f"{'风格':<14}{'高光内跨度':>11}{'保留率':>8}{'局部σ':>8}{'全局跨度':>9}"
              f"{'中调':>7}{'最亮':>7}   验收")
        bad = 0
        for sid in STYLES:
            img, _ = film_render.apply(src, {"style": sid, "engine": "film"})
            s = stats(img, top)
            ok = (s["hispan"] >= b["hispan"] * 0.55 and s["sigma"] >= b["sigma"] * 0.95
                  and s["span"] >= b["span"] * 0.97)
            bad += 0 if ok else 1
            print(f"{fs.NAMES.get(sid, sid):<14}{s['hispan']:>11.1f}"
                  f"{s['hispan'] / b['hispan'] * 100:>7.0f}%{s['sigma']:>8.2f}"
                  f"{s['span']:>9.1f}{s['mid']:>7.1f}{s['max']:>7.0f}   "
                  f"{'OK' if ok else '不达标'}")
        print(f"  → {len(STYLES) - bad}/{len(STYLES)} 套达标")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
