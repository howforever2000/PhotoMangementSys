"""srccache 解码/缩放缓存的单元测试。

覆盖四条语义（每条都是缓存正确性的硬约束，坏了会静默出错）：
  1. 同一 (源文件 + 长边) 只解码一次；
  2. 返回副本 —— 调用方原地改返回图，不影响缓存里的原图（防「颜色越来越偏」）；
  3. 源文件 mtime 变 → 键变 → 重新解码（防拿旧图冒充新图）；
  4. edge<=0 委托全分辨率 decoded（原图口径）。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image  # noqa: E402

from ai_studio import srccache  # noqa: E402


def make_png(d: str, name: str, size=(40, 30), color=(10, 20, 30)) -> str:
    p = os.path.join(d, name)
    Image.new("RGB", size, color).save(p)
    return p


class TestSrcCache(unittest.TestCase):
    def setUp(self) -> None:
        srccache.clear()
        self.d = tempfile.mkdtemp()

    def tearDown(self) -> None:
        srccache.clear()

    def test_fitted_loader_called_once(self) -> None:
        p = make_png(self.d, "a.png")
        calls = [0]

        def loader() -> Image.Image:
            calls[0] += 1
            return Image.open(p).convert("RGB")

        a = srccache.fitted(p, 1280, loader)
        b = srccache.fitted(p, 1280, loader)
        self.assertEqual(calls[0], 1)
        self.assertEqual(a.size, b.size)

    def test_copy_isolation(self) -> None:
        p = make_png(self.d, "b.png")

        def loader() -> Image.Image:
            return Image.open(p).convert("RGB")

        a = srccache.fitted(p, 1280, loader)
        a.paste((255, 0, 0), (0, 0, 5, 5))  # 改返回的副本
        b = srccache.fitted(p, 1280, loader)
        self.assertEqual(b.getpixel((0, 0)), (10, 20, 30))  # 缓存未被污染

    def test_invalidate_on_mtime(self) -> None:
        p = make_png(self.d, "c.png")
        calls = [0]

        def loader() -> Image.Image:
            calls[0] += 1
            return Image.open(p).convert("RGB")

        srccache.fitted(p, 1280, loader)
        os.utime(p, (1000000000, 1000000000))  # 改 mtime
        srccache.fitted(p, 1280, loader)
        self.assertEqual(calls[0], 2)

    def test_edge0_delegates_decoded(self) -> None:
        p = make_png(self.d, "d.png", (40, 30))
        calls = [0]

        def loader() -> Image.Image:
            calls[0] += 1
            return Image.open(p).convert("RGB")

        a = srccache.fitted(p, 0, loader)
        self.assertEqual(a.size, (40, 30))
        srccache.fitted(p, 0, loader)
        self.assertEqual(calls[0], 1)

    def test_fit_limits_long_edge(self) -> None:
        p = make_png(self.d, "e.png", (2000, 1000))

        def loader() -> Image.Image:
            return Image.open(p).convert("RGB")

        a = srccache.fitted(p, 1280, loader)
        self.assertEqual(max(a.size), 1280)


if __name__ == "__main__":
    unittest.main()
