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
export type MaterialId = "plain" | "liquid" | "pearl";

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
  },
  {
    id: "pearl",
    label: "珍珠玻璃",
    hint:
      "低模糊 + 高饱和 + 边缘透镜环；大面板可额外开真折射（一屏最多 3 块，见 v-glass=\"large\"）",
    bodyClass: "mat-pearl",
    optics: "refraction",
    backdrop: true,
    widget: "glass",
    tokenNames: [
      "--glass-blur",
      "--glass-saturate",
      "--shadow-1",
      "--liquid-specular",
      "--liquid-depth",
      "--liquid-highlight",
      "--pearl-edge",
    ],
    budgetMaxSurfaces: 3,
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
