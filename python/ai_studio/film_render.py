"""胶片模拟的统一执行层（供工作流与本地算子共用）。

为什么要一个中间层：
  同一条风格在 `workflows/film_sim.py`（批量、并行）和 `ops.py`（预览 / 计划执行）
  里会被调用两次。两处各写一份分支，迟早出现「预览一个样、出片另一个样」；
  这里把「id → 像素」收成一处，上层只负责 IO 与进度。

  2026-12-13 老 7 套 .cube 风格下线后，这里只剩参数化路径（engine=lut 分支已删）。
  `lutcube` 模块本身保留 —— 自动调色 / 参考调色 / 点融合还在用它做 3D LUT 查表。
"""
from __future__ import annotations

from typing import Any, Tuple

import numpy as np

from . import film_engine, film_styles, lutcube


def film_array(rgb: np.ndarray, recipe: dict, stats: dict, look: float = 1.0,
               strength: float = 1.0, anchor: float = 0.0, grain: float = 0.0,
               vignette: float = 0.0, grade: str = "", grade_strength: float = 0.0,
               seed: int = 0, exact: bool = False, halation: float = 1.0) -> np.ndarray:
    """参数化路径：L1 风格渲染 → L2 后调 → 强度混合 → 附加颗粒/暗角。

    默认走 `film_engine.render_lut`（逐像素链烘成 3D LUT，8MP 实测 2.0x）。
    `exact=True` 走 `film_engine.render`：逐阶段直算，是 LUT 路径的对照基准，
    两者在真实照片上均值误差 <0.8 级、观感无差别（见 lab/adaptive_film/lut_ab）。
    """
    render = film_engine.render if exact else film_engine.render_lut

    # GPU 通路：整链（解码 → 白平衡 → 光晕 → 胶片 LUT → 颗粒 → L2 后调 → 强度混合
    # → 黑白场 → L2 颗粒 → 暗角）一趟算完；不可用/太小/失败时返回 None → 走原 CPU。
    # `exact=True` 是对照基准，不走 GPU。
    if not exact:
        from .gpu import film_apply

        gpu_out = film_apply.render_film_array(
            rgb, recipe, stats, look=look, strength=strength, anchor=anchor,
            grain=grain, vignette=vignette, grade=grade,
            grade_strength=grade_strength, seed=seed, halation=halation,
        )
        if gpu_out is not None:
            return gpu_out

    out, _ = render(rgb, recipe, stats, seed=seed, look=look, halation=halation)

    if grade:
        preset = film_styles.GRADES.get(grade)
        if preset is None:
            raise ValueError(f"未知的后调: {grade}")
        out = film_engine.apply_grade(out, preset, grade_strength)

    s = float(np.clip(strength, 0.0, 1.0))
    if s < 0.999:
        mixed = rgb.astype(np.float32) * (1.0 - s) + out.astype(np.float32) * s
        out = np.clip(mixed + 0.5, 0, 255).astype(np.uint8)

    # 风格自带暗角（recipe["vignette"]）：显式 opts 未给时回退到配方值，并随总强度缩放，
    # 这样 strength=0 时不留暗角（老配方无此键 → 0，行为逐位不变）。
    if vignette <= 0.0:
        vignette = float(recipe.get("vignette", 0.0) or 0.0) * s

    if anchor > 0:
        out = lutcube.restore_black_white(out, anchor)
    if grain > 0:
        out = lutcube.apply_grain(out, grain, seed=seed)
    if vignette > 0:
        out = lutcube.apply_vignette(out, vignette)
    return out


def resolve_params(opts: dict) -> dict:
    """把 opts 字典解析成 `film_array` 的实参（不碰像素）。

    `apply` 与 GPU 驻留会话（gpu/session.py）共用，避免两处各自解析参数而漂移。
    """
    style_id = str(opts.get("style") or opts.get("lut") or "provia_base")
    _, recipe = film_styles.resolve(style_id, str(opts.get("engine") or "auto"))
    look = float(opts.get("look", 1.0) or 1.0)
    strength = float(opts.get("strength", 1.0) if opts.get("strength") is not None else 1.0)
    anchor = float(opts.get("anchor", 0.0) or 0.0)
    grain = float(opts.get("grain", 0.0) or 0.0)
    vignette = float(opts.get("vignette", 0.0) or 0.0)
    grade = str(opts.get("grade") or "")
    grade_strength = float(opts.get("grade_strength", 1.0) or 1.0)
    # 光晕倍数：1.0 = 配方原值。不能用 `or 1.0` 兑底 —— 用户把滑杆拉到 0 是合法意图
    # （「不要光晕」），`or` 会把 0 当成空值拉回 1.0。
    hv = opts.get("halation", 1.0)
    halation = 1.0 if hv is None or hv == "" else float(hv)
    return {
        "style": style_id, "recipe": recipe, "look": look, "strength": strength,
        "anchor": anchor, "grain": grain, "vignette": vignette,
        "grade": grade, "grade_strength": grade_strength, "halation": halation,
    }


def apply(rgb: np.ndarray, opts: dict, seed: int = 0,
          stats: dict | None = None) -> Tuple[np.ndarray, dict]:
    """按 opts 执行一次胶片模拟，返回 (RGB, meta)。

    opts 字段：
      lut / style   风格 id（两者同义，`style` 优先）
      strength      总强度 0~1（与原始图混合，0 = 原图）
      look          风格强度（轻 0.6 / 标准 1.0 / 浓 1.4）
      grade         后调预设 id（空 = 不叠后调）
      grade_strength 后调强度 0~1.4
      anchor / grain / vignette   与老参数同义

    注：`engine` 仍从 opts 里读，只是为了不把老计划（写着 engine=lut）当非法输入；
    实际只有参数化引擎，resolve() 会忽略这个值。
    """
    rp = resolve_params(opts)
    style_id = rp["style"]
    recipe = rp["recipe"]
    look = rp["look"]
    strength = rp["strength"]
    anchor = rp["anchor"]
    grain = rp["grain"]
    vignette = rp["vignette"]
    grade = rp["grade"]
    grade_strength = rp["grade_strength"]
    halation = rp["halation"]

    if stats is None:
        stats = film_engine.analyze(rgb)
    out = film_array(rgb, recipe, stats, look=look, strength=strength, anchor=anchor,
                     grain=grain, vignette=vignette, grade=grade,
                     grade_strength=grade_strength, seed=seed, halation=halation)
    meta = {
        "style": style_id,
        "engine": "film",
        "look": look,
        "grade": grade if grade else "",
        "halation": round(halation, 3),
        "exposureStops": round(float(stats["features"]["contrast_stops"]), 2),
    }
    return out, meta
