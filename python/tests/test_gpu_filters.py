"""GPU(WGSL) 滤镜通路的回归测试（无 GPU 自动 skip）。

覆盖四条契约：
  1. 对齐：GPU 输出与**参考实现**对齐 —— LUT 对教科书三线性、胶片对 `render(exact)`，
     且 GPU 不能比现役 CPU 生产路径离 exact 更远；
  2. 兼容：GPU 与现役 CPU 生产路径的差异不超过 CPU 自身近似误差的量级；
  3. 开关：`AI_STUDIO_GPU_FILTER=0` 时所有 GPU 入口返回 None，CPU 路径逐字节不变；
  4. 降级：任何 GPU 失败都会本进程内永久回退 CPU，不向调用方抛错。

对齐阈值来自实测（2026-12-15，Intel Arc A750 / Vulkan）：
  - LUT 查表：GPU vs 三线性基准 max≤1 级；GPU vs CPU 97³ 稠密表 p99=2 / max=3 ——
    后者是 **CPU 自身**的近似误差（ref vs cpu 同样是 0.74/2/3），不是 GPU 的误差；
  - 胶片：GPU vs `render(exact)` 平均值 0.22~0.61 级，**优于** CPU `render_lut` 
    的 0.71~1.16 级；GPU vs CPU `render_lut` 平均 0.65~0.89 / p99=3 / max≤22。
阈值取实测值 + 余量，避免把噪声当回退报警。
"""
from __future__ import annotations

import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ai_studio import clarity, film_engine, film_render, film_styles, lutcube  # noqa: E402
from ai_studio import autograde, blemish, facewarp, pipeline, relight, skinretouch, skintone  # noqa: E402
from ai_studio.gpu import (  # noqa: E402
    clarity_apply,
    device,
    film_apply,
    lut_apply,
    portrait_apply,
    session as gpu_session,
    skin_apply,
    skintone_apply,
    warp_apply,
)
from PIL import Image  # noqa: E402

_MODE_ENV = device.MODE_ENV


class _GpuEnv:
    """临时切 GPU 开关（device.mode() 每次读环境变量，不需要重启）。"""

    def __init__(self, value: str):
        self.value = value
        self.prev = os.environ.get(_MODE_ENV)

    def __enter__(self):
        os.environ[_MODE_ENV] = self.value

    def __exit__(self, *exc):
        if self.prev is None:
            os.environ.pop(_MODE_ENV, None)
        else:
            os.environ[_MODE_ENV] = self.prev


def synth(w: int = 640, h: int = 480) -> np.ndarray:
    """同时含高光 / 深暗 / 蓝天 / 暖色 / 肤色块的合成图（>=160k 像素，走 GPU 门槛）。"""
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    r = 0.55 + 0.40 * np.sin(xx / 37.0)
    g = 0.50 + 0.35 * np.sin(yy / 29.0 + 1.1)
    b = 0.85 - 0.30 * (yy / h)
    img = np.stack([r, g, b], -1)
    img[: h // 3, :, 2] = 1.0
    img[h // 2:, : w // 3, 0] = 0.95
    img[h // 2:, w // 2:, :] *= 0.10
    img[h // 3: h // 2, w // 3: w // 2] = (0.82, 0.62, 0.52)
    return np.clip(img * 255.0 + 0.5, 0, 255).astype(np.uint8)


def diff(a: np.ndarray, b: np.ndarray) -> dict:
    d = np.abs(a.astype(np.int16) - b.astype(np.int16))
    return {
        "mean": float(d.mean()),
        "p99": float(np.percentile(d, 99)),
        "max": int(d.max()),
        "gt2": float((d > 2).mean() * 100.0),
    }


def _gpu_ok() -> bool:
    return device.available()


@unittest.skipUnless(_gpu_ok(), "无可用 GPU 计算适配器（或已显式关闭）")
class TestGpuLut(unittest.TestCase):
    def setUp(self):
        self.img = synth(640, 480)
        self.lut, self.n = autograde._chroma_lut_cached(0.0, 0.30)

    def test_matches_trilinear_reference(self):
        with _GpuEnv("auto"):
            got = lut_apply.apply_lut_u8(self.img, self.lut, self.n, 1.0, key="t-ref")
        self.assertIsNotNone(got)
        ref = lutcube._apply_trilinear(self.img, self.lut, self.n, 1.0)
        d = diff(ref, got)
        self.assertLessEqual(d["mean"], 0.2)
        self.assertLessEqual(d["max"], 2)

    def test_close_to_cpu_prod_path(self):
        with _GpuEnv("0"):
            cpu = lutcube.apply_cube(self.img, (self.lut, self.n), strength=1.0)
        with _GpuEnv("auto"):
            got = lut_apply.apply_lut_u8(self.img, self.lut, self.n, 1.0, key="t-cpu")
        d = diff(cpu, got)
        # 上界：CPU 97³ 稠密表自身的近似误差（实测 0.74/2/3）
        self.assertLessEqual(d["mean"], 1.3)
        self.assertLessEqual(d["p99"], 3.0)
        self.assertLessEqual(d["max"], 6)

    def test_strength_mix(self):
        with _GpuEnv("auto"):
            got = lut_apply.apply_lut_u8(self.img, self.lut, self.n, 0.55, key="t-mix")
        ref = lutcube._apply_trilinear(self.img, self.lut, self.n, 0.55)
        d = diff(ref, got)
        self.assertLessEqual(d["mean"], 0.2)
        self.assertLessEqual(d["max"], 2)

    def test_apply_cube_wires_gpu(self):
        with _GpuEnv("0"):
            cpu = lutcube.apply_cube(self.img, (self.lut, self.n), strength=1.0)
        with _GpuEnv("auto"):
            wired = lutcube.apply_cube(self.img, (self.lut, self.n), strength=1.0)
            direct = lut_apply.apply_lut_u8(self.img, self.lut, self.n, 1.0, key="t-wire")
        self.assertTrue(np.array_equal(wired, direct))
        self.assertGreater(int(np.abs(wired.astype(int) - cpu.astype(int)).max()), 0)

    def test_small_image_skips_gpu(self):
        small = self.img[:200, :200]
        with _GpuEnv("auto"):
            self.assertIsNone(lut_apply.apply_lut_u8(small, self.lut, self.n, 1.0, key="t-s"))

    def test_output_shape_dtype(self):
        with _GpuEnv("auto"):
            got = lut_apply.apply_lut_u8(self.img, self.lut, self.n, 1.0, key="t-shape")
        self.assertEqual(got.shape, self.img.shape)
        self.assertEqual(got.dtype, np.uint8)


@unittest.skipUnless(_gpu_ok(), "无可用 GPU 计算适配器（或已显式关闭）")
class TestGpuFilm(unittest.TestCase):
    def setUp(self):
        self.img = synth(640, 480)
        self.stats = film_engine.analyze(self.img)
        _, self.recipe = film_styles.resolve("portra400", "auto")

    def test_closer_to_exact_than_cpu_prod(self):
        exact, _ = film_engine.render(self.img, self.recipe, self.stats)
        with _GpuEnv("0"):
            cpu = film_engine.render_lut(self.img, self.recipe, self.stats)[0]
        with _GpuEnv("auto"):
            got = film_render.film_array(self.img, self.recipe, self.stats)
        self.assertIsNotNone(got)
        d_gpu = diff(exact, got)
        d_cpu = diff(exact, cpu)
        # GPU 不该比现役 CPU 生产路径离 exact 更远（实测 GPU 更近）
        self.assertLessEqual(d_gpu["mean"], d_cpu["mean"] + 0.15)
        self.assertLessEqual(d_gpu["mean"], 1.5)
        d_prod = diff(cpu, got)
        self.assertLessEqual(d_prod["mean"], 1.3)
        self.assertLessEqual(d_prod["p99"], 4.0)

    def test_options_parity(self):
        cases = (
            dict(strength=0.6),
            dict(look=1.3),
            dict(anchor=0.7),
            dict(vignette=0.5),
            dict(halation=0.0),
            dict(grade="vintage_amber", grade_strength=0.8),
            dict(grade="cold_cyan", grade_strength=1.0, strength=0.8, look=1.2,
                 anchor=0.4, vignette=0.3),
        )
        for kw in cases:
            with self.subTest(**{k: str(v) for k, v in kw.items()}):
                with _GpuEnv("0"):
                    cpu = film_render.film_array(self.img, self.recipe, self.stats, **kw)
                with _GpuEnv("auto"):
                    got = film_render.film_array(self.img, self.recipe, self.stats, **kw)
                self.assertIsNotNone(got)
                d = diff(cpu, got)
                self.assertLessEqual(d["mean"], 1.3, kw)
                self.assertLessEqual(d["p99"], 4.0, kw)
                self.assertLessEqual(d["max"], 26, kw)

    def test_unknown_grade_raises(self):
        with _GpuEnv("auto"):
            with self.assertRaises(ValueError):
                film_render.film_array(self.img, self.recipe, self.stats, grade="nope")

    def test_l2_grain_is_statistically_equivalent(self):
        """L2 颗粒走 shader 哈希噪声（与 numpy RNG 不同源），只要求统计等价。"""
        with _GpuEnv("0"):
            cpu = film_render.film_array(self.img, self.recipe, self.stats, grain=0.3)
        with _GpuEnv("auto"):
            got = film_render.film_array(self.img, self.recipe, self.stats, grain=0.3)
        d = got.astype(np.float64) - cpu.astype(np.float64)
        # 两路独立噪声：差的 std ≈ sqrt(2) * (18 * 0.3) ≈ 7.6
        self.assertGreater(float(d.std()), 3.0)
        self.assertLess(float(d.std()), 14.0)
        self.assertLess(float(np.abs(d).mean()), 12.0)

    def test_small_image_uses_cpu(self):
        rstats = film_engine.analyze(self.img)
        small = self.img[:200, :200]
        with _GpuEnv("auto"):
            self.assertIsNone(film_apply.render_film_array(
                small, self.recipe, rstats))


@unittest.skipUnless(_gpu_ok(), "无可用 GPU 计算适配器（或已显式关闭）")
class TestGpuClarity(unittest.TestCase):
    def test_parity(self):
        img = synth(640, 480)
        for strength, protect in ((0.35, True), (1.0, False)):
            with self.subTest(strength=strength, protect=protect):
                with _GpuEnv("0"):
                    cpu = clarity.apply_clarity(img, strength, protect)
                with _GpuEnv("auto"):
                    got = clarity.apply_clarity(img, strength, protect)
                self.assertIsNotNone(got)
                d = diff(cpu, got)
                self.assertLessEqual(d["mean"], 0.05)
                self.assertLessEqual(d["p99"], 1.0)
                self.assertLessEqual(d["max"], 8)

    def test_zero_strength_noop(self):
        img = synth(640, 480)
        with _GpuEnv("auto"):
            self.assertIs(clarity.apply_clarity(img, 0.0), img)

    def test_small_image_skips_gpu(self):
        img = synth(640, 480)[:200, :200]
        with _GpuEnv("auto"):
            self.assertIsNone(clarity_apply.apply_clarity_u8(img, 0.4))


def _face_roi(h: int = 320, w: int = 400):
    """合成脸部 ROI：肤色底 + 噪点 + 几块痘印斑 + 椭圆掩码（>=40k 像素，走 GPU 门槛）。"""
    rng = np.random.default_rng(7)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    base = np.stack([
        0.80 + 0.05 * np.sin(xx / 60.0),
        0.62 + 0.04 * np.sin(yy / 50.0),
        0.52 + 0.03 * np.cos(xx / 40.0),
    ], -1) + rng.normal(0, 0.02, (h, w, 3))
    for cy, cx, r in ((90, 130, 8), (170, 230, 6), (220, 110, 10)):
        wgt = np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / (2 * r * r))
        base[..., 0] += 0.16 * wgt
        base[..., 1] += 0.03 * wgt
        base[..., 2] += 0.03 * wgt
    img = np.clip(base * 255.0 + 0.5, 0, 255).astype(np.uint8)
    mask = ((((yy - h / 2) / (h * 0.4)) ** 2 + ((xx - w / 2) / (w * 0.42)) ** 2) < 1.0)
    return img, mask.astype(np.float32)


@unittest.skipUnless(_gpu_ok(), "无可用 GPU 计算适配器（或已显式关闭）")
class TestGpuSkin(unittest.TestCase):
    """ROI 皮肤算子：祛痘 / 磨皮 / relight.low_pass。

    对齐口径：祛痘/磨皮几乎逐位一致（实测 max≤1）；Pillow 高斯→盒式近似只在
    掩码羽化上带来 ≤1 级差；low_pass 的 shrink 窗口与 `_box1d_last` 同式（f32 误差）。
    """

    def setUp(self):
        self.img, self.mask = _face_roi()

    def test_blemish_parity(self):
        with _GpuEnv("0"):
            cpu = blemish.retouch_blemishes(self.img, self.mask, 0.42, radius=18.0)
        with _GpuEnv("auto"):
            got = skin_apply.retouch_blemishes_u8(self.img, self.mask, 0.42, 18.0)
        self.assertIsNotNone(got)
        d = diff(cpu, got)
        self.assertLessEqual(d["mean"], 0.05)
        self.assertLessEqual(d["max"], 3)

    def test_smooth_skin_parity(self):
        with _GpuEnv("0"):
            cpu = skinretouch.smooth_skin(self.img, self.mask, 0.45, radius=6.0,
                                          keep_texture=0.55, blemish_radius=12.0)
        with _GpuEnv("auto"):
            got = skin_apply.smooth_skin_u8(self.img, self.mask, 0.45, 6.0, 0.55,
                                            blemish_radius=12.0)
        self.assertIsNotNone(got)
        d = diff(cpu, got)
        self.assertLessEqual(d["mean"], 0.15)
        self.assertLessEqual(d["p99"], 2.0)
        self.assertLessEqual(d["max"], 6)

    def test_relight_low_pass(self):
        arr = (self.img[..., 0].astype(np.float32)) * self.mask
        with _GpuEnv("0"):
            cpu = relight.low_pass(arr, 20.0)
        with _GpuEnv("auto"):
            got = relight.low_pass(arr, 20.0)
        self.assertLess(float(np.abs(cpu - got).max()), 0.05)

    def test_skin_tone_parity(self):
        h, w = self.img.shape[:2]
        yy, xx = np.mgrid[0:h, 0:w]
        cheek = ((((yy - 150) / 40.0) ** 2 + ((xx - 120) / 60.0) ** 2) < 1.0) | \
                ((((yy - 150) / 40.0) ** 2 + ((xx - 280) / 60.0) ** 2) < 1.0)
        cheek = cheek.astype(np.float32)
        p = skintone.SkinParams(brighten=2.0, blush=2.5, hue_shift=2.0, chroma=3.0, lift=2.5)
        anchor = skintone.SkinAnchor(hue=250.0, chroma=22.0, cheek_a=12.0)
        with _GpuEnv("0"):
            cpu = skintone.correct_region(self.img, self.mask, cheek, anchor, p)
        with _GpuEnv("auto"):
            got = skintone_apply.correct_region_u8(self.img, self.mask, cheek, anchor, p)
        self.assertIsNotNone(got)
        d = diff(cpu, got)
        self.assertLessEqual(d["mean"], 0.05)
        self.assertLessEqual(d["max"], 3)

    def test_warp_remap_parity(self):
        h, w = self.img.shape[:2]
        rng = np.random.default_rng(3)
        dx = (rng.random((h, w)).astype(np.float32) - 0.5) * 12.0
        dy = (rng.random((h, w)).astype(np.float32) - 0.5) * 12.0
        roi = self.img.astype(np.float32)
        with _GpuEnv("0"):
            cpu = facewarp._remap(roi, dx, dy)
        with _GpuEnv("auto"):
            got = warp_apply.remap_u8(roi, dx, dy)
        self.assertIsNotNone(got)
        d = diff(cpu, got)
        self.assertLessEqual(d["mean"], 0.01)
        self.assertLessEqual(d["max"], 2)

    def test_small_roi_skips_gpu(self):
        img, mask = _face_roi(100, 120)
        self.assertIsNone(skin_apply.retouch_blemishes_u8(img, mask, 0.4, 10.0))
        self.assertIsNone(skin_apply.smooth_skin_u8(img, mask, 0.4, 3.0, 0.5,
                                                    blemish_radius=8.0))


@unittest.skipUnless(_gpu_ok(), "无可用 GPU 计算适配器（或已显式关闭）")
class TestGpuPortrait(unittest.TestCase):
    """人像蒙版保护（autograde.protect_portrait）的 GPU 通路：

    对齐口径：Lab 回拉/提亮/肩部逐式一致；唯一差异是蒙版羽化（PIL 高斯 → 3 遍盒式
    近似），只在肤色边缘带来 ≤1~2 级差（与 TestGpuSkin 的磨皮掩码同一量级）。
    """

    def _pair(self, w: int = 640, h: int = 480):
        src = synth(w, h)
        lut = autograde.build_lut(autograde.analyze(src, "natural", 1.0), size=33)
        graded = lutcube.apply_cube(src, lut, 1.0)
        return src, graded

    def test_parity_with_cpu(self):
        src, graded = self._pair()
        with _GpuEnv("0"):
            cpu = autograde.protect_portrait(src, graded, 1.0)
        with _GpuEnv("auto"):
            got = portrait_apply.protect_portrait_u8(src, graded, 1.0)
        self.assertIsNotNone(got)
        d = diff(cpu, got)
        self.assertLessEqual(d["mean"], 0.15)
        self.assertLessEqual(d["p99"], 2.0)
        self.assertLessEqual(d["max"], 8)

    def test_no_skin_returns_original(self):
        gray = np.full((480, 640, 3), 128, dtype=np.uint8)
        with _GpuEnv("auto"):
            out = portrait_apply.protect_portrait_u8(gray, gray, 1.0)
        self.assertIs(out, gray)

    def test_strength_zero_returns_original(self):
        src, graded = self._pair()
        with _GpuEnv("auto"):
            out = portrait_apply.protect_portrait_u8(src, graded, 0.0)
        self.assertIs(out, graded)

    def test_env_off_returns_none(self):
        src, graded = self._pair()
        with _GpuEnv("0"):
            self.assertIsNone(portrait_apply.protect_portrait_u8(src, graded, 1.0))

    def test_small_image_skips_gpu(self):
        src = synth(320, 240)
        with _GpuEnv("auto"):
            self.assertIsNone(portrait_apply.protect_portrait_u8(src, src, 1.0))

    def test_grade_gpu_matches_cpu_within_tolerance(self):
        src = synth(640, 480)
        with _GpuEnv("0"):
            cpu, _s, _l = autograde.grade(src, "natural", 1.0)
        with _GpuEnv("auto"):
            gpu, _s, _l = autograde.grade(src, "natural", 1.0)
        d = diff(cpu, gpu)
        self.assertLessEqual(d["mean"], 1.5)
        self.assertLessEqual(d["max"], 25)

@unittest.skipUnless(_gpu_ok(), "无可用 GPU 计算适配器（或已显式关闭）")
class TestGpuSession(unittest.TestCase):
    """计划级 GPU 驻留会话（gpu/session.py）：与单算子 GPU 链逐字节一致 + 事件不变。"""

    def _plan(self):
        return {"steps": [
            {"op": "auto_grade", "params": {"style": "natural", "strength": 1.0, "clarity": 0.1}},
            {"op": "local_film", "params": {"lut": "portra400", "strength": 0.8, "grain": 0.05}},
            {"op": "local_clarity", "params": {"clarity": 0.35}},
            {"op": "local_vibrance", "params": {"saturation": 0.05, "vibrance": 0.1}},
        ]}

    def test_bit_identical_to_single_gpu_chain(self):
        img = Image.fromarray(synth(640, 480))
        with _GpuEnv("auto"):
            single = pipeline.execute_plan(
                img, self._plan(), None, log_tag=None, use_gpu_session=False)
            sess = pipeline.execute_plan(
                img, self._plan(), None, log_tag=None, use_gpu_session=True)
        self.assertTrue(np.array_equal(np.asarray(single), np.asarray(sess)),
                        "驻留会话与逐步 GPU 结果不一致")

    def test_events_and_step_timings(self):
        img = Image.fromarray(synth(640, 480))
        evs = []
        with _GpuEnv("auto"):
            pipeline.execute_plan(img, self._plan(), None, on_step=evs.append, log_tag=None)
        self.assertTrue(gpu_session.eligible(img, self._plan()["steps"]))
        done = [e["op"] for e in evs if e["status"] == "done"]
        self.assertEqual(done, ["auto_grade", "local_film", "local_clarity", "local_vibrance"])
        self.assertTrue(all(e["status"] in ("running", "done") for e in evs))

    def test_session_matches_cpu_within_tolerance(self):
        img = Image.fromarray(synth(640, 480))
        with _GpuEnv("0"):
            cpu = pipeline.execute_plan(img, self._plan(), None, log_tag=None)
        with _GpuEnv("auto"):
            sess = pipeline.execute_plan(img, self._plan(), None, log_tag=None)
        d = diff(np.asarray(cpu), np.asarray(sess))
        self.assertLessEqual(d["mean"], 2.5)
        self.assertLessEqual(d["max"], 30)

    def test_vibrance_zero_noop_still_sessions(self):
        img = Image.fromarray(synth(640, 480))
        plan = {"steps": [
            {"op": "auto_grade", "params": {"style": "natural", "strength": 1.0, "clarity": 0.0}},
            {"op": "local_clarity", "params": {"clarity": 0.3}},
            {"op": "local_vibrance", "params": {"vibrance": 0.0}},
        ]}
        with _GpuEnv("auto"):
            a = pipeline.execute_plan(img, plan, None, log_tag=None, use_gpu_session=False)
            b = pipeline.execute_plan(img, plan, None, log_tag=None, use_gpu_session=True)
        self.assertTrue(np.array_equal(np.asarray(a), np.asarray(b)))

    def test_small_image_not_eligible(self):
        img = Image.fromarray(synth(640, 480)[:200, :200])
        with _GpuEnv("auto"):
            self.assertFalse(gpu_session.eligible(img, self._plan()["steps"]))


@unittest.skipUnless(_gpu_ok(), "无可用 GPU 计算适配器（或已显式关闭）")
class TestGpuConcurrency(unittest.TestCase):
    """多线程并发正确性：设备锁只包设备原语，CPU 准备并行（批处理 worker 就是并发的）。"""

    def test_parallel_ops_match_serial(self):
        from concurrent.futures import ThreadPoolExecutor

        img = synth(640, 480)
        stats = film_engine.analyze(img)
        _, recipe = film_styles.resolve("portra400", "auto")
        with _GpuEnv("auto"):
            ref_film = film_render.film_array(img, recipe, stats)
            ref_clarity = clarity.apply_clarity(img, 0.35, True)

            def job(k: int):
                if k % 2 == 0:
                    return ("film", film_render.film_array(img, recipe, stats))
                return ("clarity", clarity.apply_clarity(img, 0.35, True))

            with ThreadPoolExecutor(max_workers=4) as ex:
                outs = list(ex.map(job, range(8)))
        for kind, out in outs:
            ref = ref_film if kind == "film" else ref_clarity
            self.assertTrue(np.array_equal(out, ref), f"并发 {kind} 结果与串行不一致")


@unittest.skipUnless(_gpu_ok(), "无可用 GPU 计算适配器（或已显式关闭）")
class TestGpuFallback(unittest.TestCase):
    def tearDown(self):
        device.reset_state()

    def test_env_off_returns_none_everywhere(self):
        img = synth(640, 480)
        stats = film_engine.analyze(img)
        _, recipe = film_styles.resolve("portra400", "auto")
        lut, n = autograde._chroma_lut_cached(0.0, 0.3)
        with _GpuEnv("0"):
            self.assertFalse(device.filters_enabled())
            self.assertIsNone(lut_apply.apply_lut_u8(img, lut, n, 1.0, key="t-off"))
            self.assertIsNone(film_apply.render_film_array(img, recipe, stats))
            self.assertIsNone(clarity_apply.apply_clarity_u8(img, 0.4))
            face, mask = _face_roi()
            self.assertIsNone(skin_apply.retouch_blemishes_u8(face, mask, 0.4, 10.0))
            self.assertIsNone(portrait_apply.protect_portrait_u8(img, img, 1.0))

    def test_env_off_is_bit_identical_to_cpu_path(self):
        img = synth(640, 480)
        stats = film_engine.analyze(img)
        _, recipe = film_styles.resolve("prova_base" if False else "provia_base", "auto")
        with _GpuEnv("0"):
            out = film_render.film_array(img, recipe, stats)
        ref = film_engine.render_lut(img, recipe, stats)[0]
        self.assertTrue(np.array_equal(out, ref))

    def test_failure_disables_permanently(self):
        img = synth(640, 480)
        lut, n = autograde._chroma_lut_cached(0.0, 0.3)
        device.note_failure(RuntimeError("mock device lost"), "test")
        self.assertFalse(device.filters_enabled())
        self.assertTrue(device.status()["reason"].startswith("RuntimeError"))
        with _GpuEnv("auto"):
            self.assertIsNone(lut_apply.apply_lut_u8(img, lut, n, 1.0, key="t-fail"))
        device.reset_state()
        # reset 之后可重新探测（有卡机器应恢复可用）
        self.assertTrue(device.available())


if __name__ == "__main__":
    unittest.main()
