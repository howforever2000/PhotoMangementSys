<script setup lang="ts">
/**
 * 侧栏双箭头（收起 / 展开共用）
 * ===================================================================
 * 为什么单独抽一个：`.rail-collapse`（标题行里的小按钮）与 `.rail-stub`
 * （收起后的整条窄轨）画的是**同一个符号**，两处各写一遍 SVG 迟早会在
 * 描边宽度、开口位置这些像素上漂开 —— 而它们在同一屏相邻出现，漂 0.3px 都看得出来。
 *
 * 不用 `«` 这类字形：字形粗细与基线由字体决定，深浅两套主题、两个字号下宽度会变
 * （本项目 `.side-chevron` 曾为此专门量过旋转溢出）。SVG 用 currentColor 取色。
 */
withDefaults(
  defineProps<{
    /** 箭头朝左 / 朝右 */
    dir: "left" | "right";
    /** 尺寸（px）；默认按图标按钮的 12px */
    size?: number;
  }>(),
  { size: 12 },
);
</script>

<template>
  <svg
    :width="size"
    :height="size"
    viewBox="0 0 16 16"
    fill="none"
    stroke="currentColor"
    stroke-width="1.6"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
  >
    <template v-if="dir === 'left'">
      <path d="M9.6 4.2 5.8 8l3.8 3.8" />
      <path d="M6.2 4.2 2.4 8l3.8 3.8" opacity=".55" />
    </template>
    <template v-else>
      <path d="M6.4 4.2 10.2 8l-3.8 3.8" />
      <path d="M9.8 4.2 13.6 8l-3.8 3.8" opacity=".55" />
    </template>
  </svg>
</template>
