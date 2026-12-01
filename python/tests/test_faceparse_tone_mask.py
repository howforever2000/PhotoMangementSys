"""肤色作用区掩码（FEAT-223）的守卫单测。

钉死的语义：19 类解析把「鼻子」单列一格，但它同样是皮肤 ——
  - 肤色校正（`tone_mask`）必须覆盖鼻部，否则调色/胶片把鼻头推红后无法拉回
    （实测鼻部 10074px 全在皮肤掩码外，全链跑完脸颊 C +1.80、鼻头 +2.18）；
  - 磨皮（`skin_mask`）口径不变，不因色调需求被牵连；
  - 五官保护（眼/眉/唇/嘴）与头发/背景在两种掩码里都排除。
"""
import os
import sys
import unittest

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from ai_studio import faceparse  # noqa: E402


def _cls_map(size=(16, 16), nose_box=None):
    cls = np.full(size, faceparse.IDX["skin"], dtype=np.uint8)
    cls[:, :2] = faceparse.IDX["hair"]
    if nose_box is not None:
        x1, y1, x2, y2 = nose_box
        cls[y1:y2, x1:x2] = faceparse.IDX["nose"]
    return cls


class TestToneMask(unittest.TestCase):
    def test_nose_only_in_tone_mask(self):
        cls = _cls_map(nose_box=(6, 4, 10, 10))
        nose = cls == faceparse.IDX["nose"]
        skin = faceparse.skin_mask(cls)
        tone = faceparse.tone_mask(cls)
        self.assertEqual(float(skin[nose].max()), 0.0, "磨皮口径不应包含鼻部")
        self.assertEqual(float(tone[nose].min()), 1.0, "肤色校正必须覆盖鼻部")

    def test_skin_region_identical_in_both(self):
        cls = _cls_map(nose_box=(6, 4, 10, 10))
        is_skin = cls == faceparse.IDX["skin"]
        self.assertTrue(np.array_equal(faceparse.skin_mask(cls)[is_skin],
                                       faceparse.tone_mask(cls)[is_skin]))

    def test_protected_classes_still_excluded(self):
        cls = _cls_map()
        cls[0:3, 0:3] = faceparse.IDX["mouth"]
        cls[4:6, 4:6] = faceparse.IDX["l_eye"]
        tone = faceparse.tone_mask(cls)
        self.assertEqual(float(tone[0:3, 0:3].max()), 0.0)
        self.assertEqual(float(tone[4:6, 4:6].max()), 0.0)

    def test_hair_and_background_excluded(self):
        cls = _cls_map()
        cls[:2, :] = faceparse.IDX["background"]
        tone = faceparse.tone_mask(cls)
        self.assertEqual(float(tone[:2, :].max()), 0.0)
        self.assertEqual(float(tone[:, :2].max()), 0.0, "头发不在作用区")

    def test_neck_and_ears_kept(self):
        """色调沿用磨皮区的颈/耳（同一块皮肤），避免颈脸色差。"""
        cls = _cls_map()
        cls[12:, 6:10] = faceparse.IDX["neck"]
        cls[6:10, 0:2] = faceparse.IDX["l_ear"]
        tone = faceparse.tone_mask(cls)
        self.assertEqual(float(tone[12:, 6:10].min()), 1.0)
        self.assertEqual(float(tone[6:10, 0:2].min()), 1.0)


if __name__ == "__main__":
    unittest.main()
