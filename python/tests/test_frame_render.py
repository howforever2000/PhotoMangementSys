"""加边框渲染器（FEAT-256）的几何 / 占位符 / 透明区守卫。

三条最容易静默出错的约定，全部钉死：
  1. 画布尺寸只由「长边 + 比例」决定（预览与出图共用同一算法，换尺寸版式不变）；
  2. 占位符：EXIF 有的填真值、没有的**保留 `{xxx}` 原文**（而不是悄悄变空白）；
  3. `contain` 适配在框内留出的空白必须保持**底色**——旧实现在这里把整个框的
     alpha 写成 255，留白被当成照片内容画成两条黑边（实测截图可见）。
"""
import os
import sys
import unittest

from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from ai_studio import frame_render as fr  # noqa: E402

FIXTURE = os.path.join(ROOT, "test_fixture_photos", "IMG_0001_camera.jpg")


def _solid(w: int, h: int, color=(200, 40, 40)) -> Image.Image:
    return Image.new("RGB", (w, h), color)


class TestCanvasSize(unittest.TestCase):
    def test_horizontal_ratio(self):
        self.assertEqual(fr.canvas_size({"ratio": "3:2", "longEdge": 3000}, 1.5), (3000, 2000))

    def test_vertical_ratio_uses_long_side_for_height(self):
        w, h = fr.canvas_size({"ratio": "4:5", "longEdge": 3000}, 0.75)
        self.assertEqual(h, 3000)
        self.assertEqual(w, 2400)

    def test_photo_ratio_follows_source(self):
        self.assertEqual(fr.canvas_size({"ratio": "photo", "longEdge": 1200}, 2.0), (1200, 600))

    def test_long_edge_clamped(self):
        _w, h = fr.canvas_size({"ratio": "1:1", "longEdge": 999999}, 1.0)
        self.assertLessEqual(h, 12000)


class TestTokens(unittest.TestCase):
    def test_unknown_token_kept_verbatim(self):
        self.assertEqual(fr.apply_tokens("{camera} / x", {"date": "2024"}), "{camera} / x")

    def test_known_token_replaced_case_insensitively(self):
        self.assertEqual(fr.apply_tokens("{DATE}", {"date": "2024-12-21"}), "2024-12-21")

    def test_unclosed_brace_is_literal(self):
        self.assertEqual(fr.apply_tokens("{camera", {"camera": "X"}), "{camera")

    @unittest.skipUnless(os.path.isfile(FIXTURE), "缺少测试素材")
    def test_read_tokens_from_fixture(self):
        t = fr.read_tokens(FIXTURE)
        self.assertEqual(t.get("date"), "2023-01-15")
        self.assertEqual(t.get("time"), "10:30")
        self.assertEqual(t.get("iso"), "ISO 400")


class TestRender(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.join(ROOT, "_frame_test_src.jpg")
        _solid(900, 600).save(self.tmp, "JPEG", quality=92)

    def tearDown(self):
        if os.path.exists(self.tmp):
            os.remove(self.tmp)

    def test_contain_leaves_background_not_black(self):
        # 方框 + 3:2 照片 → contain 会在上下留白：留白必须是**画布底色**
        # （longEdge 下限是 600，这里用 600 以内的合法值）
        doc = {
            "ratio": "1:1",
            "bg": "#ffffff",
            "longEdge": 600,
            "elements": [{"type": "photo", "x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8, "fit": "contain"}],
        }
        img = fr.render(doc, [(0, self.tmp)])
        self.assertEqual(img.size, (600, 600))
        # 框内 60..540，贴图后照片高 320 居中 → 照片占 140..460
        self.assertEqual(img.getpixel((300, 90)), (255, 255, 255), "框内留白不能是黑边")
        self.assertEqual(img.getpixel((10, 300)), (255, 255, 255))
        r, g, _b = img.getpixel((300, 300))
        self.assertGreater(r, 150, "照片区域应真的贴上图")
        self.assertLess(g, 110)

    def test_cover_fills_box(self):
        doc = {
            "ratio": "1:1",
            "bg": "#ffffff",
            "longEdge": 600,
            "elements": [{"type": "photo", "x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8, "fit": "cover"}],
        }
        img = fr.render(doc, [(0, self.tmp)])
        r, g, b = img.getpixel((300, 90))
        self.assertGreater(r, 150, "cover 时框内应被照片铺满（红色）")
        self.assertLess(g, 110)

    def test_zero_opacity_element_skipped(self):
        doc = {
            "ratio": "1:1",
            "bg": "#ffffff",
            "longEdge": 600,
            "elements": [{"type": "rect", "x": 0, "y": 0, "w": 1, "h": 1, "fill": "#000000", "opacity": 0}],
        }
        img = fr.render(doc, [(0, self.tmp)])
        # opacity 0 曾经被 `or 1` 误读成 1（0 是合法值）——这条钉住修复
        self.assertEqual(img.getpixel((10, 10)), (255, 255, 255))

    def test_empty_layout_still_produces_photo(self):
        img = fr.render({"ratio": "3:2", "bg": "#ffffff", "longEdge": 600, "elements": []}, [(0, self.tmp)])
        self.assertEqual(img.size, (600, 400))
        r, _g, _b = img.getpixel((300, 200))
        self.assertGreater(r, 150, "空布局应兜底画一张照片，而不是纯底色")


if __name__ == "__main__":
    unittest.main()
