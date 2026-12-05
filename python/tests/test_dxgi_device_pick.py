"""DirectML 的「选哪块显卡」与失败降级链（BUG-2026-1204-003）。

背景：DirectML 不传 `device_id` 时用 DXGI 适配器 0，而带核显的机器上 index 0
就是**核显**（实测本机 index 0 = Intel Graphics 128MB，index 1 = Arc A750 8098MB，
同一个 det 会话核显 18.7ms/次、独显 4.98ms/次）。所以必须显式挑卡。

这里守的是「**换一台电脑也对**」这件事 —— 选卡逻辑全部走纯函数 `pick()`，
因此笔记本（核显排第一）、双独显工作站、只有软件适配器的虚拟机、完全拿不到
适配器表的环境，都能在单测里回归，不需要真机。
"""

import pytest

from vcr import dxgi_devices as dd
from vcr import model_registry as mr


def _adapter(index, name, vram_mb, software=False):
    return {
        "index": index,
        "name": name,
        "vendor_id": 0,
        "device_id": 0,
        "dedicated_video_mb": vram_mb,
        "shared_system_mb": 4096,
        "software": software,
    }


IGPU = _adapter(0, "Intel(R) Graphics", 128)
DGPU = _adapter(1, "NVIDIA GeForce RTX 4070", 12282)
DGPU2 = _adapter(2, "Intel(R) Arc(TM) A750 Graphics", 8098)
WARP = _adapter(3, "Microsoft Basic Render Driver", 0, software=True)


# ── pick()：选卡规则 ──────────────────────────────────────────────

def test_picks_discrete_when_igpu_is_index_zero():
    """笔记本/核显台式机的典型排布：核显 index 0，独显排在后面。"""
    got, why = dd.pick([IGPU, DGPU, WARP])
    assert got["index"] == 1 and "显存" in why


def test_picks_nvidia_over_weaker_arc():
    """多独显：按显存取大的，不按枚举顺序。"""
    got, _ = dd.pick([IGPU, DGPU2, DGPU])
    assert got["name"].startswith("NVIDIA")


def test_dgpu_already_first_is_kept():
    """也有机器独显就排在 index 0（禁用了核显/台式机独显直连），不能多挑。"""
    dgpu0 = _adapter(0, "NVIDIA GeForce RTX 4070", 12282)
    igpu1 = _adapter(1, "Intel(R) Graphics", 128)
    got, _ = dd.pick([dgpu0, igpu1])
    assert got["index"] == 0


def test_software_adapter_never_chosen():
    """WARP 显存报 0，若不过滤它是纯 CPU 环境里最坏的选择。"""
    got, _ = dd.pick([WARP])
    assert got is None


def test_only_igpu_still_returns_it():
    """没有独显时用核显也比分给 DML 默认（可能同样）好不到哪去，但不该变成 None 后乱选。"""
    got, _ = dd.pick([IGPU, WARP])
    assert got["index"] == 0


def test_empty_or_failure_returns_none():
    """枚举不可用（非 Windows / COM 失败）→ 不指定，行为与改之前一致。"""
    assert dd.pick([])[0] is None


def test_env_override_wins_even_if_smaller():
    got, why = dd.pick([IGPU, DGPU], env_value="0")
    assert got["index"] == 0 and why.startswith("env:")


def test_env_miss_falls_back_to_auto():
    """VCR_DML_DEVICE_ID 写错不能变成「没加速」，要退回自动选并留下原因。"""
    got, why = dd.pick([IGPU, DGPU], env_value="9")
    assert got["index"] == 1
    assert "退回自动选择" in why


def test_tie_breaks_by_index_for_stability():
    """同显存并列时结果必须稳定，否则每次重启换一块卡会让人以为驱动在抽风。"""
    a = _adapter(4, "Twin A", 8192)
    b = _adapter(5, "Twin B", 8192)
    assert dd.pick([b, a])[0]["index"] == 4


# ── _session_providers()：provider 参数构造 ──────────────────────

def test_dml_gets_device_id_and_cpu_stays_plain(monkeypatch):
    monkeypatch.setattr(dd, "preferred_device_id", lambda: 1)
    pairs, did = mr._session_providers(["DmlExecutionProvider", "CPUExecutionProvider"])
    assert pairs == [("DmlExecutionProvider", {"device_id": 1}), "CPUExecutionProvider"]
    assert did == 1


def test_no_adapter_means_untouched_list(monkeypatch):
    """拿不到适配器表 → 原样透传，等于没打这个补丁（老机器/非 Windows 的保底）。"""
    monkeypatch.setattr(dd, "preferred_device_id", lambda: None)
    provs = ["DmlExecutionProvider", "CPUExecutionProvider"]
    pairs, did = mr._session_providers(provs)
    assert pairs == provs and did is None


def test_cpu_only_list_is_not_rewritten(monkeypatch):
    monkeypatch.setattr(dd, "preferred_device_id", lambda: 1)
    pairs, did = mr._session_providers(["CPUExecutionProvider"])
    assert pairs == ["CPUExecutionProvider"] and did is None


# ── 降级链：独显 → 默认适配器 → CPU ─────────────────────────────

class _StubSession:
    def __init__(self, providers):
        self.providers = providers

    def get_providers(self):
        return self.providers


def _patch_session(monkeypatch, explode_on):
    """explode_on(providers) -> True 时抛错，模拟这台机器不接受该配置。"""
    calls = []

    def fake(path, sess_options=None, providers=None):
        calls.append(providers)
        if explode_on(providers):
            raise RuntimeError("这个配置这台机器不接受")
        return _StubSession(providers)

    monkeypatch.setattr(mr.ort, "InferenceSession", fake)
    return calls


def test_bound_device_rejected_falls_back_to_default_adapter(monkeypatch):
    """驱动不认 device_id（Optimus 独显未上电 / 老 provider）→ 退默认适配器，仍是 GPU。"""
    monkeypatch.setattr(dd, "preferred_device_id", lambda: 1)
    calls = _patch_session(monkeypatch, lambda p: any(isinstance(x, tuple) for x in p))
    sess, cpu_fallback = mr.ModelRegistry()._create_session(
        "fake.onnx", providers=["DmlExecutionProvider", "CPUExecutionProvider"]
    )
    assert cpu_fallback is False
    assert sess.get_providers() == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert len(calls) == 2


def test_gpu_total_failure_falls_back_to_cpu(monkeypatch):
    monkeypatch.setattr(dd, "preferred_device_id", lambda: 1)
    _patch_session(monkeypatch, lambda p: any("Dml" in str(x) for x in p))
    sess, cpu_fallback = mr.ModelRegistry()._create_session(
        "fake.onnx", providers=["DmlExecutionProvider", "CPUExecutionProvider"]
    )
    assert cpu_fallback is True
    assert sess.get_providers() == ["CPUExecutionProvider"]


def test_happy_path_uses_one_session_build(monkeypatch):
    """正常机器（接受 device_id）不该多建一次会话 —— 建会话是百毫秒级开销。"""
    monkeypatch.setattr(dd, "preferred_device_id", lambda: 2)
    calls = _patch_session(monkeypatch, lambda p: False)
    sess, cpu_fallback = mr.ModelRegistry()._create_session(
        "fake.onnx", providers=["DmlExecutionProvider", "CPUExecutionProvider"]
    )
    assert cpu_fallback is False
    assert len(calls) == 1
    assert calls[0][0] == ("DmlExecutionProvider", {"device_id": 2})


@pytest.mark.parametrize("adapters,expect", [
    ([IGPU, DGPU, WARP], 1),
    ([WARP], None),
    ([], None),
])
def test_probe_reports_adapter_name_and_id(monkeypatch, adapters, expect):
    """probe() 的结果直接进 /health 与设置页，id 与名字必须自洽。"""
    monkeypatch.setattr(dd, "list_adapters", lambda: adapters)
    monkeypatch.delenv("VCR_DML_DEVICE_ID", raising=False)
    monkeypatch.setattr(dd, "_file_override", lambda: "")
    dd.probe(force=True)
    got = dd.summary()
    assert got["device_id"] == expect
    assert (got["adapter"] != "") == (expect is not None)


def test_file_override_works_for_packaged_users(monkeypatch, tmp_path):
    """打包版用户改不了环境变量，靠设置页（current_accel.json 的 dml_device_id）钉卡。"""
    import json

    cfg = tmp_path / "current_accel.json"
    cfg.write_text(json.dumps({"enabled": True, "channels": {}, "dml_device_id": 0}),
                   encoding="utf-8")
    monkeypatch.setattr(dd, "list_adapters", lambda: [IGPU, DGPU])
    monkeypatch.delenv("VCR_DML_DEVICE_ID", raising=False)
    from vcr import config
    monkeypatch.setattr(config, "ACCEL_CURRENT_PATH", str(cfg))
    dd.probe(force=True)
    got = dd.summary()
    assert got["device_id"] == 0
    assert got["reason"] == "设置页指定", "来源要能区分环境变量与设置页，否则排查时看不出谁钉的"


def test_broken_file_override_is_ignored(monkeypatch, tmp_path):
    """坏文件不能把选卡弄成「未指定」以外的任何东西（这里应回落到自动选）。"""
    cfg = tmp_path / "current_accel.json"
    cfg.write_text("{ 不是 json", encoding="utf-8")
    monkeypatch.setattr(dd, "list_adapters", lambda: [IGPU, DGPU])
    monkeypatch.delenv("VCR_DML_DEVICE_ID", raising=False)
    from vcr import config
    monkeypatch.setattr(config, "ACCEL_CURRENT_PATH", str(cfg))
    dd.probe(force=True)
    assert dd.summary()["device_id"] == 1
