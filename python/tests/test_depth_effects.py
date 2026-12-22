"""固定合成深度，独立检查光照与景深，不下载或加载推理模型。"""
import os
import sys
import unittest
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ai_studio import depth_effects as fx  # noqa: E402


def _gray(array):
    return Image.fromarray(array.astype(np.uint8)).convert("RGB")


class TestRelight(unittest.TestCase):
    def setUp(self):
        self.img = Image.new("RGB", (480, 320), (130,) * 3)
        self.z = np.zeros((320, 480), np.float32)

    def test_disabled_even_with_shadow_removal(self):
        cfg = {"intensity": 0, "remove_original": "on", "kelvin": 2500}
        self.assertEqual(fx.relight(self.img, self.z, cfg).tobytes(), self.img.tobytes())

    def test_normals_follow_light_on_round_subject(self):
        y, x = np.mgrid[:320, :480].astype(np.float32)
        sphere = np.sqrt(np.maximum(0, 1 - ((x - 240) ** 2 + (y - 160) ** 2) / 130 ** 2))
        for az, sign in ((90, 1), (270, -1)):
            out = np.asarray(fx.relight(self.img, sphere, {"azimuth": az, "elevation": 0}))
            left, right = out[90:230, 130:200], out[90:230, 280:350]
            self.assertGreater(sign * (right.mean() - left.mean()), 10)
        top = np.asarray(fx.relight(self.img, sphere, {"elevation": 90}))
        self.assertGreater(top[60:120, 190:290].mean(), top[200:260, 190:290].mean() + 10)

    def test_blocker_casts_shadow_on_flat_surface(self):
        self.z[:, 210:270] = 1
        out = np.asarray(fx.relight(self.img, self.z, {"azimuth": 90, "elevation": 0}))
        # 均远离法线变化处。右侧来光只应在遮挡物左侧投影，且越远越淡。
        self.assertLess(out[:, 180].mean(), out[:, 140].mean())
        self.assertLess(out[:, 140].mean(), out[:, 300].mean())
        self.assertEqual(out[:, 25].mean(), out[:, 300].mean())

    def test_temperature_and_highlight_rolloff(self):
        for temp, sign in ((2500, 1), (5500, 0), (9000, -1)):
            r, g, b = fx.relight(self.img, self.z, {"kelvin": temp}).getpixel((10, 10))
            self.assertEqual(np.sign(r - b), sign)
            if not sign:
                self.assertEqual(r, g)
        ramp = _gray(np.tile(np.arange(256), (32, 1)))
        # _glow=off：测纯色调响应（单调/软肩/顶格）；太阳光辉是空间平滑，另测
        cfg = {"azimuth": 0, "elevation": 0, "intensity": 2, "kelvin": 2500, "_glow": "off"}
        out = np.asarray(fx.relight(ramp, self.z[:32, :256], cfg))[0].astype(int)
        self.assertTrue(np.all(np.diff(out, axis=0) >= 0))
        self.assertTrue(np.all(out[0] == 0) and np.all(out[-1] == 255))
        self.assertTrue(np.all(out[-4] < 255))

    def test_original_shadow_reduction_preserves_fine_texture(self):
        y, x = np.mgrid[:320, :480]
        image = _gray(65 + (x >= 240) * 90 + (x + y) % 2 * 16)
        before = np.asarray(fx.relight(image, self.z, {}))
        after = np.asarray(fx.relight(image, self.z, {"remove_original": "on"}))
        self.assertGreater(after[:, :130].mean(), before[:, :130].mean())
        self.assertLess(after[:, -130:].mean(), before[:, -130:].mean())
        self.assertGreater(after[:, :130].std(), 6)

    def test_sky_protection(self):
        """防自然光：远而平的天空不接收表面明暗与投影；近景主体照常受光。"""
        y, x = np.mgrid[:320, :480].astype(np.float32)
        scene = np.where(y < 100, 0.05,
                         0.6 + 0.2 * np.sqrt(np.maximum(0, 1 - ((x - 240) ** 2 + (y - 160) ** 2) / 130 ** 2)))
        field = fx._light_field(np.asarray(self.img), scene, {"azimuth": 90, "elevation": 10})
        self.assertAlmostEqual(float(field[30, 240, 1]), 0.0, places=4)   # 天空方向光
        self.assertAlmostEqual(float(field[30, 240, 0]), 0.0, places=4)   # 天空环境光
        self.assertGreater(float(field[160, 380, 1]), 0.05)               # 主体正常受光
        surface = fx._sky_mask(scene, (480, 320), 480)
        self.assertLess(float(surface[30, 240]), 0.05)
        self.assertGreater(float(surface[160, 120]), 0.95)

    def test_far_structured_surface_not_protected(self):
        """远景建筑（远但确有结构）不误伤成天空。"""
        y, x = np.mgrid[:320, :480].astype(np.float32)
        building = np.where(y < 100, 0.05 + 0.1 * np.abs(np.sin(x / 40)), 0.6)
        surface = fx._sky_mask(building, (480, 320), 480)
        self.assertGreater(float(surface[50, 120]), 0.5)

    def test_uniform_depth_disables_sky_protection(self):
        """深度无动态范围（合成均匀图）时全图正常受光，不被判成天空。"""
        surface = fx._sky_mask(np.zeros((320, 480), np.float32), (480, 320), 480)
        self.assertEqual(float(surface.min()), 1.0)

    def test_sun_glow_lights_up_lit_area(self):
        """太阳光辉：新光照亮的暗部起暖光（只加不压暗）。"""
        pic = Image.new("RGB", (320, 160), (45, 45, 45))
        z = np.zeros((160, 320), np.float32)
        cfg = {"azimuth": 0, "elevation": 0, "intensity": 2, "kelvin": 5200}
        on = np.asarray(fx.relight(pic, z, cfg), np.float32)
        off = np.asarray(fx.relight(pic, z, dict(cfg, _glow="off")), np.float32)
        self.assertGreater(float((on - off)[:, 40:280].mean()), 0.3)
        self.assertGreaterEqual(float((on - off).min()), -0.01)

    def test_sun_glow_leaves_unlit_sky_unchanged(self):
        """防自然光一致性：天空区 delta≈0 → 不发光，与关光辉逐像素一致。"""
        y, x = np.mgrid[:320, :480].astype(np.float32)
        scene = np.where(y < 120, 0.05,
                         0.6 + 0.2 * np.sqrt(np.maximum(0, 1 - ((x - 240) ** 2 + (y - 160) ** 2) / 130 ** 2)))
        pic = Image.new("RGB", (480, 320), (130, 130, 130))
        cfg = {"azimuth": 90, "elevation": 10, "intensity": 1.5}
        on = np.asarray(fx.relight(pic, scene, cfg), np.float32)
        off = np.asarray(fx.relight(pic, scene, dict(cfg, _glow="off")), np.float32)
        # 天空深处（离受光面 >60px，远于辉光 blur 半径）逐像素一致
        np.testing.assert_array_equal(on[:60], off[:60])
        # 受光面（球体下半）因光辉更亮
        self.assertGreater(float((on - off)[160:, :].mean()), 0.1)


class TestBokeh(unittest.TestCase):
    def setUp(self):
        self.z = np.zeros((193, 417), np.float32)
        self.noise = np.random.default_rng(19).integers(0, 256, (*self.z.shape, 3), np.uint8)
        self.img = Image.fromarray(self.noise)

    def test_disabled_and_in_focus_are_byte_exact(self):
        self.assertEqual(fx.bokeh(self.img, self.z, {"strength": 0}).tobytes(), self.img.tobytes())
        self.z.fill(0.70)
        self.assertEqual(fx.bokeh(self.img, self.z, {}).tobytes(), self.img.tobytes())

    def test_focus_at_both_ends_no_foreground_bleed(self):
        self.z[:, :200] = 1
        for focus, sharp, soft in ((0, slice(0, 200), slice(200, None)),
                                   (100, slice(200, None), slice(0, 200))):
            rgb = self.noise.copy()
            rgb[:, sharp, 0] = 255
            rgb[:, soft, 0] = 0
            out = np.asarray(fx.bokeh(Image.fromarray(rgb), self.z, {"focus": focus}))
            np.testing.assert_array_equal(out[:, sharp], rgb[:, sharp])
            self.assertEqual(out[:, soft, 0].max(), 0)
            self.assertLess(out[:, soft, 1].std(), 15)

    def test_depth_ramp_changes_continuously(self):
        self.z[:] = np.linspace(1, 0, self.z.shape[0], dtype=np.float32)[:, None]
        # 所有行的纹理相同，测量随距离变化的对比度，不能在分层处突然跳变。
        stripes = _gray(np.tile((np.arange(417) // 4 % 2) * 180 + 40, (193, 1)))
        out = np.asarray(fx.bokeh(stripes, self.z, {"focus": 0}))
        contrast = out[:, 20:-20, 0].std(axis=1)
        self.assertGreater(contrast[0], 85)
        self.assertLess(contrast[-1], 15)
        self.assertLess(np.abs(np.diff(contrast)).max(), 5)

    def test_wide_aperture_blurs_more_and_preserves_linear_light(self):
        wide = np.asarray(fx.bokeh(self.img, self.z, {"aperture": 1.2}))
        narrow = np.asarray(fx.bokeh(self.img, self.z, {"aperture": 22}))
        self.assertLess(wide.std(), 0.35 * narrow.std())
        self.assertGreater(wide.mean(), 145)  # 线性光平均后再编码，不能直接混合 sRGB。

    def test_point_light_obeys_aperture_shape(self):
        src = np.zeros_like(self.z)
        src[96, 208] = 255
        circle = np.asarray(fx.bokeh(_gray(src), self.z, {"shape": "circle"}))
        hexagon = np.asarray(fx.bokeh(_gray(src), self.z, {"shape": "hexagon"}))
        self.assertLess(circle[96, 208, 0], hexagon[96, 208, 0])
        self.assertGreater(circle[96, 212, 0], 0)
        self.assertEqual(circle[96, 235, 0], 0)

    def test_tiles_match_single_pass_at_max_radius(self):
        self.z[:] = np.linspace(0, 1, self.z.shape[1], dtype=np.float32)
        cfg = {"strength": 2, "aperture": 1.2, "shape": "hexagon"}
        whole = np.asarray(fx.bokeh(self.img, self.z, cfg))
        with patch.object(fx, "_TILE", 81):
            tiled = np.asarray(fx.bokeh(self.img, self.z, cfg))
        np.testing.assert_allclose(tiled, whole, atol=1, rtol=0)

    def test_subject_mask_rescues_misjudged_depth(self):
        """主体保护：深度误判（主体与背景同深度、都在焦外）时人物保锐、背景照常虚化。"""
        self.z[:] = 0.3  # 深度模型分不开主体与背景
        cfg = {"focus": 80, "aperture": 2.8, "strength": 1}
        plain = np.asarray(fx.bokeh(self.img, self.z, cfg))
        self.assertLess(plain[:, :200].std(), 45)  # 无保护：主体被误虚化
        mask = np.zeros(self.z.shape, np.float32)
        mask[:, :200] = 1.0
        protected = np.asarray(fx.bokeh(self.img, self.z, cfg, subject_mask=mask))
        np.testing.assert_array_equal(protected[:, :200], np.asarray(self.img)[:, :200])
        self.assertLess(protected[:, 200:].std(), 45)  # 背景虚化不受影响

    def test_subject_mask_keeps_normal_behavior(self):
        """正常场景（深度已把主体判在焦内）掩码不改变结果。"""
        self.z[:, :200] = 0.9
        self.z[:, 200:] = 0.1
        cfg = {"focus": 10, "aperture": 2.8, "strength": 1}
        base = np.asarray(fx.bokeh(self.img, self.z, cfg))
        mask = np.zeros(self.z.shape, np.float32)
        mask[:, :200] = 1.0
        masked = np.asarray(fx.bokeh(self.img, self.z, cfg, subject_mask=mask))
        np.testing.assert_allclose(masked, base, atol=1)

    def test_subject_mask_wrong_shape_is_ignored(self):
        """掩码形状不匹配时按无保护处理（不抛异常）。"""
        out = np.asarray(fx.bokeh(self.img, self.z, {"focus": 80}, subject_mask=np.ones((7, 9), np.float32)))
        self.assertEqual(out.shape, np.asarray(self.img).shape)

    def test_feathered_subject_mask_never_writes_black(self):
        """回归：主体掩码羽化带上不能出现「无覆盖」黑带。

        深度两极化（主体恰好落焦、背景远）时，羽化带上的 CoC 扫过一批「孔径内
        没有任何像素属于」的中间层；旧实现把那些层的 0/0 直接写进结果，人物周围
        出现一条纯黑的拱门。
        """
        h, w = 300, 400
        rgb = np.full((h, w, 3), 190, np.uint8)
        rgb[120:280, 170:230] = 18
        near = np.full((h, w), 0.15, np.float32)
        near[120:280, 170:230] = 0.82
        mask = np.zeros((h, w), np.float32)
        mask[90:280, 125:275] = 1.0
        mask = np.clip(cv2.GaussianBlur(mask, (0, 0), 16), 0, 1)
        out = np.asarray(fx.bokeh(Image.fromarray(rgb), near,
                                  {"focus": 18, "aperture": 8.2}, subject_mask=mask))
        # 每一层都是源像素的加权平均，结果不可能比原图最暗处更暗。
        self.assertGreaterEqual(int(out.min()), int(rgb.min()) - 1)

    def test_depth_step_never_writes_black(self):
        """无主体掩码时，焦内主体与远背景之间的深度断层同样不能写出黑缝。"""
        rgb = np.full((300, 400, 3), 190, np.uint8)
        rgb[120:280, 170:230] = 18
        near = np.full((300, 400), 0.15, np.float32)
        near[120:280, 170:230] = 0.82
        out = np.asarray(fx.bokeh(Image.fromarray(rgb), near, {"focus": 18, "aperture": 8.2}))
        self.assertGreaterEqual(int(out.min()), int(rgb.min()) - 1)



if __name__ == "__main__":
    unittest.main()
