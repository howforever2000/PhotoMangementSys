"""加边框 / 自由排版 · 渲染器（FEAT-256）

职责单一：**把一份与像素无关的布局 JSON 画成一张图**，不调用任何模型、不写文件。

## 为什么自己实现，而不是找一个开源加边框工具

调研过开源方案：`arp242/border`（Go，只做纯色描边）、`Borderize`（.NET CLI）、
ImageMagick `-border` + `decore`（数码边框脚本集）。它们的共同边界是
**「整张图外扩一圈」**：没有元素概念，不能把 EXIF 印在左下角、不能在留白里放
色块或第二张图、更不能让用户拖位置。而本工具的需求正是「用户自定义元素与布局」。

所以这里只借它们「边框 = 画布 + 内嵌照片」的思路，排版与文字全部用 Pillow 确定性
绘制（与 `compose.py` 同一套理由：中文排版交给生成模型必然乱码，且不可复现）。

## 与前端契约

布局 JSON 与本仓库 `src/utils/frameLayout.ts` 的 `FrameDoc` 同构：
  - `x/y/w/h` 是画布宽/高的 0~1 比例；
  - `fontSize` / `strokeWidth` 是**画布高度**的比例；
  - `letterSpacing` 是**字号**的倍数。

坐标一律按比例算成像素，因此预览（浏览器 CSS）与出图（Pillow）视觉一致，
换成品尺寸（2000/3000/4000/6000 长边）版式不变。
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageChops, ImageDraw, ImageFont

# 字体族：与前端预览用同一批系统字体（Windows 自带，不打进包）
_FONTS = {
    "sans": [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ],
    "sans-bold": [
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
    ],
    "serif": [
        r"C:\Windows\Fonts\simsun.ttc",
        r"C:\Windows\Fonts\times.ttf",
    ],
    "serif-bold": [
        r"C:\Windows\Fonts\simsun.ttc",
        r"C:\Windows\Fonts\timesbd.ttf",
    ],
    "mono": [
        r"C:\Windows\Fonts\consola.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ],
    "mono-bold": [
        r"C:\Windows\Fonts\consolab.ttf",
        r"C:\Windows\Fonts\consola.ttf",
    ],
}

_FONT_CACHE: Dict[Tuple[str, int, bool], ImageFont.FreeTypeFont] = {}

RATIO_ASPECT = {
    "1:1": 1.0,
    "4:5": 0.8,
    "3:2": 1.5,
    "4:3": 4.0 / 3.0,
    "6:5": 6.0 / 5.0,
    "16:9": 16.0 / 9.0,
}

_PRESETS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "frame_presets.json")


@lru_cache(maxsize=1)
def presets() -> List[Dict[str, Any]]:
    """预设版式（唯一真相源 `frame_presets.json`，与前端 `FRAME_PRESETS` 同源）。

    读不到/读坏时返回空列表 —— 调用方（`default_layout`）会退回内置的最小版式，
    不能因为一份可选资产缺失就让「加边框」整个不可用。
    """
    try:
        with open(_PRESETS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        items = data.get("presets") if isinstance(data, dict) else None
        return [p for p in (items or []) if isinstance(p, dict) and isinstance(p.get("doc"), dict)]
    except Exception:
        return []


# 内置兵底：预设文件缺失时至少能加一圈白边（而不是报错或什么都不发生）
_FALLBACK_DOC: Dict[str, Any] = {
    "ratio": "photo",
    "bg": "#ffffff",
    "longEdge": 3000,
    "elements": [{"type": "photo", "x": 0.07, "y": 0.07, "w": 0.86, "h": 0.86, "fit": "contain"}],
}


def default_layout() -> Dict[str, Any]:
    """链里「加边框」没带版式时用的默认版式 = 预设第 0 条（经典白边）。"""
    items = presets()
    return items[0]["doc"] if items else _FALLBACK_DOC


def parse_layout(raw: Any) -> Dict[str, Any]:
    """任意来源的版式（dict / JSON 字符串 / 空）→ 可用文档。

    空值回落**默认版式**而不是报错：创库组合里直接从组件面板加入一步时，
    参数就是 catalog 的默认值（空字符串），那一步应该出一个「带白边的成品」，
    而不是一条失败步骤。
    """
    if isinstance(raw, dict) and raw.get("elements"):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            v = json.loads(raw)
            if isinstance(v, dict) and v.get("elements"):
                return v
        except Exception:
            pass
    return default_layout()


def _load_font(family: str, size: int, bold: bool) -> ImageFont.FreeTypeFont:
    key = (family, size, bold)
    hit = _FONT_CACHE.get(key)
    if hit is not None:
        return hit
    candidates = _FONTS.get(f"{family}-bold" if bold else family) or _FONTS["sans"]
    font: Optional[ImageFont.FreeTypeFont] = None
    for path in candidates:
        try:
            if os.path.isfile(path):
                font = ImageFont.truetype(path, max(4, int(size)), index=0)
                break
        except Exception:
            continue
    if font is None:
        try:
            font = ImageFont.load_default(size=max(4, int(size)))
        except Exception:
            font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


# ---------------------------------------------------------------- 几何

def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


def _num(value: Any, default: float) -> float:
    """数字取值：**只有 None / 非数字才回落默认值**。

    为什么不用 `value or default`：透明度/字距/描边都可以合法地等于 0，
    而 `0 or 1` 会得到 1 —— 用户把透明度拉到 0 却发现画面上还是一片实色。
    """
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def canvas_size(doc: Dict[str, Any], photo_aspect: float) -> Tuple[int, int]:
    """成品像素尺寸：长边固定，短边按比例；`photo` 跟随首张照片原始比例。"""
    ratio = str(doc.get("ratio") or "photo")
    long_edge = int(_clamp(_num(doc.get("longEdge"), 3000), 600, 12000))
    aspect = RATIO_ASPECT.get(ratio, photo_aspect or 1.5)
    if aspect >= 1:
        return long_edge, max(2, int(round(long_edge / aspect)))
    return max(2, int(round(long_edge * aspect))), long_edge


def _box(el: Dict[str, Any], w: int, h: int) -> Tuple[int, int, int, int]:
    return (
        int(round(_num(el.get("x"), 0) * w)),
        int(round(_num(el.get("y"), 0) * h)),
        max(1, int(round(_num(el.get("w"), 0.1) * w))),
        max(1, int(round(_num(el.get("h"), 0.1) * h))),
    )


def _fit_contain(img: Image.Image, bw: int, bh: int) -> Image.Image:
    w, h = img.size
    scale = min(bw / w, bh / h)
    return img.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.LANCZOS)


def _fit_cover(img: Image.Image, bw: int, bh: int) -> Image.Image:
    w, h = img.size
    scale = max(bw / w, bh / h)
    nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    resized = img.resize((nw, nh), Image.LANCZOS)
    left, top = (nw - bw) // 2, (nh - bh) // 2
    return resized.crop((left, top, left + bw, top + bh))


# ---------------------------------------------------------------- EXIF 占位符

def _fmt_shutter(v: float) -> str:
    if v >= 1.0:
        return f"{v:.0f}s" if abs(v - round(v)) < 1e-9 else f"{v:.1f}s"
    return f"1/{round(1.0 / v):.0f}s"


def _fmt_focal(v: float) -> str:
    return f"{v:.0f}mm" if abs(v - round(v)) < 1e-9 else f"{v:.1f}mm"


def _fmt_aperture(v: float) -> str:
    return f"f/{v:.1f}"


def _ratio_to_float(v: Any) -> Optional[float]:
    """EXIF 里的有理数 / IFDRational → float。"""
    try:
        if v is None:
            return None
        num = float(v)
        return num if num > 0 else None
    except Exception:
        return None


def read_tokens(path: str) -> Dict[str, str]:
    """从照片 EXIF 读占位符取值（字段口径与 Rust `photo_scan` 一致）。"""
    name = os.path.basename(path or "")
    tokens: Dict[str, str] = {"filename": name}
    try:
        with Image.open(path) as im:
            exif = im.getexif()
    except Exception:
        return tokens

    def tag(_id: int) -> Any:
        try:
            return exif.get(_id)
        except Exception:
            return None

    dt = str(tag(0x9003) or tag(0x0132) or "").strip().strip('"')
    if dt:
        dt = dt.replace(":", "-", 2) if dt.count(":") >= 2 else dt
        date, _, time = dt.partition(" ")
        tokens["date"] = date
        tokens["time"] = time[:5]
        tokens["datetime"] = dt.strip()
        tokens["year"] = date[:4]

    shutter = _ratio_to_float(tag(0x829A))
    if shutter:
        tokens["shutter"] = _fmt_shutter(shutter)
    aperture = _ratio_to_float(tag(0x829D))
    if aperture:
        tokens["aperture"] = _fmt_aperture(aperture)
    iso = tag(0x8827) or tag(0x8833)
    try:
        if iso:
            tokens["iso"] = f"ISO {int(iso)}"
    except Exception:
        pass
    focal = _ratio_to_float(tag(0x920A))
    if focal:
        tokens["focal"] = _fmt_focal(focal)

    make = str(tag(0x010F) or "").strip().strip('"')
    model = str(tag(0x0110) or "").strip().strip('"')
    if model and make and not model.lower().startswith(make.lower()):
        tokens["camera"] = f"{make} {model}"
    elif model or make:
        tokens["camera"] = model or make
    lens = str(tag(0xA434) or "").strip().strip('"')
    if lens:
        tokens["lens"] = lens
    return tokens


def apply_tokens(text: str, tokens: Dict[str, str]) -> str:
    """替换 `{xxx}`；未知/空值保留原文（与前端一致，用户能看出自己打错了）。"""
    if not text:
        return ""
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "{":
            j = text.find("}", i + 1)
            if j > i:
                key = text[i + 1 : j].strip().lower()
                val = tokens.get(key)
                if val:
                    out.append(val)
                else:
                    out.append(text[i : j + 1])
                i = j + 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


# ---------------------------------------------------------------- 元素绘制

def _color(value: Any, alpha: float) -> Tuple[int, int, int, int]:
    s = str(value or "#111111").strip()
    if s.startswith("#"):
        s = s[1:]
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    try:
        r, g, b = int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    except Exception:
        r, g, b = 17, 17, 17
    return r, g, b, int(round(_clamp(alpha, 0.0, 1.0) * 255))


def _draw_photo(
    canvas: Image.Image, el: Dict[str, Any], photos: Dict[int, Image.Image], fallback: int
) -> None:
    box = _box(el, canvas.width, canvas.height)
    x, y, bw, bh = box
    idx = int(el.get("srcIndex") or 0)
    img = photos.get(idx) or photos.get(fallback)
    if img is None:
        return
    layer = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    fitted = _fit_cover(img, bw, bh) if el.get("fit") == "cover" else _fit_contain(img, bw, bh)
    if el.get("fit") == "cover":
        layer.paste(fitted, (0, 0))
    else:
        layer.paste(fitted, ((bw - fitted.width) // 2, (bh - fitted.height) // 2))

    # 圆角：按**短边**比例算半径（与前端 CSS 的 border-radius 同语义）
    radius = _clamp(_num(el.get("radius"), 0.0), 0.0, 0.5)
    alpha = int(round(_clamp(_num(el.get("opacity"), 1.0), 0.0, 1.0) * 255))
    if radius > 0 or alpha < 255:
        shape = Image.new("L", (bw, bh), 0)
        md = ImageDraw.Draw(shape)
        r = int(round(min(bw, bh) * radius))
        if r > 0:
            md.rounded_rectangle([0, 0, bw - 1, bh - 1], radius=r, fill=255)
        else:
            md.rectangle([0, 0, bw - 1, bh - 1], fill=255)
        # 关键：乘上**已有 alpha**，而不是直接覆盖。
        # contain 适配会在框内留白，那些区域本来就是透明的；若这里把整个框的
        # alpha 设成 255，留白会被当成「照片内容」画成黑色（实测就是两次黑边）。
        layer.putalpha(
            ImageChops.multiply(layer.getchannel("A"), ImageChops.multiply(shape, Image.new("L", (bw, bh), alpha)))
        )

    canvas.paste(layer, (x, y), layer)

    stroke = _num(el.get("strokeWidth"), 0.0)
    if stroke > 0:
        sw = max(1, int(round(stroke * canvas.height)))
        draw = ImageDraw.Draw(canvas)
        r = int(round(min(bw, bh) * radius))
        color = _color(el.get("strokeColor"), _num(el.get("opacity"), 1.0))
        # 描边画在框内缘：与照片同色时不至于把照片挤小（CSS 的 inset 观感）
        rect = [x + sw / 2, y + sw / 2, x + bw - sw / 2, y + bh - sw / 2]
        if r > 0:
            draw.rounded_rectangle(rect, radius=max(0, r - sw // 2), outline=color, width=sw)
        else:
            draw.rectangle(rect, outline=color, width=sw)


def _wrap_text(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: int, spacing_px: float
) -> List[str]:
    """按像素宽度折行（中文无空格，逐字量宽）；`\\n` 是硬换行。"""
    lines: List[str] = []
    for para in (text or "").split("\n"):
        cur = ""
        for ch in para:
            trial = cur + ch
            try:
                w = draw.textlength(trial, font=font) + spacing_px * max(0, len(trial) - 1)
            except Exception:
                w = len(trial) * font.size
            if w <= max_w or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = ch
        lines.append(cur)
    return lines


def _text_width(
    draw: ImageDraw.ImageDraw, s: str, font: ImageFont.FreeTypeFont, spacing_px: float
) -> float:
    try:
        return draw.textlength(s, font=font) + spacing_px * max(0, len(s) - 1)
    except Exception:
        return len(s) * font.size


def _draw_spaced(
    draw: ImageDraw.ImageDraw,
    xy: Tuple[float, float],
    s: str,
    font: ImageFont.FreeTypeFont,
    fill: Tuple[int, int, int, int],
    spacing_px: float,
) -> None:
    """逐字绘制（Pillow 没有字距参数）；无字距时退化成一次 text()。"""
    if spacing_px <= 0:
        draw.text(xy, s, font=font, fill=fill)
        return
    x, y = xy
    for ch in s:
        draw.text((x, y), ch, font=font, fill=fill)
        try:
            x += draw.textlength(ch, font=font) + spacing_px
        except Exception:
            x += font.size + spacing_px


def _draw_text(canvas: Image.Image, el: Dict[str, Any], tokens: Dict[str, str]) -> None:
    x, y, bw, bh = _box(el, canvas.width, canvas.height)
    raw = str(el.get("text") or "")
    if el.get("uppercase"):
        raw = raw.upper()
    text = apply_tokens(raw, tokens)
    if not text.strip():
        return

    size = max(4, int(round(_num(el.get("fontSize"), 0.024) * canvas.height)))
    bold = el.get("weight") == "bold"
    font = _load_font(str(el.get("font") or "sans"), size, bold)
    spacing_px = _num(el.get("letterSpacing"), 0.0) * size
    line_h = size * _num(el.get("lineHeight"), 1.32)
    color = _color(el.get("color"), _num(el.get("opacity"), 1.0))

    layer = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    lines = _wrap_text(draw, text, font, bw, spacing_px)

    # 文本高度**不按元素框裁切**：框宽决定折行，行数决定高度（CSS 里定宽自适应高
    # 的直觉）。旧写法按框高截断行数，用户把框拉矮一点就整段消失，看起来像 bug。
    layer_h = max(bh, int(round(line_h * len(lines))) + 2)
    if layer_h != bh:
        layer = Image.new("RGBA", (bw, layer_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)

    align = str(el.get("align") or "left")
    block_h = line_h * len(lines)
    top = max(0.0, (layer_h - block_h) / 2)
    for i, line in enumerate(lines):
        w = _text_width(draw, line, font, spacing_px)
        dx = 0.0 if align == "left" else (bw - w) / 2 if align == "center" else bw - w
        _draw_spaced(draw, (dx, top + i * line_h), line, font, color, spacing_px)

    canvas.paste(layer, (x, y), layer)


def _draw_fill(canvas: Image.Image, el: Dict[str, Any], color_key: str) -> None:
    x, y, bw, bh = _box(el, canvas.width, canvas.height)
    layer = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.rectangle([0, 0, bw, bh], fill=_color(el.get(color_key), _num(el.get("opacity"), 1.0)))
    canvas.paste(layer, (x, y), layer)


def hole_rects(bw: float, bh: float) -> List[Tuple[float, float, float, float, float]]:
    """齿孔几何：与前端 `frameLayout.ts` 的 `holeRects()` **同一个公式**。

    输入是像素尺寸（齿孔是方的，用比例算会被画布宽高比拉长）：
      - 孔径 = 盒子高；孔数由盒子宽自动算（孔隙 ≈ 1.15 孔径）；
      - 两端对齐：首孔贴左、末孔贴右，中间均分。
    """
    if bw <= 0 or bh <= 0:
        return []
    side = max(1.0, min(float(bh), float(bw) / 3.0))
    gap = side * 1.15
    count = max(2, int((bw + gap) // (side + gap)))
    step = (bw - side) / (count - 1) if count > 1 else 0.0
    y = (bh - side) / 2.0
    r = side * 0.23
    return [(i * step, y, side, side, r) for i in range(count)]


def _draw_holes(canvas: Image.Image, el: Dict[str, Any]) -> None:
    """齿孔带：盒子 = 一整条孔带，内部按 `hole_rects` 均分若干圆角方孔。"""
    x, y, bw, bh = _box(el, canvas.width, canvas.height)
    layer = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    color = _color(el.get("fill"), _num(el.get("opacity"), 1.0))
    for hx, hy, hw, hh, hr in hole_rects(bw, bh):
        draw.rounded_rectangle(
            [hx, hy, hx + hw - 1, hy + hh - 1], radius=max(0, int(round(hr))), fill=color
        )
    canvas.paste(layer, (x, y), layer)


# ---------------------------------------------------------------- 入口

def _compose(
    doc: Dict[str, Any],
    images: Dict[int, Image.Image],
    tokens: Dict[int, Dict[str, str]],
    fallback: int,
) -> Image.Image:
    """核心：按布局在已解码的图片上绘制（路径/EXIF 已在调用方处理）。"""
    first = images.get(fallback) or (next(iter(images.values())) if images else None)
    photo_aspect = (first.width / first.height) if first and first.height else 1.5
    w, h = canvas_size(doc, photo_aspect)

    canvas = Image.new("RGBA", (w, h), _color(doc.get("bg") or "#ffffff", 1.0))
    elements = [e for e in (doc.get("elements") or []) if isinstance(e, dict)]
    if not elements:
        elements = [{"type": "photo", "x": 0.08, "y": 0.08, "w": 0.84, "h": 0.84}]

    main_tokens = tokens.get(fallback) or (next(iter(tokens.values())) if tokens else {})

    for el in elements:
        kind = str(el.get("type") or "")
        if _num(el.get("opacity"), 1.0) <= 0:
            continue
        if kind == "photo":
            _draw_photo(canvas, el, images, fallback)
        elif kind == "text":
            _draw_text(canvas, el, main_tokens)
        elif kind == "rect":
            _draw_fill(canvas, el, "fill")
        elif kind == "holes":
            _draw_holes(canvas, el)
        elif kind == "line":
            _draw_fill(canvas, el, "color")

    return canvas.convert("RGB")


def render(
    doc: Dict[str, Any],
    photos: List[Tuple[int, str]],
    extra_tokens: Optional[Dict[str, Dict[str, str]]] = None,
) -> Image.Image:
    """按布局把若干张照片（按路径）画成一张成品（RGB）。

    `photos = [(srcIndex, path)]`；`extra_tokens` 按**路径**给额外占位符
    （如库里的反编码地点，EXIF 里没有）。
    """
    extra_tokens = extra_tokens or {}
    images: Dict[int, Image.Image] = {}
    tokens: Dict[int, Dict[str, str]] = {}
    for idx, path in photos:
        if idx in images:
            continue
        try:
            with Image.open(path) as im:
                images[idx] = im.convert("RGB")
        except Exception:
            continue
        t = read_tokens(path)
        t.update(extra_tokens.get(path, {}))
        tokens[idx] = t

    fallback = photos[0][0] if photos else 0
    return _compose(doc, images, tokens, fallback)


def render_on(
    image: Image.Image,
    doc: Dict[str, Any],
    tokens: Optional[Dict[str, str]] = None,
) -> Image.Image:
    """把版式套到**内存里的一张图**上（创意组合/链条用：照片已经由上一步产出）。

    为什么单独一个入口：链条里拿不到原文件路径的内部图（色调/磨皮后的结果），
    而版式里的 photo 元素只应引用这张当前图。占位符需要 EXIF 时由调用方传入
    （`ctx.source_path` 读出来的那份）—— 本函数不读盘。
    """
    return _compose(doc, {0: image.convert("RGB")}, {0: dict(tokens or {})}, 0)
