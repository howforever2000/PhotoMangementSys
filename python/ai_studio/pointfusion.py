"""连续纯点算子融合（B1）。

## 为什么需要
`pipeline.execute_plan` 里每个算子都是「PIL.Image → uint8 数组 → float 处理 →
uint8 → PIL.Image」的往返。当相邻若干步都是**纯点运算**（`auto_grade` /
`local_vibrance`，即输出像素只取决于同位置输入颜色）时，每一遍都多一次全图
uint8↔float 往返；而 `auto_grade` 还会各自把 33³ LUT 稠密化到 97³（约 0.87s/张，
逐图内容不同无法跨图缓存）。把连续点算子合成**一张 33³ LUT** 再 `apply_cube` 一次，
即可省掉中间的量化往返与「每个额外点算子的稠密表重建 + gather」。

## 为什么可以精确合成
`auto_grade.eval_colors` 与 `autograde._chroma_lch` 都只依赖单个输入颜色（无空间
运算），所以它们的复合仍是一个「颜色→颜色」映射，可预先在 33³ 网格上算一遍 ——
在网格顶点上是精确的，只引入与既有 LUT 同量级的插值/量化误差。

## 边界（为什么只融合这两个算子）
`local_clarity` / `local_film` / 磨皮 / 形变都是邻域或模型算子，不能并进点运算表。
`auto_grade` 也必须落在串首：它的统计取自**输入图**，若前面有别的作用，统计口径就变了。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List

import numpy as np
from PIL import Image

from . import autograde, lutcube

# 纯点算子集合：只有这两个是真正的逐色映射（见模块头「边界」）。
POINT_OPS = frozenset({"auto_grade", "local_vibrance"})

# 复合表的网格边长，与 `autograde.build_lut` 的默认一致。
_LUT_SIZE = 33


def _params(step: Dict[str, Any]) -> Dict[str, Any]:
    return step.get("params") or {}


def _vib_pair(step: Dict[str, Any]) -> tuple[float, float]:
    """取 local_vibrance 的 (saturation, vibrance)，与 `op_local_vibrance` 同口径。"""
    p = _params(step)
    return float(p.get("saturation", 0.0) or 0.0), float(p.get("vibrance", 0.0) or 0.0)


def _has_work(run: List[Dict[str, Any]]) -> bool:
    """串里至少有一个**真正起作用**的 local_vibrance（参数非零）。

    全零的 local_vibrance 本来就是 no-op（原样返回图像），若把它拉进融合只是改变
    执行路径而没有任何收益 —— 因此不融合，让默认配方（vibrance=0）走原路径，行为不变。
    """
    for s in run:
        if s.get("op") != "local_vibrance":
            continue
        sat, vib = _vib_pair(s)
        if abs(sat) > 1e-6 or abs(vib) > 1e-6:
            return True
    return False


def _auto_grade_clarity(step: Dict[str, Any]) -> float:
    """`auto_grade` 的「光晕」（clarity）强度：>0 时它不是点运算（邻域），不可融合。

    缺省值取自 op_catalog（避免与清单漂移），读不到时当 0。
    """
    p = _params(step)
    raw = p.get("clarity", None)
    if raw is None:
        from . import catalog

        sch = ((catalog.op_spec("auto_grade") or {}).get("params") or {}).get("clarity") or {}
        raw = sch.get("default", 0.0)
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.0


def can_fuse(run: List[Dict[str, Any]]) -> bool:
    """一串**连续**步骤能否合成一次查表。

    条件：至少两步、全部是纯点算子、`auto_grade` 至多一次且在最前、且存在一个非零的
    local_vibrance（否则融合无收益，没必要改变执行路径）。

    2026-12-15：`auto_grade` 默认带「光晕」（clarity，邻域运算）后，只要它开着
    光晕就不能融合进 LUT（否则融合路径会静默丢掉光晕）。
    """
    if len(run) < 2:
        return False
    if any(s.get("op") not in POINT_OPS for s in run):
        return False
    ag_pos = [i for i, s in enumerate(run) if s.get("op") == "auto_grade"]
    if len(ag_pos) > 1:
        return False
    if ag_pos and ag_pos[0] != 0:
        return False
    if any(_auto_grade_clarity(s) > 1e-6 for s in run if s.get("op") == "auto_grade"):
        return False
    return _has_work(run)


def fuse(img: Image.Image, run: List[Dict[str, Any]]) -> Image.Image:
    """把一串连续纯点算子合成一次 `apply_cube`，返回新图（不修改入参）。

    调用方须先用 `can_fuse(run)` 保证 `run` 合法。
    """
    arr = np.asarray(img.convert("RGB"), dtype=np.uint8)

    if run[0].get("op") == "auto_grade":
        p = _params(run[0])
        # 调用方已经用 can_fuse 保证光晕=0（否则不是点运算，不能烘进 LUT）
        strength = float(p.get("strength", 1.0))
        stats = autograde.analyze(
            arr,
            style=str(p.get("style", autograde.DEFAULT_STYLE)),
            strength=strength,
        )
        lut, n = autograde.build_lut(stats, size=_LUT_SIZE)
        out = lutcube.apply_cube(arr, (lut, n), strength=1.0)
        # 人像肤色保护（protect_portrait）是 LUT 之后的空间步骤，顺序必须在调色之后、
        # 后续 local_vibrance 之前（与逐步执行同序），所以有调色时改为两段查表：
        # 调色 LUT → 人像保护 → vibrance 复合表。
        if strength > 1e-6:
            out = autograde.protect_portrait(arr, out, strength)
        vib_lut, vn = autograde.build_vibrance_lut(0.0, size=_LUT_SIZE)
        has_vib = False
        for step in run[1:]:
            if step.get("op") != "local_vibrance":
                continue
            sat, vib = _vib_pair(step)
            if abs(sat) < 1e-6 and abs(vib) < 1e-6:
                continue
            vib_lut = autograde._chroma_lch(vib_lut, sat, vib).astype(np.float32)
            has_vib = True
        if has_vib:
            out = lutcube.apply_cube(out, (vib_lut, vn), strength=1.0)
        return Image.fromarray(out)

    # 纯 local_vibrance 串：以恒等网格为复合起点（amount=0、saturation=0 即恒等）。
    lut, n = autograde.build_vibrance_lut(0.0, size=_LUT_SIZE)
    for step in run:
        if step.get("op") != "local_vibrance":
            continue
        sat, vib = _vib_pair(step)
        if abs(sat) < 1e-6 and abs(vib) < 1e-6:
            continue
        lut = autograde._chroma_lch(lut, sat, vib).astype(np.float32)

    out = lutcube.apply_cube(arr, (lut, n), strength=1.0)
    return Image.fromarray(out)


__all__ = ["POINT_OPS", "can_fuse", "fuse"]
