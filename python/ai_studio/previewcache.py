"""预览结果的磁盘缓存（「缓存地址」口径，FEAT-152 延伸）。

职责（只做一件事）：把一张已渲染的预览 JPEG 以一个**确定性键**原子落到应用私有缓存目录，
并按需查回路径；同时提供容量/时限清理。不参与像素计算、不认识计划结构、不碰 HTTP。

为什么单独成文件：
  - 预览主流程（`preview.py`）只负责「选计划 → 执行 → 输出」；落盘是另一件事，
    混进去会让 preview.py 同时承担「计算」和「IO 生命周期」，违反单文件单职责。
  - 桌面端指定应用私有目录下的 workshop-previews/，独立开发时回退到临时目录。

键 = 源文件路径 + mtime_ns/size + recipeId + 已解析计划 + 输出口径 + 质量。
源文件被改/换（mtime 或大小变）→ 键变 → 自然失效，无需手动删。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from typing import Any, Dict, Optional

from PIL import Image

_DEFAULT_DIRNAME = "lumaperch_preview_cache"
DEFAULT_MAX_BYTES = 300 * 1024 * 1024
DEFAULT_MAX_AGE_S = 7 * 24 * 3600

# 渲染口径版本：键里带一份，**改了「同一份计划渲染出什么」就必须 +1** ——
# 缓存按 LRU 活 7 天，不带版本的话升级后仍会把旧口径算出来的图当命中返回。
# v2：含人脸算子的预览从「原分辨率执行后缩图」改为「按原图脸宽判定后降采样执行」。
# v3：计划含改画布尺寸的算子（加边框 frame）时，输出前补一次缩放 —— 同一个键
#     从头到尾的产物尺寸变了，旧缓存必须失效。
_RENDER_VERSION = 3


def cache_dir() -> str:
    """缓存根目录（可用 LUMA_PREVIEW_CACHE_DIR 覆盖，便于测试）。不存在则创建。"""
    d = os.environ.get("LUMA_PREVIEW_CACHE_DIR") or os.path.join(
        tempfile.gettempdir(), _DEFAULT_DIRNAME
    )
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def cache_key(
    src_path: str,
    recipe_id: Optional[str],
    plan: Dict[str, Any],
    max_edge: int,
    quality: int = 88,
    extra: str = "",
) -> str:
    """确定性缓存键。源文件指纹取不到时退化为 '0:0'（此时必然 miss，不会拿旧图冒充新图）。

    `extra`：计划之外、但会影响渲染结果的输入指纹（FEAT-274 拼图素材表 ——
    同一张图、同一计划，托盘换成别的照片拼出来就不同，不进 key 会撞旧缓存）。
    """
    try:
        st = os.stat(src_path)
        stamp = f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        stamp = "0:0"
    payload = json.dumps(
        {
            "p": os.path.abspath(src_path),
            "s": stamp,
            "r": recipe_id or "",
            "plan": plan,
            "e": int(max_edge),
            "q": int(quality),
            "v": _RENDER_VERSION,
            "x": extra,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def lookup(key: str) -> Optional[str]:
    """缓存由本模块写成 JPEG。残缺的文件视为未命中，不阻塞重新渲染。"""
    p = os.path.join(cache_dir(), key + ".jpg")
    try:
        if os.path.islink(p):
            return None
        with open(p, "rb") as f:
            f.seek(-2, os.SEEK_END)
            if f.read(2) != b"\xff\xd9":
                return None
            f.seek(0)
            with Image.open(f, formats=["JPEG"]) as im:
                im.verify()
        return p
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


def _replace(src: str, dst: str, attempts: int = 6) -> None:
    """Windows 上多线程同时 replace 同一目标会短暂报 PermissionError（共享冲突）。

    os.replace 本身是原子的（要么旧内容要么新内容，不会读到半截），重试只解决
    「目标正被另一线程替换」的瞬时失败，不改变原子性。
    """
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.005 * (i + 1))


def store(img: Image.Image, key: str, quality: int = 88) -> str:
    """原子写入：先写 .tmp 再 os.replace，避免并发读到半截文件。返回最终路径。"""
    d = cache_dir()
    final = os.path.join(d, key + ".jpg")
    # 相同计划可能被两个工作线程同时预览，不能共享一个临时文件。
    fp = tempfile.NamedTemporaryFile(dir=d, suffix=".tmp", delete=False)
    try:
        with fp:
            img.convert("RGB").save(fp, "JPEG", quality=quality)
        _replace(fp.name, final)
    finally:
        if os.path.exists(fp.name):
            os.unlink(fp.name)
    return final


def sweep(max_bytes: int = DEFAULT_MAX_BYTES, max_age_s: int = DEFAULT_MAX_AGE_S) -> int:
    """按「超龄优先、其次最旧」清理，直到总量 <= max_bytes。返回删除个数。启动时调一次即可。"""
    d = cache_dir()
    now = time.time()
    entries = []
    for name in os.listdir(d):
        if not name.endswith(".jpg"):
            continue
        fp = os.path.join(d, name)
        try:
            st = os.stat(fp)
        except OSError:
            continue
        entries.append((st.st_mtime, st.st_size, fp))
    removed = 0
    total = sum(e[1] for e in entries)
    for mtime, size, fp in sorted(entries):  # 最旧在前
        if total <= max_bytes and (now - mtime) <= max_age_s:
            continue
        try:
            os.remove(fp)
            total -= size
            removed += 1
        except OSError:
            pass
    return removed


__all__ = ["cache_dir", "cache_key", "lookup", "store", "sweep",
           "DEFAULT_MAX_BYTES", "DEFAULT_MAX_AGE_S"]
