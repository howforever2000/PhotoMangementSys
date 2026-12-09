"""色彩四原理改造的产测探针（A/B 隔离版）。

对每套风格渲染两次：out_new = 现参数；out_zero = 把 primary_keep/complement/tone_shading
全部清零（等价于改造前的旧行为）。两者色度之比即「四原理」带来的净效应，可直接判断方向：
  - 主色保留：main≈1.00 且 nonmain<1.00（主色不掉、非主色被去灰）
  - 互补去灰：互补色区<1.00
  - 三段分层：shadow/mid/high 的比值随 tone_shading 的 ds 符号分布
输出成片到 %TEMP%/color_principles_out，并打印 A/B 比值表。
"""
import os
import sys

import numpy as np
from PIL import Image

ROOT = r"C:\Users\Admin\Documents\Projects\PhotoMangementSys"
sys.path.insert(0, os.path.join(ROOT, "python"))
from ai_studio import film_engine, film_styles  # noqa: E402

OUT = os.path.join(os.environ.get("TEMP", "."), "color_principles_out")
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


def lab_chroma(rgb_u8):
    lab = film_engine._rgb01_to_lab(rgb_u8.astype(np.float32) / 255.0)
    return np.hypot(lab[..., 1], lab[..., 2]), lab[..., 0]


def masks(rgb_u8, palette):
    c0, L = lab_chroma(rgb_u8)
    lab = film_engine._rgb01_to_lab(rgb_u8.astype(np.float32) / 255.0)
    h = np.degrees(np.arctan2(lab[..., 2], lab[..., 1])) % 360.0
    hues = palette.get("hues", [])

    def near(offset):
        if not hues:
            return np.zeros(h.shape, bool)
        dmin = np.full(h.shape, 1e9)
        for ph in hues:
            d = np.abs((((h - (ph + offset)) + 180.0) % 360.0) - 180.0)
            dmin = np.minimum(dmin, d)
        return dmin <= 30.0

    chrom = c0 > 8.0
    return {
        "main": near(0.0) & chrom,
        "comp": near(180.0) & chrom,
        "nonmain": (~near(0.0)) & chrom,
        "shadow": (L < 33.0) & chrom,
        "mid": (L >= 33.0) & (L < 67.0) & chrom,
        "high": (L >= 67.0) & chrom,
    }


def ratio(a, b, m):
    if int(m.sum()) < 30:
        return float("nan")
    ca, _ = lab_chroma(a)
    cb, _ = lab_chroma(b)
    return float((ca[m] / np.maximum(cb[m], 1e-3)).mean())


def ab_table(src, palette):
    rows = {}
    for sid in film_styles.NEW_STYLES:
        rec = film_styles.RECIPES[sid]
        zero = dict(rec)
        zero["primary_keep"] = 0.0
        zero["complement"] = 0.0
        zero["tone_shading"] = {"shadow": (0.0, 0.0), "mid": (0.0, 0.0), "high": (0.0, 0.0)}
        film_engine._FILM_LUT_CACHE.clear()
        o_new, _ = film_engine.render_lut(src, rec, film_engine.analyze(src), seed=0)
        film_engine._FILM_LUT_CACHE.clear()
        o_zero, _ = film_engine.render_lut(src, zero, film_engine.analyze(src), seed=0)
        ms = masks(src, palette)
        rows[sid] = {k: ratio(o_new, o_zero, ms[k]) for k in ("main", "comp", "nonmain", "shadow", "mid", "high")}
        rows[sid]["_new"] = o_new
        Image.fromarray(o_new).save(os.path.join(OUT, f"{pname_}__{sid}.jpg"), quality=92)
    return rows


def contact_sheet(images, path):
    th = 260
    tiles = [im.resize((int(im.width * th / im.height), th), Image.LANCZOS) for im in images]
    pad = 8
    sheet = Image.new("RGB", (sum(t.width for t in tiles) + pad * (len(tiles) + 1), th + 2 * pad), (24, 24, 24))
    x = pad
    for t in tiles:
        sheet.paste(t, (x, pad))
        x += t.width + pad
    sheet.save(path, quality=90)


pname_ = ""
def main():
    global pname_
    for pname, ppath in PHOTOS.items():
        pname_ = pname
        src = load(ppath)
        stats = film_engine.analyze(src)
        pal = stats["palette"]
        print(f"\n=== {pname}  palette hues={[round(h,1) for h in pal['hues']]} "
              f"weights={[round(w,2) for w in pal['weights']]} ===")
        rows = ab_table(src, pal)
        hdr = f"{'style':12s} {'main':>6s} {'comp':>6s} {'nonmain':>7s} {'shad':>6s} {'mid':>6s} {'high':>6s}"
        print(hdr)
        for sid in film_styles.NEW_STYLES:
            r = rows[sid]
            print(f"{sid:12s} {r['main']:6.3f} {r['comp']:6.3f} {r['nonmain']:7.3f} "
                  f"{r['shadow']:6.3f} {r['mid']:6.3f} {r['high']:6.3f}")
        imgs = [Image.fromarray(src)] + [Image.fromarray(rows[s]["_new"]) for s in film_styles.NEW_STYLES]
        contact_sheet(imgs, os.path.join(OUT, f"compare_{pname}.jpg"))
    print("\nDONE ->", OUT)


if __name__ == "__main__":
    main()
