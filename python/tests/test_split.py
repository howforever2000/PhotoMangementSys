"""切图（并入拼图）工作流测试（FEAT-278）

切图不再接收 rows/cols，而是接收拼图工具生成的版式（layout）：一张照片按版式
格子切开，间距/圆角/底色/画幅都来自同一份版式。这里直接构造版式来验算几何。
"""
from __future__ import annotations

import os
import sys
import tempfile
import types

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_studio.workflows import REGISTRY  # noqa: E402
from ai_studio.workflows import split as split_wf  # noqa: E402

# 与真实作业同口径的取消信号（threading.Event 形态）
_NO = types.SimpleNamespace(is_set=lambda: False)


def _req(paths, out, options):
    return types.SimpleNamespace(tool="split", paths=paths, outputDir=out, options=options, providers=None)


def _make_photo(path: str, size):
    Image.new("RGB", size, (120, 140, 160)).save(path, "JPEG", quality=90)


def _doc(rows: int, cols: int, *, ratio="1:1", long_edge=600, gap=0.0, radius=0.0, bg="#ffffff"):
    """按前端 buildCollageDoc 的口径铺一张网格版式（gap 为短边比例）。"""
    import math

    aspect = 1.0 if ratio == "1:1" else None
    if aspect is None:
        raise AssertionError("测试只覆盖 1:1 与 3:2")
    gx = gap
    gy = gap / aspect
    uw = (1 - (cols + 1) * gx) / cols
    uh = (1 - (rows + 1) * gy) / rows
    els = []
    k = 0
    for r in range(rows):
        for c in range(cols):
            els.append(
                {
                    "id": f"cg{k}",
                    "type": "photo",
                    "x": gx + c * (uw + gx),
                    "y": gy + r * (uh + gy),
                    "w": uw,
                    "h": uh,
                    "fit": "cover",
                    "radius": radius,
                    "opacity": 1,
                    "srcIndex": 0,
                    "slice": True,
                }
            )
            k += 1
    return {"version": 1, "ratio": ratio, "bg": bg, "longEdge": long_edge, "elements": els}


def test_split_registered():
    assert "split" in REGISTRY
    assert callable(REGISTRY["split"])


def test_split_3x3_produces_nine_tiles():
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "IMG_1.jpg")
        _make_photo(src, (600, 400))
        out = os.path.join(tmp, "out")
        os.makedirs(out)
        res = split_wf.run(
            _req([src], out, {"layout": _doc(3, 3)}), lambda *a, **k: None, _NO
        )
        assert res["meta"]["mode"] == "split"
        assert res["meta"]["per_photo"] == 9
        assert res["meta"]["count"] == 9
        assert len(res["outputs"]) == 9
        for p in res["outputs"]:
            assert os.path.basename(p).startswith("IMG_1_切图_")
            with Image.open(p) as im:
                assert im.size == (200, 200), f"1:1 / 3x3 / 600px 应切成 200x200：{im.size}"
        assert os.path.basename(res["outputs"][0]).endswith("_切图_01.jpg")
        assert os.path.basename(res["outputs"][-1]).endswith("_切图_09.jpg")


def test_split_radius_rounds_corner_to_bg():
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "IMG_2.jpg")
        _make_photo(src, (300, 300))
        out = os.path.join(tmp, "out")
        os.makedirs(out)
        res = split_wf.run(
            _req([src], out, {"layout": _doc(2, 2, radius=0.3, bg="#ff0000")}),
            lambda *a, **k: None,
            _NO,
        )
        assert res["meta"]["count"] == 4
        with Image.open(res["outputs"][0]).convert("RGB") as im:
            r, g, b = im.getpixel((0, 0))
        # JPEG 有量化误差，判「接近纯红底」即可
        assert abs(r - 255) <= 2 and g <= 2 and b <= 2, f"圆角处应露出底色，实际 {r,g,b}"


def test_split_batch_each_photo_own_tiles():
    with tempfile.TemporaryDirectory() as tmp:
        a = os.path.join(tmp, "A.jpg")
        b = os.path.join(tmp, "B.jpg")
        _make_photo(a, (300, 300))
        _make_photo(b, (300, 300))
        out = os.path.join(tmp, "out")
        os.makedirs(out)
        res = split_wf.run(
            _req([a, b], out, {"layout": _doc(2, 2)}), lambda *a2, **k: None, _NO
        )
        assert res["meta"]["count"] == 8  # 2 张 × 4
        names = [os.path.basename(p) for p in res["outputs"]]
        assert any(n.startswith("A_切图_") for n in names)
        assert any(n.startswith("B_切图_") for n in names)


def test_split_missing_layout_falls_back_to_default():
    # parse_layout 的口径：空版式回落默认版式（而不是报错）→ 至少切出 1 张
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "C.jpg")
        _make_photo(src, (60, 60))
        out = os.path.join(tmp, "out")
        os.makedirs(out)
        res = split_wf.run(_req([src], out, {}), lambda *a, **k: None, _NO)
        assert res["meta"]["count"] >= 1
        assert len(res["outputs"]) == res["meta"]["count"]
