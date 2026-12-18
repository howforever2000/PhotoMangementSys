"""肤色保真（FEAT-208）的守卫单测。

钉死的语义（破了就是「改了但没生效」或「悄悄改坏了别的」）：

  1. **已在目标处 = 恒等**：锚点与当前统计一致且参数为 0 时逐字节不变
     （不做无谓的 Lab 往返）。
  2. **还原收敛**：人为把色相角转偏后，校正能把中位 h 拉回锚点附近。
  3. **偏置方向**：hue_shift>0 → 结果比锚点更黄（h 增大）。
  4. **彩度加性平移保 C_sd**：这是「加性」而不是「比例」存在的理由
     （比例缩放会把面部彩度层次整体压扁）。
  5. **掩码外零改动**：头发/衣物/背景像素逐字节不变（硬约束）。
  6. **高光保护**：L ≥ L_SAFE 的反光像素明度不动（local-enhance §9 纪律）。
  7. **色相/彩度校正幂等**：校正到位后二次应用不再漂移（明度提亮是
     一次性手感量，不在此列 —— 与整条链路非幂等同一口径）。
  8. **低彩度像素不被染色**：C < C_LOW 的灰区不参与色相旋转与彩度平移。
  9. **参数夹取**：任意来源的越界值必须被夹回合法区间。
"""
import os
import sys
import unittest

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from ai_studio import colortransfer, skintone  # noqa: E402


def _skin_rgb(h_deg: float, chroma: float, light: float,
              size: tuple[int, int] = (180, 220), seed: int = 7) -> np.ndarray:
    """造一张 L/C/h 已知的「皮肤」测试图：带渐变与噪声（不是均匀色块）。"""
    rng = np.random.default_rng(seed)
    h, w = size
    yy, xx = np.mgrid[0:h, 0:w]
    L = light + (xx / w - 0.5) * 6.0 + rng.normal(0.0, 1.2, size)
    C = chroma + rng.normal(0.0, 1.5, size)
    ang = h_deg + rng.normal(0.0, 4.0, size)
    lab = np.stack([
        np.clip(L, 20.0, 92.0),
        C * np.cos(np.radians(ang)),
        C * np.sin(np.radians(ang)),
    ], axis=-1)
    return colortransfer.lab_to_rgb(lab)


def _rotate_hue(rgb_u8: np.ndarray, delta_deg: float) -> np.ndarray:
    """把整图色相角转 delta 度（模拟滤镜把肤色推偏），L/C 保持。"""
    lab = colortransfer.rgb_to_lab(rgb_u8).astype(np.float32)
    C = np.hypot(lab[..., 1], lab[..., 2])
    ang = np.radians(np.degrees(np.arctan2(lab[..., 2], lab[..., 1])) + delta_deg)
    new = np.stack([lab[..., 0], C * np.cos(ang), C * np.sin(ang)], axis=-1)
    return colortransfer.lab_to_rgb(new)


def _median_stats(rgb_u8: np.ndarray, mask: np.ndarray,
                  cheek: np.ndarray | None = None) -> dict[str, float]:
    lab = colortransfer.rgb_to_lab(rgb_u8)
    sel = lab[mask > 0]
    mean_a = float(np.mean(sel[:, 1]))
    mean_b = float(np.mean(sel[:, 2]))
    out = {
        "a": mean_a, "b": mean_b,
        "hue": float(np.degrees(np.arctan2(mean_b, mean_a))),
        "chroma": float(np.hypot(mean_a, mean_b)),
    }
    if cheek is not None:
        cm = (mask > 0) & (cheek > 0)
        out["cheek_a"] = float(np.median(lab[cm][:, 1]))
    return out


def _wrap(d: float) -> float:
    return (d + 180.0) % 360.0 - 180.0


FULL = np.ones((180, 220), dtype=np.float32)
ZERO = np.zeros((180, 220), dtype=np.float32)
RIGHT_CHEEK = skintone.cheek_region((180, 220))
OFF_PARAMS = skintone.SkinParams(hue_shift=0.0, chroma=0.0, brighten=0.0, blush=0.0)

# 评估口径与算法统计口径一致：排除羽化带（那里的像素是原值与校正值的混合，
# 混进统计会把收敛残差虚报成 ~1.8°）。脸的「本体」就是羽化带以内的部分。
CORE = skintone._erode(FULL, skintone.FEATHER_RADIUS) > 0.5


class TestIdentityAtTarget(unittest.TestCase):
    def test_already_at_target_is_byte_identical(self):
        """锚点=当前统计且参数全 0 → 早退，逐字节不变。"""
        img = _skin_rgb(50.0, 20.0, 65.0)
        anchor = skintone.anchor_from_pixels(img, FULL, RIGHT_CHEEK)
        out = skintone.correct_region(img, FULL, RIGHT_CHEEK, anchor, OFF_PARAMS)
        self.assertTrue(np.array_equal(out, img))

class TestRestoreAndBias(unittest.TestCase):
    def test_restore_recovers_filtered_hue(self):
        """滤镜把 h 转偏 −10° 后，零参数校正应把中位 h 拉回锚点 ±0.6°。"""
        src = _skin_rgb(50.0, 20.0, 65.0, seed=11)
        anchor = skintone.anchor_from_pixels(src, FULL, RIGHT_CHEEK)
        filtered = _rotate_hue(src, -10.0)
        out = skintone.correct_region(filtered, FULL, RIGHT_CHEEK, anchor, OFF_PARAMS)
        s = _median_stats(out, CORE)
        self.assertLess(abs(_wrap(s["hue"] - anchor.hue)), 0.6)

    def test_bias_pushes_toward_yellow(self):
        """hue_shift=+3 → 结果中位 h 应落在锚点+3 附近（方向性：更黄）。"""
        src = _skin_rgb(50.0, 20.0, 65.0, seed=12)
        anchor = skintone.anchor_from_pixels(src, FULL, RIGHT_CHEEK)
        filtered = _rotate_hue(src, -10.0)
        out = skintone.correct_region(
            filtered, FULL, RIGHT_CHEEK, anchor,
            skintone.SkinParams(hue_shift=3.0, chroma=0.0, brighten=0.0, blush=0.0),
        )
        s = _median_stats(out, CORE)
        self.assertLess(abs(_wrap(s["hue"] - (anchor.hue + 3.0))), 0.8)

    def test_blush_raises_cheek_a(self):
        """blush>0 → 颊部 a* 中位应高于全脸 a* 中位（嫩红集中在苹果肌）。"""
        src = _skin_rgb(50.0, 20.0, 65.0, seed=13)
        anchor = skintone.anchor_from_pixels(src, FULL, RIGHT_CHEEK)
        out = skintone.correct_region(
            src, FULL, RIGHT_CHEEK, anchor,
            skintone.SkinParams(hue_shift=0.0, chroma=0.0, brighten=0.0, blush=1.5),
        )
        all_a = _median_stats(out, CORE)
        cheek_a = _median_stats(out, CORE, RIGHT_CHEEK)
        # 全脸 a 基本不变（只有颊部 +blush），颊部应高出 blush 的大部分
        self.assertGreater(cheek_a["cheek_a"] - all_a["a"], 0.6)


class TestChromaAdditive(unittest.TestCase):
    def test_additive_shift_preserves_sd(self):
        """加性平移（不是比例缩放）：校正前后彩度标准差几乎不变。"""
        src = _skin_rgb(50.0, 18.0, 65.0, seed=14)
        anchor = skintone.anchor_from_pixels(src, FULL, RIGHT_CHEEK)
        filtered = _rotate_hue(src, 0.0)  # 只走 Lab 往返
        before = colortransfer.rgb_to_lab(filtered)[FULL > 0][:, 1:3]
        sd_before = float(np.std(np.hypot(before[:, 0], before[:, 1])))
        out = skintone.correct_region(
            filtered, FULL, RIGHT_CHEEK, anchor,
            skintone.SkinParams(hue_shift=0.0, chroma=3.0, brighten=0.0, blush=0.0),
        )
        after = colortransfer.rgb_to_lab(out)[CORE][:, 1:3]
        sd_after = float(np.std(np.hypot(after[:, 0], after[:, 1])))
        self.assertLess(abs(sd_after - sd_before), 0.5)


class TestGenderTier(unittest.TestCase):
    """性别侧重（FEAT-209 / 2026-11-26 修订）：男性档只去掉嫩红，白度照用户档位。"""

    def test_female_keeps_user_params(self):
        p = skintone.SkinParams(hue_shift=4.0, chroma=2.0, brighten=3.0, blush=2.5)
        self.assertEqual(skintone.for_gender(p, True), p)

    def test_male_drops_blush_keeps_whitening(self):
        """FEAT-223：白度/白黄不因性别打折 —— 滑条是显式用户意图。"""
        p = skintone.SkinParams(hue_shift=4.0, chroma=-1.5, brighten=3.0, blush=2.5)
        male = skintone.for_gender(p, False)
        self.assertEqual(male.hue_shift, p.hue_shift)
        self.assertEqual(male.chroma, p.chroma)
        self.assertEqual(male.brighten, p.brighten)
        self.assertEqual(male.blush, 0.0)

    def test_male_whitening_matches_female(self):
        """同一档位下两性亮起量一致（旧实现男档只有 40%，用户口径「没效果」）。"""
        img = _skin_rgb(50.0, 20.0, 62.0, seed=31)
        anchor = skintone.anchor_from_pixels(img, FULL, RIGHT_CHEEK)
        p = skintone.SkinParams.from_raw({"brighten": 4.0})
        outs = []
        for long_hair in (True, False):
            out = skintone.correct_region(
                img, FULL, RIGHT_CHEEK, anchor, skintone.for_gender(p, long_hair)
            )
            outs.append(float(colortransfer.rgb_to_lab(out)[..., 0][CORE].mean()))
        self.assertLess(abs(outs[0] - outs[1]), 0.05)
        # 满幅白皙要有可见量级（旧实现只有 ~1.5 L*）
        self.assertGreater(outs[0] - colortransfer.rgb_to_lab(img)[..., 0][CORE].mean(), 3.0)

    def test_male_still_restores_original_hue(self):
        """男性档不做偏置，但「还原」由锚点差算出 —— 仍要把偏色拉回原图。"""
        src = _skin_rgb(50.0, 20.0, 65.0, seed=21)
        anchor = skintone.anchor_from_pixels(src, FULL, RIGHT_CHEEK)
        filtered = _rotate_hue(src, -10.0)
        male = skintone.for_gender(skintone.SkinParams(), False)
        out = skintone.correct_region(filtered, FULL, RIGHT_CHEEK, anchor, male)
        s = _median_stats(out, CORE)
        self.assertLess(abs(_wrap(s["hue"] - anchor.hue)), 0.6)
        # 男性档不加嫩红：颊部与全脸的 a* 差值在校正前后基本不变
        before = _median_stats(filtered, CORE)
        before_cheek = _median_stats(filtered, CORE, RIGHT_CHEEK)["cheek_a"]
        after_cheek = _median_stats(out, CORE, RIGHT_CHEEK)["cheek_a"]
        gap_before = before_cheek - before["a"]
        gap_after = after_cheek - s["a"]
        self.assertLess(abs(gap_after - gap_before), 0.4)


class TestBrightenCurve(unittest.TestCase):
    """提亮曲线（FEAT-209）：中间调拿满权重，高光仍完全保护。"""

    def test_midtone_gets_full_amount(self):
        img = _skin_rgb(50.0, 20.0, 60.0, seed=22)
        anchor = skintone.anchor_from_pixels(img, FULL, RIGHT_CHEEK)
        out = skintone.correct_region(
            img, FULL, RIGHT_CHEEK, anchor,
            skintone.SkinParams(hue_shift=0.0, chroma=0.0, brighten=2.0, blush=0.0),
        )
        before = colortransfer.rgb_to_lab(img)[..., 0][CORE].mean()
        after = colortransfer.rgb_to_lab(out)[..., 0][CORE].mean()
        # L≈60 落在全量带（≤L_FULL=70）：抬升量应接近标称 2.0，而不是旧的 ~1.0
        self.assertGreater(after - before, 1.6)


class TestDarken(unittest.TestCase):
    """压暗（brighten < 0，交互简化 2026-11-26）：中间调拿满权重，深阴影完全保护。"""

    def test_negative_brighten_is_not_noop(self):
        """负提亮必须被识别为有效操作（守卫 is_noop 的 abs 判断）。"""
        self.assertFalse(
            skintone.SkinParams(hue_shift=0.0, chroma=0.0, brighten=-2.0, blush=0.0).is_noop()
        )

    def test_darken_midtone_gets_full_amount(self):
        img = _skin_rgb(50.0, 20.0, 60.0, seed=22)
        anchor = skintone.anchor_from_pixels(img, FULL, RIGHT_CHEEK)
        out = skintone.correct_region(
            img, FULL, RIGHT_CHEEK, anchor,
            skintone.SkinParams(hue_shift=0.0, chroma=0.0, brighten=-2.0, blush=0.0),
        )
        before = colortransfer.rgb_to_lab(img)[..., 0][CORE].mean()
        after = colortransfer.rgb_to_lab(out)[..., 0][CORE].mean()
        # L≈60 在全量带（≥L_DARK_FULL=30）：压暗量应接近标称 -2.0（与提亮镜像）
        self.assertLess(after - before, -1.6)

    def test_shadow_protected(self):
        """L ≤ L_DARK_SAFE 的深阴影：brighten 不压暗（其余量不动时逐字节不变）。"""
        img = _skin_rgb(50.0, 20.0, 65.0, seed=24)
        img = img.astype(np.float32).copy()
        img[40:80, 40:120] = 30.0           # 一块深阴影（L*≈11，≤L_DARK_SAFE=22）
        img = np.clip(img + 0.5, 0, 255).astype(np.uint8)
        anchor = skintone.anchor_from_pixels(img, FULL, RIGHT_CHEEK)
        out = skintone.correct_region(
            img, FULL, RIGHT_CHEEK, anchor,
            skintone.SkinParams(hue_shift=0.0, chroma=0.0, brighten=-2.0, blush=0.0),
        )
        diff = np.abs(out.astype(np.int16) - img.astype(np.int16)).max(axis=2)
        self.assertEqual(int(diff[40:80, 40:120].max()), 0)


class TestToneContract(unittest.TestCase):
    """双契约 from_raw（交互简化 2026-11-26 + 用户口径「自然白」）：

    - 单滑条契约（无 hue_shift/chroma 键）：偏置随 brighten 联动推导；
    - 旧四参契约（显式 hue_shift/chroma）：原样夹取，本地美颜档位不受影响。
    """

    def test_single_slider_neutral(self):
        p = skintone.SkinParams.from_raw({"brighten": 0, "blush": 0.15})
        self.assertEqual(p.hue_shift, 0.0)
        self.assertEqual(p.chroma, 0.0)
        self.assertEqual(p.brighten, 0.0)
        self.assertEqual(p.blush, 0.15)

    def test_single_slider_whiten_derives_natural_bias(self):
        # brighten=+4（最白）→ 白黄 + 白净：色相往黄，彩度往**下**收
        p = skintone.SkinParams.from_raw({"brighten": 4.0})
        self.assertAlmostEqual(p.hue_shift, skintone.WHITEN_HUE, places=6)
        self.assertAlmostEqual(p.chroma, skintone.WHITEN_CHROMA, places=6)
        self.assertLess(p.chroma, 0.0, "白皙必须是降饱和（白净），增饱和会显得更红")
        # 半幅 → 线性减半：幅度小=偏置轻，保证「自然白」而非干提曝光
        half = skintone.SkinParams.from_raw({"brighten": 2.0})
        self.assertAlmostEqual(half.hue_shift, skintone.WHITEN_HUE * 0.5, places=6)
        self.assertAlmostEqual(half.chroma, skintone.WHITEN_CHROMA * 0.5, places=6)

    def test_whiten_renders_higher_and_less_saturated(self):
        """白皙的可见口径：L 上去、C 下来（旧实现 C 反而 +1.5，看着更红）。"""
        img = _skin_rgb(50.0, 20.0, 62.0, seed=32)
        anchor = skintone.anchor_from_pixels(img, FULL, RIGHT_CHEEK)
        out = skintone.correct_region(
            img, FULL, RIGHT_CHEEK, anchor, skintone.SkinParams.from_raw({"brighten": 4.0})
        )
        before = colortransfer.rgb_to_lab(img)[CORE]
        after = colortransfer.rgb_to_lab(out)[CORE]
        dL = float(after[:, 0].mean() - before[:, 0].mean())
        dC = float(np.hypot(after[:, 1], after[:, 2]).mean()
                   - np.hypot(before[:, 1], before[:, 2]).mean())
        self.assertGreater(dL, 3.0)
        self.assertLess(dC, -0.8)

    def test_single_slider_darken_derives_warm_tan(self):
        # brighten=-4（最黑）→ 反向收白黄（负偏红棕）+ 轻微增饱和（晒黑暖调，不偏灰）
        p = skintone.SkinParams.from_raw({"brighten": -4.0})
        self.assertAlmostEqual(p.hue_shift, -skintone.DARKEN_HUE, places=6)
        self.assertAlmostEqual(p.chroma, skintone.DARKEN_CHROMA, places=6)
        self.assertEqual(p.brighten, -4.0)

    def test_single_slider_blush_defaults_5_percent(self):
        p = skintone.SkinParams.from_raw({"brighten": 1.0})
        self.assertAlmostEqual(p.blush, 0.15, places=6)   # 0~3 量程的 5%

    def test_legacy_contract_unchanged(self):
        """显式四键（本地美颜档位 / 旧存档）不做联动，原样夹取。"""
        p = skintone.SkinParams.from_raw(
            {"hue_shift": 3.0, "chroma": 1.5, "brighten": 2.2, "blush": 1.8}
        )
        self.assertEqual((p.hue_shift, p.chroma, p.brighten, p.blush), (3.0, 1.5, 2.2, 1.8))


class TestCheekFeather(unittest.TestCase):
    """颊部硬边（FEAT-209）：嫩红必须软边，矩形边界两侧不能出现阶跃色块。"""

    def test_blush_boundary_is_soft(self):
        img = _skin_rgb(50.0, 20.0, 65.0, seed=23)
        anchor = skintone.anchor_from_pixels(img, FULL, RIGHT_CHEEK)
        p = skintone.SkinParams(hue_shift=0.0, chroma=0.0, brighten=0.0, blush=3.0)
        out = skintone.correct_region(img, FULL, RIGHT_CHEEK, anchor, p)
        d = colortransfer.rgb_to_lab(out)[..., 1] - colortransfer.rgb_to_lab(img)[..., 1]
        h, w = d.shape
        col = int(0.46 * (w - 1))
        yy = np.arange(h)[:, None]
        band = yy > int(0.42 * h)
        inside = band & (np.arange(w)[None, :] >= col - 2) & (np.arange(w)[None, :] < col)
        outside = band & (np.arange(w)[None, :] >= col) & (np.arange(w)[None, :] < col + 2)
        step = float(d[inside].mean() - d[outside].mean())
        self.assertLess(abs(step), 0.6)


class TestGuards(unittest.TestCase):
    def test_outside_mask_byte_identical(self):
        """掩码外像素逐字节不变（头发/衣物/背景安全的硬约束）。"""
        src = _skin_rgb(50.0, 20.0, 65.0, seed=15)
        anchor = skintone.anchor_from_pixels(src, FULL, RIGHT_CHEEK)
        mask = np.zeros(FULL.shape, dtype=np.float32)
        mask[:, : 110] = 1.0
        cheek = skintone.cheek_region(FULL.shape)
        out = skintone.correct_region(
            src, mask, cheek, anchor,
            skintone.SkinParams(hue_shift=5.0, chroma=2.0, brighten=2.0, blush=2.0),
        )
        diff = np.abs(out.astype(np.int16) - src.astype(np.int16)).max(axis=2)
        self.assertEqual(int(diff[mask <= 0].max()), 0)

    def test_highlight_protected(self):
        """L ≥ L_SAFE 的反光像素：brighten 不提亮（其余量不动时逐字节不变）。"""
        img = _skin_rgb(50.0, 20.0, 65.0, seed=16)
        img = img.astype(np.float32).copy()
        img[40:80, 40:120] = 245.0          # 一块高光斑
        img = np.clip(img + 0.5, 0, 255).astype(np.uint8)
        anchor = skintone.anchor_from_pixels(img, FULL, RIGHT_CHEEK)
        out = skintone.correct_region(
            img, FULL, RIGHT_CHEEK, anchor,
            skintone.SkinParams(hue_shift=0.0, chroma=0.0, brighten=2.0, blush=0.0),
        )
        diff = np.abs(out.astype(np.int16) - img.astype(np.int16)).max(axis=2)
        self.assertEqual(int(diff[40:80, 40:120].max()), 0)

    def test_low_chroma_pixels_not_tinted(self):
        """C < C_LOW 的灰区不参与色相旋转与色度平移。"""
        img = _skin_rgb(50.0, 20.0, 65.0, seed=17)
        img = img.astype(np.float32).copy()
        img[40:80, 40:120] = 200.0          # 一块低彩度斑（反光）
        img = np.clip(img + 0.5, 0, 255).astype(np.uint8)
        anchor = skintone.anchor_from_pixels(img, FULL, RIGHT_CHEEK)
        out = skintone.correct_region(
            img, FULL, RIGHT_CHEEK, anchor,
            skintone.SkinParams(hue_shift=6.0, chroma=4.0, brighten=0.0, blush=0.0),
        )
        diff = np.abs(out.astype(np.int16) - img.astype(np.int16)).max(axis=2)
        self.assertLessEqual(int(diff[40:80, 40:120].max()), 1)

    def test_hue_chroma_correction_is_idempotent(self):
        """校正到位后二次应用（同锚点）不再漂移：中位 h/C 变化 < 0.3。"""
        src = _skin_rgb(50.0, 20.0, 65.0, seed=18)
        anchor = skintone.anchor_from_pixels(src, FULL, RIGHT_CHEEK)
        filtered = _rotate_hue(src, -10.0)
        p = skintone.SkinParams(hue_shift=3.0, chroma=1.5, brighten=0.0, blush=0.0)
        once = skintone.correct_region(filtered, FULL, RIGHT_CHEEK, anchor, p)
        twice = skintone.correct_region(once, FULL, RIGHT_CHEEK, anchor, p)
        s1 = _median_stats(once, CORE)
        s2 = _median_stats(twice, CORE)
        self.assertLess(abs(_wrap(s2["hue"] - s1["hue"])), 0.3)
        self.assertLess(abs(s2["chroma"] - s1["chroma"]), 0.3)

    def test_params_clamped(self):
        raw = {"hue_shift": 99, "chroma": -99, "brighten": 50, "blush": "abc"}
        p = skintone.SkinParams.from_raw(raw)
        self.assertEqual(p.hue_shift, 8.0)
        self.assertEqual(p.chroma, -6.0)
        self.assertEqual(p.brighten, 4.0)
        self.assertEqual(p.blush, 0.15)     # 非法回落默认（中性亮度 + 5% 红嫩）
        # 双向值域下界（压暗侧）同样要夹取
        neg = skintone.SkinParams.from_raw({"brighten": -50})
        self.assertEqual(neg.brighten, -4.0)

    def test_wrap_deg(self):
        self.assertAlmostEqual(skintone.wrap_deg(20.0), 20.0)
        self.assertAlmostEqual(skintone.wrap_deg(400.0), 40.0)
        self.assertAlmostEqual(skintone.wrap_deg(-350.0), 10.0)
        self.assertAlmostEqual(skintone.wrap_deg(-190.0), 170.0)

    def test_correction_amounts_wrap(self):
        """锚点 h=10、当前 h=350 → dh 应为 +20（最短弧），不是 -340。"""
        anchor = skintone.SkinAnchor(hue=10.0, chroma=20.0, cheek_a=14.0)
        cur = {
            "hue": 350.0, "chroma": 20.0, "cheek_a": 14.0,
            "mean_a": 20.0 * np.cos(np.radians(350.0)),
            "mean_b": 20.0 * np.sin(np.radians(350.0)),
        }
        p = skintone.SkinParams(hue_shift=0.0, chroma=0.0, brighten=0.0, blush=0.0)
        dh, dax, day = skintone.correction_amounts(anchor, cur, p)
        self.assertAlmostEqual(dh, 20.0, places=4)
        self.assertAlmostEqual(dax, 0.0, places=3)
        self.assertAlmostEqual(day, 0.0, places=3)


class TestMeituWhiten(unittest.TestCase):
    """白皙档对齐美图秀秀「白皙」（2026-11-27）。

    锁定四件事：量级（够白）、方向（够净）、层次（阴影更透）、不越界
    （高光/掩码外/黝黑侧一律不受新逻辑污染）。
    所有数字都是本机实测，改常量前后差异见 `skintone.WHITEN_*` 的注释。
    """

    # 满幅白皙的两条取值路径：单滑条联动推导 / 前端「白皙」档位显式四键
    DERIVED = skintone.SkinParams.from_raw({"brighten": 4.0})
    FAIR = skintone.SkinParams.from_raw(
        {"hue_shift": 3.0, "chroma": -2.2, "brighten": 3.4, "blush": 0.7}
    )

    def _two_tone(self, light_lo: float, chroma_lo: float,
                  light_hi: float, chroma_hi: float):
        """造「左半一块低 L/C、右半一块高 L/C」的双区图 + 两块内部取样掩码。"""
        hi = _skin_rgb(50.0, chroma_hi, light_hi, seed=41)
        lo = _skin_rgb(50.0, chroma_lo, light_lo, seed=42)
        img = hi.copy()
        img[40:80, 40:120] = lo[40:80, 40:120]
        m_lo = np.zeros(FULL.shape, dtype=bool)
        m_lo[45:75, 45:115] = True      # 左块内部（避开 2px 拼接缝与羽化带）
        m_hi = np.zeros(FULL.shape, dtype=bool)
        m_hi[45:75, 130:200] = True
        return img, m_lo, m_hi

    def _run(self, img, p):
        anchor = skintone.anchor_from_pixels(img, FULL, RIGHT_CHEEK)
        return skintone.correct_region(img, FULL, RIGHT_CHEEK, anchor, p)

    def test_brighten_zero_byte_identical(self):
        """回归守卫：brighten=0 时逐字节不变（默认档不能漂移）。

        新增的补光/相对收全部挂在 t_w = max(0, brighten/TONE_SPAN) 上，
        t_w=0 → 三项同时归零，明度与彩度都退回旧路径。
        """
        img = _skin_rgb(50.0, 20.0, 62.0, seed=32)
        anchor = skintone.anchor_from_pixels(img, FULL, RIGHT_CHEEK)
        out = skintone.correct_region(img, FULL, RIGHT_CHEEK, anchor, OFF_PARAMS)
        self.assertTrue(np.array_equal(out, img))
        # 单滑条契约下 brighten=0 也必须是恒等（联动偏置同样归零）
        p0 = skintone.SkinParams.from_raw({"brighten": 0.0, "blush": 0.0})
        self.assertEqual((p0.hue_shift, p0.chroma, p0.brighten, p0.blush), (0.0, 0.0, 0.0, 0.0))
        self.assertTrue(np.array_equal(
            skintone.correct_region(img, FULL, RIGHT_CHEEK, anchor, p0), img
        ))

    def test_whiten_brightens_more_than_before(self):
        """白皙侧比改动前更白：中间调 dL ≥ 5.0（旧实测 +4.03，用户口径「不够」）。"""
        img = _skin_rgb(50.0, 20.0, 62.0, seed=32)
        for tag, p in (("derived", self.DERIVED), ("fair-preset", self.FAIR)):
            out = self._run(img, p)
            before = colortransfer.rgb_to_lab(img)[CORE][:, 0].mean()
            after = colortransfer.rgb_to_lab(out)[CORE][:, 0].mean()
            with self.subTest(tier=tag):
                self.assertGreater(after - before, 5.0 if tag == "derived" else 4.3)

    def test_whiten_pulls_chroma_harder_and_proportionally(self):
        """彩度收得更干净：ΔC ≤ -2.4（旧 -1.15），且**相对收**（高彩度收得更多）。

        相对收存在的理由：白皙＝白净，越红的像素收得越多；统一平移虽然也能压低
        总量，但会把本就淡的区域一起拖灰，而且收不出层次。
        """
        img = _skin_rgb(50.0, 20.0, 62.0, seed=32)
        out = self._run(img, self.DERIVED)
        before = colortransfer.rgb_to_lab(img)[CORE]
        after = colortransfer.rgb_to_lab(out)[CORE]
        dC = float(np.hypot(after[:, 1], after[:, 2]).mean()
                   - np.hypot(before[:, 1], before[:, 2]).mean())
        self.assertLessEqual(dC, -2.4, f"白皙彩度收得不够（实测 {dC:.2f}）")

        # 高彩度（C≈25）与低彩度（C≈8）两块：前者 ΔC 必须明显更大
        img2, m_lo, m_hi = self._two_tone(60.0, 8.0, 60.0, 25.0)
        out2 = self._run(img2, self.DERIVED)
        cb = colortransfer.rgb_to_lab(img2)
        ca = colortransfer.rgb_to_lab(out2)
        Cb = np.hypot(cb[..., 1], cb[..., 2])
        Ca = np.hypot(ca[..., 1], ca[..., 2])
        d_hi = float((Ca - Cb)[m_hi].mean())
        d_lo = float((Ca - Cb)[m_lo].mean())
        self.assertLess(d_hi, 0.0)
        self.assertLess(d_lo, 0.0)
        self.assertGreater(abs(d_hi), abs(d_lo) + 1.0,
                           f"相对收没生效：高彩度 {d_hi:.2f} vs 低彩度 {d_lo:.2f}")

    def test_shadow_area_brightens_more_than_midtone(self):
        """「透亮」：L≈35 的阴影提亮量 ≥ 同图 L≈65 中间调的 1.15 倍。

        纯线性提亮会让两者比例 = 1.0（旧实测 0.97~1.00），整脸被抬成一片平白；
        补光项 (1 - L/L_FULL) 专门把差别拉开，同时不碰高光。
        """
        img, m_shadow, m_mid = self._two_tone(35.0, 16.0, 65.0, 16.0)
        out = self._run(img, self.DERIVED)
        L0 = colortransfer.rgb_to_lab(img)[..., 0]
        L1 = colortransfer.rgb_to_lab(out)[..., 0]
        d_shadow = float((L1 - L0)[m_shadow].mean())
        d_mid = float((L1 - L0)[m_mid].mean())
        self.assertGreater(d_shadow, 0.0)
        self.assertGreater(d_mid, 0.0)
        self.assertGreaterEqual(d_shadow / d_mid, 1.15,
                                f"阴影不够透：{d_shadow:.2f} / {d_mid:.2f}")

    def test_highlight_still_frozen(self):
        """高光保护不放松：L ≥ L_SAFE 的区域在白皙侧也不提亮（逐字节不变）。

        用显式四键把色相/彩度偏置关掉，只剩明度路径 —— 这一断言直接证明
        提亮增益与补光项在 w=0 / shadow_w=0 处都是 0。
        """
        img = _skin_rgb(50.0, 20.0, 65.0, seed=16)
        img = img.astype(np.float32).copy()
        img[40:80, 40:120] = 245.0          # 高光斑（L*≈96，远高于 L_SAFE=78）
        img = np.clip(img + 0.5, 0, 255).astype(np.uint8)
        out = self._run(
            img, skintone.SkinParams(hue_shift=0.0, chroma=0.0, brighten=4.0, blush=0.0)
        )
        diff = np.abs(out.astype(np.int16) - img.astype(np.int16)).max(axis=2)
        self.assertEqual(int(diff[40:80, 40:120].max()), 0)

        # 联动契约下 a*/b* 会被色相/彩度偏置改动（那不是明度），所以不能要求
        # 逐字节相等。真正的证据：把三把白皙侧旋钮归零后，高光区**逐字节不变**
        # —— 提亮增益与补光项在高光处必须严格为 0，不靠容差蒙过去。实测残留
        # 的 dL ≤ 0.15 全部来自彩度变化后的 8bit 舍入，不是提亮。
        saved = (skintone.WHITEN_GAIN, skintone.WHITEN_SHADOW_BOOST,
                 skintone.WHITE_CHROMA_RATIO)
        try:
            skintone.WHITEN_GAIN = 0.0
            skintone.WHITEN_SHADOW_BOOST = 0.0
            skintone.WHITE_CHROMA_RATIO = 0.0
            out2 = self._run(img, self.DERIVED)
        finally:
            (skintone.WHITEN_GAIN, skintone.WHITEN_SHADOW_BOOST,
             skintone.WHITE_CHROMA_RATIO) = saved
        out3 = self._run(img, self.DERIVED)
        self.assertTrue(np.array_equal(
            out2[40:80, 40:120], out3[40:80, 40:120]
        ), "白皙侧增益/补光/相对收漏进了高光区")
        dL = np.abs(colortransfer.rgb_to_lab(out3)[..., 0]
                    - colortransfer.rgb_to_lab(img)[..., 0])
        self.assertLess(float(dL[40:80, 40:120].max()), 0.3,
                        "高光区明度只应剩 8bit 舍入噪声")

    def test_outside_mask_still_byte_identical(self):
        """掩码外零改动仍成立（白皙侧量级加大后也不能漏到背景）。"""
        src = _skin_rgb(50.0, 20.0, 62.0, seed=15)
        mask = np.zeros(FULL.shape, dtype=np.float32)
        mask[:, :110] = 1.0
        anchor = skintone.anchor_from_pixels(src, mask, RIGHT_CHEEK)
        out = skintone.correct_region(src, mask, RIGHT_CHEEK, anchor, self.DERIVED)
        diff = np.abs(out.astype(np.int16) - src.astype(np.int16)).max(axis=2)
        self.assertEqual(int(diff[mask <= 0].max()), 0)

    def test_darken_side_unpolluted(self):
        """黝黑侧（brighten=-4）与改动前一致：L 下降 ≥1.6、色相负偏（红棕）。

        三重守卫：偏置符号不变；实测明度确实压下来；把三个白皙侧常量归零后
        输出逐字节一致 —— 证明压暗路径根本没吃到新逻辑。
        """
        p = skintone.SkinParams.from_raw({"brighten": -4.0})
        self.assertLess(p.hue_shift, 0.0, "黝黑侧必须负偏红棕，不能跟白皙共用正偏")
        self.assertGreater(p.chroma, 0.0, "黝黑侧轻微增饱和（晒黑暖调，不偏灰）")

        img = _skin_rgb(50.0, 20.0, 62.0, seed=36)
        out = self._run(img, p)
        before = colortransfer.rgb_to_lab(img)[CORE]
        after = colortransfer.rgb_to_lab(out)[CORE]
        dL = float(after[:, 0].mean() - before[:, 0].mean())
        self.assertLessEqual(dL, -1.6, f"压暗量不足（实测 {dL:.2f}）")
        dh = float(np.degrees(np.arctan2(after[:, 2].mean(), after[:, 1].mean()))
                   - np.degrees(np.arctan2(before[:, 2].mean(), before[:, 1].mean())))
        self.assertLess(dh, 0.0, "黝黑侧色相应往红棕（h 减小），不是往黄")

        # 白皙侧三把旋钮全部归零 → 压暗结果必须逐字节不变
        saved = (skintone.WHITEN_GAIN, skintone.WHITEN_SHADOW_BOOST,
                 skintone.WHITE_CHROMA_RATIO)
        try:
            skintone.WHITEN_GAIN = 0.0
            skintone.WHITEN_SHADOW_BOOST = 0.0
            skintone.WHITE_CHROMA_RATIO = 0.0
            out_zeroed = self._run(img, p)
        finally:
            (skintone.WHITEN_GAIN, skintone.WHITEN_SHADOW_BOOST,
             skintone.WHITE_CHROMA_RATIO) = saved
        self.assertTrue(np.array_equal(out, out_zeroed),
                        "压暗侧被白皙侧的新逻辑污染了")


class TestWhiteLift(unittest.TestCase):
    """「提亮」（lift，白色色阶，2026-12-20）：只提高段皮肤明度，默认 0 = 逐字节不变。"""

    def _run(self, img, p):
        anchor = skintone.anchor_from_pixels(img, FULL, RIGHT_CHEEK)
        return skintone.correct_region(img, FULL, RIGHT_CHEEK, anchor, p)

    def test_default_zero_is_byte_identical(self):
        p0 = skintone.SkinParams.from_raw({"brighten": 0, "blush": 0})
        self.assertEqual(p0.lift, 0.0)
        img = _skin_rgb(50.0, 20.0, 62.0, seed=51)
        out = self._run(img, skintone.SkinParams(brighten=0.0, blush=0.0, lift=0.0))
        self.assertTrue(np.array_equal(out, img), "lift=0 必须与改动前逐字节一致")

    def test_lift_raises_whites_more_than_low_mid(self):
        """高段的增幅要明显大于低段 —— 否则它只是第二个「白皙」滑条。"""
        def _dL(light: float) -> float:
            img = _skin_rgb(50.0, 20.0, light, seed=52)
            out = self._run(img, skintone.SkinParams(brighten=0.0, blush=0.0, lift=4.0))
            b = colortransfer.rgb_to_lab(img)[CORE][:, 0].mean()
            a = colortransfer.rgb_to_lab(out)[CORE][:, 0].mean()
            return float(a - b)

        d_hi = _dL(80.0)
        d_lo = _dL(45.0)
        self.assertGreater(d_hi, 3.0, f"满幅提亮对高段增幅不足（实测 {d_hi:.2f}）")
        self.assertLess(d_lo, d_hi * 0.35, f"低段不该被明显抬高（低 {d_lo:.2f} vs 高 {d_hi:.2f}）")

    def test_lift_soft_ceiling_keeps_detail(self):
        """亮肤上拉满也不推成死白：L 有软肩上限，截断率不暴增。"""
        img = _skin_rgb(50.0, 18.0, 86.0, seed=53)
        out = self._run(img, skintone.SkinParams(brighten=0.0, blush=0.0, lift=4.0))
        lab_b = colortransfer.rgb_to_lab(img)[CORE][:, 0]
        lab_a = colortransfer.rgb_to_lab(out)[CORE][:, 0]
        self.assertGreater(float(lab_a.mean() - lab_b.mean()), 1.0, "亮肤没被提亮")
        self.assertLessEqual(float(lab_a.max()), skintone.L_LIFT_CEIL + 1.0,
                             "超过白色色阶软肩上界（会推成死白）")
        clip_rate = float((out.min(axis=2) >= 255).mean())
        self.assertLess(clip_rate, 0.02, f"截断率过高（{clip_rate:.3f}）")

    def test_lift_clamped_and_both_contracts(self):
        self.assertEqual(skintone.SkinParams.from_raw({"lift": 99}).lift, 4.0)
        self.assertEqual(skintone.SkinParams.from_raw({"lift": -5}).lift, 0.0)
        self.assertEqual(skintone.SkinParams.from_raw({"lift": "abc"}).lift, 0.0)
        legacy = skintone.SkinParams.from_raw(
            {"hue_shift": 3.0, "chroma": 1.5, "brighten": 2.2, "blush": 1.8, "lift": 2.0})
        self.assertEqual(legacy.lift, 2.0, "旧四参契约也要认识 lift")
        p = skintone.SkinParams(brighten=0.0, blush=0.0, lift=2.0)
        self.assertFalse(p.is_noop(), "lift 不能算 noop")
        self.assertEqual(skintone.for_gender(p, False).lift, 2.0, "男性侧也要保留白度提亮")

    def test_catalog_exposes_lift_slider(self):
        import json as _json, os as _os
        root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
        with open(_os.path.join(root, "ai_studio", "op_catalog.json"), encoding="utf-8") as fh:
            cat = _json.load(fh)
        spec = next(o for o in cat["ops"] if o["id"] == "skin_tone")["params"]["lift"]
        self.assertEqual((spec["type"], spec["min"], spec["max"], spec["default"]),
                         ("range", 0, 4, 0))
        self.assertEqual(spec["label"], "提亮")


if __name__ == "__main__":
    unittest.main()
