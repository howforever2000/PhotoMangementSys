"""工具清单 ↔ 工作流注册表 的交叉守卫（FEAT-264）

背景：`op_catalog.json` 是工具/算子的唯一真相源，Rust 白名单与前端左栏都从它派生，
但 Python 侧的 `REGISTRY`（tool 名 → run 函数）是**手写**的。少登记一条，
表现是用户点了按钮、作业立刻失败并在日志里留下「未知工具: xxx」——
而这类失败在单元测试里完全看不见。

所以这里做一次静态对齐：清单里每个需要跑 Python 的工具，REGISTRY 里必须有同名入口。
"""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_studio.workflows import REGISTRY  # noqa: E402

CATALOG = os.path.join(ROOT, "ai_studio", "op_catalog.json")


def _catalog() -> dict:
    with open(CATALOG, "r", encoding="utf-8") as fh:
        return json.load(fh)


def test_every_python_tool_has_a_registry_entry():
    data = _catalog()
    missing = [
        t["id"]
        for t in data["tools"]
        if t.get("runtime") == "python" and t["id"] not in REGISTRY
    ]
    assert not missing, f"op_catalog.json 里这些工具没有 Python 入口（jobs.py 会报未知工具）: {missing}"


def test_registry_entries_are_callable():
    for name, fn in REGISTRY.items():
        assert callable(fn), f"{name} 不是可调用对象"


def test_collage_reuses_frame_op():
    """拼图必须复用 frame 渲染器：后端不再有第二套排版实现。

    FEAT-276 起拼图是链条里的一等算子（`op: collage`），由 `ops_local.op_collage`
    转调 `frame_render.render_mixed`——仍然复用同一套版式渲染，没有第二份实现。
    """
    data = _catalog()
    by_id = {t["id"]: t for t in data["tools"]}
    assert "collage" in by_id, "缺拼图工具"
    collage = by_id["collage"]
    assert collage["op"] == "collage", "拼图链条算子应名为 collage"
    assert collage["backend"] == "local"
    assert collage["providerPolicy"] == "none", "拼图纯本机渲染，不该要求模型"
    assert collage["module"] == "ai_studio.workflows.collage"
    # collage 算子必须落在 ops_local（转调 frame_render，而非另起一套排版）
    ops = {o["id"]: o for o in data["ops"]}
    assert "collage" in ops, "缺 collage 链条算子"
    assert ops["collage"]["module"] == "ai_studio.ops_local"


def test_collage_workflow_produces_single_output():
    """拼图 = 一张成品：`frame.run_collage` 必须走 collage 分支并命名「拼图」。"""
    import tempfile
    import types

    doc = {
        "ratio": "1:1",
        "bg": "#ffffff",
        "longEdge": 600,
        "elements": [
            {"type": "photo", "x": 0.02, "y": 0.02, "w": 0.47, "h": 0.47, "fit": "cover", "srcIndex": 0},
            {"type": "photo", "x": 0.51, "y": 0.02, "w": 0.47, "h": 0.47, "fit": "cover", "srcIndex": 1},
        ],
    }
    fixture = os.path.join(ROOT, "..", "test_fixture_photos", "IMG_0001_camera.jpg")
    fixture = os.path.normpath(fixture)
    if not os.path.isfile(fixture):
        return  # 没有素材就跳过（CI 上素材是可选的）
    with tempfile.TemporaryDirectory() as out:
        req = types.SimpleNamespace(
            tool="collage",
            paths=[fixture, fixture],
            outputDir=out,
            options={"layout": doc},
            providers=None,
        )
        res = REGISTRY["collage"](req, lambda *a, **k: None, lambda: False)
        assert res["meta"]["mode"] == "collage"
        assert res["meta"]["count"] == 1
        names = [os.path.basename(p) for p in res["outputs"]]
        assert names and names[0].startswith("拼图"), f"拼图成品名不对：{names}"
