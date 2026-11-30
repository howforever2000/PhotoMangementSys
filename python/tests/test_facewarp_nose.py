"""鼻翼收窄（`facewarp._nose_shrink`）的守卫单测。

钉死的语义：

  1. `nose=0` 逐字节不变 —— 与改动前完全同一条代码路径（这是本仓库的硬纪律：
     新参数默认关闭时，四条配方的出片必须与没有这个参数时逐字节一致）。
  2. 鼻翼跨度单调收窄，且 `nose=0.5` 收窄 ≥8%。
     **这条专门防「位移符号写反」**：写反时鼻子会越调越宽，
     而恒等自检（`nose=0` 出图不变）根本抓不住符号错误
     （BUG-2026-1114-002 就是这么漏过去的）。
  3. 鼻翼以外不动：嘴中心、眼标记的最大像素变化 ≤3 级。
     鼻翼场用的是「加性场 + 椭圆衰减窗」，窗外严格为 0，所以这里应当接近 0 而非「小」。
  4. 夹取：`nose=99` ≡ `nose=0.5`；`nose=-1` ≡ `nose=0`，且都不抛异常。
  5. 强度上限：`nose=0.5` 不抛、形状与 dtype 不变。

为什么用合成脸而不是真实照片：跨度收窄要能量化到百分比，真实照片上没法量，
而合成图能精确控制鼻翼外缘坐标（points[31] / points[35]）与色条位置。
"""
import os
import sys
import unittest

import numpy as np
from PIL import Image, ImageDraw

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from ai_studio import facewarp  # noqa: E402

W, H = 400, 400
SKIN = (90, 90, 90)      # 中性肤色底：白条与它对比足够大，阈值化不会误判
WHITE = (255, 255, 255)

# 鼻翼外缘（68 点的 31 / 35）与色条：三者严格同一列，跨度才好量
NOSE_CX, NOSE_CY = 220, 230
WING_L, WING_R = 190, 250          # 31 / 35 的 x → wing_r = 30
BAR_HALF = 1                       # 竖直色条半宽（3px 宽，近似一个「点」的映射）
# 量跨度用的高度带：覆盖色条主体，避开鼻翼上下的模糊过渡
BAND_Y = (212, 248)


def _points() -> np.ndarray:
    """造一张 400×400 合成脸的 68 点。

    脸宽（points[16].x - points[0].x）= 340 - 100 = 240，必须 ≥ `_MIN_PIXELS`(120)，
    否则 `reshape` 直接原样返回、后面的度量全成了假绿。
    68 个点一个不漏地给值：留 0 会把 (0,0) 带进 ROI 框，把位移场推到边上。
    """
    pts = np.zeros((68, 2), dtype=np.float64)

    # 下颌线 0~16：以 (220, 250) 为中心、rx=120 ry=100 的下半椭圆，8 号是下巴尖
    for i in range(17):
        theta = np.pi - i * (np.pi / 16.0)
        pts[i] = (220 + 120 * np.cos(theta), 250 + 100 * np.sin(theta))

    # 眉毛 17~26
    for i in range(5):
        pts[17 + i] = (130 + i * 17, 160)
        pts[22 + i] = (240 + i * 17, 160)

    # 鼻梁 27~30（27 上端 → 30 鼻尖）
    pts[27] = (220, 170)
    pts[28] = (220, 185)
    pts[29] = (220, 200)
    pts[30] = (220, 215)

    # 鼻底 31~35：31 / 35 是鼻翼外缘，横向半径恰好 30
    pts[31] = (WING_L, NOSE_CY)
    pts[32] = (205, 238)
    pts[33] = (220, 240)
    pts[34] = (235, 238)
    pts[35] = (WING_R, NOSE_CY)

    # 双眼 36~47：左右各一个水平六边形（只用来放「不许动」的标记）
    for i, (dx, dy) in enumerate([(-26, 0), (-14, -8), (8, -8), (20, 0), (8, 8), (-14, 8)]):
        pts[36 + i] = (176 + dx, 190 + dy)
    for i, (dx, dy) in enumerate([(-26, 0), (-14, -8), (8, -8), (20, 0), (8, 8), (-14, 8)]):
        pts[42 + i] = (264 + dx, 190 + dy)

    # 外唇 48~59 / 内唇 60~67：椭圆环
    for i in range(12):
        theta = i * (2 * np.pi / 12.0)
        pts[48 + i] = (220 + 35 * np.cos(theta), 290 + 18 * np.sin(theta))
    for i in range(8):
        theta = i * (2 * np.pi / 8.0)
        pts[60 + i] = (220 + 22 * np.cos(theta), 290 + 10 * np.sin(theta))

    return pts


def _image() -> Image.Image:
    """中性肤色底 + 鼻翼两条高对比竖直白条 + 嘴/眼标记点（看不见的位移也要能测）。"""
    arr = np.zeros((H, W, 3), dtype=np.uint8)
    arr[:, :] = SKIN
    img = Image.fromarray(arr)
    draw = ImageDraw.Draw(img)
    for cx in (WING_L, WING_R):
        draw.rectangle([cx - BAR_HALF, BAND_Y[0] + 8, cx + BAR_HALF, BAND_Y[1] - 8], fill=WHITE)
    # 嘴中心标记（鼻翼窗外）
    draw.rectangle([218, 288, 222, 292], fill=WHITE)
    # 双眼标记（鼻翼窗外）
    draw.rectangle([148, 188, 152, 192], fill=WHITE)
    draw.rectangle([288, 188, 292, 192], fill=WHITE)
    return img


def _wing_span(img: Image.Image) -> float:
    """量两条色条**中心列**的水平距离（越大 = 鼻翼越宽）。

    用「灰度超出阈值的量」做权重而不是硬阈值计数：色条边缘被双线性插值糊开时，
    半亮像素按比例计入，中心列不会被推偏（硬阈值会让细条的质心一跳一跳）。
    """
    arr = np.asarray(img, dtype=np.float32)
    band = arr[BAND_Y[0]:BAND_Y[1]].mean(axis=2)
    weight = np.clip(band - 128.0, 0.0, None).sum(axis=0).astype(np.float64)
    xs = np.arange(weight.size, dtype=np.float64)
    left = xs < NOSE_CX
    right = ~left
    lc = float((xs[left] * weight[left]).sum() / max(weight[left].sum(), 1e-9))
    rc = float((xs[right] * weight[right]).sum() / max(weight[right].sum(), 1e-9))
    return rc - lc


class TestNoseIsIdentityAtZero(unittest.TestCase):
    """默认 0 = 完全不处理。"""

    def test_zero_nose_matches_no_nose_call(self):
        img = _image()
        pts = _points()
        out = np.asarray(facewarp.reshape(img, pts, slim=0, eyes=0, nose=0))
        ref = np.asarray(facewarp.reshape(img, pts, slim=0, eyes=0))
        self.assertTrue(np.array_equal(out, ref))
        # 也要求与**原图**逐字节一致：早退分支必须真的原样返回
        self.assertTrue(np.array_equal(out, np.asarray(img)))

    def test_zero_nose_does_not_change_other_params_output(self):
        """瘦脸 + 大眼同时开着时，加一个 nose=0 也必须是逐字节相同（配方纪律）。"""
        img = _image()
        pts = _points()
        with_nose = np.asarray(facewarp.reshape(img, pts, slim=0.3, eyes=0.2, nose=0))
        without = np.asarray(facewarp.reshape(img, pts, slim=0.3, eyes=0.2))
        self.assertTrue(np.array_equal(with_nose, without))


class TestNoseSpanShrinks(unittest.TestCase):
    """跨度单调收窄 —— 这条专抓「符号写反」（写反会变宽）。"""

    def test_face_width_above_min_pixels(self):
        """预热自检：脸太小的话 reshape 会早退，后面的度量全是假绿。"""
        pts = _points()
        self.assertGreaterEqual(pts[16][0] - pts[0][0], 200)
        self.assertGreaterEqual(pts[16][0] - pts[0][0], facewarp._MIN_PIXELS)

    def test_span_monotonically_narrows(self):
        img = _image()
        pts = _points()
        spans = []
        for nose in (0.0, 0.1, 0.25, 0.5):
            out = facewarp.reshape(img, pts, slim=0, eyes=0, nose=nose)
            spans.append(_wing_span(out))
        base = spans[0]
        for prev, cur in zip(spans, spans[1:]):
            self.assertLess(cur, prev, f"跨度未单调递减：{spans}")
        shrink = (base - spans[-1]) / base
        print(f"\n[鼻翼跨度] base={base:.2f}px "
              f"nose=0.1→{spans[1]:.2f} nose=0.25→{spans[2]:.2f} nose=0.5→{spans[3]:.2f} "
              f"收窄={shrink * 100:.2f}%")
        self.assertGreaterEqual(shrink, 0.08, f"nose=0.5 收窄不足 8%（实测 {shrink:.3%}）")

    def test_half_strength_is_narrower_than_quarter(self):
        img = _image()
        pts = _points()
        q = _wing_span(facewarp.reshape(img, pts, slim=0, eyes=0, nose=0.25))
        h = _wing_span(facewarp.reshape(img, pts, slim=0, eyes=0, nose=0.5))
        self.assertLess(h, q)


class TestOutsideNoseUntouched(unittest.TestCase):
    """鼻翼窗外严格为 0：嘴、眼区域不许有任何像素变化。"""

    def _diff_at(self, box, nose=0.5):
        img = _image()
        pts = _points()
        out = np.asarray(facewarp.reshape(img, pts, slim=0, eyes=0, nose=nose), dtype=np.int16)
        base = np.asarray(img, dtype=np.int16)
        x1, y1, x2, y2 = box
        return int(np.abs(out[y1:y2, x1:x2] - base[y1:y2, x1:x2]).max())

    def test_mouth_marker_untouched(self):
        self.assertLessEqual(self._diff_at((210, 280, 232, 300)), 3)

    def test_eye_markers_untouched(self):
        self.assertLessEqual(self._diff_at((140, 180, 160, 200)), 3)
        self.assertLessEqual(self._diff_at((280, 180, 300, 200)), 3)

    def test_nose_region_actually_changes(self):
        """反向自检：鼻翼区域内必须有变化，否则上面几条「不动」等于没修也没测。"""
        self.assertGreater(self._diff_at((WING_L - 10, BAND_Y[0], WING_R + 10, BAND_Y[1])), 20)


class TestNoseClamp(unittest.TestCase):
    """越界夹取：不抛异常，且与边界值同结果。"""

    def test_over_cap_equals_cap(self):
        img = _image()
        pts = _points()
        huge = np.asarray(facewarp.reshape(img, pts, slim=0, eyes=0, nose=99))
        cap = np.asarray(facewarp.reshape(img, pts, slim=0, eyes=0, nose=0.5))
        self.assertTrue(np.array_equal(huge, cap))

    def test_negative_equals_zero(self):
        img = _image()
        pts = _points()
        neg = np.asarray(facewarp.reshape(img, pts, slim=0, eyes=0, nose=-1))
        zero = np.asarray(facewarp.reshape(img, pts, slim=0, eyes=0, nose=0))
        self.assertTrue(np.array_equal(neg, zero))
        self.assertTrue(np.array_equal(neg, np.asarray(img)))

    def test_garbage_value_falls_back_to_zero(self):
        """非数值走 `_clamp01` 的 default 分支：回到 0，不抛。"""
        img = _image()
        out = np.asarray(facewarp.reshape(img, _points(), slim=0, eyes=0, nose="abc"))
        self.assertTrue(np.array_equal(out, np.asarray(img)))


class TestNoseAtCap(unittest.TestCase):
    """强度上限：不抛，形状与 dtype 不变。"""

    def test_shape_and_dtype_preserved(self):
        img = _image()
        out = facewarp.reshape(img, _points(), slim=0, eyes=0, nose=0.5)
        arr = np.asarray(out)
        self.assertEqual(arr.shape, (H, W, 3))
        self.assertEqual(arr.dtype, np.uint8)

    def test_combined_with_slim_and_eyes(self):
        """三项全开也不抛、形状不变（合成位移场一起过 border_falloff + 应变限制）。"""
        out = facewarp.reshape(_image(), _points(), slim=0.5, eyes=0.3, nose=0.5)
        arr = np.asarray(out)
        self.assertEqual(arr.shape, (H, W, 3))
        self.assertEqual(arr.dtype, np.uint8)

    def test_original_image_not_mutated(self):
        img = _image()
        before = np.asarray(img).copy()
        facewarp.reshape(img, _points(), slim=0, eyes=0, nose=0.5)
        self.assertTrue(np.array_equal(np.asarray(img), before))


if __name__ == "__main__":
    unittest.main()
