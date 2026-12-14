"""渲染参数载体（FEAT-197）：文生图模型的采样步数随作业下传到算子层。

## 为什么单独一个模块

步数是**作业级**参数——一次出片里所有云端编辑调用共用同一套步数，用户只在一个
地方选。但它只在算子层被消费（`ops` → `providers.images_edit`），于是有两个都不
能用的传递通道：

  - 塞进 `step["params"]`：那是 `op_catalog.json` 声明的**算子参数**，
    `catalog.norm_params()` 只按 schema 返回键，未声明的键会被静默丢弃
    （`catalog.py` 的 `_norm_one` 只遍历 schemas）。表现出来就是「选了步数，
    出图完全没变」——最难查的那种死控件。
  - 挂到 `providers`：那是「服务商 + 凭证 + 模型名」的配置，混进渲染参数会让
    「provider 配置」的语义失真，也会让 provider 的连通性测试莫名带上步数。

所以用一个显式上下文对象，沿 `execute_plan → 算子` 传下去；本机算子收下但不使用。

## 为什么缺省不往请求里放 `steps`

`images_edit` 的 `steps` 只在调用方显式给出时才进 body（旧实现就是这个口径）。
默认 1 是**界面语义**（用户看到的默认档），不是「向网关声明 1 步」：各家网关对
`steps` 的默认值不同，把 1 硬塞过去等于替用户改了出图质量，而用户什么都没选。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from PIL import Image

# 界面默认档（「不可设置时默认为 1」）
DEFAULT_RENDER_STEPS = 1
# 上限：再高的步数在 1K 出图上收益递减，却让单张耗时线性上涨
MAX_RENDER_STEPS = 50


def clamp_render_steps(raw: Any) -> int:
    """任意来源（前端 / 作业 options）的步数 → [1, MAX] 整数，非法回落默认 1。"""
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_RENDER_STEPS
    return max(1, min(MAX_RENDER_STEPS, v))


@dataclass(frozen=True)
class RunContext:
    """一次作业的渲染上下文。本机算子接收但不使用（保持算子签名统一）。

    FEAT-208 起，「照片级」字段随本对象一并下传，由 `pipeline.execute_plan`
    在**每张照片**入口处用 `dataclasses.replace` 派生独立副本（作业级字段
    render_steps / style_prompt 原样继承，照片级字段每图新建）—— 批量照片级
    并行下互不可见，不存在跨照片串味。
    """

    render_steps: int = DEFAULT_RENDER_STEPS
    """文生图采样步数（FEAT-197）。"""

    style_prompt: str = ""
    """影调风格段落（FEAT-198，`modelstyle.compose()` 的结果）。

    为什么走这里而不是 `params.extra`：`catalog.norm_params` 对 string 参数截到
    500 字，而一段风格描述（中文原文 + 英文要点）常到 600~900 字 —— 塞进去会被
    **静默截断**，用户看到「选了风格但只有前半段生效」。作业级上下文不经过参数
    夹取，是唯一能完整送达的位置。
    """

    source: Image.Image | None = field(default=None, compare=False)
    """本张照片的原图引用（FEAT-208，照片级）。

    「肤色保真」必须拿滤镜链**之前**的像素当锚点，而算子链只传上一步输出 ——
    execute_plan 的入参 img 就是原图，经此字段下传给需要它的算子。不进参数
    夹取（schema 只收标量），也不可比较（PIL Image 无稳定相等语义）。
    """

    source_path: str = ""
    """本张照片的**绝对路径**（照片级）。

    为什么需要：链条里的「加边框」（FEAT-256）要把 EXIF 印在留白处，而算子只拿到
    上一步的 PIL 图 —— EXIF 在解成 RGB 时就丢了。调用方（recipe / preview）按图
    设一次，算子自己决定要不要读盘。作业级字段不受影响，照片级并行时各自一份。
    """

    scratch: dict = field(default_factory=dict, compare=False)
    """同一条链内、同一次 execute_plan 里的跨步共享槽（FEAT-208，照片级）。

    现在有两个键：
      - `face_analysis` —— 分区磨皮已经跑过的 SCRFD + BiSeNet 结果
        （[`FaceAnalysis`] 列表），肤色保真直接复用，不再重复推理；
      - `geometry_dirty` —— 本张图是否被**整幅重绘/缩放**（超分）动过；局部形变不算。
        肤色保真据此决定「原图锚点能不能复用本图的掩码」：几何一致且同尺寸时，
        掩码可以直接标到原图上（实测锚点误差 ≤0.21°，形变后 ≤0.54°），省掉一次
        SCRFD + 每脸 BiSeNet（2 脸实测 ~375ms/张）。
    纪律：
      - 只在同一次 execute_plan 内有效（每张照片 replace 出新 dict）；
      - 局部形变调 `drop_face_analysis()`（只作废掩码）；整幅重绘调
        `mark_geometry_changed()`（作废掩码 + 置脏位，锚点必须回原图重分析）；
      - 消费方用 pop 取走，杜绝二次误用。
    """

    res_scale: float = 1.0
    """本次**执行图**相对原图的缩放比（预览降采样执行时 < 1；正式出片 / 原分辨率恒为 1）。

    为什么需要它：人脸算子的半径按**脸宽像素**取，且带绝对像素夹取
    （`skinretouch.radius_for_face` 夹 2~8px、`blemish.blemish_radius_for_face` 夹 6~28px）。
    直接拿降采样后的脸宽去算，会因为夹取区间而改变**相对力度**（实测 24MP 脸宽 720px：
    原图半径占比 1.1%，缩到 1280 后变 2.0%）—— 预览比正式出片磨得更狠。
    算子据此把脸宽换算回原图口径再取半径，然后乘回本系数。

    缺省 1.0 = 不换算，所有既有调用（正式出片 / 单步工具）行为逐字不变。
    """

    photo_table: dict | None = field(default=None, compare=False)
    """拼图素材表（照片级，`srcIndex → 绝对路径`，创意组合「拼图」步用）。

    为什么走这里而不是 `params.extra`：拼图版式里的每个格子按 `srcIndex` 取素材，
    而素材来自**托盘 / 工作集**（一次几十条路径），塞进 string 参数会被
    `catalog.norm_params` 静默截断 —— 与 `style_prompt` 同理，上下文是唯一能完整
    送达的位置。当前张的处理结果永远占它在表里对应的那个 `srcIndex` 格子
    （`op_collage` 在 `ops_local` 里按 `source_path` 反查），其余格子由
    `frame_render.render_mixed` 按路径读原图；表里没有的格子回落当前张
    （`_draw_photo` 的 fallback 语义）。
    """

    preview_max_edge: int = 0
    """预览口径的「成品画布长边上限」（像素；0 = 不限，按版式 longEdge 全尺寸渲染）。

    为什么需要：加边框 / 拼图会按版式 longEdge（默认 3000）重画画布，而交互预览
    最终只要长边 1280。先在 3000² 上合成再缩到 1280，白算约 5.5 倍像素；拼图还要按
    该尺寸解码工作集里的每一张原图。带上本值后 `frame_render` 直接把画布压到目标口径、
    素材解码也按该上限 `draft` 降采样 —— 版式/字号都是比例，观感一致，像素与解码量骤降。
    仅**预览同步路径**设置；正式出片恒为 0（全尺寸）。
    """

    def drop_face_analysis(self) -> None:
        """几何有轻微变化（形变）：作废跨步人脸分析，但锚点仍可复用本图掩码。

        为什么形变不算「整幅重绘」：形变是局部液化，实测 slim=0.8 强形变下，用形变后
        的框+掩码在原图上取锚点，相对「在原图上重新检测」的偏差 Δh ≤0.52°、ΔC ≤0.45、
        Δcheek_a ≤0.54 —— 可忽略；而重跑一次 SCRFD + 每脸 BiSeNet 要 ~375ms。
        默认上下文（`EMPTY`，直接调用算子时用）没有跨步通道，不写。
        """
        if self is EMPTY:
            return
        self.scratch.pop("face_analysis", None)

    def mark_geometry_changed(self) -> None:
        """整幅重绘或缩放（超分）：掩码作废，且锚点不能再复用本图掩码。"""
        self.drop_face_analysis()
        if self is not EMPTY:
            self.scratch["geometry_dirty"] = True

    @property
    def geometry_dirty(self) -> bool:
        """本张图是否被整幅重绘/缩放动过（形变不算，见 `drop_face_analysis`）。"""
        return bool(self.scratch.get("geometry_dirty")) if self.scratch else False

    def gateway_steps(self) -> int | None:
        """要写进请求体的 `steps`；None = 不写（让网关用自己的默认值）。"""
        return self.render_steps if self.render_steps > DEFAULT_RENDER_STEPS else None

    def apply_style(self, prompt: str) -> str:
        """把风格段落追加到提示词末尾（空风格原样返回）。"""
        block = (self.style_prompt or "").strip()
        if not block:
            return prompt
        return f"{prompt.strip()} {block}".strip()


EMPTY = RunContext()


__all__ = [
    "DEFAULT_RENDER_STEPS",
    "MAX_RENDER_STEPS",
    "RunContext",
    "EMPTY",
    "clamp_render_steps",
]
