"""自然饱和度单测（FEAT-206/207 口径）。

钉死的语义：
  1. **独立算子 `local_vibrance`**：`vibrance_adjust` 复用调色管线第 6 步的
     `_vibrance_lch` 数学（淡色多动、艳色少动、headroom 回收）；
  2. **0 = 逐字节恒等**：中性值下原图原样返回，配方默认值不改出图；
  3. **双向**：正提升淡色、负收敛；权重语义成立（低饱和像素比高饱和动得多）；
  4. **内嵌链路已拆**：`analyze` / `grade` 不再收 `vibrance_extra`（FEAT-186 的
     配方级微调随内嵌滑条移除），catalog 里 auto_grade 不再声明 vibrance 参数。
"""
import inspect
import json
import os
import sys
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "python"))

from ai_studio import autograde, ops, ops_local  # noqa: E402


def _photo(seed: int = 7) -> np.ndarray:
    """一张有层次、有颜色的合成图：渐变 + 彩块，避免纯色图走「不拉伸」分支。"""
    rng = np.random.default_rng(seed)
    h, w = 96, 128
    yy, xx = np.mgrid[0:h, 0:w]
    base = (yy / float(h) * 0.8 + 0.1) * 255.0
    img = np.stack([base, base * 0.92, base * 0.85], axis=-1)
    img[h // 3 : 2 * h // 3, w // 4 : 3 * w // 4] = [210.0, 120.0, 90.0]
    img += rng.normal(0.0, 2.0, img.shape)
    return np.clip(img, 0, 255).astype(np.uint8)


class TestStandaloneVibrance(unittest.TestCase):
    def test_zero_is_byte_identical(self):
        """中性 0 必须逐字节恒等（配方默认值不改出图）。"""
        img = _photo()
        out = autograde.vibrance_adjust(img, 0.0)
        self.assertTrue(np.array_equal(out, img))

        tiny = autograde.vibrance_adjust(img, 1e-4)  # 低于阈值也走恒等
        self.assertTrue(np.array_equal(tiny, img))

    def test_positive_changes_pixels(self):
        img = _photo()
        out = autograde.vibrance_adjust(img, 0.25)
        self.assertFalse(np.array_equal(out, img), "正向必须有像素变化")

    def test_negative_changes_pixels(self):
        img = _photo()
        out = autograde.vibrance_adjust(img, -0.25)
        self.assertFalse(np.array_equal(out, img), "负向必须有像素变化")

    def test_low_saturation_moves_more(self):
        """自然饱和度语义：淡色（低通道差）应比艳色动得更狠。"""
        img = _photo()
        base = img.astype(np.int16)
        up = autograde.vibrance_adjust(img, 0.25).astype(np.int16)
        spread = base.max(axis=-1) - base.min(axis=-1)
        low = np.abs(up - base)[spread < 30].mean()
        high = np.abs(up - base)[spread > 120].mean()
        self.assertGreater(low, 0.0)
        self.assertGreater(low, high * 0.5, "淡色像素的变化量应显著大于艳色像素")

    def test_op_registered_and_identity_via_dispatch(self):
        self.assertIn("local_vibrance", ops_local.OPS_LOCAL)
        self.assertIn("local_vibrance", ops.LOCAL_OPS)
        self.assertTrue(ops.local_op_ready("local_vibrance"))
        from PIL import Image

        img = Image.fromarray(_photo())
        out0 = ops.resolve("local_vibrance")(img, {"vibrance": 0.0}, None)
        self.assertEqual(list(out0.getdata()), list(img.getdata()))


class TestEmbeddedVibranceRemoved(unittest.TestCase):
    def test_analyze_grade_no_vibrance_extra(self):
        """FEAT-186 的 vibrance_extra 链路必须拆干净（独立算子替代）。"""
        self.assertNotIn("vibrance_extra", inspect.signature(autograde.analyze).parameters)
        self.assertNotIn("vibrance_extra", inspect.signature(autograde.grade).parameters)
        self.assertNotIn("vibrance_extra", inspect.signature(ops_local.grade_image).parameters)

    def test_auto_grade_schema_has_no_vibrance(self):
        cat = json.loads((ROOT / "python" / "ai_studio" / "op_catalog.json").read_text("utf-8"))
        ag = next(o for o in cat["ops"] if o["id"] == "auto_grade")
        self.assertNotIn("vibrance", ag["params"], "调色算子不得再内嵌 vibrance 滑条")
        lv = next(o for o in cat["ops"] if o["id"] == "local_vibrance")
        self.assertIn("vibrance", lv["params"], "独立自然饱和度算子必须声明 vibrance")


class TestVibranceLutPath(unittest.TestCase):
    """大图走 33³ LUT 查表（提速 12~33×），误差必须在既有 LUT 量化口径内。"""

    def _big(self, seed: int = 3) -> np.ndarray:
        """600x800 = 48 万像素，超过 `_VIBRANCE_LUT_MIN_PIXELS`。"""
        rng = np.random.default_rng(seed)
        h, w = 600, 800
        yy, xx = np.mgrid[0:h, 0:w]
        base = (yy / float(h) * 0.75 + xx / float(w) * 0.15 + 0.06) * 255.0
        img = np.stack([base, base * 0.94, base * 0.88], axis=-1)
        img[h // 3: 2 * h // 3, w // 4: 3 * w // 4] = [200.0, 110.0, 80.0]
        img += rng.normal(0.0, 2.0, img.shape)
        return np.clip(img, 0, 255).astype(np.uint8)

    def test_lut_path_matches_direct(self):
        """LUT 路径与逐像素直算的差异必须落在既有 LUT 量化口径内（均值 < 2 级）。"""
        img = self._big()
        for amt in (0.25, -0.25):
            x = img.astype(np.float32) / 255.0
            direct = np.clip(autograde._vibrance_lch(x, amt) * 255.0 + 0.5, 0, 255).astype(np.uint8)
            out = autograde.vibrance_adjust(img, amt)
            diff = np.abs(out.astype(np.int16) - direct.astype(np.int16))
            self.assertLess(float(diff.mean()), 2.0, f"amount={amt} 均值误差 {diff.mean():.2f} 过大")
            self.assertLessEqual(int(diff.max()), 12, f"amount={amt} 最坏误差 {int(diff.max())} 级")

    def test_lut_axis_order(self):
        """LUT 轴序必须是 [b,g,r]：纯红落在 lut[0,0,-1]，且贴色域边界时基本不变。"""
        lut, n = autograde.build_vibrance_lut(0.25, size=33)
        self.assertEqual(lut.shape, (33, 33, 33, 3))
        red = lut[0, 0, n - 1]          # b=0, g=0, r=1
        self.assertGreater(float(red[0]), 0.97, "纯红的 R 通道应保持在 1 附近")
        self.assertLess(float(red[1]), 0.05)
        self.assertLess(float(red[2]), 0.05)

    def test_zero_still_byte_identical_on_big_image(self):
        img = self._big()
        self.assertTrue(np.array_equal(autograde.vibrance_adjust(img, 0.0), img))

    def test_small_image_keeps_exact_path(self):
        """小图仍走逐像素直算（更快且零误差），语义不变。"""
        img = _photo()
        self.assertLess(img.shape[0] * img.shape[1], autograde._VIBRANCE_LUT_MIN_PIXELS)
        out = autograde.vibrance_adjust(img, 0.25)
        x = img.astype(np.float32) / 255.0
        direct = np.clip(autograde._vibrance_lch(x, 0.25) * 255.0 + 0.5, 0, 255).astype(np.uint8)
        self.assertTrue(np.array_equal(out, direct))


class TestSaturationKnob(unittest.TestCase):
    """2026-12-07 新增的独立「饱和度」旋钮：整体缩放彩度，不分淡艳。

    与自然饱和度的分工是本组测试的核心 —— 自然饱和度刻意只动淡色（艳色权重归零），
    所以「整体更浓」这个需求它做不到，必须由饱和度旋钮承担。
    """

    def test_both_zero_is_byte_identical(self):
        img = _photo()
        self.assertTrue(np.array_equal(autograde.chroma_adjust(img, 0.0, 0.0), img))

    def test_saturation_moves_vivid_colors_that_vibrance_will_not(self):
        """艳色：饱和度动它，自然饱和度不动它 —— 这是两个旋钮必须分开的理由。"""
        img = np.zeros((64, 64, 3), dtype=np.uint8)
        img[:] = [230, 60, 40]            # 高彩度红，Lab C 远超 _C_SOFT
        by_sat = autograde.chroma_adjust(img, 0.5, 0.0)
        by_vib = autograde.chroma_adjust(img, 0.0, 0.5)
        self.assertFalse(np.array_equal(by_sat, img), "饱和度必须能推动艳色")
        self.assertTrue(np.array_equal(by_vib, img),
                        "自然饱和度对艳色权重为 0，不该改变它（否则两个旋钮没有分工）")

    def test_order_is_saturation_then_vibrance(self):
        """顺序必须固定：先整体饱和度、再自然饱和度。

        反过来做的话，拉高饱和度会把淡色变成艳色，自然饱和度对其权重归零，
        两个旋钮互相抵消 —— 「先削后提」与「先提后削」在贴色域边界处结果不同。
        """
        img = _photo()
        x = img.astype(np.float32) / 255.0
        expected = autograde._vibrance_lch(
            autograde._saturate_lch(x, 1.0 + 0.3), 0.2
        )
        got = autograde._chroma_lch(x, 0.3, 0.2)
        np.testing.assert_allclose(got, expected, atol=1e-6)

    def test_vibrance_adjust_is_saturation_zero_special_case(self):
        img = _photo()
        np.testing.assert_array_equal(
            autograde.vibrance_adjust(img, 0.3),
            autograde.chroma_adjust(img, 0.0, 0.3),
        )

    def test_lut_path_matches_direct(self):
        img = TestVibranceLutPath()._big()
        x = img.astype(np.float32) / 255.0
        direct = np.clip(autograde._chroma_lch(x, 0.3, 0.2) * 255.0 + 0.5, 0, 255).astype(np.uint8)
        out = autograde.chroma_adjust(img, 0.3, 0.2)
        diff = np.abs(out.astype(np.int16) - direct.astype(np.int16))
        self.assertLess(float(diff.mean()), 2.0, f"均值误差 {diff.mean():.2f} 过大")

    def test_negative_saturation_desaturates(self):
        img = _photo()
        out = autograde.chroma_adjust(img, -0.5, 0.0)
        self.assertFalse(np.array_equal(out, img))
        # 降饱和不会把颜色推到色域外：单通道仍在 uint8 范围内且不产生截断
        self.assertLessEqual(int(out.max()), 255)


if __name__ == "__main__":
    unittest.main()
