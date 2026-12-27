import type { InjectionKey } from "vue";

/**
 * 扫描模块已在外层渲染左侧分区导航时，ScanShell 不再重复绘制横排 tab。
 * 面板自身的页头、状态、读数与内容仍照常渲染。
 */
export const SCAN_EXTERNAL_SIDEBAR: InjectionKey<boolean> = Symbol(
  "scan-external-sidebar",
);
