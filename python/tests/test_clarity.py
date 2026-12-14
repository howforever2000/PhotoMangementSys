"""局部层次算子 `local_clarity` 的守卫单测。

钉死的语义：
  1. **0 = 逐字节恒等**（配方默认值不改变出图）。
  2. **真的加层次**：中频（DoG 中带）能量必须上升，且随强度单调。
  3. **不改变整体亮度**：全图平均亮度漂移极小（局部对比不是全局对比）。
  4. **暗部兜底**：任何像素不得被压暗到 `_SHADOW_FLOOR` 倍以下。
  5. **不新增高光截断**：`critic` 的 clipAny（>=250）不得上升。
  6. **不改色相**：按亮度比例回乘，通道比值保持（局部对比不该带偏颜色）。
  7. **已注册进清单与算子表**，且 stage 位于滤镜之后、形变之前。
  8. **自适应强度**：平的图多给、已经够硬的图少给；欠曝图不被误判成「已经很硬」。
"""
import os
import sys
import unittest
from unittest import mock

import numpy as np
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from ai_studio import catalog, clarity, critic, ops, ops_local  # noqa: E402


def _scene(seed: int = 5, h: int = 240, w: int = 320) -> np.ndarray:
    """有明暗块面与细节的合成图：渐变底 + 若干亮/暗方块 + 噪声。"""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w]
    base = (yy / float(h) * 0.55 + xx / float(w) * 0.25 + 0.12) * 255.0
    img = np.stack([base, base * 0.95, base * 0.90], axis=-1)
    for _ in range(12):
        y0, x0 = rng.integers(0, h - 40), rng.integers(0, w - 40)
        tone = rng.uniform(0.25, 0.85) * 255.0
        img[y0:y0 + 30, x0:x0 + 30] = [tone, tone * 0.97, tone * 0.93]
    img += rng.normal(0.0, 2.0, img.shape)
    return np.clip(img, 0, 255).astype(np.uint8)


def _box(a, r):
    k = 2 * r + 1
    pad = np.pad(a, ((r + 1, r), (r + 1, r)), mode="edge")
    c = np.cumsum(np.cumsum(pad, axis=0), axis=1)
    h, w = a.shape
    return (c[k:k + h, k:k + w] - c[0:h, k:k + w] - c[k:k + h, 0:w] + c[0:h, 0:w]) / float(k * k)


def _mid_energy(u8: np.ndarray) -> float:
    x = u8.astype(np.float32) / 255.0
    l = x[..., 0] * 0.2126 + x[..., 1] * 0.7152 + x[..., 2] * 0.0722
    h, w = l.shape
    r1 = max(2, int(0.006 * min(h, w)))
    r2 = max(6, int(0.03 * min(h, w)))
    return float(np.abs(_box(l, r1) - _box(l, r2)).mean() * 255.0)


class TestIdentity(unittest.TestCase):
    def test_zero_is_byte_identical(self):
        img = _scene()
        self.assertTrue(np.array_equal(clarity.apply_clarity(img, 0.0), img))

    def test_op_zero_passes_through(self):
        img = Image.fromarray(_scene())
        out = ops.resolve("local_clarity")(img, {"clarity": 0.0}, None)
        self.assertTrue(np.array_equal(np.asarray(out), np.asarray(img)))


class TestAddsDepth(unittest.TestCase):
    def test_mid_energy_rises_monotonically(self):
        img = _scene()
        e0 = _mid_energy(img)
        prev = e0
        for s in (0.3, 0.6, 1.0):
            e = _mid_energy(clarity.apply_clarity(img, s))
            self.assertGreater(e, prev, f"强度 {s} 没有比上一档更层次")
            prev = e
        self.assertGreater(prev, e0 * 1.1, "满强度时中频能量应至少 +10%")

    def test_global_brightness_unchanged(self):
        img = _scene()
        m0 = critic.metrics(Image.fromarray(img))
        m1 = critic.metrics(Image.fromarray(clarity.apply_clarity(img, 1.0)))
        self.assertLess(abs(m1["luma"] - m0["luma"]), 2.0,
                        f"整体亮度漂移 {m1['luma'] - m0['luma']:+.2f} 过大")


class TestNoDamage(unittest.TestCase):
    def test_shadow_floor(self):
        """暗部兜底：不得把像素压暗到 `_SHADOW_FLOOR` 倍以下。"""
        img = _scene()
        out = clarity.apply_clarity(img, 1.0)
        x0 = img.astype(np.float32) / 255.0
        x1 = out.astype(np.float32) / 255.0
        l0 = x0 @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
        l1 = x1 @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
        m = l0 > 0.02
        ratio = (l1[m] / l0[m])
        self.assertGreaterEqual(float(ratio.min()), clarity._SHADOW_FLOOR - 0.02,
                                f"最暗处被压到 {ratio.min():.3f} 倍")

    def test_no_new_clipping(self):
        img = _scene()
        m0 = critic.metrics(Image.fromarray(img))
        m1 = critic.metrics(Image.fromarray(clarity.apply_clarity(img, 1.0)))
        self.assertLessEqual(m1["clipAny"], m0["clipAny"] + 1e-6,
                             f"高光截断 {m0['clipAny']:.3%} → {m1['clipAny']:.3%}")

    def test_shadow_not_worse(self):
        img = _scene()
        m0 = critic.metrics(Image.fromarray(img))
        m1 = critic.metrics(Image.fromarray(clarity.apply_clarity(img, 1.0)))
        self.assertLessEqual(m1["shadow"], m0["shadow"] + 0.01,
                             f"暗部死黑 {m0['shadow']:.3%} → {m1['shadow']:.3%}")

    def test_hue_preserved(self):
        """按亮度比例回乘 → 通道比值不变（局部对比不带偏颜色）。"""
        img = _scene()
        out = clarity.apply_clarity(img, 0.8)
        x0 = img.astype(np.float32) + 1.0
        x1 = out.astype(np.float32) + 1.0
        r0 = x0[..., 0] / x0[..., 1]
        r1 = x1[..., 0] / x1[..., 1]
        self.assertLess(float(np.abs(r1 - r0).mean()), 0.02,
                        "R/G 比值漂移过大，说明颜色被带偏")


class TestRegistered(unittest.TestCase):
    def test_in_ops_local_and_catalog(self):
        self.assertIn("local_clarity", ops_local.OPS_LOCAL)
        self.assertIn("local_clarity", ops.LOCAL_OPS)
        spec = catalog.op_spec("local_clarity")
        self.assertIsNotNone(spec)
        self.assertEqual(spec["params"]["clarity"]["default"], 0.5)

    def test_stage_between_film_and_reshape(self):
        """层次必须在滤镜之后、形变之前：局部对比会放大毛孔，不能抢在磨皮前面留下噪声。"""
        self.assertGreater(catalog.stage_of("local_clarity"), catalog.stage_of("local_film"))
        self.assertLess(catalog.stage_of("local_clarity"), catalog.stage_of("face_reshape"))
        self.assertLess(catalog.stage_of("local_clarity"), catalog.stage_of("skin_smooth"))


# ---------------- 自适应强度（自动调色入口用）----------------

def _gradient_scene(level: float, amp: float = 0.0, h: int = 480, w: int = 640) -> np.ndarray:
    """平均亮度恒为 `level` 的合成图；`amp>0` 时铺一层中频方块（周期 48px ≈ 2×σ_mid）。

    同一 `level` 下 `amp` 越大中频层次越多 —— 用它把「图的硬软」和「曝光」分开测。
    """
    yy, xx = np.mgrid[0:h, 0:w]
    base = (level - 0.05) + 0.10 * yy / float(h)
    if amp:
        checker = (((yy // 48) + (xx // 48)) % 2).astype(np.float32)
        base = base + (checker - 0.5) * (2.0 * amp)
    img = np.stack([base, base, base], axis=-1) * 255.0
    return np.clip(img, 0, 255).astype(np.uint8)


class TestAutoStrength(unittest.TestCase):
    """`midband_ratio` / `auto_strength`：强度按本图统计自适应（给自动调色入口用）。"""

    def test_flat_gets_more_than_hard(self):
        flat, hard = _gradient_scene(0.40), _gradient_scene(0.40, amp=0.18)
        f_final, f_ratio = clarity.auto_strength(flat, 0.35)
        h_final, h_ratio = clarity.auto_strength(hard, 0.35)
        self.assertLess(f_ratio, h_ratio, "平图的中频比值必须低于硬图")
        self.assertGreater(f_final, h_final, "平图必须比硬图多给层次")
        self.assertGreaterEqual(f_final, 0.35, "平图不该比基准值少")
        self.assertLessEqual(h_final, 0.35, "已经够硬的图不该比基准值多")

    def test_reference_ratio_keeps_base(self):
        """比值恰在参考值上 → 强度按用户给的值原样执行。"""
        with mock.patch.object(clarity, "midband_ratio", return_value=clarity._AUTO_REF):
            final, _ = clarity.auto_strength(_gradient_scene(0.40), 0.35)
        self.assertAlmostEqual(final, 0.35, places=6)

    def test_factor_is_bounded(self):
        """倍率有上下限：极端平/极端硬都只走到边界，不无限放大或归零。"""
        img = _gradient_scene(0.40)
        with mock.patch.object(clarity, "midband_ratio", return_value=0.0):
            top = clarity.auto_strength(img, 0.5)[0]
        with mock.patch.object(clarity, "midband_ratio", return_value=10.0):
            bottom = clarity.auto_strength(img, 0.5)[0]
        self.assertAlmostEqual(top, 0.5 * clarity._AUTO_BOOST, places=6)
        self.assertAlmostEqual(bottom, 0.5 * clarity._AUTO_CUT, places=6)

    def test_never_exceeds_full_strength(self):
        final, _ = clarity.auto_strength(_gradient_scene(0.40), 1.0)
        self.assertLessEqual(final, 1.0)

    def test_zero_base_is_off(self):
        img = _gradient_scene(0.40)
        self.assertEqual(clarity.auto_strength(img, 0.0), (0.0, 0.0))
        self.assertEqual(clarity.auto_strength(img, -0.5), (0.0, 0.0))
        final, _ = clarity.auto_strength(img, 0.0)
        self.assertTrue(np.array_equal(clarity.apply_clarity(img, final), img))

    def test_dark_image_is_not_treated_as_hard(self):
        """欠曝图按参考中灰归一：只除以自己的平均亮度会把它误判成「已经很硬」而少给层次。

        合成一张均亮 0.15、中频量中等的图（实测 det≈0.03）：没有 `_AUTO_LUM_FLOOR`
        时比值 ≈0.21（高于参考值 → 收），有下限时 ≈0.087（低于参考值 → 放）。
        """
        dark = _gradient_scene(0.15, amp=0.06)
        final, ratio = clarity.auto_strength(dark, 0.35)
        mean = float((dark.astype(np.float32) / 255.0).mean())
        det = ratio * max(mean, clarity._AUTO_LUM_FLOOR)
        self.assertGreater(det / mean, clarity._AUTO_REF, "反例口径不成立：去掉下限也不会被误判")
        self.assertLess(ratio, clarity._AUTO_REF)
        self.assertGreater(final, 0.35, "欠曝图必须多给层次，而不是少给")

    def test_uniform_image_has_no_midband(self):
        flat = np.full((240, 320, 3), 120, dtype=np.uint8)
        self.assertAlmostEqual(clarity.midband_ratio(flat), 0.0, places=6)


if __name__ == "__main__":
    unittest.main()
