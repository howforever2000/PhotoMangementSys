"""AI 创作 · 单张同步预览（服务层，FEAT-152 延伸能力）

职责（只做一件事）：
    一张照片 + 一个计划 → **只跑本机算子** → 长边缩到 maxEdge → 内存 JPEG →
    base64 data URL。供修图工作台拖动滑杆时同步拿回效果图。
    不含 HTTP 细节（路由在 `server.py`），不含作业/进度框架（在 `jobs.py` / `workflows/`），
    也不含算子实现（在 `ops.py` / `ops_local.py`）。

磁盘缓存（`previewcache.py`，系统临时目录 `lumaperch_preview_cache/`，带 LRU 清理）：
  - `want_path=True`（缓存地址口径）：落盘并返回 `path`，供前端直读磁盘、回拖命中。
  - 默认口径（data URL）：结果同样以确定性键 **memo 到磁盘缓存**，跨进程复用（应用重启后
    同一张图 + 同一计划仍能秒回），命中即读盘拿字节拼 data URL，跳过解码与执行。写盘只落在
    系统临时区、不污染用户照片目录；可用 `LUMA_PREVIEW_DISK_CACHE=0` 关闭（如批量出片时
    担心与成品写盘争用）。缓存文件按 300MB / 7 天 LRU 清理（`previewcache.sweep`，服务启动调一次）。

边界纪律：
  - 只跑本机算子（`backend == "local"`）：云端步每次都是计费调用，滑杆拖动会把费用放大上百倍。
    云端步一律摘掉并记入 `dropped` / `warnings`，让用户明确知道「预览里没有这一步」。
  - 本机资源未就绪的步由 `recipecatalog.drop_unready` 摘掉（复用既有降级策略，缺资源不整单失败）。
  - 可读错误一律抛 `PreviewError`（接口层转 HTTP 400），不向接口层抛裸异常栈。

两种分辨率口径（`maxEdge`，输出侧的长边上限）：
  - **默认口径 `1280`**：滑杆级交互口径。一次拖滑杆会连发十几次请求，长边 1280 的
    data URL 只有几十~上百 KB，过桥（IPC）快、前端 LRU 也扛得住。缺省/非法值一律回落它。
  - **原图分辨率口径 `0`**：`maxEdge <= 0` 表示**完全不缩放**，直接按原尺寸输出 JPEG。
    留给「用户显式要求看清真实细节」的场合（100% 放大开关、局部细节确认）。
    代价是单张 data URL 会到几 MB，因此**前端必须自己控制触发频率**——这个口径
    不是给滑杆拖动用的，服务层不替调用方做频率限制。
  两种口径只影响**对外输出缩放**；算子执行分辨率见 `render` 文档（无人脸闸门的计划
  会先降采样到目标口径再执行；含人脸算子的计划按**原图脸宽**判断降采样后是否仍过闸门，
  过闸门就整条链降采样，不过才保持原分辨率），两者不是一回事。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from dataclasses import replace
from io import BytesIO
from typing import Any, Dict, List, Tuple

from PIL import Image, ImageOps

from . import catalog, facewarp, landmark, localmodels, lutexport, ops_local, pipeline
from . import previewcache, recipecatalog, srccache
from .logutil import log
from .renderopts import RunContext
from .workflows.base import read_image

# maxEdge 的夹取区间：太小看不清效果，太大则单帧 base64 过桥（IPC）就卡。
MAX_EDGE_DEFAULT = 1280
MAX_EDGE_MIN = 320
MAX_EDGE_MAX = 2048
JPEG_QUALITY = 88

# 默认把预览结果 memo 到磁盘缓存（跨进程复用）；批量出片担心与成品写盘争用时置 0 关闭。
_DISK_CACHE = os.environ.get("LUMA_PREVIEW_DISK_CACHE", "1") != "0"

# 带「绝对像素」闸门的算子：闸门判的是脸宽/脸高像素（facewarp._MIN_PIXELS=120、
# 磨皮 _MIN_FACE_PX=48），不是占图比例。无条件先缩图会让原本合格的脸掉到闸门以下被静默
# 跳过（表现为「形变/磨皮在预览里不起作用」）—— 但也不是一律原分辨率：人脸类（FACE_OPS）
# 按**原图脸宽 × 缩放系数**判定仍过闸门就整条链降采样（见 `_faces_survive_downscale`），
# 只有真会掉出闸门才保持原分辨率。
# 其余算子（点运算、按短边比例取半径的邻域运算如 local_clarity）可安全降采样后执行。
ABS_PIXEL_OPS = frozenset(
    {"face_reshape", "skin_smooth", "skin_tone", "face_relight", "local_upscale", "upscale"}
)

# 其中「闸门按**脸宽**判」的人脸算子：它们的闸门可以按缩放比换算（脸宽 × 缩放系数
# 仍达标就整条链降采样执行）。`local_upscale` / `upscale` 不在此列 —— 它们的绝对像素
# 语义是「放大倍数」，降采样会直接改结果，必须原分辨率（预览里本来也被 `preview:false`
# 摘掉，这里只是把口径写死，避免以后新增重算子时误判成可降采样）。
FACE_OPS = frozenset({"face_reshape", "skin_smooth", "skin_tone", "face_relight"})

# 人脸算子在**执行图**上要求的最小脸宽（px）：直接取算子层三个闸门里最严的那个，
# 不在这里另抄一份数字（抄一份就会和算子层漂移）。
#   ops_local._MIN_FACE_PX = 48   磨皮/肤色/打光的脸框过滤
#   landmark.MIN_FACE_PX  = 40   68 点关键点
#   facewarp._MIN_PIXELS = 120   液化（按 68 点下颌宽）
FACE_GATE_PX = max(ops_local._MIN_FACE_PX, landmark.MIN_FACE_PX, facewarp._MIN_PIXELS)

# 闸门余量：液化判的是 **68 点下颌宽**，比 SCRFD 脸框略窄（实测约 0.85~0.95 倍）；
# 不留余量会出现「脸框刚好过线、下颌宽差一点 → 液化被静默跳过」。取 1.25 覆盖该比例
# 并给关键点置信度（landmark.MIN_CONFIDENCE）留出降采样后的波动空间。
FACE_GATE_MARGIN = 1.25


# 会**改变画布尺寸**的算子：降采样执行的前提（「执行完就是目标口径」）对它们不成立。
# 目前只有「加边框」（FEAT-260）：它按自己的 longEdge 重画整个画布（默认 3000），
# 即使输入已经缩到 640，输出也会跳回 1200/3000 —— 不补一次缩放，预览就偏离 maxEdge 口径
# （前端拿到 3000px 的 data URL，拖滑杆一发就是几 MB）。
RESIZE_OPS = frozenset({"frame", "collage"})


def _requires_full_res(plan: Dict[str, Any], max_edge: int) -> bool:
    """该计划是否必须在原分辨率执行（只看计划与口径，不看图）。

    原图口径（max_edge<=0）恒为原分辨率；否则仅当存在绝对像素闸门算子时才保持原分辨率。
    """
    if max_edge <= 0:
        return True
    return any(str(st.get("op") or "") in ABS_PIXEL_OPS for st in (plan.get("steps") or []))


def _gates_are_face_only(plan: Dict[str, Any]) -> bool:
    """计划里的绝对像素闸门是否**全部**是人脸算子（可按缩放比换算闸门）。

    空集返回 False：那说明 `_requires_full_res` 本来就判 False，不需要再问图。
    """
    gates = {str(st.get("op") or "") for st in (plan.get("steps") or [])} & ABS_PIXEL_OPS
    return bool(gates) and gates <= FACE_OPS


def _faces_survive_downscale(src: Image.Image, max_edge: int) -> bool:
    """在**原图**上检测一次人脸，判断缩到 `max_edge` 后每张脸是否仍过全部闸门。

    为什么必须在原图上检测：SCRFD 自己有 `MIN_PIX=24` 的下限，缩到 1280 后才 10px 的脸
    在预览图上根本检不出来 —— 那时「预览图上没脸」既可能是真的没脸，也可能是脸小到
    检不出，而原图上它是合格的（≥48px）。两种情况处理方式相反，只有原图检测能区分。

    返回值语义：
      - True  → 降采样执行不会让任何一张脸掉出闸门（含「原图本来就没脸」：那种情况下
                原分辨率执行也只是让算子早退，纯属白跑 24MP）；
      - False → 必须原分辨率执行，或检测本身失败（保守回退，与既有「失败降级」纪律一致）。
    """
    try:
        faces = localmodels.detect_faces(src)
    except Exception:
        return False
    if not faces:
        return True
    scale = max_edge / float(max(src.size))
    need = FACE_GATE_PX * FACE_GATE_MARGIN
    for f in faces:
        x1, y1, x2, y2 = f["bbox"]
        if min(x2 - x1, y2 - y1) * scale < need:
            return False
    return True


class PreviewError(ValueError):
    """预览失败；消息已是可展示的中文，接口层直接 400 返回。"""


def _clamp_edge(raw: Any) -> int:
    """maxEdge 三支语义：缺失/非法 → 1280；`<= 0` → 0（原图不缩放）；其它 → 夹到 [320, 2048]。"""
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return MAX_EDGE_DEFAULT
    # 0/负数 = 显式声明「按原图分辨率输出」，不能被 320 下限或 2048 上限夹住。
    if v <= 0:
        return 0
    return max(MAX_EDGE_MIN, min(MAX_EDGE_MAX, v))


def _uniq(items: List[str]) -> List[str]:
    """去重且保序：同一步可能同时被「非本机」和「未就绪」判定，也只报一次。"""
    out: List[str] = []
    for x in items:
        if x not in out:
            out.append(x)
    return out


def _plan_from_request(
    plan: Any, recipe_id: str | None, params_override: Any
) -> Dict[str, Any]:
    """计划来源：显式 `plan` 优先；否则 `recipeId` + 参数覆盖；都没有走默认第一条配方。

    非法计划的异常（`pipeline.PlanError` 是 `ValueError`）在这里转成可读中文，
    因为 planner/前端传来的宽松 JSON 最常见的问题就是白名单外的算子或空 steps。
    """
    if plan is not None:
        try:
            selected = recipecatalog.plan_from_llm(plan)
        except ValueError as e:
            raise PreviewError(f"计划不可用: {e}") from None
        if not selected.get("steps"):
            raise PreviewError("计划里没有任何可执行的步骤")
        return selected
    try:
        return recipecatalog.apply_overrides((recipe_id or "").strip(), params_override)
    except ValueError as e:
        raise PreviewError(f"配方参数不可用: {e}") from None


def _local_only(plan: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """摘掉非本机算子与重模型算子，返回 `(计划, 被摘 op, warnings)`。

    为什么在服务层而非法路由层做：这属于「预览能跑什么」的业务语义，
    路由层只该转发请求体。云端步必须摘掉——一次拖滑杆 = 一次计费调用。

    重模型步（`op_catalog.json` 的 `preview:false`，如 Real-ESRGAN 超分）也摘掉：
    预览最终只保留长边 1280，先跑 4× 超分再缩回去纯属浪费；24MP 图上 4× 的
    中间图还有 OOM 风险。摘除名单由 catalog 标记驱动，不在这里硬编码算子名。
    """
    kept: List[Dict[str, Any]] = []
    dropped: List[str] = []
    warnings: List[str] = []
    for st in plan.get("steps") or []:
        op = str(st.get("op") or "")
        spec = catalog.op_spec(op) or {}
        if spec.get("backend") != "local":
            label = spec.get("label") or op
            if op not in dropped:
                dropped.append(op)
                warnings.append(
                    f"「{label}」是云端算子，预览只跑本机免费算子，已跳过（正式出片时仍会执行）"
                )
            continue
        if spec.get("preview") is False:
            label = spec.get("label") or op
            if op not in dropped:
                dropped.append(op)
                warnings.append(
                    f"「{label}」是重模型算子，预览已跳过（正式出片时仍会执行）"
                )
            continue
        kept.append(st)
    return {**plan, "steps": kept}, dropped, warnings


def _step_warnings(events: List[Dict[str, Any]]) -> List[str]:
    """把执行器的步骤事件转成用户可读 warning。

    `pipeline.execute_plan` 对单步失败是「回退到该步输入并继续」，不抛错；
    预览若照原样吞掉，用户看到的就是「拖了滑杆但图没变」。这里把它翻译出来。
    """
    out: List[str] = []
    for ev in events:
        if ev.get("status") not in ("failed", "skipped"):
            continue
        label = ev.get("label") or ev.get("op")
        issues = "；".join(str(x) for x in (ev.get("issues") or []) if str(x).strip())
        if ev.get("status") == "skipped" and not issues:
            out.append(f"「{label}」在本机没有实现，预览已跳过该步")
        elif issues:
            out.append(f"「{label}」未生效，预览已跳过该步：{issues}")
        else:
            out.append(f"「{label}」未生效，预览已跳过该步")
    return out


def _fit_long_edge(img: Image.Image, max_edge: int) -> Image.Image:
    """长边缩到 max_edge（只缩不放）：预览放大只会更慢更糊，且不增加信息。

    `max_edge <= 0` = 原图分辨率口径，原样返回（连一次 resize 都不做）。
    """
    if max_edge <= 0:
        return img
    w, h = img.size
    m = max(w, h)
    if m <= max_edge:
        return img
    s = max_edge / float(m)
    size = (max(1, int(round(w * s))), max(1, int(round(h * s))))
    return img.resize(size, Image.LANCZOS)


def _jpeg_data_url(img: Image.Image) -> str:
    """内存 JPEG（quality=88）→ data URL。全程 BytesIO，不落盘。"""
    buf = BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=JPEG_QUALITY)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _file_data_url(path: str) -> str:
    """读缓存里的 JPEG 字节 → data URL（磁盘命中的快路径，不做像素计算）。"""
    with open(path, "rb") as f:
        raw = f.read()
    return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")


def _load_source(path: str, draft_edge: int = 0) -> Image.Image:
    """读原图（EXIF 摆正 + RGB），并把 IO/解码异常转成可读中文。"""
    try:
        if draft_edge > 0:
            with Image.open(path) as source:
                if source.format == "JPEG" and max(source.size) > draft_edge:
                    scale = draft_edge / max(source.size)
                    target = tuple(max(1, round(d * scale)) for d in source.size)
                    source.draft("RGB", target)
                img = ImageOps.exif_transpose(source).convert("RGB")
        else:
            img = read_image(path)
    except FileNotFoundError:
        raise PreviewError(f"照片不存在: {path}") from None
    except Exception as e:  # 损坏文件 / 不支持的编码 / 权限
        raise PreviewError(f"无法读取照片: {e}") from None
    if img.width <= 0 or img.height <= 0:
        raise PreviewError("照片尺寸为 0，无法预览")
    return img


def load_draft(path: str, edge: int = 1024) -> Image.Image:
    """读源图（EXIF 摆正）并按 JPEG draft 缩到长边 `edge` 以内。

    「深度网格」这类只要低分辨率输入的链路走这里，与预览共用同一解码口径；
    读图失败已是可展示中文（`PreviewError` 是 `ValueError` 子类）。
    """
    return _load_source(path, edge if edge and edge > 0 else 0)


def render(
    path: str,
    recipe_id: str | None = None,
    params_override: Dict[str, Any] | None = None,
    plan: Dict[str, Any] | None = None,
    max_edge: int | None = None,
    want_path: bool = False,
    want_lut: bool = False,
    photo_table: Dict[int, str] | None = None,
) -> Dict[str, Any]:
    """同步预览主入口：返回 `{image,width,height,ms,dropped,warnings}`。

    `want_path=True` 时改为「缓存地址」口径：结果写入应用私有缓存并返回 `path`
    （`image` 置 None，额外带 `cached`）；命中缓存则跳过解码与执行直接返回路径。
    默认 False 保持原有 data URL 口径，行为逐字不变。

    编排顺序（本层是唯一的编排点，供接口层直接调用）：
      选计划 → 摘非本机/重模型步 → 摘本机未就绪步 → 单图执行 → 缩边 → 内存 JPEG。

    **执行分辨率按计划分三支（降采样优先）**：
      - 无「绝对像素闸门」算子的计划（调色 / 胶片 / 层次 / 自然饱和度等点运算与
        按短边比例取半径的邻域运算）→ 先把图缩到目标口径（max_edge）再执行，省掉
        大图上多余的逐像素/邻域运算，结果与「全分辨率执行后再缩」观感一致。
      - 含人脸/皮肤类算子的计划（`ABS_PIXEL_OPS` 里的 `FACE_OPS`）→ **先在原图上量一次
        脸宽**：缩到目标口径后每张脸仍过闸门（`FACE_GATE_PX` × 余量）就整条链降采样执行，
        否则保持原分辨率。这些算子的闸门判的是脸宽像素（`facewarp._MIN_PIXELS=120`、
        磨皮 `_MIN_FACE_PX=48`），无条件先缩到 1280 会让原本合格的小脸掉到闸门以下被静默
        跳过 → 「形变/磨皮不起作用」；而对大脸原图（24MP 脸宽 720px → 1280 下 154px）原分辨率
        执行纯属浪费，实测修脸配方 16.5s → 1.2s。
      - 含非人脸的绝对像素闸门算子（`local_upscale` / `upscale`）→ 恒原分辨率。
    三支都只影响内部计算分辨率；对外的输出口径仍由 `max_edge` 决定。
    降采样执行时 `ctx.res_scale` 会下传给算子，让按脸宽取的半径换算回原图口径。

    两种分辨率口径（`max_edge` 只决定**输出缩放**，与上面的执行分辨率无关）：
      - `None` / 缺省 / 非法 → `MAX_EDGE_DEFAULT`(1280)：滑杆级交互口径，快、data URL 小。
      - `<= 0`（前端传 0）→ 不缩放，按原图尺寸输出 JPEG：用户显式要求看清真实细节时用。
        单张 data URL 会到几 MB，**前端必须自己控制触发频率**，别挂在滑杆 input 上。
    """
    t0 = time.perf_counter()
    src_path = str(path or "").strip()
    if not src_path:
        raise PreviewError("缺少照片路径")
    edge = _clamp_edge(max_edge)
    plan_in = _plan_from_request(plan, recipe_id, params_override)
    depth_preview = any(st["op"] in pipeline.DEPTH_OPS for st in plan_in["steps"])
    if depth_preview:
        edge = min(1024, edge or 1024)
    log(
        f"预览开始 path={src_path} recipe={recipe_id or '-'} "
        f"plan={'yes' if plan is not None else 'no'} "
        # maxEdge=0 打日志时写成 full，避免排障时把「原图口径」误读成「宽度 0」
        f"maxEdge={'full' if edge <= 0 else edge}"
    )

    local_plan, dropped, warnings = _local_only(plan_in)

    ready_plan, unready_warnings, unready_ops = recipecatalog.drop_unready(local_plan)
    dropped = _uniq(dropped + list(unready_ops))
    warnings = warnings + list(unready_warnings)

    # 磁盘缓存键只依赖源文件指纹 + 已解析计划 + 口径，可在解码前算好：
    #   - `want_path`（缓存地址口径）与默认 data URL 口径都走同一张磁盘缓存；
    #   - `want_lut` 要返回 LUT 元数据，不落 JPEG 缓存，故不参与。
    use_disk = _DISK_CACHE and not want_lut
    ckey = None
    if want_path or use_disk:
        # 拼图素材表进缓存指纹：托盘换了照片，同一张图 + 同一计划也不能复用旧缓存。
        table_fingerprint = ""
        if photo_table:
            table_fingerprint = hashlib.sha1(
                json.dumps(sorted(photo_table.items()), ensure_ascii=False, default=str).encode("utf-8")
            ).hexdigest()[:16]
        ckey = previewcache.cache_key(src_path, recipe_id, ready_plan, edge, JPEG_QUALITY, extra=table_fingerprint)
    if ckey:
        hit = previewcache.lookup(ckey)
        if hit is not None:
            with Image.open(hit) as _im:
                hw, hh = _im.size
            ms = int((time.perf_counter() - t0) * 1000)
            log(f"预览命中缓存 path={src_path} {hw}x{hh} {ms}ms")
            if want_path:
                return {
                    "image": None,
                    "path": hit,
                    "width": hw,
                    "height": hh,
                    "ms": ms,
                    "dropped": dropped,
                    "warnings": warnings,
                    "cached": True,
                }
            return {
                "image": _file_data_url(hit),
                "width": hw,
                "height": hh,
                "ms": ms,
                "dropped": dropped,
                "warnings": warnings,
                "cached": True,
            }

    # 景深/重打光预览输出长边限制为 1024，和人像组合时仍要按原图检查脸宽。
    # 降采样优先：无人脸/绝对像素闸门算子时先缩到目标口径再执行；
    # 有人脸类算子时**先在原图上量一次脸宽**再决定 —— 脸宽 × 缩放系数仍过闸门就整条链
    # 降采样执行（实测 24MP 人像：修脸配方 16.5s → 1.2s），否则保持原分辨率
    # （见 `_requires_full_res` / `_gates_are_face_only` / `_faces_survive_downscale`）。
    #
    # 解码 / 缩放结果按「源文件指纹 + 长边」缓存（srccache）：同一张图反复拖滑杆时，
    # 每次重解码 24MP 原图（~0.5s）与 LANCZOS 缩图（~0.33s）是纯重复劳动。
    # 缓存命中后 1280 预览单帧可从 ~1.8s 降到 ~0.4s（算子链与查表本身不变）。
    full_res = _requires_full_res(ready_plan, edge)
    draft = depth_preview and not full_res and any(st["op"] in pipeline.DEPTH_OPS for st in ready_plan["steps"])

    def _load() -> Image.Image:
        return _load_source(src_path, edge) if draft else _load_source(src_path)

    src_full: Image.Image | None = None
    # edge<=0（原图口径）本来就该原分辨率执行，不必为了问一句「能不能降采样」白跑一次 24MP 检测
    if full_res and edge > 0 and _gates_are_face_only(ready_plan):
        src_full = srccache.decoded(src_path, _load)
        if _faces_survive_downscale(src_full, edge):
            full_res = False

    res_scale = 1.0
    if full_res:
        exec_src = src_full if src_full is not None else srccache.decoded(src_path, _load)
    else:
        # 已解码过原图时把它交给 fitted 当 loader，省掉一次重复解码（fitted 仍按
        # 「源文件指纹 + 长边」落缓存，下一帧直接命中）。
        loader = (lambda: src_full) if src_full is not None else _load
        exec_src = srccache.fitted(src_path, edge, loader, _fit_long_edge, draft=draft)
        if src_full is not None:
            res_scale = max(exec_src.size) / float(max(src_full.size))

    # GPU 3D-LUT 口径：计划全是点运算（auto_grade / local_vibrance）时，把点运算烘焙成一张
    # N³ LUT，返回「未施加点运算的基线图 + LUT」，由前端 WebGL2 一次纹理采样施加 —— 滑杆
    # 变强度不再需要后端逐帧跑 numpy，也不必建 97³ 稠密表（这一步才是 CPU 预览的大头）。
    # 含邻域/模型/颗粒的混合计划 lut_eligible=False，继续走下面的正常渲染路径（语义不变）。
    if want_lut and lutexport.lut_eligible(ready_plan):
        flat, n, meta = lutexport.build_point_lut(ready_plan, exec_src)
        base_url = _jpeg_data_url(exec_src)
        ms = int((time.perf_counter() - t0) * 1000)
        log(
            f"预览LUT path={src_path} {exec_src.width}x{exec_src.height} n={n} "
            f"ops={','.join(meta['ops'])} {ms}ms"
        )
        return {
            "image": base_url,
            "width": exec_src.width,
            "height": exec_src.height,
            "ms": ms,
            "dropped": dropped,
            "warnings": warnings,
            "lut": lutexport.encode_lut(True, flat),
            "lutSize": n,
            "lutEligible": True,
        }

    events: List[Dict[str, Any]] = []
    # providers=None：本机算子不读它；万一漏进云端步，会立刻抛「未配置 provider」而不是真的计费。
    # log_tag=None：拖滑杆的同步预览，每步打日志就是日志洪水，显式关掉。
    # ctx.res_scale：降采样执行时告诉人脸算子「当前图是原图的几分之几」，让按脸宽取的
    # 半径换算回原图口径（否则预览的磨皮/祛痘相对力度会比正式出片强，见 ops_local.smooth_image）。
    ctx = RunContext(res_scale=res_scale) if res_scale != 1.0 else RunContext()
    # 预览也要带原图路径：链条里的「加边框」靠它读 EXIF，否则预览里是空文字、
    # 出片却是真参数（两套结果）。source_path 不参与渲染参数夹取。
    # photo_table（FEAT-274）：拼图步的托盘素材表，预览与出片同一份口径。
    # preview_max_edge：让「加边框/拼图」把成品画布直接压到预览口径（1280），
    # 不再 3000² 合成后再缩、也不再按 3000 解码整张工作集原图（拼图提速关键）。
    ctx = replace(
        ctx,
        source_path=src_path,
        photo_table=photo_table or None,
        preview_max_edge=edge if edge and edge > 0 else 0,
    )
    try:
        out = pipeline.execute_plan(exec_src, ready_plan, None, on_step=events.append, ctx=ctx, log_tag=None)
    except RuntimeError as exc:
        raise PreviewError(str(exc)) from exc
    warnings = warnings + _step_warnings(events)

    # 降采样分支下 exec_src 已是目标口径，输出就是最终尺寸，无需再缩一次。
    # 例外：计划里有改画布尺寸的算子（加边框）→ 输出肯定超出目标口径，必须再缩一次。
    resizes = any(str(st.get("op") or "") in RESIZE_OPS for st in (ready_plan.get("steps") or []))
    fitted = _fit_long_edge(out, edge) if (full_res or resizes) else out
    if fitted.width <= 0 or fitted.height <= 0:
        raise PreviewError("预览尺寸为 0，无法输出")

    out_path = None
    image_url = None
    if want_path:
        out_path = previewcache.store(fitted, ckey, quality=JPEG_QUALITY)
    elif use_disk:
        # 默认口径也落盘做跨进程 memo：写一次、读一次字节拼 data URL（只编码一次）。
        out_path = previewcache.store(fitted, ckey, quality=JPEG_QUALITY)
        image_url = _file_data_url(out_path)
    else:
        image_url = _jpeg_data_url(fitted)

    ms = int((time.perf_counter() - t0) * 1000)
    log(
        f"预览完成 path={src_path} {fitted.width}x{fitted.height} {ms}ms "
        f"steps={len(ready_plan.get('steps') or [])} dropped={dropped or '-'} "
        f"warnings={len(warnings)} "
        f"bytes={len(image_url) if image_url else (os.path.getsize(out_path) if out_path else 0)}"
    )
    result = {
        "image": image_url,
        "width": fitted.width,
        "height": fitted.height,
        "ms": ms,
        "dropped": dropped,
        "warnings": warnings,
    }
    if want_path:
        result["path"] = out_path
        result["cached"] = False
    if want_lut:
        # 请求了 LUT 但计划不是纯点运算 → 已按完整成片返回；显式告知前端「本次不能走 GPU」。
        result["lutEligible"] = False
    return result


__all__ = [
    "PreviewError",
    "render",
    "MAX_EDGE_DEFAULT",
    "MAX_EDGE_MIN",
    "MAX_EDGE_MAX",
    "JPEG_QUALITY",
]
