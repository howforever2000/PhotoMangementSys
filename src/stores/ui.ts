/**
 * 全局界面开关（2026-12 界面精修）
 * ────────────────────────────────────────────────────────────────────────────
 * 主题弹窗以前只由 Home.vue 渲染 —— 在相册库 / 智慧相册 / 扫描页想换材质，
 * 得先回主页。命令面板（⌘K）也一样需要一个与页面无关的挂载点。
 *
 * 这里只放两个「全局唯一、跨页面」的开关，不放任何业务状态：
 *   - themeDialogOpen：主题 / 皮肤设置（App.vue 渲染）
 *   - paletteOpen：命令面板（App.vue 渲染）
 *
 * 弹窗本身仍然是「按需渲染」（v-if），关掉即销毁，不常驻内存。
 */
import { defineStore } from "pinia";
import { ref } from "vue";

export const useUiStore = defineStore("ui", () => {
  const themeDialogOpen = ref(false);
  const paletteOpen = ref(false);

  function openTheme() {
    themeDialogOpen.value = true;
  }
  function closeTheme() {
    themeDialogOpen.value = false;
  }
  function openPalette() {
    paletteOpen.value = true;
  }
  function closePalette() {
    paletteOpen.value = false;
  }

  return { themeDialogOpen, paletteOpen, openTheme, closeTheme, openPalette, closePalette };
});
