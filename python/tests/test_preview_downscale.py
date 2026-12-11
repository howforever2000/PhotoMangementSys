"""预览「执行分辨率决策」的守卫单测（只测纯判定，不跑算子链、不需要模型）。

钉死的语义（破了就是「小脸在预览里被静默跳过」或「白跑 24MP」）：

  1. `_requires_full_res` 的既有口径不变：`maxEdge<=0` 恒原分辨率；无闸门算子恒降采样。
  2. `_gates_are_face_only`：只有**人脸**闸门可以按缩放比换算；`local_upscale` /
     `upscale` 这类「绝对像素 = 放大倍数」的算子必须原分辨率。
  3. `_faces_survive_downscale`：按**原图脸宽 × 缩放系数**与闸门比，且带余量
     （液化判的是 68 点下颌宽，比 SCRFD 脸框窄）；检测失败一律保守回退原分辨率。

为什么不测 `render()`：它会跑 `pipeline.execute_plan`（需要本机模型），单测里既慢又脆。
"""
import os
import sys
import unittest
from unittest import mock

from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from ai_studio import facewarp, landmark, ops_local, preview  # noqa: E402
from ai_studio.preview import (  # noqa: E402
    ABS_PIXEL_OPS,
    FACE_GATE_MARGIN,
    FACE_GATE_PX,
    FACE_OPS,
    _faces_survive_downscale,
    _gates_are_face_only,
    _requires_full_res,
)


def _plan(*ops):
    return {"steps": [{"op": op, "params": {}} for op in ops]}


def _face(x1, y1, x2, y2):
    return {"bbox": (x1, y1, x2, y2), "kps": None, "score": 0.9}


class RequiresFullResTest(unittest.TestCase):
    """既有口径不能被这次改动顺手改掉。"""

    def test_zero_edge_always_full(self):
        self.assertTrue(_requires_full_res(_plan("auto_grade"), 0))
        self.assertTrue(_requires_full_res(_plan("skin_smooth"), -1))

    def test_no_gate_ops_downsamples(self):
        self.assertFalse(_requires_full_res(_plan("auto_grade", "local_film"), 1280))

    def test_gate_ops_require_full(self):
        self.assertTrue(_requires_full_res(_plan("skin_smooth"), 1280))
        self.assertTrue(_requires_full_res(_plan("local_upscale"), 1280))


class GatesAreFaceOnlyTest(unittest.TestCase):
    def test_face_ops_only(self):
        self.assertTrue(_gates_are_face_only(_plan("auto_grade", "skin_smooth", "skin_tone")))

    def test_non_face_gate_blocks(self):
        self.assertFalse(_gates_are_face_only(_plan("skin_smooth", "local_upscale")))
        self.assertFalse(_gates_are_face_only(_plan("upscale")))

    def test_no_gates_is_false(self):
        # 没有闸门算子时本来就走降采样，不需要再问图
        self.assertFalse(_gates_are_face_only(_plan("auto_grade")))


class FacesSurviveDownscaleTest(unittest.TestCase):
    """24MP 竖图（4000x6000）缩到 1280：缩放系数 0.2133，闸门 120×1.25=150px。"""

    SRC = Image.new("RGB", (4000, 6000))

    def _with_faces(self, faces):
        return mock.patch.object(preview.localmodels, "detect_faces", return_value=faces)

    def test_no_face_downsamples(self):
        # 原图本来就没脸：原分辨率执行只会让算子早退，纯属白跑 24MP
        with self._with_faces([]):
            self.assertTrue(_faces_survive_downscale(self.SRC, 1280))

    def test_big_face_downsamples(self):
        # 脸宽 720px → 1280 下 153.6px，过闸门（实测的 24MP 人像就是这个量级）
        with self._with_faces([_face(1000, 1000, 1720, 1720)]):
            self.assertTrue(_faces_survive_downscale(self.SRC, 1280))

    def test_borderline_face_keeps_full_res(self):
        # 脸宽 700px → 1280 下 149.3px，差一点点过线：宁可原分辨率，也不要静默跳过
        with self._with_faces([_face(1000, 1000, 1700, 1700)]):
            self.assertFalse(_faces_survive_downscale(self.SRC, 1280))

    def test_small_face_keeps_full_res(self):
        with self._with_faces([_face(1000, 1000, 1100, 1100)]):
            self.assertFalse(_faces_survive_downscale(self.SRC, 1280))

    def test_any_small_face_keeps_full_res(self):
        # 多脸：只要有一张不过闸门就整条链原分辨率（不做「大部分脸能处理就降采样」的取舍）
        with self._with_faces([_face(1000, 1000, 1720, 1720), _face(2000, 2000, 2100, 2100)]):
            self.assertFalse(_faces_survive_downscale(self.SRC, 1280))

    def test_detect_failure_falls_back_to_full_res(self):
        with mock.patch.object(preview.localmodels, "detect_faces", side_effect=RuntimeError("boom")):
            self.assertFalse(_faces_survive_downscale(self.SRC, 1280))

    def test_uses_min_side(self):
        # 闸门判的是脸框**短边**：长边再大也不算数
        with self._with_faces([_face(1000, 1000, 2000, 1700)]):  # 1000x700 → 短边 700
            self.assertFalse(_faces_survive_downscale(self.SRC, 1280))


class GateConstantTest(unittest.TestCase):
    def test_gate_tracks_operator_gates(self):
        # 闸门值不另抄一份数字：必须等于算子层三个闸门里最严的那个
        self.assertEqual(
            FACE_GATE_PX,
            max(ops_local._MIN_FACE_PX, landmark.MIN_FACE_PX, facewarp._MIN_PIXELS),
        )

    def test_margin_is_above_one(self):
        self.assertGreater(FACE_GATE_MARGIN, 1.0)

    def test_face_ops_subset_of_abs_pixel_ops(self):
        self.assertTrue(FACE_OPS <= ABS_PIXEL_OPS)
        # 非人脸的闸门算子必须留在 ABS_PIXEL_OPS 里但不在 FACE_OPS 里
        self.assertIn("local_upscale", ABS_PIXEL_OPS - FACE_OPS)


if __name__ == "__main__":
    unittest.main()
