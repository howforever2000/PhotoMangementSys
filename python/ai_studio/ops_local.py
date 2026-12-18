"""本地原子算子：单图原语 + `fn(img, params, providers)` 形态包装（FEAT-168）。

分层职责：
  - 本模块只处理「一张 PIL.Image」，**不含**读盘 / 落盘 / 进度 / 取消 / 作业编排；
  - `grade_image` / `reshape_image` / `smooth_image` 是 workflows 与 OPS 共用的单图原语，
    避免同一套算法在「单步工具」和「配方链路」里各写一份、参数逐渐漂移；
  - `OPS_LOCAL` 由 `ops.resolve()` 并入总表，`pipeline.execute_plan` 不感知算子在哪。

复用说明：图像处理算法本身全部来自既有纯函数模块（`autograde` / `facewarp` /
`landmark` / `faceparse` / `skinretouch`），本文件只做「PIL.Image 适配 + 多脸循环」。
"""
from __future__ import annotations

import hashlib
import os
from collections import OrderedDict
from dataclasses import dataclass
from functools import cached_property
from typing import Any, Callable, Dict, Optional, Sequence

import numpy as np
from PIL import Image

from . import (
    autograde,
    blemish,
    clarity,
    colortransfer,
    eyebright,
    faceparse,
    facewarp,
    frame_render,
    hairlength,
    landmark,
    localmodels,
    refgrade,
    relight,
    skinretouch,
    skintone,
)
from .renderopts import EMPTY as EMPTY_CTX, RunContext

Warn = Optional[Callable[[str], None]]

# 与 workflows/local_beauty.py 原有口径一致：检测框外扩比例 / 过小脸阈值
_CONTEXT_MARGIN = 0.30
_MIN_FACE_PX = 48

# 参考图分析用的长边（与 workflows/color_transfer.py 的 _REF_LONG_EDGE 同口径）
_REF_LONG_EDGE = 1024

# 性别侧重的瘦脸比例（FEAT-210）：用户口径「男生默认 10%、女生 15%」→ 男 = 女 × 2/3。
# 大眼不区分性别（两档都是 20%）。
MALE_SLIM_RATIO = 2.0 / 3.0

# 发长判定结果的记忆表（脸框指纹 → 是否长发）：工作台调参时同一张脸反复请求，
# 命中即省掉一次 BiSeNet 解析（~120ms/脸）。有界 LRU，键含图尺寸与脸框内容哈希。
_HAIR_CACHE: "OrderedDict[tuple, bool]" = OrderedDict()
_HAIR_CACHE_MAX = 128


@dataclass
class FaceAnalysis:
    """一张脸的分析结果（FEAT-208 起的跨算子共享单元）。

    `cls_map` 是 BiSeNet 的 19 类类别图（uint8，1B/px）；两种掩码按需派生并缓存：
      - `mask`（`faceparse.skin_mask`）：磨皮作用区与**锚点统计**口径；
      - `tone_mask`（`faceparse.tone_mask`）：肤色校正作用区，比 `mask` 多含鼻部
        （FEAT-223：鼻头不在 `mask` 里，调色推红后无法拉回）。
    存类别图而不是直接存浮点掩码：类别图 1B/px，比一份 float32 掩码省 3/4 内存，
    两张掩码各自派生后也不会同时驻留（磨皮只要皮肤、色调只要肤色区）。

    `long_hair` 是发长判定（`hairlength`，零新增模型），供肤色保真的性别侧重使用。
    判不出长发时为 False —— 按男性侧重档（去嫩红）处理，这是刻意的宽松失败模式。
    """

    bbox: tuple[int, int, int, int]
    box: tuple[int, int, int, int]
    cls_map: np.ndarray
    long_hair: bool = False

    @cached_property
    def mask(self) -> np.ndarray:
        """磨皮 / 锚点统计用的皮肤权重（不含鼻部）。"""
        return faceparse.skin_mask(self.cls_map)

    @cached_property
    def tone_mask(self) -> np.ndarray:
        """肤色校正用的皮肤权重（含鼻部）。"""
        return faceparse.tone_mask(self.cls_map)


def _emit(warn: Warn, text: str) -> None:
    if warn is not None:
        warn(text)


def grade_image(
    img: Image.Image,
    style: str = "natural",
    strength: float = 1.0,
) -> tuple[Image.Image, Any, Any]:
    """自适应调色：统计 → 逐图 LUT → 查表。返回 (成片, GradeStats, (lut, n))。

    独立自然饱和度微调由 `local_vibrance` 算子承担（FEAT-206），
    调色算子自身不再带 vibrance 参数。
    """
    arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
    graded, stats, lut = autograde.grade(arr, style=style, strength=strength)
    return Image.fromarray(graded), stats, lut


def reshape_image(
    img: Image.Image,
    slim: float = 0.15,
    eyes: float = 0.20,
    eye_bright: float = 0.10,
    warn: Warn = None,
    stats: Optional[dict] = None,
    auto_gender: bool = True,
    nose: float = 0.0,
) -> Image.Image:
    """68 点关键点驱动的瘦脸 + 大眼 + 眼睛提亮 + 鼻翼收窄。单脸失败只跳过该脸，不抛。

    性别侧重（FEAT-210）：`auto_gender` 打开时逐脸按发长收敛瘦脸强度
    （男性 = 女性档 × `MALE_SLIM_RATIO`，用户口径 15% → 10%）；大眼两档相同，
    眼睛提亮也不分性别。判不出/解析模型未就绪 → 按用户给的值，不做收敛。
    鼻翼收窄与其它两项一起在同一张位移场上叠加液化，同样**不按性别收敛**
    （鼻翼宽窄与性别侧重的那套「去男性化过火」口径无关）。

    顺序：**先提亮眼睛、再液化** —— 液化是对同一张图重采样，提亮结果跟着眼睛走，
    掩码与像素始终对得上（反过来会用到已过时的 68 点，眼睑边缘漏色）。
    """
    if slim <= 1e-3 and eyes <= 1e-3 and eye_bright <= 1e-3 and nose <= 1e-3:
        return img                     # 三项都为 0 = 不处理，连检测都不必跑
    try:
        faces = localmodels.detect_faces(img)
    except Exception as e:  # noqa: BLE001
        _emit(warn, f"人脸检测失败，已跳过形变（{e}）")
        return img
    if not faces:
        _emit(warn, "未检测到人脸，形变步骤原样通过")
        return img

    result = img
    touched = 0
    for face in faces:
        try:
            points, confidence = landmark.detect_68(result, face["bbox"], face.get("kps"))
            if points is None:
                _emit(warn, f"有脸过小（<{landmark.MIN_FACE_PX}px），已跳过该脸")
                continue
            if confidence < landmark.MIN_CONFIDENCE:
                _emit(warn, f"关键点置信度偏低（{confidence:.2f}），已跳过该脸")
                continue
            slim_face = slim
            if auto_gender:
                slim_face = slim_for_gender(slim, long_hair_hint(result, face["bbox"], warn))
            if eye_bright > 1e-3:
                result = eyebright.brighten_eyes(result, points, eye_bright)
            result = facewarp.reshape(
                result, points, slim=slim_face, eyes=eyes, nose=nose
            )
            touched += 1
        except Exception as e:  # noqa: BLE001
            _emit(warn, f"形变失败，该脸已跳过（{e}）")
    if stats is not None:
        stats["faces"] = stats.get("faces", 0) + touched
    return result


def slim_for_gender(slim: float, long_hair: bool | None) -> float:
    """性别侧重的瘦脸强度：长发（女性）用原值，非长发（男性）×2/3，未知不收敛。

    `None` = 无法判定（解析模型未就绪 / 解析失败）→ 用用户给的值，不悄悄按男性打折。
    """
    if long_hair is None:
        return slim
    return slim if long_hair else slim * MALE_SLIM_RATIO


def long_hair_hint(
    img: Image.Image, bbox: tuple[int, int, int, int], warn: Warn = None
) -> bool | None:
    """单脸发长（性别侧重）：只跑一次 BiSeNet 解析，复用调用方已有的检测框。

    返回 None 表示「无法判定」：解析模型未就绪（形变的唯一硬依赖是 det+68 点，
    不该因为缺 BiSeNet 就报错）或解析抛异常。宁可不动，也不要按错误的性别打折。

    带一个按「脸框指纹」的记忆表：工作台调参时同一张脸会被反复请求，指纹不变就
    直接命中，省掉每次 ~120ms 的解析（指纹 = 图尺寸 + 检测框 + 脸框 8×8 灰度哈希，
    照片被改动则指纹变化，不会读到旧结论）。
    """
    if not faceparse.ready():
        return None
    key = _face_key(img, bbox)
    if key is not None:
        hit = _HAIR_CACHE.get(key)
        if hit is not None:
            _HAIR_CACHE.move_to_end(key)
            return hit
    box = _context_box(bbox, img.width, img.height, _CONTEXT_MARGIN)
    if box is None:
        return None
    try:
        cls_map = faceparse.predict(img.crop(box))
    except Exception as e:  # noqa: BLE001
        _emit(warn, f"人脸解析失败，性别侧重已跳过（{e}）")
        return None
    verdict = _long_hair_of(cls_map, bbox, box)
    if key is not None:
        _HAIR_CACHE[key] = verdict
        if len(_HAIR_CACHE) > _HAIR_CACHE_MAX:
            _HAIR_CACHE.popitem(last=False)
    return verdict


def _face_key(
    img: Image.Image, bbox: tuple[int, int, int, int]
) -> tuple | None:
    """脸框指纹（发长判定的缓存键）。裁剪退化时返回 None（不缓存，照常解析）。"""
    x1, y1, x2, y2 = (int(round(v)) for v in bbox)
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(img.width, x2), min(img.height, y2)
    if x2 - x1 < 8 or y2 - y1 < 8:
        return None
    thumb = img.crop((x1, y1, x2, y2)).convert("L").resize((8, 8))
    digest = hashlib.blake2b(thumb.tobytes(), digest_size=8).digest()
    return (img.size, (x1, y1, x2, y2), digest)


def _long_hair_of(cls_map: np.ndarray, bbox, box) -> bool:
    """由解析类别图判发长（`hairlength` 的入口，两处共用同一口径）。"""
    return hairlength.looks_long_hair(cls_map == faceparse.IDX["hair"], bbox, box)


def _context_box(bbox, width: int, height: int, margin: float):
    x1, y1, x2, y2 = bbox
    bw, bh = x2 - x1, y2 - y1
    if bw <= 0 or bh <= 0:
        return None
    mx, my = int(bw * margin), int(bh * margin)
    bx1, by1 = max(0, int(x1) - mx), max(0, int(y1) - my)
    bx2, by2 = min(width, int(x2) + mx), min(height, int(y2) + my)
    if bx2 - bx1 < _MIN_FACE_PX or by2 - by1 < _MIN_FACE_PX:
        return None
    return bx1, by1, bx2, by2


def _analyze_faces(img: Image.Image, warn: Warn, purpose: str) -> list[FaceAnalysis]:
    """SCRFD 检测 + BiSeNet 解析，逐脸收集类别图与发长：list[FaceAnalysis]。

    磨皮与肤色校正共用（FEAT-208）：同一条链里模型只跑一次，后到的算子
    从 ctx.scratch 复用先到的结果，不再重复推理；两种掩码各自按需派生（FEAT-223）。
    """
    try:
        faces = localmodels.detect_faces(img)
    except Exception as e:  # noqa: BLE001
        _emit(warn, f"人脸检测失败，已跳过{purpose}（{e}）")
        return []
    usable = [
        f for f in faces
        if min(f["bbox"][2] - f["bbox"][0], f["bbox"][3] - f["bbox"][1]) >= _MIN_FACE_PX
    ]
    if not usable:
        _emit(warn, f"未检测到可用人脸，{purpose}步骤原样通过")
        return []
    out: list[FaceAnalysis] = []
    for f in usable:
        bbox = tuple(f["bbox"])
        box = _context_box(bbox, img.width, img.height, _CONTEXT_MARGIN)
        if box is None:
            continue
        x1, y1, x2, y2 = box
        try:
            cls_map = faceparse.predict(img.crop(box))
        except Exception as e:  # noqa: BLE001
            _emit(warn, f"人脸解析失败，该脸已跳过（{e}）")
            continue
        if not np.isin(cls_map, faceparse.SKIN_CLASSES).any():
            continue
        out.append(
            FaceAnalysis(
                bbox=bbox,
                box=box,
                cls_map=cls_map,
                long_hair=_long_hair_of(cls_map, bbox, box),
            )
        )
    return out


def smooth_image(
    img: Image.Image,
    strength: float = 0.45,
    texture: float = 0.55,
    warn: Warn = None,
    stats: Optional[dict] = None,
    scratch: Optional[dict] = None,
    res_scale: float = 1.0,
) -> Image.Image:
    """分区磨皮：SCRFD → BiSeNet → 只压皮肤高频 → 带 alpha 羽化贴回。

    默认含祛痘去红印（`blemish.retouch_blemishes`）：斑块在磨皮之前先按「局部均值
    偏移」修掉，因此不必为祛痘单独加一个滑条（用户口径：默认就做）。

    `scratch` 给出时（配方链路）：把本次人脸分析写进去，紧随其后的肤色保真
    直接复用同一份掩码 —— 磨皮只改皮肤像素的纹理不改几何，掩码对磨皮输出
    依然对得上，肤色算子不必再跑一次检测+解析。

    `res_scale`（缺省 1.0 = 不换算）：本次执行图相对原图的缩放比。预览降采样执行时
    传 <1，让按脸宽取的半径换算回原图口径 —— 见 `renderopts.RunContext.res_scale`。
    """
    analysis = _analyze_faces(img, warn, "磨皮")
    if scratch is not None:
        scratch["face_analysis"] = analysis
    if not analysis:
        return img

    scale = float(res_scale) if res_scale and float(res_scale) > 0 else 1.0
    arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
    result = arr
    touched = 0
    for face in analysis:
        x1, y1, x2, y2 = face.box
        # 半径挂钩脸宽（不是图幅）：高分辨率原图不再被过度抹平
        face_w = face.bbox[2] - face.bbox[0]
        # 两个 radius_for_face 都带**绝对像素夹取**（2~8px / 6~28px），直接拿降采样后的
        # 脸宽算会改变相对力度（24MP 脸宽 720px：原图占比 1.1% → 1280 下 2.0%），预览会
        # 比正式出片磨得更狠。先换算回原图脸宽取半径，再乘回缩放比。scale=1 时逐字等价。
        face_w_src = face_w / scale
        r = skinretouch.radius_for_face(face_w_src) * scale
        # 祛痘半径走自己的口径（6~28px），与磨皮半径解耦：两者判的是不同尺度的内容
        br = blemish.blemish_radius_for_face(face_w_src) * scale
        patch = skinretouch.smooth_skin(
            arr[y1:y2, x1:x2],
            face.mask,
            strength=strength,
            radius=r,
            keep_texture=texture,
            blemish_radius=br,
        )
        result = skinretouch.paste_region(
            result, patch, face.box, skinretouch._feather(face.mask, max(1, int(round(r))))
        )
        touched += 1
    if stats is not None:
        stats["faces"] = stats.get("faces", 0) + touched
    return Image.fromarray(result)


# ---------------- OPS 形态包装（签名与 ops.py 既有算子一致） ----------------


def _auto_grade_clarity(params: Dict[str, Any]) -> float:
    """「光晕」（clarity 频域光影增强）基准强度：0 = 不启用，缺省 0.10（=10%）。

    非法值按不启用处理、越界按边界夹；与批量「智能调色」工作流
    `workflows/auto_grade.py::_clarity_base` 同一口径（两边不能漂）。
    """
    raw = params.get("clarity", 0.10)
    if raw is None or raw is False:
        return 0.10
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return 0.0
    if not np.isfinite(v):
        return 0.0
    return float(min(1.0, max(0.0, v)))


def op_auto_grade(
    img: Image.Image, params: Dict[str, Any], providers: Any, ctx: RunContext = EMPTY_CTX
) -> Image.Image:
    """自适应调色 = 光晕（clarity 频域光影增强）+ 原本的调色。

    `clarity`（前端滑杆「光晕」，0~1，缺省 0.1 = 10%）：0 = 不启用，产物与旧版逐字节
    一致；>0 时先按本图中频层次自适应强度做一次 `clarity.apply_clarity`（滑杆→强度带
    感知增益 `clarity.slider_strength`），再做调色（先光晕后调色，调色统计取自提过
    光晕的图）；同一个生效强度还作为 `glow` 传给调色 → 高光侧额外点亮（光晕的
    高光分量，逐色运算、可烘进 LUT）。
    """
    style = str(params.get("style", "natural"))
    strength = float(params.get("strength", 1.0))
    base = _auto_grade_clarity(params)
    # 直接走数组口径（不经 PIL↔numpy 往返）：旧写法把「图→数组（1600万像素 ×2）
    # →图→再转数组」的拷贝做了两遍，24MP 上白白多花 ~120ms。
    if img.mode != "RGB":
        img = img.convert("RGB")
    arr = np.asarray(img, dtype=np.uint8)
    final = 0.0
    if base > 0.0:
        final, _ratio = clarity.auto_strength(arr, clarity.slider_strength(base))
        final = round(final, 4)
        if final > 0.0:
            arr = clarity.apply_clarity(arr, final)
    graded, _stats, _lut = autograde.grade(
        arr, style=style, strength=strength, glow=final
    )
    return Image.fromarray(graded)


def op_face_reshape(
    img: Image.Image, params: Dict[str, Any], providers: Any, ctx: RunContext = EMPTY_CTX
) -> Image.Image:
    # 形变移动了像素：磨皮算过的掩码与本图不再对齐，必须作废（FEAT-208）。
    # 但不置 geometry_dirty —— 局部液化后掩码仍能标回原图取锚点（实测 ≤0.52°）。
    ctx.drop_face_analysis()
    return reshape_image(
        img,
        float(params.get("slim", 0.15)),
        float(params.get("eyes", 0.20)),
        float(params.get("eye_bright", 0.10)),
        auto_gender=True,
        nose=float(params.get("nose", 0.0)),
    )


def op_skin_smooth(
    img: Image.Image, params: Dict[str, Any], providers: Any, ctx: RunContext = EMPTY_CTX
) -> Image.Image:
    # 默认上下文（直接调用算子）没有跨步通道：不往模块级单例 EMPTY 里写分析结果
    scratch = None if ctx is EMPTY_CTX else getattr(ctx, "scratch", None)
    return smooth_image(
        img,
        float(params.get("strength", 0.45)),
        float(params.get("texture", 0.55)),
        scratch=scratch,
        # 预览降采样执行时按原图口径取半径（缺省 1.0 = 不换算，见 RunContext.res_scale）
        res_scale=float(getattr(ctx, "res_scale", 1.0) or 1.0),
    )


# 参考图迁移产物的批量复用表（键含 mtime/size，改图即失效）：链条批量执行时
# 同一批参考图逐图重算 Lab 统计是纯浪费。有界 LRU，模式与 _HAIR_CACHE 一致。
_REF_CACHE: "OrderedDict[tuple, object]" = OrderedDict()
_REF_CACHE_MAX = 16


def _split_ref_paths(raw: str) -> list[str]:
    """链条步参数是标量，多张参考图用 `|` 拼接（Windows 文件名不允许 `|`，无歧义）。"""
    seen, uniq = set(), []
    for part in raw.split("|"):
        p = part.strip()
        if p and p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def _fit_ref_image(img: Image.Image) -> np.ndarray:
    """参考图降到长边 `_REF_LONG_EDGE` 再转数组（与 workflows/color_transfer.py 同口径）。"""
    w, h = img.size
    m = max(w, h)
    if m > _REF_LONG_EDGE:
        s = _REF_LONG_EDGE / float(m)
        img = img.resize((max(1, int(round(w * s))), max(1, int(round(h * s)))), Image.LANCZOS)
    return np.asarray(img, dtype=np.uint8)


def _ref_artifact(paths: list[str], method: str):
    """取参考图迁移产物（LRU 缓存）。

    adaptive → `RefProfile`（三层解耦，FEAT-219）；reinhard → 合并 Lab 统计；
    histogram → 逐通道已排序像素列。单张参考图时 `merge_reference_stats` 直取该图统计，
    行为与旧版逐像素传图完全一致。
    """
    key = (method, tuple((p, os.stat(p).st_mtime_ns, os.stat(p).st_size) for p in paths))
    hit = _REF_CACHE.get(key)
    if hit is not None:
        _REF_CACHE.move_to_end(key)
        return hit
    arrs = [_fit_ref_image(Image.open(p).convert("RGB")) for p in paths]
    if method == "adaptive":
        artifact = refgrade.build_profile(arrs)
    elif method == "histogram":
        artifact = colortransfer.histogram_ref_sorted(arrs)
    else:
        artifact = colortransfer.merge_reference_stats(
            [colortransfer.reference_stats(a) for a in arrs]
        )
    while len(_REF_CACHE) >= _REF_CACHE_MAX:
        _REF_CACHE.popitem(last=False)
    _REF_CACHE[key] = artifact
    return artifact


def _as_bool(v, default: bool = False) -> bool:
    if isinstance(v, bool):
        return v
    if v is None:
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def op_color_transfer(
    img: Image.Image, params: Dict[str, Any], providers: Any, ctx: RunContext = EMPTY_CTX
) -> Image.Image:
    """参考图调色：按参考图迁移色调 / 影调（adaptive / Reinhard / 直方图），支持多张参考图。

    参考图以**路径参数**进链（`reference_path`）：链条的每步只能带标量参数，
    塞不下一张图，所以步骤参数里存路径（多张用 `|` 拼接）、执行时在此处解码。
    参考图只取统计量，降到长边 1024 再转 Lab（与 `workflows/color_transfer.py`
    同一口径，24MP 全量转 Lab 要 2145ms，1MP 只要 24ms，统计量与分辨率无关）。
    方法默认 adaptive（FEAT-220：界面只保留智能分层，旧值仍可显式传入走旧算法）。
    旧参数 `l_weight` 只对 reinhard 生效；adaptive 用 `tone_weight` / `chroma_weight`
    与两个开关（`keep_exposure` / `protect_skin`），FEAT-219。
    """
    paths = _split_ref_paths(str(params.get("reference_path", "") or ""))
    if not paths:
        raise ValueError("未选择参考图（展开这一步，在「参考图」里选择一张图片）")
    missing = [p for p in paths if not os.path.isfile(p)]
    if missing:
        raise FileNotFoundError(f"参考图不存在: {missing[0]}")
    if len(paths) > 10:
        raise ValueError(f"参考图最多 10 张（当前 {len(paths)} 张），请删掉一些后再试")

    method = str(params.get("method", "adaptive"))
    strength = max(0.0, min(1.0, float(params.get("strength", 1.0))))
    l_weight = max(0.0, min(1.0, float(params.get("l_weight", 1.0))))
    arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
    if method == "adaptive":
        tone_weight = max(0.0, min(1.0, float(params.get("tone_weight", 0.85))))
        chroma_weight = max(0.0, min(1.0, float(params.get("chroma_weight", 1.0))))
        keep_exposure = _as_bool(params.get("keep_exposure", True), True)
        protect_skin = _as_bool(params.get("protect_skin", False), False)
        out, _, _ = refgrade.transfer(
            arr, _ref_artifact(paths, "adaptive"), strength=strength,
            tone_weight=tone_weight, chroma_weight=chroma_weight,
            keep_exposure=keep_exposure, protect_skin=protect_skin,
        )
    elif method == "histogram":
        out = colortransfer.histogram_match_sorted(arr, _ref_artifact(paths, "histogram"), strength=strength)
    else:
        out = colortransfer.reinhard_transfer_stats(arr, _ref_artifact(paths, "reinhard"), l_weight=l_weight, strength=strength)
    return Image.fromarray(out)




def op_local_vibrance(
    img: Image.Image, params: Dict[str, Any], providers: Any, ctx: RunContext = EMPTY_CTX
) -> Image.Image:
    """独立色彩浓度（FEAT-206）：整体饱和度 + 自然饱和度，都是双向，0 = 原样通过。

    见 `autograde.chroma_adjust`。两个旋钮的分工：
      saturation  整体缩放彩度，淡色艳色一起动（「更浓 / 更淡」）
      vibrance    按当前彩度给权重，只提淡色、艳色不动（「更通透」）
    """
    saturation = float(params.get("saturation", 0.0) or 0.0)
    vibrance = float(params.get("vibrance", 0.0) or 0.0)
    if abs(saturation) < 1e-3 and abs(vibrance) < 1e-3:
        return img
    arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
    return Image.fromarray(autograde.chroma_adjust(arr, saturation, vibrance))

def op_local_clarity(
    img: Image.Image, params: Dict[str, Any], providers: Any, ctx: RunContext = EMPTY_CTX
) -> Image.Image:
    """局部层次（清晰度）：多尺度局部对比，带暗部/高光/肤色保护。见 `clarity`。

    0 = 原样通过（不做任何数组拷贝）。参数只有 `clarity` 一个强度：半径、两个细节带的
    权重、肤色压制比例全部是后端常量 —— 属于「风味细节不交给前端调」的同一口径。
    """
    strength = float(params.get("clarity", 0.5) or 0.0)
    if strength <= 1e-3:
        return img
    arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
    return Image.fromarray(clarity.apply_clarity(arr, strength))


def _pair_faces(
    faces_cur: list[FaceAnalysis], faces_src: list[FaceAnalysis]
) -> list[tuple[FaceAnalysis, FaceAnalysis]]:
    """当前图与原图的脸配对：**一律按框中心最近邻贪心**，落单的跳过。

    为什么不按检测序号 zip：SCRFD 的输出顺序会随图像内容变化（形变/调色后都可能重排），
    数量相等时按序号配也可能把两张脸配错 —— 实测强形变下两次锚点差到 ΔC≈4。
    几何一致的同尺寸链路根本走不到这里（肤色锚点直接复用掩码），这里只服务
    「整幅重绘后再肤色」这类需要跨图配对的场景。
    """
    def _center(face: FaceAnalysis) -> tuple[float, float]:
        x1, y1, x2, y2 = face.box
        return ((x1 + x2) * 0.5, (y1 + y2) * 0.5)

    used: set[int] = set()
    out: list[tuple[FaceAnalysis, FaceAnalysis]] = []
    for f in faces_cur:
        cx, cy = _center(f)
        best, best_d = None, None
        for j, g in enumerate(faces_src):
            if j in used:
                continue
            gx, gy = _center(g)
            d = (cx - gx) ** 2 + (cy - gy) ** 2
            if best_d is None or d < best_d:
                best, best_d = j, d
        if best is None:
            break
        used.add(best)
        out.append((f, faces_src[best]))
    return out


def _can_reuse_anchor_masks(
    img: Image.Image, source: Image.Image | None, source_aligned: bool
) -> bool:
    """原图锚点能否直接复用本图的人脸掩码：几何一致 + 同尺寸。

    实测（2026-11-22，3 张 12MP 人像、每人 2 脸）：几何一致时复用掩码取锚点，相对
    「在原图上重新检测」的偏差 Δh ≤0.11°、ΔC ≤0.10、Δcheek_a ≤0.21；连形变后
    （slim=0.8）也只有 Δh ≤0.52°、ΔC ≤0.45、Δcheek_a ≤0.54 —— 可忽略，却省掉一次
    SCRFD + 每脸一次 BiSeNet（2 脸实测 ~375ms/张，占肤色步的 65%）。
    只有整幅重绘/缩放（`mark_geometry_changed`）或尺寸不同才必须回退重分析。

    另外：复用掩码还顺带绕开了「原图重新检测后按序号配对」的隐患 —— 强形变会改变
    SCRFD 的检测顺序，序号 zip 可能把两张脸配错（实测两次锚点差到 ΔC≈4）；复用同一份
    掩码时根本没有配对这一步。
    """
    return source is not None and source_aligned and source.size == img.size


def skin_tone_image(
    img: Image.Image,
    params: Dict[str, Any],
    source: Image.Image | None = None,
    faces_cur: Optional[list[FaceAnalysis]] = None,
    faces_src: Optional[list[FaceAnalysis]] = None,
    source_aligned: bool = True,
    warn: Warn = None,
    stats: Optional[dict] = None,
) -> Image.Image:
    """分区肤色保真（FEAT-208/209）：皮肤掩码内把色度朝原图锚点拉回，再叠加偏置。

    `faces_cur` / `faces_src`：已分析好的 `FaceAnalysis` 列表。
    复用纪律：磨皮刚跑过的分析直接传入（几何未变掩码对得上），不重复推理；
    没有就现算。`source` 缺省 → 锚点退化为当前图（还原项归零，只剩偏置）。

    `source_aligned`（FEAT-209）：本图与 `source` 的几何是否一致。一致且同尺寸时
    原图锚点**复用本图的掩码**，不再对原图重跑检测/解析；改过几何（形变/超分/缩放）
    才回退到原图重新分析。

    性别侧重（FEAT-209）：逐脸按发长取 `skintone.for_gender` —— 长发用用户档位
    （更白更嫩红），其余只还原原肤色 + 轻提亮。判错只会让妆感变淡，不会毁片。
    """
    p = skintone.SkinParams.from_raw(params)
    if p.is_noop():
        return img
    if faces_cur is None:
        faces_cur = _analyze_faces(img, warn, "肤色校正")
    if not faces_cur:
        return img
    if faces_src is None:
        if _can_reuse_anchor_masks(img, source, source_aligned):
            faces_src = faces_cur
        elif source is not None:
            faces_src = _analyze_faces(source, None, "肤色锚点")
        else:
            faces_src = faces_cur
    if not faces_src:
        faces_src = faces_cur

    # 锚点像素：复用掩码时几何一致 → 取原图；锚点来自原图自己的分析 → 取原图；
    # 都没有（source 缺省）→ 退化为当前图。
    if faces_src is faces_cur:
        src_img = source if (source is not None and source.size == img.size) else img
    else:
        src_img = source if source is not None else img

    arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
    src_arr = arr if src_img is img else np.asarray(src_img.convert("RGB"), dtype=np.uint8)
    result = arr
    touched = 0
    for face, s_face in _pair_faces(faces_cur, faces_src):
        # 作用区含鼻部（tone_mask），锚点统计仍只用纯皮肤（mask）—— 鼻头本来就比
        # 脸颊红一点，把它算进基准会把「基准」一起拉红，等于没校正（FEAT-223）。
        tone = face.tone_mask
        cheek = skintone.cheek_region(tone.shape)
        s_cheek = skintone.cheek_region(s_face.tone_mask.shape)
        x1, y1, x2, y2 = s_face.box
        anchor = skintone.anchor_from_pixels(
            src_arr[y1:y2, x1:x2], s_face.mask, s_cheek
        )
        x1, y1, x2, y2 = face.box
        patch = skintone.correct_region(
            arr[y1:y2, x1:x2],
            tone,
            cheek,
            anchor,
            skintone.for_gender(p, face.long_hair),
        )
        result = skinretouch.paste_region(
            result, patch, face.box, skinretouch._feather(tone, skintone.FEATHER_RADIUS)
        )
        touched += 1
    if stats is not None:
        stats["faces"] = stats.get("faces", 0) + touched
    return Image.fromarray(result)


def op_skin_tone(
    img: Image.Image, params: Dict[str, Any], providers: Any, ctx: RunContext = EMPTY_CTX
) -> Image.Image:
    """肤色保真算子：原图锚点取自 ctx.source；人脸分析优先复用 ctx.scratch
    里磨皮留下的结果（消费即取走，几何算子会提前作废它）。"""
    scratch = getattr(ctx, "scratch", None)
    faces_cur = None
    if scratch:
        faces_cur = scratch.pop("face_analysis", None)
    return skin_tone_image(
        img,
        params,
        source=getattr(ctx, "source", None),
        faces_cur=faces_cur,
        source_aligned=not getattr(ctx, "geometry_dirty", False),
    )


def relight_image(
    img: Image.Image,
    params: Dict[str, Any],
    faces: Sequence["FaceAnalysis"],
    warn: Warn = None,
) -> Image.Image:
    """人脸打光原语（FEAT-210）：方向光增益场贴回，分析复用调用方给的 FaceAnalysis。

    params：strength ∈ [0,1]（≤0.001 视为关闭）、direction ∈ relight.DIRECTIONS
    或 "auto"、temp ∈ [-1,1]（正暖负冷）。任一张脸没有可用皮肤区 → 该脸原样跳过。
    """
    strength = float(np.clip(float(params.get("strength", 0.0) or 0.0), 0.0, 1.0))
    direction = str(params.get("direction", "auto") or "auto").strip().lower()
    temp = float(np.clip(float(params.get("temp", 0.0) or 0.0), -1.0, 1.0))
    if strength <= 1e-3 or not faces:
        return img

    arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
    result = arr.copy()

    # 方向：显式档位逐脸同向；auto 按每张脸的明暗梯度估计、再按脸面积加权统一
    # （照片里光只有一个方向 —— 探针 v4 教训：逐脸各自动各的，多人脸会各亮各的）
    dirs: list[tuple[float, float]] = []
    weights: list[float] = []
    for face in faces:
        weights.append(max(1.0, float((face.bbox[2] - face.bbox[0]) * (face.bbox[3] - face.bbox[1]))))
        if direction in relight.DIRECTIONS:
            dirs.append(relight.DIRECTIONS[direction])
            continue
        box = face.box
        roi = arr[box[1]:box[3], box[0]:box[2]]
        y = np.asarray(Image.fromarray(roi, "RGB").convert("YCbCr"), dtype=np.float32)[:, :, 0]
        skin = face.tone_mask
        ys, xs = np.nonzero(skin > 0.5)
        if len(xs) < 64:
            dirs.append(relight.auto_light_dir(y, skin, *np.asarray(roi.shape[:2][::-1]) / 2.0))
        else:
            dirs.append(relight.auto_light_dir(y, skin, float(xs.mean()), float(ys.mean())))
    light_dir = relight.unify_light_dirs(dirs, weights)

    touched = 0
    for face in faces:
        box = face.box
        roi = arr[box[1]:box[3], box[0]:box[2]]
        bbox_roi = (
            face.bbox[0] - box[0],
            face.bbox[1] - box[1],
            face.bbox[2] - box[0],
            face.bbox[3] - box[1],
        )
        patch, alpha = relight.relight_roi(
            roi, face.cls_map, face.tone_mask, bbox_roi, strength, light_dir, temp
        )
        if not (alpha > 0.01).any():
            continue
        result = skinretouch.paste_region(result, patch, box, alpha)
        touched += 1

    if touched == 0 and warn:
        _emit(warn, "人脸打光：未找到有效皮肤区，已跳过")
        return img
    return Image.fromarray(result)


def op_face_relight(
    img: Image.Image, params: Dict[str, Any], providers: Any, ctx: RunContext = EMPTY_CTX
) -> Image.Image:
    """打光算子：复用 ctx.scratch 里磨皮留下的分析；单独调用时自己分析一次。"""
    scratch = getattr(ctx, "scratch", None)
    faces = None
    if scratch:
        faces = scratch.get("face_analysis")
    if not faces:
        faces = _analyze_faces(img, None, purpose="face_relight")
    return relight_image(img, params, faces)


def op_frame(
    img: Image.Image, params: Dict[str, Any], providers: Any, ctx: RunContext = EMPTY_CTX
) -> Image.Image:
    """加边框（FEAT-256）作为链条组件：把版式套到**当前这一步的图**上。

    链条里拿不到原文件（上一步的产物只存在于内存），所以 photo 元素一律引用当前图；
    EXIF 占位符靠 `ctx.source_path`（`pipeline` 上游写入的**原始照片路径**）读取 ——
    调色/磨皮会改变像素但不该改变机型与快门，用原图的 EXIF 才是真实取值。

    `params.layout`为空时回落默认版式（经典白边 + 底部拍摄参数），由
    `frame_render.parse_layout()` 统一处理 —— 用户从组件面板直接加入一步也能出图。
    """
    doc = frame_render.parse_layout(params.get("layout"))
    path = str(getattr(ctx, "source_path", "") or "")
    tokens = frame_render.read_tokens(path) if path else {}
    # 预览口径：成品画布直接压到预览长边（0=出片，按版式全尺寸）
    return frame_render.render_on(
        img, doc, tokens, max_long_edge=int(getattr(ctx, "preview_max_edge", 0) or 0)
    )


def _default_collage_doc() -> Dict[str, Any]:
    """没调过版式时的拼图兜底：1:1 四宫格（当前张 + 托盘前 3 张）。

    为什么不用「当成加边框」：拼图步的本质是把多张照片合到一张画布，回退成
    单图会让用户以为拼图坏了。四宫格与前端 `collageLayout` 的默认口径一致
    （gap 0.02 / radius 0.008 / 白底 / 3000 长边），前端打开「拼图」工具一调版式
    就会覆盖它。缺的格子由 `frame_render._draw_photo` 回落当前张，不出黑洞。
    """
    elements = []
    for i in range(4):
        cx, cy = i % 2, i // 2
        elements.append(
            {
                "id": f"cg{i}",
                "type": "photo",
                "x": 0.02 + cx * 0.49,
                "y": 0.02 + cy * 0.49,
                "w": 0.47,
                "h": 0.47,
                "fit": "cover",
                "radius": 0.008,
                "strokeWidth": 0,
                "srcIndex": i,
                "opacity": 1,
            }
        )
    return {"version": 1, "ratio": "1:1", "bg": "#ffffff", "longEdge": 3000, "elements": elements}


def op_collage(
    img: Image.Image, params: Dict[str, Any], providers: Any, ctx: RunContext = EMPTY_CTX
) -> Image.Image:
    """拼图（FEAT-274）作为链条组件：当前张的处理结果 + 工作集其它照片合成一张。

    素材表在 `ctx.photo_table`（`srcIndex → 路径`，托盘/工作集顺序即格子号）；
    当前张占它在表里对应的格子（按 `ctx.source_path` 反查 `srcIndex`，不在表里
    则占 0 号格），其余格子读原图 —— 语义是「处理后的这张放进拼图，别的照片
    原样入格」，与拼图工具里「锁定当前张」的口径一致。

    版式来自 `params.layout`（拼图工具里调好的文档）；留空回落四宫格兜底。
    """
    raw = str(params.get("layout") or "")
    doc = frame_render.parse_layout(raw) if raw.strip() else _default_collage_doc()

    table_raw = getattr(ctx, "photo_table", None) or {}
    table: Dict[int, str] = {}
    for k, v in table_raw.items():
        if isinstance(v, str) and v:
            try:
                table[int(k)] = v
            except (TypeError, ValueError):
                continue

    path = str(getattr(ctx, "source_path", "") or "")
    base_index = next((idx for idx, p in sorted(table.items()) if p == path), 0)
    photos = [(idx, p) for idx, p in sorted(table.items()) if p != path]
    tokens = frame_render.read_tokens(path) if path else {}
    # 预览口径：并行解码素材 + 画布压到预览长边（0=出片，全尺寸、并行解码同样生效）
    return frame_render.render_mixed(
        doc,
        img,
        base_index,
        photos,
        tokens,
        max_long_edge=int(getattr(ctx, "preview_max_edge", 0) or 0),
    )


OPS_LOCAL = {
    "auto_grade": op_auto_grade,
    "color_transfer": op_color_transfer,
    "local_clarity": op_local_clarity,
    "face_reshape": op_face_reshape,
    "skin_smooth": op_skin_smooth,
    "skin_tone": op_skin_tone,
    "face_relight": op_face_relight,
    "local_vibrance": op_local_vibrance,
    "frame": op_frame,
    "collage": op_collage,
}

__all__ = [
    "FaceAnalysis",
    "MALE_SLIM_RATIO",
    "grade_image",
    "reshape_image",
    "slim_for_gender",
    "long_hair_hint",
    "smooth_image",
    "skin_tone_image",
    "relight_image",
    "op_auto_grade",
    "op_color_transfer",
    "op_local_clarity",
    "op_face_reshape",
    "op_skin_smooth",
    "op_skin_tone",
    "op_face_relight",
    "op_local_vibrance",
    "op_frame",
    "op_collage",
    "OPS_LOCAL",
]
