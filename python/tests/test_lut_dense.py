"""A2 导出降密：`lutcube.dense_scope` 切换高密度查表边长的契约测试。

锁三件事：
1) `dense_scope` 只在**当前线程**生效、退出即还原（预览 97 与导出 65 并发互不影响）；
2) 缓存键含 d —— 先按 97 建过的表，在 65 下不会被错误复用（口径错位回归）；
3) 65³ 相对教科书三线性基准的色差仍在可接受范围（均值 < 2 级、p99 有界）。
"""
from __future__ import annotations

import os
import sys
import threading
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_studio import autograde, lutcube  # noqa: E402


def synth(h: int = 120, w: int = 160) -> np.ndarray:
    """平滑 RGB 渐变（含跨通道混合），用于比较不同密度查表的色差。"""
    ys = np.linspace(0, 255, h, dtype=np.float32)[:, None]
    xs = np.linspace(0, 255, w, dtype=np.float32)[None, :]
    r = np.broadcast_to(xs, (h, w))
    g = np.broadcast_to(ys, (h, w))
    b = 0.5 * (r + g)
    return np.clip(np.stack([r, g, b], axis=-1) + 0.5, 0, 255).astype(np.uint8)


class TestDenseScope(unittest.TestCase):
    def setUp(self) -> None:
        lutcube._DENSE_CACHE.clear()
        lutcube._DENSE_U8_CACHE.clear()
        self.arr = synth()
        self.stats = autograde.analyze(self.arr, style="natural", strength=1.0)
        self.lut = autograde.build_lut(self.stats, size=33)  # (lut[33,33,33,3], 33)

    def test_default_is_97_and_scope_overrides(self) -> None:
        self.assertEqual(lutcube.current_dense(), 97)
        with lutcube.dense_scope(65) as d:
            self.assertEqual(d, 65)
            self.assertEqual(lutcube.current_dense(), 65)
        self.assertEqual(lutcube.current_dense(), 97)

    def test_scope_is_thread_local(self) -> None:
        seen: dict[str, int] = {}

        def worker() -> None:
            seen["d"] = lutcube.current_dense()

        with lutcube.dense_scope(65):
            t = threading.Thread(target=worker)
            t.start()
            t.join()
        # 主线程在 65 作用域内，另一线程仍是默认 97（contextvars 隔离）
        self.assertEqual(seen["d"], 97)

    def test_cache_keyed_by_density(self) -> None:
        # 先按默认 97 套用（建 97 表），再在 65 下套用：不得命中 97 缓存，边长应为 65
        _ = lutcube.apply_cube(self.arr, self.lut, 1.0)
        with lutcube.dense_scope(65):
            _ = lutcube.apply_cube(self.arr, self.lut, 1.0)
            key = ("h", lutcube._lut_digest(self.lut[0]), self.lut[1])
            _flat, d = lutcube._dense_u8(self.lut[0], self.lut[1], 1.0, key)
        self.assertEqual(d, 65)

    def test_65_close_to_trilinear(self) -> None:
        ref = lutcube._apply_trilinear(self.arr, self.lut[0], self.lut[1], 1.0)
        with lutcube.dense_scope(97):
            out97 = lutcube.apply_cube(self.arr, self.lut, 1.0)
        with lutcube.dense_scope(65):
            out65 = lutcube.apply_cube(self.arr, self.lut, 1.0)
        d97 = np.abs(out97.astype(np.int16) - ref.astype(np.int16))
        d65 = np.abs(out65.astype(np.int16) - ref.astype(np.int16))
        # 65 相对三线性基准仍可接受：均值 < 2 级、p99 < 12 级
        self.assertLess(float(d65.mean()), 2.0)
        self.assertLess(float(np.percentile(d65, 99)), 12.0)
        # 97 不应明显差于 65（更密的表精度更高）
        self.assertLessEqual(float(d97.mean()), float(d65.mean()) + 0.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
