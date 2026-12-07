"""闭眼指标的两条纪律：裁剪便宜且正确 + 占比口径正确。

背景（2026-12-05 实测）：闭眼模型本身 CPU 单眼 **0.049ms**，但旧 `_crop_patch`
每裁一只眼都先 `np.asarray(整张解码图)` —— 2136×1428 实测 8.8~10.9ms/次，
一张 3 脸照片 6 只眼白花 57~64ms，日志里 eye 段 40ms/张 全是这个转换。
改成 PIL 的 32×32 crop 后 0.03~0.06ms/眼。

所以这里守两件事：
  1. **像素等价**：框内完整时，新实现的 patch 必须与旧 numpy 切片逐字节相同
     （否则闭眼判定会悄悄变，而没人会发现）；
  2. **口径**：closed_ratio = 闭眼脸数 / 检出脸数，未测时是 -1.0。
"""

import numpy as np
from PIL import Image

from vcr.services import eye_service


def _ref_patch(img, center, half):
    """旧实现（整图转 numpy 再切片），用来做等价性基准。"""
    w, h = img.size
    cx, cy = int(round(center[0])), int(round(center[1]))
    x1, y1 = cx - half, cy - half
    x2, y2 = cx + half, cy + half
    if x2 <= 0 or y2 <= 0 or x1 >= w or y1 >= h:
        return None
    arr = np.asarray(img, dtype=np.uint8)
    canvas = np.full((32, 32, 3), 114, dtype=np.uint8)
    px1, py1, px2, py2 = max(x1, 0), max(y1, 0), min(x2, w), min(y2, h)
    if px2 <= px1 or py2 <= py1:
        return None
    patch = arr[py1:py2, px1:px2]
    if patch.shape[0] != 32 or patch.shape[1] != 32:
        patch = np.asarray(Image.fromarray(patch).resize((32, 32), Image.BILINEAR),
                           dtype=np.uint8)
    canvas[py1 - max(y1, 0):py1 - max(y1, 0) + patch.shape[0],
           px1 - max(x1, 0):px1 - max(x1, 0) + patch.shape[1]] = patch
    return canvas


def _noise_img(w=400, h=300, seed=7):
    rng = np.random.default_rng(seed)
    return Image.fromarray(rng.integers(0, 255, (h, w, 3), dtype=np.uint8), "RGB")


def test_in_bounds_patch_is_pixel_identical_to_old_slicing():
    img = _noise_img()
    for center in [(200, 150), (40, 40), (360, 260), (16, 16)]:
        new = eye_service._crop_patch(img, center, 16)
        old = _ref_patch(img, center, 16)
        assert (new == old).all(), f"center={center} 裁剪结果与旧实现不一致"


def test_patch_shape_and_dtype():
    img = _noise_img()
    p = eye_service._crop_patch(img, (200, 150), 16)
    assert p.shape == (32, 32, 3) and p.dtype == np.uint8


def test_fully_outside_returns_none():
    img = _noise_img()
    assert eye_service._crop_patch(img, (-100, -100), 16) is None
    assert eye_service._crop_patch(img, (9000, 9000), 16) is None


def test_edge_patch_is_gray_filled():
    """贴边（只露出一部分）时缺的部分补 114 灰，而不是拉伸整块。"""
    img = Image.new("RGB", (400, 300), (255, 255, 255))
    p = eye_service._crop_patch(img, (4, 4), 16)   # 左/上都越界
    assert p.shape == (32, 32, 3)
    assert (p[0, 0] == 114).all(), "越界角应补灰"
    assert (p[-1, -1] == 255).all(), "框内角应是原像素"


# ── 占比口径 ─────────────────────────────────────────────────────

class _FakeRegistry:
    """按队列返回**闭眼**概率（= 模型输出第 0 维，语义见 eye_service._closed_prob）。"""

    def __init__(self, probs):
        self._probs = list(probs)
        self.eye_closed = object()          # 非 None = 模型可用

    def run(self, key, tensor):
        assert key == "eye_closed"
        v = self._probs.pop(0)
        # 第 0 维 = closed，第 1 维 = open
        return [np.array([[[v]], [[1.0 - v]]], dtype=np.float32)]


class _Face:
    """眼距 60px 的脸（> 判定下限 45px，2026-12-05 闸门收紧后仍可判）。"""

    def __init__(self, cx, cy):
        self.kps = np.array([[cx - 30, cy], [cx + 30, cy], [cx, cy + 20],
                             [cx - 20, cy + 60], [cx + 20, cy + 60]], dtype=np.float32)


def test_closed_ratio_counts_faces_not_eyes():
    # 纯灰底 (200,200,200)：感知亮度 200 ≥ EYE_LUMA_MIN，方差低但那是**测试图**——
    # 质量闸门只拦「模型要看的真实照片」，测试里噪声眼块方差需要 ≥ EYE_VAR_MIN。
    # 用噪声图代替纯色底过闸门，模型桩照旧按队列返回概率。
    rng = np.random.default_rng(11)
    img = Image.fromarray(rng.integers(120, 200, (300, 400, 3), dtype=np.uint8), "RGB")
    faces = [_Face(100, 100), _Face(250, 150)]
    # 第一张脸两眼都闭（0.9/0.9，min=0.9 ≥ 0.75），第二张都睁（0.1/0.1）→ 1/2
    reg = _FakeRegistry([0.9, 0.9, 0.1, 0.1])
    out = eye_service.analyze_faces(img, faces, reg, dec_scale=1.0)
    assert out["closed_ratio"] == 0.5
    assert out["face_blur_avg"] >= 0.0


def test_dark_or_flat_eye_patches_are_not_judged():
    """质量闸门（2026-12-05）：眼块过暗或无纹理的脸不参与判定，全被拦 → 0.0。

    误判复盘（BUG-2026-1205-001 后续）：暗蓝光/逆光/关键点偏移的眼块被模型判成
    「闭眼」p50=0.98 —— 质量不足的图块任何输出都是假数据，直接不判。
    """
    # 过暗：眼块亮度 < EYE_LUMA_MIN
    dark = Image.new("RGB", (400, 300), (15, 15, 20))
    # 无纹理：纯色亮底，方差 ≈ 0 < EYE_VAR_MIN（关键点偏移裁到纯色背景的形态）
    flat = Image.new("RGB", (400, 300), (200, 200, 200))
    reg = _FakeRegistry([])          # 不该被消费
    assert eye_service.analyze_faces(dark, [_Face(200, 150)], reg, 1.0)["closed_ratio"] == 0.0
    assert eye_service.analyze_faces(flat, [_Face(200, 150)], reg, 1.0)["closed_ratio"] == 0.0


def test_one_sided_open_eye_is_not_closed():
    """聚合口径：双眼 min（2026-12-05）。旧「取平均」下单眼 0.9 + 单眼 0.2 = 0.55
    不过阈值但已经很擦边；min 口径一只眼没闭就不是闭眼（双票确认）。"""
    rng = np.random.default_rng(3)
    img = Image.fromarray(rng.integers(120, 200, (300, 400, 3), dtype=np.uint8), "RGB")
    reg = _FakeRegistry([0.9, 0.3])   # 左眼闭、右眼睁
    out = eye_service.analyze_faces(img, [_Face(200, 150)], reg, 1.0)
    assert out["closed_ratio"] == 0.0


def test_closed_prob_reads_index_zero():
    """维度语义：index 0 = closed。取错维度会把睁眼当闭眼（BUG-2026-1205-001）。"""
    class _R:
        def run(self, _key, _t):
            return [np.array([[[0.9]], [[0.1]]], dtype=np.float32)]

    p = eye_service._closed_prob(_R(), object(), np.zeros((32, 32, 3), np.uint8))
    assert abs(p - 0.9) < 1e-6


def test_small_faces_are_not_judged():
    """眼距 < 45px 的脸不参与判定（2026-12-05 闸门收紧），无人可判 → 0.0。"""
    img = Image.new("RGB", (400, 300), (200, 200, 200))

    class _TinyFace:
        # 眼距只有 6px
        kps = np.array([[100, 100], [106, 100], [103, 108], [101, 114], [105, 114]], np.float32)

    class _R:
        eye_closed = object()

        def run(self, *_a, **_k):          # pragma: no cover - 不该被调用
            raise AssertionError("眼距太小不该推理")

    out = eye_service.analyze_faces(img, [_TinyFace()], _R(), 1.0)
    assert out["closed_ratio"] == 0.0


def test_no_faces_means_untested():
    out = eye_service.analyze_faces(Image.new("RGB", (50, 50)), [], _FakeRegistry([]))
    assert out == {"closed_ratio": -1.0, "face_blur_avg": -1.0}


def test_model_missing_keeps_closed_ratio_untested_but_blur_measured():
    """闭眼模型没下载时，闭眼指标 -1（未测），清晰度照常算 —— 别把整条腿废掉。"""
    class _NoModel:
        eye_closed = None

        def run(self, *_a, **_k):          # pragma: no cover - 不该被调用
            raise AssertionError("模型缺失时不该推理")

    img = Image.new("RGB", (400, 300), (180, 170, 160))
    out = eye_service.analyze_faces(img, [_Face(200, 150)], _NoModel(), 1.0)
    assert out["closed_ratio"] == -1.0
    assert out["face_blur_avg"] >= 0.0
