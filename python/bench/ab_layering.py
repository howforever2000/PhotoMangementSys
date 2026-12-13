"""出 A/B 图：6 套风格 × 2 张源图 × (原图 / 改后)。

改前基线图单独用 `--tag before` 在旧代码上跑一次（git stash 前后各跑一遍），
这样对比的是同一套脚本、同一批源图，只有曲线不同。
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

from probe_layering_loss import _lake

REPO = os.path.dirname(os.path.dirname(_HERE))
STYLES = ["provia_base", "portra400", "teal_orange", "cc_chrome", "nc_neg", "jp_fresh"]


def main() -> int:
    tag = sys.argv[1] if len(sys.argv) > 1 else "after"
    out = os.path.join(REPO, "_ab_out", f"layering_{tag}")
    os.makedirs(out, exist_ok=True)

    srcs = [("lake", _lake())]
    p = os.path.join(REPO, "night_city.jpg")
    if os.path.isfile(p):
        srcs.append(("night", np.asarray(Image.open(p).convert("RGB"), dtype=np.uint8)))

    for name, arr in srcs:
        Image.fromarray(arr).save(os.path.join(out, f"{name}_00_原图.jpg"), quality=95)
        for i, sid in enumerate(STYLES, start=1):
            img, _ = film_render.apply(arr, {"style": sid, "engine": "film"})
            label = fs.NAMES.get(sid, sid)
            Image.fromarray(img).save(
                os.path.join(out, f"{name}_{i:02d}_{label}.jpg"), quality=95)
            print(f"  {name} {label}")
    print(f"已写出到 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
