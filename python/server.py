"""视觉内容识别微服务（VCR）—— 接口层

分层架构：
  接口层  本文件：FastAPI 路由 + DTO（薄壳，无业务逻辑）
  服务层  vcr/services/：detector / face_service / ocr_service / tone_service /
          arbitrator / pipeline / embed_service / clip_subgraph
  持久层  vcr/persistence/：person_store（SQLite 人物注册表）
  基础设施 vcr/model_registry / preprocess / config

v5（语义分类）：分类模型（yolov8*-cls）、Places365 场景、花朵/食物专家通道
**已全部下线**；内容分类由宿主侧「语义分类」（Chinese-CLIP 关键词匹配）承担。
本服务只保留人物/夜景/文档三条规则通道 + CLIP 双塔（语义向量与关键词编码）。

路由：
  GET  /health                    → 模型状态（含语义档位 / clip_ready）
  POST /classify                  → 单张 {path}（人物/夜景/文档规则）
  POST /classify_batch            → 批量 {paths: [...]}（≤ BATCH_CHUNK_MAX）
  GET  /persons                   → 人物列表
  GET  /persons/{id}/avatar       → 人物头像（代表脸 bbox 裁剪，JPEG）
  POST /persons/{id}/rename       → {name}
  POST /persons/merge             → {target, source}
  DELETE /persons/{id}            → 删除人物
  GET  /gpu  POST /gpu            → GPU 加速状态 / 开关
  GET  /models  POST /model       → 语义模型清单（FEAT-137 起只剩一档 b16）
  GET  /threads POST /threads     → CPU 线程数现状 / 设置（性能设置里可调）
  POST /benchmark                 → 固定张量测速（CPU/GPU 加速比对比，可临时指定线程数）
  GET  /accel   POST /accel       → 加速分配表（通道 → 设备：NPU / GPU / CPU）
  GET  /embed_status              → CLIP 子系统诊断
  POST /embed_text                → 单条文本 → 向量
  POST /embed_text_batch          → 批量文本 → 向量（语义分类关键词一次编码）
  POST /embed_batch               → 批量图片 → 向量（语义索引扫描）

启动: python server.py          （默认 127.0.0.1:8765）
"""
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from vcr import config
from vcr import logutil
from vcr.model_registry import get_registry
from vcr.persistence.person_store import get_store
from vcr.schemas import (
    ClassifyBatchRequest,
    ClassifyError,
    ClassifyRequest,
    ClassifyResult,
    EmbedBatchRequest,
    EmbedTextBatchRequest,
    EmbedTextRequest,
    PersonMergeRequest,
)
from vcr.services.embed_service import get_embed_service, take_embed_stats
from vcr.services import junk_face
from vcr.services.pipeline import classify_one, take_channel_stats
from vcr import timing

# 模型段分组：一行日志里怎么排「内部明细」（顺序即展示顺序）
_MODEL_GROUPS: dict[str, tuple[str, ...]] = {
    "det": ("det.pre", "det.run", "det.post"),
    "ocr": ("ocr.pre", "ocr.run", "ocr.post"),
    "face": ("face.pre", "face.det", "face.post", "face.align", "face.rec", "face.store"),
}
_CLIP_GROUPS: dict[str, tuple[str, ...]] = {
    "clip": ("clip.open", "clip.pre", "clip.fwd"),
}


def _log(msg: str) -> None:
    """4.1 观测：把批次计时打到 stderr（宿主 Rust 侧会转存到 app.log）。

    刻意不引入 logging 配置：uvicorn 以 log_level="warning" 运行，直接 print 到
    stderr 是唯一稳定可见的通道，也不会改变任何既有日志行为。
    """
    try:
        print(f"[vcr.stat] {msg}", flush=True)
    except Exception:
        pass

app = FastAPI(title="VCR", docs_url=None, redoc_url=None)


def _health_dict() -> dict:
    # 只读快照，严禁触发加载：模型由启动时的后台线程预加载。
    store = get_store()
    return {"persons": len(store.list_persons())}


# FEAT-051：API 版本（GPU 开关 + 模型切换能力）。宿主检测到运行中服务版本过旧时
# 会 POST /shutdown 自动重启到新版本。
# v3（FEAT-053）：/benchmark 端点 + /gpu /models /health 新增会话实测字段。
# v4：语义搜索（Chinese-CLIP fp16）—— /embed_text /embed_batch /health.clip_ready。
# v5：语义分类 —— 下线分类模型/场景/专家通道；语义模型档位选择（/models /model，
#     B/16 ↔ L/14-336）；新增 /embed_text_batch。
# v6：CPU 线程数可调（/threads 读写 + /benchmark 支持临时线程覆盖）；
#     FEAT-138 删掉了 /benchmark_sweep（线程扫档）—— 它测的是 CLIP 单跑曲线，
#     却让人拿它去定全局线程数；实测该旋钮对并发扫描无稳定影响。
#     供「⚙ 性能设置」按不同硬件实测选优。
VCR_API_VERSION = 14  # v14: FEAT-237 废片质量指标随 /classify_batch 回传（person_partial /
#                        eyes_closed_ratio / face_blur_avg）+ 可选闭眼小模型（eye-closed）；
#                        v13: FEAT-135 可选的 OpenVINO/NPU 执行设备（det/ocr/face_rec，
#                        默认关闭，/health.ov 如实上报）；
#                        v12: 回退 OpenVINO/NPU 语义塔后端（FEAT-133），回到纯 CPU + DirectML；
#                        v9: 人脸质量闸门（几何/尺寸/清晰度 + 边缘质量限新建）


@app.get("/health")
def health():
    # 只读状态（绝不触发加载，保证探测毫秒级返回）：模型未加载完时 ok=false，
    # 宿主据此进入 Loading 等待而非误判「不可达」而杀进程。
    reg = get_registry()
    d = _health_dict()
    embed = get_embed_service()
    tier = embed.tier_info()
    return {
        "ok": reg.is_ready("det"),
        "model": tier["name"],
        "model_id": tier["id"],
        "api_version": VCR_API_VERSION,
        "det_ready": reg.is_ready("det"),
        "face_ready": reg.is_ready("face_det") and reg.is_ready("face_rec"),
        "ocr_ready": reg.is_ready("ocr"),
        "clip_ready": embed.ready(),
        "persons": d["persons"],
        "threads": config.threads(),
        "gpu": reg.gpu_info(),
        # FEAT-135：OV/NPU 后端现状（想接哪些通道 / 实际接上了哪些 / 设备可用性）。
        # 只读、不触发加载：ov_info() 里只碰已存在的会话。
        "ov": reg.ov_info(),
        # FEAT-136：加速分配表（GPU 与 NPU 各自接管哪些通道 + 实际生效设备）
        "accel": reg.accel_info(),
        "batch_max": config.BATCH_CHUNK_MAX,
        # 各通道最近一次加载失败原因：宿主据此在日志里直接写明「为何 ok=false」
        # （面板转圈排查要点——BUG-2026-0921-003）
        "load_errors": reg.load_errors(),
    }


@app.post("/shutdown")
def shutdown():
    """FEAT-051：宿主检测到服务版本过旧时调用，自退以便宿主拉起新版本。

    本服务仅监听 127.0.0.1，无外部暴露风险。
    """
    os._exit(0)


@app.get("/gpu")
def gpu():
    """GPU 加速可行性探测（R3）：可用提供方 + 当前是否走 GPU + 提供方。"""
    info = get_registry().gpu_info()
    info["batch_max"] = config.BATCH_CHUNK_MAX
    return info


class GpuRequest(BaseModel):
    enabled: bool


class AccelRequest(BaseModel):
    """加速分配：enabled=False 清空分配（回到旧的全局 GPU 开关语义）。

    channels 省略时用推荐分配（能上 NPU 的给 NPU，剩下的给 GPU）。
    """
    enabled: bool = True
    channels: dict[str, str] | None = None


@app.get("/accel")
def accel():
    """加速分配现状（设置页用）。只读，不触发任何模型加载。"""
    return get_registry().accel_info()


@app.post("/accel")
def set_accel(req: AccelRequest):
    """写入加速分配并后台重建会话（加载 NPU 编译可达秒级，不能占住 HTTP）。

    与 /gpu、/threads 同一套交互：立即返回，重建交给后台线程。
    """
    reg = get_registry()
    info = reg.set_accel(req.enabled, req.channels)
    # 开/关都要重建：关闭后四条腿要从 NPU/GPU 重新变成 CPU 会话，
    # 不重建的话 /health 会短暂停在「未加载」，UI 看起来就像「勾掉了没生效」
    # （FEAT-141 用户反馈的那个现象）。
    threading.Thread(target=_rebuild_all_channels, daemon=True).start()
    return info


class ModelRequest(BaseModel):
    name: str


class DmlDeviceRequest(BaseModel):
    """钉 DirectML 的显卡。

    device_id = DXGI 适配器序号；None/-1 = 自动（按专用显存选独显，推荐）。
    """
    device_id: int | None = None


@app.post("/accel/dml_device")
def set_dml_device(req: DmlDeviceRequest):
    """切换 DML 跑的显卡（设置页下拉框）。

    立即返回 + 后台重建会话（同 /accel：NPU 编译可过秒，不能占住 HTTP）。
    """
    reg = get_registry()
    try:
        info = reg.set_dml_device(req.device_id)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(e))
    threading.Thread(target=_rebuild_all_channels, daemon=True).start()
    return info


class FaceTierRequest(BaseModel):
    """人脸模型档位切换请求（precise / light）"""

    name: str


@app.post("/gpu")
def set_gpu(req: GpuRequest):
    """FEAT-051：GPU 加速开关（开 = GPU 优先 / 关 = 强制 CPU）。

    会话已随切换清空，由后台线程重建（加载耗时不可预估，不能阻塞本请求，
    否则宿主 15s HTTP 超时）；重建期间 /health 返回 ok=false，宿主会等待就绪。
    """
    try:
        info = get_registry().set_gpu_enabled(req.enabled)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(e))
    info["batch_max"] = config.BATCH_CHUNK_MAX
    threading.Thread(target=_rebuild_main_chain, name="vcr-rebuild", daemon=True).start()
    return {"ok": True, **info}


@app.get("/models")
def models():
    """语义模型档位候选清单（含是否已下载 / 当前生效 / 会话实测事实）。"""
    return get_registry().clip_models_info()


@app.post("/model")
def set_model(req: ModelRequest):
    """切换语义模型档位（未下载 / 未知档位返回 400）。

    校验并登记目标后立即返回（对齐 /gpu 的异步模式）：模型可达数百 MB~1.5GB，
    同步加载会撞宿主 15s HTTP 超时。加载期间 clip_ready=false。
    """
    try:
        info = get_registry().begin_clip_switch(req.name)
    except (ValueError, FileNotFoundError, RuntimeError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    threading.Thread(
        target=_finish_clip_switch, args=(req.name,), name="vcr-clip-switch", daemon=True
    ).start()
    return {"ok": True, "loading": True, **info}


def _finish_clip_switch(name: str) -> None:
    """后台完成档位切换（成功加载双塔 / 失败回退默认档）。"""
    import sys

    ok = get_registry().finish_clip_switch(name)
    print(f"[VCR] 语义模型切换 {name}: {'完成' if ok else '失败，已回退默认档'}", file=sys.stderr)


@app.get("/threads")
def get_threads():
    """CPU 线程数现状（当前/默认/物理核推测/可选档），供「性能设置」展示。"""
    return config.threads_info()


class ThreadsRequest(BaseModel):
    threads: int


@app.post("/threads")
def set_threads(req: ThreadsRequest):
    """设置 CPU 线程数（越界自动夹紧）→ 持久化 + 清空会话 → 后台重建。

    线程数在会话创建时绑定，必须重建会话才生效；重建期间 /health ok=false，
    宿主会等待就绪（与 /gpu 切换同一套异步模式）。
    """
    try:
        info = get_registry().set_threads(req.threads)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(e))
    threading.Thread(target=_rebuild_main_chain, name="vcr-threads-rebuild", daemon=True).start()
    return {"ok": True, "loading": True, **info}


class BenchmarkRequest(BaseModel):
    runs: int = 10
    warmup: int = 2
    channel: str = "det"
    # 可选：临时用该线程数测速（不改变当前设置，也不写入会话槽位）
    threads: int | None = None


@app.post("/benchmark")
def benchmark(req: BenchmarkRequest):
    """FEAT-053：固定张量测速 —— CPU/GPU 真实加速比一键对比。

    channel 可选 det / face_det / face_rec / ocr / clip_vision / clip_text。
    可能触发模型加载与数十次推理（秒级耗时），宿主健康探测不经过此端点；
    Rust 侧对该调用使用独立长超时（默认 HTTP 客户端 15s 可能不够）。
    """
    try:
        return get_registry().benchmark(req.channel, runs=req.runs, warmup=req.warmup,
                                       threads=req.threads)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.post("/classify")
def classify(req: ClassifyRequest):
    r = classify_one(req.path, get_registry(), user_id=req.user_id)
    if r is None:
        raise HTTPException(400, f"无法读取图片: {req.path}")
    return r


# ---------------------------------------------------------------------------
# P-OPT2：照片级并行（一个线程处理一张照片，P 张同时在飞）
#
# 动机（实测依据，勿凭直觉改回）：
#   - 通道级两流并行（P-OPT1）的收益被 tone 占比（~9%）锁死，封顶 1.1x；
#   - 真机截图：classify 期间 16 核总利用率仅 ~12% —— det/face/ocr 会话
#     intra_op=threads()（默认物理核夹 [4,8]）吃不满机器；
#   - 单张里还有一段串行 PIL 解码（4096px 原图数十 ms）夹在两次推理之间。
#   ⇒ 照片级并行让「下一张解码」与「当前张推理」重叠，并填补 ONNX 同步缝隙。
#     实测：python/bench/photo_parallel_bench.py（等价性 + 吞吐扫档）。
#
# 为什么安全（逐条已核实）：
#   - ONNX 会话 run() 线程安全（model_registry.run 只做只读查表 + sess.run）；
#   - face 落库已由 pipeline._FACE_STORE_LOCK 串行化（检测/对齐/编码在锁外）；
#   - ocr / tone / arbitrator 均为每调用局部状态，无共享可变状态；
#   - 惰性加载有 registry._lock（RLock）保护，并发首触发不会重复建会话。
# 语义说明：结果按输入顺序对齐（pool.map 保序），None（解码失败）语义逐字保持；
#   person_ids 允许置换 —— register() 分组结构不变，但「新人编号」分配顺序随
#   完成序，这是照片级并行的固有语义，不是缺陷。
# ---------------------------------------------------------------------------
_PHOTO_POOL: ThreadPoolExecutor | None = None


def _photo_pool() -> ThreadPoolExecutor:
    """模块级照片并行池（随进程常驻，不按请求重建）。P=1 时不使用（纯串行零开销）。"""
    global _PHOTO_POOL
    if _PHOTO_POOL is None:
        _PHOTO_POOL = ThreadPoolExecutor(
            max_workers=config.PHOTO_PARALLEL, thread_name_prefix="vcr-photo"
        )
    return _PHOTO_POOL


class JunkFaceRequest(BaseModel):
    """废片人脸腿请求：只算**这一批真正缺的**指标。

    · need_partial：还缺「半截人物」→ 才跑 YOLO 人物框
    · need_eyes / need_blur：还缺闭眼 / 人脸清晰度
    """
    paths: list[str]
    need_partial: bool = True
    need_eyes: bool = True
    need_blur: bool = True


@app.post("/junk_face_metrics")
def junk_face_metrics(req: JunkFaceRequest):
    """FEAT-237d：废片人脸腿的**瘦身**接口（不跑完整分类流水线）。

    与 `/classify_batch` 的区别：不跑 ArcFace、不写人物库、不跑 OCR 与仲裁；
    只算闭眼比例 / 人脸清晰度（+ 按需的半截人物）。指标口径与整链逐位一致
    （解码长边 1600，对齐 112 的 Laplacian），阈值不用改、历史数据不用作废。

    人脸 5 点优先从人物库读（扫描时已存），只有读不到才跑 SCRFD —— 这就是
    用户说的「已经检测过就直接读表」。
    """
    paths = req.paths[: config.BATCH_CHUNK_MAX]
    reg = get_registry()
    return {
        "results": junk_face.metrics_for_paths(
            paths,
            reg,
            need_partial=req.need_partial,
            need_eyes=req.need_eyes,
            need_blur=req.need_blur,
            store=get_store(),
        )
    }


@app.post("/classify_batch")
def classify_batch(req: ClassifyBatchRequest):
    # 批次由客户端控制（R3），此处仅做安全封顶，避免单次超大请求
    paths = req.paths[: config.BATCH_CHUNK_MAX]
    # 扫描方账号：人脸落库只在它自己的质心空间里匹配（多账号隔离）
    user_id = int(req.user_id or 0)
    results: list = []
    t_batch = time.perf_counter()
    registry = get_registry()
    level = max(1, int(config.PHOTO_PARALLEL))
    if level <= 1 or len(paths) <= 1:
        # P=1：纯串行路径，与旧版行为逐字一致（零线程开销）
        rs = [classify_one(p, registry, user_id=user_id) for p in paths]
    else:
        # P>1：块内照片并发；pool.map 保序；异常照旧向上抛（语义不变 → 500）
        rs = list(
            _photo_pool().map(lambda p: classify_one(p, registry, user_id=user_id), paths)
        )
    for p, r in zip(paths, rs):
        if r is None:
            results.append(
                ClassifyError(path=p, file_name=os.path.basename(p), error="无法读取图片").model_dump()
            )
        else:
            results.append(r.model_dump())
    # 4.1 观测：整批结束 → 打印「批总耗时 + 各通道均摊」（一行看清成本结构）
    #
    # P-OPT1：口径随通道并行调整。原来各通道是串行的，相加≈单张耗时；现在
    # tone 与 GPU 流并发，相加会**大于**单张耗时（重叠部分被算了两遍）。
    # 因此额外打印 wall 两项，让「为什么各通道加总 ≠ 单张耗时」一眼可解释：
    #   wall_gpu  每条腿实际阻塞在 GPU 流上的墙钟时间（det→face→ocr 全链）
    #   wall_wait 等 tone 收尾的剩余时间（常态≈0 说明 tone 已被完全重叠）
    #   tone      tone 的**实际计算耗时**（并发执行，不占关键路径）
    try:
        ms_batch = (time.perf_counter() - t_batch) * 1000.0
        stats, n = take_channel_stats()
        if n > 0:
            per = lambda k: stats.get(k, 0.0) / n  # noqa: E731
            _log(
                f"classify_batch 批={len(paths)}张 P={level} 用户={user_id} 总={ms_batch:.0f}ms "
                f"均摊 {ms_batch / max(len(paths), 1):.1f}ms/张 | "
                f"decode {per('decode'):.1f} · meta {per('meta'):.1f} · det {per('det'):.1f} · "
                f"tone {per('tone'):.1f}(并发) · ocr {per('ocr'):.1f} · face {per('face'):.1f}(命中 {stats.get('face_used', 0.0) / n * 100:.0f}%) · "
                f"eye {per('eye'):.2f} · "
                f"arb {per('arb'):.1f} | wall: gpu {per('wall_gpu'):.1f} · 等tone {per('wall_wait'):.1f} | "
                f"合计 {per('total'):.1f}ms/张"
            )
    except Exception:
        pass
    # 模型段级明细（det/ocr/face 各自的 预处理·前向·后处理 均摊，带实际调用次数）
    try:
        acc, cnt = timing.take()
        detail = timing.render_groups(acc, cnt, _MODEL_GROUPS)
        if detail:
            _log(f"classify_batch 模型段均摊 P={level} | {detail}")
    except Exception:
        pass
    return {"results": results}


# ---------------------------------------------------------------------------
# 语义（Chinese-CLIP 双塔，可选通道；模型缺失时 503，宿主侧降级）
# ---------------------------------------------------------------------------
@app.get("/embed_status")
def embed_status():
    """CLIP 子系统状态（含档位 / 拆分件 / tokenizer 就绪详情，不触发加载）。"""
    return get_embed_service().status()


@app.post("/embed_text")
def embed_text(req: EmbedTextRequest):
    try:
        vec = get_embed_service().embed_text(req.text)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, f"CLIP 文本编码失败（{type(e).__name__}: {e}）")
    return {"dim": int(vec.shape[0]), "embedding": [round(float(x), 6) for x in vec]}


@app.post("/embed_text_batch")
def embed_text_batch(req: EmbedTextBatchRequest):
    """批量文本 → 向量（语义分类：用户分类关键词 + 中性基线提示词一次编码）。

    单次封顶 64 条（一次前向即可完成），返回顺序与请求一致；
    单条失败不影响整批（错误内联）。
    """
    texts = [t for t in req.texts][:64]
    if not texts:
        return {"dim": 0, "results": []}
    svc = get_embed_service()
    try:
        vecs = svc.embed_texts(texts)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        # 必须变成「带 detail 的 JSON 错误」：裸 500 的 text/plain 响应体会让宿主
        # reqwest 解析失败（error decoding response body），用户侧只看到语义静默失效
        # （BUG-2026-0920-005）
        raise HTTPException(503, f"CLIP 文本编码失败（{type(e).__name__}: {e}）")
    return {
        "dim": int(vecs[0].shape[0]),
        "model": svc.tier_info()["id"],
        "results": [
            {"text": t, "embedding": [round(float(x), 6) for x in v]}
            for t, v in zip(texts, vecs)
        ],
    }


@app.post("/embed_batch")
def embed_batch(req: EmbedBatchRequest):
    svc = get_embed_service()
    try:
        if not svc.ready():
            # 未就绪时不阻塞首请求：ensure 同步拆图+加载（首次数十秒），仍失败则明确 503
            svc.ensure()
        if not svc.ready():
            raise HTTPException(503, f"CLIP 未就绪: {svc.status().get('error') or '模型缺失'}")
        paths = req.paths[: config.BATCH_CHUNK_MAX]
        out = svc.embed_images(paths)
        # 4.1 观测：解码 vs 推理两段拆分（判定该并行化解码还是优化推理）
        try:
            _s, summary = take_embed_stats()
            if summary:
                _log(f"embed_batch 批={len(paths)}张 | {summary}")
        except Exception:
            pass
        # 模型段级明细（PIL 解码 / CLIP 预处理 / 图像塔前向 各自均摊）
        try:
            acc, cnt = timing.take()
            # clip.fwd 是整批一次前向（批次唯一的物理作用域），需标注批合计并折算每张
            detail = timing.render_groups(acc, cnt, _CLIP_GROUPS,
                                          batch_keys=frozenset({"clip.fwd"}))
            if detail:
                _log(f"embed_batch 模型段均摊 | {detail}")
        except Exception:
            pass
        return {"results": out}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, f"CLIP 图像编码失败（{type(e).__name__}: {e}）")


# ---------------------------------------------------------------------------
# 人物注册表管理
# ---------------------------------------------------------------------------
@app.get("/persons")
def list_persons(user_id: int | None = None):
    """人物列表；传 user_id 时只返回该账号的人物（多账号隔离）。"""
    return {"persons": get_store().list_persons(user_id)}


@app.get("/persons/{pid}/avatar")
def person_avatar(pid: str, size: int = 96):
    """人物头像：取代表脸按 bbox 裁剪原图并缩放到 size×size JPEG。

    - 代表脸 = 该人物最早登记的一张脸（稳定不跳变）
    - 原图文件已被删除/无法读取 → 404（前端回退到编号占位样式）
    """
    import io
    import re

    import cv2
    from fastapi import Response

    face = get_store().representative_face(pid)
    if face is None:
        raise HTTPException(404, f"人物无登记人脸: {pid}")
    photo_path, bbox_raw = face
    if not os.path.isfile(photo_path):
        raise HTTPException(404, f"代表脸原图不存在: {photo_path}")
    nums = [int(v) for v in re.findall(r"-?\d+", bbox_raw)]
    if len(nums) < 4:
        raise HTTPException(500, f"bbox 格式异常: {bbox_raw}")
    x1, y1, x2, y2 = nums[:4]
    # 轻微外扩 12%，避免裁得太贴五官；并夹紧到图内
    bw, bh = max(x2 - x1, 1), max(y2 - y1, 1)
    dx, dy = int(bw * 0.12), int(bh * 0.12)
    img = cv2.imread(photo_path)
    if img is None:
        raise HTTPException(404, f"代表脸原图无法读取: {photo_path}")
    h, w = img.shape[:2]
    x1, y1 = max(0, x1 - dx), max(0, y1 - dy)
    x2, y2 = min(w, x2 + dx), min(h, y2 + dy)
    crop = img[y1:y2, x1:x2]
    if crop.size == 0:
        raise HTTPException(500, "人脸裁剪结果为空")
    side = max(size, 32)
    crop = cv2.resize(crop, (side, side), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", crop, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
    if not ok:
        raise HTTPException(500, "头像编码失败")
    return Response(content=buf.tobytes(), media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


@app.post("/persons/{pid}/rename")
def rename_person(pid: str, body: dict, user_id: int | None = None):
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name 不能为空")
    if not get_store().rename(pid, name, user_id):
        raise HTTPException(404, f"人物不存在: {pid}")
    return {"ok": True}


@app.post("/persons/merge")
def merge_persons(body: PersonMergeRequest, user_id: int | None = None):
    if not get_store().merge(body.target, body.source, user_id):
        raise HTTPException(400, "合并失败：人物不存在/相同或不属于该账号")
    return {"ok": True}


@app.get("/persons/emb_model")
def persons_emb_model(user_id: int | None = None):
    """人物库嵌入模型信息（宿主扫描前预检）。

    registered = 登记本库（或本账号）向量时用的模型；active = 当前将加载的模型。
    两者不一致 → 宿主应中止人脸识别并引导用户重建人物库（换模型即换向量空间，
    混聚 = 静默错挂/全员新建）。传 user_id 时按账号口径回答（每个账号可处在不同
    向量空间，一个重建过一个没重建）。
    """
    return get_store().emb_model_info(user_id)


@app.post("/persons/rebuild")
def persons_rebuild(user_id: int | None = None):
    """重建人物库：备份 persons.db 后清空人物（显式动作，需二次确认）。

    传 user_id → 只清该账号的 persons/faces（其他账号不受影响）；
    不传 → 清全库（单账号老语义/排障脚本）。

    返回 {backup, persons, faces}：备份路径与清掉的数量，供宿主日志与前端提示。
    重建后需全量重扫（覆盖模式）重新登记人脸；头像缓存由宿主负责清理。
    """
    return get_store().rebuild(user_id)


@app.post("/face/warmup")
def face_warmup():
    """触发人脸通道加载并回报真实就绪情况（宿主扫描前预检用）。

    为什么不看 /health：/health 是只读状态（绝不触发加载），人脸通道是惰性加载的，
    新进程里 face_ready 恒为 false——据此预检会误判。这里主动访问会话触发加载，
    再回报 {ready, det_ready, rec_ready, missing, model_dir, load_errors}。
    模型缺失时 ready=false 且 missing 给出确切文件名与目录（用户要的就是这两条信息）。
    """
    reg = get_registry()
    _ = reg.face_det  # 属性访问即触发惰性加载
    _ = reg.face_rec
    store = get_store()
    missing = store.missing_face_models()
    det_ready = reg.is_ready("face_det")
    rec_ready = reg.is_ready("face_rec")
    return {
        "ready": det_ready and rec_ready,
        "det_ready": det_ready,
        "rec_ready": rec_ready,
        "active": store.emb_model_info()["active"],
        "tier": config.active_face_tier(),
        "missing": missing,
        "model_dir": config.MODEL_DIR,
        "load_errors": reg.load_errors(),
    }


@app.get("/face/tiers")
def face_tiers():
    """人脸模型档位清单（高精度/轻量：是否已下载 / 当前生效 / 会话实测事实）。"""
    return get_registry().face_models_info()


@app.post("/face/tier")
def set_face_tier(req: FaceTierRequest):
    """切换人脸模型档位（未下载 / 未知档位返回 400）。

    与 /model（语义档位）同一套模式：登记 + 作废旧会话后立即返回，新档加载走后台线程
    （r50/det_10g 冷加载数秒，且档位切换会换向量空间 —— 由 meta.emb_model 守卫拦扫描，
    需用户先去「人物」页重建人物库）。
    """
    try:
        info = get_registry().begin_face_switch(req.name)
    except (ValueError, FileNotFoundError, RuntimeError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    threading.Thread(
        target=_finish_face_switch, args=(req.name,), name="vcr-face-switch", daemon=True
    ).start()
    return {"ok": True, "loading": True, **info}


def _finish_face_switch(name: str) -> None:
    """后台完成人脸档位切换（加载失败时下次访问会自动重试）。"""
    import sys

    ok = get_registry().finish_face_switch(name)
    print(f"[VCR] 人脸模型切换 {name}: {'完成' if ok else '失败'}", file=sys.stderr)


@app.delete("/persons/{pid}")
def delete_person(pid: str, user_id: int | None = None):
    if not get_store().delete(pid, user_id):
        raise HTTPException(404, f"人物不存在: {pid}")
    return {"ok": True}


def _rebuild_main_chain() -> None:
    """后台预热规则主链路（启动预加载与 GPU 切换后重建共用）。

    仅 det（每张图必经）；face/ocr 按需惰性加载，CLIP 由首次语义请求触发。
    """
    import sys

    try:
        st = get_registry().preload_main()
        print(f"[VCR] 规则主链路模型状态: {st}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"[VCR] 主链路模型加载失败: {e}", file=sys.stderr)


def _rebuild_all_channels() -> None:
    """后台重建 **四条** 规则通道（FEAT-136 加速分配切换后调用）。

    与 `_rebuild_main_chain` 的区别：换了设备分配后，每条腿都要按新分配重建，
    只预热 det 会让 face/ocr 拖到下一次扫描才生效 —— 用户会看到「切了但没变」。
    逐条 try：某条腿失败（比如 NPU 驱动掉线）不能拖死其余三条。
    """
    reg = get_registry()
    for name in ("det", "face_det", "face_rec", "ocr"):
        try:
            getattr(reg, name)
        except Exception as e:  # noqa: BLE001
            logutil.err(f"[VCR] 加速分配重建 {name} 失败: {type(e).__name__}: {e}")
    logutil.err(f"[VCR] 加速分配生效: {reg.accel_info()['effective']}")


def _quiet_proactor_noise() -> None:
    """Windows Proactor 事件循环在客户端 abrupt 断开（宿主健康探测短超时、
    进程被宿主收管结束）时会刷 ConnectionResetError(10054) 的 ERROR 日志。
    这类断连属正常现象，过滤以免刷屏（保留其他 asyncio 错误）。"""
    import logging

    class _ResetFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            if record.exc_info and record.exc_info[0] is ConnectionResetError:
                return False
            try:
                return "ConnectionResetError" not in record.getMessage()
            except Exception:  # noqa: BLE001
                return True

    logging.getLogger("asyncio").addFilter(_ResetFilter())


if __name__ == "__main__":
    import sys
    import threading

    port = int(os.environ.get("VCR_PORT", "8765"))

    # 模型后台预热（仅 det）：uvicorn 先绑定端口（/health 立即可达，加载中返回
    # ok=false，宿主进入 Loading 等待），模型在后台线程加载。
    _quiet_proactor_noise()
    threading.Thread(target=_rebuild_main_chain, name="vcr-preload", daemon=True).start()
    print(f"[VCR] 接口层启动 http://127.0.0.1:{port}", file=sys.stderr)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
