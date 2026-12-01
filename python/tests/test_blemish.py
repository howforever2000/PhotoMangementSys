"""祛痘 / 去红印（效果1：磨皮 + 质感）的守卫单测。

钉死的语义（破了就是「默认没祛痘」或「把毛孔也磨掉了」）：

  1. **amount=0 = 恒等**：通过量为 0 时逐字节不变（不做无谓的 Lab 往返）。
  2. **掩码外零改动**：掩码只覆盖左半时，右半逐字节不变（硬约束）。
  3. **红印被收**：a* 明显偏高的斑块，处理后 a* 相对周围皮肤的**偏移**显著缩小；
     偏移越小收得越少（软过渡，不是二值判断）。
  4. **暗斑被提**：L* 明显偏低的斑块被拉回局部均值；通过量越大提得越多。
  5. **保毛孔（最关键）**：1px 周期的 ±5 L* 细纹在整块皮肤上处理后高频能量保留
     ≥85% —— 说明毛孔/噪点没有被当成痘印抹掉。
  6. **端到端**：`smooth_skin` 默认参数下斑块区的高频对比明显下降，而不含斑的
     皮肤区高频能量保留 ≥85%。
  7. **参数夹取**：amount 传负数 / 超 1 / 非法字符串都不抛异常，负数=不变。

关于测试用的斑块强度（重要，别当成随手编的数）：
    判据阈值 `RED_THRESH=3.0` / `DARK_THRESH=4.5` 是「相对局部均值的偏移量」，
    而修正量是 `(局部均值 - 原值) * alpha * amount`，`alpha` 上限 1、`amount=0.65`。
    因此**结构上限**就在 43% 左右：即便 alpha 打满，暗斑只能收回
    `0.65 * (局部均值-原值)/(底色-原值)` ≈ 0.65*0.65 ≈ 42%。
    想让一个「a* 只偏 6」的斑收掉 45% 在数学上做不到（实测 13%），
    所以本文件用**真实量级**的痘印做正向断言：红印 a* +30、暗斑 L* -30
    （实际照片里新鲜红印的 a* 能到 40+，痘坑阴影 L* 差 20~40 很常见），
    同时用 `test_mild_blotch_is_graded_partial` 把「轻微偏移只做柔和部分修正」
    这条设计取舍也钉住 —— 免得以后有人为了凑数把阈值压到 0.5 去炸整张脸。
"""
import os
import sys
import unittest

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from ai_studio import blemish, colortransfer, skinretouch  # noqa: E402

# ---- 测试画布：260x260，斑块挂在中心，左上角留一块「干净皮肤」当基线 ----------
SIDE = 260
CENTER = SIDE // 2
CY = CX = CENTER
YY, XX = np.mgrid[0:SIDE, 0:SIDE]
D2 = (YY - CY) ** 2.0 + (XX - CX) ** 2.0

# 斑块尺度与主半径的关系：直径 ≈ 1.2r 落在判据窗口内（毛孔的 10 倍量级）
BLEMISH_R = 16.0
BLOTCH_RAD = 0.6 * BLEMISH_R
CLEAN = np.zeros((SIDE, SIDE), dtype=bool)
CLEAN[6:56, 6:56] = True                     # 干净皮肤基线区（离斑块很远）
INNER = np.zeros((SIDE, SIDE), dtype=bool)
INNER[4:SIDE - 4, 4:SIDE - 4] = True         # 评估区内缩 4px，避开边缘填充
FULL = np.ones((SIDE, SIDE), dtype=np.float32)


def _skin(light: float = 65.0, chroma: float = 20.0, hue_deg: float = 50.0,
          seed: int = 2026) -> np.ndarray:
    """造一张 L/C/h 已知的「皮肤」底：带轻微渐变与噪声（不是均匀色块）。

    渐变很关键：局部均值若处处相同，「回归局部均值」就退化成「拉向固定色值」，
    测不出低频明暗层次是否被保住。
    """
    rng = np.random.default_rng(seed)
    ang = np.radians(hue_deg)
    lab = np.stack([
        np.full((SIDE, SIDE), light, dtype=np.float32)
        + (XX / SIDE - 0.5) * 4.0 + rng.normal(0.0, 0.6, (SIDE, SIDE)),
        np.full((SIDE, SIDE), chroma * np.cos(ang), dtype=np.float32)
        + rng.normal(0.0, 0.4, (SIDE, SIDE)),
        np.full((SIDE, SIDE), chroma * np.sin(ang), dtype=np.float32)
        + rng.normal(0.0, 0.4, (SIDE, SIDE)),
    ], axis=-1)
    return colortransfer.lab_to_rgb(lab)


SKIN = _skin()
SKIN_LAB = colortransfer.rgb_to_lab(SKIN).astype(np.float32)
BASE_L = float(SKIN_LAB[..., 0].mean())
BASE_A = float(SKIN_LAB[..., 1].mean())


def _blotch(da: float = 0.0, dL: float = 0.0, rad: float = BLOTCH_RAD):
    """在一块皮肤的中央叠加圆形局部偏移（a* 偏红 / L* 偏暗），返回 (图, 斑块布尔掩码)。"""
    inside = D2 <= rad * rad
    lab = colortransfer.rgb_to_lab(SKIN).astype(np.float32)
    lab[..., 0] += dL * inside
    lab[..., 1] += da * inside
    return colortransfer.lab_to_rgb(lab), inside


def _red_drop(img: np.ndarray, inside: np.ndarray,
              amount: float = blemish.DEFAULT_AMOUNT) -> float:
    """斑块区 a* 相对干净皮肤的**偏移**被收掉了多少比例（0~1）。"""
    out = blemish.retouch_blemishes(img, FULL, amount, radius=BLEMISH_R)
    a0 = colortransfer.rgb_to_lab(img)[..., 1]
    a1 = colortransfer.rgb_to_lab(out)[..., 1]
    base = float(a0[CLEAN].mean())
    return float((a0[inside].mean() - a1[inside].mean()) / (a0[inside].mean() - base))


def _dark_rise(img: np.ndarray, inside: np.ndarray,
               amount: float = blemish.DEFAULT_AMOUNT) -> float:
    """暗斑区 L* 向干净皮肤方向回升了多少比例（0~1）。"""
    out = blemish.retouch_blemishes(img, FULL, amount, radius=BLEMISH_R)
    l0 = colortransfer.rgb_to_lab(img)[..., 0]
    l1 = colortransfer.rgb_to_lab(out)[..., 0]
    base = float(l0[CLEAN].mean())
    return float((l1[inside].mean() - l0[inside].mean()) / (base - l0[inside].mean()))


def _lap_energy(rgb_u8: np.ndarray, region: np.ndarray) -> float:
    """灰度拉普拉斯绝对值均值 = 这块区域的「高频能量」（毛孔/纹理的量化口径）。"""
    g = rgb_u8.astype(np.float32).mean(axis=2)
    lap = np.abs(4.0 * g[1:-1, 1:-1] - g[:-2, 1:-1] - g[2:, 1:-1]
                 - g[1:-1, :-2] - g[1:-1, 2:])
    return float(lap[region[1:-1, 1:-1]].mean())


def _pores_image() -> np.ndarray:
    """造 1px 周期的高频条纹皮肤（±5 L*，横竖叠加）= 毛孔/噪点的最坏情况。"""
    strip = np.where(XX % 2 == 0, 5.0, -5.0) + np.where(YY % 2 == 0, 1.0, -1.0)
    lab = colortransfer.rgb_to_lab(SKIN).astype(np.float32)
    lab[..., 0] += strip
    return colortransfer.lab_to_rgb(lab)


class TestIdentity(unittest.TestCase):
    def test_amount_zero_is_byte_identical(self):
        """amount=0 → 早退，逐字节不变（不做无谓的 Lab 往返）。"""
        img, _ = _blotch(da=30.0)
        out = blemish.retouch_blemishes(img, FULL, 0.0, radius=BLEMISH_R)
        self.assertTrue(np.array_equal(out, img))

    def test_empty_mask_is_byte_identical(self):
        """mask 全 0 → 早退，逐字节不变。"""
        img, _ = _blotch(da=30.0)
        out = blemish.retouch_blemishes(img, np.zeros_like(FULL), 0.65, radius=BLEMISH_R)
        self.assertTrue(np.array_equal(out, img))

    def test_smooth_skin_strength_zero_is_byte_identical(self):
        """磨皮拉到 0 = 完全不处理（含祛痘）：保持既有早退语义。"""
        img, _ = _blotch(da=30.0)
        out = skinretouch.smooth_skin(img, FULL, 0.0, 3.0, 0.55)
        self.assertTrue(np.array_equal(out, img))

    def test_blur_f_zero_radius_is_identity(self):
        """blur_f 的 radius<=0 契约：原值返回 float32（skinretouch 复用它，签名不能漂）。"""
        arr = SKIN_LAB[..., 0].copy()
        out = blemish.blur_f(arr, 0.0)
        self.assertEqual(out.dtype, np.float32)
        self.assertTrue(np.array_equal(out, arr.astype(np.float32)))


class TestMaskRespected(unittest.TestCase):
    def test_outside_half_mask_byte_identical(self):
        """掩码只覆盖左半：右半（含头发/背景语义）逐字节不变。"""
        img, _ = _blotch(da=30.0)
        mask = np.zeros_like(FULL)
        mask[:, :SIDE // 2] = 1.0
        out = blemish.retouch_blemishes(img, mask, 0.65, radius=BLEMISH_R)
        diff = np.abs(out.astype(np.int16) - img.astype(np.int16)).max(axis=2)
        self.assertEqual(int(diff[mask <= 0].max()), 0)


class TestRedBlotch(unittest.TestCase):
    def test_strong_red_mark_is_reduced(self):
        """a* 明显偏高的红印（+30）：相对周围皮肤的偏移收掉 ≥45%。"""
        img, inside = _blotch(da=30.0)
        drop = _red_drop(img, inside)
        self.assertGreaterEqual(drop, 0.45, f"红印只收掉了 {drop * 100:.1f}%")

    def test_mild_blotch_is_graded_partial(self):
        """轻微偏移（a*+6）只做柔和的部分修正 —— 这是阈值 3.0 的设计取舍，不是 BUG。

        全量抹平小偏移会把整片皮肤的 a* 纹理也压掉（红润感消失、脸发灰）。
        """
        mild, mild_in = _blotch(da=6.0)
        strong, strong_in = _blotch(da=30.0)
        d_mild = _red_drop(mild, mild_in)
        d_strong = _red_drop(strong, strong_in)
        self.assertGreater(d_mild, 0.0, "轻微红印也必须有反应（否则等于没祛痘）")
        self.assertLess(d_mild, d_strong, "通过量必须随偏移量单调递增（软过渡）")

    def test_far_pixels_untouched(self):
        """离斑块 ≥2×radius 的皮肤：最大像素变化 ≤2 级（不能整片皮肤被顺手改掉）。"""
        img, inside = _blotch(da=30.0)
        out = blemish.retouch_blemishes(img, FULL, blemish.DEFAULT_AMOUNT, radius=BLEMISH_R)
        far = D2 > (2.0 * BLEMISH_R) ** 2
        diff = np.abs(out.astype(np.int16) - img.astype(np.int16)).max(axis=2)
        self.assertLessEqual(int(diff[far].max()), 2)


class TestDarkBlotch(unittest.TestCase):
    def test_dark_mark_is_lifted(self):
        """暗斑（L*-30）向周围皮肤回升 ≥35%（默认通过量 0.65 的结构上限约 43%）。"""
        img, inside = _blotch(dL=-30.0)
        rise = _dark_rise(img, inside)
        self.assertGreaterEqual(rise, 0.35, f"暗斑只回升了 {rise * 100:.1f}%")

    def test_higher_amount_lifts_more(self):
        """通过量越大修得越多（1.0 是上限，不允许出现「调大反而更轻」）。"""
        img, inside = _blotch(dL=-30.0)
        self.assertGreater(_dark_rise(img, inside, 1.0), _dark_rise(img, inside, 0.65))

    def test_mild_dark_spot_graded_partial(self):
        """L* 只偏 8 的轻微暗沉：只做柔和部分修正（同红印的阈值取舍）。"""
        img, inside = _blotch(dL=-8.0)
        rise = _dark_rise(img, inside)
        self.assertGreater(rise, 0.0)
        self.assertLess(rise, 0.15)


class TestPorePreservation(unittest.TestCase):
    def test_one_px_pores_survive_blemish_pass(self):
        """1px 周期 ±5 L* 的高频纹理：反应保留 ≥85%（毛孔不能被当痘印抹掉）。"""
        img = _pores_image()
        out = blemish.retouch_blemishes(img, FULL, blemish.DEFAULT_AMOUNT, radius=BLEMISH_R)
        keep = _lap_energy(out, INNER) / _lap_energy(img, INNER)
        self.assertGreaterEqual(keep, 0.85, f"毛孔高频只保住了 {keep * 100:.1f}%")

    def test_pores_survive_across_radii(self):
        """半径从最小档到最大档都不吃毛孔（判据阈值与半径解耦）。"""
        img = _pores_image()
        for r in (6.0, 12.0, 28.0):
            out = blemish.retouch_blemishes(img, FULL, blemish.DEFAULT_AMOUNT, radius=r)
            keep = _lap_energy(out, INNER) / _lap_energy(img, INNER)
            self.assertGreaterEqual(keep, 0.85, f"radius={r} 时毛孔只保住 {keep * 100:.1f}%")


class TestSmoothSkinEndToEnd(unittest.TestCase):
    def test_patch_contrast_drops_and_plain_skin_keeps_texture(self):
        """端到端：斑块区高频对比明显下降，不含斑的皮肤高频保留 ≥85%。"""
        img, inside = _blotch(da=30.0)
        # 给斑块叠加高频噪点（真实痘印是有纹理的，不是纯色块）
        rng = np.random.default_rng(7)
        lab = colortransfer.rgb_to_lab(img).astype(np.float32)
        lab[..., 0] += inside * rng.normal(0.0, 6.0, (SIDE, SIDE))
        img = colortransfer.lab_to_rgb(lab)

        out = skinretouch.smooth_skin(img, FULL, 0.45, 3.0, 0.55)

        patch_ratio = _lap_energy(out, inside) / _lap_energy(img, inside)
        plain = (D2 > (2.5 * BLEMISH_R) ** 2) & INNER & ~inside
        plain_ratio = _lap_energy(out, plain) / _lap_energy(img, plain)

        self.assertLess(patch_ratio, 0.70, f"斑块高频没被压下去：{patch_ratio * 100:.1f}%")
        self.assertGreaterEqual(plain_ratio, 0.85,
                                f"干净皮肤的高频只保住 {plain_ratio * 100:.1f}%")

    def test_end_to_end_actually_removes_redness(self):
        """端到端也必须真的去红：smooth_skin 默认参数下斑块 a* 偏移要收掉一截。"""
        img, inside = _blotch(da=30.0)
        out = skinretouch.smooth_skin(img, FULL, 0.45, 3.0, 0.55)
        a0 = colortransfer.rgb_to_lab(img)[..., 1]
        a1 = colortransfer.rgb_to_lab(out)[..., 1]
        base = float(a0[CLEAN].mean())
        drop = float((a0[inside].mean() - a1[inside].mean()) / (a0[inside].mean() - base))
        self.assertGreaterEqual(drop, 0.35, f"端到端只收掉 {drop * 100:.1f}% 的红印偏移")


class TestClamp(unittest.TestCase):
    def test_negative_amount_is_noop(self):
        img, _ = _blotch(da=30.0)
        out = blemish.retouch_blemishes(img, FULL, -1.0, radius=BLEMISH_R)
        self.assertTrue(np.array_equal(out, img))

    def test_amount_over_one_clamped(self):
        """amount>1 夹到 1（与 amount=1 结果逐字节一致，不抛异常）。"""
        img, _ = _blotch(da=30.0)
        self.assertTrue(np.array_equal(
            blemish.retouch_blemishes(img, FULL, 5.0, radius=BLEMISH_R),
            blemish.retouch_blemishes(img, FULL, 1.0, radius=BLEMISH_R),
        ))

    def test_invalid_amount_falls_back_to_default(self):
        """非法字符串回落默认档（不抛异常，行为与默认一致）。"""
        img, _ = _blotch(da=30.0)
        self.assertTrue(np.array_equal(
            blemish.retouch_blemishes(img, FULL, "abc", radius=BLEMISH_R),
            blemish.retouch_blemishes(img, FULL, blemish.DEFAULT_AMOUNT, radius=BLEMISH_R),
        ))

    def test_smooth_skin_clamps_strength_and_texture(self):
        """strength/texture 越界不得抛异常（沿用既有夹取语义）。"""
        img, _ = _blotch(da=30.0)
        for strength in (-1.0, 2.0):
            for texture in (-1.0, 2.0):
                out = skinretouch.smooth_skin(img, FULL, strength, 3.0, texture)
                self.assertEqual(out.shape, img.shape)
                self.assertEqual(out.dtype, np.uint8)


class TestRadius(unittest.TestCase):
    def test_radius_hooks_face_width(self):
        """半径挂钩脸宽并夹在 6~28px（斑点是 5~20px 级，物理尺度跟脸走）。"""
        self.assertAlmostEqual(blemish.blemish_radius_for_face(100.0), 6.0)
        self.assertAlmostEqual(blemish.blemish_radius_for_face(200.0), 12.0)
        self.assertAlmostEqual(blemish.blemish_radius_for_face(2000.0), 28.0)

    def test_zero_radius_falls_back(self):
        """radius<=0 时按图幅回落（短边 2%），不得抛异常。"""
        img, _ = _blotch(da=30.0)
        out = blemish.retouch_blemishes(img, FULL, blemish.DEFAULT_AMOUNT, radius=0.0)
        self.assertEqual(out.shape, img.shape)
        self.assertEqual(out.dtype, np.uint8)


if __name__ == "__main__":
    unittest.main()
