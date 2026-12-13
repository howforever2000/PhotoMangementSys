"""经验传递曲线：不拆阶段、不看中间色彩空间，直接跑完整 render()，
用「输入亮度分箱 → 输出亮度中位数」反推滤镜实际做了什么。

为什么这么做：拆阶段量容易在「线性光 / gamma 显示 / 0~1 浮点」之间换算错（作者本人
就错过两次，得到过 scale=0.300、中调 -26 级这种自相矛盾的结果）。分箱统计只依赖
最终成片，任何一环算错都会在数据上立刻暴露。

输出：
  输入箱   ── 原图亮度（8bit）
  输出中位 ── 该箱像素经过完整滤镜后的亮度中位数
  斜率     ── 相邻箱之间 d输出/d输入。1.0=原样；<1=压平（层次丢失）；>1=拉开反差
  占画面%  ── 该箱像素占比，用来判断「压平发生在你最在意的那块画面吗」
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

from probe_layering_loss import _lake

REPO = os.path.dirname(os.path.dirname(_HERE))
EDGES = [0, 16, 32, 48, 64, 80, 96, 112, 128, 144, 160, 176, 192, 208, 224, 240, 256]


def _luma(img: np.ndarray) -> np.ndarray:
    x = img.astype(np.float32) / 255.0
    return 0.2126 * x[..., 0] + 0.7152 * x[..., 1] + 0.0722 * x[..., 2]


def _report(name: str, src: np.ndarray, style: str, halation: float = 1.0) -> None:
    out, _ = film_render.apply(
        src, {"style": style, "engine": "film", "halation": halation})
    a, b = _luma(src) * 255.0, _luma(out) * 255.0
    idx = np.clip(np.digitize(a, EDGES) - 1, 0, len(EDGES) - 2)
    print(f"\n[{name}] {src.shape[1]}x{src.shape[0]}  style={style}  halation={halation}")
    print(f"{'输入箱':>10}{'输出中位':>9}{'斜率':>7}{'占画面%':>9}   状态")
    prev = None
    for k in range(len(EDGES) - 1):
        m = idx == k
        if not m.any():
            continue
        med = float(np.median(b[m]))
        frac = float(m.mean() * 100.0)
        if prev is None:
            sl, tag = float("nan"), ""
        else:
            sl = (med - prev[1]) / ((EDGES[k] + EDGES[k + 1]) / 2.0 - prev[0])
            if sl >= 1.10:
                tag = "拉开反差"
            elif sl <= 0.35:
                tag = "★ 几乎压死（细节剩 %d%%）" % round(sl * 100)
            elif sl <= 0.70:
                tag = "★ 压平（细节剩 %d%%）" % round(sl * 100)
            elif sl <= 0.90:
                tag = "偏平"
            else:
                tag = "基本保留"
        lo, hi = EDGES[k], EDGES[k + 1] - 1
        print(f"{lo:>4}-{hi:<5}{med:>9.0f}{(sl if sl == sl else 0):>7.2f}{frac:>9.1f}   {tag}")
        prev = ((lo + hi) / 2.0, med)

    # 高光保真度：原图最亮 5% 的像素，经过滤镜后还剩几个灰阶的跨度
    thr = np.percentile(a, 95.0)
    hm = a >= thr
    span = float(np.percentile(b[hm], 95.0) - np.percentile(b[hm], 5.0))
    print(f"  原图最亮 5% 像素：亮度跨度 {float(np.percentile(a[hm],95)-np.percentile(a[hm],5)):5.1f} "
          f"→ 出片后 {span:5.1f} 级")


def main() -> int:
    srcs = []
    p = os.path.join(REPO, "night_city.jpg")
    if os.path.isfile(p):
        srcs.append(("night", np.asarray(Image.open(p).convert("RGB"), dtype=np.uint8)))
    srcs.append(("lake", _lake()))
    for name, arr in srcs:
        _report(name, arr, "provia_base")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
