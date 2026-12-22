"""第一性原理打光引擎（relight_engine + gpu/relight_engine）契约测试。

不依赖推理权重，覆盖：
  1. 场景光场：均匀场景空间恒定、非负加法方向性（受光面加光、背光面趋近 0）、
     投影只削弱新增光、高光只出现在斜面、色温只给新增光上色、强度线性缩放；
  2. 合成：零 EV 恒等、headroom 软肩不硬切、ramp 单调且端点保留、强度扫描单调、
     加法 EV 不压暗原图；
  3. 人脸：解析曲面有解剖起伏且下颌以下无竖向脊线、方向光左右翻转且无负 EV、
     遮罩边缘归零、缺关键点回落加法椭圆穹顶（只加不减、跟随光向）；
  4. 接入：有关键点时 _subject_face_light 走几何曲面（跟随光向、不吹爆、远处像素不变）；
  5. GPU：WGSL 合成趟与 CPU 参考实现一致（设备不可用时跳过）。
"""
import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ai_studio import depth, faceparse, landmark, relight_engine as re_  # noqa: E402
from ai_studio.gpu import device as gpu_device  # noqa: E402
from ai_studio.gpu import relight_engine as gpu_engine  # noqa: E402


def _fake_landmarks(bbox):
    """在检测框内生成一套解剖学上合理的 68 点（iBUG 布局，原图 / ROI 坐标均可）。"""
    x1, y1, x2, y2 = (float(v) for v in bbox)
    w, h = x2 - x1, y2 - y1
    cx = (x1 + x2) / 2.0
    p = np.zeros((68, 2), np.float32)
    for i in range(17):                      # 下颌：下巴最低（y 最大），太阳穴抬高
        t = (i - 8) / 8.0
        p[i] = (cx + t * 0.42 * w, y1 + 0.96 * h - 0.34 * h * t * t)
    for i in range(5):                       # 眉
        t = i / 4.0
        p[17 + i] = (cx - 0.30 * w + t * 0.22 * w, y1 + 0.34 * h)
        p[22 + i] = (cx + 0.08 * w + t * 0.22 * w, y1 + 0.34 * h)
    for i in range(4):                       # 鼻梁
        p[27 + i] = (cx, y1 + (0.42 + 0.045 * i) * h)
    for i in range(5):                       # 鼻底
        p[31 + i] = (cx - 0.07 * w + i * 0.035 * w, y1 + 0.60 * h)
    for k, ex in enumerate((cx - 0.19 * w, cx + 0.19 * w)):   # 双眼
        for j in range(6):
            a = 2 * np.pi * j / 6
            p[36 + k * 6 + j] = (ex + 0.075 * w * np.cos(a), y1 + 0.45 * h + 0.035 * h * np.sin(a))
    for j in range(12):                      # 外唇
        a = 2 * np.pi * j / 12
        p[48 + j] = (cx + 0.16 * w * np.cos(a), y1 + 0.74 * h + 0.035 * h * np.sin(a))
    for j in range(8):                       # 内唇
        a = 2 * np.pi * j / 8
        p[60 + j] = (cx + 0.11 * w * np.cos(a), y1 + 0.74 * h + 0.02 * h * np.sin(a))
    return p


class TestSceneField(unittest.TestCase):
    def setUp(self):
        y, x = np.mgrid[:240, :320].astype(np.float32)
        self.rgb = np.full((240, 320, 3), 130, np.uint8)
        self.sphere = np.sqrt(
            np.maximum(0.0, 1.0 - ((x - 160) ** 2 + (y - 120) ** 2) / 95.0 ** 2)
        ).astype(np.float32)
        self.flat = np.full((240, 320), 0.5, np.float32)
        self.base = {"intensity": 0.8, "azimuth": 90, "elevation": 10, "kelvin": 5500}

    def test_uniform_scene_is_spatially_constant(self):
        ev, _dbg = re_.scene_field(self.rgb, self.flat, {**self.base, "azimuth": 45, "elevation": 35})
        self.assertTrue(np.isfinite(ev).all())
        self.assertLess(float(ev.std(axis=(0, 1)).max()), 1e-4)
        self.assertLess(abs(float(ev[..., 0].mean() - ev[..., 2].mean())), 1e-6)
        out = re_.compose_u8(self.rgb, ev)
        self.assertLess(float(out.astype(np.float32).std()), 1e-6)

    def test_directional_key_lights_only_the_light_side(self):
        ev, dbg = re_.scene_field(self.rgb, self.sphere, self.base)
        g = ev[..., 1]
        right = float(g[120, 180:200].mean())
        left = float(g[120, 120:140].mean())
        self.assertGreater(right - left, 0.1)
        self.assertGreaterEqual(float(ev.min()), 0.0)   # 纯加法：不存在负 EV
        self.assertGreaterEqual(dbg["ev_p10"], 0.0)     # 背光侧不加光（只剩底光）
        self.assertLess(left, 0.1)
        self.assertGreater(dbg["ev_p90"], 0.15)         # 受光侧明确加光
        ev2, _ = re_.scene_field(self.rgb, self.sphere, {**self.base, "azimuth": 270})
        g2 = ev2[..., 1]
        self.assertGreater(float(g2[120, 120:140].mean() - g2[120, 180:200].mean()), 0.1)

    def test_occluder_casts_shadow_behind_it(self):
        z = np.full((240, 320), 0.5, np.float32)
        z[:, 200:210] = 0.9          # 近处竖墙挡住来自右侧的光
        p = {**self.base, "elevation": 0,
             "_scene": {"photo_k": 0.0, "ao_w": 0.0, "spec_w": 0.0,
                        "fill_base": 0.0, "fill_dark": 0.0}}
        ev, dbg = re_.scene_field(self.rgb, z, p)
        self.assertGreater(dbg["sh_p95"], 0.5)
        shadowed = float(ev[120, 178:196, 1].mean())
        open_side = float(ev[120, 30:70, 1].mean())
        self.assertLess(shadowed, open_side - 0.1)

    def test_specular_comes_from_sloped_surfaces(self):
        p = {**self.base, "_scene": {"ao_w": 0.0, "photo_k": 0.0, "fill_base": 0.0,
                                     "fill_dark": 0.0, "spec_pow": 12}}
        ev_on, dbg = re_.scene_field(self.rgb, self.sphere, p)
        ev_off, _ = re_.scene_field(self.rgb, self.sphere, {**p, "_scene": {**p["_scene"], "spec_w": 0.0}})
        self.assertGreater(dbg["spec_p95"], 0.02)
        self.assertGreater(float((ev_on - ev_off).max()), 0.05)
        _flat, flat_dbg = re_.scene_field(self.rgb, self.flat, p)
        self.assertLess(flat_dbg["spec_p95"], 0.02)      # 平面法线朝前，不应有高光

    def test_kelvin_tints_only_the_added_light(self):
        ev, _ = re_.scene_field(self.rgb, self.sphere, {**self.base, "kelvin": 3200})
        lit = ev[120, 180:200]
        dark = ev[120, 120:140]
        lit_rb = float((lit[:, 0] - lit[:, 2]).mean())
        dark_rb = float(np.abs(dark[:, 0] - dark[:, 2]).mean())
        self.assertGreater(lit_rb, 0.02)
        self.assertLess(dark_rb, 0.25 * lit_rb)   # 色温只作用在新增光上，背光面基本不染色
        self.assertLess(dark_rb, 0.05)
        self.assertGreaterEqual(float(ev.min()), 0.0)
        cool, _ = re_.scene_field(self.rgb, self.sphere, {**self.base, "kelvin": 8000})
        lit_c = cool[120, 180:200]
        self.assertLess(float((lit_c[:, 0] - lit_c[:, 2]).mean()), -0.02)

    def test_intensity_scales_ev_linearly(self):
        p = {**self.base, "_scene": {"fill_base": 0.0, "fill_dark": 0.0}}
        a, _ = re_.scene_field(self.rgb, self.sphere, {**p, "intensity": 0.4})
        b, _ = re_.scene_field(self.rgb, self.sphere, {**p, "intensity": 0.8})
        ratio = float(np.abs(b).mean() / max(float(np.abs(a).mean()), 1e-6))
        self.assertAlmostEqual(ratio, 2.0, delta=0.05)


class TestCompose(unittest.TestCase):
    def test_zero_ev_round_trip(self):
        ramp = np.tile(np.arange(256, dtype=np.uint8)[None, :, None], (8, 1, 3))
        out = re_._compose_cpu(ramp, np.zeros((8, 256, 3), np.float32))
        self.assertLessEqual(int(np.abs(out.astype(int) - ramp.astype(int)).max()), 1)

    def test_soft_shoulder_keeps_highlights_and_order(self):
        ramp = np.tile(np.arange(256, dtype=np.uint8)[None, :, None], (8, 1, 3))
        ev = np.full((1, 256, 3), 1.2, np.float32)
        out = re_._compose_cpu(ramp, ev)
        row = out[0, :, 0].astype(int)
        self.assertTrue(np.all(np.diff(row) >= 0))
        self.assertEqual((int(row[0]), int(row[-1])), (0, 255))
        self.assertGreater(int(row[128]), 150)      # 中低调全额增益
        self.assertLess(int(row[200]), 255)         # 高光收敛、不硬顶
        warm = re_._compose_cpu(ramp, np.stack([ev[..., 0] + 0.3, ev[..., 1], ev[..., 2] - 0.3], -1))
        c = warm[0, 200].astype(int)
        self.assertGreater(int(c[0]), int(c[1]))
        self.assertGreater(int(c[1]), int(c[2]))

    def test_relight_ramp_is_monotone_and_intensity_scan_increases(self):
        ramp = Image.fromarray(np.tile(np.arange(256, dtype=np.uint8)[None, :, None], (24, 1, 3)))
        z = np.zeros((24, 256), np.float32)
        means = []
        for inten in (0.4, 0.8, 1.2, 1.6, 2.0):
            out = np.asarray(re_.relight(
                ramp, z,
                {"intensity": inten, "azimuth": 0, "elevation": 0, "kelvin": 5500},
            ), np.float32)
            means.append(float(out.mean()))
            row = out[0, :, 0].astype(int)
            self.assertTrue(np.all(np.diff(row) >= 0))
            self.assertEqual((int(row[0]), int(row[-1])), (0, 255))
        self.assertTrue(all(b > a for a, b in zip(means, means[1:])))

    def test_additive_ev_never_darkens(self):
        ramp = np.tile(np.arange(256, dtype=np.uint8)[None, :, None], (8, 1, 3))
        rng = np.random.RandomState(7)
        ev = rng.uniform(0.0, 1.5, (8, 256, 3)).astype(np.float32)
        out = re_._compose_cpu(ramp, ev)
        self.assertTrue(np.all(out.astype(np.int16) >= ramp.astype(np.int16) - 1))

    def test_disabled_is_byte_exact(self):
        img = Image.fromarray(np.full((24, 32, 3), 110, np.uint8))
        out = re_.relight(img, np.zeros((24, 32), np.float32), {"intensity": 0})
        self.assertEqual(np.asarray(out).tobytes(), np.asarray(img).tobytes())


class TestFaceGeometry(unittest.TestCase):
    def setUp(self):
        self.h, self.w = 220, 200
        self.bbox = (30, 20, 170, 200)          # 140 x 180 检测框
        self.lm = _fake_landmarks(self.bbox)
        self.roi = np.full((self.h, self.w, 3), (168, 130, 110), np.uint8)
        self.skin = np.zeros((self.h, self.w), np.float32)
        self.skin[self.bbox[1]:self.bbox[3], self.bbox[0]:self.bbox[2]] = 1.0
        self.cls = (self.skin > 0.5).astype(np.uint8)

    def _norm(self):
        Lp = self.lm
        W = max(
            float(np.linalg.norm(Lp[16] - Lp[0])),
            2.75 * float(np.linalg.norm(Lp[42:48].mean(0) - Lp[36:42].mean(0))),
            1.15 * float(np.linalg.norm(Lp[8] - Lp[27])),
            12.0,
        )
        cx, cy = (Lp[36:42].mean(0) + Lp[42:48].mean(0)) * 0.5
        return (Lp - np.array([cx, cy], np.float32)) / W, W

    def test_surface_has_relief_and_no_midline_ridge_below_chin(self):
        Ln, _W = self._norm()
        p = dict(re_.FACE)
        us = np.linspace(-0.85, 0.85, 121, dtype=np.float32)
        vs = np.linspace(-0.85, 0.95, 121, dtype=np.float32)
        U, V = np.meshgrid(us, vs)
        H = re_.face_surface(U, V, Ln, p)
        self.assertTrue(np.isfinite(H).all())
        # 鼻尖比脸颊高
        iy = lambda v: int(np.argmin(np.abs(vs - v)))
        ix = lambda u: int(np.argmin(np.abs(us - u)))
        nose = float(H[iy(float(Ln[30, 1])), ix(float(Ln[30, 0]))])
        cheek = float(H[iy(float(Ln[36, 1]) + 0.18), ix(float(Ln[36, 0]) - 0.22)])
        self.assertGreater(nose, cheek)
        # 下巴以下淡出为平面；中线一列没有竖向脊线
        chin = float(Ln[8, 1]) + 0.02
        self.assertLess(float(np.abs(H[vs > chin + 0.08]).max()), 1e-3)
        mid = ix(0.0)
        below = H[vs > chin + 0.05, mid]
        self.assertLess(float(np.abs(np.diff(below)).max()), 0.02)

    def test_direction_lights_matching_side_and_mask_is_feathered(self):
        ev_r, alpha_r, dbg = re_.face_field(
            self.roi, self.cls, self.skin, self.bbox, self.lm, 0.44, (1.0, 0.0))
        ev_l, _a, _d = re_.face_field(
            self.roi, self.cls, self.skin, self.bbox, self.lm, 0.44, (-1.0, 0.0))
        self.assertIsNotNone(ev_r)
        self.assertEqual(ev_r.shape, (self.h, self.w))
        self.assertTrue(np.isfinite(ev_r).all())
        cx = (self.bbox[0] + self.bbox[2]) // 2
        band = slice(self.bbox[1] + 50, self.bbox[3] - 50)
        right = float(ev_r[band, cx + 8:cx + 40].mean())
        left = float(ev_r[band, cx - 40:cx - 8].mean())
        self.assertGreater(right - left, 0.05)
        self.assertGreater(float(ev_l[band, cx - 40:cx - 8].mean()
                                 - ev_l[band, cx + 8:cx + 40].mean()), 0.05)
        self.assertEqual(float(alpha_r[0, 0]), 0.0)
        self.assertEqual(float(alpha_r[0, -1]), 0.0)
        self.assertGreater(float(alpha_r[self.h // 2, self.w // 2]), 0.5)
        self.assertGreater(dbg["spec_max"], 0.02)
        self.assertGreaterEqual(float(ev_r.min()), 0.0)   # 纯加法：没有负 EV 黑影
        self.assertGreaterEqual(dbg["ev_min"], 0.0)
        self.assertEqual(dbg["sh_mean"], 0.0)             # 无高度场自阴影
        comp = re_.compose_u8(self.roi, ev_r)
        self.assertTrue(np.all(comp.astype(np.int16) >= self.roi.astype(np.int16) - 1))

    def test_implausible_landmarks_are_rejected(self):
        for bad in (None, np.zeros((68, 2), np.float32), self.lm[::-1].copy()):
            ev, alpha, dbg = re_.face_field(
                self.roi, self.cls, self.skin, self.bbox, bad, 0.44, (1.0, 0.0))
            self.assertIsNone(ev)
            self.assertEqual(float(alpha.max()), 0.0)
            self.assertEqual(dbg, {})

    def test_face_light_roi_falls_back_without_landmarks(self):
        patch, alpha = re_.face_light_roi(
            self.roi, self.cls, self.skin, self.bbox, None, 0.44, (1.0, 0.0))
        self.assertEqual(patch.shape, self.roi.shape)
        self.assertGreater(float(alpha.max()), 0.5)
        self.assertEqual(float(alpha[0, 0]), 0.0)
        self.assertGreater(float(np.abs(patch.astype(int) - self.roi.astype(int)).mean()), 0.5)
        # 加法回落：只叠新增光、不压暗原图，且受光侧（右）比背光侧（左）亮
        self.assertTrue(np.all(patch.astype(np.int16) >= self.roi.astype(np.int16) - 1))
        cx = (self.bbox[0] + self.bbox[2]) // 2
        band = slice(self.bbox[1] + 50, self.bbox[3] - 50)
        right = float(patch[band, cx + 8:cx + 40].astype(np.float32).mean())
        left = float(patch[band, cx - 40:cx - 8].astype(np.float32).mean())
        self.assertGreater(right - left, 2.0)
        ev_r, _a, dbg_r = re_.face_fallback_field(
            self.roi, self.cls, self.skin, self.bbox, 0.44, (1.0, 0.0))
        self.assertIsNotNone(ev_r)
        self.assertGreaterEqual(float(ev_r.min()), 0.0)
        self.assertGreaterEqual(dbg_r["ev_min"], 0.0)
        self.assertLessEqual(float(ev_r.max()), 1.0 + 1e-6)
        ev_l, _a, _d = re_.face_fallback_field(
            self.roi, self.cls, self.skin, self.bbox, 0.44, (-1.0, 0.0))
        self.assertGreater(float(ev_l[band, cx - 40:cx - 8].mean()
                                 - ev_l[band, cx + 8:cx + 40].mean()), 0.02)
        # 与有关键点的几何路径结果不同
        geo, alpha_g = re_.face_light_roi(
            self.roi, self.cls, self.skin, self.bbox, self.lm, 0.44, (1.0, 0.0))
        self.assertGreater(float(np.abs(geo.astype(int) - patch.astype(int)).mean()), 0.5)
        self.assertGreater(float(alpha_g.max()), 0.5)


class TestSubjectFaceLightGeometric(unittest.TestCase):
    """有关键点时 _subject_face_light 走几何曲面（方向、收敛、远处像素不变）。"""

    def test_geometric_path_follows_light_direction(self):
        img = Image.new("RGB", (320, 240), (160, 120, 100))
        bbox = (90, 30, 230, 210)
        face = {"bbox": bbox, "kps": np.zeros((5, 2)), "score": 0.9}
        lm = _fake_landmarks(bbox)

        def fake_predict(crop):
            cw, ch = crop.size
            cls = np.zeros((ch, cw), np.uint8)
            cls[int(ch * 0.15):int(ch * 0.85), int(cw * 0.2):int(cw * 0.8)] = faceparse.IDX["skin"]
            return cls

        def fake_mask(cls):
            return (cls == faceparse.IDX["skin"]).astype(np.float32)

        with patch.object(depth.faceparse, "predict", fake_predict),                 patch.object(depth.faceparse, "tone_mask", fake_mask),                 patch.object(landmark, "ready", return_value=True),                 patch.object(landmark, "detect_68", return_value=(lm, 0.95)):
            right = np.asarray(depth._subject_face_light(img, [face], 0.44, (1.0, 0.0)), np.float32)
            left = np.asarray(depth._subject_face_light(img, [face], 0.44, (-1.0, 0.0)), np.float32)
        lr = right @ np.array([0.2126, 0.7152, 0.0722], np.float32)
        ll = left @ np.array([0.2126, 0.7152, 0.0722], np.float32)
        cx = (bbox[0] + bbox[2]) // 2
        band = slice(110, 170)
        self.assertGreater(float(lr[band, cx + 12:cx + 45].mean() - lr[band, cx - 45:cx - 12].mean()), 0.5)
        self.assertGreater(float(ll[band, cx - 45:cx - 12].mean() - ll[band, cx + 12:cx + 45].mean()), 0.5)
        self.assertLess(float((right >= 254).mean()), 1e-4)   # 无成片削顶
        np.testing.assert_array_equal(right[:, :20], np.asarray(img, np.float32)[:, :20])


@unittest.skipUnless(
    gpu_device.filters_enabled() and gpu_device.available(), "GPU 计算不可用"
)
class TestGpuComposeParity(unittest.TestCase):
    def test_gpu_matches_cpu_reference(self):
        rng = np.random.RandomState(3)
        h, w = 480, 640
        img = (rng.rand(h, w, 3) ** 2 * 255).astype(np.uint8)
        ev = rng.uniform(-1.0, 1.2, (60, 80, 3)).astype(np.float32)
        gpu = gpu_engine.apply_ev_u8(img, ev)
        self.assertIsNotNone(gpu)
        cpu = re_._compose_cpu(img, ev)
        diff = np.abs(gpu.astype(np.int16) - cpu.astype(np.int16))
        self.assertLessEqual(int(diff.max()), 2)
        self.assertLess(float(diff.mean()), 0.05)

    def test_small_image_skips_gpu(self):
        img = np.zeros((32, 32, 3), np.uint8)
        self.assertIsNone(gpu_engine.apply_ev_u8(img, np.zeros((4, 4, 3), np.float32)))


if __name__ == "__main__":
    unittest.main()
