"""真实原图端到端：jp_fresh 旧最近邻 vs 新坐标抖动 vs exact，量化+目视天空分层。"""
import os
import sys

import numpy as np
from PIL import Image

ROOT = r"C:\Users\Admin\Documents\Projects\PhotoMangementSys"
sys.path.insert(0, os.path.join(ROOT, "python"))
from ai_studio import film_engine, film_styles  # noqa: E402

OUT = os.path.join(os.environ.get("TEMP", "."), "color_realval_out")
os.makedirs(OUT, exist_ok=True)
_orig = film_engine._lookup


def nearest(lin, flat, dither_w=None):
    d = film_engine._FILM_DENSE_N; d2 = d * d
    shape = lin.shape; px = lin.reshape(-1, 3)
    f = np.sqrt(np.clip(px, 0.0, 1.0)) * np.float32(d - 1)
    idx = np.clip(np.floor(f + 0.5), 0, d - 1).astype(np.int32)
    return np.take(flat, idx[:, 0] * d2 + idx[:, 1] * d + idx[:, 2], axis=0).reshape(shape)


def sky_stats(img, x0, x1, y0, y1):
    reg = img[y0:y1, x0:x1, :].astype(np.int16)
    # 每列垂直相邻差
    dif = np.abs(np.diff(reg, axis=0)).max(axis=2)
    # 每列最长平台
    longest = 0
    for c in range(dif.shape[1]):
        cur = 0
        for v in dif[:, c]:
            cur = cur + 1 if v == 0 else 0
            longest = max(longest, cur)
    uniq = np.mean([len({tuple(p) for p in reg[:, c, :]}) for c in range(reg.shape[1])])
    return round(float(dif.mean()), 2), int(dif.max()), int(longest), round(float(uniq), 1)


src = os.path.join(ROOT, "color_principles_demo", "real_sky_source.jpg")
im = Image.open(src).convert("RGB")
if max(im.size) > 1800:
    im.thumbnail((1800, 1800))
a = np.asarray(im)
H, W = a.shape[:2]
st = film_engine.analyze(a)
rec = film_styles.RECIPES["jp_fresh"]
x0, x1, y0, y1 = int(W * 0.35), int(W * 0.65), int(H * 0.02), int(H * 0.30)
outs = {}
for tag, fn in (("old_nearest", nearest), ("new_dither", _orig)):
    film_engine._lookup = fn
    film_engine._FILM_LUT_CACHE.clear()
    outs[tag], _ = film_engine.render_lut(a, rec, st, seed=0)
film_engine._lookup = _orig
outs["exact"], _ = film_engine.render(a, rec, st, seed=0)
for tag, o in outs.items():
    m = sky_stats(o, x0, x1, y0, y1)
    print(f"{tag:12s} 天空: 均台阶={m[0]} 最大台阶={m[1]} 最长平台={m[2]} 均unique={m[3]}")
    Image.fromarray(o).save(os.path.join(OUT, f"full_{tag}.jpg"), quality=92)
# 3x 天空裁剪拼图
crops = []
for tag in ("old_nearest", "new_dither", "exact"):
    c = Image.fromarray(outs[tag][y0:y1, x0:x1]).resize(((x1 - x0) * 2, (y1 - y0) * 2), Image.NEAREST)
    crops.append(c)
cw, ch = crops[0].size
sheet = Image.new("RGB", (cw * 3 + 16, ch + 8), (20, 20, 20))
for k, c in enumerate(crops):
    sheet.paste(c, (4 + k * (cw + 4), 4))
sheet.save(os.path.join(OUT, "sheet_real_sky.png"))
print("DONE ->", OUT)
