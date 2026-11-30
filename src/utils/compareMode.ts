/**
 * 工作台前后对比框的「显示模式」（纯计算 · 唯一真相源）
 * ===================================================================
 * 三种模式：
 *   - `split`  ：拖动竖线分割看（改动前的既有行为，也是默认档）；
 *   - `origin` ：整幅只看原图；
 *   - `effect` ：整幅只看效果图。
 *
 * 为什么把「有哪些模式 / 当前该是哪个模式 / 左上角标文案」全抽到这里：
 *   模式状态在页面（`AiWorkbench.vue`）里，展示判定在组件（`WorkbenchCompare.vue`）里，
 *   底部提示文案又在页面里 —— 三处都要判断「有没有效果图」。如果各自 `if`
 *   一遍，迟早出现「控件说在效果模式、画面却还盖着原图」这种自相矛盾。
 *   统一走 `clampMode`，页面和组件拿到的永远是同一个合法值。
 *
 * 分辨率与模式无关：预览长边仍是 1280px（`preview.py` 的既有限制），
 * 切模式只换「显示哪一层」，不再重算、不再请求。
 *
 * `hasAfter === false`（还没出片 / 即时预览还没回来）时只有 `origin` 合法：
 * 否则用户停在 `effect` 上切到一张没有效果图的照片，画面会整块空白。
 */

export type CompareMode = "split" | "origin" | "effect";

export interface CompareModeOption {
  value: CompareMode;
  label: string;
  /** 按钮上的 `title`：一句话说清这颗按钮切成什么样 */
  hint: string;
}

/**
 * 分段控件的按钮顺序（界面顺序即真相源）。
 * 按「先看原图 → 再逐点对比 → 最后看效果」的认知顺序排，而不是按默认值排 ——
 * 默认档 `split` 落在中间，左右各是两种「整图」。
 */
export const COMPARE_MODES: readonly CompareModeOption[] = [
  { value: "origin", label: "原图", hint: "整幅只看原图（隐藏修改效果）" },
  { value: "split", label: "对比", hint: "拖动竖线分割对比原图与效果" },
  { value: "effect", label: "效果", hint: "整幅只看修改后的效果图" },
];

/** 当前这张照片可选的模式：没有效果图时，只有「原图」不是空画面 */
export function availableModes(hasAfter: boolean): CompareMode[] {
  return hasAfter ? ["origin", "split", "effect"] : ["origin"];
}

/**
 * 把任意来源的模式值收敛成合法值。
 *   - 没有效果图 → 一律 `origin`（残留的 "effect"/"split" 会让画面空白或半空白）；
 *   - 有效果图但值非法（未初始化 / 旧缓存 / 手写的字符串）→ 回落默认档 `split`。
 */
export function clampMode(mode: string | undefined | null, hasAfter: boolean): CompareMode {
  if (!hasAfter) return "origin";
  if (mode === "origin" || mode === "split" || mode === "effect") return mode;
  return "split";
}

/**
 * 左上角角标文案。
 * `split` 返回「原图」而不是「原图 · 整图」：分割线左侧本来就是原图，
 * 右侧另有「效果」角标，沿用改动前的既有文案不制造措辞漂移。
 */
export function modeTag(mode: CompareMode, hasAfter: boolean): string {
  if (!hasAfter) return "原图";
  if (mode === "origin") return "原图 · 整图";
  if (mode === "effect") return "效果 · 整图";
  return "原图";
}
