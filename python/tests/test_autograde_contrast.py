"""自动调色「对比度 S 曲线」的守卫单测（层次感改造）。

钉死的语义（破了就是「改了但没生效」或「悄悄把图修坏了」）：

  1. **死键真的接回来了**：风格的 `contrast` 以前从未被读取（`analyze` 只取
     saturation / vibrance / warmth），现在必须影响 `GradeStats.contrast`，
     且四档之间有可验证的顺序（鲜明 > 自然）。
  2. **pivot 不动点**：加对比不得改变整体明暗 —— 亮度恰为 pivot 的像素必须留在原处。
  3. **单调**：曲线必须单调不减，否则 LUT 里会出现「更亮的输入得到更暗的输出」。
  4. **暗部兜底**：任何像素不得被压暗到 `_SHADOW_FLOOR` 倍以下（防死黑）。
  5. **高光不新增截断**：加对比不得把单通道推过 250。
  6. **仍是逐色纯函数**：同一颜色在不同位置输出必须相同（否则 LUT 预计算失效）。
  7. **力度 0 仍恒等**：`strength=0` 时 contrast 必须回到 1.0。
"""
import os
import sys
import unittest
from dataclasses import replace

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from ai_studio import autograde  # noqa: E402


def _photo(seed: int = 11) -> np.ndarray:
    """有层次的合成图：斜向渐变 + 一块饱和色，避免纯色图走「不拉伸」分支。"""
    rng = np.random.default_rng(seed)
    h, w = 120, 160
    yy, xx = np.mgrid[0:h, 0:w]
    base = (yy / float(h) * 0.7 + xx / float(w) * 0.2 + 0.08) * 255.0
    img = np.stack([base, base * 0.93, base * 0.86], axis=-1)
    img[h // 4: h // 2, w // 5: w // 2] = [220.0, 90.0, 70.0]
    img += rng.normal(0.0, 1.5, img.shape)
    return np.clip(img, 0, 255).astype(np.uint8)


class TestContrastIsWired(unittest.TestCase):
    def test_style_contrast_reaches_stats(self):
        """风格的 contrast 必须真的进 GradeStats（此前是死键）。"""
        img = _photo()
        natural = autograde.analyze(img, style="natural", strength=1.0)
        vivid = autograde.analyze(img, style="vivid", strength=1.0)
        self.assertGreater(natural.contrast, 1.0, "自然档必须真的加对比")
        self.assertGreater(vivid.contrast, natural.contrast, "鲜明档对比必须高于自然档")

    def test_strength_zero_returns_to_identity(self):
        img = _photo()
        stats = autograde.analyze(img, style="vivid", strength=0.0)
        self.assertAlmostEqual(stats.contrast, 1.0, places=6)
        direct = autograde.eval_colors(stats, img.astype(np.float32) / 255.0)
        diff = np.abs(direct * 255.0 - img.astype(np.float32))
        self.assertLess(float(diff.max()), 1e-4, "力度 0 时逐色映射必须严格恒等")

    def test_contrast_changes_output(self):
        """同一张图，开/关对比度必须得到不同结果（证明这一环真的在链路里）。"""
        img = _photo()
        stats = autograde.analyze(img, style="natural", strength=1.0)
        probe = img.astype(np.float32) / 255.0
        on = autograde.eval_colors(stats, probe)
        off = autograde.eval_colors(replace(stats, contrast=1.0), probe)
        self.assertGreater(float(np.abs(on - off).max()), 1e-3)


class TestCurveShape(unittest.TestCase):
    def test_pivot_is_fixed_point(self):
        """亮度恰为 pivot 的像素必须留在原处 —— 加对比不改变整体明暗。"""
        pivot = 0.42
        l = np.array([[pivot]], dtype=np.float32)
        out = autograde._contrast_curve(l, pivot, 1.3)
        self.assertAlmostEqual(float(out[0, 0]), pivot, places=4)

    def test_monotonic(self):
        l = np.linspace(0.0, 1.0, 512, dtype=np.float32)[None]
        for k in (1.1, 1.3, 1.55):
            out = autograde._contrast_curve(l, 0.45, k)[0]
            self.assertTrue(
                np.all(np.diff(out) >= -1e-6),
                f"k={k} 时曲线不单调：LUT 会把更亮的输入映射得更暗",
            )

    def test_identity_at_k_one(self):
        l = np.linspace(0.0, 1.0, 64, dtype=np.float32)[None]
        out = autograde._contrast_curve(l, 0.45, 1.0)
        self.assertTrue(np.array_equal(out, l))

    def test_shadow_floor_respected(self):
        """任何像素不得被压暗到 `_SHADOW_FLOOR` 倍以下（防死黑）。"""
        l = np.linspace(0.0, 1.0, 256, dtype=np.float32)[None]
        out = autograde._contrast_curve(l, 0.5, autograde._CONTRAST_MAX)[0]
        ratio = out[1:] / np.maximum(l[0, 1:], 1e-6)
        self.assertGreaterEqual(
            float(ratio.min()), autograde._SHADOW_FLOOR - 1e-6,
            "暗部被压得超过兜底比例",
        )

    def test_highlights_lifted_shadows_lowered(self):
        """方向性：pivot 以上变亮、以下变暗（层次感的来源）。"""
        pivot = 0.45
        l = np.array([[0.20, 0.75]], dtype=np.float32)
        out = autograde._contrast_curve(l, pivot, 1.3)[0]
        self.assertLess(float(out[0]), 0.20)
        self.assertGreater(float(out[1]), 0.75)


class TestNoDamage(unittest.TestCase):
    def test_no_new_highlight_clipping(self):
        """加对比不得新增单通道截断（>=250）。"""
        img = _photo()
        stats = autograde.analyze(img, style="vivid", strength=1.0)
        probe = img.astype(np.float32) / 255.0
        on = autograde.eval_colors(stats, probe)
        off = autograde.eval_colors(replace(stats, contrast=1.0), probe)
        clip_on = float((on.max(axis=-1) >= 250.0 / 255.0).mean())
        clip_off = float((off.max(axis=-1) >= 250.0 / 255.0).mean())
        self.assertLessEqual(clip_on, clip_off + 1e-6,
                             f"高光截断从 {clip_off:.4%} 涨到 {clip_on:.4%}")

    def test_still_per_color(self):
        """同一颜色在不同位置必须得到同一输出 —— 否则 LUT 预计算失效。"""
        col = np.array([[[173.0, 92.0, 61.0]] * 2] * 2, dtype=np.float32) / 255.0
        stats = autograde.analyze(_photo(), style="vivid", strength=1.0)
        out = autograde.eval_colors(stats, col)
        self.assertTrue(np.allclose(out, out[0, 0][None, None, :]),
                        "同一输入颜色出现了不同输出，说明引入了空间运算")


if __name__ == "__main__":
    unittest.main()
