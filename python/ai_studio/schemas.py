"""请求/响应 DTO（FEAT-152）

字段名用 camelCase，与 Rust serde(rename_all="camelCase")、前端 types/ai.ts 三方一一对应。
"""
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class ProviderConfig(BaseModel):
    """一个 OpenAI 兼容服务商的一个能力配置。"""

    baseUrl: str = ""
    apiKey: str = ""
    model: str = ""


class Providers(BaseModel):
    """按能力划分的三个 provider：图像理解 / 图像编辑 / 超分。"""

    vision: Optional[ProviderConfig] = None
    edit: Optional[ProviderConfig] = None
    upscale: Optional[ProviderConfig] = None


class JobRequest(BaseModel):
    """创建一个作业。paths 为本地绝对路径（同机直读，不走 base64 上传）。"""

    tool: str
    paths: List[str] = Field(default_factory=list)
    prompt: str = ""
    outputDir: str = ""
    options: Dict[str, Any] = Field(default_factory=dict)
    providers: Providers = Field(default_factory=Providers)


class TestProviderRequest(BaseModel):
    """连通性测试：kind ∈ vision/edit/upscale。"""

    kind: str = "vision"
    provider: ProviderConfig = Field(default_factory=ProviderConfig)


class PreviewRequest(BaseModel):
    """单张同步预览请求（修图工作台拖滑杆时调用）。

    `plan` 优先于 `recipeId`；`paramsOverride` 形状为 `{op: {param: value}}`。
    `maxEdge` 由服务层夹到 320..2048（缺省 1280），这里只收原始值。
    `wantLut` 请求「点运算烘焙成 3D LUT + 基线图」的 GPU 口径（纯点运算链才生效）。
    """

    path: str
    recipeId: Optional[str] = None
    paramsOverride: Optional[Dict[str, Any]] = None
    plan: Optional[Dict[str, Any]] = None
    maxEdge: Optional[int] = None
    wantLut: Optional[bool] = False
    photoTable: Optional[List[str]] = None
    """拼图素材表（FEAT-274）：托盘顺序即格子号（下标 = srcIndex）。仅拼图步使用。"""


class DepthMapRequest(BaseModel):
    """3D 打光台的 2.5D 深度网格请求（本机深度模型，无云端调用）。

    `maxEdge` 只影响解码/估计的分辩率（缺省 1024，夹到 256..1024）；
    返回的网格尺寸由服务层按长边 36 格取整。
    """

    path: str
    maxEdge: Optional[int] = None
