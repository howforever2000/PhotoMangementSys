"""`film_engine.render_lut`（3D LUT 查表路径）的契约测试。

基准是 `render()`（逐阶段直算）。两条路径是**不同的近似**而不是同一算法的快慢版：
旧路径在半分辨率上算彩度再放大，新路径是点函数查表，所以暗部噪声区域会差几级。
这里锁的是「不能漂成另一个风格」，不是「逐位相等」。
"""
from __future__ import annotations

import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_studio import film_engine, film_render, film_styles  # noqa: E402


def synth(seed: int = 3, h: int = 240, w: int = 320, noise: float = 0.02) -> np.ndarray:
    """近似真实照片的测试图：平滑色块 + 少量噪声。

    `noise` 刻意压到 0.02 —— 旧路径在半分辨率上算彩度，相当于把 4 个像素的
    色度噪声平均掉；新路径是点函数，逐像素保留。噪声越大两条路径差得越远
    （0.10 时均值误差 3.45，真实照片 0.5~0.8）。这个性质由
    `test_gap_widens_with_noise` 单独锁住，别拿它当回归。
    """
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    base = np.stack([
        0.55 + 0.35 * np.sin(xx / 37.0) + noise * rng.normal(0, 1, (h, w)),
        0.50 + 0.30 * np.cos(yy / 29.0) + noise * rng.normal(0, 1, (h, w)),
        0.45 + 0.30 * np.sin((xx + yy) / 53.0) + noise * rng.normal(0, 1, (h, w)),
    ], axis=-1)
    return np.clip(base * 255.0, 0, 255).astype(np.uint8)


def portrait() -> np.ndarray:
    """带一块肤色的合成图，用来验证肤色蒙版分支真的被走到。"""
    img = synth(seed=9).copy()
    img[60:150, 80:200] = np.array([226, 172, 142], dtype=np.uint8)
    return img


class TestLutPath(unittest.TestCase):
    def setUp(self):
        film_engine._FILM_LUT_CACHE.clear()

    def test_matches_exact_path_within_tolerance(self):
        """两条路径是**不同的近似**，锁的是「别漂成另一个风格」。

        合成图上的实测值（真实照片更低，见 lab/adaptive_film/lut_ab）：
          mean 0.82~1.56   p99 4~9
        阈值留了余量但仍能抓到真退化：当初按线性光均匀分格时暗部 p99 冲到 9、
        死黑涨到 0.276%，那种量级的回归会被 `test_shadow_precision_survives` 抓住。
        """
        src = synth()
        stats = film_engine.analyze(src)
        for sid in film_styles.NEW_STYLES:
            recipe = film_styles.RECIPES[sid]
            a, _ = film_engine.render(src, recipe, stats, seed=0)
            b, _ = film_engine.render_lut(src, recipe, stats, seed=0)
            d = np.abs(a.astype(np.int16) - b.astype(np.int16))
            self.assertLess(float(d.mean()), 2.0, f"{sid} 均值误差 {d.mean():.2f} 太大")
            self.assertLess(float(np.percentile(d, 99)), 12.0,
                            f"{sid} p99 误差 {np.percentile(d, 99):.0f} 太大")

    def test_shadow_precision_survives(self):
        """暗部不能因为查表而塌掉。

        按线性光均匀分格时第一格就已经是显示域 0.19，暗部几乎没有分辨率 ——
        死黑从 0.008% 涨到 0.276%。u=sqrt(lin) 展开后回到 0.006%。这条断言就是
        防止有人把 `_bake_film_lut` 的网格域改回线性光。
        """
        src = synth(noise=0.0)
        # 压一批真暗的像素进去，保证死黑率有量可测
        src[:40] = (src[:40].astype(np.float32) * 0.04).astype(np.uint8)
        stats = film_engine.analyze(src)
        recipe = film_styles.RECIPES["provia_base"]
        exact, _ = film_engine.render(src, recipe, stats, seed=0)
        fast, _ = film_engine.render_lut(src, recipe, stats, seed=0)
        crush_exact = float((exact.max(axis=2) <= 2).mean() * 100.0)
        crush_fast = float((fast.max(axis=2) <= 2).mean() * 100.0)
        self.assertLess(abs(crush_fast - crush_exact), 0.15,
                        f"LUT 路径死黑 {crush_fast:.3f}% vs 精确 {crush_exact:.3f}%")

    def test_densify_matches_reference_trilinear(self):
        """可分离三线性必须与朴素 8-gather 逐位等价（容差内）。"""
        n, d = 9, 17
        rng = np.random.default_rng(5)
        lut = rng.random((n, n, n, 3), dtype=np.float32)
        got = film_engine._densify(lut, n, d)

        line = np.linspace(0.0, n - 1, d)
        i0 = np.clip(np.floor(line), 0, n - 1).astype(np.int32)
        i1 = np.minimum(i0 + 1, n - 1)
        f = line - i0
        ref = np.empty((d, d, d, 3), dtype=np.float64)
        for a in range(d):
            for b in range(d):
                for c in range(d):
                    acc = np.zeros(3)
                    for da, ia in ((0, i0[a]), (1, i1[a])):
                        for db, ib in ((0, i0[b]), (1, i1[b])):
                            for dc, ic in ((0, i0[c]), (1, i1[c])):
                                w = ((f[a] if da else 1 - f[a]) *
                                     (f[b] if db else 1 - f[b]) *
                                     (f[c] if dc else 1 - f[c]))
                                acc += w * lut[ia, ib, ic]
                    ref[a, b, c] = acc
        np.testing.assert_allclose(got, ref.reshape(-1, 3).astype(np.float32), atol=2e-3)

    def test_lookup_is_chunk_invariant(self):
        """`_lookup` 分块结果必须与整块一次查表逐位相同。

        肤色子集是 (N,1,3) 窄数组，分块曾经按行数算，退化成每块 96 个像素；
        改成按像素数后仍要保证不引入错位。
        """
        d = film_engine._FILM_DENSE_N
        rng = np.random.default_rng(11)
        flat = rng.random((d ** 3, 3), dtype=np.float32)
        lin = rng.random((40, 40, 3), dtype=np.float32)
        whole = film_engine._lookup(lin, flat)
        self.assertEqual(whole.shape, lin.shape)
        # 手动拆成与生产分块不同的两半，逐位比对
        n = lin.shape[0] * lin.shape[1]
        half = lin.reshape(-1, 3)
        a = film_engine._lookup(half[:n // 3].reshape(-1, 1, 3), flat)
        b = film_engine._lookup(half[n // 3:].reshape(-1, 1, 3), flat)
        joined = np.concatenate([a.reshape(-1, 3), b.reshape(-1, 3)], axis=0)
        np.testing.assert_array_equal(whole.reshape(-1, 3), joined)

    def test_dither_breaks_lut_banding(self):
        """平滑渐变经查表必须抖动破碎色阶（防「天空分层」回归）。

        稠密表只有 97 级，纯最近邻会把窄色域渐变压成 ~60 级台阶；启用坐标抖动后
        同列不同行会在相邻表项间交替，唯一值显著增多、长平台被打散。
        """
        h, w = 480, 48
        t = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
        top = np.array([150, 185, 232], np.float32)
        bot = np.array([214, 208, 196], np.float32)
        row = top * (1.0 - t) + bot * t
        src = np.clip(np.repeat(row[:, None, :], w, axis=1) + 0.5, 0, 255).astype(np.uint8)
        rec = film_styles.RECIPES["jp_fresh"]
        st = film_engine.analyze(src)
        p = film_engine.adapt_params(rec, st["features"], st.get("palette"))
        flat = film_engine.film_lut(p, 1.0, 0.0)
        lin = film_engine.decode_u8(src)

        def uniq(arr):
            col = arr[:, w // 2, :].astype(np.float64)
            return len({tuple(np.round(c, 6)) for c in col})

        plain = uniq(film_engine._lookup(lin, flat))
        dith = uniq(film_engine._lookup(lin, flat, dither_w=w))
        self.assertGreater(dith, plain * 1.5,
                           f"抖动没生效：纯最近邻 {plain} 级，抖动后仅 {dith} 级")

    def test_gap_widens_with_noise(self):
        """噪声越大、旧路径的半分辨率平均越占便宜，两条路径差得越远。

        这不是回归，是两条近似路径的固有性质。锁住它是为了以后有人「优化」
        查表路径时能看见代价在哪。
        """
        stats_c, stats_n = None, None
        clean, noisy = synth(noise=0.0), synth(noise=0.10)
        recipe = film_styles.RECIPES["provia_base"]

        def gap(img):
            st = film_engine.analyze(img)
            film_engine._FILM_LUT_CACHE.clear()
            a, _ = film_engine.render(img, recipe, st, seed=0)
            b, _ = film_engine.render_lut(img, recipe, st, seed=0)
            return float(np.abs(a.astype(np.int16) - b.astype(np.int16)).mean())

        self.assertGreater(gap(noisy), gap(clean) * 2.0,
                           "噪声图的差距应该明显大于干净图")

    def test_skin_branch_is_exercised(self):
        """没有肤色像素时第二张表不该被查到 —— 否则等于全图查两次。"""
        src = portrait()
        stats = film_engine.analyze(src)
        recipe = film_styles.RECIPES["portra400"]
        out, _ = film_engine.render_lut(src, recipe, stats, seed=0)
        self.assertEqual(out.shape, src.shape)
        # 同一张图关掉肤色保护，结果必须不同（否则蒙版分支是死代码）
        r0 = dict(recipe)
        r0["skin_protect"] = 0.0
        film_engine._FILM_LUT_CACHE.clear()
        out0, _ = film_engine.render_lut(src, r0, stats, seed=0)
        self.assertFalse(np.array_equal(out, out0), "肤色保护分支没起作用")

    def test_lut_is_cached_across_photos(self):
        src = synth()
        stats = film_engine.analyze(src)
        recipe = film_styles.RECIPES["provia_base"]
        film_engine.render_lut(src, recipe, stats, seed=0)
        n1 = len(film_engine._FILM_LUT_CACHE)
        film_engine.render_lut(src, recipe, stats, seed=0)
        self.assertEqual(len(film_engine._FILM_LUT_CACHE), n1, "同参数不该重复建表")
        self.assertGreaterEqual(n1, 1)

    def test_lut_key_tracks_param_changes(self):
        src = synth()
        stats = film_engine.analyze(src)
        base = film_styles.RECIPES["provia_base"]
        a, _ = film_engine.render_lut(src, base, stats, seed=0)
        other = dict(base)
        other["sat"] = float(base["sat"]) * 1.2
        film_engine._FILM_LUT_CACHE.clear()
        b, _ = film_engine.render_lut(src, other, stats, seed=0)
        self.assertFalse(np.array_equal(a, b), "改参数后还在用旧表")

    def test_clip_budget_holds_on_lut_path(self):
        src = synth()
        stats = film_engine.analyze(src)
        for sid in film_styles.NEW_STYLES:
            out, _ = film_engine.render_lut(src, film_styles.RECIPES[sid], stats, seed=0)
            clip = float((out >= 254).any(axis=2).mean() * 100.0)
            self.assertLessEqual(clip, 0.5, f"{sid} LUT 路径高光截断 {clip:.2f}%")

    def test_film_array_default_is_lut_path(self):
        src = synth()
        stats = film_engine.analyze(src)
        recipe = film_styles.RECIPES["provia_base"]
        fast = film_render.film_array(src, recipe, stats, seed=0)
        exact = film_render.film_array(src, recipe, stats, seed=0, exact=True)
        self.assertFalse(np.array_equal(fast, exact), "默认路径与 exact 路径不该逐位相同")
        d = np.abs(fast.astype(np.int16) - exact.astype(np.int16))
        self.assertLess(float(d.mean()), 2.0)


if __name__ == "__main__":
    unittest.main()
