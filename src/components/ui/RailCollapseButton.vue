<script setup lang="ts">
/**
 * 侧栏收起按钮（工作台两栏 / 创意工坊左导航共用）
 * ===================================================================
 * 收起动作的落点必须**同形同尺寸**：同一屏里出现两种收起按钮，读者会以为
 * 一个是「关掉」、一个是「换个位置」。所以这里只管「外观 + 朝哪个方向」，
 * 展开态由 `RailStub` 承担，两者共用 `RailChevron` 的符号。
 */
import RailChevron from "./RailChevron.vue";

withDefaults(
  defineProps<{
    /** 在哪一侧：决定箭头朝向（左栏收起 = 往左收） */
    side: "left" | "right";
    /** 悬停/读屏用的说明；缺省按 side 生成 */
    label?: string;
  }>(),
  { label: "" },
);
</script>

<template>
  <button
    class="rail-collapse"
    type="button"
    :title="label || (side === 'left' ? '收起左栏' : '收起右栏')"
    :aria-label="label || (side === 'left' ? '收起左栏' : '收起右栏')"
    aria-expanded="true"
    @click="$emit('collapse')"
  >
    <RailChevron :dir="side === 'left' ? 'left' : 'right'" />
  </button>
</template>

<style scoped>
.rail-collapse {
  flex: none;
  display: grid;
  place-items: center;
  width: 22px;
  height: 22px;
  padding: 0;
  border: 1px solid var(--c-rule);
  border-radius: 5px;
  background: none;
  color: var(--fg-2);
  cursor: pointer;
  transition:
    color var(--dur-2) var(--ease-out),
    border-color var(--dur-2) var(--ease-out);
}

.rail-collapse:hover {
  color: var(--c-accent);
  border-color: color-mix(in srgb, var(--c-accent) 45%, transparent);
}

.rail-collapse:focus-visible {
  outline: none;
  border-color: color-mix(in srgb, var(--c-accent) 60%, transparent);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--c-accent) 28%, transparent);
}
</style>
