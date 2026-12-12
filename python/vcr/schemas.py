"""数据模型（接口层 DTO）"""
from pydantic import BaseModel, Field


class TopItem(BaseModel):
    category: str
    label: str
    confidence: float


class ClassifyResult(BaseModel):
    path: str
    file_name: str
    category: str                # portrait / street / night_scene / document / other
    sub_category: str = ""       # closeup / group / street / night / paper / screenshot / other
    label: str
    confidence: float
    # v5：分类模型下线后不再有 ImageNet 细类候选，保留字段（单条 = 最终结论）兼容旧前端
    top3: list[TopItem] = Field(default_factory=list)
    person_ids: list[str] = Field(default_factory=list)
    person_count: int = 0
    source: str
    elapsed_ms: float
    # ---- FEAT-237 疑似废片识别：廉价质量指标（随 AI 腿顺带回传，判定在 Rust 宿主侧）----
    # person_partial：人物框贴到画面边缘（人物只出现半截）
    person_partial: bool = False
    # 闭眼人脸占比（0~1）；-1.0 = 未测（无人脸 / 闭眼模型缺失），Rust 按「未知」处理
    eyes_closed_ratio: float = -1.0
    # 检出人脸的平均清晰度（对齐 112×112 后 Laplacian 方差）；-1.0 = 未测（无人脸）
    face_blur_avg: float = -1.0


class ClassifyError(BaseModel):
    path: str
    file_name: str
    error: str


class ClassifyRequest(BaseModel):
    path: str
    # 扫描方账号（人物库按账号隔离，BUG-2026-1212-001）；缺省 0 = 老客户端/脚本
    user_id: int = 0


class ClassifyBatchRequest(BaseModel):
    paths: list[str]
    user_id: int = 0


class PersonInfo(BaseModel):
    id: str
    name: str
    face_count: int      # 脸数（faces 行数）
    photo_count: int = 0  # 去重照片数（展示「N 张照片」用这个）
    created_at: str


class PersonMergeRequest(BaseModel):
    target: str          # 保留的人
    source: str          # 被合并进 target 的人


# ---- 语义（Chinese-CLIP embedding）----
class EmbedTextRequest(BaseModel):
    text: str


class EmbedTextBatchRequest(BaseModel):
    texts: list[str]


class EmbedBatchRequest(BaseModel):
    paths: list[str]
