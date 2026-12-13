/**
 * 拼图 · 版式生成（FEAT-264）
 *
 * ## 为什么拼图不是「第二个渲染器」
 *
 * 拼图的成品 = **一份多图版式的 FrameDoc**（N 个 photo 元素铺成网格），而加边框那条
 * 链路早就支持它了：`frameJobPlan()` 见到版式引用多个 srcIndex 就按 collage 出 1 张，
 * Python `workflows/frame.py` 用同一规则决定循环。所以拼图工具**只负责生成版式**，
 * 预览复用 `FrameCanvas`、出图复用 `frame_render.py` —— 不写第二套几何，
 * 也就不会出现「预览好看、出图错位」这类两套实现漂移的 bug。
 *
 * ## 间距为什么不是「宽的百分比」
 *
 * 拼图的间距是**视觉上的等距**：横向空 20px、纵向也得 20px。如果拿画布宽当基准算横缝、
 * 拿画布高当基准算竖缝，非正方形画布上横竖缝看起来就不一样粗（16:9 尤其明显）。
 * 所以这里先把「间距」定成**短边的比例**，再分别换算成宽/高方向的比例。
 */
import raw from "../data/collage_templates.json" with { type: "json" };
import {
  RATIO_ASPECT,
  clamp,
  nextElementId,
  round3,
  type FrameDoc,
  type FrameElement,
  type FrameRatio,
} from "./frameLayout.ts";

/** 拼图不谈「跟随原图」：N 张照片各有各的比例，画布只能自己定 */
export type CollageRatio = Exclude<FrameRatio, "photo">;

export interface CollageCell {
  /** 行（0 起） */
  r: number;
  /** 列（0 起） */
  c: number;
  /** 跨行，缺省 1 */
  rs: number;
  /** 跨列，缺省 1 */
  cs: number;
}

export interface CollageTemplate {
  id: string;
  label: string;
  hint: string;
  rows: number;
  cols: number;
  cells: CollageCell[];
}

interface RawTemplate {
  id: string;
  label: string;
  hint: string;
  rows: number;
  cols: number;
  /** [行, 列, 跨行?, 跨列?] */
  cells: Array<[number, number, number?, number?]>;
}

interface RawFile {
  templates: RawTemplate[];
}

const rawTemplates = (raw as unknown as RawFile).templates;

export const COLLAGE_TEMPLATES: CollageTemplate[] = rawTemplates.map((t) => ({
  id: t.id,
  label: t.label,
  hint: t.hint,
  rows: Math.max(1, Math.floor(t.rows)),
  cols: Math.max(1, Math.floor(t.cols)),
  cells: t.cells.map(([r, c, rs, cs]) => ({
    r: Math.max(0, Math.floor(r)),
    c: Math.max(0, Math.floor(c)),
    rs: Math.max(1, Math.floor(rs ?? 1)),
    cs: Math.max(1, Math.floor(cs ?? 1)),
  })),
}));

export function templateById(id: string): CollageTemplate | undefined {
  return COLLAGE_TEMPLATES.find((t) => t.id === id);
}

/**
 * 按张数挑一个「最常用」的模板。
 *
 * 规则：张数正好对得上首选；否则取**张数够用且最省**的那套（多出来的格子空着，
 * 总比少格装不下强）；再不行用九宫格兜底。这样用户丢进 3 张照片就能直接看到成品，
 * 不用先去下拉里挑模板。
 */
export function templateForCount(count: number): CollageTemplate {
  const n = Math.max(1, Math.floor(count));
  const exact = COLLAGE_TEMPLATES.find((t) => t.cells.length === n);
  if (exact) return exact;
  const fits = COLLAGE_TEMPLATES.filter((t) => t.cells.length > n).sort(
    (a, b) => a.cells.length - b.cells.length,
  );
  return fits[0] ?? COLLAGE_TEMPLATES[COLLAGE_TEMPLATES.length - 1];
}

export interface CollageBox {
  x: number;
  y: number;
  w: number;
  h: number;
}

/**
 * 格子几何：返回每个格子的归一化矩形（x/w 相对画布宽，y/h 相对画布高）。
 *
 * 画布内边距 = 格子间距（同一口径），所以整张图四周留白与格子缝隙等宽 —— 这是拼图
 * 最常见的观感，也让「间距」一根滑杆就够用。
 */
export function collageBoxes(tpl: CollageTemplate, gap: number, ratio: CollageRatio): CollageBox[] {
  const aspect = RATIO_ASPECT[ratio] ?? 1;
  const hUnit = 1 / aspect; // 画布高（宽固定为 1）
  const short = Math.min(1, hUnit);
  const gapPx = clamp(gap, 0, 0.12) * short;
  // 上限：缝隙加起来不能把格子挤成负宽度（间距滑杆拉到极限也不该出现畸形格子）
  const gx = Math.min(gapPx, 0.9 / (tpl.cols + 1));
  const gy = Math.min(gapPx / hUnit, 0.9 / (tpl.rows + 1));
  const uw = (1 - (tpl.cols + 1) * gx) / tpl.cols;
  const uh = (1 - (tpl.rows + 1) * gy) / tpl.rows;
  return tpl.cells.map((cell) => ({
    x: round3(gx + cell.c * (uw + gx)),
    y: round3(gy + cell.r * (uh + gy)),
    w: round3(cell.cs * uw + (cell.cs - 1) * gx),
    h: round3(cell.rs * uh + (cell.rs - 1) * gy),
  }));
}

export interface CollageOptions {
  ratio?: CollageRatio;
  /** 间距：短边的比例（0~0.12），画布四周与格子之间同一口径 */
  gap?: number;
  /** 圆角：相对格子短边的比例（0~0.5） */
  radius?: number;
  bg?: string;
  longEdge?: number;
  /** 托盘顺序 → 格子顺序（第 i 个格子放托盘里的第 order[i] 张） */
  order?: number[];
  /** 每格是否满格裁切（cover）；false = 完整显示（会留底色） */
  cover?: boolean;
}

export const COLLAGE_DEFAULTS = {
  ratio: "1:1" as CollageRatio,
  gap: 0.02,
  radius: 0.008,
  bg: "#ffffff",
  longEdge: 3000,
  cover: true,
};

/** 一份模板 + 选项 → 可直接交给 FrameCanvas / Pillow 的版式文档 */
export function buildCollageDoc(tpl: CollageTemplate, opts: CollageOptions = {}): FrameDoc {
  const ratio = opts.ratio ?? COLLAGE_DEFAULTS.ratio;
  const boxes = collageBoxes(tpl, opts.gap ?? COLLAGE_DEFAULTS.gap, ratio);
  const order = opts.order ?? [];
  const fit = (opts.cover ?? COLLAGE_DEFAULTS.cover) ? "cover" : "contain";
  const radius = clamp(opts.radius ?? COLLAGE_DEFAULTS.radius, 0, 0.5);
  const elements: FrameElement[] = boxes.map((box, i) => ({
    id: nextElementId("cg"),
    type: "photo",
    x: box.x,
    y: box.y,
    w: box.w,
    h: box.h,
    fit,
    radius,
    strokeWidth: 0,
    strokeColor: "#111111",
    srcIndex: Math.max(0, Math.floor(order[i] ?? i)),
    opacity: 1,
  }));
  return {
    version: 1,
    ratio,
    bg: opts.bg ?? COLLAGE_DEFAULTS.bg,
    longEdge: opts.longEdge ?? COLLAGE_DEFAULTS.longEdge,
    elements,
  };
}

/** 换位：把第 `from` 格和第 `to` 格的素材对调（返回新数组） */
export function swapSlots(order: number[], from: number, to: number): number[] {
  if (from === to) return order;
  if (from < 0 || to < 0 || from >= order.length || to >= order.length) return order;
  const out = [...order];
  const tmp = out[from];
  out[from] = out[to];
  out[to] = tmp;
  return out;
}

/** 格子数（前端要按它显示「需要几张」） */
export function slotCount(tpl: CollageTemplate): number {
  return tpl.cells.length;
}
