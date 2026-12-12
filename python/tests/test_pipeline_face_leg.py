"""脸部通道「落库段」的守门测试（BUG-2026-1212-002）。

背景：`_gpu_channels` 的人脸落库段外面套着 `except Exception: face_hits = []`
（静默降级语义，P 路并行时不让单张出错炸整批）。这层兜底太厚 —— commit 2da70af
往 kps 序列化里写了 `np.asarray(f.kps)` 却没在 pipeline.py 里 import numpy，
整段抛 `NameError` 被吞掉，表现只是「扫完一个人物都没有」，日志一片正常，
用户与排查者都以为是人脸模型/阈值问题。

这里用假 det / 假 face service 直接跑 `_gpu_channels`，钉死三件事：
  1. 落库段不能抛异常（有任何异常 → face_hits 空 → 静默丢标号）；
  2. assign 必须收到 user_id（多账号隔离的落库点）；
  3. kps 必须被序列化进 faces（FEAT-237d 的读表前提）。
"""
import numpy as np

from vcr.services import detector, face_service, pipeline


class _Box:
    """det 的人框（_person_partial 只用 x1/y1/x2/y2）。"""

    def __init__(self, x1, y1, x2, y2):
        self.x1, self.y1, self.x2, self.y2 = x1, y1, x2, y2


class _LB:
    """letterbox 结果的替身：只用到尺寸与 dec_scale。"""

    def __init__(self, size=(640, 480), dec_scale=1.0):
        self.size = size
        self.dec_scale = dec_scale
        self.base = None


class _FakeSvc:
    def __init__(self):
        self.assign_calls = []
        self.face = face_service.Face(
            bbox=(100, 100, 300, 300),
            kps=np.array(
                [[120.0, 150.0], [280.0, 150.0], [200.0, 210.0], [140.0, 270.0], [260.0, 270.0]],
                dtype=np.float32,
            ),
            score=0.92,
        )

    def detect_faces(self, _lb):
        return [self.face]

    def embed_checked(self, _img, _face, _dec_scale=1.0):
        return np.ones(512, dtype=np.float32), "ok"

    def assign(self, emb, verdict, photo_path, bbox, kps=None, user_id=0):
        self.assign_calls.append(
            {"photo_path": photo_path, "bbox": bbox, "kps": kps, "user_id": user_id}
        )
        return "P007", 0.88


def test_gpu_channels_face_leg_persists_person(monkeypatch):
    svc = _FakeSvc()
    det = detector.DetOutcome(
        persons=[_Box(10, 10, 400, 400)],
        count=1,
        max_conf=0.9,
        max_area_ratio=0.6,
        ready=True,
    )
    monkeypatch.setattr(pipeline.detector, "run", lambda _lb, _reg: det)
    monkeypatch.setattr(pipeline.face_service, "get_face_service", lambda _reg: svc)
    # 人物规则命中 → OCR 前置门跳过 OCR（本测试不关心 OCR）
    monkeypatch.setattr(pipeline.arbitrator, "person_rule_hits", lambda _det: True)
    monkeypatch.setattr(
        pipeline.eye_service,
        "analyze_faces",
        lambda *_a, **_kw: {"closed_ratio": 0.0, "face_blur_avg": 120.0},
    )

    out = pipeline._gpu_channels(
        object(), _LB(), object(), "D:/test/1.jpg", True, 2
    )
    face_hits, face_used = out[2], out[3]

    assert face_used is True
    assert face_hits == [
        {"person_id": "P007", "bbox": svc.face.bbox, "sim": 0.88}
    ], "落库段任何异常都会被 except 吞成空列表（静默丢标号）——这里必须真出结果"
    assert len(svc.assign_calls) == 1
    call = svc.assign_calls[0]
    assert call["user_id"] == 2, "落库必须带上扫描方账号（多账号隔离）"
    assert call["kps"] is not None, "5 点关键点必须随人脸落库（FEAT-237d 读表前提）"
    # kps 序列化：10 个数字、可被 JSON 解析（曾经这里因为 pipeline 没 import numpy 抛 NameError）
    import json

    vals = json.loads(call["kps"])
    assert len(vals) == 10 and all(isinstance(v, float) for v in vals)


def test_marginal_face_does_not_create_person(monkeypatch):
    """边缘质量脸只准并入旧簇：assign 返回 None 时不标号（防垃圾簇语义不变）。"""

    class _MarginalSvc(_FakeSvc):
        def embed_checked(self, _img, _face, _dec_scale=1.0):
            return np.ones(512, dtype=np.float32), "marginal"

        def assign(self, emb, verdict, photo_path, bbox, kps=None, user_id=0):
            self.assign_calls.append({"verdict": verdict, "user_id": user_id})
            return None, 0.42

    svc = _MarginalSvc()
    det = detector.DetOutcome(
        persons=[_Box(10, 10, 400, 400)],
        count=1,
        max_conf=0.9,
        max_area_ratio=0.6,
        ready=True,
    )
    monkeypatch.setattr(pipeline.detector, "run", lambda _lb, _reg: det)
    monkeypatch.setattr(pipeline.face_service, "get_face_service", lambda _reg: svc)
    monkeypatch.setattr(pipeline.arbitrator, "person_rule_hits", lambda _det: True)
    monkeypatch.setattr(
        pipeline.eye_service,
        "analyze_faces",
        lambda *_a, **_kw: {"closed_ratio": 0.0, "face_blur_avg": 120.0},
    )

    out = pipeline._gpu_channels(object(), _LB(), object(), "D:/test/2.jpg", True, 2)
    assert out[2] == [], "assign 返回 None（未入库）时不得标号"
    assert svc.assign_calls and svc.assign_calls[0]["verdict"] == "marginal"
