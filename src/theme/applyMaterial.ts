/**
 * 材质应用引擎（FEAT-252）
 * ---------------------------------------------------------------------------
 * 只做三件事，全部由注册表驱动，**不含任何材质名字面量**：
 *   1) 清掉注册表里所有其它材质的 body 类，只留当前这一档；
 *   2) 把材质 id 写到 `body[data-material]`（新 CSS / 调试 / 自动化探针可用）；
 *   3) DEV 下校验「注册表登记了但 CSS 没定义」的令牌漏配。
 *
 * 为什么不在 JS 里写令牌值（Q2-C）：值留在 CSS 的 `body.mat-xxx { … }` 块里，
 * `prefers-reduced-transparency` / 媒体查询 / 首帧无闪都照旧生效；注册表只登记
 * 变量清单，用来做漏配校验。代价是「加材质」= 一条注册 + 一段令牌块，组件零改动。
 *
 * 内联路径（cardStyle / dialogVarStyle）共用 materialBackdropCss()，
 * 材质是否开 backdrop-filter 只有一个判断点（MaterialDef.backdrop）。
 */
import { trace } from "../utils/trace.ts";
import { MATERIALS, getMaterial, type MaterialDef, type MaterialId } from "./materials.ts";

/** body 上的材质属性名（与 body.mat-* 类并存，属性是给新 CSS/探针的稳定契约） */
export const MATERIAL_ATTR = "data-material";

/**
 * 材质对应的 backdrop-filter 值。
 * plain → "none"（必须显式下发：内联样式会盖掉类规则里的 none）。
 * 其余 → 引用令牌的滤镜串，令牌由 CSS 的 body.mat-* 块按档位给值。
 */
export function materialBackdropCss(id: MaterialId): string {
  if (!getMaterial(id).backdrop) return "none";
  return (
    "blur(var(--glass-blur)) saturate(var(--glass-saturate)) " +
    "brightness(var(--glass-brightness, 1)) contrast(var(--glass-contrast, 1))"
  );
}

const warnedTokens = new Set<string>();

/* 是否开发构建：Vite 下读 import.meta.env.DEV；在 node（单测 / 探针）里这个属性
   不存在，用可选链兑底，不让模块加载因它崩掉。 */
const IS_DEV = (() => {
  try {
    return !!import.meta.env?.DEV;
  } catch {
    return false;
  }
})();

/** DEV 校验：注册表登记的 tokenNames 必须真的被 CSS 定义（取值非空） */
function checkTokens(def: MaterialDef, body: HTMLElement): void {
  if (!IS_DEV) return;
  if (typeof getComputedStyle !== "function") return;
  const cs = getComputedStyle(body);
  for (const name of def.tokenNames) {
    const key = `${def.id}:${name}`;
    if (warnedTokens.has(key)) continue;
    if (cs.getPropertyValue(name).trim() !== "") continue;
    warnedTokens.add(key);
    console.warn(
      `[材质] ${def.id} 登记了 ${name}，但 CSS 里没有给 ${def.bodyClass} 定义它（漏配令牌？）`,
    );
  }
}

/** 应用材质：清旧类 → 挂新类 → 写属性 → DEV 校验。返回生效的材质定义。 */
export const applyMaterialTo = trace(
  "applyMaterialTo",
  (body: HTMLElement, id: MaterialId): MaterialDef => {
    const def = getMaterial(id);
    for (const m of MATERIALS) body.classList.toggle(m.bodyClass, m.id === def.id);
    body.setAttribute(MATERIAL_ATTR, def.id);
    checkTokens(def, body);
    return def;
  },
  "材质注册表驱动 · theme/materials.ts",
);
