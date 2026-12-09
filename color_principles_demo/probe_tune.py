"""调色微调验证探针：验证 ① 经典纪实 vs 电影青橙 区分度；② 日系清新 更冷更通透。
输出成片 + 逐风格色度统计（L / 彩度C / a* / b*）+ 关键 ΔE，写到 %TEMP%/color_tune_out。
b* 越小越偏蓝/冷，b* 越大越偏黄/暖；ΔE 用 CIE76。
"""
import os
import sys

import numpy as np
from PIL import Image

ROOT = r"C:\Users\Admin\Documents\Projects\PhotoMangementSys"
sys.path.insert(0, os.path.join(ROOT, "python"))
from ai_studio import film_engine, film_styles  # noqa: E402

OUT = os.path.join(os.environ.get("TEMP", "."), "color_tune_out")
os.makedirs(OUT, exist_ok=True)

PHOTOS = {
    "sunset": r"prototype\grade_lab\samples\login_sunset.jpg",
    "night": r"prototype\grade_lab\samples\night_city.jpg",
    "face": r"prototype\grade_lab\samples\face_adele.png",
}


def load(path, edge=900):
    im = Image.open(os.path.join(ROOT, path)).convert("RGB")
    w, h = im.size
    m = max(w, h)
    if m > edge:
        im = im.resize((max(1, int(w * edge / m)), max(1, int(h * edge / m))), Image.LANCZOS)
    return np.asarray(im, np.uint8)


def lab(rgb_u8):
    return film_engine._rgb01_to_lab(rgb_u8.astype(np.float32) / 255.0)


def stats(rgb_u8):
    L = lab(rgb_u8)
    return (float(L[..., 0].mean()), float(np.hypot(L[..., 1], L[..., 2]).mean()),
            float(L[..., 1].mean()), float(L[..., 2].mean()))


def deltaE(a, b):
    la, lb = lab(a), lab(b)
    return float(np.sqrt(((la - lb) ** 2).sum(-1)).mean())


def contact_sheet(images, path):
    th = 240
    tiles = [im.resize((max(1, int(im.width * th / im.height)), th), Image.LANCZOS) for im in images]
    pad = 6
    sheet = Image.new("RGB", (sum(t.width for t in tiles) + pad * (len(tiles) + 1), th + 2 * pad), (24, 24, 24))
    x = pad
    for t in tiles:
        sheet.paste(t, (x, pad))
        x += t.width + pad
    sheet.save(path, quality=90)


def main():
    for pname, ppath in PHOTOS.items():
        src = load(ppath)
        film_engine._FILM_LUT_CACHE.clear()
        outs = {}
        for sid in film_styles.NEW_STYLES:
            film_engine._FILM_LUT_CACHE.clear()
            o, _ = film_engine.render_lut(src, film_styles.RECIPES[sid], film_engine.analyze(src), seed=0)
            outs[sid] = o
            Image.fromarray(o).save(os.path.join(OUT, f"{pname}__{sid}.jpg"), quality=92)
        print(f"\n=================== {pname} ===================")
        s0 = stats(src)
        print(f"{'style':12s} {'L':>7s} {'C':>7s} {'a*':>7s} {'b*':>7s}  |  vs原图 dL / dC / da / db")
        print(f"{'(orig)':12s} {s0[0]:7.2f} {s0[1]:7.2f} {s0[2]:7.2f} {s0[3]:7.2f}")
        for sid in film_styles.NEW_STYLES:
            st = stats(outs[sid])
            d = tuple(st[i] - s0[i] for i in range(4))
            print(f"{sid:12s} {st[0]:7.2f} {st[1]:7.2f} {st[2]:7.2f} {st[3]:7.2f}  |  "
                  f"{d[0]:+6.2f} {d[1]:+6.2f} {d[2]:+6.2f} {d[3]:+6.2f}")
        print(f"  ΔE(cc_chrome vs teal_orange) = {deltaE(outs['cc_chrome'], outs['teal_orange']):.2f}  (越大越能区分)")
        print(f"  ΔE(jp_fresh vs teal_orange)  = {deltaE(outs['jp_fresh'], outs['teal_orange']):.2f}")
        imgs = [Image.fromarray(src)] + [Image.fromarray(outs[s]) for s in film_styles.NEW_STYLES]
        contact_sheet(imgs, os.path.join(OUT, f"compare_{pname}.jpg"))
    print("\nDONE ->", OUT)


if __name__ == "__main__":
    main()
