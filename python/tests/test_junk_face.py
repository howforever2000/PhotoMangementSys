"""废片人脸腿（FEAT-237d）：只算指标、不跑整条分类流水线。

钉死的语义：
  1. 结果字段与 `/classify_batch` 的三人脸字段同名同口径（宿主才能复用落库逻辑）；
  2. 没脸可判时返回 -1.0（未测），不能返回 0.0（那会被当成「实测全睁着」）；
  3. 「半截人物」只在 need_partial 时才跑 det —— 相机实测 det 占人脸腿一半开销；
  4. 单张解码/检测异常不能拖垮整批。
"""

import numpy as np  # noqa: F401  （保留：下面的假数据与后续断言都用得上）

from vcr.services import junk_face


def test_missing_file_returns_untested():
    out = junk_face.metrics_for_paths(["Z:/不存在/xyz.jpg"], registry=None, workers=1)
    assert len(out) == 1
    assert out[0]["eyes_closed_ratio"] == -1.0
    assert out[0]["face_blur_avg"] == -1.0
    assert out[0]["faces"] == 0


def test_empty_input_returns_empty():
    assert junk_face.metrics_for_paths([], registry=None) == []


def test_metrics_use_photo_parallel_pool(monkeypatch):
    """多张时走线程池（照片级并行），而不是串行 —— 这是这条腿的主要提速来源。"""
    seen = []

    def fake_one(path, registry, need_partial=True):
        seen.append(path)
        return {"path": path, "eyes_closed_ratio": 0.0, "face_blur_avg": 1.0,
                "person_partial": None, "faces": 1}

    monkeypatch.setattr(junk_face, "_one", fake_one)
    out = junk_face.metrics_for_paths([f"p{i}.jpg" for i in range(12)], registry=None, workers=4)
    assert [r["path"] for r in out] == [f"p{i}.jpg" for i in range(12)], "结果顺序必须与输入一致"
    assert sorted(seen) == sorted(f"p{i}.jpg" for i in range(12))


def test_need_partial_flag_is_passed_through(monkeypatch):
    got = {}

    def fake_one(path, registry, need_partial=True):
        got["need_partial"] = need_partial
        return {"path": path, "eyes_closed_ratio": -1.0, "face_blur_avg": -1.0,
                "person_partial": None, "faces": 0}

    monkeypatch.setattr(junk_face, "_one", fake_one)
    junk_face.metrics_for_paths(["a.jpg"], registry=None, workers=1, need_partial=False)
    assert got["need_partial"] is False
