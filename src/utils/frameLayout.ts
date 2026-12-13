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
 *   - 元素类型只有四种（photo / text / rect / line），够拼出留白边框、
 *     杂志封面、胶片边、双图拼贴这些常见版式，也不至于变成半成品画图软件。
 *
 * ## 与后端的契约
 *
 * 本文件的 `FrameDoc` 与 `python/ai_studio/frame_render.py` 读取的 JSON **同构**。
 * 改字段必须两边一起改，`frameLayout.test.ts` 守住纯函数侧的行为。
 */

/** 成品比例。`photo` = 跟随原图比例（只加边距，不裁剪构图） */
export type FrameRatio = "1:1" | "4:5" | "3:2" | "16:9" | "photo";

export type FrameElType = "photo" | "text" | "rect" | "line";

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

  /* ---- rect / line ---- */
  /** 色块填充色；line 用 color */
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

/* ---------------- 常量 ---------------- */

/** 比例 → 宽高比（width / height）。`photo` 交给调用方按原图算。 */
export const RATIO_ASPECT: Record<Exclude<FrameRatio, "photo">, number> = {
  "1:1": 1,
  "4:5": 4 / 5,
  "3:2": 3 / 2,
  "16:9": 16 / 9,
};

export const RATIO_OPTIONS: Array<{ value: FrameRatio; label: string }> = [
  { value: "photo", label: "跟随原图" },
  { value: "1:1", label: "1:1 方图" },
  { value: "4:5", label: "4:5 竖图" },
  { value: "3:2", label: "3:2 横图" },
  { value: "16:9", label: "16:9 宽幅" },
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

/** 按类型造一个新元素（「添加」按钮用） */
export function makeElement(type: FrameElType, srcIndex = 0): FrameElement {
  switch (type) {
    case "photo":
      return photoElement(srcIndex);
    case "text":
      return textElement();
    case "rect":
      return rectElement();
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
 */
export const FRAME_PRESETS: FramePreset[] = [
  {
    id: "classic",
    label: "经典白边",
    hint: "四周留白 + 底部左侧机型、右侧参数，居中品牌字",
    build: () => ({
      version: 1,
      ratio: "photo",
      bg: "#ffffff",
      longEdge: 3000,
      elements: [
        // 「跟随原图」画布下，**方形比例框**（w==h）才能让照片正好铺满：
        // 画布宽高比 = 照片宽高比，所以 w/h 只要等于 1 就不会留出内白边。
        photoElement(0, { x: 0.07, y: 0.05, w: 0.86, h: 0.86 }),
        textElement("{camera}", {
          x: 0.07,
          y: 0.915,
          w: 0.34,
          h: 0.03,
          fontSize: 0.022,
          weight: "bold",
          uppercase: true,
          letterSpacing: 0.04,
        }),
        textElement("{shutter}  {aperture}  {iso}  {focal}", {
          x: 0.07,
          y: 0.945,
          w: 0.4,
          h: 0.026,
          fontSize: 0.013,
          letterSpacing: 0.06,
        }),
        textElement("PHOTOGRAPHY", {
          x: 0.5,
          y: 0.915,
          w: 0.43,
          h: 0.035,
          fontSize: 0.028,
          align: "right",
          uppercase: true,
          letterSpacing: 0.3,
        }),
      ],
    }),
  },
  {
    id: "plain",
    label: "极简留白",
    hint: "只加边距，不加任何文字与线条",
    build: () => ({
      version: 1,
      ratio: "photo",
      bg: "#ffffff",
      longEdge: 3000,
      elements: [photoElement(0, { x: 0.08, y: 0.08, w: 0.84, h: 0.84 })],
    }),
  },
  {
    id: "dark",
    label: "暗场压角",
    hint: "深色底 + 左下角小字，适合夜景/星空",
    build: () => ({
      version: 1,
      ratio: "photo",
      bg: "#0d0d10",
      longEdge: 3000,
      elements: [
        photoElement(0, { x: 0.06, y: 0.05, w: 0.88, h: 0.88 }),
        textElement("{date}  {time}", {
          x: 0.06,
          y: 0.945,
          w: 0.3,
          h: 0.026,
          fontSize: 0.015,
          color: "#d8dbe4",
          letterSpacing: 0.08,
        }),
        textElement("{shutter} · {aperture} · {iso}", {
          x: 0.06,
          y: 0.968,
          w: 0.5,
          h: 0.024,
          fontSize: 0.014,
          color: "#8b93a5",
          letterSpacing: 0.1,
        }),
        textElement("MILKY WAY", {
          x: 0.55,
          y: 0.945,
          w: 0.39,
          h: 0.035,
          fontSize: 0.024,
          color: "#f2f4f8",
          align: "right",
          uppercase: true,
          letterSpacing: 0.34,
        }),
      ],
    }),
  },
  {
    id: "magazine",
    label: "杂志留白",
    hint: "上方大标题 + 细线，照片靠下、底部留空",
    build: () => ({
      version: 1,
      ratio: "4:5",
      bg: "#f6f4ef",
      longEdge: 3000,
      elements: [
        textElement("MOMENTS", {
          x: 0.08,
          y: 0.07,
          w: 0.84,
          h: 0.08,
          fontSize: 0.075,
          weight: "bold",
          letterSpacing: 0.12,
          color: "#1a1a1a",
        }),
        rectElement({ x: 0.08, y: 0.175, w: 0.16, h: 0.004, fill: "#1a1a1a" }),
        textElement("{location}", {
          x: 0.08,
          y: 0.195,
          w: 0.5,
          h: 0.03,
          fontSize: 0.02,
          color: "#6b6b6b",
          letterSpacing: 0.08,
        }),
        photoElement(0, { x: 0.08, y: 0.25, w: 0.84, h: 0.62 }),
        textElement("{date}", {
          x: 0.08,
          y: 0.9,
          w: 0.4,
          h: 0.03,
          fontSize: 0.02,
          color: "#6b6b6b",
          letterSpacing: 0.1,
        }),
        textElement("{shutter} · {aperture} · {iso}", {
          x: 0.48,
          y: 0.9,
          w: 0.44,
          h: 0.03,
          fontSize: 0.018,
          color: "#6b6b6b",
          align: "right",
          letterSpacing: 0.08,
        }),
      ],
    }),
  },
  {
    id: "collage2",
    label: "双图拼贴",
    hint: "上下两张（素材托盘前两张），各自带一行小字",
    build: () => ({
      version: 1,
      ratio: "4:5",
      bg: "#ffffff",
      longEdge: 3000,
      elements: [
        photoElement(0, { x: 0.07, y: 0.06, w: 0.86, h: 0.4 }),
        textElement("{filename}", {
          x: 0.07,
          y: 0.468,
          w: 0.6,
          h: 0.026,
          fontSize: 0.016,
          color: "#555555",
        }),
        photoElement(1, { x: 0.07, y: 0.51, w: 0.86, h: 0.4 }),
        textElement("{filename}", {
          x: 0.07,
          y: 0.918,
          w: 0.6,
          h: 0.026,
          fontSize: 0.016,
          color: "#555555",
        }),
      ],
    }),
  },
  {
    id: "film",
    label: "胶片边框",
    hint: "黑底 + 内嵌白线，右侧竖排参数",
    build: () => ({
      version: 1,
      ratio: "3:2",
      bg: "#111111",
      longEdge: 3000,
      elements: [
        photoElement(0, { x: 0.04, y: 0.07, w: 0.8, h: 0.86, fit: "contain" }),
        rectElement({
          x: 0.87,
          y: 0.07,
          w: 0.002,
          h: 0.86,
          fill: "#3a3a3a",
        }),
        textElement("35mm · {iso}", {
          x: 0.895,
          y: 0.07,
          w: 0.09,
          h: 0.4,
          fontSize: 0.014,
          color: "#c9c9c9",
          letterSpacing: 0.1,
        }),
        textElement("{date}", {
          x: 0.895,
          y: 0.9,
          w: 0.09,
          h: 0.03,
          fontSize: 0.013,
          color: "#8a8a8a",
          letterSpacing: 0.04,
        }),
      ],
    }),
  },
];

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
    raw.ratio === "1:1" || raw.ratio === "4:5" || raw.ratio === "3:2" || raw.ratio === "16:9"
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

const VALID_TYPES: FrameElType[] = ["photo", "text", "rect", "line"];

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
