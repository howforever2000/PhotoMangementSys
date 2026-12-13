"""高光回归（hi_return）到底有没有用？在真实图上逐场景对照。

为什么必须验：它在合成逆光场景上「开=11.6 / 关=12.7」—— 关掉反而更好。
如果真实照片上也是这个结论，这个功能就不该留（多一个机制多一份维护成本）。
"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

import numpy as np
from PIL import Image

from ai_studio import film_engine as fe
from ai_studio import film_styles as fs

from probe_layering_loss import _box, _lake, _luma

REPO = os.path.dirname(os.path.dirname(_HERE))
STYLES = ["provia_base", "portra400", "teal_orange", "cc_chrome", "nc_neg", "jp_fresh"]


def span(img: np.ndarray, top: np.ndarray) -> float:
    y = _luma(img)
    return float((np.percentile(y[top], 95) - np.percentile(y[top], 5)) * 255)


def sigma(img: np.ndarray) -> float:
    y = _luma(img)
    return float((y - _box(y, 12)).std() * 255)


def render(src, sid, hr, st):
    r = dict(fs.RECIPES[sid])
    r["hi_return"] = hr
    fe._FILM_LUT_CACHE.clear()
    out, _ = fe.render_lut(src, r, st)
    return out


def main() -> int:
    srcs = [("lake", _lake())]
    p = os.path.join(REPO, "night_city.jpg")
    if os.path.isfile(p):
        srcs.append(("night", np.asarray(Image.open(p).convert("RGB"), dtype=np.uint8)))

    for name, src in srcs:
        y0 = _luma(src)
        top = y0 >= np.percentile(y0, 95)
        s0, g0 = span(src, top), sigma(src)
        st = fe.analyze(src)
        print(f"\n=== [{name}] 原图 高光={s0:.1f} σ={g0:.2f}")
        print(f"{'风格':<14}{'回归开':>8}{'回归关':>8}{'差':>7}{'保留率开':>9}{'保留率关':>9}  结论")
        win = 0
        for sid in STYLES:
            a, b = render(src, sid, 1.0, st), render(src, sid, 0.0, st)
            sa, sb = span(a, top), span(b, top)
            win += 1 if sa > sb else 0
            print(f"{fs.NAMES.get(sid, sid):<14}{sa:>8.1f}{sb:>8.1f}{sa - sb:>+7.1f}"
                  f"{sa / s0 * 100:>8.0f}%{sb / s0 * 100:>8.0f}%   "
                  f"{'回归有用' if sa > sb else '回归有害'}")
        print(f"  → 回归在 {win}/{len(STYLES)} 套上有正收益")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
