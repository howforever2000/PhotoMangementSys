"""老 LUT（.cube）vs 新参数化引擎：谁的层次感更好？

背景：仓库里 `provia_sRGB.cube` 这类老 LUT 还在，`provia`（老 id）仍走查表；
`provia_base`（界面叫「富士自然」）走新的参数化引擎。用户说「层次感没有以前好了」，
最可能就是这两条路之间的差别。这里用同一张明亮逆光图并排比，指标同上一个探针。

  局部σ      高频细节还剩多少（层次感的主指标）
  暗部/中调   三段影调是否还分得开
  全局跨度    p95-p5
  高光内跨度  原图最亮 5% 那批像素，出片后彼此还差几级 —— 「白云会不会糊成一片」
"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

import numpy as np

from ai_studio import film_render

from probe_layering_loss import _box, _lake, _luma


def stats(img: np.ndarray) -> dict:
    y = _luma(img)
    hp = y - _box(y, 12)
    mid = (y > 0.30) & (y < 0.72)
    sh = y < 0.25
    hi = y >= np.percentile(y, 95)
    return {
        "sigma": float(hp.std() * 255),
        "mid": float(y[mid].mean() * 255) if mid.any() else 0.0,
        "sh": float(y[sh].mean() * 255) if sh.any() else 0.0,
        "span": float((np.percentile(y, 95) - np.percentile(y, 5)) * 255),
        "hispan": float((np.percentile(y[hi], 95) - np.percentile(y[hi], 5)) * 255),
    }


HDR = f"{'路径':<26}{'局部σ':>9}{'暗部':>8}{'中调':>8}{'全局跨度':>10}{'高光内跨度':>12}"

_CUBE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "ai_studio", "luts", "provia.cube")


def row(name: str, s: dict) -> str:
    return (f"{name:<28}{s['sigma']:>9.2f}{s['sh']:>8.1f}{s['mid']:>8.1f}"
            f"{s['span']:>10.1f}{s['hispan']:>12.1f}")


CASES = [
    ("老 LUT：provia .cube", {"style": "provia", "engine": "lut"}),
    ("新引擎：富士自然", {"style": "provia_base", "engine": "film"}),
    ("新引擎 + 光晕关", {"style": "provia_base", "engine": "film", "halation": 0.0}),
    ("新引擎 + 强度 0.6", {"style": "provia_base", "engine": "film", "look": 0.6}),
    ("新引擎 + 强度 0.6 + 无光晕", {"style": "provia_base", "engine": "film",
                                    "look": 0.6, "halation": 0.0}),
]


def main() -> int:
    src = _lake()
    print(HDR)
    print(row("原图（不处理）", stats(src)))
    for name, opts in CASES:
        try:
            out, _ = film_render.apply(src, dict(opts), lut_file_path=_CUBE)
        except Exception as e:                      # noqa: BLE001
            print(f"{name:<28}  失败: {type(e).__name__}: {e}")
            continue
        print(row(name, stats(out)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
