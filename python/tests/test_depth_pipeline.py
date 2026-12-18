"""Depth editor contracts. The real-weight smoke test is optional in a clean checkout."""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ai_studio import catalog, config, ops, pipeline, preview, previewcache
from ai_studio.workflows import recipe


def plan(*names):
    return {"steps": [{"op": name} for name in names]}


class DepthPipeline(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, LUMA_PREVIEW_CACHE_DIR=temp.name)
        env.start()
        self.addCleanup(env.stop)
        self.path = os.path.join(temp.name, "photo.jpg")
        rng = np.random.default_rng(11)
        self.img = Image.fromarray(rng.integers(0, 256, (768, 1536, 3), dtype=np.uint8))
        self.img.save(self.path, quality=92)

    def test_local_controls_and_missing_model(self):
        with patch.object(config, "LOCAL_MODELS_DIR", os.path.dirname(self.path)):
            for name in ("scene_relight", "depth_bokeh"):
                self.assertIn(name, catalog.local_ops())
                self.assertIsNotNone(ops.resolve(name))
                self.assertFalse(ops.local_op_ready(name))
                result = preview.render(self.path, plan=plan(name), max_edge=0)
                self.assertIn(name, result["dropped"])
                self.assertLessEqual(result["width"], 1024)
                with self.assertRaisesRegex(ValueError, "深度"):
                    recipe._resolve_plan({"plan": plan(name)}, [])

    def test_model_input_and_guided_output(self):
        from ai_studio import depth
        img = Image.new("RGB", (800, 600), (255, 0, 0))
        x = depth.prepare(img)
        self.assertEqual(x.dtype, np.float32)
        self.assertEqual(x.shape, (1, 3, 294, 392))
        np.testing.assert_allclose(x[0, :, 0, 0], [2.2489, -2.0357, -1.8044], atol=.001)
        raw = np.tile(np.arange(392, dtype=np.float32), (294, 1))
        near = depth.refine(img, raw)
        self.assertEqual(near.shape, (600, 800))
        self.assertTrue(0 <= near.min() < .05 and .95 < near.max() <= 1)
        self.assertGreater(near[100, -1], near[100, 0])
        raw.fill(0)
        self.assertTrue(np.allclose(depth.refine(img, raw), .5))
        raw[4, 9] = np.nan
        with self.assertRaises(ValueError):
            depth.refine(img, raw)

    def test_shared_estimate_in_chain_and_after_slider_change(self):
        from ai_studio import depth
        calls = []
        def predict(x):
            calls.append(x.shape)
            return np.tile(np.linspace(0, 1, x.shape[3], dtype=np.float32), (x.shape[2], 1))
        with patch.object(config, "local_model_ready", return_value=True), patch.object(depth, "_predict", predict):
            depth.clear()
            both = plan("scene_relight", "depth_bokeh")
            a = preview.render(self.path, plan=both, max_edge=0)
            b = preview.render(self.path, plan=plan("depth_bokeh"), max_edge=1024)
            self.assertEqual((a["width"], a["height"]), (1024, 512))
            self.assertFalse(a["warnings"] or b["warnings"])
            self.assertNotEqual(a["image"], b["image"])
            self.assertEqual(len(calls), 1)
            depth.estimate(Image.new("RGB", (1024, 512), "white"))
            self.assertEqual(len(calls), 2)
            depth.clear()

    def test_inference_failure_never_cached_or_exported_as_success(self):
        from ai_studio import depth
        depth.clear()
        with patch.object(config, "local_model_ready", return_value=True), patch.object(
            depth, "_predict", side_effect=RuntimeError("ORT failed")
        ):
            with self.assertRaisesRegex(preview.PreviewError, "ORT failed"):
                preview.render(self.path, plan=plan("depth_bokeh"), max_edge=512)
            with self.assertRaisesRegex(RuntimeError, "ORT failed"):
                pipeline.execute_plan(self.img, pipeline.validate_plan(plan("scene_relight")), None)
            self.assertEqual(os.listdir(previewcache.cache_dir()), ["photo.jpg"])

    def test_real_onnx_jpeg(self):
        if not config.local_model_ready("depth_anything_v2_small.onnx"):
            self.skipTest("optional Depth Anything weights not installed")
        from ai_studio import depth
        depth.clear()
        for name in ("scene_relight", "depth_bokeh"):
            result = preview.render(self.path, plan=plan(name), max_edge=1024, want_path=True)
            self.assertFalse(result["warnings"] or result["dropped"])
            with Image.open(result["path"]) as rendered:
                self.assertEqual(rendered.size, (1024, 512))
                self.assertGreater(np.abs(np.asarray(rendered, np.float32) -
                                          np.asarray(self.img.resize(rendered.size), np.float32)).mean(), 2)

    def test_depth_mesh_grid_for_stage(self):
        from ai_studio import depth
        depth.clear()
        def predict(x):
            # 左远右近的斜坡：验证量化区间与朝向（near=1 近）
            return np.tile(np.linspace(0, 1, x.shape[3], dtype=np.float32), (x.shape[2], 1))
        with patch.object(config, "local_model_ready", return_value=True), patch.object(
            depth, "_predict", predict
        ):
            m = depth.mesh(self.path, 512)
            self.assertEqual(m["width"] * m["height"], len(m["near"]))
            self.assertLessEqual(max(m["width"], m["height"]), 36)
            self.assertGreaterEqual(min(m["width"], m["height"]), 2)
            grid = np.asarray(m["near"], np.int32).reshape(m["height"], m["width"])
            self.assertGreaterEqual(int(grid.min()), 0)
            self.assertLessEqual(int(grid.max()), 1000)
            self.assertGreater(grid[-1, -1], grid[-1, 0], "右侧更近")
        depth.clear()

    def test_depth_mesh_needs_model(self):
        from ai_studio import depth
        depth.clear()
        with patch.object(config, "local_model_ready", return_value=False):
            with self.assertRaises(FileNotFoundError):
                depth.mesh(self.path, 256)
        depth.clear()

    def test_preview_atomic_concurrent_writers(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        barrier = threading.Barrier(4)
        save = Image.Image.save
        def synced_save(img, *args, **kwargs):
            save(img, *args, **kwargs)
            barrier.wait(timeout=3)
        with patch.object(Image.Image, "save", synced_save), ThreadPoolExecutor(4) as pool:
            paths = list(pool.map(lambda n: previewcache.store(Image.new("RGB", (12, 12), "red"), "same"), range(4)))
        self.assertEqual(len(set(paths)), 1)
        with Image.open(paths[0]) as image:
            image.verify()
        self.assertEqual(sorted(os.listdir(previewcache.cache_dir())), ["photo.jpg", "same.jpg"])

    def test_preview_ignores_truncated_jpeg(self):
        req = plan("local_vibrance")
        hit = preview.render(self.path, plan=req, max_edge=512, want_path=True)
        with open(hit["path"], "wb") as out:
            out.write(b"truncated")
        repaired = preview.render(self.path, plan=req, max_edge=512, want_path=True)
        with Image.open(repaired["path"]) as im:
            im.load()
            self.assertEqual(im.size, (512, 256))

    def test_jpeg_draft_preserves_orientation(self):
        src = Image.new("RGB", (4096, 2048), "orange")
        exif = Image.Exif()
        exif[274] = 6
        src.save(self.path, exif=exif)
        img = preview._load_source(self.path, 1024)
        self.assertEqual(img.size, (512, 1024))

    def test_depth_draft_does_not_replace_regular_colour_preview(self):
        # JPEG draft and full decode downsample differently even for the same output size.
        with patch.object(config, "local_model_ready", return_value=True), patch.object(
            pipeline, "execute_plan", side_effect=lambda image, *_a, **_k: image
        ) as execute:
            preview.render(self.path, plan=plan("scene_relight"), max_edge=512)
            preview.render(self.path, plan=plan("local_vibrance"), max_edge=512)
            normal = execute.call_args.args[0]
            expected = preview._fit_long_edge(preview._load_source(self.path), 512)
            self.assertTrue(normal.tobytes() == expected.tobytes())

    def test_depth_chain_preserves_absolute_pixel_tools(self):
        with patch.object(ops, "local_op_ready", return_value=True), patch.object(
            preview, "_faces_survive_downscale", return_value=False
        ), patch.object(
            pipeline, "execute_plan", side_effect=lambda image, *_a, **_k: image
        ) as execute:
            result = preview.render(self.path, plan=plan("skin_smooth", "scene_relight"), max_edge=512)
            self.assertFalse(result["dropped"])
            self.assertEqual(execute.call_args.args[0].size, self.img.size)
            self.assertEqual(result["width"], 512)

    def test_full_size_export_keeps_sources_and_existing_output(self):
        from pathlib import Path
        from types import SimpleNamespace
        if not config.local_model_ready("depth_anything_v2_small.onnx"):
            self.skipTest("optional Depth Anything weights not installed")
        folder = Path(self.path).parent
        original = Path(self.path).read_bytes()
        other = folder / "other.jpg"
        self.img.transpose(Image.Transpose.FLIP_LEFT_RIGHT).save(other)
        conflict = folder / "photo_出片.jpg"
        conflict.write_bytes(b"existing")
        request = SimpleNamespace(
            paths=[self.path, str(other)], outputDir=str(folder), providers=None,
            options={"plan": plan("scene_relight", "depth_bokeh")},
        )
        result = recipe.run(request, lambda *args: None, None)
        self.assertEqual(result["meta"]["stats"]["cloudCalls"], 0)
        self.assertEqual(len(result["outputs"]), 2, result["warnings"])
        for path in result["outputs"]:
            with Image.open(path) as out:
                self.assertEqual(out.size, self.img.size)
                self.assertEqual(out.format, "JPEG")
        self.assertEqual(Path(self.path).read_bytes(), original)
        self.assertEqual(conflict.read_bytes(), b"existing")
