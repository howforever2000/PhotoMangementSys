"""render_lut 端到端耗时：旧纯最近邻 vs 新坐标抖动（真实原图）。"""
import os
import sys
import time

import numpy as np
from PIL import Image

ROOT = r"C:\Users\Admin\Documents\Projects\PhotoMangementSys"
sys.path.insert(0, os.path.join(ROOT, "python"))
from ai_studio import film_engine, film_styles  # noqa: E402

_orig = film_engine._lookup


def nearest(lin, flat, dither_w=None):
    d = film_engine._FILM_DENSE_N; d2 = d * d
    shape = lin.shape; px = lin.reshape(-1, 3)
    f = np.sqrt(np.clip(px, 0.0, 1.0)) * np.float32(d - 1)
    idx = np.clip(np.floor(f + 0.5), 0, d - 1).astype(np.int32)
    return np.take(flat, idx[:, 0] * d2 + idx[:, 1] * d + idx[:, 2], axis=0).reshape(shape)


im = Image.open(os.path.join(ROOT, "color_principles_demo", "real_sky_source.jpg")).convert("RGB")
im.thumbnail((1600, 1600))
a = np.asarray(im)
mpx = a.shape[0] * a.shape[1] / 1e6
st = film_engine.analyze(a)
rec = film_styles.RECIPES["jp_fresh"]
for tag, fn in (("old_nearest", nearest), ("new_dither", _orig)):
    film_engine._lookup = fn
    film_engine._FILM_LUT_CACHE.clear()
    film_engine.render_lut(a, rec, st, seed=0)  # warm
    t0 = time.perf_counter()
    for _ in range(3):
        film_engine.render_lut(a, rec, st, seed=0)
    dt = (time.perf_counter() - t0) / 3
    print(f"{tag:12s} {dt*1000:7.0f} ms  ({mpx:.1f} MP, {dt/mpx*1000:.1f} ms/Mpx)")
film_engine._lookup = _orig
