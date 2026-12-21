"""主体识别（人物分析）与人物打光的契约测试。真实权重推理走 preview 的可选烟测，这里全部 mock。

覆盖三件事：
  1. `subject_analysis` 缺模型 / 检测异常 / 无可用人脸时的**静默降级**（不抛错、不发警告）；
  2. `scene_relight` 的 subject_light=auto 在有人脸时调用人物打光通道、=off 时完全旁路；
  3. `depth_bokeh` 的 subject_protect=on 把人物掩码传给 bokeh、=off 时不传。
"""
import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ai_studio import config, depth, faceparse


class TestSubjectAnalysis(unittest.TestCase):
    def setUp(self):
        self.img = Image.new("RGB", (320, 240), (128,) * 3)
        self.face = {"bbox": (100, 60, 180, 150), "kps": np.zeros((5, 2)), "score": 0.9}

    def test_missing_models_degrades_silently(self):
        with patch.object(depth.localmodels, "face_det_ready", return_value=False), \
                patch.object(depth.faceparse, "ready", return_value=False):
            faces, mask = depth.subject_analysis(self.img)
        self.assertEqual(faces, [])
        self.assertEqual(float(mask.max()), 0.0)

    def test_mask_needs_only_face_det(self):
        """主体保护掩码只依赖 SCRFD；BiSeNet（可选下载项）缺失不挡掩码。"""
        with patch.object(depth.localmodels, "face_det_ready", return_value=True), \
                patch.object(depth.faceparse, "ready", return_value=False), \
                patch.object(depth.localmodels, "detect_faces", return_value=[self.face]):
            faces, mask = depth.subject_analysis(self.img)
        self.assertEqual(len(faces), 1)
        self.assertGreater(float(mask.max()), 0.9)

    def test_detect_failure_degrades_silently(self):
        with patch.object(depth.localmodels, "face_det_ready", return_value=True), \
                patch.object(depth.faceparse, "ready", return_value=True), \
                patch.object(depth.localmodels, "detect_faces", side_effect=RuntimeError("ORT boom")):
            faces, mask = depth.subject_analysis(self.img)
        self.assertEqual(faces, [])
        self.assertEqual(float(mask.max()), 0.0)

    def test_faces_below_min_size_ignored(self):
        tiny = dict(self.face, bbox=(0, 0, 20, 20))
        with patch.object(depth.localmodels, "face_det_ready", return_value=True), \
                patch.object(depth.faceparse, "ready", return_value=True), \
                patch.object(depth.localmodels, "detect_faces", return_value=[tiny]):
            faces, mask = depth.subject_analysis(self.img)
        self.assertEqual(faces, [])
        self.assertEqual(float(mask.max()), 0.0)

    def test_face_produces_feathered_mask(self):
        with patch.object(depth.localmodels, "face_det_ready", return_value=True), \
                patch.object(depth.faceparse, "ready", return_value=True), \
                patch.object(depth.localmodels, "detect_faces", return_value=[self.face]):
            faces, mask = depth.subject_analysis(self.img)
        self.assertEqual(len(faces), 1)
        self.assertGreater(float(mask[100, 140]), 0.99)   # 框中心=人物
        self.assertLess(float(mask[10, 10]), 0.05)        # 远角落=背景
        mid = float(mask[60, 90])                          # 边界外一点：羽化过渡
        self.assertLess(mid, float(mask[100, 140]))

    def test_mask_feather_follows_box_size_not_position(self):
        """羽化半径由框宽决定，不随人脸在画面中的绝对位置漂移（旧实现误用 x2 坐标）。"""
        img = Image.new("RGB", (640, 240), (128,) * 3)
        widths = []
        for x1 in (80, 480):
            face = dict(self.face, bbox=(x1, 60, x1 + 80, 200))
            with patch.object(depth.localmodels, "face_det_ready", return_value=True), \
                    patch.object(depth.faceparse, "ready", return_value=True), \
                    patch.object(depth.localmodels, "detect_faces", return_value=[face]):
                _, mask = depth.subject_analysis(img)
            row = mask[120]
            cx = (face["bbox"][0] + face["bbox"][2]) // 2
            inside = int(np.argmax(row[:cx] > 0.9))     # 过渡带内侧（框内）
            outside = int(np.argmax(row > 0.1))         # 过渡带外侧（框外）
            widths.append(inside - outside)
        self.assertLessEqual(abs(widths[0] - widths[1]), 4)



class TestSceneRelightSubjectLight(unittest.TestCase):
    def setUp(self):
        depth.clear()
        self.img = Image.new("RGB", (320, 240), (128,) * 3)
        self.face = {"bbox": (100, 60, 180, 150), "kps": np.zeros((5, 2)), "score": 0.9}

    def _patch_depth(self):
        return patch.object(config, "local_model_ready", return_value=True), patch.object(
            depth, "_predict", lambda x: np.full(x.shape[2:], 0.5, np.float32)
        )

    def test_auto_runs_face_light_channel(self):
        d1, d2 = self._patch_depth()
        called = []
        with d1, d2, \
                patch.object(depth, "subject_analysis", return_value=([self.face], np.zeros((240, 320), np.float32))), \
                patch.object(depth, "_subject_face_light", side_effect=lambda img, faces, s, ld=None: called.append((len(faces), round(s, 3), ld)) or img):
            out = depth.scene_relight(self.img, {"intensity": 1.0}, None)
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][0], 1)
        self.assertEqual(called[0][1], 0.55)
        self.assertEqual(out.size, self.img.size)

    def test_side_light_passes_scene_direction(self):
        """侧光（az=90）时人物打光方向取自场景光向（同一颗太阳）。"""
        d1, d2 = self._patch_depth()
        seen = {}
        with d1, d2, \
                patch.object(depth, "subject_analysis", return_value=([self.face], None)), \
                patch.object(depth, "_subject_face_light", side_effect=lambda img, faces, s, ld=None: seen.update(ld=ld) or img):
            depth.scene_relight(self.img, {"intensity": 1.0, "azimuth": 90, "elevation": 30}, None)
        ux, uy = seen["ld"]
        self.assertGreater(ux, 0.8)          # az=90, el=30 → Lx = cos(30) ≈ 0.866
        self.assertLess(abs(uy), ux)         # 归一化后以水平分量为主

    def test_frontal_light_falls_back_to_none(self):
        """近正面光（az=0, el=0）屏幕内无方向 → 传 None 回退逐脸梯度。"""
        d1, d2 = self._patch_depth()
        seen = {}
        with d1, d2, \
                patch.object(depth, "subject_analysis", return_value=([self.face], None)), \
                patch.object(depth, "_subject_face_light", side_effect=lambda img, faces, s, ld=None: seen.update(ld=ld) or img):
            depth.scene_relight(self.img, {"intensity": 1.0, "azimuth": 0, "elevation": 0}, None)
        self.assertIsNone(seen["ld"])

    def test_off_skips_face_channel(self):
        d1, d2 = self._patch_depth()
        called = []
        with d1, d2, \
                patch.object(depth, "subject_analysis", return_value=([self.face], None)), \
                patch.object(depth, "_subject_face_light", side_effect=lambda img, faces, s: called.append(1) or img):
            depth.scene_relight(self.img, {"intensity": 1.0, "subject_light": "off"}, None)
        self.assertEqual(called, [])

    def test_no_faces_keeps_scene_light_only(self):
        d1, d2 = self._patch_depth()
        with d1, d2, patch.object(depth, "subject_analysis", return_value=([], None)):
            out = depth.scene_relight(self.img, {"intensity": 1.0}, None)
        self.assertEqual(out.size, self.img.size)


class TestBokehSubjectProtect(unittest.TestCase):
    def setUp(self):
        self.img = Image.new("RGB", (160, 120), (100,) * 3)
        self.z = np.zeros((120, 160), np.float32)
        depth.clear()

    def test_on_passes_mask_to_bokeh(self):
        mask = np.ones((120, 160), np.float32) * 0.7
        seen = {}
        with patch.object(config, "local_model_ready", return_value=True), patch.object(
            depth, "_predict", lambda x: np.full(x.shape[2:], 0.5, np.float32)
        ), patch.object(depth, "subject_analysis", return_value=([], mask)), patch.object(
            depth.depth_effects, "bokeh",
            side_effect=lambda img, near, params, subject_mask=None: seen.update(mask=subject_mask) or img,
        ):
            depth.depth_bokeh(self.img, {"strength": 1}, None)
        self.assertIsNotNone(seen.get("mask"))
        self.assertAlmostEqual(float(seen["mask"].mean()), 0.7, places=5)

    def test_off_does_not_analyze(self):
        def boom(img):
            raise AssertionError("subject_protect=off 不应做主体分析")
        with patch.object(config, "local_model_ready", return_value=True), patch.object(
            depth, "_predict", lambda x: np.full(x.shape[2:], 0.5, np.float32)
        ), patch.object(depth, "subject_analysis", boom):
            out = depth.depth_bokeh(self.img, {"strength": 1, "subject_protect": "off"}, None)
        self.assertEqual(out.size, self.img.size)


class TestSubjectFaceLight(unittest.TestCase):
    """人物打光通道的分支覆盖（mock faceparse.predict，不依赖本机权重）。"""

    def setUp(self):
        self.img = Image.new("RGB", (320, 240), (120, 110, 100))
        self.face = {"bbox": (100, 60, 180, 150), "kps": np.zeros((5, 2)), "score": 0.9}

    def test_skin_branch_and_fallback_both_run(self):
        cls_skin = np.zeros((200, 160), np.uint8)
        cls_skin[80:120, 50:110] = faceparse.IDX["skin"]
        cls_empty = np.zeros((200, 160), np.uint8)
        with patch.object(faceparse, "predict", lambda crop: cls_skin):
            out = depth._subject_face_light(self.img, [self.face], 0.55)
        self.assertEqual(out.size, self.img.size)
        with patch.object(faceparse, "predict", lambda crop: cls_empty):
            out2 = depth._subject_face_light(self.img, [self.face], 0.55)
        self.assertEqual(out2.size, self.img.size)

    def test_parse_failure_skips_face(self):
        def boom(crop):
            raise RuntimeError("parse boom")
        with patch.object(faceparse, "predict", boom):
            out = depth._subject_face_light(self.img, [self.face], 0.55)
        np.testing.assert_array_equal(np.asarray(out), np.asarray(self.img))


class TestAutoAlign(unittest.TestCase):
    """自动布光：从原图低频明暗梯度估计已有光向。"""

    def _grad_img(self, arr):
        return Image.fromarray(arr.astype(np.uint8)[..., None].repeat(3, -1))

    def test_left_lit_maps_to_left_azimuth(self):
        y, x = np.mgrid[:320, :480].astype(np.float32)
        img = self._grad_img(np.clip(200 - x / 480 * 120, 0, 255))
        r = depth._estimate_photo_light_dir(img)
        self.assertIsNotNone(r)
        az, el, conf = r
        self.assertGreater(az, 270)   # 光从左（屏幕内 ux<0）
        self.assertLessEqual(conf, 1.0)

    def test_right_lit_maps_to_right_azimuth(self):
        y, x = np.mgrid[:320, :480].astype(np.float32)
        img = self._grad_img(np.clip(80 + x / 480 * 120, 0, 255))
        az, _, _ = depth._estimate_photo_light_dir(img)
        self.assertLess(az, 90)

    def test_top_lit_maps_to_high_elevation(self):
        y, x = np.mgrid[:320, :480].astype(np.float32)
        img = self._grad_img(np.clip(200 - y / 320 * 120, 0, 255))
        _, el, _ = depth._estimate_photo_light_dir(img)
        self.assertGreater(el, 45)

    def test_uniform_light_returns_none(self):
        self.assertIsNone(depth._estimate_photo_light_dir(Image.new("RGB", (320, 240), (128,) * 3)))

    def test_manual_direction_not_overridden_by_auto_align(self):
        """用户拖过太阳（方位/仰角偏离默认 45/35）后 auto_align 不得覆盖（BGU 修复）。"""
        y, x = np.mgrid[:120, :160].astype(np.float32)
        lit = self._grad_img(np.clip(190 - x / 160 * 110, 0, 255))  # 光从左来
        depth.clear()
        with patch.object(config, "local_model_ready", return_value=True), patch.object(
            depth, "_predict", lambda xx: np.full(xx.shape[2:], 0.5, np.float32)
        ):
            manual_on = np.asarray(depth.scene_relight(lit, {"intensity": 1.0, "azimuth": 90, "elevation": 10}, None), np.float32)
            manual_off = np.asarray(depth.scene_relight(lit, {"intensity": 1.0, "azimuth": 90, "elevation": 10, "auto_align": "off"}, None), np.float32)
        np.testing.assert_array_equal(manual_on, manual_off)

    def test_default_direction_gets_auto_aligned(self):
        """用户未动方向（仍是默认 45/35）时自动布光生效。"""
        y, x = np.mgrid[:120, :160].astype(np.float32)
        lit = self._grad_img(np.clip(190 - x / 160 * 110, 0, 255))
        depth.clear()
        with patch.object(config, "local_model_ready", return_value=True), patch.object(
            depth, "_predict", lambda xx: np.full(xx.shape[2:], 0.5, np.float32)
        ):
            default_on = np.asarray(depth.scene_relight(lit, {"intensity": 1.0, "azimuth": 45, "elevation": 35}, None), np.float32)
            default_off = np.asarray(depth.scene_relight(lit, {"intensity": 1.0, "azimuth": 45, "elevation": 35, "auto_align": "off"}, None), np.float32)
        self.assertGreater(float(np.abs(default_on - default_off).mean()), 1.0)

    def test_auto_align_changes_result(self):
        y, x = np.mgrid[:120, :160].astype(np.float32)
        lit = self._grad_img(np.clip(190 - x / 160 * 110, 0, 255))
        depth.clear()
        with patch.object(config, "local_model_ready", return_value=True), patch.object(
            depth, "_predict", lambda xx: np.full(xx.shape[2:], 0.5, np.float32)
        ):
            out_on = np.asarray(depth.scene_relight(lit, {"intensity": 1.0, "azimuth": 45, "elevation": 35}, None), np.float32)
            out_off = np.asarray(depth.scene_relight(lit, {"intensity": 1.0, "azimuth": 45, "elevation": 35, "auto_align": "off"}, None), np.float32)
        self.assertGreater(float(np.abs(out_on - out_off).mean()), 1.0)


class TestSunGlowSubjectExclusion(unittest.TestCase):
    """太阳光辉避开人物区：脸被提亮后辉光不得扩散成脸周光晕。"""

    def _scene(self):
        import cv2
        h, w = 320, 320
        img = np.full((h, w, 3), 85, np.uint8)
        yy, xx = np.mgrid[:h, :w].astype(np.float32)
        ell = ((xx - 160) / 55) ** 2 + ((yy - 165) / 70) ** 2 <= 1.0
        img[70:150, 105:215] = 35
        img[ell] = (205, 170, 150)
        mask = ell.astype(np.float32)
        ring = (cv2.dilate(mask, np.ones((17, 17), np.uint8)) > 0.5) & (~ell)
        sm = np.zeros((h, w), np.float32)
        sm[60:250, 80:240] = 1.0
        sm = cv2.GaussianBlur(sm, (0, 0), 8)
        return Image.fromarray(img), np.zeros((h, w), np.float32), ring, sm, ell

    def test_glow_masked_on_subject_and_kept_on_background(self):
        from ai_studio import depth_effects as fx
        pic, z, ring, sm, ell = self._scene()
        cfg = {"azimuth": 0, "elevation": 15, "intensity": 0.8}
        plain = np.asarray(fx.relight(pic, z, cfg), np.float32)
        no_glow = np.asarray(fx.relight(pic, z, dict(cfg, _glow="off")), np.float32)
        masked = np.asarray(fx.relight(pic, z, dict(cfg, _subject_mask=sm)), np.float32)
        masked_no_glow = np.asarray(fx.relight(pic, z, dict(cfg, _glow="off", _subject_mask=sm)), np.float32)
        # 无掩码：脸周外环被辉光抬高（旧行为 = 用户反馈的脸周光晕）
        self.assertGreater(float((plain - no_glow)[ring].mean()), 0.5)
        # 有掩码：环上辉光被压掉（< 0.2 灰阶），背景辉光仍在
        self.assertLess(float(np.abs(masked - masked_no_glow)[ring].mean()), 0.2)
        bg = (~ell) & (~ring)
        self.assertGreater(float((masked - masked_no_glow)[bg].mean()), 0.2)


if __name__ == "__main__":
    unittest.main()
