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

    def test_read_tokens_from_exif_subifd(self):
        """真机把曝光/光圈/ISO/焦距放在 **Exif 子 IFD（0x8769）**。

        早期实现只读 IFD0 + 只做 `float(v)`，遇到子 IFD 里的有理数元组就读不到，
        版式于是原样印出 `{shutter} · {aperture} · {iso}`（用户实测截图即此）。
        这条钉住「子 IFD + 有理数元组」两种口径都能取到值。
        """
        from PIL.TiffImagePlugin import IFDRational

        tmp = os.path.join(ROOT, "_frame_test_subifd.jpg")
        im = Image.new("RGB", (32, 24), (100, 100, 100))
        exif = Image.Exif()
        exif[0x010F] = "HONOR"
        exif[0x0110] = "MAA-AN10"
        exif[0x8769] = {
            0x829A: IFDRational(1, 250),    # ExposureTime
            0x829D: IFDRational(18, 10),    # FNumber
            0x8827: 800,                    # ISO
            0x920A: IFDRational(56, 10),    # FocalLength
            0x9003: "2026:12:04 14:42:00",  # DateTimeOriginal
        }
        try:
            im.save(tmp, exif=exif)
            t = fr.read_tokens(tmp)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        self.assertEqual(t.get("shutter"), "1/250s")
        self.assertEqual(t.get("aperture"), "f/1.8")
        self.assertEqual(t.get("iso"), "ISO 800")
        self.assertEqual(t.get("focal"), "5.6mm")
        self.assertEqual(t.get("date"), "2026-12-04")
        self.assertEqual(t.get("camera"), "HONOR MAA-AN10")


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


class TestPresets(unittest.TestCase):
    def test_default_layout_lives_in_bottom_band(self):
        """默认版式 = 经典白边，底部必须带拍摄参数（用户明确要求的默认形态）。"""
        doc = fr.default_layout()
        texts = " ".join(str(e.get("text", "")) for e in doc["elements"] if e.get("type") == "text")
        for token in ("{camera}", "{shutter}", "{aperture}", "{iso}", "{focal}"):
            self.assertIn(token, texts, f"默认版式缺占位符 {token}")
        for el in doc["elements"]:
            if el.get("type") == "text":
                self.assertGreaterEqual(float(el["y"]), 0.9, "底部的字应该真的在底部")

    def test_presets_file_is_shared(self):
        items = fr.presets()
        self.assertGreaterEqual(len(items), 5)
        self.assertEqual(items[0]["id"], "classic")

    def test_parse_layout_falls_back_to_default(self):
        n = len(fr.default_layout()["elements"])
        self.assertEqual(len(fr.parse_layout("")["elements"]), n)
        self.assertEqual(len(fr.parse_layout("{not json")["elements"]), n)
        self.assertEqual(len(fr.parse_layout(None)["elements"]), n)
        custom = fr.parse_layout('{"ratio":"1:1","elements":[{"type":"rect","w":1,"h":1}]}')
        self.assertEqual(custom["ratio"], "1:1")
        self.assertEqual(custom["elements"][0]["type"], "rect")


class TestChainOp(unittest.TestCase):
    def test_op_registered_and_local(self):
        from ai_studio import catalog, ops

        self.assertIn("frame", catalog.allowed_ops())
        self.assertIn("frame", catalog.local_ops())
        self.assertIsNotNone(ops.resolve("frame"))

    def test_long_layout_survives_param_normalization(self):
        """版式 JSON 不能被 500 字截断：截断开 = 静默的不可解析步骤。"""
        from ai_studio import catalog

        raw = '{"elements":[' + ",".join(["{}"] * 800) + "]}"
        self.assertGreater(len(raw), 500)
        out = catalog.norm_params("frame", {"layout": raw})["layout"]
        self.assertEqual(len(out), len(raw))

    def test_pipeline_runs_frame_with_source_exif(self):
        """链条里跑 frame：尺寸按版式变、占位符用 ctx.source_path 的 EXIF。"""
        from ai_studio import ops_local, pipeline
        from ai_studio.renderopts import RunContext
        from ai_studio.workflows.base import read_image

        path = os.path.join(ROOT, "test_fixture_photos", "IMG_0001_camera.jpg")
        if not os.path.isfile(path):
            self.skipTest("缺少测试素材")
        plan = pipeline.validate_plan(
            {"steps": [{"op": "auto_grade", "params": {}}, {"op": "frame", "params": {"layout": ""}}]}
        )
        img = read_image(path)
        out = pipeline.execute_plan(img, plan, None, ctx=RunContext(source_path=path))
        # 版式默认「跟随原图」+ 长边 3000：640x480 → 3000x2250
        self.assertEqual(out.size, (3000, 2250))
        # 底部条带里应有文字（非纯底色像素）
        band = out.crop((0, int(out.height * 0.9), out.width, out.height)).convert("L")
        dark = sum(band.histogram()[:200])
        self.assertGreater(dark, 500, "底部应该印上了拍摄参数（文字像素）")

    def test_render_on_does_not_touch_disk(self):
        doc = fr.default_layout()
        out = fr.render_on(_solid(600, 400), doc, {"camera": "X1", "date": "2024-01-01"})
        self.assertEqual(out.mode, "RGB")
        self.assertGreater(out.width, 600)


class TestSprocketHoles(unittest.TestCase):
    """齿孔带（2026-12-13）：几何必须与前端 `holeRects()` 逐条一致。"""

    def test_holes_are_square_and_edge_aligned(self):
        band = fr.hole_rects(2880, 117)
        self.assertGreaterEqual(len(band), 8)
        for hx, hy, hw, hh, _r in band:
            self.assertEqual(hw, hh)
        self.assertEqual(band[0][0], 0.0)
        self.assertAlmostEqual(band[-1][0] + band[-1][2], 2880)
        gaps = [band[i + 1][0] - (band[i][0] + band[i][2]) for i in range(len(band) - 1)]
        for g in gaps:
            self.assertAlmostEqual(g, gaps[0])

    def test_holes_shrink_in_count_when_hole_grows(self):
        self.assertLess(len(fr.hole_rects(2880, 120)), len(fr.hole_rects(2880, 60)))

    def test_holes_degenerate_input_is_empty(self):
        self.assertEqual(fr.hole_rects(0, 0), [])
        self.assertTrue(all(r[2] > 0 and r[3] > 0 for r in fr.hole_rects(10, 1000)))

    def test_ratio_6_5_is_film_strip(self):
        self.assertEqual(fr.canvas_size({"ratio": "6:5", "longEdge": 3000}, 1.5), (3000, 2500))

    def test_film_presets_have_two_perforated_rails(self):
        films = [p for p in fr.presets() if p["id"].startswith("film")]
        # 用户口径（2026-12-13）：胶片只留一档（浅色扫描 / 电影扫描已下线）
        self.assertEqual(len(films), 1)
        for p in films:
            doc = p["doc"]
            self.assertEqual(doc["ratio"], "6:5", p["id"])
            bands = [e for e in doc["elements"] if e.get("type") == "holes"]
            self.assertEqual(len(bands), 2, p["id"])

    def test_film_preset_renders_holes_in_base_color(self):
        """孔是画上去的（不是漏出白底）：取样孔中心，颜色应接近版式里的 fill。"""
        doc = [p for p in fr.presets() if p["id"] == "film"][0]["doc"]
        out = fr.render_on(_solid(600, 400, (60, 60, 60)), doc, {})
        self.assertEqual(out.size, (3000, 2500))
        band = next(e for e in doc["elements"] if e.get("type") == "holes")
        bx = int(round(band["x"] * out.width))
        by = int(round(band["y"] * out.height))
        bw = int(round(band["w"] * out.width))
        bh = int(round(band["h"] * out.height))
        hx, hy, hw, hh, _r = fr.hole_rects(bw, bh)[0]
        px = out.getpixel((bx + int(hx + hw / 2), by + int(hy + hh / 2)))
        self.assertGreater(min(px), 230, f"孔中心应当是亮色，实测 {px}")

    def test_holes_element_type_is_drawn(self):
        doc = {
            "ratio": "1:1",
            "bg": "#000000",
            "longEdge": 600,
            "elements": [{"type": "holes", "x": 0.1, "y": 0.1, "w": 0.8, "h": 0.1, "fill": "#ffffff"}],
        }
        out = fr.render_on(Image.new("RGB", (600, 600), (0, 0, 0)), doc, {})
        # 第一孔中心必须是白的（=真的画了齿孔，而不是被当成未知类型丢掉）
        band = fr.hole_rects(int(0.8 * out.width), int(0.1 * out.height))[0]
        cx = int(0.1 * out.width + band[0] + band[2] / 2)
        cy = int(0.1 * out.height + band[1] + band[3] / 2)
        self.assertGreater(min(out.getpixel((cx, cy))), 200)


class FrameFrostTest(unittest.TestCase):
    """磨砂玻璃边框（2026-12-20）：原图铺满模糊作底 + 中间清晰原图。"""

    def _preset(self):
        hit = [p for p in fr.presets() if p["id"] == "frost"]
        self.assertEqual(len(hit), 1, "缺磨砂玻璃预设 frost")
        return hit[0]["doc"]

    def test_preset_shape(self):
        doc = self._preset()
        photos = [e for e in doc["elements"] if e.get("type") == "photo"]
        self.assertEqual(len(photos), 2)
        bg = next(e for e in photos if (e.get("blur") or 0) > 0)
        fg = next(e for e in photos if not (e.get("blur") or 0))
        self.assertEqual(bg.get("fit"), "cover", "磨砂底必须铺满")
        self.assertGreater(bg["blur"], 0.03)
        self.assertLess(fg["w"], 1.0, "前景要内缩留出磨砂边框")
        self.assertEqual([e for e in doc["elements"] if e.get("type") == "text"], [])

    @staticmethod
    def _checker(w: int, h: int, cell: int = 20) -> Image.Image:
        import numpy as np

        arr = np.zeros((h, w, 3), dtype=np.uint8)
        yy, xx = np.mgrid[0:h, 0:w]
        ck = (((yy // cell) + (xx // cell)) % 2).astype(np.uint8) * 255
        arr[..., 0] = arr[..., 1] = arr[..., 2] = ck
        return Image.fromarray(arr)

    def _doc(self, blur: float, veil: float) -> dict:
        return {
            "ratio": "1:1",
            "bg": "#000000",
            "longEdge": 600,
            "elements": [
                {"type": "photo", "x": 0, "y": 0, "w": 1, "h": 1, "fit": "cover",
                 "blur": blur, "veil": veil, "srcIndex": 0},
                {"type": "photo", "x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5,
                 "fit": "cover", "srcIndex": 0},
            ],
        }

    def test_blur_smooths_border_but_foreground_stays_sharp(self):
        import numpy as np

        img = self._checker(640, 640)
        sharp = np.asarray(fr.render_on(img, self._doc(0.0, 0.0), {}), dtype=np.float32)
        frosted = np.asarray(fr.render_on(img, self._doc(0.12, 0.0), {}), dtype=np.float32)
        # 边框带（左上角未被前景覆盖的一小块）：磨砂后应该被抹平（与锐利底差异大）
        b0 = sharp[10:60, 10:60]
        b1 = frosted[10:60, 10:60]
        self.assertGreater(float(np.abs(b1 - b0).mean()), 10.0,
                           "磨砂底的边框区域应该有明显模糊差异")
        self.assertLess(float(b1.std()), float(b0.std()) * 0.6,
                        "磨砂后边框带的高频对比应明显下降")
        # 前景中心：清晰原图，两个版式应一致（模糊不泄露到前景）
        f0 = sharp[260:340, 260:340]
        f1 = frosted[260:340, 260:340]
        self.assertLess(float(np.abs(f1 - f0).max()), 2.0,
                        "前景清晰图不该被磨砂模糊影响")

    def test_veil_brightens_frosted_glass(self):
        import numpy as np

        img = self._checker(400, 400)
        a = np.asarray(fr.render_on(img, self._doc(0.12, 0.0), {}), dtype=np.float32)
        b = np.asarray(fr.render_on(img, self._doc(0.12, 0.30), {}), dtype=np.float32)
        self.assertGreater(float(b[10:60, 10:60].mean()),
                           float(a[10:60, 10:60].mean()) + 8.0,
                           "泛白蒙层应该把磨砂底提亮")


if __name__ == "__main__":
    unittest.main()