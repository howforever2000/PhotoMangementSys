"""拼图链条组件（FEAT-274）的守卫：注册 / 兜底四宫格 / 素材表与当前张的占格语义。

三条最容易静默出错的约定，全部钉死：
  1. 没调过版式时必须兜底成 1:1 四宫格（不能回退成单图加边框，那会让用户
     以为拼图坏了）；素材表里没有的格子**留底色**，不回落当前张
     （BUG-2026-1214-004：早期回落会让 1 张照片变成「四格同一张」）；
  2. 当前张的处理结果占它在素材表里对应的格子（按 source_path 反查），
     其余格子按路径读**原图**（拼图语义是「处理后的这张 + 别的照片原样入格」）；
  3. 版式 JSON 与加边框同权：不能被 500 字截断。
"""
import os
import shutil
import sys
import tempfile
import unittest

from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

FIXTURE = os.path.join(ROOT, "test_fixture_photos", "IMG_0001_camera.jpg")

# 与 ops_local._default_collage_doc 相同的四宫格几何：格子中心（比例）
CELL_CENTERS = [(0.255, 0.255), (0.745, 0.255), (0.255, 0.745), (0.745, 0.745)]


def _solid(w: int, h: int, color) -> Image.Image:
    return Image.new("RGB", (w, h), color)


def _cell_center(img: Image.Image, i: int):
    cx, cy = CELL_CENTERS[i]
    return img.getpixel((int(cx * img.width), int(cy * img.height)))


def _is_bg(px) -> bool:
    """格子是底色（默认四宫格的 #ffffff）：没有素材的格子应为真。"""
    return all(v > 240 for v in px)


class TestCatalog(unittest.TestCase):
    def test_collage_registered_and_local(self):
        from ai_studio import catalog, ops

        self.assertIn("collage", catalog.allowed_ops())
        self.assertIn("collage", catalog.local_ops())
        self.assertIsNotNone(ops.resolve("collage"))

    def test_stage_before_frame(self):
        """后端先拼图、后加边框：拼图 stage 必须小于加边框（90）。"""
        from ai_studio import catalog

        self.assertLess(catalog.stage_of("collage"), catalog.stage_of("frame"))

    def test_long_layout_survives_param_normalization(self):
        from ai_studio import catalog

        raw = '{"elements":[' + ",".join(["{}"] * 800) + "]}"
        self.assertGreater(len(raw), 500)
        out = catalog.norm_params("collage", {"layout": raw})["layout"]
        self.assertEqual(len(out), len(raw))


class TestOpCollage(unittest.TestCase):
    def setUp(self):
        # 临时样图放系统临时目录：不动工作区（工作区只读入，不落测试产物）
        self.tmp = tempfile.mkdtemp(prefix="collage_test_")
        self.paths = []
        colors = [(200, 40, 40), (40, 200, 40), (40, 40, 200), (220, 200, 40)]
        for i, c in enumerate(colors):
            p = os.path.join(self.tmp, f"cell{i}.jpg")
            _solid(600, 400, c).save(p, "JPEG", quality=92)
            self.paths.append(p)
        self.base_img = _solid(600, 400, (20, 20, 20))  # 当前张的处理结果：近黑

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, layout="", table=None):
        from ai_studio.ops_local import op_collage
        from ai_studio.renderopts import RunContext

        ctx = RunContext(source_path=self.paths[0], photo_table=table or {})
        return op_collage(self.base_img, {"layout": layout}, None, ctx)

    def test_empty_layout_falls_back_to_four_grid_and_leaves_rest_blank(self):
        out = self._run()
        self.assertEqual(out.size, (3000, 3000))
        # 没有素材表：只有 0 号格是当前张（近黑），1~3 号格留底色 ——
        # 不能回落成「四格同一张」（BUG-2026-1214-004 / 与前端画布同口径）
        self.assertLess(max(_cell_center(out, 0)), 90, "0 号格应是当前张（近黑）")
        for i in range(1, 4):
            self.assertTrue(_is_bg(_cell_center(out, i)), f"格 {i} 无素材应留底色，实测 {_cell_center(out, i)}")

    def test_current_photo_occupies_its_table_slot(self):
        """当前张在表里是 2 号格 → 2 号格是处理结果，其余格子读原图。"""
        # 打乱素材表：当前张（paths[0]）放到 2 号格
        table = {"0": self.paths[1], "1": self.paths[2], "2": self.paths[0], "3": self.paths[3]}
        out = self._run(table=table)
        self.assertEqual(out.size, (3000, 3000))
        base_px = _cell_center(out, 2)
        self.assertLess(max(base_px), 90, "2 号格应是当前张的处理结果（近黑）")
        # 0 号格 = 绿色原图，1 号格 = 蓝色原图
        g0 = _cell_center(out, 0)[1]
        self.assertGreater(g0, 150, "0 号格应是绿色原图")
        b1 = _cell_center(out, 1)[2]
        self.assertGreater(b1, 150, "1 号格应是蓝色原图")

    def test_missing_disk_photo_leaves_cell_blank(self):
        """表里某条路径失效：那一格留底色，不抛异常、不回落当前张。"""
        table = {"0": self.paths[0], "1": os.path.join(self.tmp, "gone.jpg"), "2": self.paths[2]}
        out = self._run(table=table)
        # 0 号格 = 当前张（近黑），1 号格失效 → 留底色，2 号格 = 蓝色原图
        self.assertLess(max(_cell_center(out, 0)), 90)
        self.assertTrue(_is_bg(_cell_center(out, 1)), "失效素材的格子应留底色")
        b2 = _cell_center(out, 2)[2]
        self.assertGreater(b2, 150, "2 号格应是蓝色原图")

    def test_layout_json_is_used(self):
        """给一份 4:5 版式（在 RATIO_ASPECT 支持表里）→ 尺寸跟版式走。"""
        doc = '{"version":1,"ratio":"4:5","bg":"#ffffff","longEdge":1200,'
        doc += '"elements":[{"type":"photo","x":0.1,"y":0.1,"w":0.8,"h":0.8,"fit":"cover","srcIndex":0}]}'
        out = self._run(layout=doc, table={"0": self.paths[0]})
        self.assertEqual(out.size, (960, 1200))


class TestRenderMixed(unittest.TestCase):
    """render_mixed 的两条铁律：内存图优先、素材超出表长留底色。"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="collage_mixed_")
        self.tmp = os.path.join(self.dir, "mixed.jpg")
        _solid(600, 400, (40, 200, 40)).save(self.tmp, "JPEG", quality=92)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _doc(self):
        els = []
        for i in range(2):
            els.append({"type": "photo", "x": 0.02 + i * 0.49, "y": 0.02, "w": 0.47, "h": 0.47, "fit": "cover", "srcIndex": i})
        return {"version": 1, "ratio": "photo", "bg": "#ffffff", "longEdge": 1200, "elements": els}

    def test_memory_image_wins_over_disk(self):
        from ai_studio import frame_render as fr

        # 同一 srcIndex 两侧都有：内存图（近黑）必须压过盘上的绿图
        out = fr.render_mixed(self._doc(), _solid(600, 400, (20, 20, 20)), 0, [(0, self.tmp)])
        px = out.getpixel((int(0.255 * out.width), int(0.255 * out.height)))
        self.assertLess(max(px), 90, "内存图应优先于盘上同格原图")

    def test_missing_disk_photo_leaves_cell_blank(self):
        from ai_studio import frame_render as fr

        out = fr.render_mixed(self._doc(), _solid(600, 400, (20, 20, 20)), 0, [(1, os.path.join(self.dir, "gone.jpg"))])
        # 素材表只有 0 号（内存图）：1 号格超出表长 → 留底色，不回落当前张
        px = out.getpixel((int(0.745 * out.width), int(0.255 * out.height)))
        self.assertTrue(_is_bg(px), f"1 号格无素材应留底色，实测 {px}")


class TestPipeline(unittest.TestCase):
    def test_pipeline_runs_collage_step(self):
        """链条里跑 collage：出图是 1:1 成品，格子真贴了照片。"""
        from ai_studio import pipeline
        from ai_studio.renderopts import RunContext
        from ai_studio.workflows.base import read_image

        if not os.path.isfile(FIXTURE):
            self.skipTest("缺少测试素材")
        plan = pipeline.validate_plan(
            {"steps": [{"op": "auto_grade", "params": {}}, {"op": "collage", "params": {"layout": ""}}]}
        )
        img = read_image(FIXTURE)
        out = pipeline.execute_plan(img, plan, None, ctx=RunContext(source_path=FIXTURE))
        self.assertEqual(out.size, (3000, 3000))
        # 没有素材表：0 号格是当前张，1~3 号格留底色 —— 不再「四格同一张」
        self.assertFalse(_is_bg(out.getpixel((int(CELL_CENTERS[0][0] * out.width), int(CELL_CENTERS[0][1] * out.height)))), "0 号格应贴了照片")
        for i in range(1, 4):
            cx, cy = CELL_CENTERS[i]
            px = out.getpixel((int(cx * out.width), int(cy * out.height)))
            self.assertTrue(_is_bg(px), f"格 {i} 无素材应留底色，实测 {px}")


if __name__ == "__main__":
    unittest.main()
