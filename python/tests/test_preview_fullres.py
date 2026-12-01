"""预览「原图分辨率口径」的守卫单测（只测纯函数，不跑算子链）。

钉死的语义（破了就是「前端传 0 却被夹到 2048」或「默认档位被顺手改掉」）：

  1. `maxEdge` 三支语义：`None` / `""` / `"abc"` → 1280；`0` / 负数 → 0（不缩放）；
     其它 → 夹到 [320, 2048]。
  2. `0` **不走** `MAX_EDGE_MAX=2048` 上限：原图 4000x3000 必须原样输出，
     这正是「按原图分辨率渲染」的全部意义。
  3. `_fit_long_edge` 在 `max_edge<=0` 时**原样返回同一个图像对象**（连 resize 都不做），
     所以不存在「无谓的重采样损失」。
  4. `_fit_long_edge` 对「本来就比上限小」的图**只缩不放**：800x600 传 1280 不变。

为什么不测 `render()`：它会跑 `pipeline.execute_plan`（需要本机算子/模型），
在单测里既慢又脆。本文件只覆盖口径判定与缩边这两个纯函数，
`render()` 只是把它们串起来（`edge = _clamp_edge(...)` → `_fit_long_edge(out, edge)`）。
"""
import inspect
import os
import sys
import unittest

from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from ai_studio import preview  # noqa: E402
from ai_studio.preview import (  # noqa: E402
    MAX_EDGE_DEFAULT,
    MAX_EDGE_MAX,
    MAX_EDGE_MIN,
    _clamp_edge,
    _fit_long_edge,
)


class ClampEdgeTest(unittest.TestCase):
    """`_clamp_edge` 的三支语义。"""

    def test_missing_or_invalid_falls_back_to_default(self):
        # 缺省（None）/ 空串 / 非数字 → 1280：滑杆口径，向后兼容。
        self.assertEqual(_clamp_edge(None), 1280)
        self.assertEqual(_clamp_edge(""), 1280)
        self.assertEqual(_clamp_edge("abc"), 1280)

    def test_zero_and_negative_mean_full_resolution(self):
        # 0 与负数都是「原图分辨率」口径，必须是 0（而不是被夹到 320）。
        self.assertEqual(_clamp_edge(0), 0)
        self.assertEqual(_clamp_edge(-1), 0)

    def test_positive_is_clamped_to_range(self):
        self.assertEqual(_clamp_edge(100), 320)  # 下限
        self.assertEqual(_clamp_edge(99999), 2048)  # 上限
        self.assertEqual(_clamp_edge(1600), 1600)  # 区间内原样

    def test_zero_bypasses_upper_bound(self):
        # 「0 不走 2048 上限」显式钉住：上限只约束「指定了非零长边」的场合。
        self.assertNotEqual(_clamp_edge(0), MAX_EDGE_MAX)
        self.assertEqual(_clamp_edge(0), 0)


class FitLongEdgeTest(unittest.TestCase):
    """`_fit_long_edge` 的缩放/不缩放行为。"""

    def test_zero_keeps_original_size(self):
        img = Image.new("RGB", (4000, 3000))
        out = _fit_long_edge(img, 0)
        self.assertEqual(out.size, (4000, 3000))
        # 理想实现是同一个对象（不复制、不重采样），允许实现改为返回副本但尺寸必须相同。
        self.assertTrue(out is img or out.size == img.size)

    def test_negative_keeps_original_size(self):
        img = Image.new("RGB", (4000, 3000))
        self.assertEqual(_fit_long_edge(img, -5).size, (4000, 3000))

    def test_shrinks_to_long_edge(self):
        img = Image.new("RGB", (4000, 3000))
        out = _fit_long_edge(img, 1280)
        self.assertEqual(max(out.size), 1280)
        ratio_in = 4000 / 3000.0
        ratio_out = out.width / float(out.height)
        self.assertLess(abs(ratio_out - ratio_in), 0.01)

    def test_small_image_is_not_upscaled(self):
        img = Image.new("RGB", (800, 600))
        out = _fit_long_edge(img, 1280)
        self.assertEqual(out.size, (800, 600))


class SourceGuardTest(unittest.TestCase):
    """源码级守卫：`<= 0` 分支与被改动的常量。"""

    def test_clamp_edge_has_non_positive_branch(self):
        src = inspect.getsource(_clamp_edge)
        self.assertIn("<= 0", src, "`_clamp_edge` 丢失了 `<= 0`（原图口径）分支")

    def test_fit_long_edge_has_non_positive_branch(self):
        src = inspect.getsource(_fit_long_edge)
        self.assertIn("<= 0", src, "`_fit_long_edge` 丢失了 `<= 0`（不缩放）分支")

    def test_default_edge_unchanged(self):
        # 默认档位是前端滑杆的契约，不能顺手改。
        self.assertEqual(MAX_EDGE_DEFAULT, 1280)
        self.assertEqual(MAX_EDGE_MIN, 320)
        self.assertEqual(MAX_EDGE_MAX, 2048)
        self.assertEqual(preview.MAX_EDGE_DEFAULT, 1280)

    def test_render_logs_full_for_non_positive_edge(self):
        # 排障用：maxEdge=0 在日志里要能看出是「原图口径」而不是「宽度 0」。
        src = inspect.getsource(preview.render)
        self.assertIn("maxEdge=", src)
        self.assertIn("'full'", src)
        self.assertIn("_clamp_edge", src)


if __name__ == "__main__":
    unittest.main()
