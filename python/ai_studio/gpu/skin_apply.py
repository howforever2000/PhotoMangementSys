"""人脸 ROI 皮肤算子（祛痘 / 磨皮）的 GPU 执行器。

覆盖两个 CPU 重头函数（24MP 真脸 ROI ~1000×1200 实测）：
  - `blemish.retouch_blemishes`：763ms（8 趟 blur_f + Lab 往返）
  - `skinretouch.smooth_skin`  ：985ms（含祛痘 + 低频/高频分离 + 细高频回注 + 羽化贴回）

口径与 CPU 同源：
  - Lab 转换 = `colortransfer.rgb_to_lab / lab_to_rgb`（同一套矩阵/白点/分段函数）；
  - 模糊 = `blemish.blur_f`（3 遍盒式、边缘复制）；磨皮的低频与掩码羽化在 CPU 是
    Pillow 高斯，GPU 用同一套 3 遍盒式近似（实测与 PIL 差 ≤0.83/255），所以对齐阈值
    比 LUT 类宽松（见 tests/test_gpu_filters.py::TestGpuSkin）；
  - 掩码/强度阈值/早退语义与 CPU 一致（不满足时返回 None → 走原 CPU 实现）。
"""
from __future__ import annotations

import struct

import numpy as np

from .. import blemish as blemish_mod
from . import blur as gpu_blur
from . import device, engine, shaders

# ROI 像素门槛：小于这个面积时 CPU 也只要几毫秒，GPU 的 ~50 次 dispatch 不划算。
_MIN_PIXELS = 40_000


def _u(dev, payload: bytes):
    return engine.upload(
        dev, payload, dev.wgpu.BufferUsage.UNIFORM | dev.wgpu.BufferUsage.COPY_DST
    )


# ---------------------------------------------------------------- 祛痘链（GPU 缓冲版）
def _blemish_chain(dev, src_buf, mask_buf, w: int, h: int, amt: float,
                   r: float, coh_r: float, feather_r: float, hold: list):
    """在 GPU 上跑完整条 `retouch_blemishes`，返回结果 u32 像素缓冲（不下载）。"""
    wgpu = dev.wgpu
    n = w * h
    storage = wgpu.BufferUsage.STORAGE

    def new4():
        b = dev.acquire(n * 16, storage)
        hold.append(b)
        return b

    def new1(copy_src=False):
        usage = storage | (wgpu.BufferUsage.COPY_SRC if copy_src else 0)
        b = dev.acquire(n * 4, usage)
        hold.append(b)
        return b

    # Lab：u8 RGB → (L,a,b,0)
    lab = new4()
    uni = _u(dev, struct.pack("<4I", w, h, 0, 0))
    hold.append(uni)
    engine.run_pass(
        dev, dev.pipeline("lab_split", shaders.WGSL_LAB_SPLIT),
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": src_buf, "offset": 0, "size": n * 4}},
            {"binding": 2, "resource": {"buffer": lab, "offset": 0, "size": n * 16}},
        ],
        engine.dispatch_grid(w, h),
    )

    r_i = max(1, int(round(r)))
    loc, t = gpu_blur.box_blur_field4(dev, lab, w, h, r_i, 3)
    hold.extend(t)

    # 残差（只算 L/a）→ 斑点尺度低通
    res = new4()
    uni = _u(dev, struct.pack("<4I", n, 0, 0, 0))
    hold.append(uni)
    engine.run_pass(
        dev, dev.pipeline("blemish_resid", shaders.WGSL_BLEMISH_RESID),
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": lab, "offset": 0, "size": n * 16}},
            {"binding": 2, "resource": {"buffer": loc, "offset": 0, "size": n * 16}},
            {"binding": 3, "resource": {"buffer": res, "offset": 0, "size": n * 16}},
        ],
        ((n + 63) // 64, 1),
    )
    coh, t = gpu_blur.box_blur_field4(dev, res, w, h, max(1, int(round(coh_r))), 3)
    hold.extend(t)

    # 判据 → 通过量
    alpha1 = new1()
    uni = _u(dev, struct.pack("<4I", n, 0, 0, 0))
    hold.append(uni)
    engine.run_pass(
        dev, dev.pipeline("blemish_score", shaders.WGSL_BLEMISH_SCORE),
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": coh, "offset": 0, "size": n * 16}},
            {"binding": 2, "resource": {"buffer": mask_buf, "offset": 0, "size": n * 4}},
            {"binding": 3, "resource": {"buffer": alpha1, "offset": 0, "size": n * 4}},
        ],
        ((n + 63) // 64, 1),
    )

    fr_i = max(1, int(round(feather_r)))
    alpha_blur, t = gpu_blur.box_blur_field(dev, alpha1, w, h, fr_i, 3, "edge")
    hold.extend(t)
    mask_blur, t = gpu_blur.box_blur_field(dev, mask_buf, w, h, fr_i, 3, "edge")
    hold.extend(t)

    alpha2 = new1()
    edge = new1()
    uni = _u(dev, struct.pack("<4I4f", n, 0, 0, 0, amt, 0.0, 0.0, 0.0))
    hold.append(uni)
    engine.run_pass(
        dev, dev.pipeline("blemish_finish", shaders.WGSL_BLEMISH_FINISH),
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": alpha_blur, "offset": 0, "size": n * 4}},
            {"binding": 2, "resource": {"buffer": mask_blur, "offset": 0, "size": n * 4}},
            {"binding": 3, "resource": {"buffer": mask_buf, "offset": 0, "size": n * 4}},
            {"binding": 4, "resource": {"buffer": alpha2, "offset": 0, "size": n * 4}},
            {"binding": 5, "resource": {"buffer": edge, "offset": 0, "size": n * 4}},
        ],
        ((n + 63) // 64, 1),
    )

    dst = new1(copy_src=True)
    uni = _u(dev, struct.pack("<4I", w, h, 0, 0))
    hold.append(uni)
    engine.run_pass(
        dev, dev.pipeline("blemish_apply", shaders.WGSL_BLEMISH_APPLY),
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": src_buf, "offset": 0, "size": n * 4}},
            {"binding": 2, "resource": {"buffer": lab, "offset": 0, "size": n * 16}},
            {"binding": 3, "resource": {"buffer": loc, "offset": 0, "size": n * 16}},
            {"binding": 4, "resource": {"buffer": alpha2, "offset": 0, "size": n * 4}},
            {"binding": 5, "resource": {"buffer": edge, "offset": 0, "size": n * 4}},
            {"binding": 6, "resource": {"buffer": dst, "offset": 0, "size": n * 4}},
        ],
        engine.dispatch_grid(w, h),
    )
    return dst


# ---------------------------------------------------------------- 公开入口
def retouch_blemishes_u8(rgb_u8: np.ndarray, mask: np.ndarray,
                         amount: float = 0.65, radius: float = 0.0):
    """GPU 版 `blemish.retouch_blemishes`；不满足/不可用/失败返回 None。"""
    if not device.filters_enabled():
        return None
    src = np.ascontiguousarray(rgb_u8)
    if src.ndim != 3 or src.shape[2] < 3:
        return None
    h, w = src.shape[:2]
    if h < 8 or w < 8 or h * w < _MIN_PIXELS:
        return None
    amt = blemish_mod._clamp_amount(amount)
    m = np.clip(np.asarray(mask, dtype=np.float32), 0.0, 1.0)
    if amt <= 0.0 or m.size == 0 or float(m.max()) <= 0.0:
        return None
    r = float(radius) if radius and float(radius) > 0.0 else max(3.0, min(h, w) * 0.02)
    r = max(1.0, r)
    coh_r = max(1.0, r * blemish_mod._COHERENCE_SCALE)
    feather_r = max(1.0, r * blemish_mod._FEATHER_SCALE)
    if not device.available():
        return None
    try:
        with device.compute_guard("blemish") as dev:
            hold: list = []
            try:
                src_buf = engine.upload(dev, engine.pack_rgba(src[..., :3]))
                mask_buf = engine.storage_f32(dev, m)
                hold.extend([src_buf, mask_buf])
                dst = _blemish_chain(dev, src_buf, mask_buf, w, h, amt, r, coh_r,
                                     feather_r, hold)
                raw = engine.read_bytes(dev, dst, w * h * 4)
            finally:
                for b in hold:
                    dev.release(b)
            return engine.unpack_rgb(raw, h, w)
    except device.GpuUnavailable:
        return None
    except Exception as e:  # noqa: BLE001
        device.note_failure(e, "blemish")
        return None


def smooth_skin_u8(rgb_u8: np.ndarray, mask: np.ndarray, strength: float = 0.45,
                   radius: float = 0.0, keep_texture: float = 0.55,
                   blemish_amount: float | None = None,
                   blemish_radius: float = 0.0):
    """GPU 版 `skinretouch.smooth_skin`（先祛痘 → 高低频分离磨皮 → 毛孔回注 → 羽化贴回）。"""
    if not device.filters_enabled():
        return None
    src = np.ascontiguousarray(rgb_u8)
    if src.ndim != 3 or src.shape[2] < 3:
        return None
    h, w = src.shape[:2]
    if h < 8 or w < 8 or h * w < _MIN_PIXELS:
        return None
    s = float(max(0.0, min(1.0, strength)))
    m = np.clip(np.asarray(mask, dtype=np.float32), 0.0, 1.0)
    if s <= 0.0 or m.size == 0 or float(m.max()) <= 0.0:
        return None
    r = float(radius) if radius and float(radius) > 0 else max(1.5, min(h, w) * 0.006)
    amt = blemish_mod.DEFAULT_AMOUNT * (0.65 + 0.35 * s)
    if blemish_amount is not None:
        amt = float(blemish_amount)
    br = float(blemish_radius) if blemish_radius and float(blemish_radius) > 0 else r * 4.0
    if not device.available():
        return None
    try:
        with device.compute_guard("smooth_skin") as dev:
            hold: list = []
            try:
                return _smooth_run(dev, src[..., :3], m, s, r, keep_texture, amt, br, hold)
            finally:
                for b in hold:
                    dev.release(b)
    except device.GpuUnavailable:
        return None
    except Exception as e:  # noqa: BLE001
        device.note_failure(e, "smooth_skin")
        return None


def _smooth_run(dev, rgb, mask, s, r, keep_texture, amt, br, hold):
    wgpu = dev.wgpu
    h, w = rgb.shape[:2]
    n = w * h
    nbytes = n * 4
    n4 = n * 16

    def new1(usage):
        b = dev.acquire(nbytes, usage)
        hold.append(b)
        return b

    def new4():
        b = dev.acquire(n4, wgpu.BufferUsage.STORAGE)
        hold.append(b)
        return b

    src_buf = engine.upload(dev, engine.pack_rgba(rgb))
    mask_buf = engine.storage_f32(dev, mask)
    hold.extend([src_buf, mask_buf])

    # 1) 先祛痘
    coh_r = max(1.0, br * blemish_mod._COHERENCE_SCALE)
    feather_r = max(1.0, br * blemish_mod._FEATHER_SCALE)
    base_buf = _blemish_chain(dev, src_buf, mask_buf, w, h, amt, max(1.0, br),
                              coh_r, feather_r, hold)

    # 2) 低频（base 作为 float RGB 平面，3 遍盒式）
    src4 = new4()
    uni = _u(dev, struct.pack("<4I", w, h, 0, 0))
    hold.append(uni)
    engine.run_pass(
        dev, dev.pipeline("rgb_split", shaders.WGSL_RGB_SPLIT),
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": base_buf, "offset": 0, "size": nbytes}},
            {"binding": 2, "resource": {"buffer": src4, "offset": 0, "size": n4}},
        ],
        engine.dispatch_grid(w, h),
    )
    low4, t = gpu_blur.box_blur_field4(dev, src4, w, h, max(1, int(round(r))), 3)
    hold.extend(t)

    # 3) high = src - low；smoothed = low + high * keep_eff
    keep = float(max(0.0, min(1.0, keep_texture)))
    keep_eff = keep + (1.0 - keep) * (1.0 - s)
    high4 = new4()
    smooth4 = new4()
    uni = _u(dev, struct.pack("<4I4f", n, 0, 0, 0, keep_eff, 0.0, 0.0, 0.0))
    hold.append(uni)
    engine.run_pass(
        dev, dev.pipeline("skin_base", shaders.WGSL_SKIN_BASE),
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": src4, "offset": 0, "size": n4}},
            {"binding": 2, "resource": {"buffer": low4, "offset": 0, "size": n4}},
            {"binding": 3, "resource": {"buffer": high4, "offset": 0, "size": n4}},
            {"binding": 4, "resource": {"buffer": smooth4, "offset": 0, "size": n4}},
        ],
        ((n + 63) // 64, 1),
    )

    # 4) 毛孔级细高频回注：fine = high - blur_f(high, max(1, r*1.6))
    r_fine = max(1, int(round(max(1.0, r * 1.6))))
    hi_blur, t = gpu_blur.box_blur_field4(dev, high4, w, h, r_fine, 3)
    hold.extend(t)
    uni = _u(dev, struct.pack("<4I4f", n, 0, 0, 0, keep * 0.20, 0.0, 0.0, 0.0))
    hold.append(uni)
    engine.run_pass(
        dev, dev.pipeline("skin_fine", shaders.WGSL_SKIN_FINE),
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": high4, "offset": 0, "size": n4}},
            {"binding": 2, "resource": {"buffer": hi_blur, "offset": 0, "size": n4}},
            {"binding": 3, "resource": {"buffer": smooth4, "offset": 0, "size": n4}},
        ],
        ((n + 63) // 64, 1),
    )

    # 5) 掩码羽化（box3 ≈ PIL 高斯）→ 乘 s → 贴回
    r_feather = max(1, int(round(r)))
    feather_buf, t = gpu_blur.box_blur_field(dev, mask_buf, w, h, r_feather, 3, "edge")
    hold.extend(t)
    dst = new1(wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    uni = _u(dev, struct.pack("<4I4f", w, h, 0, 0, s, 0.0, 0.0, 0.0))
    hold.append(uni)
    engine.run_pass(
        dev, dev.pipeline("skin_out", shaders.WGSL_SKIN_OUT),
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": base_buf, "offset": 0, "size": nbytes}},
            {"binding": 2, "resource": {"buffer": smooth4, "offset": 0, "size": n4}},
            {"binding": 3, "resource": {"buffer": feather_buf, "offset": 0, "size": nbytes}},
            {"binding": 4, "resource": {"buffer": dst, "offset": 0, "size": nbytes}},
        ],
        engine.dispatch_grid(w, h),
    )
    raw = engine.read_bytes(dev, dst, nbytes)
    return engine.unpack_rgb(raw, h, w)
