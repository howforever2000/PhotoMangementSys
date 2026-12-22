"""自动调色颜色层次 / 影调带 / 人像蒙版单测（2026-12-21 分层优化）。

钉死的语义：
  1. 主色检测：按面积取 3~5 个主色；黑白/低饱和图返回空表（整层不启用）。
  2. 非主色降饱和、主色保持；互补色去灰；双主色和谐（互补恰好是另一主色）时不压。
  3. 影调带：高光降彩 / 暗部去杂 / 带内偏色修正只在带间明显不一致时才修。
  4. 人像蒙版：肤色向原图锚点回拉 + 自然偏白一点；非肤色像素逐字节不变；
     无肤色 / strength=0 原样返回；.cube 导出带「肤色保护写不进 LUT」提示。
  5. 仍是逐色纯函数（同一颜色同一输出）；strength=0 严格恒等。
"""
import os
import sys
import tempfile
import threading
import unittest

import numpy as np
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from ai_studio import autograde, schemas  # noqa: E402
from ai_studio.workflows import auto_grade as auto_grade_wf  # noqa: E402


def _lab_rgb(L, a, b):
    lab = np.array([[[L, a, b]]], dtype=np.float32)
    return autograde._lab_to_rgb_f(lab, clip_upper=True)


def _hue_c(L, C, hue):
    rad = np.radians(hue)
    return _lab_rgb(L, C * np.cos(rad), C * np.sin(rad))


def _lab_of(rgb01):
    lab = autograde._rgb_to_lab_f(np.asarray(rgb01, dtype=np.float32))
    C = float(np.hypot(lab[..., 1], lab[..., 2]).mean())
    h = float(np.degrees(np.arctan2(lab[..., 2].mean(), lab[..., 1].mean())))
    return float(lab[..., 0].mean()), C, h


def _neutral(**kw):
    base = dict(black=0.0, white=1.0, gamma=1.0, gain_r=1.0, gain_g=1.0, gain_b=1.0,
                saturation=1.0, vibrance=0.0, warmth=0.0)
    base.update(kw)
    return autograde.GradeStats(**base)


def _lab_blob(hue, C, L, n):
    rad = np.radians(hue)
    return np.stack([np.full(n, L, np.float32),
                     np.full(n, C * np.cos(rad), np.float32),
                     np.full(n, C * np.sin(rad), np.float32)], axis=-1)


class TestPaletteDetection(unittest.TestCase):
    def test_two_dominant_hues_by_area(self):
        lab = np.concatenate([
            _lab_blob(30.0, 40.0, 55.0, 6000),
            _lab_blob(200.0, 40.0, 50.0, 3000),
            _lab_blob(0.0, 0.0, 40.0, 1000),
        ]).reshape(100, 100, 3)
        pal = autograde._analyze_palette(lab)
        self.assertEqual(len(pal), 2)
        h0, cov0 = pal[0]
        h1, cov1 = pal[1]
        self.assertLess(float(autograde._hue_dist_deg(h0, 30.0)), 8.0)
        self.assertLess(float(autograde._hue_dist_deg(h1, 200.0)), 8.0)
        self.assertGreater(cov0, cov1, "必须按覆盖率（面积）降序")
        self.assertAlmostEqual(cov0, 0.667, delta=0.08)
        self.assertAlmostEqual(cov1, 0.333, delta=0.08)

    def test_color_wheel_returns_3_to_5_peaks(self):
        blobs = [_lab_blob(float(h), 40.0, 60.0, 100) for h in range(0, 360, 10)]
        lab = np.concatenate(blobs).reshape(20, 180, 3)
        pal = autograde._analyze_palette(lab)
        self.assertGreaterEqual(len(pal), 3)
        self.assertLessEqual(len(pal), autograde._PALETTE_MAX_PEAKS)
        for _h, cov in pal:
            self.assertGreaterEqual(cov, autograde._PALETTE_MIN_COVERAGE)

    def test_gray_returns_empty(self):
        lab = np.stack([np.full((60, 60), 50.0, np.float32),
                        np.zeros((60, 60), np.float32),
                        np.zeros((60, 60), np.float32)], axis=-1)
        self.assertEqual(autograde._analyze_palette(lab), ())

    def test_too_few_colored_pixels_returns_empty(self):
        lab = np.concatenate([
            _lab_blob(30.0, 40.0, 55.0, 20),
            _lab_blob(0.0, 0.0, 40.0, 9980),
        ]).reshape(100, 100, 3)
        self.assertEqual(autograde._analyze_palette(lab), ())


class TestChromaModulation(unittest.TestCase):
    def test_non_main_desaturated_main_kept(self):
        st = _neutral(palette=((30.0, 0.6),), pk=0.2)
        main = _hue_c(60.0, 30.0, 30.0)
        other = _hue_c(60.0, 30.0, 150.0)
        x = np.concatenate([main.reshape(1, 1, 3), other.reshape(1, 1, 3)], axis=0)
        out = autograde._grade_chroma(x, st)
        _, c_main0, _ = _lab_of(main)
        _, c_other0, _ = _lab_of(other)
        _, c_main1, _ = _lab_of(out[0:1])
        _, c_other1, _ = _lab_of(out[1:2])
        self.assertGreater(c_main1, c_main0 * 0.98, "主色必须保持")
        self.assertLess(c_other1, c_other0 * 0.90, "非主色必须降饱和")

    def test_complement_reduced_unless_dual_main(self):
        single = _neutral(palette=((30.0, 0.5),), cp=0.2)
        dual = _neutral(palette=((30.0, 0.5), (210.0, 0.5)), cp=0.2)
        probe = _hue_c(60.0, 30.0, 210.0)
        _, c0, _ = _lab_of(probe)
        o1 = autograde._grade_chroma(probe, single)
        o2 = autograde._grade_chroma(probe, dual)
        _, c1, _ = _lab_of(o1)
        _, c2, _ = _lab_of(o2)
        self.assertLess(c1, c0 * 0.92, "互补色必须被压（去灰）")
        self.assertGreater(c2, c1 * 1.05, "双主色和谐时互补色不压")

    def test_neutral_stats_returns_input_unchanged(self):
        x = _hue_c(60.0, 30.0, 150.0)
        st = _neutral()
        out = autograde._grade_chroma(x, st)
        self.assertIs(out, x)


class TestToneBands(unittest.TestCase):
    def test_high_desat_only_highlights(self):
        st = _neutral(high_desat=0.2)
        hi = _hue_c(80.0, 25.0, 260.0)
        mid = _hue_c(50.0, 25.0, 260.0)
        _, c_hi0, _ = _lab_of(hi)
        _, c_mid0, _ = _lab_of(mid)
        _, c_hi1, _ = _lab_of(autograde._grade_chroma(hi, st))
        _, c_mid1, _ = _lab_of(autograde._grade_chroma(mid, st))
        self.assertLess(c_hi1, c_hi0 * 0.92, "高光必须降彩")
        self.assertGreater(c_mid1, c_mid0 * 0.99, "中间调不得被高光降彩影响")

    def test_shadow_clean_only_shadows(self):
        st = _neutral(shadow_clean=0.2)
        dark = _hue_c(12.0, 20.0, 260.0)
        mid = _hue_c(50.0, 20.0, 260.0)
        _, c_d0, _ = _lab_of(dark)
        _, c_m0, _ = _lab_of(mid)
        _, c_d1, _ = _lab_of(autograde._grade_chroma(dark, st))
        _, c_m1, _ = _lab_of(autograde._grade_chroma(mid, st))
        self.assertLess(c_d1, c_d0 * 0.92, "暗部必须去杂")
        self.assertGreater(c_m1, c_m0 * 0.99, "中间调不得被暗部去杂影响")

    def test_analyze_bands_detects_shadow_cast(self):
        mid = np.tile(np.array([50.0, 5.0, 5.0], np.float32), (100, 1))
        sh = np.tile(np.array([20.0, 15.0, 5.0], np.float32), (50, 1))
        hi = np.tile(np.array([85.0, 5.0, 5.0], np.float32), (50, 1))
        lab = np.concatenate([mid, sh, hi]).reshape(10, 20, 3)
        sc, hc = autograde._analyze_bands(lab)
        self.assertAlmostEqual(sc[0], -2.5, places=3)
        self.assertAlmostEqual(sc[1], 0.0, places=3)
        self.assertAlmostEqual(hc[0], 0.0, places=3)
        self.assertAlmostEqual(hc[1], 0.0, places=3)

    def test_analyze_bands_ignores_small_diff(self):
        mid = np.tile(np.array([50.0, 5.0, 5.0], np.float32), (100, 1))
        sh = np.tile(np.array([20.0, 7.0, 5.0], np.float32), (50, 1))
        lab = np.concatenate([mid, sh]).reshape(10, 15, 3)
        sc, _hc = autograde._analyze_bands(lab)
        self.assertEqual(sc, (0.0, 0.0))

    def test_band_cast_applied_to_shadow_only(self):
        st = _neutral(shadow_cast=(-2.0, 0.0))
        dark = _hue_c(18.0, 8.0, 250.0)   # 色域内低彩度暗部（避免硬裁影响测量）
        mid = _hue_c(50.0, 25.0, 250.0)
        d0 = autograde._rgb_to_lab_f(dark)
        m0 = autograde._rgb_to_lab_f(mid)
        d1 = autograde._rgb_to_lab_f(autograde._grade_chroma(dark, st))
        m1 = autograde._rgb_to_lab_f(autograde._grade_chroma(mid, st))
        self.assertAlmostEqual(float((d1[..., 1] - d0[..., 1]).mean()), -2.0, delta=0.3)
        self.assertAlmostEqual(float((m1[..., 1] - m0[..., 1]).mean()), 0.0, delta=0.3)


def _portrait_scene(h=120, w=120):
    src = np.empty((h, w, 3), dtype=np.uint8)
    src[...] = (100, 120, 140)           # 冷灰背景（非肤色）
    src[30:90, 30:90] = (209, 158, 133)  # 肤色块
    return src


class TestPortraitMask(unittest.TestCase):
    def test_mask_none_for_gray(self):
        gray = np.full((60, 60, 3), 128, np.uint8)
        self.assertIsNone(autograde._skin_mask(gray))

    def test_strength_zero_returns_same_object(self):
        src = _portrait_scene()
        graded = np.clip(src.astype(np.int16) + 10, 0, 255).astype(np.uint8)
        self.assertIs(autograde.protect_portrait(src, graded, 0.0), graded)

    def test_no_skin_returns_same_object(self):
        src = np.full((60, 60, 3), 128, np.uint8)
        graded = src.copy()
        self.assertIs(autograde.protect_portrait(src, graded, 1.0), graded)

    def test_non_skin_pixels_byte_identical(self):
        src = _portrait_scene()
        mask = autograde._skin_mask(src)
        self.assertIsNotNone(mask)
        graded = np.clip(src.astype(np.float32) * 0.9 + 20.0, 0, 255).astype(np.uint8)
        out = autograde.protect_portrait(src, graded, 1.0)
        bg = mask <= 0.01
        self.assertGreater(int(bg.sum()), 1000)
        self.assertTrue(np.array_equal(out[bg], graded[bg]),
                        "非肤色像素必须逐字节保持不变")

    def test_skin_pulled_back_and_brightened(self):
        src = _portrait_scene()
        skin = src[50:70, 50:70]
        s_lab = autograde._rgb_to_lab_f(skin.astype(np.float32) / 255.0)
        Ls = float(s_lab[..., 0].mean())
        a_s = float(s_lab[..., 1].mean())
        b_s = float(s_lab[..., 2].mean())
        Cs = float(np.hypot(a_s, b_s))
        hs = float(np.degrees(np.arctan2(b_s, a_s)))
        # 人工「调坏」：彩度 ×1.5、色相 +20°，明度保持（便于单独验证提亮）
        Cg = Cs * 1.5
        hg = hs + 20.0
        g_lab = np.stack([
            np.full(s_lab[..., 0].shape, Ls, np.float32),
            np.full(s_lab[..., 0].shape, Cg * np.cos(np.radians(hg)), np.float32),
            np.full(s_lab[..., 0].shape, Cg * np.sin(np.radians(hg)), np.float32),
        ], axis=-1)
        bad = np.clip(autograde._lab_to_rgb_f(g_lab) * 255.0 + 0.5, 0, 255).astype(np.uint8)
        graded_full = src.copy()
        graded_full[50:70, 50:70] = bad
        out = autograde.protect_portrait(src, graded_full, 1.0)
        o_lab = autograde._rgb_to_lab_f(out[50:70, 50:70].astype(np.float32) / 255.0)
        Lo = float(o_lab[..., 0].mean())
        ao = float(o_lab[..., 1].mean())
        bo = float(o_lab[..., 2].mean())
        Co = float(np.hypot(ao, bo))
        ho = float(np.degrees(np.arctan2(bo, ao)))
        self.assertLess(abs(Co - Cs * 0.96), abs(Cg - Cs * 0.96) * 0.4,
                        "彩度必须回到源锚点（略收 4%）附近")
        h_target = hs + autograde._PORTRAIT_FAIR_HUE
        d_out = abs((ho - h_target + 180.0) % 360.0 - 180.0)
        d_in = abs((hg - h_target + 180.0) % 360.0 - 180.0)
        self.assertLess(d_out, d_in * 0.4, "色相必须回到源 + 1.2° 附近")
        self.assertGreater(Lo, Ls + 0.2, "中间调肤色应自然偏白一点")
        self.assertLess(Lo, Ls + autograde._PORTRAIT_FAIR_L + 0.3)

    def test_bright_skin_no_new_highlight_clipping(self):
        src = _portrait_scene()
        graded = src.copy()
        graded[30:90, 30:90] = (244, 218, 178)
        out = autograde.protect_portrait(src, graded, 1.0)
        self.assertEqual(float((out.max(axis=-1) >= 250).mean()), 0.0,
                         "亮肤色保护不得新增 250+ 近截断像素")

    def test_grade_portrait_flag(self):
        src = _portrait_scene()
        on, _stats, _lut = autograde.grade(src, style="vivid", strength=1.0)
        off, _, _ = autograde.grade(src, style="vivid", strength=1.0, portrait=False)
        self.assertFalse(np.array_equal(on, off), "人像蒙版必须改变肤色像素")
        gray = np.full((60, 60, 3), 128, np.uint8)
        a, _, _ = autograde.grade(gray, style="vivid", strength=1.0)
        b, _, _ = autograde.grade(gray, style="vivid", strength=1.0, portrait=False)
        self.assertTrue(np.array_equal(a, b), "无肤色时 portrait 开关不得改变结果")


class TestAnalyzeIntegration(unittest.TestCase):
    def _scene(self):
        h, w = 100, 120
        img = np.full((h, w, 3), 90, dtype=np.uint8)
        orange = np.clip(_hue_c(60.0, 35.0, 65.0)[0, 0] * 255.0 + 0.5, 0, 255).astype(np.uint8)
        blue = np.clip(_hue_c(45.0, 30.0, 250.0)[0, 0] * 255.0 + 0.5, 0, 255).astype(np.uint8)
        img[:60] = orange
        img[60:90] = blue
        return img

    def test_palette_and_meta_wired(self):
        img = self._scene()
        stats = autograde.analyze(img, style="natural", strength=1.0)
        self.assertGreaterEqual(len(stats.palette), 1)
        self.assertGreater(stats.pk, 0.0)
        self.assertGreater(stats.cp, 0.0)
        self.assertGreater(stats.high_desat, 0.0)
        meta = stats.as_meta()
        for key in ("palette", "pk", "cp", "highDesat", "shadowClean",
                    "shadowCast", "highCast"):
            self.assertIn(key, meta)
        self.assertLess(float(autograde._hue_dist_deg(meta["palette"][0][0], 65.0)), 25.0)

    def test_strength_zero_disables_layers(self):
        img = self._scene()
        stats = autograde.analyze(img, style="vivid", strength=0.0)
        self.assertEqual(stats.palette, ())
        self.assertEqual(stats.pk, 0.0)
        self.assertEqual(stats.cp, 0.0)
        self.assertEqual(stats.high_desat, 0.0)
        self.assertEqual(stats.shadow_clean, 0.0)
        self.assertEqual(stats.shadow_cast, (0.0, 0.0))
        self.assertEqual(stats.high_cast, (0.0, 0.0))
        self.assertEqual(stats.as_meta()["palette"], [])

    def test_eval_colors_still_per_color(self):
        stats = autograde.analyze(self._scene(), style="vivid", strength=1.0)
        col = np.array([[[173.0, 92.0, 61.0]] * 2] * 2, dtype=np.float32) / 255.0
        out = autograde.eval_colors(stats, col)
        self.assertTrue(np.allclose(out, out[0, 0][None, None, :]))


class TestCubeWarning(unittest.TestCase):
    def test_cube_export_warns_portrait_not_in_lut(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "skin.png")
            Image.fromarray(_portrait_scene()).save(p, "PNG")
            req = schemas.JobRequest(
                tool="auto_grade", paths=[p],
                outputDir=os.path.join(tmp, "out"),
                options={"exportCube": True, "clarity": 0},
            )
            res = auto_grade_wf.run(req, lambda *_: None, threading.Event())
            self.assertTrue(
                any("肤色" in w and ".cube" in w for w in res["warnings"]),
                f"缺少说明 .cube 不含肤色保护的 warning: {res['warnings']}",
            )


if __name__ == "__main__":
    unittest.main()
