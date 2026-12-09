"""三面板目视：合成天空 jp_fresh —— 旧纯最近邻 / 新取值抖动 / exact。"""
import os
import sys

import numpy as np
from PIL import Image

ROOT = r"C:\Users\Admin\Documents\Projects\PhotoMangementSys"
sys.path.insert(0, os.path.join(ROOT, "python"))
from ai_studio import film_engine, film_styles  # noqa: E402

OUT = os.path.join(os.environ.get("TEMP", "."), "color_visual_out")
os.makedirs(OUT, exist_ok=True)
_orig = film_engine._lookup


def nearest(lin, flat, dither_w=None):
    d = film_engine._FILM_DENSE_N; d2 = d * d
    shape = lin.shape; px = lin.reshape(-1, 3)
    f = np.sqrt(np.clip(px, 0.0, 1.0)) * np.float32(d - 1)
    idx = np.clip(np.floor(f + 0.5), 0, d - 1).astype(np.int32)
    return np.take(flat, idx[:, 0] * d2 + idx[:, 1] * d + idx[:, 2], axis=0).reshape(shape)


def sky(h=720, w=240):
    t = np.linspace(0, 1, h, np.float32)[:, None]
    top = np.array([150, 185, 232], np.float32); bot = np.array([214, 208, 196], np.float32)
    row = top * (1 - t) + bot * t
    return np.clip(np.repeat(row[:, None, :], w, axis=1) + 0.5, 0, 255).astype(np.uint8)


src = sky()
st = film_engine.analyze(src)
rec = film_styles.RECIPES["jp_fresh"]
panels = []
for tag, fn in (("A_old_nearest", nearest), ("B_new_dither", _orig), ("C_exact", None)):
    if fn is None:
        o, _ = film_engine.render(src, rec, st, seed=0)
    else:
        film_engine._lookup = fn; film_engine._FILM_LUT_CACHE.clear()
        o, _ = film_engine.render_lut(src, rec, st, seed=0)
    film_engine._lookup = _orig
    c = Image.fromarray(o[300:640, :, :]).resize((240 * 2, 340 * 2), Image.NEAREST)
    c.save(os.path.join(OUT, f"{tag}.png"))
    panels.append(c)
sh = Image.new("RGB", (480 * 3 + 16, 680 + 8), (20, 20, 20))
x = 4
for p in panels:
    sh.paste(p, (x, 4)); x += 484
sh.save(os.path.join(OUT, "sheet.png"))
print("DONE ->", OUT)
