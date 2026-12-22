"""WGSL(GPU) 滤镜加速包。

分工：
  device.py      设备探测 / 单例 / 串行锁 / 失败降级 / buffer 池 / 参数开关
  engine.py      像素打包、上传、dispatch、读回等胶水
  shaders.py     WGSL 源码（内联常量）
  lut_apply.py   通用 3D LUT 查表（替代 lutcube 的 97³ 稠密表查表）
  film_apply.py  胶片整链（prep → 光晕/蒙版/颗粒 → 主链一趟）
  clarity_apply.py 局部层次（下采样 → 小图细节带 → 全分辨率合成）
  portrait_apply.py 人像肤色保护（YCbCr 蒙版 + 羽化 + 肤色回拉/自然偏白）

设计红线：
  - 任何模块的公开入口在不可用/失败时返回 None（调用方走原 CPU 路径），绝不抛错；
  - CPU numpy 实现保持为参考实现与 fallback，不被替换或删改；
  - 只有「值得上 GPU」的尺寸才走 GPU（小于 MIN_PIXELS 时 CPU 更便宜）。
"""
from __future__ import annotations

from . import device  # noqa: F401
from .device import (  # noqa: F401
    COMPUTE_LOCK,
    GpuUnavailable,
    available,
    compute_guard,
    filters_enabled,
    get_device,
    mode,
    note_failure,
    reset_state,
    status,
)

# 低于这个像素数不走 GPU：kernel 启动 + 上传/读回的固定成本（~5ms 量级）不划算。
MIN_PIXELS = 160_000

__all__ = [
    "COMPUTE_LOCK",
    "GpuUnavailable",
    "MIN_PIXELS",
    "available",
    "compute_guard",
    "device",
    "filters_enabled",
    "get_device",
    "mode",
    "note_failure",
    "reset_state",
    "status",
]
