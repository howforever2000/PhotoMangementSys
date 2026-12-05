"""ONNX 模型注册表：集中加载/持有会话，按需惰性初始化。

每个模型一个 session 槽位，缺失时该通道自动降级（is_ready=False），
主流程（人物检测）不依赖任何可选模型。

v5（语义分类）：分类模型（yolov8*-cls）、Places365 场景、花朵/食物专家槽位已删除；
新增「语义模型档位」切换（config.CLIP_MODEL_META：B/16 ↔ L/14-336），
供 UI 按硬件性能选择，与旧分类模型切换同一套异步交互（begin/finish）。
"""
import os
import threading
import time

import numpy as np
import onnxruntime as ort

from . import config
from . import dxgi_devices
from . import logutil
from . import ov_backend

# 模型加载失败后的冷却期（秒）：
# 冷启动瞬间的加载失败（显存/磁盘/驱动瞬时抖动）不应把该通道**永久**锁死
# （旧实现 _ready[key]=False 后 check-then-act 直接 return，通道活不过来）。
# 冷却期内不重试（避免 classify 每张图都重试一次加载），冷却期满后下次访问自动重试。
LOAD_RETRY_COOLDOWN = 30.0

# ---------------------------------------------------------------------------
# 点 4：GPU 会话进程内串行锁（BUG-2026-0923-001 的解法）
#
# DirectML 会话**非线程安全**：照片级并行 P≥2 时两个线程同时进 sess.run 会直接
# ACCESS_VIOLATION 段错误 —— 实测 GPU 模式 P=6 整批 RemoteDisconnected，
# bench 如实记为 CRASHED，旧结论只能退到「GPU 只能 P=1」，而 P=1 又输给 CPU P=6。
#
# 解法不是把 P 降回 1，而是「GPU 会话串行 + CPU 侧预处理/后处理保持 P 路并行」：
# 把 GPU 变成一个**单消费者队列**，解码、letterbox、归一化、NMS、人脸库写入
# 仍在锁外并发 —— 这正是文档点 4 的真命题。
#
# 为什么是进程内**全局**一把锁而不是每会话一把：
#   DML 各会话共享同一个 D3D 设备与命令队列，跨会话并发 run 同样不安全；
#   锁得越细只是把「段错误」换成驱动级的设备丢失/花屏，排查代价更高。
#
# 纪律：**锁只包住 sess.run**。绝不把预处理/后处理也圈进去 —— 那会把实测口径
# 变成「串行推理」，CPU 侧的 P 路并行收益就全没了（与 vcr/timing.py 同一条纪律）。
# 纯 CPU 会话不过这把锁，零开销。
# ---------------------------------------------------------------------------
_GPU_RUN_LOCK = threading.Lock()

# OV 设备不可用的告警只打一次（每通道各打一次会把日志刷满）
_OV_UNAVAIL_WARNED = False


def _session_providers(provs: list | None) -> tuple[list | None, int | None]:
    """把 provider 列表换成 ort 的 (name, options) 形式，顺手给 DML 钉上独显。

    BUG-2026-1204-003：不传 device_id 时 DML 用的是 DXGI 适配器 0 ——
    带核显的机器上那就是**核显**（实测本机 index 0 = Intel Graphics，
    index 1 = Arc A750；同一个 det 会话核显 18.7ms/次，独显 4.98ms/次）。

    为什么不能写死任何型号：选卡逻辑全在 `dxgi_devices.pick`（纯函数），
    按「排除 WARP → 专用显存最大 → 序号小的优先」挑，因此对 NVIDIA / AMD /
    双独显 / 只有核显 / 没有显卡 / 非 Windows 都成立：拿不到适配器表就返回
    (原列表, None) = 与改之前的行为完全一致。

    返回 (providers 参数, 绑定的 device_id or None)。第二个值供调用方做降级链：
    指定独显建会话失败时先退回「不指定」，再退 CPU。
    """
    if not provs:
        return provs, None
    did = dxgi_devices.preferred_device_id()
    if did is None:
        return list(provs), None
    out: list = []
    bound = False
    for p in provs:
        name = p[0] if isinstance(p, tuple) else p
        if name == "DmlExecutionProvider" and not isinstance(p, tuple):
            out.append((name, {"device_id": int(did)}))
            bound = True
        else:
            out.append(p)
    return out, (did if bound else None)


def clip_disk_bytes(paths: dict) -> int:
    """P20：双塔在磁盘上的**实算**体积之和（clip_vision.onnx + clip_text.onnx）。

    存在意义：让「档位体积」与「会话实测体积」能当场对账，不再各说各话。

    实测核过的三个口径（fp32 档）：

    1. `CLIP_MODEL_META[...]["bytes"]` = 753,665,706 B = 718.75 **MiB** = 753.7 **十进制 MB**；
    2. label 里原写死的「（719MB）」是 **MiB**，而 UI 算式 `bytes/1e6` 给的是
       **十进制 MB（754）** —— 两个单位并排，看起来像两个不同的体积；
    3. 会话实测 `file_size` = **clip_vision.onnx 单文件**（fp32 为 345.2 MB 十进制），
       与档位的**双塔合计**根本不是一个量（345 + 409 = 754 才对得上）。

    所以矛盾不在数值，而在**单位不统一 + 部分/整体不标**。本函数统一以磁盘实算
    + 十进制 MB 对外，UI 再把图塔/文本塔都列出来，两件事同时消解。
    未下载时返回 0（UI 回退到 `bytes` 展示下载成本）。
    """
    total = 0
    for key in ("vision", "text"):
        fp = paths.get(key)
        if fp and os.path.isfile(fp):
            try:
                total += os.path.getsize(fp)
            except OSError:
                pass
    return total


class ModelRegistry:
    def __init__(self):
        self._sessions: dict[str, ort.InferenceSession] = {}
        self._ready: dict[str, bool] = {}
        self._load_errors: dict[str, str] = {}
        # 最近一次加载失败时刻（monotonic），配合 LOAD_RETRY_COOLDOWN 做有限重试
        self._failed_at: dict[str, float] = {}
        # FEAT-053：会话实测事实（ORT 真实绑定的 provider / 源文件 / 输入元数据）。
        # 与 _sessions 同生命周期：会话被清空的场合必须同步 pop，否则上报的是旧会话。
        self._session_info: dict[str, dict] = {}
        # FEAT-051：默认强制 CPU（用户在 UI「检测 GPU → 启用加速」后再切 GPU）。
        # env VCR_PROVIDER=auto 可恢复自动探测。
        self._providers_sel: list[str] | None = ["CPUExecutionProvider"]
        self._gpu_forced_off = True
        # 会话加载/切换锁：后台预加载线程与 FastAPI 线程池并发访问会话槽位，
        # _load 的 check-then-act 必须串行。注意：is_ready / gpu_info 故意不加锁
        # （/health 每 300ms 被宿主探测，等加载锁会被阻塞数分钟 → 宿主误判不可达）。
        self._lock = threading.RLock()
        # FEAT-136：启用加速分配前的「全局 provider 状态」快照 ——
        # 关掉分配时必须原样恢复。否则 `_providers_sel` 已被复位成自动探测，
        # 而 fp32 档 CLIP 跟随 `_providers()` ⇒ 用户点了「关闭」却仍跑在 DirectML
        # （实测过：关闭后 clip_vision 依旧 ['DmlExecutionProvider', ...]）。
        self._accel_restore: tuple[bool, list[str] | None] | None = None
        if os.environ.get("VCR_PROVIDER", "").lower() == "auto":
            self._providers_sel = None
            self._gpu_forced_off = False

    @staticmethod
    def _session_facts(sess: ort.InferenceSession, path: str, cpu_fallback: bool,
                       opts: ort.SessionOptions | None = None) -> dict:
        """提取会话实测事实 —— 「确实在用 GPU / 确实换了模型」的铁证。"""
        try:
            provs = list(sess.get_providers())
        except Exception:  # noqa: BLE001
            provs = []
        try:
            inputs = sess.get_inputs()
            inp = inputs[0] if inputs else None
        except Exception:  # noqa: BLE001
            inp = None
        shape: list = []
        if inp is not None:
            shape = [d if isinstance(d, int) else str(d) for d in inp.shape]
        try:
            size: int | None = os.path.getsize(path)
        except OSError:
            size = None
        return {
            "file": os.path.basename(path),
            "file_path": path,
            "threads": int(opts.intra_op_num_threads) if opts is not None else None,
            "file_size": size,
            "providers": provs,
            "input_name": inp.name if inp is not None else None,
            "input_shape": shape,
            "input_type": inp.type if inp is not None else None,
            "cpu_fallback": cpu_fallback,
        }

    def _create_session(
        self,
        path: str,
        opts: ort.SessionOptions | None = None,
        providers: list[str] | None = None,
    ) -> tuple[ort.InferenceSession, bool]:
        """按 provider 候选创建会话；GPU 初始化失败回退纯 CPU 重试。

        providers 省略时用全局选择（GPU 开关）；CLIP 需要按档位覆盖
        （fp16 档固定 CPU，见 _clip_providers）。

        返回 (session, cpu_fallback)。回退仅对本会话生效并记录到实测信息，
        不改全局 provider 选择 —— 下次重建仍先尝试用户选择的 provider。
        """
        opts = opts or self._so()
        prov = providers if providers is not None else self._providers()
        pairs, did = _session_providers(prov)
        try:
            return ort.InferenceSession(path, sess_options=opts, providers=pairs), False
        except Exception as gpu_err:  # noqa: BLE001
            first = prov[0] if prov else ""
            first = first[0] if isinstance(first, tuple) else first
            if not prov or str(first).startswith("CPU"):
                raise
            # 降级链第 ①级：独显绑定可能被这台机器拒（驱动不认 device_id、
            # Optimus 下独显未上电、老 provider 不支持 provider_options）。
            # 退回「不指定适配器」—— 至少还是 GPU，只是可能跑了核显。
            if did is not None:
                try:
                    sess = ort.InferenceSession(
                        path, sess_options=opts, providers=list(prov)
                    )
                    logutil.err(
                        f"[VCR] 独显 device_id={did} 建会话失败，已退回默认适配器: {gpu_err}"
                    )
                    return sess, False
                except Exception as again:  # noqa: BLE001
                    gpu_err = again
            # 降级链第 ②级：GPU 完全不可用 → 纯 CPU（语义同改之前）
            # 同一条纪律（BUG-2026-1101-001）：诊断输出用 logutil，永不抛。
            # 旧写法在这里 `print(..., file=sys.stderr)`，宿主管道关闭时会抛
            # OSError(22)，把「回退 CPU 重试」这一步直接炸掉 —— 本函数是主链路，
            # 一旦抛错就连 det 都起不来。
            logutil.err(f"[VCR] GPU 会话创建失败（{first}），回退 CPU 重试: {gpu_err}")
            sess = ort.InferenceSession(
                path, sess_options=opts, providers=["CPUExecutionProvider"]
            )
            return sess, True

    # ------------------------------------------------------------------
    def _so(self) -> ort.SessionOptions:
        so = ort.SessionOptions()
        so.intra_op_num_threads = config.threads()
        so.inter_op_num_threads = 1
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        so.enable_mem_pattern = True
        if hasattr(ort, "ThreadPoolOptions"):
            so.threadpool_options = ort.ThreadPoolOptions()
        return so

    def _so_clip(self) -> ort.SessionOptions:
        """CLIP 会话专用 SessionOptions。

        - provider 由 _clip_providers() 决定（FEAT-137 起只剩 fp32 一档，跟随全局）
        - 图优化统一用 BASIC：全量图优化会在 vision 塔初始化时崩溃（BUG-2026-0910-006）
        - **线程数单独取 config.clip_threads()（默认 = 全局的一半）**：
          CLIP 只占扫描 0.2~0.3%，却与占 79% 的 AI 腿并发；让它拿满全局线程
          等于从主腿嘴里扇饭（FEAT-138）
        """
        so = self._so()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
        so.intra_op_num_threads = config.clip_threads()
        return so

    # ------------------------------------------------------------------
    # GPU 提供方选择（R3）
    # ------------------------------------------------------------------
    def _providers(self) -> list[str]:
        """返回优先提供方列表（GPU 优先，CPU 兜底）。"""
        if self._providers_sel is not None:
            return self._providers_sel
        available = ort.get_available_providers()
        pref: list[str] = []
        if config.VCR_PROVIDER != "cpu":
            for g in ("DmlExecutionProvider", "CUDAExecutionProvider"):
                if g in available:
                    pref.append(g)
                    break
        pref.append("CPUExecutionProvider")
        self._providers_sel = pref
        return pref

    def gpu_info(self) -> dict:
        """GPU 可行性探测：可用提供方、当前是否走 GPU、选中提供方。"""
        available = ort.get_available_providers()
        known_gpu = {
            "DmlExecutionProvider", "CUDAExecutionProvider", "ROCmExecutionProvider",
            "TensorrtExecutionProvider", "OpenVINOExecutionProvider",
        }
        gpu = [p for p in available if p in known_gpu]
        providers = self._providers()
        using_gpu = bool(providers) and providers[0] != "CPUExecutionProvider"
        return {
            "available": available,
            "gpu": gpu,
            "use_gpu": using_gpu,
            "provider": providers[0] if providers else "cpu",
            "forced_cpu": self._gpu_forced_off,
            "sessions": {k: v.get("providers", []) for k, v in self._session_info.items()},
            # 独显/核显：DML 的 device_id 与它实际绑定的适配器（"有独显就独显"）
            "dml": dxgi_devices.summary(),
        }

    # ------------------------------------------------------------------
    # FEAT-136：加速分配表（通道 → 设备）
    #
    # GPU（DirectML）与 NPU（OpenVINO）是两个独立引擎，能同时开工且不争资源，
    # 但各通道最优设备不同（det/ocr/face_rec → NPU；det_10g → GPU/CPU）。
    # 一个全局「GPU 开关」表达不了这件事，所以这里按通道取设备。
    # ------------------------------------------------------------------
    def _channels(self) -> dict[str, str]:
        """生效中的通道表（已归一化）。

        - auto：按硬件推荐
        - off：空
        - on：以持久化为准，但**新版本新增的可分配通道**（如 FEAT-141 的 `clip`）
          在旧文件里没有 → 按推荐值补上。否则它会静默回落到「旧的全局 provider」
          语义，UI 上就出现「勾了核显却写 CPU」这种对不上的状态。
        """
        s = config.accel_setting()
        if s["enabled"] is None:
            return self.auto_channels()
        if not s["enabled"]:
            return {}
        ch = dict(s["channels"])
        for k, v in self.default_channels().items():
            ch.setdefault(k, v)
        return ch

    def _device_of(self, key: str) -> str:
        """该通道被分配到的设备；"" = 未分配（沿用旧的全局 GPU 开关，行为不变）。

        FEAT-139：未表态（enabled is None）时按硬件推荐 = **默认开启加速**。
        理由：模型不该默认跑 CPU（CPU 要留给缩略图/EXIF/地点解码）。
        硬件不支持（既无 NPU 又无 DML）时推荐为空，效果等于未启用。
        """
        return self._channels().get(key, "")

    @staticmethod
    def _ort_providers_for(device: str) -> list[str] | None:
        """非 OV 设备的 ORT provider 列表；None = 交给旧的全局逻辑。"""
        if device == "CPU":
            return ["CPUExecutionProvider"]
        if device == "GPU":
            avail = ort.get_available_providers()
            for g in ("DmlExecutionProvider", "CUDAExecutionProvider"):
                if g in avail:
                    return [g, "CPUExecutionProvider"]
            # 分配了 GPU 但这台机器没有 → 回 CPU（不报错、不改分配）
            return ["CPUExecutionProvider"]
        return None

    def _load(self, key: str, paths: list[str], required: bool = False):
        with self._lock:
            if key in self._ready:
                if self._ready[key]:
                    return
                # 已就绪过则直接返回；上次失败则等冷却期满再重试一次
                if time.monotonic() - self._failed_at.get(key, 0.0) < LOAD_RETRY_COOLDOWN:
                    return
            attempted = False
            for p in paths:
                if os.path.isfile(p):
                    attempted = True
                    # FEAT-135/136：先试 OpenVINO（仅当该通道被分配到 NPU），
                    # 失败则**原样落到下面的 ONNX Runtime 分支** —— 语义必须等于「没开这个开关」。
                    ov_sess = self._try_ov(key, p)
                    if ov_sess is not None:
                        self._sessions[key] = ov_sess
                        self._ready[key] = True
                        self._session_info[key] = self._session_facts(
                            ov_sess, p, False, None
                        )
                        self._failed_at.pop(key, None)
                        self._load_errors.pop(key, None)
                        logutil.err(
                            f"[VCR] {key} 执行设备 = OpenVINO:{ov_sess.device} "
                            f"(编译 {ov_sess.compile_s:.2f}s, shape={ov_sess.shape})"
                        )
                        return
                    dev = self._device_of(key)
                    dev_prov = self._ort_providers_for(dev)
                    try:
                        # 会话选项必须显式创建并复用：既保证会话按当前线程数创建，
                        # 也让 _session_facts 上报的 threads 与实际绑定一致
                        opts = self._so()
                        sess, cpu_fallback = self._create_session(p, opts, dev_prov)
                        self._sessions[key] = sess
                        self._ready[key] = True
                        self._session_info[key] = self._session_facts(
                            sess, p, cpu_fallback, opts
                        )
                        self._failed_at.pop(key, None)
                        self._load_errors.pop(key, None)
                        return
                    except Exception as e:  # noqa: BLE001
                        logutil.err(
                            f"[VCR] 模型加载失败 {key} {p}: {type(e).__name__}: {e}"
                        )
                        self._load_errors[key] = f"{type(e).__name__}: {e}"
                        continue
            self._ready[key] = False
            self._failed_at[key] = time.monotonic()
            if not attempted:
                # 无任何文件命中（比加载报错更常见：模型未下载/路径口径不一致）
                prefix = "必需模型缺失" if required else "模型文件缺失"
                self._load_errors[key] = f"{prefix}: {paths}"

    def load_errors(self) -> dict[str, str]:
        """各通道最近一次加载失败原因（/health 暴露，供宿主日志定位「面板转圈」）。"""
        return dict(self._load_errors)

    # ------------------------------------------------------------------
    # FEAT-135：OpenVINO / NPU 后端
    # ------------------------------------------------------------------
    def _try_ov(self, key: str, path: str):
        """该通道是否该走 OpenVINO；不适用返回 None，编译失败记日志后返回 None。

        两条准入同时成立才走 OV：
          1. 该通道被分配到 NPU（或环境变量 VCR_OV_CHANNELS 显式列了它）
          2. 真的是 Intel + NPU 可用

        纪律：**不能用静默 except 吞掉编译失败的原因** —— 那就退化成
        BUG-2026-1101 那种「界面显示 NPU 已启用、NPU 占用恒为 0」。
        """
        dev = self._device_of(key)
        if dev != "NPU" and key not in config.OV_CHANNELS:
            return None
        global _OV_UNAVAIL_WARNED
        if not ov_backend.available("NPU"):
            if not _OV_UNAVAIL_WARNED:
                _OV_UNAVAIL_WARNED = True
                info = ov_backend.probe_devices()
                logutil.err(
                    f"[VCR] 通道分配到 NPU，但 NPU 不可用（installed={info['installed']} "
                    f"devices={info['devices']} error={info['error'] or '-'}），"
                    f"这些通道回落 ONNX Runtime"
                )
            return None
        try:
            return ov_backend.build(key, path, "NPU")
        except Exception as e:  # noqa: BLE001
            logutil.err(
                f"[VCR] {key} OpenVINO 编译失败，回落 ONNX Runtime: "
                f"{type(e).__name__}: {e}"
            )
            return None

    # ------------------------------------------------------------------
    # FEAT-136：加速分配
    # ------------------------------------------------------------------
    def default_channels(self) -> dict[str, str]:
        """推荐分配（UI 一键加速用）：能上 NPU 的给 NPU，剩下的给 GPU，最后 CPU。

        刻意不让 GPU 空着：在本机它接管 face_det（det_10g，NPU 上 116.5ms，
        比 DML 的 16.5ms 慢 7 倍）—— GPU 与 NPU 同时有活干，且两者不抢队列。

        FEAT-141 / 2026-11-03 用户定调：**勾上核显时，语义索引默认也走核显**。
        依据（`\".pi/clip_device_probe.py`，两轮各 200 张全新建档）：CLIP 在核显上
        自己快 1.4~1.8x，但它整批编码会长时间占住 DML 队列，把 AI 腿拖慢
        30~70%。所以它是“默跟随、可单独改回 CPU”：
        全新建档 / 首次导入大相册 → 核显更快；只做增量重扫 → 点那一行改回 CPU。
        """
        npu_ok = ov_backend.available("NPU")
        dml_ok = any(p in ort.get_available_providers()
                     for p in ("DmlExecutionProvider", "CUDAExecutionProvider"))
        out: dict[str, str] = {}
        for k in config.CHANNEL_KEYS:
            if k == "clip":
                # 语义索引跟核显走（没核显就 CPU）
                out[k] = "GPU" if dml_ok else "CPU"
            elif npu_ok and k in config.OV_SHAPES:
                out[k] = "NPU"
            elif dml_ok:
                out[k] = "GPU"
            else:
                out[k] = "CPU"
        return out

    def auto_channels(self) -> dict[str, str]:
        """auto 模式的分配（缓存）：没有可用引擎时返回空 = 不改任何东西。"""
        cached = getattr(self, "_auto_channels", None)
        if cached is None:
            d = self.default_channels()
            # 全是 CPU = 这台机器没有可加速的引擎，别把四个通道都钉成 CPU
            # （钉了会让旧 GPU 开关失效，属于“静默改行为”）
            cached = {} if all(v == "CPU" for v in d.values()) else d
            self._auto_channels = cached
        return cached

    def accel_info(self) -> dict:
        """加速分配现状（/health 与设置页用）：想给什么、实际跑在什么上。"""
        s = config.accel_setting()
        devs = ov_backend.probe_devices()
        npu_ok = ov_backend.available("NPU")
        dml_ok = "DmlExecutionProvider" in ort.get_available_providers()
        auto = s["enabled"] is None
        channels = self._channels() if auto else self._channels()
        effective: dict[str, str] = {}
        for k in config.CHANNEL_KEYS:
            # clip 是伪通道：实际看 clip_vision 会话（双塔同一套 provider 规则）
            sess_key = "clip_vision" if k == "clip" else k
            provs = (self._session_info.get(sess_key) or {}).get("providers") or []
            if not provs:
                effective[k] = "" if not self.is_ready(sess_key) else "?"
            elif any(str(p).startswith("OpenVINO:") for p in provs):
                effective[k] = "NPU"
            elif any(not str(p).startswith("CPU") for p in provs):
                effective[k] = "GPU"
            else:
                effective[k] = "CPU"
        return {
            "enabled": bool(channels) if auto else s["enabled"],
            # mode：auto（未表态，按硬件推荐）/ on（用户显式开）/ off（用户显式关）
            "mode": "auto" if auto else ("on" if s["enabled"] else "off"),
            "channels": channels,
            "source": s["source"],
            "defaults": self.default_channels(),
            "effective": effective,
            "available": {"NPU": npu_ok, "GPU": dml_ok, "CPU": True},
            # BUG-2026-1204-003：DirectML 到底绑的是哪块显卡（核显 / 独显）——
            # 不在 UI 上露出来，用户只能去任务管理器里猜。
            "dml": dxgi_devices.summary(),
            # 设置页的候选（已滤掉 WARP）：用户想自己钉核显/独显时选它
            "dml_choices": dxgi_devices.selectable(),
            "dml_pinned": config.dml_device_setting(),
            "ov": {"installed": devs["installed"], "devices": devs["devices"],
                   "error": devs["error"], "source": devs["source"]},
            "compiled": {k: round(v.compile_s, 2)
                         for k, v in self._sessions.items()
                         if isinstance(v, ov_backend.OvChannel)},
        }

    def set_dml_device(self, device_id: int | None) -> dict:
        """钉住 DirectML 用哪块显卡（None = 自动按显存挑独显）。

        为什么需要这个入口：自动规则只能保证「优先独显」，但双卡/双独显机器上
        用户可能想指定另一块（或故意用核显省电）。开箱不能只有环境变量一条路 ——
        打包版用户改不了环境变量。

        落盘 → 强刷探测缓存 → 重建会话（device_id 只在建会话时生效，不重建不生效）。
        """
        with self._lock:
            config.set_dml_device(device_id)
            dxgi_devices.probe(force=True)
            self._reload_all()
        return self.accel_info()

    def set_accel(self, enabled: bool, channels: dict[str, str] | None = None) -> dict:
        """写入加速分配并重建全部会话（enabled=False = 回到旧的全局开关语义）。"""
        with self._lock:
            ch = channels if channels is not None else self.default_channels()
            config.set_accel_setting(enabled, ch)
            # 用户一旦表态，auto 缓存作废（下次按文件走）
            self._auto_channels = None
            if enabled:
                if self._accel_restore is None:
                    self._accel_restore = (self._gpu_forced_off,
                                           list(self._providers_sel) if self._providers_sel else None)
                # 分配表生效时，旧开关的「强制 CPU」不能再把 GPU 通道押回 CPU
                self._gpu_forced_off = False
                self._providers_sel = None
            elif self._accel_restore is not None:
                # 关闭 = 回到启用前的全局状态（含 fp32 档 CLIP 到底跟不跟 GPU）
                self._gpu_forced_off, restore = self._accel_restore
                self._providers_sel = list(restore) if restore else None
                self._accel_restore = None
            global _OV_UNAVAIL_WARNED
            _OV_UNAVAIL_WARNED = False   # 允许换分配后重新告警
            self._reload_all()
        return self.accel_info()

    def ov_info(self) -> dict:
        """OV 后端现状（/health 用）：想接哪些通道、实际接上了哪些。"""
        dev = ov_backend.probe_devices()
        on_ov = sorted(k for k, v in self._sessions.items()
                       if isinstance(v, ov_backend.OvChannel))
        return {
            "channels": list(config.OV_CHANNELS),
            "device": config.OV_DEVICE,
            "installed": dev["installed"],
            "devices": dev["devices"],
            "available": bool(dev["installed"]) and any(
                str(d).upper() == config.OV_DEVICE for d in dev["devices"]),
            "source": dev["source"],
            "error": dev["error"],
            "active": on_ov,
            "sessions": {k: v.get("providers") for k, v in self._session_info.items()},
        }

    # ------------------------------------------------------------------
    # 规则通道
    # ------------------------------------------------------------------
    @property
    def det(self) -> ort.InferenceSession | None:
        self._load("det", [os.path.join(config.MODEL_DIR, config.DET_MODEL)])
        return self._sessions.get("det")

    @property
    def face_det(self) -> ort.InferenceSession | None:
        self._load("face_det", [os.path.join(config.MODEL_DIR, m) for m in config.face_det_models()])
        return self._sessions.get("face_det")

    @property
    def face_rec(self) -> ort.InferenceSession | None:
        self._load("face_rec", [os.path.join(config.MODEL_DIR, m) for m in config.face_rec_models()])
        return self._sessions.get("face_rec")

    @property
    def ocr(self) -> ort.InferenceSession | None:
        self._load("ocr", [os.path.join(config.MODEL_DIR, config.OCR_MODEL)])
        return self._sessions.get("ocr")

    # FEAT-237：闭眼小模型（可选，45KB）。缺失时 eye_service 按未测降级，不阻塞主链路
    @property
    def eye_closed(self) -> ort.InferenceSession | None:
        self._load("eye_closed", [os.path.join(config.MODEL_DIR, config.EYE_CLOSED_MODEL)])
        return self._sessions.get("eye_closed")

    def _clip_providers(self) -> list[str]:
        """CLIP 双塔的 provider：按「加速分配」里 `clip` 那一项决定。

        历史：FEAT-137 之前这里是「fp16 档硬钉 CPU」（fp16 在 DML 上有算子级
        数值 bug，BUG-2026-0910-006）；fp16 档下线后那道特例删了，改用全局
        provider —— 但那留下一个**隐式状态**：CLIP 到底在 CPU 还是 DML 取决于
        「用户有没有点过加速开关」（set_accel 会把 _providers_sel 复位成自动探测），
        UI 里根本看不到。FEAT-141 把 `clip` 摆上分配表，这里按表执行。

        `clip` 只能取 CPU / GPU：NPU 不接管它 —— OpenVINO 只编 det/ocr/face_rec
        三个已静态化的通道（config.OV_SHAPES），CLIP 双塔是可变 batch 的整图。
        分配到 NPU 时回落核显（有的话）否则 CPU。
        """
        dev = self._device_of("clip")
        if dev == "CPU":
            return ["CPUExecutionProvider"]
        if dev in ("GPU", "NPU"):
            return self._ort_providers_for("GPU") or ["CPUExecutionProvider"]
        # 未分配：沿用旧的全局 provider 语义（与 FEAT-141 之前逐字一致）
        return self._providers()

    # ------------------------------------------------------------------
    # 语义双塔（当前档位）：拆分件由 embed_service.ensure() 生成
    # ------------------------------------------------------------------
    @property
    def clip_vision(self) -> ort.InferenceSession | None:
        p = config.clip_paths()
        with self._lock:
            if "clip_vision" not in self._ready:
                try:
                    sess, cpu_fb = self._create_session(p["vision"], self._so_clip(), self._clip_providers())
                    self._sessions["clip_vision"] = sess
                    self._ready["clip_vision"] = True
                    self._session_info["clip_vision"] = self._session_facts(sess, p["vision"], cpu_fb, self._so_clip())
                except Exception as e:  # noqa: BLE001
                    self._load_errors["clip_vision"] = str(e)
                    self._ready["clip_vision"] = False
        return self._sessions.get("clip_vision")

    @property
    def clip_text(self) -> ort.InferenceSession | None:
        p = config.clip_paths()
        with self._lock:
            if "clip_text" not in self._ready:
                try:
                    sess, cpu_fb = self._create_session(p["text"], self._so_clip(), self._clip_providers())
                    self._sessions["clip_text"] = sess
                    self._ready["clip_text"] = True
                    self._session_info["clip_text"] = self._session_facts(sess, p["text"], cpu_fb, self._so_clip())
                except Exception as e:  # noqa: BLE001
                    self._load_errors["clip_text"] = str(e)
                    self._ready["clip_text"] = False
        return self._sessions.get("clip_text")

    def load_error(self, key: str) -> str:
        return self._load_errors.get(key, "")

    # ------------------------------------------------------------------
    def _gpu_backed(self, key: str) -> bool:
        """该会话是否真绑到非 CPU provider（决定 run 是否过 GPU 串行锁）。

        读的是 **ORT 实测绑定**的 provider（_session_facts 从 sess.get_providers()
        取的），不是用户请求的 provider —— 用户开了 GPU 但加载回退到 CPU 时
        不该白持锁（这也是 /health 会话表能看到的同一份事实）。

        facts 缺失时**保守当作 GPU**：错锁的代价只是串行一档，漏锁的代价是段错误
        （BUG-2026-0923-001 直接把整批扫描打死）。正常路径下 CPU 会话的 facts
        恒为 ['CPUExecutionProvider']，不会白持锁。
        """
        info = self._session_info.get(key)
        if info is None:
            return True
        # OpenVINO 通道自带设备锁（NPU 一把、与 DML 不共享），不能再套 _GPU_RUN_LOCK
        # —— 套上就等于让 NPU 和 DML 互相串行，「两个独立引擎」这句话立刻失效。
        if isinstance(self._sessions.get(key), ov_backend.OvChannel):
            return False
        provs = info.get("providers")
        if not provs:
            return True
        return any(not str(p).startswith("CPU") for p in provs)

    def run(self, key: str, tensor) -> list[np.ndarray]:
        sess = self._sessions[key]
        if isinstance(sess, ov_backend.OvChannel):
            return sess.infer(tensor)      # 锁在 OvChannel 内部（按设备）
        if self._gpu_backed(key):
            with _GPU_RUN_LOCK:
                return sess.run(None, {sess.get_inputs()[0].name: tensor})
        return sess.run(None, {sess.get_inputs()[0].name: tensor})

    def run_clip_vision(self, pixel_values: np.ndarray) -> np.ndarray:
        """图像塔前向 → (N,dim) fp32（fp16 图输出已 cast 回 fp32）。"""
        sess = self._sessions["clip_vision"]
        feed = {sess.get_inputs()[0].name: pixel_values}
        if self._gpu_backed("clip_vision"):
            with _GPU_RUN_LOCK:
                return sess.run(None, feed)[0].astype(np.float32)
        return sess.run(None, feed)[0].astype(np.float32)

    def run_clip_text(self, input_ids: np.ndarray, attention_mask: np.ndarray) -> np.ndarray:
        """文本塔前向 → (N,dim) fp32。"""
        sess = self._sessions["clip_text"]
        feed = {
            sess.get_inputs()[0].name: input_ids,
            sess.get_inputs()[1].name: attention_mask,
        }
        if self._gpu_backed("clip_text"):
            with _GPU_RUN_LOCK:
                return sess.run(None, feed)[0].astype(np.float32)
        return sess.run(None, feed)[0].astype(np.float32)

    # ------------------------------------------------------------------
    # FEAT-053：固定张量测速 —— CPU/GPU 真实加速比一键对比
    # ------------------------------------------------------------------
    def _bench_feed(self, key: str, sess: ort.InferenceSession) -> dict:
        """按通道构造固定输入（CLIP 双塔输入不同，其余图像模型一律 1x3xSxS）。"""
        if key.startswith("clip_"):
            p = config.clip_paths()
            if key == "clip_vision":
                return {sess.get_inputs()[0].name:
                        np.random.randn(1, 3, int(p["size"]), int(p["size"])).astype(np.float32)}
            ids = np.ones((1, int(p["max_len"])), dtype=np.int64)
            return {sess.get_inputs()[0].name: ids, sess.get_inputs()[1].name: np.ones_like(ids)}
        inp = sess.get_inputs()[0]
        shape: list[int] = []
        for i, d in enumerate(inp.shape):
            if isinstance(d, int) and d > 0:
                shape.append(d)
            elif i == 0:
                shape.append(1)
            elif i == 1:
                shape.append(3)
            else:
                shape.append(224)
        return {inp.name: np.random.randn(*shape).astype(np.float32)}

    def _bench_session(self, key: str, threads: int | None):
        """取（或临时创建）用于测速的会话；threads=None 用已加载会话。

        临时会话不写入 _sessions：测速只是"试一试"，不该改变运行态（对齐"不改设置也能对比"的诉求）。
        """
        if threads is None:
            with self._lock:
                sess = self._sessions.get(key)
                if sess is None:
                    _ = getattr(self, key, None)
                    sess = self._sessions.get(key)
            return sess
        n = max(config.THREADS_MIN, min(config.THREADS_MAX, int(threads)))
        if key == "clip_vision":
            p, optmaker, provs = config.clip_paths()["vision"], self._so_clip, self._clip_providers()
        elif key == "clip_text":
            p, optmaker, provs = config.clip_paths()["text"], self._so_clip, self._clip_providers()
        else:
            calls = {
                "det": (config.DET_MODEL, None), "ocr": (config.OCR_MODEL, None),
                "face_det": (config.face_det_models()[0], None),
                "face_rec": (config.face_rec_models()[0], None),
            }
            if key not in calls:
                raise RuntimeError(f"未知通道: {key}")
            p, optmaker, provs = os.path.join(config.MODEL_DIR, calls[key][0]), self._so, self._providers()
        if not os.path.isfile(p):
            raise RuntimeError(f"通道 {key} 模型缺失: {p}")
        opts = optmaker()
        opts.intra_op_num_threads = n
        try:
            return ort.InferenceSession(
                p, sess_options=opts, providers=_session_providers(provs)[0]
            )
        except Exception:  # noqa: BLE001  临时测速失败不阻断：先退默认适配器，再退 CPU
            try:
                return ort.InferenceSession(p, sess_options=opts, providers=list(provs))
            except Exception:  # noqa: BLE001
                return ort.InferenceSession(p, sess_options=opts, providers=["CPUExecutionProvider"])

    def benchmark(self, key: str = "det", runs: int = 10, warmup: int = 2,
                  threads: int | None = None) -> dict:
        """预热后计时 N 次推理，输出平均/最快/最慢毫秒与实测 provider。

        测速在锁外进行：会话是不可变对象（切换 = 整体换引用），持锁计时
        反而会被并发模型加载阻塞导致读数失真。
        """
        runs = max(1, min(int(runs), 50))
        warmup = max(0, min(int(warmup), 10))
        sess = self._bench_session(key, threads)
        if sess is None:
            raise RuntimeError(f"通道 {key} 不可用，无法测速")
        feed = self._bench_feed(key, sess)
        for _ in range(warmup):
            sess.run(None, feed)
        times: list[float] = []
        for _ in range(runs):
            t0 = time.perf_counter()
            sess.run(None, feed)
            times.append((time.perf_counter() - t0) * 1000.0)
        times.sort()
        total = sum(times)
        return {
            "channel": key,
            "threads": int(sess.get_session_options().intra_op_num_threads) if hasattr(sess, "get_session_options") else threads,
            "runs": runs,
            "warmup": warmup,
            "input_shape": [list(v.shape) for v in feed.values()],
            "providers": list(sess.get_providers()),
            "avg_ms": round(total / runs, 2),
            "min_ms": round(times[0], 2),
            "max_ms": round(times[-1], 2),
            "total_ms": round(total, 2),
            "throughput_per_s": round(runs / (total / 1000.0), 1) if total > 0 else None,
        }

    # ------------------------------------------------------------------
    # 语义模型档位切换（适配不同硬件）
    # ------------------------------------------------------------------
    def current_clip_tier(self) -> str:
        """当前登记生效的语义模型档位（不触发加载，可被 /health 高频调用）。"""
        return config.active_clip()

    def clip_models_info(self) -> dict:
        """语义模型档位清单 + 当前生效 + 会话实测事实（UI 用）。"""
        current = self.current_clip_tier()
        models = []
        for name in config.CLIP_MODELS:
            meta = config.CLIP_MODEL_META[name]
            p = config.clip_paths(name)
            vision_ok = os.path.isfile(p["vision"])
            whole_ok = os.path.isfile(p["whole"])
            models.append({
                "name": name,
                "label": meta["label"],
                "accuracy": meta.get("accuracy", ""),
                "speed": meta.get("speed", ""),
                "note": meta.get("note", ""),
                "dim": meta["dim"],
                "size": meta["size"],
                # 模型体积（UI 在下载/切换前明示成本）
                "bytes": meta.get("bytes", 0),
                # P20：磁盘实算的**双塔合计**（clip_vision + clip_text），统一对外口径。
                # 实测核过的三个数字（fp32）：
                #   1) meta.bytes = 753,665,706 B = 718.75 MiB = 753.7 十进制 MB
                #      —— 与磁盘实算 753,903,279 B **本来就是同一个量**（差 0.03%）；
                #   2) 原 label 里的「719MB」是 **MiB**，UI 算式 `bytes/1e6` 给的是
                #      **十进制 MB（754）** —— 两个单位并排，看着像两个不同体积；
                #   3) 会话实测 file_size = **clip_vision.onnx 单文件** 345.2 MB，与档位的
                #      **双塔合计**不是同一个量（345 + 409 = 754 才对得上）。
                # 结论：矛盾不在数值，在**单位不统一 + 部分/整体不标**。
                "bytes_disk": clip_disk_bytes(p),
                # 已就绪 = 拆分件在；仅整图在 → 首次使用时自动拆（仍可选）
                "downloaded": vision_ok or whole_ok,
                "ready": vision_ok,
                "active": name == current,
            })
        return {
            "models": models,
            "current": current,
            "clip_ready": self.is_ready("clip_vision") and self.is_ready("clip_text"),
            "loaded": self._session_info.get("clip_vision"),
            "loaded_text": self._session_info.get("clip_text"),
        }

    # ------------------------------------------------------------------
    # 人脸模型档位（与语义档位同模式：可切换 + 持久化 + 后台加载）
    # ------------------------------------------------------------------
    def face_models_info(self) -> dict:
        """人脸档位清单（是否已下载 / 当前生效 / 会话实测事实），供性能设置展示。"""
        current = config.active_face_tier()
        models = []
        for name in config.FACE_TIERS:
            meta = config.FACE_MODEL_META[name]
            det, rec = config.face_tier_files(name)
            det_p = os.path.join(config.MODEL_DIR, det)
            rec_p = os.path.join(config.MODEL_DIR, rec)
            det_ok, rec_ok = os.path.isfile(det_p), os.path.isfile(rec_p)
            models.append({
                "name": name,
                "label": meta["label"],
                "accuracy": meta["accuracy"],
                "speed": meta["speed"],
                "note": meta["note"],
                "det": det,
                "rec": rec,
                # 两文件合计字节（缺失计 0）—— 与「已下载」同口径，避开单位/部分整体歧义
                "bytes": (os.path.getsize(det_p) if det_ok else 0)
                + (os.path.getsize(rec_p) if rec_ok else 0),
                "downloaded": det_ok and rec_ok,
                "active": name == current,
            })
        return {
            "models": models,
            "current": current,
            "face_ready": self.is_ready("face_det") and self.is_ready("face_rec"),
            "loaded": self._session_info.get("face_det"),
            "loaded_rec": self._session_info.get("face_rec"),
        }

    def begin_face_switch(self, name: str) -> dict:
        """校验并登记人脸档位目标，清空 face 会话槽位后立即返回；实际加载交后台。

        与 begin_clip_switch 同模式：r50/det_10g 冷加载要数秒，而且档位切换会换
        嵌入空间（由 persons.db 的 meta.emb_model 守卫拦扫描），不能让 HTTP 卡住。
        这里只负责“登记 + 作废旧会话”，新档加载由 finish_face_switch 后台完成。
        """
        with self._lock:
            if name not in config.FACE_MODEL_META:
                raise ValueError(f"未知人脸模型档位: {name}")
            if not config.face_tier_ready(name):
                det, rec = config.face_tier_files(name)
                raise FileNotFoundError(
                    f"人脸模型未下载: {det} / {rec}（目录 {config.MODEL_DIR}）"
                )
            config.set_active_face_tier(name)
            for k in ("face_det", "face_rec"):
                self._sessions.pop(k, None)
                self._ready.pop(k, None)
                self._load_errors.pop(k, None)
                self._session_info.pop(k, None)
            return self.face_models_info()

    def finish_face_switch(self, name: str) -> bool:
        """后台完成人脸档位切换（属性访问即触发新档会话加载）。"""
        _ = self.face_det
        _ = self.face_rec
        return self.is_ready("face_det") and self.is_ready("face_rec")

    def begin_clip_switch(self, name: str) -> dict:
        """校验并登记档位切换目标，清空 CLIP 会话槽位后立即返回。

        实际加载由后台线程 finish_clip_switch 完成（加载可达数十秒，
        不能占住 HTTP 请求 —— 宿主 15s 超时）。
        """
        with self._lock:
            if name not in config.CLIP_MODEL_META:
                raise ValueError(f"未知语义模型档位: {name}")
            p = config.clip_paths(name)
            if not (os.path.isfile(p["vision"]) or os.path.isfile(p["whole"])):
                raise FileNotFoundError(f"语义模型未下载: {p['whole']}")
            config.set_active_clip(name)
            for k in ("clip_vision", "clip_text"):
                self._sessions.pop(k, None)
                self._ready.pop(k, None)
                self._load_errors.pop(k, None)
                self._session_info.pop(k, None)
            return self.clip_models_info()

    def finish_clip_switch(self, name: str) -> bool:
        """后台完成档位切换：确保拆分件 + 加载双塔；失败回退默认档。"""
        with self._lock:
            from .services.clip_subgraph import ensure_subgraphs

            err = ensure_subgraphs(name)
            if err:
                self._load_errors["clip_vision"] = err
                config.set_active_clip(config.CLIP_DEFAULT_MODEL)
                return False
            _ = self.clip_vision
            _ = self.clip_text
            ok = self.is_ready("clip_vision") and self.is_ready("clip_text")
            if not ok:
                config.set_active_clip(config.CLIP_DEFAULT_MODEL)
            return ok

    # ------------------------------------------------------------------
    def set_threads(self, n: int) -> dict:
        """设置 CPU 线程数：持久化 + 清空全部会话（下次访问按新线程重建）。

        线程数是会话创建期绑定的参数，切换后必须重建；清空动作与 /gpu 切换同构，
        重建由服务层后台线程完成（加载耗时不可预估，不能阻塞请求）。
        """
        with self._lock:
            applied = config.set_threads(n)
            self._reload_all()
        info = config.threads_info()
        info["applied"] = applied
        return info

    def set_gpu_enabled(self, enabled: bool) -> dict:
        """切换 GPU 加速：enabled=False 强制 CPU。会话清空后由服务层后台重建。"""
        with self._lock:
            self._gpu_forced_off = not enabled
            self._providers_sel = None if enabled else ["CPUExecutionProvider"]
            self._reload_all()
        return self.gpu_info()

    def _reload_all(self):
        """清空全部会话槽位，下次访问按新 provider 惰性重建。"""
        self._sessions.clear()
        self._ready.clear()
        self._session_info.clear()
        self._load_errors.clear()
        self._failed_at.clear()

    def is_ready(self, key: str) -> bool:
        # 无锁读（dict.get 原子）：调用方为 /health 高频探测，绝不能等加载锁
        return self._ready.get(key, False)

    def preload_main(self) -> dict:
        """启动预热：仅人物检测主链路（每张图必经）。

        CLIP 双塔由首次语义请求触发惰性加载（首次数十秒），避免把服务就绪
        窗口拖长导致宿主等待/误判；face/ocr 为条件触发的专家通道，同样惰性。
        """
        with self._lock:
            self.det
            keys = ["det"]
            return {k: {"ready": self.is_ready(k), "error": self._load_errors.get(k, "")} for k in keys}

    def status(self) -> dict:
        """强制加载全部通道（启动预加载线程 / 测试用）；持锁整个加载过程。"""
        with self._lock:
            self.det
            self.face_det
            self.face_rec
            self.ocr
            keys = ["det", "face_det", "face_rec", "ocr"]
            out = {k: {"ready": self.is_ready(k), "error": self._load_errors.get(k, "")} for k in keys}
            out["clip"] = self.clip_models_info()
            return out


_registry: ModelRegistry | None = None


def get_registry() -> ModelRegistry:
    global _registry
    if _registry is None:
        _registry = ModelRegistry()
    return _registry
