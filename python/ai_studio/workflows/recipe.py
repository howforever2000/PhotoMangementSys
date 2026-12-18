"""一键出片工作流（FEAT-168 入口层编排）

A 模式（人工选配方）与 B 模式（大模型规划）**共用这一个执行入口**：
  - `options.recipeId` → `recipecatalog.plan_of(...)`
  - `options.plan`     → `recipecatalog.plan_from_llm(...)`；非法自动回落默认配方
  - 两者都经 `drop_unready` → `run_plan`（唯一执行函数）→ 落盘

不在本文件里放任何图像处理算法（在 `ops` / `ops_local`），也不放参数夹取
（在 `catalog` / `pipeline.validate_plan`）。这是 CS1 的「编排只在明确入口层」。

降级纪律：缺资源只摘该步 + warning；单步算子失败由 `execute_plan` 降级为原样
通过并记 failed。明确选择深度编辑时，缺模型或处理失败会报错，避免导出未生效的副本。

并行：照片级。**每条链路的步骤事件（StepTrace）必须按照片隔离**——`StepTrace`
是可变对象，多线程共用一个会让 `meta.steps` 里出现互相覆盖的 index。
所以 trace 在 `process` 内新建，收尾时按照片顺序拼接。
plan 只解析一次（在循环外），与旧版逐张重算是等价的（同一份 options）。
"""
from __future__ import annotations

import os
from dataclasses import replace
from typing import Any, Dict, List

from PIL import Image

from .. import catalog, critic, lutcube, pipeline, recipecatalog
from ..renderopts import RunContext, clamp_render_steps
from ..steptrace import StepTrace
from .base import filter_inputs, read_image, save_image, stem_of
from .batch import Outcome, run_batch

_ONNX_HEAVY = True


def _export_lut_dense() -> int:
    """导出默认把逐图 LUT 的高密度查表边长从 97 降到 65（A2 降密）。

    建表量与 D³ 成正比，65³ 约为 97³ 的 0.30 倍（建表耗时约减到 1/3），实测色差
    均值 1.0~1.6 级、肉眼无差。环境变量 `AI_STUDIO_EXPORT_LUT_DENSE` 可覆盖；
    夹到 [33,129]：不低于源 LUT 的 33³，也不超过 129（再高只是表更大、收益递减）。
    """
    try:
        v = int(os.environ.get("AI_STUDIO_EXPORT_LUT_DENSE", "65") or 65)
    except ValueError:
        v = 65
    return max(33, min(129, v))


def _on_step_factory(trace: StepTrace, base_pct: float, span: float, emit):
    """每步事件 → 收集 + 顺带把 stage 更新成「正在做第 N 步」。

    **不直接调用 progress**：并行下多张图会同时上报步骤，stage 文案会来回跳。
    改成把「当前活动的步骤快照」交给 `emit`，由外层按「哪一张在动」决定展示
    （见 `run` 里的 `_progress_thunk`）。
    """
    def on_step(event: Dict[str, Any]) -> None:
        trace.on_step(event)
        if event["status"] == "running":
            emit(
                int(base_pct + span * (0.15 + 0.7 * event["index"] / max(1, event["total"]))),
                f"第 {event['index']}/{event['total']} 步 · {event['label']}",
                trace.snapshot(),
            )
    return on_step


def run_plan(
    img: Image.Image,
    plan: Dict[str, Any],
    providers: Any,
    cancel,
    trace: StepTrace,
    emit,
    base_pct: float,
    span: float,
    ctx: Any = None,
    log_tag: str | None = "",
) -> Image.Image:
    """唯一执行函数：A 配方 / B 大模型计划都走这里。

    `ctx` 是作业级渲染参数（文生图采样步数等），原样透传到每步算子；
    缺省 `None` 时执行层回落「不向网关声明步数」。

    `log_tag` 原样透传给 `pipeline.execute_plan`（每步组件日志的照片标签，
    如 `photo=2/5:IMG_1234`）；`None` 表示不打每步日志（同步预览用）。
    """
    kwargs: Dict[str, Any] = {}
    if ctx is not None:
        kwargs["ctx"] = ctx
    if log_tag is not None:
        kwargs["log_tag"] = log_tag
    # A2 导出降密：仅在本照片任务内把逐图 LUT 高密度边长降到 65（预览不受影响，
    # 因预览直接调 pipeline.execute_plan、不经本函数）。contextvars 按线程隔离。
    with lutcube.dense_scope(_export_lut_dense()):
        return pipeline.execute_plan(
            img, plan, providers, cancel,
            on_step=_on_step_factory(trace, base_pct, span, emit), **kwargs,
        )


def _critic(
    source: Image.Image,
    result: Image.Image,
    expect_skin_shift: bool = False,
) -> Dict[str, Any]:
    """本地零模型客观指标复核：免费、离线、每批只跑一次（不按轮次计费）。

    链路含「肤色保真」时豁免肤色偏移告警（FEAT-208）：那是算子的本职。
    """
    try:
        return critic.compare(source, result, expect_skin_shift=expect_skin_shift)
    except Exception:  # noqa: BLE001 —— critic 失败绝不影响出图
        return {"verdict": "unknown", "score": 0, "dims": {}, "issues": []}


def _has_skin_tone(plan: Dict[str, Any]) -> bool:
    """计划里是否有「肤色保真」步（决定 critic 是否豁免肤色偏移告警）。"""
    return any(st.get("op") == "skin_tone" for st in plan.get("steps") or [])


def _resolve_plan(opts: Dict[str, Any], warnings: List[str]) -> tuple[Dict[str, Any], str, List[str]]:
    """计划来源归一（循环外只做一次）：返回 (计划, recipeId, 被摘步的 op 列表)。

    B 模式给 plan，A 模式给 recipeId（可带 paramsOverride 样片微调）；
    都不给 → 默认第一条配方。overrides 与 plan 同给时 overrides 只作用于配方分支，
    显式 plan 优先（LLM 计划有自己的参数，不该被配方级覆盖悄悄改写）。
    """
    raw_plan = opts.get("plan")
    recipe_id = str(opts.get("recipeId") or recipecatalog.recipes()[0]["id"])
    overrides = opts.get("paramsOverride")
    if isinstance(raw_plan, dict) and raw_plan.get("steps"):
        try:
            plan = recipecatalog.plan_from_llm(raw_plan)
        except pipeline.PlanError as e:
            warnings.append(f"AI 计划不合法，已改用默认配方：{e}")
            plan = recipecatalog.apply_overrides(recipe_id, overrides)
    else:
        plan = recipecatalog.apply_overrides(recipe_id, overrides)

    plan, unready, skipped_ops = recipecatalog.drop_unready(plan)
    if pipeline.DEPTH_OPS.intersection(skipped_ops):
        raise ValueError("缺少可用的深度模型，请在模型管理中下载 Depth Anything V2 Small 后再导出")
    warnings.extend(unready)
    return plan, recipe_id, skipped_ops


def run(req, progress, cancel) -> dict:
    out_dir = (req.outputDir or "").strip()
    if not out_dir:
        raise ValueError("未指定输出目录")
    if not req.paths:
        raise ValueError("没有可处理的照片")
    warnings: List[str] = []
    paths = filter_inputs(list(req.paths), warnings)

    opts = req.options or {}
    plan, recipe_id, skipped_ops = _resolve_plan(opts, warnings)
    total = len(paths)
    # 作业级渲染参数（文生图采样步数）：创意组合里也可能有云端步，所以 A 模式同样接。
    ctx = RunContext(clamp_render_steps(opts.get("steps", opts.get("renderSteps", 1))))

    # 拼图素材表（FEAT-274）：托盘/工作集顺序即格子号（srcIndex → 路径）。
    # 列表形式与前端契约一致（下标即 srcIndex）；非列表或缺席 = 没有素材表，
    # 拼图步兜底四宫格。放在 ctx 而不是 plan/参数：几十条路径会撞参数截断。
    photo_raw = opts.get("photoTable")
    photo_table: Dict[int, str] | None = None
    if isinstance(photo_raw, list) and photo_raw:
        photo_table = {i: p for i, p in enumerate(photo_raw) if isinstance(p, str) and p} or None

    # 并行完成后按序收：steps_all / verifications 必须与 paths 对齐
    steps_by_photo: Dict[int, List[Dict[str, Any]]] = {}
    verify_by_photo: Dict[int, Dict[str, Any]] = {}
    # 并行下多张会同时上报步骤：只让「最近开动的那一张」决定 stage 文案，
    # 否则用户会看到步骤名在不同照片之间来回跳。
    active = {"index": -1, "pct": 3, "stage": "准备", "steps": []}

    def emit_for(photo_index: int, photo_label: str):
        """构造该照片专属的步骤上报回调（把结构化步骤一起并入 progress）。"""
        def emit(pct: int, stage: str, steps: List[Dict[str, Any]]) -> None:
            active.update(index=photo_index, pct=pct, stage=stage, steps=steps)
            progress(
                max(3, min(95, pct)),
                stage,
                photo_label,
                steps,
            )
        return emit

    def process(index: int, path: str) -> Outcome:
        w: List[str] = []
        # 每张的进度区间与旧版一致（第 index 张占总进度的 1/total 段）
        span = 100.0 / total
        base_pct = index * span
        img = read_image(path)
        label = f"{index + 1}/{total}"

        trace = StepTrace()
        # 被摘掉的步补 skipped 事件：用负 index，既不与执行步（1..N）撞号，
        # snapshot 排序后又自然排在最前，前端步骤卡不缺行。
        for j, op in enumerate(skipped_ops):
            trace.skipped(-(j + 1), len(skipped_ops), op,
                          (catalog.op_spec(op) or {}).get("label", op), "资源未就绪")

        emit = emit_for(index, label)
        emit(int(base_pct + span * 0.05), "准备", trace.snapshot())
        # 每步组件日志的照片标签：并行下多张的 step 行会交错，靠这张标签分得清谁是谁
        photo_tag = f"photo={index + 1}/{total}:{stem_of(path)}"
        # 照片级 ctx：带上本张路径（「加边框」组件要用它读 EXIF 印拍摄参数），
        # 不与其它照片共享（照片级并行下 path 必须逐张独立）；拼图素材表同批
        # 下传（表本身作业级，但 op_collage 按 source_path 反查当前张的格子）。
        result = run_plan(img, plan, req.providers, cancel, trace, emit, base_pct, span,
                          replace(ctx, source_path=path, photo_table=photo_table),
                          log_tag=photo_tag)
        steps_by_photo[index] = trace.snapshot()

        # 本地零模型 critic：默认开（Q4）；不调用任何外部模型
        verification = _critic(
            img, result, expect_skin_shift=_has_skin_tone(plan)
        )
        verify_by_photo[index] = verification
        if verification["issues"]:
            w.append(f"{stem_of(path)}：客观指标提示 " + "；".join(verification["issues"]))

        out = save_image(result, out_dir, f"{stem_of(path)}_出片", ".jpg", 95)
        return Outcome(outputs=[out], warnings=w)

    def on_done(finished: int, total_n: int) -> None:
        """完成计数推进 + 保留活动步骤的结构化信息（步骤卡不断更）。"""
        progress(
            3 + int(92.0 / max(1, total_n) * finished),
            active["stage"] if active["index"] >= 0 else "出片处理中",
            f"{finished}/{total_n}",
            active["steps"],
        )

    res = run_batch(
        paths,
        process,
        progress,
        cancel,
        stage="出片处理中",
        onnx_heavy=_ONNX_HEAVY,
        initial_warnings=warnings,
        on_done=on_done,
    )

    steps_all: List[Dict[str, Any]] = []
    for i in range(total):
        steps_all.extend(steps_by_photo.get(i) or [])
    verifications = [verify_by_photo.get(i, {"verdict": "unknown", "score": 0, "dims": {}, "issues": []})
                     for i in range(total)]

    stats = {"images": len(res.outputs), "steps": 0, "localCalls": 0, "cloudCalls": 0}
    for st in plan.get("steps") or []:
        per_photo = 1 if st["op"] in catalog.local_ops() else 0
        stats["localCalls" if per_photo else "cloudCalls"] += total
    stats["steps"] = sum(1 for _ in steps_all)

    progress(100, "完成", f"{len(res.outputs)} 张", steps_all)
    return {
        "outputs": res.outputs,
        "warnings": res.warnings,
        "meta": {
            "recipeId": recipe_id,
            "plans": [plan],
            "verifications": verifications,
            "steps": steps_all,
            "stats": stats,
            "renderSteps": ctx.render_steps,
        },
    }
