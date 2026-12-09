"""真实照片端到端验证：旧最近邻 vs 新抖动 vs exact，量化天空分层并出 3x 裁剪对比。"""
import os
import sys

import numpy as np
from PIL import Image

ROOT = r"C:\Users\Admin\Documents\Projects\PhotoMangementSys"
sys.path.insert(0, os.path.join(ROOT, "python"))
from ai_studio import film_engine, film_styles  # noqa: E402

OUT = os.path.join(os.environ.get("TEMP", "."), "color_validate_out")
os.makedirs(OUT, exist_ok=True)
_orig = film_engine._lookup


def nearest(lin, flat, seed=0):
    d = film_engine._FILM_DENSE_N; d2 = d * d
    shape = lin.shape; px = lin.reshape(-1, 3)
    f = np.sqrt(np.clip(px, 0.0, 1.0)) * np.float32(d - 1)
    idx = np.clip(np.floor(f + 0.5), 0, d - 1).astype(np.int32)
    return np.take(flat, idx[:, 0] * d2 + idx[:, 1] * d + idx[:, 2], axis=0).reshape(shape)


def band(img, x0, x1, y0, y1):
    """在天空矩形内统计：每列垂直相邻差的最大值的均值(平均台阶) 与 最长平台。"""
    reg = img[y0:y1, x0:x1, :].astype(np.int16)
    dif = np.abs(np.diff(reg, axis=0)).max(axis=2)  # (h-1, w)
    return round(float(dif.mean()), 2), int(dif.max())


def run(path, crop, name):
    im = Image.open(path).convert("RGB")
    if max(im.size) > 1600:
        im.thumbnail((1600, 1600))
    a = np.asarray(im)
    st = film_engine.analyze(a)
    rec = film_styles.RECIPES["jp_fresh"]
    x0, x1, y0, y1 = crop if crop else (0, a.shape[1], 0, max(8, a.shape[0] // 6))
    results = {}
    for tag, fn in (("old_nearest", nearest), ("new_dither", _orig),):
        film_engine._lookup = fn
        film_engine._FILM_LUT_CACHE.clear()
        o, _ = film_engine.render_lut(a, rec, st, seed=0)
        results[tag] = o
    film_engine._lookup = _orig
    ex, _ = film_engine.render(a, rec, st, seed=0)
    results["exact"] = ex
    for tag, o in results.items():
        m = band(o, x0, x1, y0, y1)
        print(f"[{name}] {tag:12s} 天空平均台阶={m[0]:.2f} 最大台阶={m[1]}")
        cw = x1 - x0; ch = y1 - y0
        cr = Image.fromarray(o[y0:y1, x0:x1]).resize((cw * 3, ch * 3), Image.NEAREST)
        cr.save(os.path.join(OUT, f"{name}_{tag}_crop3x.png"))


# 取有天空的样片；裁剪区域尽量落在纯天空
s = os.path.join(ROOT, "prototype", "grade_lab", "samples", "login_sunset.jpg")
if os.path.exists(s):
    im = Image.open(s)
    w, h = im.size
    run(s, (int(w * 0.05), int(w * 0.35), int(h * 0.05), int(h * 0.28)), "login_sunset")
print("DONE ->", OUT)
