"""拼图工作流（FEAT-264）

只是「加边框」的拼贴模式换了个更贴切的成品名，**执行逻辑一行不重复**：
布局里引用多张照片 → 合成一张，这条规则与循环都在 `workflows/frame.py` 里，
这里只把落盘名从「拼贴_边框」改成「拼图」。

为什么不另写一套网格渲染：
  - 前端 `buildCollageDoc()` 已经把模板铺成多图版式了，出图侧只需要照着版式画；
  - 两套渲染 = 两套圆角/间距几何，迟早出现「预览对齐、出图错位」。
"""
from __future__ import annotations

from .frame import run_collage


def run(req, progress, cancel) -> dict:
    return run_collage(req, progress, cancel)
