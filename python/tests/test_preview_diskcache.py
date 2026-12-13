"""preview.render 默认口径的磁盘缓存（跨进程 memo）集成测试。

锁死一件事：同一张图 + 同一计划口径，**即使清空进程内解码缓存（模拟应用重启）**，
第二次预览仍命中磁盘缓存、不再解码，且返回的 data URL 与首次逐字节一致。
"""
import os
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image  # noqa: E402

from ai_studio import preview, previewcache, srccache  # noqa: E402


class TestPreviewDiskCache(unittest.TestCase):
    def setUp(self) -> None:
        srccache.clear()
        self._old_dir = os.environ.get("LUMA_PREVIEW_CACHE_DIR")
        self.d = tempfile.mkdtemp()
        os.environ["LUMA_PREVIEW_CACHE_DIR"] = os.path.join(self.d, "cache")
        self.p = os.path.join(self.d, "p.png")
        rng = np.random.default_rng(11)
        arr = (rng.random((150, 200, 3)) * 255).astype(np.uint8)
        Image.fromarray(arr).save(self.p)
        self._orig = preview._load_source
        self.calls = [0]

        def wrap(path: str) -> Image.Image:
            self.calls[0] += 1
            return self._orig(path)

        preview._load_source = wrap  # type: ignore[assignment]

    def tearDown(self) -> None:
        preview._load_source = self._orig  # type: ignore[assignment]
        srccache.clear()
        if self._old_dir is None:
            os.environ.pop("LUMA_PREVIEW_CACHE_DIR", None)
        else:
            os.environ["LUMA_PREVIEW_CACHE_DIR"] = self._old_dir

    def test_second_render_hits_disk_after_restart(self) -> None:
        r1 = preview.render(self.p, recipe_id="natural", max_edge=1280)
        self.assertTrue(str(r1["image"]).startswith("data:image/jpeg;base64,"))
        self.assertEqual(self.calls[0], 1)
        # 模拟应用重启：进程内解码缓存清空，只剩磁盘缓存
        srccache.clear()
        r2 = preview.render(self.p, recipe_id="natural", max_edge=1280)
        self.assertEqual(self.calls[0], 1, "第二次不应再次解码（应命中磁盘缓存）")
        self.assertIs(r2.get("cached"), True)
        self.assertEqual(r2["image"], r1["image"], "命中磁盘的 data URL 应与首次逐字节一致")
        self.assertEqual(r2["width"], r1["width"])
        # 缓存目录里确实落了一张 jpg
        jpgs = [n for n in os.listdir(previewcache.cache_dir()) if n.endswith(".jpg")]
        self.assertTrue(jpgs, "磁盘缓存目录应有结果文件")

    def test_different_edge_is_cache_miss(self) -> None:
        preview.render(self.p, recipe_id="natural", max_edge=1280)
        before = self.calls[0]
        preview.render(self.p, recipe_id="natural", max_edge=640)  # 口径不同 → 键不同 → 未命中
        self.assertEqual(self.calls[0], before + 1)

    def test_frame_step_output_follows_max_edge(self) -> None:
        """加边框会重画画布（默认长边 3000）：预览仍必须回到 max_edge 口径。

        旧行为：计划含改尺寸的算子时，「降采样执行完就是目标口径」的前提不成立，
        输出会直接是版式自己的长边（前端拿到 3000px 的 data URL，拖滑杆一发就是几 MB）。
        """
        plan = {"intent": "t", "steps": [{"op": "frame", "params": {"layout": ""}}]}
        r = preview.render(self.p, plan=plan, max_edge=320)
        self.assertEqual(max(r["width"], r["height"]), 320)
        self.assertLessEqual(min(r["width"], r["height"]), 320)


if __name__ == "__main__":
    unittest.main()
