"""自适应调色工作流：每张图先由统计推出调色参数，固化成 LUT 后查表输出。

纯本机、零网络、零付费、零模型下载。算法在 `autograde.py`，查表在 `lutcube.py`，
本文件只负责编排（读图 / 逐张处理 / 进度 / 落盘 / 可选导出 .cube）。

可选的「光晕」（`options.clarity`，0~1，**缺省 0.10 = 10%**，0 = 不启用）：先对原图
做一次频域光影增强（`clarity.apply_clarity`，强度按本图统计自适应，见
`clarity.auto_strength`），再做自适应调色。顺序固定为**先光晕、后调色**：调色的
统计（黑白场 / 中间调 / S 曲线不动点）取自已经提过光晕的图，不会与局部对比叠成
「双重对比」。局部层次（光晕）是邻域运算、写不进 .cube，所以导出时只含调色部分（见 warning）。

并行：照片级（纯 CPU，统计 + 查表都会释放 GIL）。.cube 导出仍只按**最后一张
成功处理的图**，与旧串行版语义一致 —— 所以导出放在并行收尾之后、用保序结果的
末项，而不是在某个工作线程里顺手写。
"""
from __future__ import annotations

import math
import os

import numpy as np
from PIL import Image

from .. import autograde, clarity, colortransfer
from .base import filter_inputs, read_image, save_image, stem_of
from .batch import Outcome, run_batch

_ONNX_HEAVY = False


_DEFAULT_CLARITY = 0.10  # 界面滑杆「光晕」缺省 10%（0 = 不启用）


def _clarity_base(opts: dict, warnings: list[str]) -> float:
    """解析 `clarity`（滑杆「光晕」）：0~1 的基准强度，缺省 0.10（10%），0 = 不启用。

    非法值只降级、不让整批作业失败 —— 与「单张失败不拖垮整批」同一纪律。
    """
    raw = opts.get("clarity", _DEFAULT_CLARITY)
    if raw is None or raw is False:
        return _DEFAULT_CLARITY
    try:
        v = float(raw)
    except (TypeError, ValueError):
        warnings.append(f"光晕强度 {raw!r} 不是数字，已按关闭处理")
        return 0.0
    if not math.isfinite(v):
        warnings.append("光晕强度不是有限数值，已按关闭处理")
        return 0.0
    if v < 0.0 or v > 1.0:
        warnings.append(f"光晕强度 {v:g} 超出 0~1，已按边界处理")
        v = min(1.0, max(0.0, v))
    return v


def run(req, progress, cancel) -> dict:
    out_dir = (req.outputDir or "").strip()
    if not out_dir:
        raise ValueError("未指定输出目录")
    if not req.paths:
        raise ValueError("没有可处理的照片")

    opts = req.options or {}
    style = str(opts.get("style", autograde.DEFAULT_STYLE) or autograde.DEFAULT_STYLE)
    if style not in autograde.STYLES:
        style = autograde.DEFAULT_STYLE
    strength = float(opts.get("strength", 1.0) or 1.0)
    # 自然饱和度微调已拆为独立的 local_vibrance 算子（FEAT-206），
    # 调色工作流不再接收 vibrance 选项。
    export_cube = bool(opts.get("exportCube", False))

    warnings: list[str] = []
    clarity_base = _clarity_base(opts, warnings)
    req.paths = filter_inputs(list(req.paths), warnings)

    def process(index: int, p: str) -> Outcome:
        img = read_image(p)
        arr = np.asarray(img, dtype=np.uint8)
        meta: dict = {}
        if clarity_base > 0:
            # 先光晕、后调色（见模块头）：调色的统计取自提过光晕的图。
            # 强度先取整到 4 位小数再使用，meta 里记的就是实际生效的那个值。
            # 滑杆→强度带感知增益（clarity.slider_strength）；同一个 final 传给调色的
            # `glow` → 高光侧额外点亮（「光晕」的高光分量，逐色运算可烘进 LUT）。
            final, ratio = clarity.auto_strength(arr, clarity.slider_strength(clarity_base))
            final = round(final, 4)
            arr = clarity.apply_clarity(arr, final)
            meta["clarity"] = {"ratio": round(ratio, 5), "final": final}
            graded, stats, lut = autograde.grade(
                arr, style=style, strength=strength, glow=final
            )
        else:
            final = 0.0
            graded, stats, lut = autograde.grade(arr, style=style, strength=strength)
        out = save_image(
            Image.fromarray(graded), out_dir, f"{stem_of(p)}_自适应调色", ".jpg", 95
        )
        meta.update({"lut": lut, "stats": stats})
        return Outcome(outputs=[out], meta=meta)

    # 「最后一张」按**照片下标**取（不是最后完成的那张）：并行完成顺序是乱序的，
    # 只有收尾回调给的 index 才与 paths 对齐。
    last: dict = {}
    clarity_log: dict[int, dict] = {}

    def keep_last(index: int, outcome: Outcome) -> None:
        last["entry"] = outcome.meta
        c = outcome.meta.get("clarity")
        if c is not None:
            clarity_log[index] = {"name": stem_of(req.paths[index]), **c}

    res = run_batch(
        req.paths,
        process,
        progress,
        cancel,
        stage="自适应调色中",
        onnx_heavy=_ONNX_HEAVY,
        initial_warnings=warnings,
        on_result=keep_last,
    )

    outputs = list(res.outputs)
    entry = last.get("entry") or {}
    last_lut, last_stats = entry.get("lut"), entry.get("stats")

    # 导出 .cube：用**最后一张**图的参数（同一风格下，逐图参数才是「自适应」的本意，
    # 所以明确按「这张图」导出，而不是假装有一个全局预设）。
    if export_cube and last_lut is not None and last_stats is not None:
        if clarity_base > 0:
            res.warnings.append(
                "光晕（局部层次）是邻域运算、写不进 .cube：导出的 .cube 只含调色与高光点亮（不含局部层次）"
            )
        if strength > 1e-6:
            res.warnings.append(
                "人像/肤色保护是空间蒙版、写不进 .cube：导出的 .cube 只含逐色调色（不含肤色保护）"
            )
        try:
            cube_path = os.path.join(out_dir, "自适应调色_autograde.cube")
            with open(cube_path, "w", encoding="utf-8") as fh:
                fh.write(colortransfer.cube_text_from_lut(last_lut[0], last_lut[1]))
            outputs.append(cube_path)
        except Exception as e:  # noqa: BLE001 —— 导出失败不应让整批作业失败
            res.warnings.append(f"导出 .cube 失败: {e}")

    clarity_meta = None
    if clarity_base > 0:
        clarity_meta = {
            "base": round(clarity_base, 4),
            "perImage": [clarity_log[i] for i in sorted(clarity_log)],
        }

    progress(100, "完成", f"{len(res.outputs)} 张")
    return {
        "outputs": outputs,
        "warnings": res.warnings,
        "meta": {
            "style": style,
            "strength": round(strength, 4),
            "stats": last_stats.as_meta() if last_stats else None,
            "clarity": clarity_meta,
        },
    }
