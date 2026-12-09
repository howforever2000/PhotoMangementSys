"""胶片引擎与风格目录的回归测试（纯 numpy，秒级）。

覆盖的是「改代码时最容易踩坏」的四条契约：
  1. 老 id 默认仍走 LUT（重合时保留老的），且 LUT 路径逐位不变；
  2. 新 id 没有 .cube，选它自动切 film；显式 engine=lut 必须报错；
  3. 参数化输出高光截断 ≤0.5%（方案 v2 的硬门槛）；
  4. 强度连续性：look=1.0 与旧配方一致，strength=0 回到原图。
"""
from __future__ import annotations

import os
import sys
import unittest

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_studio import config, film_engine, film_render, film_styles, lutcube  # noqa: E402


def synth() -> np.ndarray:
    """构造一张同时含高光、阴影、蓝天与暖色的测试图（512×384）。"""
    h, w = 384, 512
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    r = 0.55 + 0.45 * np.sin(xx / 37.0)
    g = 0.50 + 0.35 * np.sin(yy / 29.0 + 1.1)
    b = 0.90 - 0.25 * (yy / h)
    img = np.stack([r, g, b], axis=-1)
    img[: h // 3, :, 2] = 1.0            # 顶部强光
    img[h // 2:, : h // 3, 0] = 0.95     # 左下暖块
    img[h // 2:, h // 2:, :] *= 0.08     # 右下极暗
    return np.clip(img * 255.0 + 0.5, 0, 255).astype(np.uint8)


class TestStyleCatalog(unittest.TestCase):
    def test_old_ids_keep_lut_engine(self):
        for sid in ("provia", "velvia", "classic_chrome", "classic_neg", "eterna"):
            eng, _ = film_styles.resolve(sid, "auto")
            self.assertEqual(eng, "lut", f"{sid} 默认引擎必须仍是 lut（老行为逐位不变）")

    def test_new_ids_are_film_only(self):
        for sid in film_styles.NEW_STYLES:
            self.assertFalse(film_styles.has_lut(sid), f"{sid} 不该有 .cube")
            eng, recipe = film_styles.resolve(sid, "auto")
            self.assertEqual(eng, "film")
            self.assertIn("gamma", recipe)

    def test_new_ids_all_declare_adaptive_keys(self):
        """新版 5 套必须同时声明肤色保护 / 场景收敛 / 曝光归一力度 —— 少了就是「不自适应」。"""
        for sid in film_styles.NEW_STYLES:
            r = film_styles.RECIPES[sid]
            self.assertGreater(r.get("skin_protect", 0.0), 0.3, f"{sid} 缺肤色保护")
            self.assertGreater(r.get("color_look", 0.0), 0.0, f"{sid} 缺场景收敛")
            self.assertLess(r.get("exp_norm", 0.8), 0.8, f"{sid} 曝光归一不该用老口径")

    def test_legacy_ids_still_executable(self):
        """老 id 一个都不能删：历史产物名与老配方里写死了它们。"""
        for sid in film_styles.LEGACY_STYLES:
            self.assertIn(sid, film_styles.RECIPES, f"老风格 {sid} 的配方被删了")
            eng, _ = film_styles.resolve(sid, "auto")
            self.assertIn(eng, ("lut", "film"))

    def test_lut_engine_on_new_style_raises(self):
        with self.assertRaises(ValueError):
            film_styles.resolve("provia_base", "lut")

    def test_default_style_is_new_baseline(self):
        eng, recipe = film_styles.resolve("", "auto")
        self.assertEqual(eng, "film")
        self.assertEqual(recipe["name"], film_styles.RECIPES["provia_base"]["name"])

    def test_catalog_new_first_legacy_flagged(self):
        cat = film_styles.catalog()
        ids = [c["id"] for c in cat]
        n = len(film_styles.NEW_STYLES)
        self.assertEqual(ids[:n], list(film_styles.NEW_STYLES))
        self.assertTrue(all(c["new"] and not c["legacy"] for c in cat[:n]))
        self.assertTrue(all(c["legacy"] for c in cat[n:]))
        self.assertIn("kodak_2383", ids, "老版 2383 必须仍在清单里（兼容）")
        self.assertTrue(all(c["hasLut"] for c in cat if c["engine"] == "lut"))


class TestLutPathUnchanged(unittest.TestCase):
    def test_lut_branch_matches_apply_cube(self):
        rgb = synth()
        out, meta = film_render.apply(
            rgb, {"lut": "provia", "engine": "lut", "strength": 1.0},
            lut_file_path=config.lut_path("provia.cube"),
        )
        ref = lutcube.apply_cube(rgb, config.lut_path("provia.cube"), strength=1.0)
        self.assertEqual(meta["engine"], "lut")
        self.assertTrue(np.array_equal(out, ref))


class TestFilmOutput(unittest.TestCase):
    def test_clip_budget(self):
        rgb = synth()
        for sid in film_styles.NEW_STYLES + ("kodak_2383", "provia"):
            out, meta = film_render.apply(rgb, {"style": sid, "engine": "film"})
            clip = float((out >= 254).any(axis=2).mean() * 100.0)
            self.assertEqual(meta["engine"], "film")
            self.assertLessEqual(clip, 0.5, f"{sid} 高光截断 {clip:.2f}% 超门槛")

    def test_strength_zero_returns_source(self):
        rgb = synth()
        out, _ = film_render.apply(rgb, {"style": "portra400", "strength": 0.0})
        self.assertLessEqual(int(np.abs(out.astype(np.int16) - rgb.astype(np.int16)).max()), 1)

    def test_grade_only_on_film(self):
        rgb = synth()
        base, _ = film_render.apply(rgb, {"style": "kodak_2383"})
        graded, _ = film_render.apply(
            rgb, {"style": "kodak_2383", "grade": "teal_orange", "grade_strength": 1.0})
        diff = np.abs(graded.astype(np.int16) - base.astype(np.int16)).mean()
        self.assertGreater(diff, 0.5, "后调层没有生效")

    def test_look_is_continuous(self):
        rgb = synth()
        o1, _ = film_render.apply(rgb, {"style": "velvia", "engine": "film", "look": 1.0})
        o2, _ = film_render.apply(rgb, {"style": "velvia", "engine": "film", "look": 1.4})
        self.assertEqual(o1.shape, o2.shape)
        self.assertGreater(np.abs(o2.astype(np.int16) - o1.astype(np.int16)).mean(), 1.0)


class TestAdaptiveContract(unittest.TestCase):
    """新版 4 套的三条硬约束：脸不变色、无色照片不硬塞颜色、不替用户重新曝光。"""

    @staticmethod
    def _portrait(h: int = 384, w: int = 512) -> np.ndarray:
        """一块肤色（YCbCr 落在肤色域内）+ 一块蓝天 + 一块绿地的合成图。"""
        img = np.zeros((h, w, 3), dtype=np.float32)
        img[:, :] = [0.55, 0.62, 0.80]              # 蓝天底
        img[h // 2:, : w // 2] = [0.82, 0.62, 0.50]  # 左下肤色块
        img[h // 2:, w // 2:] = [0.35, 0.58, 0.28]  # 右下草地
        img += np.random.default_rng(3).normal(0.0, 0.01, img.shape)
        return np.clip(img * 255.0 + 0.5, 0, 255).astype(np.uint8)

    @staticmethod
    def _lab(rgb_u8: np.ndarray) -> np.ndarray:
        return film_engine._rgb01_to_lab(rgb_u8.astype(np.float32) / 255.0)

    def _skin_region(self, rgb: np.ndarray) -> np.ndarray:
        m = film_engine._skin_mask_from(rgb.astype(np.float32) / 255.0)
        return m > 0.5

    def test_skin_chroma_and_hue_are_preserved(self):
        """脸的彩度比应接近 1、色相偏移应 < 4°（旧实现是在脸上减饱和，2383 实测 0.818）。"""
        src = self._portrait()
        m = self._skin_region(src)
        self.assertGreater(int(m.sum()), 500, "合成图里没认出肤色块，测试无意义")
        l0 = self._lab(src)
        for sid in film_styles.NEW_STYLES:
            out, _ = film_render.apply(src, {"style": sid, "strength": 1.0})
            l1 = self._lab(out)
            c0 = np.hypot(l0[..., 1], l0[..., 2])[m]
            c1 = np.hypot(l1[..., 1], l1[..., 2])[m]
            h0 = np.degrees(np.arctan2(l0[..., 2], l0[..., 1]))[m]
            h1 = np.degrees(np.arctan2(l1[..., 2], l1[..., 1]))[m]
            ratio = float((c1 / np.maximum(c0, 1e-3)).mean())
            dh = float(np.abs((h1 - h0 + 180.0) % 360.0 - 180.0).mean())
            self.assertGreater(ratio, 0.92, f"{sid} 脸被减饱和到 {ratio:.3f}")
            self.assertLess(ratio, 1.12, f"{sid} 脸被加饱和到 {ratio:.3f}")
            self.assertLess(dh, 4.0, f"{sid} 脸色相偏了 {dh:.2f}°")

    def test_skin_is_protected_more_than_the_rest(self):
        """同一张图上，脸的色度变化必须明显小于非脸区域 —— 证明蒙版真的在起作用。"""
        src = self._portrait()
        m = self._skin_region(src)
        l0 = self._lab(src)
        out, _ = film_render.apply(src, {"style": "teal_orange", "strength": 1.0})
        l1 = self._lab(out)
        dab = np.hypot(l0[..., 1] - l1[..., 1], l0[..., 2] - l1[..., 2])
        self.assertLess(float(dab[m].mean()), float(dab[~m].mean()) * 0.6,
                        "脸的色度变化没有明显小于背景，蒙版没生效")

    def test_near_monochrome_photo_gets_no_colour(self):
        """近乎无色的照片不该被青橙硬塞颜色（color_look 场景收敛）。"""
        rng = np.random.default_rng(11)
        g = np.clip(0.45 + 0.25 * rng.normal(0, 1, (256, 320)), 0.02, 0.98)
        src = np.clip(np.stack([g, g, g], axis=-1) * 255.0, 0, 255).astype(np.uint8)
        for sid in film_styles.NEW_STYLES:
            out, _ = film_render.apply(src, {"style": sid, "strength": 1.0})
            x = out.astype(np.float32)
            spread = float((x.max(axis=2) - x.min(axis=2)).mean())
            self.assertLess(spread, 6.0, f"{sid} 给黑白照片塞了颜色（通道差 {spread:.1f}）")

    def test_bright_photo_is_not_pulled_dark(self):
        """曝光归一力度降低后，明亮照片的亮度中位数不该被大幅压暗（老口径实测 -10.7 级）。"""
        src = self._portrait()
        y0 = float(np.median(src.astype(np.float32) @ film_engine.LUMA))
        for sid in film_styles.NEW_STYLES:
            out, _ = film_render.apply(src, {"style": sid, "strength": 1.0})
            y1 = float(np.median(out.astype(np.float32) @ film_engine.LUMA))
            self.assertLess(abs(y1 - y0), 0.06 * 255.0,
                            f"{sid} 亮度中位数漂移 {y1 - y0:+.1f} 级")

    def test_look_and_strength_still_continuous(self):
        src = self._portrait()
        o1, _ = film_render.apply(src, {"style": "teal_orange", "look": 1.0})
        o2, _ = film_render.apply(src, {"style": "teal_orange", "look": 1.4})
        self.assertGreater(np.abs(o2.astype(np.int16) - o1.astype(np.int16)).mean(), 0.8)
        o0, _ = film_render.apply(src, {"style": "teal_orange", "strength": 0.0})
        self.assertLessEqual(int(np.abs(o0.astype(np.int16) - src.astype(np.int16)).max()), 1)


class TestColorPrinciples(unittest.TestCase):
    """色彩四原理（2026-12-09）：主色保留 / 互补去灰 / 分层 tone_shading。

    只锁「接线正确 + 不破坏既有契约」，具体数值（主色区更艳、互补区更淡）由视觉对比图验收。
    """

    def test_new_recipes_declare_principles(self):
        for sid in film_styles.NEW_STYLES:
            r = film_styles.RECIPES[sid]
            self.assertGreater(r.get("primary_keep", 0.0), 0.0, f"{sid} 缺主色保留")
            self.assertGreater(r.get("complement", 0.0), 0.0, f"{sid} 缺互补去灰")
            ts = r.get("tone_shading")
            self.assertIsInstance(ts, dict, f"{sid} 缺 tone_shading")
            for band in ("shadow", "mid", "high"):
                self.assertIn(band, ts, f"{sid} tone_shading 缺 {band}")
                self.assertEqual(len(ts[band]), 2, f"{sid} {band} 应为 (dh, ds)")

    def test_palette_detects_hues_on_colour_and_none_on_gray(self):
        st = film_engine.analyze(synth())
        self.assertTrue(st["palette"]["hues"], "彩色图没检测出主色")
        self.assertEqual(len(st["palette"]["hues"]), len(st["palette"]["weights"]))
        g = np.clip(0.45 + 0.2 * np.random.default_rng(2).normal(0, 1, (128, 128)), 0.02, 0.98)
        gray = np.clip(np.stack([g, g, g], -1) * 255.0, 0, 255).astype(np.uint8)
        self.assertEqual(film_engine.analyze(gray)["palette"]["hues"], [], "黑白图不该有主色")

    def test_tone_shading_wiring_changes_output(self):
        src = synth()
        stats = film_engine.analyze(src)
        base = dict(film_styles.RECIPES["teal_orange"])
        a, _ = film_engine.render(src, base, stats, seed=0)
        zero = dict(base)
        zero["tone_shading"] = {"shadow": (0.0, 0.0), "mid": (0.0, 0.0), "high": (0.0, 0.0)}
        film_engine._FILM_LUT_CACHE.clear()
        b, _ = film_engine.render(src, zero, stats, seed=0)
        self.assertFalse(np.array_equal(a, b), "tone_shading 没有生效")


class TestColorRoundTrip(unittest.TestCase):
    def test_srgb_tables(self):
        x = np.linspace(0.02, 0.98, 9, dtype=np.float32)
        self.assertLess(float(np.abs(film_engine.srgb_decode(film_engine.srgb_encode(x)) - x).max()),
                        1e-3)

    def test_lab_round_trip(self):
        rgb = synth()[:32, :32].astype(np.float32) / 255.0
        back = film_engine._lab_to_rgb01(film_engine._rgb01_to_lab(rgb))
        self.assertLess(float(np.abs(back - rgb).max()), 1e-3)


if __name__ == "__main__":
    unittest.main()
