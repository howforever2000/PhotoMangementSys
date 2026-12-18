"""自适应调色工作流「光晕」（clarity 频域光影增强）选项的守卫单测。

钉死的语义（2026-12-15 起：调色 = 光晕 + 原本的调色；2026-12-20 起加强了光晕）：
  1. **默认 10%**：不传 `clarity` → base=0.10；传 0 → 产物与只调色逐字节一致（不启用）。
  2. **先光晕、后调色**：产物 = grade(clarity(原图), glow=final)，不是 clarity(grade(原图))。
  3. **逐图自适应**：同一基准强度下，平的图实际强度高于已经够硬的图，且按照片顺序回报。
  4. **非法值只降级**：非数字 / NaN → 不启用（0），越界按边界夹，都不抛异常。
  5. **.cube 仍可导出**，但带一条「局部层次写不进 .cube」的 warning；光晕关闭时没有这条。
  6. **滑杆→强度带感知曲线**（2026-12-20）：`clarity.slider_strength` 把 10% 抬到
     ~0.25（旧值 0.10，用户口径「增幅效果不明显」）；同一个生效强度 final 还当
     `glow` 传给调色 → 高光侧额外点亮（「光晕」的高光分量，烘进 LUT 可导出）。

产物是 JPEG（quality=95），所以「逐字节一致」的口径是：把期望数组按同一口径编码再解码后比较。
"""
import os
import sys
import tempfile
import threading
import unittest
from io import BytesIO

import numpy as np
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from ai_studio import autograde, clarity, schemas  # noqa: E402
from ai_studio.workflows import auto_grade  # noqa: E402


def _scene(level: float, amp: float = 0.0, h: int = 480, w: int = 640) -> np.ndarray:
    """平均亮度恒为 `level` 的合成图；`amp>0` 时铺一层中频方块（中频层次变多）。"""
    yy, xx = np.mgrid[0:h, 0:w]
    base = (level - 0.05) + 0.10 * yy / float(h)
    if amp:
        checker = (((yy // 48) + (xx // 48)) % 2).astype(np.float32)
        base = base + (checker - 0.5) * (2.0 * amp)
    img = np.stack([base, base, base], axis=-1) * 255.0
    return np.clip(img, 0, 255).astype(np.uint8)


def _run(paths, out_dir, options) -> dict:
    req = schemas.JobRequest(
        tool="auto_grade",
        paths=[str(p) for p in paths],
        outputDir=str(out_dir),
        options=options,
    )
    return auto_grade.run(req, lambda *_: None, threading.Event())


def _write(arr: np.ndarray, path: str) -> str:
    Image.fromarray(arr).save(path, "PNG")
    return path


def _decode(path: str) -> np.ndarray:
    with Image.open(path) as im:
        return np.asarray(im.convert("RGB"), dtype=np.uint8)


def _jpeg(arr: np.ndarray) -> np.ndarray:
    """按工作流落盘的同一口径（RGB / JPEG / quality=95）编码再解码。"""
    buf = BytesIO()
    Image.fromarray(arr).save(buf, "JPEG", quality=95)
    with Image.open(BytesIO(buf.getvalue())) as im:
        return np.asarray(im.convert("RGB"), dtype=np.uint8)


def _graded(src: np.ndarray, options: dict, glow: float = 0.0) -> np.ndarray:
    return autograde.grade(src, style=options.get("style", "natural"),
                           strength=options.get("strength", 1.0), glow=glow)[0]


class TestDefaultTenPercent(unittest.TestCase):
    def test_default_is_ten_percent_halo(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _scene(0.40, amp=0.10)
            p = _write(src, os.path.join(tmp, "plain.png"))
            opts = {"style": "natural", "strength": 0.8}
            res = _run([p], os.path.join(tmp, "out"), opts)
            meta = res["meta"]["clarity"]
            self.assertIsNotNone(meta, "缺省应开启 10% 光晕")
            self.assertEqual(meta["base"], 0.10)
            final = meta["perImage"][0]["final"]
            self.assertGreater(final, 0.0)
            self.assertTrue(
                np.array_equal(
                    _decode(res["outputs"][0]),
                    _jpeg(_graded(clarity.apply_clarity(src, final), opts, glow=final)),
                ),
                "缺省 10% 光晕的产物必须是「先光晕、后调色」+ 高光点亮",
            )
            self.assertFalse(
                np.array_equal(_decode(res["outputs"][0]),
                               _jpeg(_graded(src, opts))),
                "默认 10% 光晕不应等同于只调色",
            )

    def test_zero_disables_equals_plain_grade(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _scene(0.40, amp=0.10)
            p = _write(src, os.path.join(tmp, "plain.png"))
            opts = {"style": "natural", "strength": 0.8}
            res = _run([p], os.path.join(tmp, "out"), dict(opts, clarity=0))
            self.assertIsNone(res["meta"]["clarity"])
            self.assertTrue(
                np.array_equal(_decode(res["outputs"][0]), _jpeg(_graded(src, opts))),
                "光晕=0（不启用）时产物必须与只调色逐字节一致",
            )

    def test_no_clarity_meta_or_warning_when_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write(_scene(0.40), os.path.join(tmp, "plain.png"))
            res = _run([p], os.path.join(tmp, "out"), {"exportCube": True, "clarity": 0})
            self.assertIsNone(res["meta"]["clarity"])
            self.assertEqual([w for w in res["warnings"] if "光晕" in w], [])


class TestClarityFirst(unittest.TestCase):
    def test_clarity_runs_before_grade(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _scene(0.40, amp=0.12)
            p = _write(src, os.path.join(tmp, "scene.png"))
            opts = {"style": "natural", "strength": 1.0, "clarity": 0.5}
            res = _run([p], os.path.join(tmp, "out"), opts)
            per = res["meta"]["clarity"]["perImage"]
            self.assertEqual(len(per), 1)
            final = per[0]["final"]
            self.assertGreater(final, 0.0)
            got = _decode(res["outputs"][0])
            first = _jpeg(_graded(clarity.apply_clarity(src, final), opts, glow=final))
            after = _jpeg(clarity.apply_clarity(_graded(src, opts), final))
            self.assertTrue(np.array_equal(got, first), "产物不是「先层次、后调色」")
            self.assertFalse(np.array_equal(got, after), "产物意外等于「先调色、后层次」")


class TestAdaptivePerImage(unittest.TestCase):
    def test_flat_image_gets_more_than_hard(self):
        with tempfile.TemporaryDirectory() as tmp:
            flat = _write(_scene(0.40), os.path.join(tmp, "flat.png"))
            hard = _write(_scene(0.40, amp=0.18), os.path.join(tmp, "hard.png"))
            res = _run([flat, hard], os.path.join(tmp, "out"), {"clarity": 0.35})
            self.assertEqual(res["meta"]["clarity"]["base"], 0.35)
            per = res["meta"]["clarity"]["perImage"]
            self.assertEqual([e["name"] for e in per], ["flat", "hard"], "必须按照片顺序回报")
            self.assertLess(per[0]["ratio"], per[1]["ratio"])
            self.assertGreater(per[0]["final"], per[1]["final"], "平的图必须多给层次")
            eff = clarity.slider_strength(0.35)   # 滑杆→强度（感知曲线）
            self.assertGreater(eff, 0.35, "光晕滑杆前段要抬幅（旧 35% 档实得 0.35）")
            self.assertGreaterEqual(per[0]["final"], eff)
            self.assertLessEqual(per[1]["final"], eff)
            self.assertLessEqual(per[0]["final"], 1.0)

    def test_stronger_base_gives_stronger_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _scene(0.40, amp=0.06)
            p = _write(src, os.path.join(tmp, "scene.png"))
            lo = _run([p], os.path.join(tmp, "lo"), {"clarity": 0.2})
            hi = _run([p], os.path.join(tmp, "hi"), {"clarity": 0.6})
            self.assertLess(lo["meta"]["clarity"]["perImage"][0]["final"],
                            hi["meta"]["clarity"]["perImage"][0]["final"])
            lo_final = lo["meta"]["clarity"]["perImage"][0]["final"]
            self.assertTrue(np.array_equal(
                _decode(lo["outputs"][0]),
                _jpeg(_graded(clarity.apply_clarity(src, lo_final), {}, glow=lo_final)),
            ), "meta 里记的强度必须就是实际生效的那个值")


    def test_explicit_ten_percent_matches_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _scene(0.40, amp=0.10)
            p = _write(src, os.path.join(tmp, "plain.png"))
            opts = {"style": "vivid", "strength": 1.0}
            a = _run([p], os.path.join(tmp, "a"), dict(opts))
            b = _run([p], os.path.join(tmp, "b"), dict(opts, clarity=0.1))
            self.assertTrue(np.array_equal(_decode(a["outputs"][0]), _decode(b["outputs"][0])))

    def test_zero_disables_and_differs_from_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = _scene(0.40, amp=0.10)
            p = _write(src, os.path.join(tmp, "plain.png"))
            opts = {"style": "vivid", "strength": 1.0}
            a = _run([p], os.path.join(tmp, "a"), dict(opts))
            b = _run([p], os.path.join(tmp, "b"), dict(opts, clarity=0))
            self.assertFalse(
                np.array_equal(_decode(a["outputs"][0]), _decode(b["outputs"][0])),
                "缺省 10% 光晕应与 clarity=0（不启用）不同",
            )


class TestInvalidOption(unittest.TestCase):
    def _one(self, value):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = _scene(0.40, amp=0.10)
        p = _write(src, os.path.join(tmp.name, "plain.png"))
        res = _run([p], os.path.join(tmp.name, "out"), {"clarity": value})
        return res, _jpeg(_graded(src, {}))

    def test_non_numeric_is_off_with_warning(self):
        res, expected = self._one("abc")
        self.assertIsNone(res["meta"]["clarity"])
        self.assertTrue(any("光晕" in w for w in res["warnings"]))
        self.assertTrue(np.array_equal(_decode(res["outputs"][0]), expected))

    def test_nan_is_off_with_warning(self):
        res, expected = self._one(float("nan"))
        self.assertIsNone(res["meta"]["clarity"])
        self.assertTrue(any("光晕" in w for w in res["warnings"]))
        self.assertTrue(np.array_equal(_decode(res["outputs"][0]), expected))

    def test_out_of_range_is_clamped(self):
        res, _ = self._one(2.0)
        self.assertEqual(res["meta"]["clarity"]["base"], 1.0)
        self.assertTrue(any("超出" in w for w in res["warnings"]))
        self.assertLessEqual(res["meta"]["clarity"]["perImage"][0]["final"], 1.0)

        res, expected = self._one(-1.0)
        self.assertIsNone(res["meta"]["clarity"], "负值按 0 夹 = 关闭")
        self.assertTrue(any("超出" in w for w in res["warnings"]))
        self.assertTrue(np.array_equal(_decode(res["outputs"][0]), expected))


class TestCubeExport(unittest.TestCase):
    def test_cube_exported_with_warning_when_clarity_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write(_scene(0.40, amp=0.10), os.path.join(tmp, "scene.png"))
            res = _run([p], os.path.join(tmp, "out"), {"exportCube": True, "clarity": 0.35})
            cube = [o for o in res["outputs"] if o.endswith(".cube")]
            self.assertEqual(len(cube), 1)
            with open(cube[0], encoding="utf-8") as fh:
                self.assertIn("LUT_3D_SIZE", fh.read())
            self.assertTrue(any(".cube" in w and "光晕" in w for w in res["warnings"]),
                            f"缺少说明 .cube 不含光晕的 warning: {res['warnings']}")

    def test_no_cube_warning_when_clarity_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _write(_scene(0.40, amp=0.10), os.path.join(tmp, "scene.png"))
            # 缺省现在 = 10% 光晕，所以「关闭」必须显式传 clarity=0
            res = _run([p], os.path.join(tmp, "out"), {"exportCube": True, "clarity": 0})
            self.assertEqual(len([o for o in res["outputs"] if o.endswith(".cube")]), 1)
            self.assertEqual([w for w in res["warnings"] if "光晕" in w], [])


class TestWorkbenchOp(unittest.TestCase):
    """创意工坊单步算子 `auto_grade`（调色 = 光晕 + 原本的调色）同一口径。"""

    def test_op_default_is_ten_percent_and_zero_disables(self):
        from ai_studio import ops_local

        img = Image.fromarray(_scene(0.40, amp=0.10))
        base = {"style": "natural", "strength": 1.0}
        got_default = np.asarray(ops_local.op_auto_grade(img, dict(base), None))
        got_tenth = np.asarray(ops_local.op_auto_grade(img, dict(base, clarity=0.1), None))
        got_zero = np.asarray(ops_local.op_auto_grade(img, dict(base, clarity=0.0), None))
        self.assertTrue(np.array_equal(got_default, got_tenth),
                        "缺省参数必须等于显式 clarity=0.1（默认 10% 光晕）")
        self.assertFalse(np.array_equal(got_default, got_zero),
                         "默认 10% 光晕不能等同于 clarity=0（不启用）")
        # clarity=0 必须与旧版「只调色」逐字节一致
        plain, _, _ = ops_local.grade_image(img, "natural", 1.0)
        self.assertTrue(np.array_equal(got_zero, np.asarray(plain)))

    def test_catalog_exposes_clarity_slider(self):
        from ai_studio import catalog

        params = catalog.norm_params("auto_grade", {"style": "natural"})
        self.assertEqual(params["clarity"], 0.1)
        spec = catalog.op_spec("auto_grade")["params"]["clarity"]
        self.assertEqual(spec["label"], "光晕")
        self.assertEqual((spec["min"], spec["max"]), (0, 1))
class TestSliderGainAndGlow(unittest.TestCase):
    """2026-12-20：光晕滑杆前段抬幅 + 高光点亮（融入光晕）。"""

    def test_slider_strength_curve(self):
        self.assertEqual(clarity.slider_strength(0.0), 0.0)
        self.assertAlmostEqual(clarity.slider_strength(1.0), 1.0, places=6)
        self.assertGreater(clarity.slider_strength(0.1), 0.2,
                           "默认 10% 档要抬到 ~0.25（旧值 0.10 看不出效果）")
        vals = [clarity.slider_strength(b) for b in (0.05, 0.1, 0.2, 0.5, 0.8, 1.0)]
        self.assertTrue(all(a < b for a, b in zip(vals, vals[1:])),
                        f"滑杆全程必须单调（后半段不能是空的）: {vals}")

    @staticmethod
    def _bright_scene() -> np.ndarray:
        """带真高光（lum 0.80~0.95）与暗部（lum ~0.20）的合成图。"""
        h, w = 240, 320
        yy, xx = np.mgrid[0:h, 0:w]
        lum = np.where(yy < h // 2,
                       0.80 + 0.15 * (xx / w),
                       0.18 + 0.04 * (xx / w))
        base = np.stack([lum, lum, lum], axis=-1) * 255.0
        return np.clip(base, 0, 255).astype(np.uint8)

    def test_glow_lifts_highlights_only(self):
        src = self._bright_scene()
        plain = autograde.grade(src, style="natural", strength=1.0, glow=0.0)[0]
        lit = autograde.grade(src, style="natural", strength=1.0, glow=0.3)[0]
        lp = plain.astype(np.float32) @ np.array([0.2126, 0.7152, 0.0722])
        lt = lit.astype(np.float32) @ np.array([0.2126, 0.7152, 0.0722])
        hi = lp > 190.0
        lo = lp < 90.0
        self.assertGreater(float((lt - lp)[hi].mean()), 2.0,
                           "glow 必须把高光再推亮（默认 10% 档一眼可见）")
        self.assertEqual(float(np.abs(lt - lp)[lo].max()), 0.0,
                         "glow 不得动暗部/中间调")

    def test_workflow_default_ten_percent_brightens_highlights(self):
        """端到端口径：默认 10% 光晕要比 clarity=0 的高光更亮（旧实现看不出）。"""
        with tempfile.TemporaryDirectory() as tmp:
            src = self._bright_scene()
            p = _write(src, os.path.join(tmp, "bright.png"))
            on = _run([p], os.path.join(tmp, "on"), {"style": "natural", "strength": 1.0})
            off = _run([p], os.path.join(tmp, "off"),
                       {"style": "natural", "strength": 1.0, "clarity": 0})
            a = _decode(on["outputs"][0]).astype(np.float32)
            b = _decode(off["outputs"][0]).astype(np.float32)
            lum = np.array([0.2126, 0.7152, 0.0722])
            hi = (b @ lum) > 190.0
            self.assertGreater(float(((a @ lum) - (b @ lum))[hi].mean()), 2.0,
                               "默认 10% 光晕对高光的增幅不足（用户口径：效果不明显）")

    def test_higher_clarity_brightens_highlights_more(self):
        # 用中高光带（lum ~0.65，未到软肩上界）比较 —— 0.95 的纯高光会先碰到软肩饱和。
        h, w = 240, 320
        yy, xx = np.mgrid[0:h, 0:w]
        lum = 0.62 + 0.10 * (xx / w)
        src = np.clip(np.stack([lum, lum, lum], axis=-1) * 255.0, 0, 255).astype(np.uint8)
        outs = []
        for base in (0.1, 0.5):
            eff = clarity.slider_strength(base)
            final = round(clarity.auto_strength(src, eff)[0], 4)
            outs.append(autograde.grade(clarity.apply_clarity(src, final),
                                        style="natural", strength=1.0, glow=final)[0])
        self.assertGreater(float(outs[1].astype(np.float32).mean()),
                           float(outs[0].astype(np.float32).mean()),
                           "光晕拉高必须更亮（高光点亮随滑杆增大）")
        self.assertLessEqual(int(outs[1].max()), 255)


if __name__ == "__main__":
    unittest.main()
