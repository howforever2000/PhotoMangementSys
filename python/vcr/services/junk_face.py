"""废片人脸腿：只算质量指标，不跑整条分类流水线（FEAT-237d）。

## 为什么要这个接口

补测原来走 `classify_batch`：YOLO det 找人 → SCRFD 检测人脸 → ArcFace 编码 →
人物库 match/write → OCR → 仲裁。为了 3 个质量数字把整条链路跑了一遍（实测
27~45ms/张）。这里只保留「算出这 3 个数字必须的部分」：

    decode(长边 1024)  →  SCRFD 检测人脸（只为拿 5 点）  →  闭眼模型 + 对齐清晰度

**不跑**：YOLO det、ArcFace 嵌入、人物库读写、OCR、仲裁。

## 关于「人脸已经检测过，能不能直接读表」

试过，行不通，两个实测理由（2026-12-05，24 张人脸照片 + persons.db 21457 张脸）：

  1. `faces` 表只存 bbox，**不存 5 点关键点**。用 bbox 按比例估出 5 点后：
     · 闭眼与真关键点口径一致 14/16，可以接受；
     · 但人脸清晰度（对齐 112 的 Laplacian）与旧值比值中位 0.517、p10 0.148、
       p90 1.000 —— 分散得没法换算阈值，等于把「人脸模糊」这条规则废掉。
  2. 而且并不更快：没有检测反而要串行解 1024 图，实测 93.7ms/张，
     比整天链条还慢（整链靠照片级并行 P=6 摊到 45ms）。

所以最终保留「跑一次 SCRFD 但别的都不跑」：指标口径与旧值逐字一致（阈值不用改，
历史数据不用作废），而 det / ArcFace / 人物库 / OCR 这些实打实的开销全省掉。

## 返回值

  eyes_closed_ratio : 闭眼脸数 / 真判过的脸数；模型缺失 = -1.0（未测）
  face_blur_avg     : 各脸对齐 112 张量的 Laplacian 均值；无人脸 = -1.0
  faces             : 用了几张脸（0 = 这张照片没有可判的人脸）

宿主的落库口径不变：<0 → NULL（未测），不会把这些照片误判成「没人脸」。
"""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from .. import config, preprocess, timing
from . import eye_service

# 废片人脸腿的解码长边（环境变量可调，便于上线后 A/B）。
#
# 为什么不取更小的 1024：人脸清晰度是「对齐到 112 后的 Laplacian」，它的绝对值
# 依赖源像素的细节量。实测 1024 档对大脸会降约一半（417→199），而小脸又完全
# 不变（705→705）——两种影响混在一次，没法用单一系数换算回旧口径，阈值 40 就会
# 开始误报「人脸模糊」。 1600 档实测与旧口径基本逐位一致（见
# python/tests/test_junk_face.py 的比值断言），代价只是解码多一点；
# 真正省下的是 det / ArcFace / 人物库 / OCR 那一段（见模块 docstring）。
DECODE_LONG = max(512, int(os.environ.get("VCR_JUNK_FACE_DECODE", "1600")))


def _one(path: str, registry, need_partial: bool = True, need_eyes: bool = True,
         need_blur: bool = True, kps_rows: list[list[float]] | None = None) -> dict:
    """单张：解码 → （传入 kps 就直接用，否则检测）→ 闭眼比例 + 清晰度。"""
    import time as _time

    t0 = _time.perf_counter()
    rec = {"path": path, "eyes_closed_ratio": -1.0, "face_blur_avg": -1.0,
           "person_partial": None, "faces": 0, "from_store": False,
           "elapsed_ms": 0.0}
    with timing.span("junk_face.open"):
        img, orig = preprocess.open_image_ex(path, long_edge=DECODE_LONG)
    if img is None or orig is None:
        rec["elapsed_ms"] = round((_time.perf_counter() - t0) * 1000, 1)
        return rec
    try:
        from . import detector, face_service
        from .pipeline import _person_partial

        lb = preprocess.letterbox(img, orig)
        # 半截人物要的是 YOLO 的人物框（不是人脸框），所以只在需要时跑一次 det；
        # 已经在首轮扫描补过的照片不跑，省下这 2~6ms/张。
        if need_partial:
            with timing.span("junk_face.det_yolo"):
                det_out = detector.run(lb, registry)
            rec["person_partial"] = bool(_person_partial(det_out, lb.size))
        if not (need_eyes or need_blur):
            rec["elapsed_ms"] = round((_time.perf_counter() - t0) * 1000, 1)
            return rec
        kpss = _kpss(lb, registry, kps_rows)
        if not kpss:
            rec["elapsed_ms"] = round((_time.perf_counter() - t0) * 1000, 1)
            return rec
        rec["faces"] = len(kpss)
        st = eye_service.analyze_kps(img, kpss, registry,
                                     want_closed=need_eyes, want_blur=need_blur)
        rec["eyes_closed_ratio"] = st["closed_ratio"]
        rec["face_blur_avg"] = st["face_blur_avg"]
    except Exception:  # noqa: BLE001  单张失败不影响整批（口径与整链一致：未测）
        pass
    rec["elapsed_ms"] = round((_time.perf_counter() - t0) * 1000, 1)
    return rec


def _kpss(lb, registry, kps_rows: list[list[float]] | None) -> list[np.ndarray]:
    """有入库 kps 就直接用（扫描时已算过）；没有才跑一次 SCRFD。"""
    if kps_rows:
        # faces.kps 存的是**原图**坐标，与 SCRFD 的 kps 同口径
        return [np.asarray(v, dtype=np.float32).reshape(5, 2) * lb.dec_scale for v in kps_rows]
    with timing.span("junk_face.det"):
        from . import face_service

        faces = face_service.get_face_service(registry).detect_faces(lb)
    return [np.asarray(f.kps, dtype=np.float32) * lb.dec_scale for f in faces]


def metrics_for_paths(
    paths: list[str],
    registry,
    workers: int | None = None,
    need_partial: bool = True,
    need_eyes: bool = True,
    need_blur: bool = True,
    store=None,
) -> list[dict]:
    """批量算人脸质量指标（照片级并行，与 /classify_batch 同一套并发度）。"""
    if not paths:
        return []
    # 人物库的 kps 查询**一次批量做完**：每张照片开一次 sqlite 连接会把
    # 「省掉 SCRFD」的收益全吃回去（实测 17.8 → 53.8ms/张）。
    kps_map: dict[str, list[list[float]]] = {}
    if store is not None:
        try:
            kps_map = store.kps_by_photos(paths)
        except Exception:  # noqa: BLE001  读库失败就全走检测，不影响正确性
            kps_map = {}
    n = max(1, int(workers or config.PHOTO_PARALLEL))

    def one(p: str) -> dict:
        return _one(p, registry, need_partial, need_eyes, need_blur, kps_map.get(p))

    if n == 1 or len(paths) == 1:
        return [one(p) for p in paths]
    with ThreadPoolExecutor(max_workers=n, thread_name_prefix="junk-face") as pool:
        return list(pool.map(one, paths))
