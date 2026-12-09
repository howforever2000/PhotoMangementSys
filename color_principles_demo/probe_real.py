"""在用户出片上量化天空分层，并放大裁剪供目视。"""
import os
import numpy as np
from PIL import Image

SRC = r"C:\Users\Admin\.dsh\attachments\v1\objects\b2\b27618d19f24e522311e696e340d75273519ca4620bbf567a909c8de514f17d6"
OUT = os.path.join(os.environ.get("TEMP", "."), "color_real_out")
os.makedirs(OUT, exist_ok=True)

im = Image.open(SRC).convert("RGB")
a = np.asarray(im)
h, w, _ = a.shape
print("size", w, "x", h)


def col_metric(x, y0, y1):
    col = a[y0:y1, x, :].astype(np.int16)
    dif = np.abs(np.diff(col, axis=0)).max(axis=1)
    same = dif == 0
    runs, cur = [], 0
    for s in same:
        if s:
            cur += 1
        elif cur:
            runs.append(cur); cur = 0
    if cur:
        runs.append(cur)
    uniq = len({tuple(c) for c in col})
    return uniq, int(dif.max()), (max(runs) if runs else 0), len(runs), round(float(dif.mean()), 2)


# 找几列天空（上 1/4 区域），报告垂直方向台阶
for x in (w // 2, int(w * 0.72), int(w * 0.9)):
    print(f"x={x} sky col y0..{int(h*0.22)}:",
          col_metric(x, 5, int(h * 0.22)))

# 放大裁剪：右上天天空 600x380 -> x3
crop = im.crop((int(w * 0.55), 0, int(w * 0.55) + 600, 380)).resize((1800, 1140), Image.NEAREST)
crop.save(os.path.join(OUT, "real_sky_crop3x.png"))
# 再导一张降采样对比（模拟观感）
im.crop((int(w * 0.55), 0, int(w * 0.55) + 600, 380)).resize((600, 380), Image.LANCZOS).save(
    os.path.join(OUT, "real_sky_1x.png"))
print("DONE ->", OUT)
