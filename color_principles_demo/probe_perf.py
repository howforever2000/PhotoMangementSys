"""选型：对比 (1) 现状 nearest-97 (2) trilinear-97 (3) trilinear-33 源表 (4) dither，
在「与 exact 的误差」和「吞吐 ms/Mpx」上权衡，并测 12MP 绝对耗时。"""
import os
import sys
import time

import numpy as np

ROOT = r"C:\Users\Admin\Documents\Projects\PhotoMangementSys"
sys.path.insert(0, os.path.join(ROOT, "python"))
from ai_studio import film_engine, film_styles  # noqa: E402

D = film_engine._FILM_DENSE_N
CH = 320_000


def _tri_flat(lin, flat, d):
    d2 = d * d
    scale = np.float32(d - 1)
    shape = lin.shape
    px = lin.reshape(-1, 3)
    out = np.empty((px.shape[0], 3), np.float32)
    for i in range(0, px.shape[0], CH):
        blk = px[i:i + CH]
        f = np.sqrt(np.clip(blk, 0.0, 1.0)) * scale
        i0 = np.floor(f).astype(np.int32)
        i1 = np.minimum(i0 + 1, d - 1); i0 = np.clip(i0, 0, d - 1)
        t = (f - i0).astype(np.float32)
        r0, g0, b0 = i0[:, 0], i0[:, 1], i0[:, 2]
        r1, g1, b1 = i1[:, 0], i1[:, 1], i1[:, 2]
        tr, tg, tb = t[:, 0:1], t[:, 1:2], t[:, 2:3]

        def gt(r, gg, b):
            return flat[r * d2 + gg * d + b]
        c00 = gt(r0, g0, b0) * (1 - tr) + gt(r1, g0, b0) * tr
        c10 = gt(r0, g1, b0) * (1 - tr) + gt(r1, g1, b0) * tr
        c01 = gt(r0, g0, b1) * (1 - tr) + gt(r1, g0, b1) * tr
        c11 = gt(r0, g1, b1) * (1 - tr) + gt(r1, g1, b1) * tr
        out[i:i + CH] = (c00 * (1 - tg) + c10 * tg) * (1 - tb) + (c01 * (1 - tg) + c11 * tg) * tb
    return out.reshape(shape)


def _tri_33(lin, tab, n=33):
    # tab shape (n,n,n,3)
    d2 = n * n
    flat = tab.reshape(-1, 3)
    return _tri_flat(lin, flat, n)


def _nearest(lin, flat):
    return film_engine._lookup(lin, flat)


def _dither(lin, flat):
    d = D; d2 = d * d; scale = np.float32(d - 1)
    f = np.sqrt(np.clip(lin, 0.0, 1.0)) * scale
    rng = np.random.default_rng(7)
    dth = rng.random(f.shape, np.float32) - 0.5
    idx = np.clip(np.floor(f + dth + 0.5), 0, d - 1).astype(np.int32)
    return np.take(flat, idx[..., 0] * d2 + idx[..., 1] * d + idx[..., 2], axis=0)


def main():
    sid = "jp_fresh"
    rec = film_styles.RECIPES[sid]
    src = np.clip(np.random.default_rng(0).integers(0, 256, (600, 800, 3)), 0, 255).astype(np.uint8)
    st = film_engine.analyze(src)
    p = film_engine.adapt_params(rec, st["features"], st.get("palette"))
    film_engine._FILM_LUT_CACHE.clear()
    flat = film_engine.film_lut(p, 1.0, 0.0)
    tab33 = film_engine._bake_film_lut(p, 1.0, 0.0)

    lin = film_engine.decode_u8(src)
    # 精度（对 exact 链；用 _pointwise_chain 作参照并在 8bit 下比较）
    y_exact = film_engine._pointwise_chain(np.clip(lin, 0, 1), p, 1.0, film_engine.curve_tables(p), None)
    exact8 = np.clip(y_exact * 255 + 0.5, 0, 255).astype(np.int16)

    cands = {
        "nearest95": lambda l: _nearest(l, flat),
        "tri97": lambda l: _tri_flat(l, flat, D),
        "tri33": lambda l: _tri_33(l, tab33, 33),
        "dither": lambda l: _dither(l, flat),
    }
    print(f"{'method':10s} {'meanErr':>8s} {'p99Err':>7s} {'ms/Mpx':>8s}")
    big = film_engine.decode_u8(np.random.default_rng(1).integers(0, 256, (3000, 4000, 3)).astype(np.uint8))
    for name, fn in cands.items():
        y = fn(lin)
        o8 = np.clip(y * 255 + 0.5, 0, 255).astype(np.int16)
        dd = np.abs(o8 - exact8)
        fn(lin); t0 = time.perf_counter()
        for _ in range(5):
            fn(lin)
        ms_mpx = (time.perf_counter() - t0) / 5 / (lin.shape[0] * lin.shape[1] / 1e6) * 1000
        print(f"{name:10s} {dd.mean():8.2f} {np.percentile(dd,99):7.1f} {ms_mpx:8.1f}")
    # 12MP 绝对耗时（仅 tri 与 nearest）
    print("\n12MP(3000x4000) 绝对耗时：")
    for name in ("nearest95", "tri33", "tri97", "dither"):
        fn = cands[name]
        fn(big); t0 = time.perf_counter(); fn(big); dt = time.perf_counter() - t0
        print(f"  {name:10s} {dt*1000:8.0f} ms ({dt/(big.shape[0]*big.shape[1]/1e6)*1000:.1f} ms/Mpx)")


if __name__ == "__main__":
    main()
