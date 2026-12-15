"""胶片整链的 GPU 执行器（`film_render.film_array` 的像素段）。

与 CPU 路径的分工（**数学口径完全同源**，CPU numpy 实现保留为参考与 fallback）：
  CPU（只碰 1/4 图与标量）：
    场景统计 `analyze`（调用方已做）→ `adapted_params` → 曝光归一 `exposure_for_luma`
    → 1/4 图 FFT 光晕 `halation_glow` → 1/4 图肤色蒙版 `skin_mask_small`
    → 33³ 胶片 LUT 烘焙 `film_lut_grid`（两张：蒙版 0 / 蒙版 1）
    → L2 后调 33³ LUT `grade_lut_grid` → 配方颗粒半分辨率噪声场（同 seed 同 RNG）
  GPU（全分辨率，整条链只上图一次、下图一次）：
    解码 → 白平衡 → +光晕(1/4 场按 `_up4_smooth` 同款整数插值放大)
    → 胶片 3D LUT 采样（肤色双表按蒙版混合）→ 配方颗粒 → L2 后调 LUT
    → 量化 → 强度混合 → 黑白场还原 → L2 颗粒 → 暗角 → 打包 u8

两个入口（与 lut_apply/clarity_apply 同构）：
  - `render_film_array`：单算子调用（自己上传/读回一次）；
  - `render_film_buf`：GPU 会话内部用 —— 读驻留 `src_buf`、写 `dst_buf`，零往返。
"""
from __future__ import annotations

import struct
from collections import OrderedDict

import numpy as np

from .. import film_engine as fe
from .. import film_styles, lutcube
from . import device, engine, shaders

_MIN_PIXELS = 160_000

# 配方颗粒噪声场：同 seed 同尺寸反复用（拖滑杆时不必每次重生成 24MP 的 1/4 图噪声，
# 24MP 下这一项就是 ~70ms）。LRU 4 条（每条最大 24MB）。
_GRAIN_CACHE: "OrderedDict[tuple, np.ndarray]" = OrderedDict()
_GRAIN_CACHE_MAX = 4


def _grain_field(seed: int, gh: int, gw: int) -> np.ndarray:
    """与 `film_engine.add_grain` 同源的半分辨率噪声场（同 seed → 同数值）。"""
    key = (int(seed), int(gh), int(gw))
    hit = _GRAIN_CACHE.get(key)
    if hit is not None:
        _GRAIN_CACHE.move_to_end(key)
        return hit
    rng = np.random.default_rng(seed)
    n = rng.normal(0.0, 1.0, (gh, gw)).astype(np.float32)
    n /= max(float(n.std()), 1e-6)
    _GRAIN_CACHE[key] = n
    while len(_GRAIN_CACHE) > _GRAIN_CACHE_MAX:
        _GRAIN_CACHE.popitem(last=False)
    return n


def render_film_array(
    rgb: np.ndarray,
    recipe: dict,
    stats: dict,
    *,
    look: float = 1.0,
    strength: float = 1.0,
    anchor: float = 0.0,
    grain: float = 0.0,
    vignette: float = 0.0,
    grade: str = "",
    grade_strength: float = 0.0,
    seed: int = 0,
    halation: float = 1.0,
) -> np.ndarray | None:
    """GPU 版 `film_render.film_array`；不可用 / 不划算 / 失败时返回 None。"""
    if not device.filters_enabled():
        return None
    img = np.ascontiguousarray(rgb)
    if img.ndim != 3 or img.shape[2] < 3:
        return None
    h, w = img.shape[:2]
    if h < 8 or w < 8 or h * w < _MIN_PIXELS:
        return None
    # 参数错误（未知 grade）必须与 CPU 同一条错误路径：先校验再进 GPU，避免被
    # 通用异常处理吞成「静默回退 CPU」。
    preset = None
    gs = float(np.clip(grade_strength, 0.0, 1.4)) if grade else 0.0
    if grade:
        preset = film_styles.GRADES.get(grade)
        if preset is None:
            raise ValueError(f"未知的后调: {grade}")
    if not device.available():
        return None
    try:
        with device.compute_guard("film") as dev:
            return _run(dev, img[..., :3], recipe, stats, look=float(look),
                        strength=float(np.clip(strength, 0.0, 1.0)),
                        anchor=float(anchor), grain=float(grain),
                        vignette=float(vignette), grade=grade, preset=preset,
                        gs=gs, seed=int(seed), halation=float(halation))
    except device.GpuUnavailable:
        return None
    except Exception as e:  # noqa: BLE001 —— 失败只降级，不打断业务
        device.note_failure(e, "film")
        return None


def render_film_buf(dev, src_buf, h: int, w: int, recipe: dict, stats: dict,
                    dst_buf, hold: list, *, look: float = 1.0, strength: float = 1.0,
                    anchor: float = 0.0, grain: float = 0.0, vignette: float = 0.0,
                    grade: str = "", preset=None, gs: float = 0.0, seed: int = 0,
                    halation: float = 1.0) -> None:
    """GPU 会话内部：读驻留 `src_buf`、写 `dst_buf`（不读回）。"""
    wgpu = dev.wgpu
    h4, w4 = h // 4, w // 4
    n_px = h * w
    nbytes = n_px * 4

    p = fe.adapted_params(recipe, stats, look)
    gains = np.asarray(stats["wb_gains"], dtype=np.float32)
    g = 1.0 + (gains - 1.0) * np.float32(stats["wb_strength"])
    wb_r, wb_g, wb_b = (float(g[0]), float(g[1]), float(g[2]))

    dec = engine.upload(dev, np.ascontiguousarray(fe._DEC8, dtype=np.float32).tobytes())
    hold.append(dec)
    lins_buf = dev.acquire(w4 * h4 * 16, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    ys_buf = dev.acquire(w4 * h4 * 4, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
    hold.extend([lins_buf, ys_buf])
    glow_buf = None
    mask_buf = None
    grain_buf = None
    bw_buf = None

    # ---- 第 1 趟：1/4 图（线性光 + 亮度），给曝光/光晕/蒙版用 ----
    pipe_prep = dev.pipeline("film_prep", shaders.WGSL_FILM_PREP)
    uni = _uniform(dev, struct.pack("<4I4f", w, h, w4, h4, wb_r, wb_g, wb_b, 0.0))
    hold.append(uni)
    engine.run_pass(
        dev, pipe_prep,
        [
            {"binding": 0, "resource": {"buffer": uni}},
            {"binding": 1, "resource": {"buffer": src_buf, "offset": 0, "size": nbytes}},
            {"binding": 2, "resource": {"buffer": dec, "offset": 0, "size": 1024}},
            {"binding": 3, "resource": {"buffer": lins_buf, "offset": 0, "size": w4 * h4 * 16}},
            {"binding": 4, "resource": {"buffer": ys_buf, "offset": 0, "size": w4 * h4 * 4}},
        ],
        engine.dispatch_grid(w4, h4),
    )
    y_s = np.frombuffer(engine.read_bytes(dev, ys_buf, w4 * h4 * 4), dtype=np.float32)
    y_s = y_s.reshape(h4, w4).copy()

    # ---- CPU 小图段：曝光 / 光晕 FFT ----
    exp_scale, _ = fe.exposure_for_luma(
        y_s, stats["features"], float(p.get("ev_bias", 0.0)), float(p.get("exp_norm", 0.80))
    )
    glow_small, tint = fe.halation_glow(
        y_s, h, w, float(p["halation"]), str(p.get("halation_mode") or "glow"),
        halation, float(p.get("halation_warmth", 1.0)),
    )
    if glow_small is not None:
        glow_buf = engine.storage_f32(dev, glow_small)
        hold.append(glow_buf)

    sp = float(p.get("skin_protect", 0.0))
    if sp > 0:
        if glow_small is not None:
            # 第 1b 趟：把光晕加到线性光上再 4×4 块平均（与 _down4(clip(lin)) 对齐）
            pipe_glow = dev.pipeline("film_prep_glow", shaders.WGSL_FILM_PREP_GLOW)
            lins2 = dev.acquire(
                w4 * h4 * 16, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC
            )
            hold.append(lins2)
            uni_g = _uniform(
                dev,
                struct.pack("<4I4f4f", w, h, w4, h4, wb_r, wb_g, wb_b, 0.0,
                            float(tint[0]), float(tint[1]), float(tint[2]), 0.0),
            )
            hold.append(uni_g)
            engine.run_pass(
                dev, pipe_glow,
                [
                    {"binding": 0, "resource": {"buffer": uni_g}},
                    {"binding": 1, "resource": {"buffer": src_buf, "offset": 0, "size": nbytes}},
                    {"binding": 2, "resource": {"buffer": dec, "offset": 0, "size": 1024}},
                    {"binding": 3, "resource": {
                        "buffer": glow_buf, "offset": 0, "size": w4 * h4 * 4}},
                    {"binding": 4, "resource": {
                        "buffer": lins2, "offset": 0, "size": w4 * h4 * 16}},
                ],
                engine.dispatch_grid(w4, h4),
            )
            lin_s = np.frombuffer(
                engine.read_bytes(dev, lins2, w4 * h4 * 16), dtype=np.float32
            ).reshape(h4, w4, 4)[..., :3].copy()
        else:
            lin_s = np.frombuffer(
                engine.read_bytes(dev, lins_buf, w4 * h4 * 16), dtype=np.float32
            ).reshape(h4, w4, 4)[..., :3].copy()
        m_s = fe.skin_mask_small(lin_s, p, exp_scale)
        mask_buf = engine.storage_f32(dev, np.ascontiguousarray(m_s, dtype=np.float32))
        hold.append(mask_buf)

    # ---- LUT 纹理：胶片（蒙版 0/1）+ L2 后调 ----
    grid_a = fe.film_lut_grid(p, exp_scale, 0.0)
    key_a = "film:" + repr((fe._lut_key(p, exp_scale), 0.0))
    tex_a = dev.lut_texture(key_a, np.transpose(grid_a, (2, 1, 0, 3)))
    if mask_buf is not None:
        grid_b = fe.film_lut_grid(p, exp_scale, 1.0)
        key_b = "film:" + repr((fe._lut_key(p, exp_scale), 1.0))
        tex_b = dev.lut_texture(key_b, np.transpose(grid_b, (2, 1, 0, 3)))
    else:
        tex_b = tex_a

    use_grade = bool(grade) and gs > 1e-3
    if use_grade:
        grid_g = fe.grade_lut_grid(grade, preset, gs)
        tex_g = dev.lut_texture(f"grade:{grade}:{gs:.4f}",
                                np.transpose(grid_g, (2, 1, 0, 3)))
    else:
        tex_g = tex_a

    # ---- 配方颗粒：半分辨率场（CPU 同款 RNG，保证与 CPU 同 seed 同噪声）----
    grain_amt = float(p["grain"])
    gh = gw = 1
    if grain_amt > 1e-4:
        gh, gw = max(1, h // 2), max(1, w // 2)
        grain_buf = engine.storage_f32(dev, _grain_field(seed, gh, gw))
        hold.append(grain_buf)
    else:
        grain_amt = 0.0

    # ---- 黑白场还原 256 表 / L2 颗粒 / 暗角 ----
    anchor_on = bool(anchor > 0.0)
    if anchor_on:
        bw = lutcube._bw_table(anchor).astype(np.uint32)
        bw_buf = engine.storage_u32(dev, bw)
        hold.append(bw_buf)
    l2_grain = float(np.clip(grain, 0.0, 1.0)) if grain > 0.0 else 0.0
    if vignette <= 0.0:
        vignette = float(recipe.get("vignette", 0.0) or 0.0) * strength
    vig = float(np.clip(vignette, 0.0, 1.0))
    if vig <= 0.0:
        vig = 0.0

    flags = 0
    if mask_buf is not None:
        flags |= 1
    if glow_buf is not None:
        flags |= 2
    if grain_buf is not None:
        flags |= 4
    if use_grade:
        flags |= 8
    if anchor_on:
        flags |= 16
    if l2_grain > 0.0:
        flags |= 32
    if vig > 0.0:
        flags |= 64

    dummy = dev.acquire(1024, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_DST)
    hold.append(dummy)
    engine.write_buffer(dev, dummy, 0, b"\x00" * 1024)
    glow_res = glow_buf if glow_buf is not None else dummy
    glow_size = w4 * h4 * 4 if glow_buf is not None else 1024
    mask_res = mask_buf if mask_buf is not None else dummy
    mask_size = w4 * h4 * 4 if mask_buf is not None else 1024
    grain_res = grain_buf if grain_buf is not None else dummy
    grain_size = gh * gw * 4 if grain_buf is not None else 1024
    bw_res = bw_buf if bw_buf is not None else dummy
    bw_size = 1024

    pipe = dev.pipeline("film_apply", shaders.WGSL_FILM_APPLY)
    tx = (float(tint[0]), float(tint[1]), float(tint[2])) if tint is not None else (1.0, 1.0, 1.0)
    uni_a = _uniform(
        dev,
        struct.pack(
            "<4I4f4f4f4I4I",
            w, h, fe._FILM_LUT_N, flags,
            strength, grain_amt, vig, l2_grain,
            wb_r, wb_g, wb_b, 0.0,
            tx[0], tx[1], tx[2], 0.0,
            w4, h4, gw, gh,
            seed & 0xFFFFFFFF, 0, 0, 0,
        ),
    )
    hold.append(uni_a)
    engine.run_pass(
        dev, pipe,
        [
            {"binding": 0, "resource": {"buffer": uni_a}},
            {"binding": 1, "resource": {"buffer": src_buf, "offset": 0, "size": nbytes}},
            {"binding": 2, "resource": {"buffer": dst_buf, "offset": 0, "size": nbytes}},
            {"binding": 3, "resource": tex_a["view"]},
            {"binding": 4, "resource": dev.sampler()},
            {"binding": 5, "resource": tex_b["view"]},
            {"binding": 6, "resource": tex_g["view"]},
            {"binding": 7, "resource": {"buffer": dec, "offset": 0, "size": 1024}},
            {"binding": 8, "resource": {"buffer": glow_res, "offset": 0, "size": glow_size}},
            {"binding": 9, "resource": {"buffer": mask_res, "offset": 0, "size": mask_size}},
            {"binding": 10, "resource": {"buffer": grain_res, "offset": 0, "size": grain_size}},
            {"binding": 11, "resource": {"buffer": bw_res, "offset": 0, "size": bw_size}},
        ],
        engine.dispatch_grid(w, h),
    )


def _run(dev, rgb, recipe, stats, *, look, strength, anchor, grain, vignette,
         grade, preset, gs, seed, halation):
    wgpu = dev.wgpu
    h, w = rgb.shape[:2]
    nbytes = h * w * 4
    hold: list = []
    try:
        src_buf = engine.upload(dev, engine.pack_rgba(rgb))
        hold.append(src_buf)
        dst_buf = dev.acquire(nbytes, wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC)
        hold.append(dst_buf)
        render_film_buf(
            dev, src_buf, h, w, recipe, stats, dst_buf, hold,
            look=look, strength=strength, anchor=anchor, grain=grain,
            vignette=vignette, grade=grade, preset=preset, gs=gs, seed=seed,
            halation=halation,
        )
        raw = engine.read_bytes(dev, dst_buf, nbytes)
    finally:
        for b in hold:
            dev.release(b)
    return engine.unpack_rgb(raw, h, w)


def _uniform(dev, payload: bytes):
    return engine.upload(
        dev, payload,
        dev.wgpu.BufferUsage.UNIFORM | dev.wgpu.BufferUsage.COPY_DST,
    )
