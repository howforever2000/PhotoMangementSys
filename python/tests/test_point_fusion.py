"""连续纯点算子融合（B1）单测。

覆盖两层：
  1. `pointfusion.can_fuse` 的判定边界（哪些串该融合、哪些不该）；
  2. 融合结果与「逐步原路径」的数值一致性（均值误差在既有 LUT 量化量级内）；
  3. `pipeline.execute_plan` 集成后，融合开关打开/关闭的成片一致、步骤事件仍是
     每步一行且 index 顺序不变。
"""
import os
import sys
import unittest

import numpy as np
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))

from ai_studio import ops_local, pipeline, pointfusion  # noqa: E402


def _colorful_image(w=80, h=60, seed=7):
    """带明确色彩与渐变的合成图（触发调色/饱和的真实分支，而不是灰片）。"""
    rng = np.random.default_rng(seed)
    base = np.zeros((h, w, 3), dtype=np.float32)
    base[..., 0] = np.linspace(20, 235, w)[None, :]          # R: 横向渐变
    base[..., 1] = np.linspace(30, 210, h)[:, None]          # G: 纵向渐变
    base[..., 2] = 140.0                                     # B: 常量
    base += rng.normal(0, 12, size=base.shape)               # 加噪声，避免退化成纯色
    return Image.fromarray(np.clip(base, 0, 255).astype(np.uint8))


def _mean_abs_diff(a: Image.Image, b: Image.Image) -> float:
    x = np.asarray(a, dtype=np.int16)
    y = np.asarray(b, dtype=np.int16)
    return float(np.abs(x - y).mean())


# 融合只对「纯点运算」成立：auto_grade 默认带「光晕」(clarity=0.1) 后不再是点运算，
# 所以测试里的 AG 显式关闭光晕（clarity=0）代表可融合的纯调色形态。
AG = {"op": "auto_grade", "params": {"style": "natural", "strength": 1.0, "clarity": 0.0}}


class CanFuseTest(unittest.TestCase):
    def test_autograde_then_nonzero_vibrance_is_fusable(self):
        run = [AG, {"op": "local_vibrance", "params": {"saturation": 0.2}}]
        self.assertTrue(pointfusion.can_fuse(run))

    def test_zero_vibrance_is_not_fused(self):
        # vibrance=0 本来就是 no-op，融合无收益 → 不改变执行路径。
        run = [AG, {"op": "local_vibrance", "params": {"saturation": 0.0, "vibrance": 0.0}}]
        self.assertFalse(pointfusion.can_fuse(run))

    def test_single_step_is_not_fused(self):
        self.assertFalse(pointfusion.can_fuse([AG]))
        self.assertFalse(pointfusion.can_fuse(
            [{"op": "local_vibrance", "params": {"vibrance": 0.3}}]))

    def test_vibrance_only_run_is_fusable(self):
        run = [{"op": "local_vibrance", "params": {"vibrance": 0.3}},
               {"op": "local_vibrance", "params": {"saturation": 0.1}}]
        self.assertTrue(pointfusion.can_fuse(run))

    def test_non_point_op_blocks_fusion(self):
        run = [AG, {"op": "local_clarity", "params": {"clarity": 0.3}}]
        self.assertFalse(pointfusion.can_fuse(run))

    def test_autograde_not_first_blocks_fusion(self):
        run = [{"op": "local_vibrance", "params": {"vibrance": 0.3}}, AG]
        self.assertFalse(pointfusion.can_fuse(run))

    def test_double_autograde_blocks_fusion(self):
        run = [AG, AG, {"op": "local_vibrance", "params": {"vibrance": 0.3}}]
        self.assertFalse(pointfusion.can_fuse(run))

    def test_autograde_with_clarity_blocks_fusion(self):
        """光晕（clarity）是邻域运算：开着就不能烘进 LUT（否则融合路径会静默丢掉光晕）。"""
        run = [{"op": "auto_grade", "params": {"style": "natural", "clarity": 0.1}},
               {"op": "local_vibrance", "params": {"vibrance": 0.3}}]
        self.assertFalse(pointfusion.can_fuse(run))
        # 缺省 clarity（=10%，见 op_catalog 默认）也不可融合
        run2 = [{"op": "auto_grade", "params": {"style": "natural"}},
                {"op": "local_vibrance", "params": {"vibrance": 0.3}}]
        self.assertFalse(pointfusion.can_fuse(run2))


class FuseEquivalenceTest(unittest.TestCase):
    def test_fused_matches_sequential_grade_then_vibrance(self):
        img = _colorful_image()
        run = [AG, {"op": "local_vibrance", "params": {"saturation": 0.25, "vibrance": 0.1}}]
        fused = pointfusion.fuse(img, run)

        seq = ops_local.op_auto_grade(img, AG["params"], None)
        seq = ops_local.op_local_vibrance(
            seq, {"saturation": 0.25, "vibrance": 0.1}, None)

        self.assertEqual(fused.size, img.size)
        # 既有 LUT 链路的量化量级是「均值 <2 级」，融合只多一层 33³ 复合，不应超过它。
        self.assertLess(_mean_abs_diff(fused, seq), 2.0)

    def test_grade_only_fusion_is_bit_identical_to_op_auto_grade(self):
        # 串里只有 auto_grade（无有效 vibrance）不会被 can_fuse 选中；直接验证 fuse 的
        # 纯调色分支与 op_auto_grade 走的是同一条 analyze→build_lut→apply_cube 路径。
        img = _colorful_image()
        fused = pointfusion.fuse(img, [AG])
        seq = ops_local.op_auto_grade(img, AG["params"], None)
        self.assertEqual(_mean_abs_diff(fused, seq), 0.0)

    def test_vibrance_only_fusion_matches_chroma_adjust(self):
        img = _colorful_image()
        run = [{"op": "local_vibrance", "params": {"saturation": 0.0, "vibrance": 0.35}}]
        fused = pointfusion.fuse(img, run)
        arr = np.asarray(img, dtype=np.uint8)
        from ai_studio import autograde
        seq = autograde.chroma_adjust(arr, 0.0, 0.35)
        self.assertLess(_mean_abs_diff(fused, Image.fromarray(seq)), 2.0)

    def test_fuse_does_not_mutate_input(self):
        img = _colorful_image()
        before = np.asarray(img).copy()
        pointfusion.fuse(img, [AG, {"op": "local_vibrance", "params": {"vibrance": 0.2}}])
        self.assertTrue(np.array_equal(before, np.asarray(img)))


class PipelineIntegrationTest(unittest.TestCase):
    def _plan(self):
        return pipeline.validate_plan({
            "intent": "t",
            "steps": [
                {"op": "auto_grade", "params": {"style": "natural", "strength": 1.0}},
                {"op": "local_vibrance", "params": {"saturation": 0.2, "vibrance": 0.1}},
            ],
        })

    def test_fused_and_unfused_outputs_match(self):
        img = _colorful_image()
        plan = self._plan()
        out_f = pipeline.execute_plan(img.copy(), plan, None, log_tag=None, fuse_point_ops=True)
        out_s = pipeline.execute_plan(img.copy(), plan, None, log_tag=None, fuse_point_ops=False)
        self.assertEqual(out_f.size, out_s.size)
        self.assertLess(_mean_abs_diff(out_f, out_s), 2.0)

    def test_step_events_preserved_under_fusion(self):
        img = _colorful_image()
        plan = self._plan()

        def run(fuse):
            events = []
            pipeline.execute_plan(img.copy(), plan, None, on_step=events.append,
                                  log_tag=None, fuse_point_ops=fuse)
            final = {e["index"]: e for e in events if e["status"] != "running"}
            return events, final

        ev_f, final_f = run(True)
        ev_s, final_s = run(False)
        # 每步仍各有一行终态，index 1..2 都在，且顺序一致（融合不吞步骤）。
        self.assertEqual(sorted(final_f), [1, 2])
        self.assertEqual(sorted(final_s), [1, 2])
        self.assertEqual([e["index"] for e in final_f.values() if e["status"] == "done"], [1, 2])
        # 融合段每个 index 都发过 running 事件。
        self.assertEqual({e["index"] for e in ev_f if e["status"] == "running"}, {1, 2})


if __name__ == "__main__":
    unittest.main()
