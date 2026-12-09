"""复现/定位天空分层：平滑渐变经过 render_lut（最近邻查 97³ 表）与 render（逐像素直算）的差异。
若 render_lut 的「输出色阶数」远少于 render，且相邻行跳变出现平台（run>1），即证明分层来自
3D LUT 最近邻查表的量化（97 级），而非参数或 8bit 输出本身。
"""
import os
import sys

import numpy as np
from PIL import Image

ROOT = r"C:\Users\Admin\Documents\Projects\PhotoMangementSys"
sys.path.insert(0, os.path.join(ROOT, "python"))
from ai_studio import film_engine, film_styles  # noqa: E402

OUT = os.path.join(os.environ.get("TEMP", "."), "color_banding_out")
os.makedirs(OUT, exist_ok=True)


def sky_gradient(h=720, w=240):
    """垂直平滑天空渐变（sRGB 0~255）：上=淡蓝，下=暖白，逐行常色，模拟真实天空。"""
    t = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    top = np.array([150, 185, 232], np.float32)
    bot = np.array([214, 208, 196], np.float32)
    row = top[None, :] * (1 - t) + bot[None, :] * t
    return np.clip(np.repeat(row[:, None, :], w, axis=1) + 0.5, 0, 255).astype(np.uint8)


def band_metric(img):
    """取中间列，按行比较输出：unique 色数 / 相邻行最大跳变 / 平均连续平台长度。"""
    col = img[:, img.shape[1] // 2, :].astype(np.int16)  # (h,3)
    dif = np.abs(np.diff(col, axis=0)).max(axis=1)
    same = (dif == 0)
    # 最长连续平台
    runs, cur = [], 0
    for s in same:
        if s:
            cur += 1
        elif cur:
            runs.append(cur); cur = 0
    if cur:
        runs.append(cur)
    uniq = len({tuple(c) for c in col})
    return uniq, int(dif.max()), float(dif.mean()), (max(runs) if runs else 0), len(runs)


def main():
    src = sky_gradient()
    Image.fromarray(src).save(os.path.join(OUT, "sky_orig.png"))
    print(f"{'style':12s} {'path':10s} {'uniq色数':>8s} {'max跳变':>7s} {'均跳变':>7s} {'最长平台':>7s} {'平台段数':>7s}")
    for sid in ("jp_fresh", "teal_orange", "cc_chrome"):
        rec = film_styles.RECIPES[sid]
        st = film_engine.analyze(src)
        film_engine._FILM_LUT_CACHE.clear()
        lut, _ = film_engine.render_lut(src, rec, st)
        ex, _ = film_engine.render(src, rec, st)
        for tag, o in (("render_lut", lut), ("render_exact", ex)):
            u, mx, av, longest, nrun = band_metric(o)
            print(f"{sid:12s} {tag:10s} {u:8d} {mx:7d} {av:7.2f} {longest:7d} {nrun:7d}")
            Image.fromarray(o).save(os.path.join(OUT, f"sky_{sid}_{tag}.png"))
    print("\nDONE ->", OUT)


if __name__ == "__main__":
    main()
