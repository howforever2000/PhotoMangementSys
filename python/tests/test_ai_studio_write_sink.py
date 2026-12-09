"""导出「编码 / 写盘分离」的守卫测试（P1）。

钉死的语义：
  1. `WriteSink` 把入队的字节由单个后台线程顺序写给目标文件，一个不丢；
  2. `map_photos(write_sink=...)` 里 `base.save_image` **只编码入队**（不就地写），
     跑完 `sink.close()` 后文件才落地，且**与就地写的产物逐字节一致**；
  3. 写盘失败**只记不抛**（`sink.errors`），由 `run_batch` 转成 per-image warning，
     不破坏「单张失败不拖垮整批」纪律；
  4. `run_batch(separate_writes=True/False)` 产物文件名集合与字节完全一致；
  5. 未接 sink 时 `save_image` 行为不变（就地写）。
"""
import filecmp
import os
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from PIL import Image  # noqa: E402

from ai_studio import parallel  # noqa: E402
from ai_studio.workflows import base, batch  # noqa: E402


def _img(tag: int) -> Image.Image:
    return Image.new("RGB", (16, 12), (tag * 8 % 256, tag * 4 % 256, 200))


class TestWriteSink(unittest.TestCase):
    def test_writes_all_queued_bytes(self):
        with tempfile.TemporaryDirectory() as d:
            sink = parallel.WriteSink(maxsize=2)
            items = []
            for i in range(10):
                p = os.path.join(d, f"f{i}.bin")
                data = bytes([i]) * (i + 1)
                items.append((p, data))
                sink.add(p, data)
            sink.close()
            self.assertEqual(sink.errors, [])
            for p, data in items:
                with open(p, "rb") as f:
                    self.assertEqual(f.read(), data)

    def test_save_image_defers_then_writes_identical(self):
        with tempfile.TemporaryDirectory() as d_defer, tempfile.TemporaryDirectory() as d_inline:
            # 就地（旧行为）
            def fn_inline(i, p):
                return base.save_image(_img(i), d_inline, f"t{i}")

            inline = parallel.map_photos(["a", "b", "c"], fn_inline, workers=2)

            # 编码/写盘分离
            sink = parallel.WriteSink()
            def fn_defer(i, p):
                return base.save_image(_img(i), d_defer, f"t{i}")
            deferred = parallel.map_photos(["a", "b", "c"], fn_defer, workers=2, write_sink=sink)
            sink.close()

            self.assertEqual(sink.errors, [])
            self.assertEqual(len(deferred), 3)
            # 文件名集合与逐字节内容必须一致
            self.assertEqual(
                sorted(os.path.basename(x) for x in inline),
                sorted(os.path.basename(x) for x in deferred),
            )
            for a, b in zip(sorted(inline), sorted(deferred)):
                self.assertTrue(filecmp.cmp(a, b, shallow=False), f"{a} != {b}")

    def test_write_error_recorded_not_raised(self):
        with tempfile.TemporaryDirectory() as d:
            sink = parallel.WriteSink()
            bad = os.path.join(d, "no_such_dir", "x.jpg")  # 父目录不存在 → open 失败
            sink.add(bad, b"payload")
            sink.close()  # 不抛
            self.assertEqual(len(sink.errors), 1)
            self.assertEqual(sink.errors[0][0], bad)


class TestRunBatchSeparateWrites(unittest.TestCase):
    def _run(self, out_dir, separate):
        def process(i, path):
            return batch.Outcome(outputs=[base.save_image(_img(i), out_dir, f"img{i}")])

        return batch.run_batch(
            ["p0", "p1", "p2", "p3"],
            process,
            progress=lambda *a, **k: None,
            cancel=None,
            stage="test",
            separate_writes=separate,
        )

    def test_equivalent_to_inline(self):
        with tempfile.TemporaryDirectory() as d0, tempfile.TemporaryDirectory() as d1:
            r_inline = self._run(d0, False)
            r_sep = self._run(d1, True)
            self.assertEqual(r_inline.warnings, [])
            self.assertEqual(r_sep.warnings, [])
            self.assertEqual(len(r_sep.outputs), 4)
            self.assertEqual(
                sorted(os.path.basename(x) for x in r_inline.outputs),
                sorted(os.path.basename(x) for x in r_sep.outputs),
            )
            for a, b in zip(sorted(r_inline.outputs), sorted(r_sep.outputs)):
                self.assertTrue(filecmp.cmp(a, b, shallow=False), f"{a} != {b}")

    def test_sink_cleared_between_batches(self):
        """一个批跑完，线程本地 sink 必须清空，否则后续单图会被误入队。"""
        with tempfile.TemporaryDirectory() as d:
            self._run(d, True)
            self.assertIsNone(parallel.current_write_sink())


class TestInlineUnchanged(unittest.TestCase):
    def test_save_image_writes_inline_without_sink(self):
        with tempfile.TemporaryDirectory() as d:
            p = base.save_image(_img(1), d, "solo")
            self.assertTrue(os.path.isfile(p))
            with Image.open(p) as im:
                self.assertEqual(im.size, (16, 12))


if __name__ == "__main__":
    unittest.main()
