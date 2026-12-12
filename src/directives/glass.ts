/**
 * v-glass 指令（FEAT-252）—— 材质的「零 CSS」接入点
 * ---------------------------------------------------------------------------
 * 用法：组件根元素写 `v-glass`，就自动挂上统一钩子类 `.m-glass`；
 * 当前材质（普通 / 液态 / 以后新增的任何档）的全部光学（模糊 / 壁厚 / 棱环 / 光池）
 * 都由 main.css 里针对 `.m-glass` 的规则下发 —— **组件侧不写一行 CSS**。
 *
 * 为什么需要指令而不是只写 class：
 *   「新面板要记得手写 class="m-glass"」是一个必须靠记忆的隐式契约，漏写不报错、
 *   只是静默没有材质。指令把它变成一步显式动作，且可以做兼容处理（见下）。
 *
 * 兼容：`.glass-surface` / `.glass-card` 等旧类照旧有效 —— main.css 的
 * 材质消费方清单把它们与 `.m-glass` 并排列了一次，所以 69 处既有写法不用改。
 * 新组件只用 `v-glass`，那份清单以后不需要再扩。
 *
 * 注意：Vue 3 指令落在组件根元素上，组件必须是**单根**（多根时 Vue 会告警且不生效）。
 */
import type { App, Directive, DirectiveBinding } from "vue";

/** 统一材质钩子类（与 main.css 的「材质消费方清单」一一对应） */
export const GLASS_CLASS = "m-glass";

function applyHook(el: HTMLElement, binding: DirectiveBinding<string | undefined>): void {
  el.classList.add(GLASS_CLASS);
  const variant = binding.value;
  if (typeof variant === "string" && variant) el.dataset.glassVariant = variant;
  else delete el.dataset.glassVariant;
}

export const vGlass: Directive<HTMLElement, string | undefined> = {
  mounted(el, binding) {
    applyHook(el, binding);
  },
  updated(el, binding) {
    applyHook(el, binding);
  },
  beforeUnmount(el) {
    el.classList.remove(GLASS_CLASS);
    delete el.dataset.glassVariant;
  },
};

/**
 * 注册 v-glass。main.ts 里每个 createApp 分支都要调一次
 * （多窗口入口：主窗口 / 三个开发者窗口 / 原图小窗各自独立建 app）。
 */
export function installGlassDirective(app: App): void {
  app.directive("glass", vGlass);
  if (import.meta.env.DEV) console.log(`[材质] v-glass 已注册 → .${GLASS_CLASS}`);
}
