/**
 * 材质注册表（FEAT-252）—— 全站「材质」的唯一声明源
 * ---------------------------------------------------------------------------
 * 目的：加一种材质 = 在下面的 MATERIALS 里**加一条**，不用再改
 *   prefs 白名单 / theme store / 主题弹窗 / 任何组件。
 *
 * 三条契约（新增材质时只需要满足它们）：
 *   1) `bodyClass`：CSS 令牌块 `body.mat-xxx { --glass-blur: … }` 的宿主。
 *      取值仍写 CSS（Q2-C 混合式）—— 这样 `prefers-reduced-transparency`、
 *      媒体查询、首帧无闪烁都照旧工作；注册表只登记「这一档拥有哪些变量」。
 *   2) `tokenNames`：该档会覆写的 CSS 变量清单。DEV 下引擎用它校验
 *      「登记了但 CSS 没定义」的漏配（见 applyMaterial.ts 的 checkTokens）。
 *   3) `backdrop` / `optics` / `widget`：材质的三件语义属性 ——
 *      是否开 backdrop-filter、光学档位、仪表墙映射。
 *      内联路径（cardStyle / dialogVarStyle）与 UiWidget 都从这里取，不再各写一份判断。
 *
 * 消费者侧（组件）只需要一个钩子：根元素加 `class="m-glass"` 或 `v-glass`，
 * 就自动拿到当前材质的全部光学（模糊 / 壁厚 / 棱环 / 光池）。见 main.css 的
 * 「材质消费方清单」与 directives/glass.ts。
 *
 * 边界（C4）：浮层（--float-* + #liquid-lens 折射）与仪表墙（--w-*）是**独立材质域**，
 * 不受这里控制 —— 前者永远是折射浮层，后者用固定 24px 模糊。
 */

/** 材质 id。加材质时先进这个联合类型，再往 MATERIALS 里加一条。 */
export type MaterialId = "plain" | "liquid" | "frost";

/** 光学档位：none=纯实色 / static=静态光学（壁厚+光池+棱环，无位移）/ refraction=真折射 */
export type MaterialOptics = "none" | "static" | "refraction";

/** 仪表墙（FEAT-110 / FEAT-117）的映射档位 */
export type WidgetMaterialId = "glass" | "plain";

export interface MaterialDef {
  /** 唯一 id，同时是 prefs.material 的取值 */
  id: MaterialId;
  /** 主题弹窗里的按钮文字 */
  label: string;
  /** 主题弹窗里的一句话说明 */
  hint: string;
  /** body 上挂的类名（CSS 令牌块宿主） */
  bodyClass: string;
  /** 光学档位（语义标记，供文档与后续按档位分派用） */
  optics: MaterialOptics;
  /** 是否启用 backdrop-filter（内联路径据此决定下发 none 还是滤镜串） */
  backdrop: boolean;
  /** 仪表墙映射（原 FEAT-117 的 widgetMaterial 派生规则） */
  widget: WidgetMaterialId;
  /** 该档覆写的 CSS 变量清单：值仍写 CSS，这里只登记名字供 DEV 校验 */
  tokenNames: readonly string[];
  /** 一屏建议最多几块该材质的面板（0 = 不限）；超过会有性能风险 */
  budgetMaxSurfaces: number;
  /**
   * 玻璃的**明度/对比分级**：[brightness, contrast]，两档各一套。
   *
   * 为什么放在注册表里（而不是写死在 CSS 或 store）：
   *   这两个数决定「玻璃区域比周围亮/暗一档」的程度，而它们**依赖背景实际明度**，
   *   不是依赖 mode。材质不同，分级也不同 ——
   *   · 液态：浅底压一档（0.97）深底提一档（1.06），让板从平滞背景里浮出来；
   *   · 磨砂（移植自 rustyfiles 的 rf-glass）：暗玻璃把背后压到 80%、对比保持 1.0；
   *     亮玻璃保持亮度、对比降到 0.9（rf 的 AcrylicGradeParams / Look::regular）。
   *
   * 缺省 = 不做明度位移（1 / 1），实心卡片用它。
   */
  grade?: {
    /** 浅底（按页面背景实际明度判定，不按 mode） */
    light: readonly [number, number];
    /** 深底 */
    dark: readonly [number, number];
  };
  /**
   * 棱色（上缘镜面 / 下缘暗壁）：深浅底各一套，按背景实际明度下发。
   * 缺省 = 用 CSS 里的兜底值。
   */
  rim?: {
    light: { specular: string; depth: string };
    dark: { specular: string; depth: string };
  };
}

export const MATERIALS: readonly MaterialDef[] = [
  {
    id: "plain",
    label: "普通卡片",
    hint: "无模糊、无纹理的实心卡片，只保留 1px 描边与轻投影",
    bodyClass: "mat-plain",
    optics: "none",
    backdrop: false,
    widget: "plain",
    tokenNames: ["--glass-blur", "--glass-saturate", "--shadow-1", "--shadow-2"],
    budgetMaxSurfaces: 0,
    /* 实心卡片不做明度位移（压暗/提亮只会让它脏） */
    grade: { light: [1, 1], dark: [1, 1] },
  },
  {
    id: "liquid",
    label: "液态玻璃",
    hint: "背景压暗/提亮 + 上缘镜面 + 下缘壁厚 + 内部光池 + 1.5px 棱环",
    bodyClass: "mat-liquid",
    optics: "static",
    backdrop: true,
    widget: "glass",
    tokenNames: [
      "--glass-blur",
      "--glass-saturate",
      "--glass-brightness",
      "--glass-contrast",
      "--shadow-1",
      "--liquid-specular",
      "--liquid-depth",
      "--liquid-highlight",
      "--liquid-shadow-out",
    ],
    budgetMaxSurfaces: 12,
    /* FEAT-121 的既有取值：浅底压一档、深底提一档（背景平滞时靠它把玻璃「立起来」） */
    grade: { light: [0.97, 1.04], dark: [1.06, 1.02] },
    /* 棱色：浅底上白镜面要亮（0.9）、暗壁要淡（0.16）；深底反过来 */
    rim: {
      light: { specular: "rgba(255,255,255,0.9)", depth: "rgba(18,28,24,0.16)" },
      dark: { specular: "rgba(255,255,255,0.46)", depth: "rgba(0,0,0,0.34)" },
    },
  },
  {
    id: "frost",
    label: "磨砂玻璃",
    hint:
      "重模糊 + 高饱和 + 边缘折射环；大面板可额外开真折射（一屏最多 3 块，见 v-glass=\"large\"）",
    bodyClass: "mat-frost",
    optics: "refraction",
    backdrop: true,
    widget: "glass",
    tokenNames: [
      "--glass-blur",
      "--glass-saturate",
      "--glass-brightness",
      "--glass-contrast",
      "--shadow-1",
      "--liquid-specular",
      "--liquid-depth",
      "--liquid-highlight",
      "--frost-edge",
      "--frost-sheen",
      "--frost-grain",
    ],
    budgetMaxSurfaces: 3,
    /* FEAT-299：深底分级由 rf 的 0.80 改为 1.06（提亮）。
       rf 的 Look::regular 里 lum 0.80 是「暗玻璃」对亮壁纸的压暗；我们的默认壁纸是星空
       （中位亮度 0.017），再压到 0.8 只会把板面压成一块灰紫塑料——实测真实 /home 上
       玻璃带亮度 41.1（背景 20.5），去掉 0.8 换成 1.06 后 54.5，才从壁纸上「立起来」，
       与 FEAT-121 液态在深底提一档（1.06）同一条原理。亮底沿用 rf：lum 1 / contrast 0.9。 */
    grade: { light: [1, 0.9], dark: [1.06, 1] },
    /* rf 的 rim gain 0.25 / shade 0.03：比液态更淡（磨砂厚，光本来就柔） */
    rim: {
      light: { specular: "rgba(255,255,255,0.62)", depth: "rgba(18,28,24,0.12)" },
      dark: { specular: "rgba(255,255,255,0.34)", depth: "rgba(0,0,0,0.26)" },
    },
  },
];

export const MATERIAL_IDS: readonly MaterialId[] = MATERIALS.map((m) => m.id);

/** 所有材质的 body 类名（应用引擎按此清理旧类，不硬编码任何一个） */
export const MATERIAL_BODY_CLASSES: readonly string[] = MATERIALS.map((m) => m.bodyClass);

/** 默认材质：与 prefs.DEFAULTS.material 同一来源，避免两处漂移 */
export const DEFAULT_MATERIAL_ID: MaterialId = "plain";

const BY_ID = new Map<string, MaterialDef>(MATERIALS.map((m) => [m.id, m]));

export function isMaterialId(v: unknown): v is MaterialId {
  return typeof v === "string" && BY_ID.has(v);
}

const warnedUnknown = new Set<string>();

/**
 * 按 id 取材质定义；未知 id 回落到默认档并只警告一次（绝不抛错 —— 旧 localStorage
 * 里可能残留已下线的材质名，主题启动不能因此崩掉）。
 */
export function getMaterial(id: string | null | undefined): MaterialDef {
  const hit = id ? BY_ID.get(id) : undefined;
  if (hit) return hit;
  if (id && !warnedUnknown.has(id)) {
    warnedUnknown.add(id);
    console.warn(`[材质] 未注册的材质 "${id}"，已回落到 ${DEFAULT_MATERIAL_ID}`);
  }
  return BY_ID.get(DEFAULT_MATERIAL_ID)!;
}
