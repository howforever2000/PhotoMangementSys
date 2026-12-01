<script setup lang="ts">
/**
 * 参数面板由 schema 渲染（FEAT-168）
 *
 * 取代每个工具面板手写 slider / segment：字段、范围、枚举、默认值全部来自
 * `op_catalog.json` 的 `params`，不再出现「控件绑了值、提交时没进 options」这类
 * 死控件（原 AiWorkbench 的 wb.strength 就是这么坏的）。
 *
 * 只做渲染与取值，不做提交、不碰作业状态（编排在 useToolJob / 视图入口层）。
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 为什么「参数记忆」放在这个组件里，而不是让每个使用它的面板各写一遍
 * ──────────────────────────────────────────────────────────────────────────
 * 面板长什么样、有哪些字段、范围多少，全由 `params` 决定 —— 面板本身对这些
 * 字段一无所知。恢复记忆同样只能由 schema 派生：数值要用 range 的 `[min,max]`
 * 夹取（否则上一版滑条范围留下的值会直接灌进界面）、枚举要用 `values` 过滤
 * （否则改过名的旧档位会变成一个不存在的选项）。这套派生逻辑必须和渲染逻辑
 * 待在一起，否则每个面板都要抄一份范围表：schema 一改范围就出现「记忆按旧
 * 范围夹取、界面按新范围显示」的两套口径。所以记忆做成一个可选项
 * （`memoryKey`）：传了就启用，不传就是纯渲染，行为与加这个能力之前一致。
 *
 * 为什么必须靠 REMEMBERED_FIELDS 白名单把关
 * ──────────────────────────────────────────────────────────────────────────
 * 组件只看得见 schema，本来就不该知道「哪个字段值得记」（prompt / 输出目录 /
 * 中性风格档都不该记）。这份判断是 `utils/toolParamsMemory.ts` 的唯一真相点：
 * `memoryKey` 不在白名单里时，`loadToolParams` 只会返回默认值、`saveToolParams`
 * 直接返回、`differsFromDefaults` 也恒为 false —— 该 key 自动退化成「无记忆」，
 * 组件不需要任何特例分支。反过来说，若在这里再放一份「哪些字段要记」的判断，
 * 就会出现两个真相点，改一处漏一处。
 */
import { onBeforeUnmount, watch } from "vue";
import type { ParamSpec } from "../../../utils/toolCatalog";
import { defaultParams } from "../../../utils/toolCatalog";
import {
  clearToolParams,
  differsFromDefaults,
  loadToolParams,
  saveToolParams,
  type RememberOptions,
} from "../../../utils/toolParamsMemory";

const props = defineProps<{
  params?: Record<string, ParamSpec>;
  disabled?: boolean;
  /** 参数记忆桶（通常是工具 id）。留空 = 不记忆，不做任何 localStorage 读写 */
  memoryKey?: string;
}>();
const model = defineModel<Record<string, unknown>>({ default: () => ({}) });

/** 停手多久后写盘：拖一次滑条会连续触发几十次 input，逐次同步写 localStorage 会卡 UI */
const SAVE_DEBOUNCE_MS = 300;

/**
 * 恢复记忆时的校验约束，全部从 schema 派生（不写第二份范围表）
 *
 * 范围缺失时的 `[0, 100]` 只是兜底口径，与 range 控件不给 min/max 时的默认表现一致；
 * 枚举只认 schema 当前声明的 values，旧档位自然被 coerceScalar 丢掉。
 */
function rememberOptions(spec?: Record<string, ParamSpec>): RememberOptions {
  const clamp: Record<string, readonly [number, number]> = {};
  const allowed: Record<string, readonly unknown[]> = {};
  for (const [key, p] of Object.entries(spec ?? {})) {
    if (p.type === "range") clamp[key] = [p.min ?? 0, p.max ?? 100];
    else if (p.type === "enum" && p.values) allowed[key] = p.values;
  }
  return { clamp, allowed };
}

/** 当前生效的记忆桶；空串 = 不记忆（所有读写路径都靠它短路） */
let activeKey = "";
let timer: ReturnType<typeof setTimeout> | null = null;
/** 上一轮 seed 用的默认值：换桶时要拿**上一桶的**默认值判断「是否仍是默认」，
 *  此时的 props.params 已经是新工具的了 */
let seededDefaults: Record<string, unknown> = {};
/** seed 写入后的 model 快照：用来识别「这是自己刚灌进去的值」而不是用户调参 */
let seededSnapshot = "";

function cancelTimer(): void {
  if (timer !== null) {
    clearTimeout(timer);
    timer = null;
  }
}

/** 立刻把某个桶的当前值落盘（只存白名单字段，由持久层过滤） */
function persist(key: string, defaults: Record<string, unknown>): void {
  cancelTimer();
  // 全是默认值 = 用户没调过：不留记录（否则「恢复默认」看起来像没生效）
  if (differsFromDefaults(key, model.value, defaults)) saveToolParams(key, model.value);
  else clearToolParams(key);
}

function seed() {
  const key = props.memoryKey ?? "";
  if (key !== activeKey) {
    // 换桶（同一实例被复用来渲染另一个工具）：先把上一桶待写的改动补落，
    // 否则那个防抖计时器会把旧工具的值写进新工具的桶里
    if (activeKey && timer !== null) persist(activeKey, seededDefaults);
    cancelTimer();
    activeKey = key;
  }

  const d = defaultParams({ params: props.params });
  // 优先级：schema 默认值 ← 记忆值 ← 父组件显式传入的值
  // （父组件的值最高：它是调用方明确要求这次用的值，不能被上次调好的档位覆盖）
  const remembered = key ? loadToolParams(key, d, rememberOptions(props.params)) : {};
  model.value = { ...d, ...remembered, ...model.value };
  // 丢掉 schema 里已删除的字段，避免旧值被提交给后端
  const keys = new Set(Object.keys(d));
  for (const k of Object.keys(model.value)) if (!keys.has(k)) delete model.value[k];

  seededDefaults = d;
  // 上面这次 assignment 会让下面的 watch 收到一次通知，它不是用户调参
  seededSnapshot = key ? JSON.stringify(model.value) : "";
}
watch(() => props.params, seed, { immediate: true, deep: true });

watch(
  // 不记忆时返回 null：Vue 不会去深度遍历 model，回调也就永不触发
  () => (activeKey ? model.value : null),
  () => {
    // seed 自己灌进去的值不该触发写盘（否则「只是打开面板」也会留下记录）
    if (!activeKey || JSON.stringify(model.value) === seededSnapshot) return;
    cancelTimer();
    timer = setTimeout(() => {
      timer = null;
      if (activeKey) persist(activeKey, seededDefaults);
    }, SAVE_DEBOUNCE_MS);
  },
  { deep: true },
);

// 卸载时把还在防抖窗口里的改动补落一次：用户可能「拖完立刻切走工具」，
// 此时计时器会随组件一起被丢掉，最后一次改动永远写不进去。
// 只在确实有待写改动时才落盘：否则「只打开过面板」也会把从记忆里读回来的值重写一遍。
onBeforeUnmount(() => {
  if (activeKey && timer !== null) persist(activeKey, seededDefaults);
});
</script>

<template>
  <div v-if="params && Object.keys(params).length" class="schema-form">
    <div v-for="(p, key) in params" :key="key" class="ai-field">
      <label class="ai-label" :for="`sf-${key}`">{{ p.label }}</label>

      <!-- 枚举：沿用既有 .ai-seg 分段控件，不发明新控件 -->
      <div v-if="p.type === 'enum'" class="ai-seg" role="group" :aria-label="p.label">
        <button
          v-for="v in p.values ?? []"
          :key="String(v)"
          type="button"
          class="ai-seg-btn"
          :class="{ on: String(model[key]) === String(v) }"
          :disabled="disabled"
          @click="model[key] = v"
        >
          {{ v }}
        </button>
      </div>

      <!-- 数值：原生 range + 读数，最小值/步长由 schema 给 -->
      <div v-else-if="p.type === 'range'" class="sf-range">
        <input
          :id="`sf-${key}`"
          v-model.number="model[key]"
          type="range"
          :min="p.min"
          :max="p.max"
          :step="p.step ?? 0.05"
          :disabled="disabled"
        />
        <span class="sf-val">{{ model[key] }}</span>
      </div>

      <input
        v-else-if="p.type === 'string'"
        :id="`sf-${key}`"
        v-model="model[key]"
        class="ai-inp ai-inp-full"
        type="text"
        :disabled="disabled"
      />
      <label v-else class="sf-check">
        <input v-model="model[key]" type="checkbox" :disabled="disabled" />
        启用
      </label>
    </div>
  </div>
</template>

<style scoped>
.schema-form {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 12px 18px;
}
@media (max-width: 1080px) {
  .schema-form {
    grid-template-columns: minmax(0, 1fr);
  }
}
.sf-range {
  display: flex;
  align-items: center;
  gap: 10px;
}
.sf-range input[type="range"] {
  flex: 1;
  min-width: 0;
  accent-color: var(--c-accent);
}
.sf-val {
  min-width: 40px;
  text-align: right;
  font-size: var(--fs-meta);
  color: var(--fg);
  font-variant-numeric: tabular-nums;
}
.sf-check {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--fs-body);
  color: var(--fg-2);
}
</style>
