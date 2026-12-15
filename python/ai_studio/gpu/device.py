"""WGSL(GPU) 计算设备层：探测 / 单例 / 串行锁 / 失败永久降级。

职责（只做一件事）：持有进程级唯一 GPU 设备，并提供 buffer 池 / 管线缓存。

为什么必须集中在这一层：
  - wgpu 不是每台机器都可用：老核显、虚拟机、远程桌面、只有软件适配器（WARP /
    llvmpipe）都会失败，或者比 numpy 还慢。任何失败都必须静默回退 CPU 路径，不能
    让预览/出片报错；
  - 预览（FastAPI run_in_threadpool）、批次 worker、工作流都可能并发进入 GPU。
    设备调用必须串行（与 ONNX 的 `gpu_lock.GPU_RUN_LOCK` 同一纪律）：
    `COMPUTE_LOCK` 只包 upload → dispatch → readback，不包解码/编码/落盘，
    这样 `parallel.map_photos` 的其它线程仍能推进 CPU 段；
  - 设备创建、着色器编译、buffer 池是进程级资源，必须单例。

开关：环境变量 `AI_STUDIO_GPU_FILTER`：
  - `auto`（默认）：能用就用；
  - `0`：强制关闭（走原 CPU 路径，逐字节不变）；
  - `1`：要求开启（探测失败也只是记日志并回退 CPU，不抛错给调用方）。
"""
from __future__ import annotations

import contextlib
import os
import threading
import time
from collections import OrderedDict

from ..logutil import elog, log

MODE_ENV = "AI_STUDIO_GPU_FILTER"

# 允许的后端：wgpu-native 在 Windows 上就是 Vulkan / DX12；Metal 同构保留。
_ALLOWED_BACKENDS = ("Vulkan", "D3D12", "Metal")

# 单块 buffer 上限（24MP RGBA = 96MB；给到 512MB 足以覆盖到 ~120MP 的单图缓冲）。
_MAX_BUFFER_BYTES = 512 * 1024 * 1024
# buffer 池总量上限（2GB 显存的卡不能只进不出）。
_POOL_BYTES_CAP = 640 * 1024 * 1024


class GpuUnavailable(RuntimeError):
    """GPU 计算不可用（无适配器 / 软件适配器 / 驱动错误 / 设备丢失）。"""


# ---------------------------------------------------------------- 全局状态
_state_lock = threading.Lock()
# 设备访问串行锁：只包裹**单个设备原语**（upload / dispatch / readback / 建 buffer / 建管线）。
# CPU 准备（打包 RGBA、1/4 图光晕 FFT、LUT 烘焙、PIL 蒙版羽化、unpack）必须在锁外并行。
COMPUTE_LOCK = threading.RLock()
# 同时持有 GPU 缓冲的算子数上限（显存闸）：批处理里 6~8 个 worker 各自持图
# ~200~500MB（24MP），2GB 卡会 OOM。默认 3，可用 AI_STUDIO_GPU_SLOTS 覆盖。
_GPU_SLOTS = threading.BoundedSemaphore(
    max(1, int(os.environ.get("AI_STUDIO_GPU_SLOTS", "3") or 3))
)

_dev = None                 # GpuDevice | None
_probed = False
_disabled_reason = ""       # 永久降级原因（本进程内不再重试）
_stats = {"calls": 0, "gpu_ms": 0.0, "fallbacks": 0}


def reset_state() -> None:
    """测试用：清空设备与降级状态。"""
    global _dev, _probed, _disabled_reason
    with _state_lock:
        if _dev is not None:
            try:
                _dev.destroy()
            except Exception:  # noqa: BLE001
                pass
        _dev = None
        _probed = False
        _disabled_reason = ""
        for k in _stats:
            _stats[k] = 0 if k == "calls" else (0.0 if k == "gpu_ms" else 0)


def mode() -> str:
    raw = str(os.environ.get(MODE_ENV, "") or "").strip().lower()
    if raw in ("0", "off", "false", "no"):
        return "off"
    if raw in ("1", "on", "true", "yes"):
        return "on"
    return "auto"


def filters_enabled() -> bool:
    """总开关：显式关闭或已永久降级 → False。"""
    return mode() != "off" and not _disabled_reason


def note_failure(e: BaseException, where: str = "") -> None:
    """任何 GPU 侧异常都走这里：记一次 fallback + 本进程内永久降级。"""
    global _disabled_reason
    _stats["fallbacks"] += 1
    msg = f"{type(e).__name__}: {e}"
    if not _disabled_reason:
        _disabled_reason = msg
        elog(f"[gpu] 计算通路失败，本次进程内回退 CPU：where={where or '-'} {msg}")
    else:
        elog(f"[gpu] 计算通路再次失败(已降级)：where={where or '-'} {msg}")


@contextlib.contextmanager
def compute_guard(where: str = ""):
    """算子级资源闸 + 计时：只限「同时持有 GPU 缓冲的算子数」，**不再整段持设备锁**。

    2026-12-16 重要修正：旧实现把 COMPUTE_LOCK 持到整个算子（含 CPU 准备：RGBA 打包、
    1/4 图光晕 FFT、LUT 烘焙、PIL 肤色蒙版、unpack）——批处理 6~8 个 worker 因此被
    完全串行化，导出张均耗时里的胶类/调色大片其实是 CPU 在排队。现在锁下沉到
    engine 的设备原语（各只几~几十 ms），CPU 准备并行；显存占用由本信号量封顶。
    """
    dev = get_device()
    t0 = time.perf_counter()
    with _GPU_SLOTS:
        yield dev
    _stats["calls"] += 1
    _stats["gpu_ms"] = round(_stats["gpu_ms"] + (time.perf_counter() - t0) * 1000.0, 1)


def get_device():
    """取（必要时创建）进程级设备；不可用时抛 `GpuUnavailable`。"""
    global _dev, _probed, _disabled_reason
    if _disabled_reason:
        raise GpuUnavailable(_disabled_reason)
    if mode() == "off":
        raise GpuUnavailable("AI_STUDIO_GPU_FILTER=0（已显式关闭）")
    with _state_lock:
        if _dev is not None:
            return _dev
        if _probed:  # 探测过且没拿到设备
            raise GpuUnavailable(_disabled_reason or "上次探测失败")
        _probed = True
        try:
            _dev = _create_device()
        except Exception as e:  # noqa: BLE001 —— 任何探测异常都转成降级理由
            _disabled_reason = f"{type(e).__name__}: {e}"
            elog(f"[gpu] 探测失败，回退 CPU 路径：{_disabled_reason}")
            raise GpuUnavailable(_disabled_reason) from None
        info = _dev.info
        log(
            f"[gpu] 启用 GPU 计算：{info.get('device')} / {info.get('backend_type')} / "
            f"{info.get('adapter_type')}"
        )
        return _dev


def available(probe: bool = True) -> bool:
    if not filters_enabled():
        return False
    if not probe:
        return _dev is not None
    try:
        get_device()
        return True
    except GpuUnavailable:
        return False


def status(probe: bool = False) -> dict:
    """给 /health 与日志用：不主动探测（避免在无卡机器上卡住健康检查）。"""
    if probe:
        available(probe=True)
    return {
        "mode": mode(),
        "enabled": filters_enabled(),
        "available": _dev is not None,
        "reason": _disabled_reason,
        "device": (_dev.info.get("device") if _dev is not None else ""),
        "backend": (_dev.info.get("backend_type") if _dev is not None else ""),
        "adapter_type": (_dev.info.get("adapter_type") if _dev is not None else ""),
        "calls": _stats["calls"],
        "gpu_ms": _stats["gpu_ms"],
        "fallbacks": _stats["fallbacks"],
    }


# ---------------------------------------------------------------- 设备实现
def _create_device():
    import wgpu

    adapter = wgpu.gpu.request_adapter_sync(power_preference="high-performance")
    if adapter is None:
        raise GpuUnavailable("没有可用的 WebGPU 适配器")
    info = dict(adapter.info)
    atype = str(info.get("adapter_type") or "")
    backend = str(info.get("backend_type") or "")
    # 软件适配器（WARP / llvmpipe / SwiftShader）比 numpy 还慢：必须拒掉，
    # 否则会「开了 GPU 反而更卡」。
    if atype.upper() == "CPU" or "software" in str(info.get("device") or "").lower():
        raise GpuUnavailable(f"只有软件适配器，拒绝使用：{info.get('device')}")
    if backend not in _ALLOWED_BACKENDS:
        raise GpuUnavailable(f"不支持的后端 {backend}（只接受 {_ALLOWED_BACKENDS}）")

    # 默认 WebGPU 下限里 storage binding 只有 128MB、buffer 只有 256MB —— 24MP 的
    # RGBA(96MB) 刚好卡边，50MP 就放不下。按适配器上限申请，并夹到自设上限。
    lim = dict(adapter.limits)
    required = {}
    for key, cap in (
        ("max-buffer-size", _MAX_BUFFER_BYTES),
        ("max-storage-buffer-binding-size", _MAX_BUFFER_BYTES),
    ):
        got = int(lim.get(key) or 0)
        if got > 0:
            required[key] = min(got, cap)
    kwargs = {"label": "lumaperch-gpu"}
    if required:
        kwargs["required_limits"] = required
    try:
        device = adapter.request_device_sync(**kwargs)
    except Exception:  # noqa: BLE001 —— 个别驱动不接受显式 limits，退回默认
        device = adapter.request_device_sync(label="lumaperch-gpu")

    # 探一次设备：拿不到 limits 或不能建 shader 就当作不可用，别等第一次滤镜才炸。
    limits = dict(getattr(device, "limits", {}) or {})
    dev = GpuDevice(wgpu, adapter, device, info, limits)
    dev.smoke_check()
    return dev


class GpuDevice:
    """设备 + buffer 池 + 管线缓存 + 纹理缓存。"""

    def __init__(self, wgpu, adapter, device, info, limits):
        self.wgpu = wgpu
        self.adapter = adapter
        self.device = device
        self.queue = device.queue
        self.info = info
        self.limits = limits
        self.max_buffer_bytes = int(
            limits.get("max-buffer-size", _MAX_BUFFER_BYTES) or _MAX_BUFFER_BYTES
        )
        self._pipes: dict = {}
        self._pool: dict = {}
        self._pool_bytes = 0
        self._lut_cache: "OrderedDict[str, object]" = OrderedDict()
        self._dummy = None

    # -- 基础能力 -----------------------------------------------------------
    def smoke_check(self) -> None:
        """编译一个最小 compute 管线并跑通 1×1 dispatch，确认设备真能算。"""
        wgsl = """
        @group(0) @binding(0) var<storage, read_write> buf: array<u32>;
        @compute @workgroup_size(1, 1, 1)
        fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
          if (gid.x == 0u) { buf[0] = buf[0] + 1u; }
        }
        """
        pipe = self.pipeline("__smoke__", wgsl)
        buf = self.acquire(4, self.wgpu.BufferUsage.STORAGE | self.wgpu.BufferUsage.COPY_DST
                           | self.wgpu.BufferUsage.COPY_SRC)
        try:
            self.queue.write_buffer(buf, 0, b"\x00\x00\x00\x00")
            bg = self.device.create_bind_group(
                layout=pipe.get_bind_group_layout(0),
                entries=[{"binding": 0, "resource": {"buffer": buf, "offset": 0, "size": 4}}],
            )
            enc = self.device.create_command_encoder()
            cp = enc.begin_compute_pass()
            cp.set_pipeline(pipe)
            cp.set_bind_group(0, bg)
            cp.dispatch_workgroups(1, 1, 1)
            cp.end()
            self.queue.submit([enc.finish()])
            raw = bytes(self.queue.read_buffer(buf)[:4])
            if int.from_bytes(raw, "little") != 1:
                raise GpuUnavailable("GPU 冒烟计算返回值不正确")
        finally:
            self.release(buf)

    def destroy(self) -> None:
        for bufs in list(self._pool.values()):
            for b in bufs:
                try:
                    b.destroy()
                except Exception:  # noqa: BLE001
                    pass
        self._pool.clear()
        self._pool_bytes = 0
        self._lut_cache.clear()
        self._pipes.clear()

    # -- 管线缓存 -----------------------------------------------------------
    def pipeline(self, key: str, wgsl: str, entry_point: str = "main"):
        with COMPUTE_LOCK:
            pipe = self._pipes.get(key)
            if pipe is not None:
                return pipe
            mod = self.device.create_shader_module(code=wgsl)
            pipe = self.device.create_compute_pipeline(
                layout="auto", compute={"module": mod, "entry_point": entry_point}
            )
            self._pipes[key] = pipe
            return pipe

    # -- buffer 池 ----------------------------------------------------------
    def acquire(self, nbytes: int, usage: int):
        """取一块至少 nbytes 的 buffer（同尺寸复用，避免每帧 create/destroy）。"""
        with COMPUTE_LOCK:
            key = (int(nbytes), int(usage))
            bucket = self._pool.get(key)
            if bucket:
                return bucket.pop()
            if int(nbytes) > self.max_buffer_bytes:
                raise GpuUnavailable(
                    f"单块 buffer {nbytes / 1048576:.0f}MB 超过设备上限 "
                    f"{self.max_buffer_bytes / 1048576:.0f}MB"
                )
            return self.device.create_buffer(size=int(nbytes), usage=usage)

    def release(self, buf) -> None:
        """归还 buffer；池超总量上限时直接销毁（2GB 卡不能只进不出）。"""
        with COMPUTE_LOCK:
            try:
                size = int(buf.size)
                usage = int(buf.usage)
            except Exception:  # noqa: BLE001
                return
            key = (size, usage)
            if self._pool_bytes + size > _POOL_BYTES_CAP:
                try:
                    buf.destroy()
                except Exception:  # noqa: BLE001
                    pass
                return
            bucket = self._pool.setdefault(key, [])
            if len(bucket) >= 3:
                try:
                    buf.destroy()
                except Exception:  # noqa: BLE001
                    pass
                return
            bucket.append(buf)
            self._pool_bytes += size

    def capacity(self, nbytes: int) -> bool:
        """设备能不能容纳单块 nbytes 的 storage buffer。"""
        return int(nbytes) <= self.max_buffer_bytes

    # -- 3D LUT 纹理（rgba16float + 三线性） --------------------------------
    def lut_texture(self, key: str, table_zyx: "object"):
        """按 key 缓存 3D LUT 纹理；`table_zyx` 形状 (N,N,N,3/4) float32，轴序 [z][y][x]。"""
        with COMPUTE_LOCK:
            hit = self._lut_cache.get(key)
            if hit is not None:
                self._lut_cache.move_to_end(key)
                return hit
        import numpy as np

        dev = self.device
        wgpu = self.wgpu
        arr = np.asarray(table_zyx)
        n = int(arr.shape[0])
        rgba = np.ones((n, n, n, 4), dtype=np.float16)
        rgba[..., :3] = arr[..., :3].astype(np.float16)
        with COMPUTE_LOCK:
            hit = self._lut_cache.get(key)
            if hit is not None:
                return hit
            tex = dev.create_texture(
                size=(n, n, n),
                dimension="3d",
                format="rgba16float",
                usage=wgpu.TextureUsage.TEXTURE_BINDING | wgpu.TextureUsage.COPY_DST,
            )
            self.queue.write_texture(
                {"texture": tex},
                rgba.tobytes(),
                {"bytes_per_row": n * 4 * 2, "rows_per_image": n},
                (n, n, n),
            )
            item = {"texture": tex, "view": tex.create_view(), "n": n}
            self._lut_cache[key] = item
            while len(self._lut_cache) > 12:
                _, old = self._lut_cache.popitem(last=False)
                try:
                    old["texture"].destroy()
                except Exception:  # noqa: BLE001
                    pass
            return item

    def sampler(self):
        with COMPUTE_LOCK:
            smp = getattr(self, "_sampler", None)
            if smp is None:
                smp = self.device.create_sampler(
                    mag_filter="linear",
                    min_filter="linear",
                    address_mode_u="clamp-to-edge",
                    address_mode_v="clamp-to-edge",
                    address_mode_w="clamp-to-edge",
                )
                self._sampler = smp
            return smp
