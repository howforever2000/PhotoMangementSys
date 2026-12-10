<script setup lang="ts">
/**
 * 收起后的侧栏窄轨（工作台左栏 / 右栏共用）
 * ===================================================================
 * 为什么单独一个组件：左右两栏收起后**长得必须一样**（读者看到的是同一种
 * 「收起来的一栏」，不是两个不同的东西）。各写一份 CSS 迟早会在按钮尺寸、
 * 竖排字距、读数位置这些细节上漂移。
 *
 * ## 为什么整条是一个按钮，不是「小按钮 + 一句话」
 *
 * 原来收起态只在顶部留一个 22px 的 `«`：整条 40px 的空槽看起来像没画完的留白，
 * 而且那 22px 是唯一可点的地方 —— 用户得先瞄一眼才知道能点哪。
 * 现在整条窄轨都是展开的落点（宽目标，随手点），竖排标签说明「这一栏是什么」，
 * 读数说明「收起了多少东西」。
 *
 * 竖排字用 `writing-mode` 而不是逐字换行：后者在字距上会散架，
 * 且与既有 `.rail-mini-label` 的做法保持一致。
 */
import RailChevron from "./RailChevron.vue";

withDefaults(
  defineProps<{
    /** 在哪一侧：决定箭头朝向（左栏展开 = 内容往右出来 → ››） */
    side: "left" | "right";
    /** 竖排显示的一栏名（如「出片方案」） */
    label: string;
    /** 关键读数：收起后仍要能看见的那个数（如「5」/「2」）；空则不占位 */
    count?: string | number;
    /** 读数的单位 / 后缀说明（如「张」「处改动」） */
    unit?: string;
    /** 悬停说明；缺省按「展开 <label>」生成 */
    title?: string;
  }>(),
  { count: "", unit: "", title: "" },
);

const emit = defineEmits<{ expand: [] }>();

/** 有内容才显示读数区：空读数是「0 张」与「还没载入」分不清，宁可不写 */
function hasCount(v: string | number | undefined): boolean {
  return v !== "" && v !== undefined && v !== null && v !== 0;
}
</script>

<template>
  <button
    class="rail-stub"
    type="button"
    :title="title || `展开${label}`"
    :aria-label="title || `展开${label}`"
    aria-expanded="false"
    @click="emit('expand')"
  >
    <span class="stub-chev">
      <RailChevron :dir="side === 'left' ? 'right' : 'left'" />
    </span>
    <template v-if="hasCount(count)">
      <span class="stub-n">{{ count }}</span>
      <span v-if="unit" class="stub-unit">{{ unit }}</span>
    </template>
    <span class="stub-label">{{ label }}</span>
  </button>
</template>

<style scoped>
/* 贴顶的竖向标签，**不撑满整列高度**。
   撑满会得到一条 34px 宽、几百像素高的空框 —— 那不是「收起来的一栏」，
   是「没画完的留白」，正是这轮要修掉的东西本身的另一种写法。
   高度交给内容，列宽由栅格给到 34px 但视觉上只有这一小块，其余就是留白。 */
.rail-stub {
  flex: none;
  align-self: flex-start;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 9px;
  width: 100%;
  padding: 7px 0 10px;
  /* 高度随内容，但给一个下限：空栏（0 张）时它也必须有 44px 以上可点 */
  min-height: 44px;
  border: 1px solid var(--c-rule);
  border-radius: var(--r-ui);
  background: none;
  color: var(--fg-2);
  cursor: pointer;
  transition:
    color var(--dur-2) var(--ease-out),
    border-color var(--dur-2) var(--ease-out),
    background var(--dur-2) var(--ease-out);
}

.rail-stub:hover {
  color: var(--fg);
  border-color: color-mix(in srgb, var(--c-accent) 40%, var(--c-rule));
  background: var(--hover);
}

.rail-stub:focus-visible {
  outline: none;
  border-color: color-mix(in srgb, var(--c-accent) 60%, transparent);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--c-accent) 28%, transparent);
}

.stub-chev {
  flex: none;
  display: grid;
  place-items: center;
  color: var(--fg-3, var(--fg-2));
  transition: color var(--dur-2) var(--ease-out);
}
.rail-stub:hover .stub-chev {
  color: var(--c-accent);
}

/* 读数：收起来之后仍然要能回答「这里面有多少东西」 */
.stub-n {
  flex: none;
  font-size: var(--fs-body);
  font-weight: 650;
  line-height: 1;
  color: var(--fg);
  font-variant-numeric: tabular-nums;
}
.stub-unit {
  flex: none;
  margin-top: -5px;
  font-size: 9.5px;
  letter-spacing: 0.06em;
  color: var(--fg-3, var(--fg-2));
  white-space: nowrap;
}

/* 竖排标签：字距放宽一档（竖排字距在视觉上比横排更紧） */
.stub-label {
  writing-mode: vertical-rl;
  font-size: 10.5px;
  letter-spacing: 0.2em;
  white-space: nowrap;
  color: var(--fg-2);
}
</style>
