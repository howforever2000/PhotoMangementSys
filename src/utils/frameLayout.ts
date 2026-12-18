/**
 * 加边框 / 自由排版 · 布局模型（FEAT-256）
 *
 * ## 为什么用「相对坐标 + 一份 JSON 文档」
 *
 * 这个工具的核心诉求是**用户自己定义元素与布局**：照片、文字、色块、线条各自放在
 * 画布的哪个位置、多大、什么颜色，都由用户拖出来。要让这份自由可复用、可保存、
 * 可被后端原样渲染，就必须有一份**与像素无关**的布局描述：
 *
 *   - 坐标 `x/y/w/h` 全部是画布宽/高的 0~1 比例 —— 换成品尺寸（2000px 或 4000px）
 *     版式完全不变，预览（浏览器）与出图（Pillow）能用同一份数值；
 *   - 字号 / 描边 / 字距都按**画布高度**的比例存 —— 同一份布局在小屏预览与
 *     4K 出图上视觉一致，而不是预览好看、出图里文字小得看不见；
 *   - 元素类型只有五种（photo / text / rect / line / holes），够拼出留白边框、
 *     杂志封面、胶片边、双图拼贴这些常见版式，也不至于变成半成品画图软件。
 *
 * ## 与后端的契约
 *
 * 本文件的 `FrameDoc` 与 `python/ai_studio/frame_render.py` 读取的 JSON **同构**。
 * 改字段必须两边一起改，`frameLayout.test.ts` 守住纯函数侧的行为。
 */
import rawFramePresets from "../../python/ai_studio/frame_presets.json" with { type: "json" };

/** 成品比例。`photo` = 跟随原图比例（只加边距，不裁剪构图） */
export type FrameRatio = "1:1" | "4:5" | "3:2" | "4:3" | "6:5" | "16:9" | "photo";

/**
 * 元素类型。
 *
 * `holes` = **齿**孔带**（2026-12-13）**：
 * 胶片边框的齿孔不是「画一堆色块」能摆好的 —— 32 个孔手摆既累又对不齐，换个成品
 * 尺寸还会错位。所以给它一个独立类型：盒子的**高 = 孔的边长**、**宽 = 整条孔带**，
 * 孔数由宽度自动算，两端对齐、间距均分。几何只由 `holeRects()` 算出，
 * 浏览器预览与 Pillow 出图共用同一个公式。
 */
export type FrameElType = "photo" | "text" | "rect" | "line" | "holes";

export type FrameFont = "sans" | "serif" | "mono";

export interface FrameElement {
  id: string;
  type: FrameElType;
  /** 左上角 x（画布宽的 0~1） */
  x: number;
  /** 左上角 y（画布高的 0~1） */
  y: number;
  /** 宽（画布宽的 0~1） */
  w: number;
  /** 高（画布高的 0~1） */
  h: number;
  /** 0~1，缺省 1 */
  opacity?: number;

  /* ---- photo ---- */
  /** 引用素材托盘里的第几张（0 起）。批处理时由后端逐张替换 */
  srcIndex?: number;
  /** contain = 整张可见（留白）、cover = 铺满裁切 */
  fit?: "contain" | "cover";
  /** 圆角：相对「短边」的比例（0 = 直角，0.5 = 圆） */
  radius?: number;
  /**
   * 磨砂玻璃（2026-12-20）：模糊半径，相对元素短边的比例（0 = 不模糊，上限 0.5）。
   * 配合 `fit: cover` 铺满作底，就是「用原图边缘做磨砂玻璃边框」：
   * 预览（CSS filter: blur）与出图（Pillow GaussianBlur）同一套半径口径。
   */
  blur?: number;
  /** 磨砂玻璃的白色蒙层透明度（0~1，0 = 不加）：模糊底泛白才有「毛玻璃」质感 */
  veil?: number;
  /**
   * 切图模式（FEAT-278 并入拼图）：为 true 时这一格不画「整张照片」，
   * 而是把同一张照片按画布铺满后**露出本格对应的切片**——各格拼起来就是原图。
   * 只影响预览（FrameCanvas）；出片由 `workflows/split.py` 按同一套格子几何裁剪。
   */
  slice?: boolean;
  /** 描边宽度：相对画布高度的比例 */
  strokeWidth?: number;
  strokeColor?: string;

  /* ---- text ---- */
  /** 文本内容，支持 {exif} 占位符（见 FRAME_TOKENS） */
  text?: string;
  /** 字号：相对画布高度的比例 */
  fontSize?: number;
  color?: string;
  weight?: "normal" | "bold";
  font?: FrameFont;
  align?: "left" | "center" | "right";
  /** 字距：相对字号的倍数（0.2 = 每个字之间空 0.2 个字宽） */
  letterSpacing?: number;
  /** 行高倍数，缺省 1.32 */
  lineHeight?: number;
  uppercase?: boolean;

  /* ---- rect / line / holes ---- */
  /** 色块填充色；line 用 color；holes 用 fill（齿孔颜色，通常是片基透光的那种白） */
  fill?: string;
}

export interface FrameDoc {
  version: 1;
  ratio: FrameRatio;
  /** 画布底色（#rrggbb） */
  bg: string;
  /** 成品长边像素 */
  longEdge: number;
  elements: FrameElement[];
}

/** 解析一份版式 JSON（空 / 坏 JSON 返回 null，交给调用方决定回落什么） */
export function parseFrameDoc(raw: string | undefined | null): FrameDoc | null {
  if (!raw || !raw.trim()) return null;
  try {
    return normalizeFrameDoc(JSON.parse(raw));
  } catch {
    return null;
  }
}

/**
 * 版式的一句话摘要（创意组合的步骤卡用）。
 *
 * 为什么不让界面直接显示 JSON：一步的参数区里塞 2KB 的 JSON，用户既看不懂也看不到
 * 「这一步到底会做什么」；摘要回答的是「几张图、几个字、什么比例、多长边」。
 * `emptyFallback`：版式为空时各算子的兜底不同 —— 加边框落「默认白边」、
 * 拼图落「默认四宫格」（FEAT-274），由调用方按算子传入。
 */
export function frameLayoutSummary(raw: string | undefined | null, emptyFallback = "默认白边（底部带拍摄参数）"): string {
  const doc = parseFrameDoc(raw);
  if (!doc) return emptyFallback;
  const photos = doc.elements.filter((e) => e.type === "photo").length;
  const texts = doc.elements.filter((e) => e.type === "text").length;
  const ratio = doc.ratio === "photo" ? "跟随原图" : doc.ratio;
  return `${photos} 图 · ${texts} 文字 · ${ratio} · 长边 ${doc.longEdge}px`;
}

/* ---------------- 常量 ---------------- */

/** 比例 → 宽高比（width / height）。`photo` 交给调用方按原图算。 */
export const RATIO_ASPECT: Record<Exclude<FrameRatio, "photo">, number> = {
  "1:1": 1,
  "4:5": 4 / 5,
  "3:2": 3 / 2,
  "4:3": 4 / 3,
  "6:5": 6 / 5,
  "16:9": 16 / 9,
};

export const RATIO_OPTIONS: Array<{ value: FrameRatio; label: string }> = [
  { value: "photo", label: "跟随原图" },
  { value: "1:1", label: "1:1 方图" },
  { value: "4:5", label: "4:5 竖图" },
  { value: "6:5", label: "6:5 胶片条" },
  { value: "4:3", label: "4:3 横图" },
  { value: "3:2", label: "3:2 宽幅" },
  { value: "16:9", label: "16:9 电影宽幅" },
];

/** 长边可选值：默认 3000（足够 4K 屏、单张 JPG 约 1~2MB） */
export const LONG_EDGE_OPTIONS = [2000, 3000, 4000, 6000];

/** EXIF / 环境占位符：前端预览与 Python 出图共用同一套名字 */
export const FRAME_TOKENS: Array<{ token: string; label: string }> = [
  { token: "{filename}", label: "文件名" },
  { token: "{date}", label: "拍摄日期 2024-12-21" },
  { token: "{time}", label: "拍摄时间 10:57" },
  { token: "{datetime}", label: "完整时间" },
  { token: "{year}", label: "年份" },
  { token: "{shutter}", label: "快门 1/3000s" },
  { token: "{aperture}", label: "光圈 f/1.7" },
  { token: "{iso}", label: "ISO 100" },
  { token: "{focal}", label: "焦距 6.72mm" },
  { token: "{camera}", label: "相机型号（出图时读）" },
  { token: "{lens}", label: "镜头（出图时读）" },
  { token: "{location}", label: "地点" },
];

/** 字号档位（相对画布高度）—— 滑杆无法给出「9.5px 铅字感」，直接给档 */
export const FONT_SIZE_STEPS = [0.014, 0.018, 0.024, 0.032, 0.044, 0.06, 0.08];

/* ---------------- 小工具 ---------------- */

let seq = 0;

/** 元素 id：只在本地渲染/选中用，不要求跨会话稳定 */
export function nextElementId(prefix = "el"): string {
  seq += 1;
  return `${prefix}${seq.toString(36)}${Math.random().toString(36).slice(2, 5)}`;
}

export function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

/** 取整到 0.001（0.1% 画布）—— 拖拽产生的浮点噪声不该进布局文件 */
export function round3(v: number): number {
  return Math.round(v * 1000) / 1000;
}

/** 画布输出像素尺寸：长边固定，短边按比例；`photo` 用原图宽高比 */
export function aspectOf(ratio: FrameRatio, photoAspect = 3 / 2): number {
  if (ratio === "photo") return Math.max(0.2, photoAspect || 1.5);
  return RATIO_ASPECT[ratio];
}

export function canvasPixels(
  doc: Pick<FrameDoc, "ratio" | "longEdge">,
  photoAspect = 3 / 2,
): { width: number; height: number } {
  const aspect = aspectOf(doc.ratio, photoAspect);
  const long = Math.max(200, Math.round(doc.longEdge));
  return aspect >= 1
    ? { width: long, height: Math.max(2, Math.round(long / aspect)) }
    : { width: Math.max(2, Math.round(long * aspect)), height: long };
}

/* ---------------- 占位符 ---------------- */

export type FrameTokenMap = Record<string, string>;

/** 把 `{date}` 之类的占位符替换成值；未知占位符原样保留（用户能看出自己打错了） */
export function applyTokens(text: string, tokens: FrameTokenMap): string {
  if (!text) return "";
  return text.replace(/\{([a-z_]+)\}/gi, (raw, name: string) => {
    const v = tokens[name.toLowerCase()];
    return v == null || v === "" ? raw : v;
  });
}

/** 从文件路径取文件名（预览用；Python 侧用 basename） */
export function fileNameOf(path: string): string {
  const i = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
  return i >= 0 ? path.slice(i + 1) : path;
}

/** 由一条采集到的 EXIF 行构造占位符取值表
 *
 * 两种数据源都能喂进来：库里的 `AlbumContentRow`（有地点、没有机型）与
 * 直接读 EXIF 的 `PhotoExif`（有机型/镜头、没有反编码地点）。
 * 缺的键不写死空串，而是留给 `applyTokens` 保留占位符原文 —— 预览宁可显示
 * "{camera}" 也不显示一个假型号。
 */
export function tokensFromMeta(
  path: string,
  meta: {
    shoot_time?: string | null;
    shutter_speed?: string | null;
    aperture?: string | null;
    iso?: string | null;
    focal_length?: string | null;
    location?: string | null;
    place?: string | null;
    camera?: string | null;
    lens?: string | null;
  } | null,
): FrameTokenMap {
  const dt = (meta?.shoot_time ?? "").trim();
  const [date = "", time = ""] = dt.split(/[ T]/);
  const tokens: FrameTokenMap = {
    filename: fileNameOf(path),
    date,
    time: time.slice(0, 5),
    datetime: dt,
    year: date.slice(0, 4),
    shutter: meta?.shutter_speed ?? "",
    aperture: meta?.aperture ?? "",
    iso: meta?.iso ? `ISO ${meta.iso}` : "",
    focal: meta?.focal_length ?? "",
    location: meta?.location ?? meta?.place ?? "",
    camera: meta?.camera ?? "",
    lens: meta?.lens ?? "",
  };
  // 值为空的键删掉：这样 `applyTokens` 会保留占位符原文（可诊断），
  // 而不是把「{camera}」悄悄换成空白，用户以为版式坏了
  for (const key of Object.keys(tokens)) if (!tokens[key]) delete tokens[key];
  return tokens;
}

/* ---------------- 元素工厂 ---------------- */

const DEFAULT_TEXT = "{filename}";

export function photoElement(srcIndex = 0, box?: Partial<FrameElement>): FrameElement {
  return {
    id: nextElementId("ph"),
    type: "photo",
    x: 0.08,
    y: 0.08,
    w: 0.84,
    h: 0.84,
    fit: "contain",
    radius: 0,
    blur: 0,
    veil: 0,
    strokeWidth: 0,
    strokeColor: "#111111",
    srcIndex,
    opacity: 1,
    ...box,
  };
}

export function textElement(text = DEFAULT_TEXT, box?: Partial<FrameElement>): FrameElement {
  return {
    id: nextElementId("tx"),
    type: "text",
    x: 0.08,
    y: 0.86,
    w: 0.5,
    h: 0.06,
    text,
    fontSize: 0.024,
    color: "#111111",
    weight: "normal",
    font: "sans",
    align: "left",
    letterSpacing: 0,
    lineHeight: 1.32,
    uppercase: false,
    opacity: 1,
    ...box,
  };
}

export function rectElement(box?: Partial<FrameElement>): FrameElement {
  return {
    id: nextElementId("rc"),
    type: "rect",
    x: 0.06,
    y: 0.06,
    w: 0.88,
    h: 0.02,
    fill: "#111111",
    opacity: 1,
    ...box,
  };
}

export function lineElement(box?: Partial<FrameElement>): FrameElement {
  return {
    id: nextElementId("ln"),
    type: "line",
    x: 0.08,
    y: 0.9,
    w: 0.2,
    h: 0.004,
    color: "#111111",
    opacity: 1,
    ...box,
  };
}

/** 齿孔带：盒子高 = 孔径、宽 = 整条孔带（孔数自动算） */
export function holesElement(box?: Partial<FrameElement>): FrameElement {
  return {
    id: nextElementId("hl"),
    type: "holes",
    x: 0.03,
    y: 0.05,
    w: 0.94,
    h: 0.03,
    fill: "#e8e8e8",
    opacity: 1,
    ...box,
  };
}

/**
 * 齿孔几何（纯函数，浏览器预览与 Pillow 共用同一份公式）
 *
 * 输入是**像素**尺寸（齿孔是方的，用比例算会因画布宽高比被拉长），输出每个孔的位置。
 * 规则：
 *   - 孔径 = 盒子高（跟着盒子高度走，拖高就变大）；
 *   - 孔数由盒子宽自动算（**孔隙 ≈ 1.15 孔径**）。这个比值不是随便定的：
 *     参考 PhotoFrame（jackerkun.github.io/PhotoFrame，js/film-frame.js）的 135 齿孔
 *     尺寸 —— 孔高 ≈ 短边 5.3%、孔距 ≈ 短边 10%，换算过来孔隙 ≈ 1.1~1.2 孔径；
 *   - **两端对齐**：首孔贴左、末孔贴右，中间均分 —— 否则带子宽一点就会右边空一截。
 */
export interface HoleRect {
  x: number;
  y: number;
  w: number;
  h: number;
  r: number;
}

export function holeRects(bw: number, bh: number): HoleRect[] {
  if (!(bw > 0) || !(bh > 0)) return [];
  // 孔径不能超过带宽的 1/3，否则算出来只有 2 个巨孔，看起来不像胶片
  const side = Math.max(1, Math.min(bh, bw / 3));
  const gap = side * 1.15;
  const count = Math.max(2, Math.floor((bw + gap) / (side + gap)));
  const step = count > 1 ? (bw - side) / (count - 1) : 0;
  const y = (bh - side) / 2;
  const r = side * 0.23;
  const out: HoleRect[] = [];
  for (let i = 0; i < count; i += 1) out.push({ x: i * step, y, w: side, h: side, r });
  return out;
}

/** 按类型造一个新元素（「添加」按钮用） */
export function makeElement(type: FrameElType, srcIndex = 0): FrameElement {
  switch (type) {
    case "photo":
      return photoElement(srcIndex);
    case "text":
      return textElement();
    case "rect":
      return rectElement();
    case "holes":
      return holesElement();
    default:
      return lineElement();
  }
}

/* ---------------- 预设版式 ---------------- */

export interface FramePreset {
  id: string;
  label: string;
  /** 一句话说明这个版式长什么样（下拉/按钮的 title） */
  hint: string;
  build: () => FrameDoc;
}

/**
 * 预设不是「模板引擎」，只是几份现成的 FrameDoc。
 * 用户套用后可以继续拖 —— 这正是「自由」的含义：起点有样子，之后不受限。
 *
 * **单一真相源：`python/ai_studio/frame_presets.json`**。
 * 链条里的「加边框」组件在没带版式时需要一份默认版式，那也要 Python 侧读得到；
 * 两边各写一份预设，第一周就会漂移。与 `op_catalog.json` 同一套做法：JSON 是事实，
 * 代码只做适配。
 */
interface RawPresetFile {
  presets: Array<{ id: string; label: string; hint: string; doc: unknown }>;
}

const rawPresets = (rawFramePresets as unknown as RawPresetFile).presets;

export const FRAME_PRESETS: FramePreset[] = rawPresets.map((p) => ({
  id: p.id,
  label: p.label,
  hint: p.hint,
  /* 每次套用都走一次 normalize：深拷贝 + 补元素 id + 夹取非法值。
     预设文件里不写元素 id，由 normalizeElement 现场生成。 */
  build: () => normalizeFrameDoc(JSON.parse(JSON.stringify(p.doc))),
}));

export function presetById(id: string): FramePreset | undefined {
  return FRAME_PRESETS.find((p) => p.id === id);
}

/** 默认文档 = 经典白边（一进来就能看见「框」长什么样） */
export function defaultFrameDoc(): FrameDoc {
  return FRAME_PRESETS[0].build();
}

/* ---------------- 规范化 / 校验 ---------------- */

/**
 * 把外部来的文档收成合法文档（旧布局、手改 JSON、损坏的 localStorage 都要能兜住）。
 *
 * 原则：**能修就修，不能修就丢元素，绝不整份失败** —— 一份坏掉的布局不该让
 * 用户连画布都看不到；丢掉的元素在控制台留一条记录，便于排查。
 */
export function normalizeFrameDoc(input: unknown): FrameDoc {
  const raw = (input ?? {}) as Partial<FrameDoc> & { elements?: unknown };
  const ratio: FrameRatio =
    raw.ratio === "1:1" ||
    raw.ratio === "4:5" ||
    raw.ratio === "3:2" ||
    raw.ratio === "4:3" ||
    raw.ratio === "6:5" ||
    raw.ratio === "16:9"
      ? raw.ratio
      : "photo";
  const longEdge = clamp(Number(raw.longEdge) || 3000, 600, 12000);
  const bg = typeof raw.bg === "string" && /^#[0-9a-f]{3,8}$/i.test(raw.bg) ? raw.bg : "#ffffff";
  const elements: FrameElement[] = [];
  for (const item of Array.isArray(raw.elements) ? raw.elements : []) {
    const el = normalizeElement(item);
    if (el) elements.push(el);
  }
  if (!elements.length) elements.push(photoElement(0, { x: 0.08, y: 0.08, w: 0.84, h: 0.84 }));
  return { version: 1, ratio, bg, longEdge, elements };
}

const VALID_TYPES: FrameElType[] = ["photo", "text", "rect", "line", "holes"];

export function normalizeElement(input: unknown): FrameElement | null {
  const raw = (input ?? {}) as Partial<FrameElement>;
  const type = VALID_TYPES.includes(raw.type as FrameElType) ? (raw.type as FrameElType) : null;
  if (!type) return null;
  const w = clamp(Number(raw.w) || 0.2, 0.002, 1);
  const h = clamp(Number(raw.h) || 0.02, 0.001, 1);
  const el: FrameElement = {
    id: typeof raw.id === "string" && raw.id ? raw.id : nextElementId(),
    type,
    x: clamp(Number(raw.x) || 0, -0.5, 1.5),
    y: clamp(Number(raw.y) || 0, -0.5, 1.5),
    w,
    h,
    opacity: clamp(Number(raw.opacity ?? 1), 0, 1),
  };
  if (type === "photo") {
    el.srcIndex = Math.max(0, Math.floor(Number(raw.srcIndex) || 0));
    el.fit = raw.fit === "cover" ? "cover" : "contain";
    el.radius = clamp(Number(raw.radius) || 0, 0, 0.5);
    el.blur = clamp(Number(raw.blur) || 0, 0, 0.5);
    el.veil = clamp(Number(raw.veil) || 0, 0, 1);
    el.strokeWidth = clamp(Number(raw.strokeWidth) || 0, 0, 0.1);
    el.strokeColor = typeof raw.strokeColor === "string" ? raw.strokeColor : "#111111";
  }
  if (type === "text") {
    el.text = typeof raw.text === "string" ? raw.text : DEFAULT_TEXT;
    el.fontSize = clamp(Number(raw.fontSize) || 0.024, 0.004, 0.4);
    el.color = typeof raw.color === "string" ? raw.color : "#111111";
    el.weight = raw.weight === "bold" ? "bold" : "normal";
    el.font = raw.font === "serif" || raw.font === "mono" ? raw.font : "sans";
    el.align = raw.align === "center" || raw.align === "right" ? raw.align : "left";
    el.letterSpacing = clamp(Number(raw.letterSpacing) || 0, 0, 1);
    el.lineHeight = clamp(Number(raw.lineHeight) || 1.32, 0.8, 3);
    el.uppercase = !!raw.uppercase;
  }
  if (type === "rect") el.fill = typeof raw.fill === "string" ? raw.fill : "#111111";
  if (type === "holes") el.fill = typeof raw.fill === "string" ? raw.fill : "#e8e8e8";
  if (type === "line") el.color = typeof raw.color === "string" ? raw.color : "#111111";
  return el;
}

/* ---------------- 编辑操作（纯函数，返回新文档） ---------------- */

function withElements(doc: FrameDoc, elements: FrameElement[]): FrameDoc {
  return { ...doc, elements };
}

/** 改一个元素（不改入参：返回新文档 + 新元素） */
export function patchElement(doc: FrameDoc, id: string, patch: Partial<FrameElement>): FrameDoc {
  let hit = false;
  const elements = doc.elements.map((el) => {
    if (el.id !== id) return el;
    hit = true;
    return { ...el, ...patch };
  });
  return hit ? withElements(doc, elements) : doc;
}

export function removeElement(doc: FrameDoc, id: string): FrameDoc {
  return withElements(
    doc,
    doc.elements.filter((el) => el.id !== id),
  );
}

export function addElement(doc: FrameDoc, el: FrameElement): FrameDoc {
  return withElements(doc, [...doc.elements, el]);
}

/**
 * 拖动：位移按画布比例给出，并夹在 [-0.4, 1.4] 内。
 * 允许**部分出画**（用户可能就想让文字压出边界），但不允许拖丢到看不见。
 */
export function moveElement(doc: FrameDoc, id: string, dx: number, dy: number): FrameDoc {
  const el = doc.elements.find((e) => e.id === id);
  if (!el) return doc;
  return patchElement(doc, id, {
    x: round3(clamp(el.x + dx, -0.4, 1.4)),
    y: round3(clamp(el.y + dy, -0.4, 1.4)),
  });
}

/** 缩放：只动右下角，最小 0.5% 画布，避免缩成一条看不见的线 */
export function resizeElement(doc: FrameDoc, id: string, dw: number, dh: number): FrameDoc {
  const el = doc.elements.find((e) => e.id === id);
  if (!el) return doc;
  return patchElement(doc, id, {
    w: round3(clamp(el.w + dw, 0.005, 2)),
    h: round3(clamp(el.h + dh, 0.002, 2)),
  });
}

/** 层级：+1 上移一层、-1 下移一层（数组顺序即绘制顺序） */
export function reorderElement(doc: FrameDoc, id: string, delta: number): FrameDoc {
  const i = doc.elements.findIndex((el) => el.id === id);
  if (i < 0) return doc;
  const j = clamp(i + delta, 0, doc.elements.length - 1);
  if (i === j) return doc;
  const elements = [...doc.elements];
  const [el] = elements.splice(i, 1);
  elements.splice(j, 0, el);
  return withElements(doc, elements);
}

export type AlignAxis = "left" | "center" | "right" | "top" | "middle" | "bottom";

/** 对齐到画布（不是对齐到别的元素 —— 单人排版里「居中」就是居中于画面） */
export function alignElement(doc: FrameDoc, id: string, axis: AlignAxis): FrameDoc {
  const el = doc.elements.find((e) => e.id === id);
  if (!el) return doc;
  switch (axis) {
    case "left":
      return patchElement(doc, id, { x: 0 });
    case "center":
      return patchElement(doc, id, { x: round3((1 - el.w) / 2) });
    case "right":
      return patchElement(doc, id, { x: round3(1 - el.w) });
    case "top":
      return patchElement(doc, id, { y: 0 });
    case "middle":
      return patchElement(doc, id, { y: round3((1 - el.h) / 2) });
    default:
      return patchElement(doc, id, { y: round3(1 - el.h) });
  }
}

export function duplicateElement(doc: FrameDoc, id: string): FrameDoc {
  const el = doc.elements.find((e) => e.id === id);
  if (!el) return doc;
  const copy: FrameElement = {
    ...el,
    id: nextElementId(),
    x: round3(clamp(el.x + 0.02, -0.4, 1.4)),
    y: round3(clamp(el.y + 0.02, -0.4, 1.4)),
  };
  return withElements(doc, [...doc.elements, copy]);
}

/**
 * 吸附：把拖拽后的边/中线吸到画布的 0 / 0.5 / 1，阈值 0.008（约 0.8% 画布）。
 * 返回吸附后的 (x, y) —— 只吸位置，不改尺寸。
 */
export function snapPosition(x: number, y: number, w: number, h: number): { x: number; y: number } {
  const T = 0.008;
  const cand = [0, 0.5, 1];
  const snapAxis = (start: number, size: number, edges: number[]) => {
    for (const c of cand) {
      for (const e of edges) {
        const pos = c - e * size;
        if (Math.abs(start - pos) <= T) return round3(pos);
      }
    }
    return start;
  };
  return {
    x: snapAxis(x, w, [0, 0.5, 1]),
    y: snapAxis(y, h, [0, 0.5, 1]),
  };
}

/* ---------------- 作业计划 ---------------- */

/**
 * 出图计划：一份布局对 N 张素材，到底出几张？
 *
 * - 布局只引用了**一个** photo 元素（srcIndex=0）且托盘有多张 → **逐张出片**：
 *   这是「批量加边框」的主用法；
 * - 布局引用了多个不同 srcIndex → **拼成一张**：双图拼贴这类版式，
 *   托盘里的第 1、2 张进入同一张成品。
 *
 * 规则必须与 Python 侧 `frame.py` 一致（它会按同一判定决定循环）。
 */
export function frameJobPlan(
  doc: FrameDoc,
  photoCount: number,
): { mode: "batch" | "collage"; jobs: number } {
  const used = [...new Set(doc.elements.filter((e) => e.type === "photo").map((e) => e.srcIndex ?? 0))];
  if (used.length <= 1) return { mode: "batch", jobs: Math.max(1, photoCount) };
  return { mode: "collage", jobs: 1 };
}
