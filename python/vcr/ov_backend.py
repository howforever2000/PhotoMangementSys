"""OpenVINO 后端：把选定的 ONNX 通道交给 Intel NPU 执行（FEAT-135）。

为什么存在
----------
FEAT-133 只把 `clip_vision` 搬上 NPU，实测快 2.9× 但那条腿只占扫描 0.2% ⇒ 回退。
2026-11-02 在 53 张真实相册上的端到端实测发现**真正的杠杆不是「谁的 NPU 加速比高」**：

    DML 单队列才是 AI 腿的瓶颈（持锁占墙钟 98%，每张 116 次加锁；
    det_10g 单张 16ms，在 P=6 下次持锁实测 68~190ms）
    ⇒ 收益 ≈ 从 DML 队列里**拿走多少次加锁**，而不是单模型快多少毫秒。

所以本模块的服务对象是「加锁次数最多的那几条通道」：det（每张 1 次）、
ocr（约 72% 的图 1 次）、face_rec（有脸时每脸 1 次）。实测（53 张，P=6，threads=8）：

    cpu 145.2 / dml 85.7 / 三通道上 NPU 且不开 DML 43.0 / 三通道上 NPU + face_det 留 DML 38.4

三条硬约束（都是踩过的，不要「优化」掉）
----------------------------------------
1. **静态 shape 是硬前置条件，不是优化项**。NPU 编译器遇到动态维会
   `LLVM ERROR: Failed to infer result type(s)` 直接把**整个进程**带走，
   Python 侧 catch 不住（FEAT-133 实测触发两次）。⇒ 编译前显式 reshape，
   并且**先断言目标 shape 全是正整型**，让将来换模型时在 Python 层就炸，
   而不是在 NPU 驱动里静默 abort。
2. **通道形状必须从 `preprocess.py` 取，不能抄外部性能报告**。本仓库的 OCR
   喂的是 **640×640**（与 det 共用同一份 letterbox 缩放），公开报告普遍按 960 测。
   第一版按 960 写死 → 每张抛 shape 异常 → 被 `ocr_service` 的
   `except Exception` 吞成 `OcrOutcome(error=...)` → 通道根本没跑，
   探针却读到「ocr 变快了」，整体结论从 −20% 假变成 −55%。
3. **NPU 单队列**，必须串行（与 DML 一样），但**必须用另一把锁**：
   复用 `_GPU_RUN_LOCK` 会让 NPU 与 DML 互相串行，「两个独立引擎并行」立刻失效。

AMD / 非 Intel 机器
-------------------
OpenVINO 的 NPU 插件只认 Intel。`available()` 探测不到就返回不可用，
`config.OV_CHANNELS` 命中也会自动回落 ONNX Runtime —— **行为与今天逐字一致**。
"""
import importlib.util
import os
from pathlib import Path, PureWindowsPath
import shutil
import stat
import sys
import tempfile
import threading
import time
import zipfile
import zlib

import numpy as np

from . import config

# ---------------------------------------------------------------------------
# 运行时发现
#
# 依次检查解释器自带的包、显式 VCR_OV_PATH、产品组件。组件只加载 openvino 包，
# 不把解压目录或安装目录附加到 sys.path，避免其中的同名模块影响其他依赖。
_LOCK = threading.Lock()
_OV = None
_OV_ERROR = ""
_OV_SOURCE = ""
_DEVICE_LOCKS: dict[str, threading.Lock] = {}
_DEVICE_LOCK_GUARD = threading.Lock()


def device_lock(device: str) -> threading.Lock:
    """每台设备一把锁（NPU 与 DML 各一把，互不阻塞）。"""
    with _DEVICE_LOCK_GUARD:
        lk = _DEVICE_LOCKS.get(device)
        if lk is None:
            lk = _DEVICE_LOCKS[device] = threading.Lock()
        return lk


# ---------------------------------------------------------------------------
# 可选组件：运行时 zip 的解压
#
# Rust 只负责把一个 `.zip` 落到 `MODEL_DIR/_runtime/`（下载单元仍是「文件」，
# 不引入 zip 依赖与新的失败面）；解压交给 Python 标准库 `zipfile`，首次使用时做一次。
#
# 解压不迷信改名：Windows 上杀毒会在刚写完 DLL 时占句柄，`os.rename` 实测会抛
# `WinError 5`。所以策略是「改名失败不算失败」—— 直接用 `.partial` 目录跑，
# 下次启动再试改名，避免用户每次都要重下 13MB。
# ---------------------------------------------------------------------------
ZIP_NAME = "openvino-npu-win-x64.zip"   # 与 build_ov_runtime_zip.py 逐字一致
RT_DIR = "ovrt"


def _runtime_root() -> str:
    return os.path.abspath(os.path.join(config.MODEL_DIR, "_runtime"))


def _runtime_search_roots() -> list[str]:
    """仅兼容历史 <安装根目录>/vcr/models 布局。上两级只查固定文件名的 zip。"""
    root = Path(_runtime_root())
    models = root.parent
    roots = [str(root)]
    if models.name.lower() == "models" and models.parent.name.lower() == "vcr":
        roots.extend(str(p / "_runtime") for p in (models.parent, models.parent.parent))
    return roots


def _plain(path: Path, *, directory: bool = False) -> bool:
    """拒绝链接与 Windows 重解析点，文件还应非空。"""
    try:
        info = path.lstat()
    except OSError:
        return False
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    if directory:
        return stat.S_ISDIR(info.st_mode)
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def _is_runtime_dir(path: str) -> bool:
    """只有 libs/ 或空 __init__.py 的残留目录无法提供原生绑定。"""
    if not path:
        return False
    root = Path(path)
    pkg = root / "openvino"
    if not (_plain(root, directory=True) and _plain(pkg, directory=True)
            and _plain(pkg / "__init__.py")):
        return False
    try:
        return any(_plain(p) for suffix in (".pyd", ".so") for p in pkg.glob("_pyopenvino*" + suffix))
    except OSError:
        return False


def _unpack_runtime(archive: Path, dest: Path) -> None:
    """与 build_ov_runtime_zip.py 一致，只允许 openvino/ 下的普通文件和目录。"""
    with zipfile.ZipFile(archive) as zf:
        entries = zf.infolist()
        # 发布包约 45 MB（解压后），拒绝异常膨胀的组件。
        if len(entries) > 10000 or sum(e.file_size for e in entries) > 256 * 1024 * 1024:
            raise ValueError("OpenVINO 组件超出大小限制")
        for entry in entries:
            name = entry.orig_filename.replace("\\", "/")
            parts = name.removesuffix("/").split("/")
            mode = stat.S_IFMT(entry.external_attr >> 16)
            if (parts[0] != "openvino" or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or any(p in ("", ".", "..") or p.endswith((" ", ".")) or ":" in p or "\x00" in p
                           or PureWindowsPath(p).is_reserved() for p in parts)
                    or mode not in (0, stat.S_IFREG, stat.S_IFDIR)):
                raise ValueError("OpenVINO 组件包含无效路径")
            target = dest.joinpath(*parts)
            if name.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(entry) as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)


def ensure_runtime_extracted() -> str:
    """只在模型目录下解压，先验证完整性，再发布。无有效组件时交给 ORT。"""
    root = Path(_runtime_root())
    final = root / RT_DIR
    if os.path.lexists(root) and not _plain(root, directory=True):
        return ""
    if _is_runtime_dir(str(final)):
        return str(final)
    for base in _runtime_search_roots():
        archive = Path(base) / ZIP_NAME
        if not _plain(archive.parent, directory=True) or not _plain(archive):
            continue
        partial = None
        try:
            root.mkdir(parents=True, exist_ok=True)
            partial = Path(tempfile.mkdtemp(prefix=RT_DIR + ".partial-", dir=root))
            _unpack_runtime(archive, partial)
            if not _is_runtime_dir(str(partial)):
                continue
            try:
                # 旧目录可能只剩几个 DLL。先移走它，避免新旧二进制混用。
                if _is_runtime_dir(str(final)):
                    return str(final)
                if os.path.lexists(final):
                    if not _plain(final, directory=True):
                        continue
                    final.rename(partial.with_name(partial.name.replace(".partial-", ".incomplete-", 1)))
                partial.rename(final)
                return str(final)
            except OSError:
                # Windows 杀毒软件临时占用 DLL 时，本次仍可使用已校验的独立目录。
                ready, partial = str(partial), None
                return ready
        except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, zlib.error, EOFError):
            continue
        finally:
            if partial is not None:
                shutil.rmtree(partial, ignore_errors=True)
    return ""


def _candidate_paths():
    for path in os.environ.get("VCR_OV_PATH", "").split(os.pathsep):
        if path.strip():
            yield os.path.abspath(path.strip())
    yield ensure_runtime_extracted()


def _load_package(path: str):
    """按包路径加载，避免 namespace package 或失败的上个候选污染后续尝试。"""
    spec = importlib.util.spec_from_file_location("openvino", Path(path) / "openvino" / "__init__.py")
    if spec is None or spec.loader is None:
        raise ImportError("openvino 缺少模块加载器")
    ov = importlib.util.module_from_spec(spec)
    saved = {k: v for k, v in sys.modules.copy().items()
             if k == "openvino" or k.startswith("openvino.")}
    for key in saved:
        sys.modules.pop(key, None)
    sys.modules["openvino"] = ov
    try:
        spec.loader.exec_module(ov)
        if not callable(getattr(ov, "Core", None)):
            raise ImportError("openvino 缺少 Core")
        return ov
    except Exception:
        for key in list(sys.modules):
            if key == "openvino" or key.startswith("openvino."):
                sys.modules.pop(key, None)
        sys.modules.update(saved)
        raise


def load_runtime():
    """加载并缓存 (module | None, 错误串, 来源标记)，缺少 Core 的空包不能算成功。"""
    global _OV, _OV_ERROR, _OV_SOURCE
    with _LOCK:
        if _OV is not None or _OV_ERROR:
            return _OV, _OV_ERROR, _OV_SOURCE
        try:
            import openvino as ov
            if callable(getattr(ov, "Core", None)):
                _OV, _OV_SOURCE = ov, "installed"
                return _OV, "", _OV_SOURCE
        except Exception:
            pass
        detail = ""
        for path in _candidate_paths():
            if not _is_runtime_dir(path):
                continue
            try:
                _OV = _load_package(path)
                _OV_SOURCE = path
                return _OV, "", _OV_SOURCE
            except Exception as e:
                detail = f"（{type(e).__name__}: {e}）"
        expected = os.path.join(_runtime_root(), ZIP_NAME)
        _OV_ERROR = (f"OpenVINO 运行时未安装或组件损坏{detail}。请在模型管理中下载，"
                     f"或将离线包放到 {expected}，也可用 VCR_OV_PATH 指向运行时目录。")
        return None, _OV_ERROR, ""


_DEVINFO: dict | None = None


def probe_devices() -> dict:
    """探测可用设备（供 /health 与设置页如实上报）。

    结果缓存在进程内：`ov.Core()` 初始化是新一次插件加载（百毫秒级），
    而 /health 被宿主每 300ms 探测一次 —— 不缓存会把探活拖慢。
    """
    global _DEVINFO
    if _DEVINFO is not None:
        return _DEVINFO
    ov, err, src = load_runtime()
    if ov is None:
        _DEVINFO = {"installed": False, "error": err, "devices": [], "source": ""}
        return _DEVINFO
    try:
        core = ov.Core()
        _DEVINFO = {"installed": True, "error": "",
                    "devices": list(core.available_devices), "source": src}
    except Exception as e:  # noqa: BLE001
        _DEVINFO = {"installed": False, "error": f"{type(e).__name__}: {e}",
                    "devices": [], "source": src}
    return _DEVINFO


def available(device: str | None = None) -> bool:
    """该设备是否真的能用（不是「装了 openvino」就算能用）。"""
    dev = (device or config.OV_DEVICE).upper()
    info = probe_devices()
    if not info["installed"]:
        return False
    return any(str(d).upper() == dev for d in info["devices"])


# ---------------------------------------------------------------------------
# 编译缓存目录：NPU 首次编译 fp32 档可到 6s 级，落盘后毫秒级加载。
# 缓存键含设备与 shape，所以 reshape 变化会自然重建，不会读到脏 blob。
# ---------------------------------------------------------------------------
def cache_dir() -> str:
    d = config.OV_CACHE_DIR
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d


class OvChannel:
    """一条通道的 OpenVINO 编译模型，鸭子类型对齐 `ort.InferenceSession`。

    对齐它的原因：`ModelRegistry._session_facts()` / `_bench_feed()` /
    `benchmark()` 都在读 `get_providers()`、`get_inputs()`、`get_session_options()`，
    服务层（detector / face_service / ocr_service）则只调 `registry.run(key, tensor)`。
    把垫片做在这层，上层**一行都不用改**（FEAT-133 踩过：不给垫片会让
    「测速」按钮报「通道不可用」，形成自相矛盾的 UI）。
    """

    def __init__(self, key: str, path: str, device: str, shape: tuple[int, ...]):
        ov, err, _src = load_runtime()
        if ov is None:
            raise RuntimeError(err)
        self.key = key
        self.path = path
        self.device = device
        self.shape = tuple(shape)
        self._lock = device_lock(device)
        self.compile_s = 0.0

        core = ov.Core()
        core.set_property({"CACHE_DIR": cache_dir()})
        t0 = time.perf_counter()
        model = ov.convert_model(path)
        if len(model.inputs) != 1:
            # 多输入模型（如 CLIP 双塔）不在本模块服务范围：静态化策略要单独设计
            raise RuntimeError(f"{key} 输入数 {len(model.inputs)} != 1，未适配")
        inp = model.inputs[0]
        # 硬前置条件：静态 shape。全为正整数才允许编译（见模块 docstring 第 1 条）
        if not all(isinstance(d, int) and d > 0 for d in self.shape):
            raise ValueError(f"{key} 静态 shape 非法: {self.shape}")
        model.reshape({inp.get_any_name(): self.shape})
        self.cm = core.compile_model(model, device)
        self.compile_s = time.perf_counter() - t0
        self.input_name = inp.get_any_name()
        self._names = [o.get_any_name() for o in self.cm.outputs]
        self.calls = 0
        self.fails = 0

    # ---- ort.InferenceSession 的鸭子垫片 ----
    def get_providers(self) -> list[str]:
        return [f"OpenVINO:{self.device}"]

    def get_inputs(self) -> list:
        """只暴露 shape（不是 ORT 的 NodeArg）：`_bench_feed` 只读 name/shape。"""
        return [_FakeInput(self.input_name, list(self.shape))]

    def get_session_options(self):
        return _FakeOpts()

    def run(self, _output_names, feed: dict) -> list[np.ndarray]:
        """ORT 兼容入口：`sess.run(None, {name: tensor})` 的调用形态。"""
        tensor = feed.get(self.input_name)
        if tensor is None:
            tensor = next(iter(feed.values()))
        return self.infer(tensor)

    def infer(self, tensor: np.ndarray) -> list[np.ndarray]:
        try:
            with self._lock:            # NPU 单队列：串行
                res = self.cm({self.input_name: tensor})
        except Exception:
            self.fails += 1
            raise
        self.calls += 1
        return [np.asarray(res[n]) for n in self._names]


class _FakeInput:
    __slots__ = ("name", "shape", "type")

    def __init__(self, name: str, shape: list[int]):
        self.name = name
        self.shape = shape
        self.type = "tensor(float)"


class _FakeOpts:
    intra_op_num_threads = 0


def build(key: str, path: str, device: str | None = None) -> OvChannel | None:
    """按 config.OV_SHAPES 编译一条通道。

    返回 None = **不适用**（该通道不在名单 / 设备不可用 / 文件不在）；
    真的编译失败则**抛异常**，由调用方用 logutil 记下原因再回落 ORT ——
    不能在这里静默吞掉，否则就是 BUG-2026-1101 那一类「NPU 显示已启用但 0 占用」。
    """
    if key not in config.OV_SHAPES:
        return None
    dev = (device or config.OV_DEVICE).upper()
    if not available(dev):
        return None
    if not os.path.isfile(path):
        return None
    return OvChannel(key, path, dev, config.OV_SHAPES[key])
