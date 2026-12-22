"""GPU 3D-LUT 导出（点运算链 → 一张 N³ LUT，供前端 WebGL2 三线性查表施加）。

为什么能这么做（与直接跑算子的等价性）
------------------------------------------------
- `autograde.grade()` = `analyze(源统计)` → `build_lut(33)` → `apply_cube`：统计依赖**源图**，
  但真正作用到每个像素的是**一张逐像素 3D LUT**。统计与分辨率无关（`analyze` 固定抽样
  40 万像素），所以可以在后端算一次 33³ LUT，把「查表」这一步交给 GPU —— CPU 的三线性
  查表与 GPU 的纹理三线性采样是同一套数学。
- `local_vibrance` = `autograde.chroma_adjust`：LCh 里缩放彩度，同样是**逐像素点函数**。
- 点函数串联仍是点函数，可合成一张 LUT：在恒等网格上按计划顺序求值。

不能进 LUT 的情形（`lut_eligible` 判否，调用方回退普通渲染）
----------------------------------------------------------
- 邻域算子：`local_clarity`（多尺度模糊，像素之间互相影响）；
- 模型算子：`face_reshape` / `skin_smooth` / `face_relight` / 超分；
- 依赖掩码的算子：`skin_tone`（要人脸掩码）；
- 随机颗粒：film 路径的 grain 是逐帧噪声，**不是**点函数，LUT 无法编码。

所以本模块只对 `POINT_OPS = {auto_grade, local_vibrance}` 的纯链负责；夹带其它算子时
`lut_eligible=False`，`preview.render(want_lut=True)` 会退回正常渲染，语义不受影响。
"""
from __future__ import annotations

import base64
from typing import Any, Dict, Tuple

import numpy as np
from PIL import Image

from . import autograde, lutcube

# 可精确表示为逐像素 3D LUT 的算子白名单（见模块头「不能进 LUT 的情形」）。
POINT_OPS = frozenset({"auto_grade", "local_vibrance"})

# LUT 边长：33³=35937 个节点，与 autograde 默认 `build_lut(size=33)` 对齐，误差最小。
DEFAULT_LUT_SIZE = 33
_MIN_SIZE = 9
_MAX_SIZE = 65


def lut_eligible(plan: Dict[str, Any]) -> bool:
    """该计划是否可被一张 3D LUT 精确表达（全部步骤都是点运算白名单内的算子）。"""
    steps = plan.get("steps") or []
    if not steps:
        return False
    for st in steps:
        op = str(st.get("op") or "")
        if op not in POINT_OPS:
            return False
        if op == "auto_grade":
            # 2026-12-21：自动调色在 LUT 之后还有一步人像肤色保护（空间蒙版），
            # 点函数无法表达成片 → strength>0 时判否，调用方回退正常渲染（预览与
            # 出片口径一致）。strength=0 仍可精确进 LUT（此时恒等）。
            try:
                if float((st.get("params") or {}).get("strength", 1.0)) > 1e-6:
                    return False
            except (TypeError, ValueError):
                return False
    return True


def _identity_grid(n: int) -> np.ndarray:
    """恒等 3D 网格，uint8，形状 [n,n,n,3]，轴序 [b,g,r]（与 `autograde.build_lut` 一致）。

    C 序展平后 r 变化最快、其次 g、再次 b —— 正好是 WebGL `texImage3D` 期望的
    「x(宽) 最快」布局，前端可直接上传，无需转置。
    """
    line = np.linspace(0.0, 1.0, n, dtype=np.float32)
    b, g, r = np.meshgrid(line, line, line, indexing="ij")
    grid = np.stack([r, g, b], axis=-1)          # 每格 (r,g,b)
    return np.rint(grid * 255.0).astype(np.uint8)


def build_point_lut(
    plan: Dict[str, Any], src_img: Image.Image, size: int = DEFAULT_LUT_SIZE
) -> Tuple[bytes, int, Dict[str, Any]]:
    """把点运算链烘焙成一张 LUT，返回 `(flat_u8_bytes, n, meta)`。

    - `flat_u8_bytes`：`n³×3` 字节，C 序（r 最快），可直接 `texImage3D(RGB8, n,n,n)`。
    - 求值方式：恒等网格按计划顺序依次过每个算子（用后端同一套数学），所以结果与
      `pipeline.execute_plan` 在同一像素上的差异只剩 u8 量化，PSNR 很高（见 bench 验证）。
    """
    n = int(max(_MIN_SIZE, min(_MAX_SIZE, size)))
    src_u8 = np.asarray(src_img.convert("RGB"), dtype=np.uint8)

    cur = _identity_grid(n)                       # [n,n,n,3] uint8
    for st in plan.get("steps") or []:
        op = str(st.get("op") or "")
        params = st.get("params") or {}
        if op == "auto_grade":
            style = str(params.get("style", "natural") or "natural")
            strength = float(params.get("strength", 1.0) or 1.0)
            # 统计取自**源图**（不是网格），再把 grade 的 33³ LUT 作用到网格上。
            stats = autograde.analyze(src_u8, style=style, strength=strength)
            gl, gn = autograde.build_lut(stats, size=n)
            cur = lutcube._apply_trilinear(cur.reshape(n * n, n, 3), gl, gn, 1.0)
            cur = cur.reshape(n, n, n, 3)
        elif op == "local_vibrance":
            sat = float(params.get("saturation", 0.0) or 0.0)
            vib = float(params.get("vibrance", 0.0) or 0.0)
            if abs(sat) < 1e-3 and abs(vib) < 1e-3:
                continue  # 0 = 原样通过（与 ops_local.op_local_vibrance 口径一致）
            flat = cur.reshape(-1, 3)
            cur = autograde.chroma_adjust(flat, sat, vib).reshape(n, n, n, 3)
        else:  # lut_eligible 已保证不会到这里；防御性抛错而非静默产出错图
            raise ValueError(f"算子「{op}」不是点运算，不能烘焙进 LUT")
    meta = {
        "lutSize": n,
        "ops": [str(st.get("op") or "") for st in (plan.get("steps") or [])],
    }
    # axis=[b,g,r]，C 序展平后 r 最快 → 前端 x=r, y=g, z=b
    return cur.tobytes(), n, meta


def encode_lut(b64: bool, flat: bytes) -> str:
    """把 LUT 字节编码成 base64（走 JSON 过桥）。"""
    return base64.b64encode(flat).decode("ascii")


__all__ = ["POINT_OPS", "DEFAULT_LUT_SIZE", "lut_eligible", "build_point_lut", "encode_lut"]
