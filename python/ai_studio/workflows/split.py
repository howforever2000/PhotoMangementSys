"""切图（并入拼图）工作流（FEAT-278）

「切图」不再是独立单步工具，而是**拼图工具内部**的一个模式：拿一张原图，
按拼图的模板格子切开，套用同一套间距/圆角/底色/画幅；出片是 N 张独立 JPG。

为什么复用拼图的版式：
  - 前端 `buildCollageDoc()` 已经把格子铺好（间距/圆角/画幅都由它算），
    这里只要照着同一份版式，把「一张照片铺满画布后的每一块」裁出来；
  - 预览（FrameCanvas 的切片窗口）与出片（本文件）同一套几何，
    不会出现「预览对齐、出片错位」。
"""
from __future__ import annotations

from typing import Any, Dict, List

from PIL import Image, ImageDraw

from .. import frame_render
from .base import check_cancel, read_image, save_image, stem_of


def _rounded(tile: Image.Image, radius: float, bg) -> Image.Image:
    """给一块切片套圆角：圆角外露出底色（与预览的 border-radius + 底色同口径）。"""
    bw, bh = tile.size
    r = int(round(min(bw, bh) * max(0.0, min(0.5, radius))))
    if r <= 0:
        return tile
    shape = Image.new("L", (bw, bh), 0)
    ImageDraw.Draw(shape).rounded_rectangle([0, 0, bw - 1, bh - 1], radius=r, fill=255)
    out = Image.new("RGBA", (bw, bh), bg)
    layer = tile.convert("RGBA")
    layer.putalpha(shape)
    out.paste(layer, (0, 0), layer)
    return out


def run(req, progress, cancel) -> dict:
    out_dir = (req.outputDir or "").strip()
    if not out_dir:
        raise ValueError("未指定输出目录")
    if not req.paths:
        raise ValueError("没有可处理的照片")

    options = req.options or {}
    doc = frame_render.parse_layout(options.get("layout"))
    if not doc:
        raise ValueError("切图缺少版式（layout）")

    photos = [el for el in (doc.get("elements") or []) if el.get("type") == "photo"]
    if not photos:
        raise ValueError("版式里没有可切的格子")

    bg: Any = frame_render._color(doc.get("bg"), 1.0)
    outputs: List[str] = []
    warnings: List[str] = []
    n = len(req.paths)
    per = len(photos)

    for i, path in enumerate(req.paths):
        check_cancel(cancel)
        progress(int(i / n * 92), "切图中", f"{i + 1}/{n}")
        try:
            img = read_image(path)
        except Exception as e:  # 单张读不了就跳过，不让整批失败
            warnings.append(f"{stem_of(path)}：读取失败（{e}）")
            continue

        doc_for_size: Dict[str, Any] = doc
        W, H = frame_render.canvas_size(
            doc_for_size, img.width / float(max(1, img.height))
        )
        # 一张照片先「铺满画布」（cover），格子就是画布上的窗口
        base = frame_render._fit_cover(img, W, H)
        stem = stem_of(path)
        for k, el in enumerate(photos):
            x, y, bw, bh = frame_render._box(el, W, H)
            x2, y2 = min(W, x + bw), min(H, y + bh)
            if x2 <= x or y2 <= y:
                continue
            tile = base.crop((x, y, x2, y2))
            radius = frame_render._clamp(
                frame_render._num(el.get("radius"), 0.0), 0.0, 0.5
            )
            tile = _rounded(tile, radius, bg)
            outputs.append(
                save_image(
                    tile.convert("RGB"),
                    out_dir,
                    f"{stem}_切图_{k + 1:02d}",
                    ".jpg",
                    quality=94,
                )
            )

    if per == 1:
        warnings.append("只有 1 格：等于把原图另存一份，不是切图")
    progress(100, "完成", f"{len(outputs)} 张")
    return {
        "outputs": outputs,
        "warnings": warnings,
        "meta": {"mode": "split", "per_photo": per, "count": len(outputs)},
    }
