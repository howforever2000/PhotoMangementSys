"""Shared relative inverse depth for local editing. No metric distance inference."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import threading
import time

import cv2
import numpy as np
from PIL import Image

from . import config, depth_effects, faceparse, gpu_lock, localmodels, relight_engine
from .logutil import log
from .renderopts import EMPTY

MODEL = "depth_anything_v2_small.onnx"
# 28 ViT patches on the long edge. Only store small maps, never full-size RGB images.
EDGE = 392
_lock = threading.Lock()
_maps: OrderedDict[bytes, np.ndarray] = OrderedDict()


def _feather(mask: np.ndarray, sigma: float) -> np.ndarray:
    """掩码高斯羽化到 [0,1]（人物保护的边界过渡；sigma < 0.5 原样返回）。"""
    if sigma < 0.5:
        return np.clip(mask.astype(np.float32), 0.0, 1.0)
    m = cv2.GaussianBlur(mask.astype(np.float32), (0, 0), float(sigma))
    return np.clip(m, 0.0, 1.0)


def clear() -> None:
    with _lock:
        _maps.clear()


def prepare(img: Image.Image) -> np.ndarray:
    """FP32 RGB NCHW, preserve aspect ratio to the nearest patch (14 px)."""
    scale = EDGE / max(img.size)
    size = tuple(max(4, round(d * scale / 14)) * 14 for d in img.size)
    rgb = img.resize(size, Image.Resampling.BICUBIC, reducing_gap=2.0)
    x = np.asarray(rgb, dtype=np.float32) / 255.0
    x -= np.array([.485, .456, .406], dtype=np.float32)
    x /= np.array([.229, .224, .225], dtype=np.float32)
    return np.ascontiguousarray(x.transpose(2, 0, 1)[None])


def _predict(x: np.ndarray) -> np.ndarray:
    if not config.local_model_ready(MODEL):
        raise FileNotFoundError("请在模型管理中下载或重新下载 Depth Anything V2 Small 深度模型")
    path = config.local_model_path(MODEL)
    t0 = time.perf_counter()
    session = localmodels.get_session(path, intra=4)
    t1 = time.perf_counter()
    feed = {"pixel_values": x}
    try:
        raw = gpu_lock.run(session, feed)[0]
    except Exception:
        if not gpu_lock.is_gpu(session):
            raise
        log("深度估计 GPU 推理失败，改用 CPU 重试")
        session = localmodels.get_session(path, intra=4, cpu_only=True)
        raw = gpu_lock.run(session, feed)[0]
    log(f"深度估计 provider={session.get_providers()[0]} shape={x.shape} "
        f"session_ms={(t1-t0)*1000:.1f} run_ms={(time.perf_counter()-t1)*1000:.1f}")
    if raw.shape != (1, *x.shape[2:]):
        raise ValueError("深度模型输出尺寸不匹配")
    return raw[0]


def refine(img: Image.Image, raw: np.ndarray) -> np.ndarray:
    """Robust near=1 normalization and a guided filter bounded to 1280 px."""
    if not np.isfinite(raw).all():
        raise ValueError("深度模型输出非有限值")
    lo, hi = np.percentile(raw, [1, 99])
    if hi - lo < 1e-6:
        return np.full((img.height, img.width), .5, np.float32)
    small = np.clip((raw - lo) / (hi - lo), 0, 1).astype(np.float32)
    scale = min(1., 1280 / max(img.size))
    size = tuple(max(1, round(d * scale)) for d in img.size)
    thumb = img if size == img.size else img.resize(size, Image.Resampling.BILINEAR, reducing_gap=2.0)
    guide = np.asarray(thumb.convert("L"), np.float32) / 255.
    z = cv2.resize(small, size, interpolation=cv2.INTER_CUBIC)
    # Local linear fit to luma. Regularization limits texture transfer onto flat surfaces.
    radius = max(2, round(max(size) / 150))
    kernel = (radius * 2 + 1,) * 2
    def mean(a):
        return cv2.blur(a, kernel)
    mu, mz = mean(guide), mean(z)
    a = (mean(guide * z) - mu * mz) / (mean(guide * guide) - mu * mu + .0025)
    near = np.clip(mean(a) * guide + mean(mz - a * mu), 0, 1)
    return near if size == img.size else cv2.resize(near, img.size, interpolation=cv2.INTER_LINEAR)


def estimate(img: Image.Image) -> np.ndarray:
    x = prepare(img)
    # Content identity includes upstream edits, independent of file names and slider state.
    key = hashlib.blake2b(x, digest_size=16).digest() + str(x.shape).encode()
    with _lock:
        raw = _maps.get(key)
        if raw is None:
            raw = _predict(x)
            if not np.isfinite(raw).all():
                raise ValueError("深度模型输出非有限值")
            _maps[key] = raw
            if len(_maps) > 6:
                _maps.popitem(last=False)
        else:
            _maps.move_to_end(key)
    return refine(img, raw)


def mesh(path: str, max_edge: int | None = None, cells: int = 36) -> dict:
    """3D 打光台用的 2.5D 网格：当前照片的 near 粗网格（0..1000 量化，近 1000 远 0）。

    为什么单开一条链路：3D 台只要几十格量级的粗深度图铺曲面，不需要全分辨率细化后的
    near 图。推断结果复用 `estimate`（按输入张量做 LRU 缓存），与同图的预览重打光共享；
    读图口径用预览的 JPEG draft（≤1024 解码），所以小图/草稿路径不会多解码一次原图。
    """
    from . import preview  # 惰性：preview 侧的模块级导入会把 depth 卷进循环导入

    edge = 1024 if not max_edge or max_edge <= 0 else max(256, min(1024, int(max_edge)))
    near = estimate(preview.load_draft(path, edge))
    h, w = near.shape
    scale = min(1.0, cells / float(max(h, w)))
    gw, gh = max(2, int(round(w * scale))), max(2, int(round(h * scale)))
    small = cv2.resize(near, (gw, gh), interpolation=cv2.INTER_AREA)
    quant = np.rint(np.clip(small, 0.0, 1.0) * 1000.0).astype(np.int32)
    return {"width": gw, "height": gh, "near": quant.ravel().tolist()}


def _near(img, ctx):
    cached = ctx.scratch.get("depth") if ctx is not EMPTY else None
    if cached is not None and cached.shape == (img.height, img.width):
        return cached
    near = estimate(img)
    if ctx is not EMPTY:
        ctx.scratch["depth"] = near
    return near


# ---------------------------------------------------------------------------
# 人物分析（主体识别）：SCRFD 人脸检测 + BiSeNet 人脸解析，与美颜链路同一套模型。
#
# 为什么不复用 ops_local._analyze_faces：那个入口在无人脸时会给 warn、在模型缺失时
# 直接抛 FileNotFoundError —— 「光影重建 / 景深虚化」的人物增强是锦上添花，分析失败
# 必须**静默降级**为纯深度处理（返回空列表），而不是让整步失败或发警告。
# 人脸解析模型未下载（face_parsing_r34 是可选下载项）时同样静默跳过。
# ---------------------------------------------------------------------------

def subject_analysis(img: Image.Image):
    """返回 (list[人脸 dict], [H,W] 人物掩码 float32)。

    人脸 dict 与 localmodels.detect_faces 的输出一致（bbox/kps/score）。
    掩码 = 检测框外扩并联的低频覆盖：BiSeNet 只对「紧裁人脸」负责，框外（身体、
    背景人物）没有解析证据，所以人物掩码用外扩检测框的羽化并集近似 ——
    外扩比例随框尺寸自适应（小脸多扩，大脸少扩），羽化半径与框同尺度。
    无可用人脸 / 模型未就绪 / 推理异常一律返回 ([], 全 0 掩码)。
    """
    empty = np.zeros((img.height, img.width), np.float32)
    try:
        # 掩码（虚化主体保护）只需要 SCRFD 检测（det_10g 是扫描链路标配）；
        # BiSeNet 解析是可选下载项，缺失不影响掩码 —— 人物打光在
        # _subject_face_light 内部对 predict 失败自行降级。
        if not localmodels.face_det_ready():
            return [], empty
        faces = localmodels.detect_faces(img)
    except Exception as e:  # noqa: BLE001 —— 主体识别是增强项，失败静默降级
        log(f"主体识别不可用，按纯深度处理（{e}）")
        return [], empty
    usable = [
        f for f in faces
        if min(f["bbox"][2] - f["bbox"][0], f["bbox"][3] - f["bbox"][1]) >= 48
    ]
    if not usable:
        return [], empty
    mask = np.zeros((img.height, img.width), np.float32)
    for f in usable:
        x1, y1, x2, y2 = (int(v) for v in f["bbox"])
        bw, bh = x2 - x1, y2 - y1
        # 外扩：头肩人像通常检测框只到下巴。比例外扩（横向 60%、纵向 90%），
        # 同时随框尺寸收敛（大脸占半屏时外扩 15% 就够，避免整屏都算人物）。
        shrink = min(1.0, max(0.35, 96.0 / max(bw, bh)))
        mx, my = int(bw * 0.6 * shrink), int(bh * 0.9 * shrink)
        fx1, fy1 = max(0, x1 - mx), max(0, y1 - int(my * 1.2))   # 头顶多留发际
        fx2, fy2 = min(img.width, x2 + mx), min(img.height, y2 + my)
        mask[fy1:fy2, fx1:fx2] = 1.0
    # 羽化：半径与最小框同尺度（小框小羽化），边界渐变不硬。
    # 取最小框的**宽度**而不是 x2：绝对坐标会让羽化半径随人脸在画面中的位置
    # 漂移（同一个 80px 的框，靠左 x2=180 时羽化 14px，靠右 x2=450 时 36px），
    # 主体保护边界成了一条几十像素宽的虚化斜坡。0.2×框宽与旧实现在靠左人脸
    # 上的实际量级一致，只是不再随位置变。
    narrow = min(f["bbox"][2] - f["bbox"][0] for f in usable)
    r = max(6.0, narrow * 0.2)
    return usable, _feather(mask, r)


def _subject_face_light(img: Image.Image, faces: list, strength: float, light_dir=None):
    """人物打光：68 点关键点重建面部曲面 → 方向性加法补光 / 高光（EV 场）。

    口径与 photo-flash 一致：只把新增光叠在原片上（EV ≥ 0，不压暗原图、不做自阴影），
    被遮挡处只少加光，原片明暗保持不动，因此不会出现鼻影 / 眼窝 / 下颌的「黑影」。

    相对旧实现（椭圆穹顶 + 均匀补光）：
      - 几何：下颌 17 点给出每个高度的半宽，横向余弦钟形截面 + 纵向深度包络，
        再叠鼻梁 / 鼻尖 / 眉弓 / 眼窝 / 颧骨 / 嘴 / 下巴 —— 法线来自真实曲面形状，
        侧光下受光面在光向一侧；高光是 Blinn 半程向量（只在皮肤上）；
      - EV 是正向加法光：受光面 EV 高、背光面只剩低量环境底，绝不出现负 EV；
      - 遮罩是椭圆软边（把眼 / 眼镜 / 发边一起纳入光照），边缘 6% 渐变归零；
      - 关键点模型缺失 / 置信度低 / 几何不可信 → 回落 `relight_engine.face_fallback_field`
        加法椭圆穹顶（只加不减），没有关键点模型时也不会压暗人脸；
      - 场景光向优先（同一颗太阳），近正面光回退逐脸明暗梯度（与磨皮打光同口径）。
    """
    if strength <= 1e-3 or not faces:
        return img
    try:
        from . import landmark, ops_local, relight

        arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
        analysis = []
        for f in faces:
            x1, y1, x2, y2 = (int(v) for v in f["bbox"])
            mx, my = int((x2 - x1) * 0.55), int((y2 - y1) * 0.55)
            bx1, by1 = max(0, x1 - mx), max(0, y1 - my)
            bx2, by2 = min(img.width, x2 + mx), min(img.height, y2 + my)
            if bx2 - bx1 < 48 or by2 - by1 < 48:
                continue
            try:
                cls_map = faceparse.predict(img.crop((bx1, by1, bx2, by2)))
                skin = faceparse.tone_mask(cls_map)
            except Exception:  # noqa: BLE001 —— 单脸解析失败跳过该脸
                continue
            lm = None
            try:
                if landmark.ready():
                    found = landmark.detect_68(img, f["bbox"], f.get("kps"))
                    if found is not None and found[1] >= landmark.MIN_CONFIDENCE:
                        cand = np.asarray(found[0], np.float32) - np.array([bx1, by1], np.float32)
                        box_roi = (x1 - bx1, y1 - by1, x2 - bx1, y2 - by1)
                        if relight_engine.landmarks_plausible(cand, box_roi):
                            lm = cand
            except Exception:  # noqa: BLE001 —— 关键点异常按缺失处理（回落椭圆穹顶）
                lm = None
            analysis.append((f["bbox"], (bx1, by1, bx2, by2), cls_map, skin, lm))
        if not analysis:
            return img
        weights = [max(1.0, float((b[2] - b[0]) * (b[3] - b[1]))) for b, _, _, _, _ in analysis]
        # 光向：场景光屏幕内分量足够（侧光 / 顶光 / 逆光）→ 直接用场景光向；
        # 近正面（分量 < 0.25）→ 回退逐脸明暗梯度按面积加权（与磨皮打光同口径）。
        if light_dir is not None:
            ux, uy = float(light_dir[0]), float(light_dir[1])
        else:
            dirs = []
            for _bbox, box, _cls_map, skin, _lm in analysis:
                x1, y1, x2, y2 = box
                roi = arr[y1:y2, x1:x2]
                if skin.shape != roi.shape[:2]:
                    dirs.append((0.0, -0.5))
                    continue
                yy = cv2.cvtColor(roi, cv2.COLOR_RGB2GRAY).astype(np.float32)
                ys, xs = np.nonzero(skin > 0.5)
                if len(xs) >= 64:
                    dirs.append(relight.auto_light_dir(yy, skin, float(xs.mean()), float(ys.mean())))
                else:
                    dirs.append(relight.auto_light_dir(yy, skin, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
            ux, uy = relight.unify_light_dirs(dirs, weights)
        result = arr
        for bbox, box, cls_map, skin, lm in analysis:
            x1, y1, x2, y2 = box
            roi = result[y1:y2, x1:x2]
            bbox_roi = (bbox[0] - x1, bbox[1] - y1, bbox[2] - x1, bbox[3] - y1)
            patch, alpha = relight_engine.face_light_roi(
                roi, cls_map, skin, bbox_roi, lm, strength, (ux, uy),
            )
            if not (alpha > 0.01).any():
                continue
            result = ops_local.skinretouch.paste_region(result, patch, box, alpha)
        return Image.fromarray(result)
    except Exception as e:  # noqa: BLE001 —— 人物打光失败不影响场景光本身
        log(f"人物打光跳过（{e}）")
        return img


def _estimate_photo_light_dir(img: Image.Image):
    """从原图低频明暗梯度估计「画面里已有的光从哪来」，返回 (az, el) 或 None。


    新光与旧光方向打架是显假的最大来源：场景影子明明朝右、新光从左打就违和。
    做法：整图降采样 → 灰度 → 大窗平滑（去纹理）→ 亮度重心相对几何重心的偏移
    向量 = 受光侧偏移方向。强度（偏移幅度）低于阈值说明原图光已经均匀/顺光，
    返回 None 保持用户设置。天空（过亮平滑区）按深度远景粗略剔除，
    避免「天空亮」被当成「光从天上来」。
    """
    try:
        scale = 256.0 / max(img.size)
        small = img.convert("RGB")
        if scale < 1.0:
            small = small.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.BILINEAR)
        arr = np.asarray(small, dtype=np.float32)
        lum = arr @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
        # 大窗平滑去纹理：留下的是「大块明暗分布」（低频光照，不是物体固有色细节）
        smooth = cv2.GaussianBlur(lum, (0, 0), max(8.0, 0.08 * max(lum.shape)))
        # 方向 = 平滑亮度对空间坐标的线性梯度（最小二乘斜率）——梯度指向受光侧。
        # 用梯度而不是亮度重心：重心法会把「亮部=天空」误判成光向，且平滑渐变图
        # 的重心被高光剔除逻辑反转；梯度直接回答「往哪边变亮」，天然抗天空干扰
        # （天空亮但梯度平坦，左右梯度由地面明暗主导）。
        ys, xs = np.mgrid[0:lum.shape[0], 0:lum.shape[1]].astype(np.float32)
        xs_c, ys_c = xs - xs.mean(), ys - ys.mean()
        denom_x = float((xs_c * xs_c).sum())
        denom_y = float((ys_c * ys_c).sum())
        if denom_x < 1e-6 or denom_y < 1e-6:
            return None
        gx = float((xs_c * smooth).sum() / denom_x)  # 每像素亮度随 x 的变化
        gy = float((ys_c * smooth).sum() / denom_y)  # 每像素亮度随 y 的变化
        # 归一化到与 relight.auto_light_dir 相同的「灰度级差」量纲，估计强度
        span = max(1.0, float(smooth.max() - smooth.min()))
        strength = float(np.hypot(gx * lum.shape[1], gy * lum.shape[0])) / max(span, 1.0)
        if strength < 0.25:  # 明暗分布近均匀（顺光 / 平光）：不强加方向
            return None
        n = float(np.hypot(gx, gy))
        if n < 1e-6:
            return None
        ux, uy = gx / n, gy / n
        # (ux, uy) → az/el：depth_effects 的 L=(sin(az)cos(el), -sin(el), …)，
        # 屏幕内分量 (sin(az)cos(el), -sin(el))。反解：el = asin(-uy)，az = atan2(ux, cos(el))
        el = float(np.degrees(np.arcsin(np.clip(-uy, -0.95, 0.95))))
        az = float(np.degrees(np.arctan2(ux, max(np.cos(np.radians(el)), 0.15)))) % 360.0
        return az, max(0.0, min(85.0, el)), min(1.0, strength)
    except Exception:  # noqa: BLE001 —— 估计失败不阻断打光
        return None


def _scene_light_dir(azimuth: float, elevation: float):
    """场景光 az/el → 屏幕内光向 (ux, uy)，y 向下；近正面光返回 None。

    与 depth_effects 的光向量同口径：L = (sin(az)cos(el), -sin(el), cos(az)cos(el))。
    屏幕内分量 |(Lx, Ly)| < 0.25 = 光几乎从镜头正后来（az≈0/180° 且 el≈0），
    没有可信的「从哪边来」——返回 None 让人物打光回退逐脸梯度兜底。
    """
    az, el = np.radians([azimuth, elevation])
    lx = float(np.sin(az) * np.cos(el))
    ly = float(-np.sin(el))
    n = float(np.hypot(lx, ly))
    if n < 0.25:
        return None
    return lx / n, ly / n


def _scene_default_azel() -> tuple[float, float]:
    """取清单里 scene_relight 的方位/仰角默认值（单一口径，不手抄数字）。"""
    try:
        from . import catalog
        spec = ((catalog.op_spec("scene_relight") or {}).get("params") or {})
        return (
            float((spec.get("azimuth") or {}).get("default", 45)),
            float((spec.get("elevation") or {}).get("default", 35)),
        )
    except Exception:  # noqa: BLE001
        return 45.0, 35.0


def scene_relight(img, params, providers, ctx=EMPTY):
    if params.get("intensity") == 0:
        return img
    # 自动布光（auto_align=on）：**只在用户没动过方位/仰角**（仍等于清单默认值）时，
    # 用原图低频明暗梯度估计的「已有光向」来对齐新光；用户拖过太阳 / 选了预设
    # （az/el 偏离默认）后一切以用户为准 —— 旧实现每次都覆盖方位仰角，导致
    # 拖 3D 台的太阳完全不生效（用户反馈「效果不明显」的直接根因）。
    if str(params.get("auto_align", "on") or "on") != "off":
        d_az, d_el = _scene_default_azel()
        az_in = float(params.get("azimuth", d_az))
        el_in = float(params.get("elevation", d_el))
        if abs(az_in - d_az) < 0.51 and abs(el_in - d_el) < 0.51:
            aligned = _estimate_photo_light_dir(img)
            if aligned is not None:
                az, el, _conf = aligned
                params = {**params, "azimuth": az, "elevation": el}
    # 人物分析提前到场景光之前（一次推理两用）：
    #   1) 掩码传给场景光：太阳光辉避开人物区（人脸提亮后辉光扩散 → 脸周光晕）；
    #   2) 人物打光（subject_light=auto）：沿场景光向给人物叠加方向性新增光（EV ≥ 0）。
    # 分析 / 解析缺模型静默降级（subject_analysis 返回空列表+全 0 掩码）。
    faces, person_mask = subject_analysis(img)
    relight_params = {**params, "_subject_mask": person_mask}
    # 自然感：默认关闭全图太阳光辉（旧 bloom 会在人物 / 高光周围形成光晕层）；
    # 需要时显式传 _glow="on"（内部单测仍覆盖该通道）。
    relight_params.setdefault("_glow", "off")
    out = relight_engine.relight(img, _near(img, ctx), relight_params)
    if faces and str(params.get("subject_light", "auto") or "auto") != "off":
        az = float(params.get("azimuth", 45))
        el = float(params.get("elevation", 35))
        # 近正面光（屏幕内分量弱）返回 None：人物打光回退逐脸梯度兜底，
        # 此时「均匀补光」才是正确语义，硬套一个方向反而造假受光面。
        light_dir = _scene_light_dir(az, el)
        out = _subject_face_light(
            out, faces,
            0.55 * float(np.clip(float(params.get("intensity", 0.8)), 0, 2)),
            light_dir,
        )
    return out


def depth_bokeh(img, params, providers, ctx=EMPTY):
    if params.get("strength") == 0:
        return img
    protect = str(params.get("subject_protect", "on") or "on") != "off"
    mask = None
    if protect:
        _, mask = subject_analysis(img)
    return depth_effects.bokeh(img, _near(img, ctx), params, subject_mask=mask)


OPERATORS = {"scene_relight": scene_relight, "depth_bokeh": depth_bokeh}
