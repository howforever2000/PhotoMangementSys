"""AI 创作微服务（FEAT-152）——接口层

分层（与 VCR 同构）：
  接口层  server.py（本文件，FastAPI 路由 + DTO 薄壳，无业务逻辑）
  预览    preview.py（单张同步预览：只跑本机算子 → 内存 JPEG data URL，不落盘）
  工作流  workflows/（journal / beauty / style_transfer / upscale）
  原语    providers/openai_compat.py（OpenAI 兼容调用）+ compose.py（Pillow 排版/PDF）
  预设    presets.py

启动：`python -m ai_studio.server`（由 Rust 拉进程，端口经 AI_STUDIO_PORT 注入）
健康：GET /health → {"ok":true,"api_version":1,"service":"ai-studio"}
"""
from __future__ import annotations

import os
import threading
import time

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool

from . import config, film_styles, jobs, previewcache
from . import preview as preview_service
from .logutil import elog, log
from .providers import openai_compat
from .schemas import DepthMapRequest, JobRequest, PreviewRequest, TestProviderRequest

app = FastAPI(title="AI Studio", docs_url=None, redoc_url=None)

# 启动时清理过期的预览磁盘缓存（超龄优先、其次最旧，直到 <= 300MB）。
try:
    previewcache.sweep()
except Exception:  # 缓存清理失败不能拖垮服务启动
    pass


@app.get("/health")
def health() -> dict:
    # gpu_filter：不主动探测（避免无卡机器上卡健康检查），只回报已知状态；
    # 首次滤镜调用会填充 device/backend/fallbacks 等字段。
    from .gpu import device as gpu_device

    return {
        "ok": True,
        "api_version": config.API_VERSION,
        "service": config.SERVICE_NAME,
        "gpu_filter": gpu_device.status(),
    }


@app.post("/shutdown")
def shutdown() -> dict:
    def _bye() -> None:
        time.sleep(0.3)
        os._exit(0)

    threading.Thread(target=_bye, daemon=True).start()
    return {"ok": True}


@app.post("/jobs")
def create_job(req: JobRequest) -> dict:
    job_id = jobs.create(req)
    return {"jobId": job_id}


@app.get("/jobs/{job_id}")
def job_status(job_id: str) -> dict:
    view = jobs.get(job_id)
    if view is None:
        raise HTTPException(status_code=404, detail="job not found")
    return view


@app.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict:
    return {"ok": jobs.cancel(job_id)}


@app.post("/preview")
async def preview_image(req: PreviewRequest) -> dict:
    """单张同步预览：本机算子 → 内存 JPEG data URL（不落盘）。

    必须 `run_in_threadpool`：本服务是单进程 uvicorn，图像处理是同步 CPU 活，
    在事件循环里直接跑会把并发的批量作业（提交 / 轮询 / 取消）一起卡住。
    业务编排全在 `preview.render`，本路由只做装配与 400 错误翻译。
    """
    try:
        # 拼图素材表（FEAT-274）：列表 → {下标: 路径}（托盘顺序即格子号）。
        photo_table = None
        if req.photoTable:
            photo_table = {i: p for i, p in enumerate(req.photoTable) if isinstance(p, str) and p} or None
        return await run_in_threadpool(
            preview_service.render,
            req.path,
            req.recipeId,
            req.paramsOverride,
            req.plan,
            req.maxEdge,
            False,  # want_path：LUT/预览默认不落盘，保持 data URL 口径
            bool(req.wantLut),
            photo_table,
        )
    except preview_service.PreviewError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    except HTTPException:
        raise
    except Exception as e:  # 兜底：接口层绝不把裸栈丢给 Rust/前端
        elog(f"预览失败 path={req.path} err={e}")
        raise HTTPException(status_code=400, detail=f"预览失败: {e}") from None


@app.post("/depth-map")
async def depth_map(req: DepthMapRequest) -> dict:
    """3D 打光台的 2.5D 深度网格：当前照片的粗 near 网格（0..1000 量化）。

    只跑本机深度模型，不建作业、不落盘；模型未就绪或读图失败一律 400，
    前端据此回退到通用演示场景。同步 CPU 活，跟预览一样丢线程池。
    """
    from . import depth as depth_service  # 惰性：不用 3D 台就不拉起 onnxruntime

    try:
        return await run_in_threadpool(depth_service.mesh, req.path, req.maxEdge)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    except Exception as e:
        elog(f"深度网格失败 path={req.path} err={e}")
        raise HTTPException(status_code=400, detail=f"深度网格失败: {e}") from None


@app.post("/providers/test")
def test_provider(req: TestProviderRequest) -> dict:
    p = req.provider
    return openai_compat.test_provider(req.kind, p.baseUrl, p.apiKey, p.model)


@app.get("/local/models")
def local_models() -> dict:
    """本地增强资源状态：大模型是否就绪 + 下载地址、内置 LUT 清单。

    供前端「本地模型」面板展示下载链接与「模型未就绪」提示。
    """
    models = []
    for m in config.LOCAL_MODELS:
        p = config.local_model_path(m["file"])
        exists = config.local_model_ready(m["file"])
        models.append(
            {
                **m,
                "path": p,
                "exists": exists,
                "sizeBytes": os.path.getsize(p) if exists else 0,
            }
        )
    luts = film_styles.catalog()
    return {
        "models": models,
        "luts": luts,
        "modelsDir": config.LOCAL_MODELS_DIR,
    }


def main() -> None:
    port = config.port()
    log(f"启动 AI 创作服务 port={port}")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
