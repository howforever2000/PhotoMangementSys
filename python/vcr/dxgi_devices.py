"""DXGI 显示适配器枚举 —— 给 DirectML 挑对显卡（零第三方依赖，纯 ctypes）。

## 为什么需要这个文件

DirectML（ONNX Runtime 的 `DmlExecutionProvider`）用 `device_id` 指定适配器，
而这个 id 就是 **DXGI 工厂 `EnumAdapters1` 的序号**，顺序按 PCI 枚举 ——
带核显的机器上 index 0 往往是核显，独显排在后面。默认不传 `device_id`
（= 0）就变成「模型跑在核显上、独显闲着」：核显和 CPU 抢同一份内存带宽，
比独显慢一个量级，用户在任务管理器里一眼能看出显卡没在干活。

对策：枚举适配器 → 排除软件适配器（WARP）→ 在剩下的里取**专用显存最大**者 →
把 id 传给 DML。可用环境变量 `VCR_DML_DEVICE_ID` 硬指定（调试/多卡时留后门）。

选卡规则本身是纯函数 `pick()`，不碰硬件 —— 所以「核显优先的笔记本」「双独显工作站」
「只有 WARP 的虚拟机」「没有任何适配器的环境」都能靠单测回归，不需要真机。

## 已知约束

- 只处理 Windows（非 Windows 直接返回空表，调用方退化成旧行为）。
- 软件适配器（Microsoft Basic Render Driver）必须排除，否则纯 CPU 机器上
  DML 会把模型丢给 WARP（比 CPU 还慢）。
- 枚举失败一律返回空表、不抛 —— 本模块在主链路（模型加载）上，
  任何异常都不该让 det 起不来（同 BUG-2026-1101-001 的纪律）。
- 选中的适配器建会话失败时，由 model_registry 的降级链处理：
  指定独显 → 不指定（默认适配器）→ CPU。
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
from ctypes import wintypes

# DXGI_ADAPTER_FLAG_SOFTWARE（WARP / 基本渲染驱动）
_ADAPTER_FLAG_SOFTWARE = 0x2


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class _ADAPTER_DESC1(ctypes.Structure):
    _fields_ = [
        ("Description", wintypes.WCHAR * 128),
        ("VendorId", wintypes.UINT),
        ("DeviceId", wintypes.UINT),
        ("SubSysId", wintypes.UINT),
        ("Revision", wintypes.UINT),
        ("DedicatedVideoMemory", ctypes.c_size_t),
        ("DedicatedSystemMemory", ctypes.c_size_t),
        ("SharedSystemMemory", ctypes.c_size_t),
        ("AdapterLuid", _LUID),
        ("Flags", wintypes.UINT),
    ]


# {770aae78-f26f-4dba-a829-253c83d1b387}
_IID_IDXGIFACTORY1 = _GUID(
    0x770AAE78,
    0xF26F,
    0x4DBA,
    (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87),
)


def _call(ptr, index: int, restype, *argtypes):
    """按 vtable 序号取 COM 方法（IDXGIFactory1::EnumAdapters1 这类少数调用，不值得引 comtypes）。"""
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(vtbl[index])


def list_adapters() -> list[dict]:
    """枚举 DXGI 适配器（顺序即 DML 的 device_id）。失败返回 []。"""
    if sys.platform != "win32":
        return []
    try:
        dxgi = ctypes.WinDLL("dxgi.dll")
        create = dxgi.CreateDXGIFactory1
        create.restype = ctypes.c_long
        create.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        factory = ctypes.c_void_p()
        if create(ctypes.byref(_IID_IDXGIFACTORY1), ctypes.byref(factory)) != 0 or not factory:
            return []
        out: list[dict] = []
        try:
            enum = _call(factory, 12, ctypes.c_long, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p))
            get_desc1 = None
            idx = 0
            while True:
                adapter = ctypes.c_void_p()
                if enum(factory, idx, ctypes.byref(adapter)) != 0 or not adapter:
                    break
                try:
                    desc = _ADAPTER_DESC1()
                    get_desc1 = _call(adapter, 10, ctypes.c_long, ctypes.POINTER(_ADAPTER_DESC1))
                    if get_desc1(adapter, ctypes.byref(desc)) == 0:
                        out.append(
                            {
                                "index": idx,
                                "name": desc.Description,
                                "vendor_id": int(desc.VendorId),
                                "device_id": int(desc.DeviceId),
                                "dedicated_video_mb": int(desc.DedicatedVideoMemory // (1024 * 1024)),
                                "shared_system_mb": int(desc.SharedSystemMemory // (1024 * 1024)),
                                "software": bool(desc.Flags & _ADAPTER_FLAG_SOFTWARE),
                            }
                        )
                finally:
                    _call(adapter, 2, ctypes.c_ulong)(adapter)  # IUnknown::Release
                idx += 1
        finally:
            _call(factory, 2, ctypes.c_ulong)(factory)
        return out
    except Exception:  # noqa: BLE001  枚举失败不能影响模型加载
        return []


_LOCK = threading.Lock()
_CACHE: dict | None = None


def _file_override() -> str:
    """读 `current_accel.json` 里的 `dml_device_id`（打包版用户改不了环境变量时的出口）。

    坏文件/缺键一律当没写（本模块在任何时候都不能把模型加载弄挂）。
    """
    try:
        from . import config

        path = getattr(config, "ACCEL_CURRENT_PATH", "")
        if path and os.path.isfile(path):
            import json

            with open(path, encoding="utf-8") as f:
                v = (json.load(f) or {}).get("dml_device_id")
            if isinstance(v, int):
                return str(v)
            if isinstance(v, str):
                return v.strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def pick(adapters: list[dict], env_value: str = "") -> tuple[dict | None, str]:
    """从适配器表里选一块显卡（**纯函数**，不碰硬件 —— 换机器/多卡场景靠它回归）。

    选择规则（优先级从高到低）：
      1. 环境变量指定且命中 —— 用用户指定的（多卡机器上想钉哪块就钉哪块）
      2. 排除软件适配器（WARP / Microsoft Basic Render Driver）：
         DML 算在 WARP 上比 CPU 还慢，宁可退回默认
      3. 剩下的里取**专用显存最大**者：这就是「有独显就独显」——
         核显普遍报 0~128MB，独显报真实显存（实测 Arc A750 = 8098MB）
      4. 显存并列时取序号小的：结果稳定，不会这次选 A 下次选 B
      5. 一块非软件适配器都没有 / 枚举为空 → None（不指定，沿用 ORT 默认）

    返回 (选中的适配器 or None, 选它的理由)。
    """
    env_value = (env_value or "").strip()
    if env_value:
        hit = [a for a in adapters if str(a.get("index")) == env_value]
        if hit:
            return hit[0], "env:VCR_DML_DEVICE_ID"
        miss = f"env 指定了 {env_value} 但该适配器不存在，退回自动选择"
    else:
        miss = ""
    cands = [a for a in adapters if not a.get("software")]
    if not cands:
        return None, miss or ("仅软件适配器（WARP），不指定 device_id" if adapters else "无可用适配器")
    best = max(cands, key=lambda a: (a.get("dedicated_video_mb", 0), -a.get("index", 0)))
    return best, miss or "auto:最大专用显存"


def probe(force: bool = False) -> dict:
    """探测并缓存：{"device_id": int|None, "adapter": str, "adapters": [...], "reason": str}。

    `device_id is None` = 不指定，沿用 ORT 默认（适配器枚举不可用/只有软件适配器）。
    """
    global _CACHE
    with _LOCK:
        if _CACHE is not None and not force:
            return dict(_CACHE)
        adapters = list_adapters()
        chosen, reason = pick(
            adapters, os.environ.get("VCR_DML_DEVICE_ID", "").strip() or _file_override()
        )
        _CACHE = {
            "device_id": chosen["index"] if chosen else None,
            "adapter": chosen["name"] if chosen else "",
            "adapters": adapters,
            "reason": reason,
        }
        return dict(_CACHE)


def preferred_device_id() -> int | None:
    """DML 该用的 device_id；None = 不指定（沿用默认）。"""
    return probe()["device_id"]


def summary() -> dict:
    """给 /health 与 /gpu 用的可读摘要。"""
    p = probe()
    return {
        "device_id": p["device_id"],
        "adapter": p["adapter"],
        "reason": p["reason"],
        "adapters": p["adapters"],
    }
