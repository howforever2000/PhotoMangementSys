<script setup lang="ts">
/**
 * ScanTabIcon —— 扫描面板内子功能 tab 的小图标
 *
 * 为什么单独一层：
 *   图标是**呈现**，分区表（utils/scanModuleTabs.ts）是**真值**。
 *   把 SVG 路径塞进分区表会让「有哪些分区」和「图标长什么样」绑死，
 *   将来改图标要动数据层。这里按 key 查表，未命中就什么都不画。
 *
 * 统一规格：24 视框、线性、stroke 1.7、圆头圆角 —— 与 AppHeader / 全站图标同语言。
 */
const props = defineProps<{ name: string }>();

/** 每个图标是一组 path 的 `d`，由模板循环渲染（不在模板里堆 v-if 分支） */
const PATHS: Record<string, string[]> = {
  /* 扫描：四角取景框 + 中间一条扫描线 */
  global: [
    "M3 8.4V6a3 3 0 0 1 3-3h2.4",
    "M15.6 3H18a3 3 0 0 1 3 3v2.4",
    "M21 15.6V18a3 3 0 0 1-3 3h-2.4",
    "M8.4 21H6a3 3 0 0 1-3-3v-2.4",
    "M3.6 12h16.8",
  ],
  /* 重复清理：两张叠在一起的画片 */
  dedupe: [
    "M8.5 3.5h8A2.5 2.5 0 0 1 19 6v11",
    "M5.5 7.5h9A2.5 2.5 0 0 1 17 10v9.5H8a2.5 2.5 0 0 1-2.5-2.5z",
  ],
  /* 废片清理：胶片帧 + 斜杠（作废语义） */
  junk: [
    "M3.5 5.5h17v13h-17z",
    "M7 5.5v13",
    "M11 5.5v13",
    "M15 5.5v13",
    "M19 5.5v13",
    "M4.5 16.5 18.5 7.5",
  ],
  /* 入库体检：盾牌 + 勾 */
  health: [
    "M12 3.2 19 6v5.6c0 4.4-2.9 7.6-7 9.2-4.1-1.6-7-4.8-7-9.2V6z",
    "M8.9 12.1 11.2 14.4 15.4 10",
  ],
  /* 扫描分组工具：三条滑块 */
  tool: [
    "M4 7h9",
    "M17 7h3",
    "M4 12h3",
    "M11 12h9",
    "M4 17h9",
    "M17 17h3",
    "M15 5v4",
    "M7 10v4",
    "M15 15v4",
  ],
};

const paths = PATHS[props.name] ?? [];
</script>

<template>
  <svg class="stab-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor"
       stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path v-for="(d, i) in paths" :key="i" :d="d" />
  </svg>
</template>

<style scoped>
.stab-ico {
  width: 15px;
  height: 15px;
  flex: none;
}
</style>
