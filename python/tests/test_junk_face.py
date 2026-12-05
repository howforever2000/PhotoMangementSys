"""废片人脸腿（FEAT-237d）：只算指标、不跑整条分类流水线。

钉死的语义：
  1. 结果字段与 `/classify_batch` 的三人脸字段同名同口径（宿主才能复用落库逻辑）；
  2. 没脸可判时返回 -1.0（未测），不能返回 0.0（那会被当成「实测全睁着」）；
  3. 人物库里已有 5 点时**不再检测**（用户诉求：已经检测过就读表）；
  4. 「半截人物」只在 need_partial 时才跑 det；只缺一项就只算一项；
  5. 单张解码/检测异常不能拖垮整批。
"""

import numpy as np

from vcr.services import junk_face


def test_missing_file_returns_untested():
    out = junk_face.metrics_for_paths(["Z:/不存在/xyz.jpg"], registry=None, workers=1)
    assert len(out) == 1
    assert out[0]["eyes_closed_ratio"] == -1.0
    assert out[0]["face_blur_avg"] == -1.0
    assert out[0]["faces"] == 0


def test_empty_input_returns_empty():
    assert junk_face.metrics_for_paths([], registry=None) == []


def test_photo_parallel_pool_keeps_order(monkeypatch):
    """多张时走线程池（照片级并行）；结果顺序必须与输入一致。"""
    seen = []

    def fake_one(path, registry, need_partial=True, need_eyes=True, need_blur=True, kps_rows=None):
        seen.append(path)
        return {"path": path, "eyes_closed_ratio": 0.0, "face_blur_avg": 1.0,
                "person_partial": None, "faces": 1}

    monkeypatch.setattr(junk_face, "_one", fake_one)
    out = junk_face.metrics_for_paths([f"p{i}.jpg" for i in range(12)], registry=None, workers=4)
    assert [r["path"] for r in out] == [f"p{i}.jpg" for i in range(12)]
    assert sorted(seen) == sorted(f"p{i}.jpg" for i in range(12))


def test_needs_flags_are_passed_through(monkeypatch):
    got = {}

    def fake_one(path, registry, need_partial=True, need_eyes=True, need_blur=True, kps_rows=None):
        got.update(need_partial=need_partial, need_eyes=need_eyes, need_blur=need_blur)
        return {"path": path, "eyes_closed_ratio": -1.0, "face_blur_avg": -1.0,
                "person_partial": None, "faces": 0}

    monkeypatch.setattr(junk_face, "_one", fake_one)
    junk_face.metrics_for_paths(["a.jpg"], registry=None, workers=1,
                                need_partial=False, need_eyes=True, need_blur=False)
    assert got == {"need_partial": False, "need_eyes": True, "need_blur": False}


def test_store_kps_skips_detection(monkeypatch):
    """人物库里有 5 点时不应再跑 SCRFD —— 这是「已经检测过就读表」的落点。"""

    class _Store:
        def kps_by_photos(self, paths):
            return {p: [[100, 100, 140, 100, 120, 130, 105, 150, 135, 150]] for p in paths}

    class _LB:
        dec_scale = 1.0
        size = (800, 600)

    def boom(*_a, **_k):          # pragma: no cover - 不该被调用
        raise AssertionError("有 kps 时不该跑 SCRFD")

    import vcr.services.face_service as fs
    monkeypatch.setattr(fs, "get_face_service", boom)
    kpss = junk_face._kpss(_LB(), registry=None, kps_rows=[[100, 100, 140, 100, 120, 130,
                                                            105, 150, 135, 150]])
    assert len(kpss) == 1 and kpss[0].shape == (5, 2)
    assert abs(float(kpss[0][0][0]) - 100.0) < 1e-6
    # 顺带确认经 store 批量取出的形状也能直接喂进去
    got = _Store().kps_by_photos(["x.jpg"])["x.jpg"]
    assert np.asarray(got[0], dtype=np.float32).reshape(5, 2).shape == (5, 2)


def test_no_faces_means_untested_not_zero():
    """没人脸 → -1（未测）。若是 0，会被当成「实测全睁着」写进库。"""
    rec = junk_face._one("Z:/不存在/none.jpg", registry=None)
    assert rec["eyes_closed_ratio"] == -1.0 and rec["faces"] == 0
