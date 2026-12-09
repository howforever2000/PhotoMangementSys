"""对比三种查表方式对天空渐变的成片质量与耗速：
A 现状 nearest（单点查 97³ 表）
B trilinear（8 点插值，消除 97 级量化台阶）
C dithered-nearest（最近邻 + 逐像素抖动索引，成本几乎为 0）
输出放大裁剪图供目视，并打印每百万像素耗时。
"""
import os
import sys
import time

import numpy as np
from PIL import Image

ROOT = r"C:\Users\Admin\Documents\Projects\PhotoMangementSys"
sys.path.insert(0, os.path.join(ROOT, "python"))
from ai_studio import film_engine, film_styles  # noqa: E402

OUT = os.path.join(os.environ.get("TEMP", "."), "color_fix_out")
os.makedirs(OUT, exist_ok=True)
D = film_engine._FILM_DENSE_N


def sky_gradient(h=720, w=240):
    t = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    top = np.array([150, 185, 232], np.float32)
    bot = np.array([214, 208, 196], np.float32)
    row = top[None, :] * (1 - t) + bot[None, :] * t
    return np.clip(np.repeat(row[:, None, :], w, axis=1) + 0.5, 0, 255).astype(np.uint8)


def lookup_nearest(lin, flat):
    return _orig_lookup(lin, flat)


def lookup_trilinear(lin, flat):
    d = D; d2 = d * d; scale = np.float32(d - 1)
    shape = lin.shape
    f = np.sqrt(np.clip(lin.reshape(-1, 3), 0.0, 1.0)) * scale
    i0 = np.floor(f).astype(np.int32)
    i1 = np.minimum(i0 + 1, d - 1)
    i0 = np.clip(i0, 0, d - 1)
    t = (f - i0).astype(np.float32)
    r0, g0, b0 = i0[:, 0], i0[:, 1], i0[:, 2]
    r1, g1, b1 = i1[:, 0], i1[:, 1], i1[:, 2]

    def g(r, gg, b):
        return flat[r * d2 + gg * d + b]

    tr, tg, tb = t[:, 0:1], t[:, 1:2], t[:, 2:3]
    c00 = g(r0, g0, b0) * (1 - tr) + g(r1, g0, b0) * tr
    c10 = g(r0, g1, b0) * (1 - tr) + g(r1, g1, b0) * tr
    c01 = g(r0, g0, b1) * (1 - tr) + g(r1, g0, b1) * tr
    c11 = g(r0, g1, b1) * (1 - tr) + g(r1, g1, b1) * tr
    c0 = c00 * (1 - tg) + c10 * tg
    c1 = c01 * (1 - tg) + c11 * tg
    out = c0 * (1 - tb) + c1 * tb
    return out.reshape(shape)


def lookup_dither(lin, flat):
    d = D; d2 = d * d; scale = np.float32(d - 1)
    f = np.sqrt(np.clip(lin, 0.0, 1.0)) * scale
    rng = np.random.default_rng(12345)
    dth = rng.random(f.shape, dtype=np.float32) - 0.5
    idx = np.clip(np.floor(f + dth + 0.5), 0, d - 1).astype(np.int32)
    return np.take(flat, idx[..., 0] * d2 + idx[..., 1] * d + idx[..., 2], axis=0)


_orig_lookup = film_engine._lookup


def band_metric(img):
    col = img[:, img.shape[1] // 2, :].astype(np.int16)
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
    return len({tuple(c) for c in col}), int(dif.max()), (max(runs) if runs else 0)


def bench(fn, lin, flat, reps=8):
    fn(lin, flat)
    t0 = time.perf_counter()
    for _ in range(reps):
        fn(lin, flat)
    dt = (time.perf_counter() - t0) / reps
    return dt / (lin.shape[0] * lin.shape[1] / 1e6) * 1000.0  # ms/Mpx


def main():
    src = sky_gradient()
    st = {s: film_engine.analyze(src) for s in ("jp_fresh",)}
    # 检查耗时（用与真实同量级的 lin）
    lin = film_engine.decode_u8(src)
    # 需要与 render_lut 内部一致的 lut 表
    flat_cache = {}
    for sid in ("jp_fresh",):
        rec = film_styles.RECIPES[sid]
        p = film_engine.adapt_params(rec, st[sid]["features"], st[sid].get("palette"))
        # 直接借 render_lut 建表：调用一次取到内部 flat
        film_engine._FILM_LUT_CACHE.clear()
        flat = film_engine.film_lut(p, 1.0, 0.0)
        for tag, fn in (("A_nearest", lookup_nearest), ("B_trilinear", lookup_trilinear), ("C_dither", lookup_dither)):
            ms = bench(fn, lin, flat)
            print(f"{sid} {tag:12s} {ms:7.2f} ms/Mpx")
        # 成片：monkeypatch 后走完整 render_lut（含颗粒），再取列指标
        for tag, fn in (("A_nearest", lookup_nearest), ("B_trilinear", lookup_trilinear), ("C_dither", lookup_dither)):
            film_engine._lookup = fn
            film_engine._FILM_LUT_CACHE.clear()
            o, _ = film_engine.render_lut(src, rec, st[sid])
            u, mx, longest = band_metric(o)
            print(f"  {tag:12s} uniq={u:3d} maxStep={mx} longestPlateau={longest}")
            Image.fromarray(o).save(os.path.join(OUT, f"sky_{sid}_{tag}.png"))
        film_engine._lookup = _orig_lookup
    # 放大裁剪拼一张（取中部 240x300 -> x2）
    ims = [Image.open(os.path.join(OUT, f"sky_jp_fresh_{t}.png")) for t in ("A_nearest", "B_trilinear", "C_dither")]
    crops = [im.crop((0, 300, 240, 600)).resize((480, 600), Image.NEAREST) for im in ims]
    sheet = Image.new("RGB", (480 * 3 + 4 * 4, 600 + 8), (20, 20, 20))
    x = 4
    for c in crops:
        sheet.paste(c, (x, 4)); x += 484
    sheet.save(os.path.join(OUT, "crop_compare.png"))
    print("\nDONE ->", OUT)


if __name__ == "__main__":
    main()
