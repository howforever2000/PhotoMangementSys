"""preview.render 走 srccache 的集成测试。

只验证一件事：同一张图 + 同一计划口径连续预览两次，**解码只发生一次**
（第二次命中 srccache，跳过 _load_source 的 24MP 重解码）。
性能本身由探针脚本量化，这里锁死「缓存确实接进了 preview 主流程」。
"""
import os
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image  # noqa: E402

from ai_studio import preview, srccache  # noqa: E402


class TestPreviewSourceCache(unittest.TestCase):
    def setUp(self) -> None:
        srccache.clear()
        self.d = tempfile.mkdtemp()
        self.p = os.path.join(self.d, "p.png")
        rng = np.random.default_rng(7)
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

    def test_second_render_reuses_decode(self) -> None:
        r1 = preview.render(self.p, recipe_id="natural", max_edge=1280)
        r2 = preview.render(self.p, recipe_id="natural", max_edge=1280)
        self.assertEqual(self.calls[0], 1)  # 只解码一次
        self.assertEqual(r1["width"], r2["width"])
        self.assertEqual(r1["height"], r2["height"])


if __name__ == "__main__":
    unittest.main()
