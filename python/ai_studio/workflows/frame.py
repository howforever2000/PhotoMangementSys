"""加边框 / 自由排版工作流（FEAT-256）

只有三步，全部本机、零模型：
  1) 读布局（`options.layout`，与前端 `FrameDoc` 同构）
  2) 决定出几张：布局里只引用一张照片 → **逐张出片**（批量加边框）；
     引用多张 → **拼成一张**（双图拼贴这类版式）
  3) Pillow 按布局确定性绘制并落盘

为什么判定放在这里而不是前端：同一份布局可能被外部调用（CLI / 批处理）触发，
判定必须只有一处真相。前端 `frameJobPlan()` 用同一规则**只做提示**，
真正的循环在这里。
"""
from __future__ import annotations

import json

from .. import frame_render
from .base import check_cancel, save_image, stem_of


def _as_doc(raw) -> dict:
    """布局可能是 dict（Tauri 直接透传）或 JSON 字符串（手写/调试）"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            v = json.loads(raw)
            return v if isinstance(v, dict) else {}
        except Exception:
            return {}
    return {}


def _photo_indices(doc: dict) -> list[int]:
    out: list[int] = []
    for el in doc.get("elements") or []:
        if isinstance(el, dict) and el.get("type") == "photo":
            idx = int(el.get("srcIndex") or 0)
            if idx not in out:
                out.append(idx)
    return out


def run(req, progress, cancel) -> dict:
    out_dir = (req.outputDir or "").strip()
    if not out_dir:
        raise ValueError("未指定输出目录")
    if not req.paths:
        raise ValueError("没有可处理的照片")

    doc = _as_doc((req.options or {}).get("layout"))
    if not doc.get("elements"):
        raise ValueError("布局为空：先在画布上添加照片或文字")

    # 库里的地点（反编码地名）前端能拿到、EXIF 里没有，按路径透传进占位符
    extra_tokens = (req.options or {}).get("tokens") or {}
    if not isinstance(extra_tokens, dict):
        extra_tokens = {}

    used = _photo_indices(doc) or [0]
    warnings: list[str] = []
    outputs: list[str] = []

    if len(used) <= 1:
        # 批量：托盘里每张照片各出一张成品（最常用：给一批图统加边框）
        idx = used[0]
        n = len(req.paths)
        for i, path in enumerate(req.paths):
            check_cancel(cancel)
            progress(int(i / n * 96), "渲染边框", f"{i + 1}/{n}")
            img = frame_render.render(doc, [(idx, path)], extra_tokens)
            outputs.append(save_image(img, out_dir, f"{stem_of(path)}_边框", ".jpg", quality=94))
        mode = "batch"
    else:
        # 拼贴：一张成品里放多张照片，按 srcIndex 取托盘里的第 N 张
        pairs = [(idx, req.paths[idx]) for idx in used if idx < len(req.paths)]
        missing = [idx for idx in used if idx >= len(req.paths)]
        if missing:
            warnings.append(
                f"版式引用了第 {', '.join(str(i + 1) for i in missing)} 张照片，"
                f"但素材只有 {len(req.paths)} 张：这些位置会空着"
            )
        progress(20, "渲染拼贴", f"{len(pairs)} 张")
        img = frame_render.render(doc, pairs, extra_tokens)
        stem = stem_of(req.paths[0]) if len(req.paths) == 1 else "拼贴"
        outputs.append(save_image(img, out_dir, f"{stem}_边框", ".jpg", quality=94))
        mode = "collage"

    progress(100, "完成", f"{len(outputs)} 张")
    return {
        "outputs": outputs,
        "warnings": warnings,
        "meta": {
            "mode": mode,
            "count": len(outputs),
            "ratio": doc.get("ratio") or "photo",
            "elements": len(doc.get("elements") or []),
        },
    }
