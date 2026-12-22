"""计划级 GPU 驻留会话：连续 GPU 算子共用一份驻留像素缓冲，整串只上传/读回一次。

## 为什么
导出计划（自适应调色 → 胶片模拟 → 局部层次 → 自然饱和度 → 加边框）里前 4 步都
能在 GPU 上跑。旧实现每步各自「打包 96MB → 上传 → 算 → 读回 96MB → 解包」，
24MP 一张图来回 ~770MB，搬运与解包占了大头。本模块把连续 2 步以上的 GPU 算子
在一个 `compute_guard`（显存闸）里接起来：

    上传原图一次 → 各步依次在驻留缓冲 A/B 间 ping-pong → 读回最终结果一次

CPU 侧只允许碰**小样**：每个算子需要统计时，用 `WGSL_EXTRACT_SAMPLE` 从驻留缓冲
抽 `[::stride, ::stride]` 小图（与 numpy 切片同像素），再交给现有 CPU 统计函数
（`film_engine.analyze_sample` / `autograde._analyze_small` / `clarity.midband_ratio_buf`），
所以数值口径与单算子路径（CPU 或 GPU 单步）完全一致。

## 边界
  - 只接管 `auto_grade / local_film / local_clarity / local_vibrance` 这四个纯本机
    且已有 GPU kernel 的算子；`frame / collage / 人脸 / 云端` 等仍走原逐条执行。
  - 任何准备/执行失败都返回 `(None, None)` → 调用方回退原逐条路径（CPU 单步），
    不改变「单步失败不拖垮整张」的语义。
  - 显存由 `device.compute_guard` 的槽位信号量（默认 3）限制，一张图只占 2 块
    全图缓冲（24MP 时 ~192MB）。
"""
from __future__ import annotations

import time

import numpy as np

from .. import autograde, clarity, film_engine, film_render, film_styles
from .. import ops as ops_mod
from .. import ops_local
from . import clarity_apply, device, engine, film_apply, lut_apply, portrait_apply, sample

SESSION_OPS = ("auto_grade", "local_film", "local_clarity", "local_vibrance")
_MIN_PIXELS = 160_000


def eligible(img, steps) -> bool:
    """轻量预检：不碰 GPU（除首次探测），不做参数解析。"""
    if len(steps) < 2 or not device.filters_enabled():
        return False
    if any(str(s.get("op")) not in SESSION_OPS for s in steps):
        return False
    w, h = img.size
    if h < 8 or w < 8 or h * w < _MIN_PIXELS:
        return False
    for s in steps:
        if s.get("op") == "local_vibrance":
            p = s.get("params") or {}
            sat = float(p.get("saturation", 0.0) or 0.0)
            vib = float(p.get("vibrance", 0.0) or 0.0)
            # 小图 chroma_adjust 走的是 CPU 直算路径（不烘 LUT），会话不接管
            if (abs(sat) >= 1e-3 or abs(vib) >= 1e-3) and \
                    h * w < autograde._VIBRANCE_LUT_MIN_PIXELS:
                return False
    return device.available()


def run(img, steps, providers=None, context=None):
    """在单个驻留会话里执行 steps；返回 `(out_np_u8, per_step_ms)`，不适用返回 (None, None)。"""
    if len(steps) < 2 or not device.filters_enabled():
        return None, None
    if img.mode != "RGB":
        img = img.convert("RGB")
    arr = np.asarray(img, dtype=np.uint8)
    h, w = arr.shape[:2]
    try:
        prepared = [_prepare_step(st, h, w) for st in steps]
    except Exception:  # noqa: BLE001 —— 参数不合法等 → 回退逐条路径（那里有单步失败语义）
        return None, None
    if any(p is None for p in prepared):
        return None, None
    try:
        with device.compute_guard("session") as dev:
            return _run(dev, arr, prepared)
    except device.GpuUnavailable:
        return None, None
    except Exception as e:  # noqa: BLE001
        device.note_failure(e, "session")
        return None, None


def _prepare_step(step: dict, h: int, w: int):
    op = step.get("op")
    p = step.get("params") or {}
    if op == "auto_grade":
        return ("auto_grade", {
            "style": str(p.get("style", "natural")),
            "strength": float(p.get("strength", 1.0)),
            "base": ops_local._auto_grade_clarity(p),
        })
    if op == "local_film":
        rp = film_render.resolve_params(ops_mod.film_opts(p))
        preset = None
        grade = rp["grade"]
        gs = float(np.clip(rp["grade_strength"], 0.0, 1.4)) if grade else 0.0
        if grade:
            preset = film_styles.GRADES.get(grade)
            if preset is None:
                return None   # 交给逐条路径去报「未知的后调」
        return ("film", {**rp, "preset": preset, "gs": gs, "seed": 0})
    if op == "local_clarity":
        s = float(p.get("clarity", 0.5) or 0.0)
        if s <= 1e-3:
            return ("noop", {})
        return ("clarity", {"strength": float(np.clip(s, 0.0, 1.0))})
    if op == "local_vibrance":
        sat = float(p.get("saturation", 0.0) or 0.0)
        vib = float(p.get("vibrance", 0.0) or 0.0)
        if abs(sat) < 1e-3 and abs(vib) < 1e-3:
            return ("noop", {})
        if h * w < autograde._VIBRANCE_LUT_MIN_PIXELS:
            return None
        return ("vibrance", {"saturation": sat, "vibrance": vib})
    return None


def _run(dev, arr: np.ndarray, prepared: list):
    wgpu = dev.wgpu
    h, w = arr.shape[:2]
    nbytes = h * w * 4
    usage = wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_DST | wgpu.BufferUsage.COPY_SRC
    hold: list = []
    try:
        buf_a = dev.acquire(nbytes, usage)
        buf_b = dev.acquire(nbytes, usage)
        hold.extend([buf_a, buf_b])
        header = engine.pack_rgba(arr)
        engine.write_buffer(dev, buf_a, 0, header)
        del header
        cur, nxt = buf_a, buf_b
        times: list[int] = []

        for kind, d in prepared:
            t0 = time.perf_counter()
            if kind == "auto_grade":
                base = d["base"]
                final = 0.0
                if base > 1e-3:
                    # 与 ops_local.op_auto_grade / workflows/auto_grade.py 同口径：
                    # 滑杆→强度带感知增益 slider_strength，同一个 final 也传给 LUT 的 glow。
                    ratio = clarity_apply.midband_ratio_buf(dev, cur, h, w, hold)
                    final = round(clarity.auto_strength_from_ratio(
                        clarity.slider_strength(base), ratio), 4)
                    if final > 0.0:
                        clarity_apply.apply_clarity_buf(dev, cur, h, w, final, True,
                                                        nxt, hold)
                        cur, nxt = nxt, cur
                stride = autograde.sample_stride(h, w)
                sample_arr = sample.extract_sample_u8(dev, cur, h, w, stride, hold)
                stats = autograde._analyze_small(sample_arr, d["style"], d["strength"],
                                                 glow=final)
                lut, n = autograde.build_lut(stats, size=33)
                lut_apply.apply_lut_buf(dev, cur, h, w, lut, n, 1.0, None, nxt, hold)
                cur, nxt = nxt, cur
                if d["strength"] > 1e-6:
                    # 人像肤色保护是 LUT 之后的空间步骤：直接在驻留缓冲上跑 WGSL
                    # 蒙版 + 羽化 + 回拉（src=post-clarity 源图 nxt，graded=cur），
                    # 整图不读回；无肤色/无操作返回 None → 保持 cur 不变。
                    dst = portrait_apply.apply_portrait_buf(
                        dev, nxt, cur, h, w, d["strength"], hold
                    )
                    if dst is not None:
                        cur = dst
            elif kind == "film":
                sample_arr = sample.extract_sample_u8(dev, cur, h, w, 3, hold)
                stats = film_engine.analyze_sample(sample_arr)
                film_apply.render_film_buf(
                    dev, cur, h, w, d["recipe"], stats, nxt, hold,
                    look=d["look"], strength=d["strength"], anchor=d["anchor"],
                    grain=d["grain"], vignette=d["vignette"], grade=d["grade"],
                    preset=d["preset"], gs=d["gs"], seed=d["seed"],
                    halation=d["halation"],
                )
                cur, nxt = nxt, cur
            elif kind == "clarity":
                clarity_apply.apply_clarity_buf(dev, cur, h, w, d["strength"], True,
                                                nxt, hold)
                cur, nxt = nxt, cur
            elif kind == "vibrance":
                lut, n = autograde._chroma_lut_cached(d["saturation"], d["vibrance"])
                lut_apply.apply_lut_buf(dev, cur, h, w, lut, n, 1.0, None, nxt, hold)
                cur, nxt = nxt, cur
            # kind == "noop"：本步不影响像素，直接记 0ms
            times.append(int((time.perf_counter() - t0) * 1000))

        raw = engine.read_bytes(dev, cur, nbytes)
        out = engine.unpack_rgb(raw, h, w)
        return out, times
    finally:
        for b in hold:
            dev.release(b)
