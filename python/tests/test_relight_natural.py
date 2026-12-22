"""光影重塑自然感优化契约测试（不依赖推理模型权重）。

覆盖：
  1. 场景光场：人物掩码区衰减直射/环境光、深度一致平滑不跨图边界卷绕；
  2. 场景入口：默认关闭太阳辉光（避免人物/高光光晕），intensity=0 字节一致，
     多档强度响应单调、均匀场景保持均匀（无光晕/分层）；
  3. 人物打光：线性 EV 柔光场按方向受光、暗脸补光多于亮脸、高光 headroom
     压缩不硬切、色温只偏受光面、宽羽化贴回边界零接缝；
  4. 场景-人物统一光向：_subject_face_light 跟随场景传入 direction。
"""
import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ai_studio import depth, depth_effects as fx, faceparse, relight, relight_engine  # noqa: E402


def _luma(arr):
    a = np.asarray(arr, np.float32)
    return 0.2126 * a[..., 0] + 0.7152 * a[..., 1] + 0.0722 * a[..., 2]


def _face_fixture(h=200, w=160):
    cls = np.zeros((h, w), np.uint8)
    cls[70:130, 40:120] = faceparse.IDX["skin"]
    cls[100, 72] = faceparse.IDX["l_eye"]
    cls[100, 88] = faceparse.IDX["r_eye"]
    skin = (cls == faceparse.IDX["skin"]).astype(np.float32)
    bbox = (23, 25, 137, 180)
    return cls, skin, bbox


class TestSceneFieldNatural(unittest.TestCase):
    def setUp(self):
        y, x = np.mgrid[:240, :320].astype(np.float32)
        self.rgb = np.full((240, 320, 3), 130, np.uint8)
        self.sphere = np.sqrt(
            np.maximum(0.0, 1.0 - ((x - 160) ** 2 + (y - 120) ** 2) / 95.0 ** 2)
        ).astype(np.float32)
        self.base = {"azimuth": 90, "elevation": 10}

    def test_subject_mask_damps_light_inside_but_keeps_far_background(self):
        mask = np.zeros((240, 320), np.float32)
        mask[80:160, 120:200] = 1.0
        field0 = fx._light_field(self.rgb, self.sphere, self.base)
        field1 = fx._light_field(self.rgb, self.sphere, {**self.base, "_subject_mask": mask})
        c0, c1 = field0[120, 160], field1[120, 160]
        self.assertGreater(float(c0[1]), 0.05)
        self.assertLess(float(c1[1]), float(c0[1]) * 0.7)      # 直射光被压 ≤55%
        self.assertLess(abs(float(c1[0])), abs(float(c0[0])))  # 环境光/阴影衰减
        # 远离掩码的背景（含人物区外的受光面）完全不受影响
        np.testing.assert_allclose(field1[100:140, 20:60], field0[100:140, 20:60], atol=1e-5)
        # 全 0 掩码等价于不带掩码
        field2 = fx._light_field(
            self.rgb, self.sphere, {**self.base, "_subject_mask": np.zeros((240, 320), np.float32)}
        )
        np.testing.assert_allclose(field2, field0, atol=1e-6)

    def test_coherent_mix_never_wraps_across_image_border(self):
        z = np.zeros((32, 32), np.float32)
        field = np.zeros((32, 32, 1), np.float32)
        field[:, -1, 0] = 1.0
        out = fx._coherent_mix(field, z, 0.9)
        self.assertLess(float(out[:, 0, 0].max()), 0.02)   # np.roll 会把右边界卷到左边界
        self.assertGreater(float(out[16, -1, 0]), 0.4)

    def test_wrap_diffuse_stays_continuous_on_backlit_side(self):
        # 光从右侧来：球体背面（左缘内）不再是 max(0,·) 的整块死 0
        field = fx._light_field(self.rgb, self.sphere, {"azimuth": 90, "elevation": 0})
        direct = field[..., 1]
        self.assertGreaterEqual(float(direct.min()), 0.0)
        self.assertGreater(float(direct[120, 78:95].max()), 0.0)


class TestSceneRelightNaturalDefaults(unittest.TestCase):
    def setUp(self):
        self.img = Image.new("RGB", (160, 120), (110, 110, 110))
        self.z = np.zeros((120, 160), np.float32)

    def _run(self, params):
        with patch.object(
            depth, "subject_analysis", return_value=([], np.zeros((120, 160), np.float32))
        ), patch.object(depth, "_near", return_value=self.z):
            return np.asarray(depth.scene_relight(self.img, params, None))

    def test_default_scene_relight_passes_glow_off_and_preserves_mask(self):
        seen = {}
        with patch.object(
            depth, "subject_analysis", return_value=([], np.zeros((120, 160), np.float32))
        ), patch.object(depth, "_near", return_value=self.z), patch.object(
            depth.relight_engine, "relight",
            side_effect=lambda img, near, p: seen.update(p) or img,
        ):
            depth.scene_relight(self.img, {"intensity": 0.8, "auto_align": "off"}, None)
            self.assertEqual(seen.get("_glow"), "off")
            self.assertIn("_subject_mask", seen)
            seen.clear()
            depth.scene_relight(
                self.img, {"intensity": 0.8, "auto_align": "off", "_glow": "on"}, None
            )
            self.assertEqual(seen.get("_glow"), "on")

    def test_default_output_has_no_spatial_halo_on_uniform_scene(self):
        out = self._run({"intensity": 0.8, "auto_align": "off"})
        ref = np.asarray(relight_engine.relight(
            self.img, self.z,
            {"intensity": 0.8, "azimuth": 45, "elevation": 35, "kelvin": 5500, "_glow": "off"},
        ))
        np.testing.assert_array_equal(out, ref)
        self.assertLess(float(out.astype(np.float32).std()), 1e-6)

    def test_intensity_scan_is_monotonic_and_keeps_ramp_monotone(self):
        ramp = Image.fromarray(
            np.tile(np.arange(256, dtype=np.uint8)[None, :, None], (24, 1, 3))
        )
        z = np.zeros((24, 256), np.float32)
        means = []
        for inten in (0.4, 0.8, 1.2, 1.6, 2.0):
            out = np.asarray(fx.relight(
                ramp, z,
                {"intensity": inten, "azimuth": 0, "elevation": 0, "kelvin": 5500, "_glow": "off"},
            ), np.float32)
            means.append(float(out.mean()))
            row = out[0, :, 0]
            self.assertTrue(np.all(np.diff(row) >= 0))       # 无折点/色阶断层
            self.assertEqual((int(row[0]), int(row[-1])), (0, 255))
        self.assertTrue(all(b > a for a, b in zip(means, means[1:])))

    def test_disabled_stays_byte_exact(self):
        self.assertEqual(self._run({"intensity": 0, "remove_original": "on"}).tobytes(),
                         np.asarray(self.img).tobytes())


class TestPortraitRelightNatural(unittest.TestCase):
    def _relight(self, color, strength=0.8, light_dir=(1.0, 0.0), temp=0.0, skin_override=None):
        cls, skin, bbox = _face_fixture()
        arr = np.full((200, 160, 3), color, np.uint8)
        out, alpha = relight.relight_roi(
            arr, cls, skin if skin_override is None else skin_override,
            bbox, strength, light_dir, temp,
        )
        return out, alpha

    def test_direction_lights_corresponding_side_and_alpha_is_feathered(self):
        out_r, alpha = self._relight((160, 120, 100), light_dir=(1.0, 0.0))
        out_l, _ = self._relight((160, 120, 100), light_dir=(-1.0, 0.0))
        lr, ll = _luma(out_r), _luma(out_l)
        self.assertGreater(float(lr[80:140, 90:130].mean() - lr[80:140, 30:70].mean()), 2.0)
        self.assertGreater(float(ll[80:140, 30:70].mean() - ll[80:140, 90:130].mean()), 2.0)
        # 边界完全融入原图、alpha 四角为 0，无光圈硬边
        self.assertEqual(np.abs(out_r[0, 0].astype(int) - np.array([160, 120, 100])).max(), 0)
        self.assertEqual(float(alpha[0, 0]), 0.0)
        self.assertEqual(float(alpha[0, -1]), 0.0)
        self.assertGreater(float(alpha[100, 80]), 0.8)
        self.assertLessEqual(float(alpha.max()), 1.0)

    def test_dark_face_gets_more_lift_than_bright_face(self):
        out_dark, _ = self._relight((60, 45, 35))
        out_bright, _ = self._relight((190, 140, 120))
        l0_dark = float(_luma(np.full((1, 1, 3), (60, 45, 35)))[0, 0])
        l0_bright = float(_luma(np.full((1, 1, 3), (190, 140, 120)))[0, 0])
        ratio_dark = float(_luma(out_dark)[90:110, 70:90].mean()) / l0_dark
        ratio_bright = float(_luma(out_bright)[90:110, 70:90].mean()) / l0_bright
        self.assertGreater(ratio_dark, ratio_bright + 0.05)
        self.assertGreater(ratio_bright, 1.0)
        self.assertLess(ratio_bright, 1.08)  # 亮脸收敛，不推成死白

    def test_highlight_headroom_compression_avoids_hard_clipping(self):
        out, _ = self._relight((250, 240, 230), strength=1.0)
        self.assertLess(int(out.max()), 255)          # 输入未到 255，输出也不硬顶白
        self.assertGreater(int(out.min()), 200)
        # 高光压缩保持色相顺序 R>G>B，不出现单通道截断后的灰白块
        cx = out[95:105, 75:85].astype(np.float32).mean(axis=(0, 1))
        self.assertGreater(float(cx[0]), float(cx[1]))
        self.assertGreater(float(cx[1]), float(cx[2]))

    def test_temperature_only_shifts_lit_side_warm_or_cool(self):
        warm, _ = self._relight((160, 130, 110), light_dir=(1.0, 0.0), temp=1.0)
        cool, _ = self._relight((160, 130, 110), light_dir=(1.0, 0.0), temp=-1.0)
        def rb(a):
            c = a[90:110, 70:110].astype(np.float32).mean(axis=(0, 1))
            return float(c[0] / c[2])
        self.assertGreater(rb(warm), rb(cool) * 1.02)

    def test_empty_skin_and_shape_mismatch_skip_safely(self):
        cls, skin, bbox = _face_fixture()
        arr = np.full((200, 160, 3), (160, 120, 100), np.uint8)
        out, alpha = relight.relight_roi(arr, cls, np.zeros_like(skin), bbox, 0.8, (1, 0))
        self.assertEqual(out.tobytes(), arr.tobytes())
        self.assertEqual(float(alpha.max()), 0.0)
        out2, alpha2 = relight.relight_roi(arr, cls, skin[:-1], bbox, 0.8, (1, 0))
        self.assertEqual(out2.tobytes(), arr.tobytes())
        self.assertEqual(float(alpha2.max()), 0.0)


class TestSubjectFaceLightSceneDirection(unittest.TestCase):
    def _fake_predict(self, crop):
        cw, ch = crop.size
        cls = np.zeros((ch, cw), np.uint8)
        cls[int(ch * 0.2):int(ch * 0.8), int(cw * 0.25):int(cw * 0.75)] = faceparse.IDX["skin"]
        cls[ch // 2, cw // 2 - max(2, cw // 12)] = faceparse.IDX["l_eye"]
        cls[ch // 2, cw // 2 + max(2, cw // 12)] = faceparse.IDX["r_eye"]
        return cls

    def _fake_mask(self, cls):
        return (cls == faceparse.IDX["skin"]).astype(np.float32)

    def test_face_light_follows_scene_direction_without_blowing_out(self):
        img = Image.new("RGB", (320, 240), (160, 120, 100))
        face = {"bbox": (100, 60, 220, 190), "kps": np.zeros((5, 2)), "score": 0.9}
        with patch.object(depth.faceparse, "predict", self._fake_predict), \
                patch.object(depth.faceparse, "tone_mask", self._fake_mask):
            right = np.asarray(depth._subject_face_light(img, [face], 0.8, (1.0, 0.0)), np.float32)
            left = np.asarray(depth._subject_face_light(img, [face], 0.8, (-1.0, 0.0)), np.float32)
            fallback = np.asarray(depth._subject_face_light(img, [face], 0.8, None), np.float32)
        lr, ll = _luma(right), _luma(left)
        self.assertGreater(float(lr[100:170, 165:200].mean() - lr[100:170, 120:155].mean()), 0.5)
        self.assertGreater(float(ll[100:170, 120:155].mean() - ll[100:170, 165:200].mean()), 0.5)
        self.assertEqual(fallback.shape, right.shape)
        self.assertLess(float(right.max()), 230)
        np.testing.assert_array_equal(right[:, :20], np.asarray(img, np.float32)[:, :20])


if __name__ == "__main__":
    unittest.main()
