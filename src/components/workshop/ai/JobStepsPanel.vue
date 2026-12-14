<script setup lang="ts">
/**
 * 渲染总览卡（FEAT-274 · 只读）
 *
 * 口径改动：不再把后端 steps[] 逐条铺开（多张并行时步骤行交错、200 张时是一堵墙），
 * 只给「总览」——总进度条、总耗时、整体速度、当前链上每一步的平均耗时、
 * 计划摘要与复核汇总。每一步的速度来自最近一次快照里该步的 ms（并行批处理下
 * 快照始终跟着「最近开动的那张」走，语义是「这一步单张大约多久」）。
 *
 * 只做展示，不持有任何作业状态、不发起操作。
 */
import { computed } from "vue";
import type { AiJobStatus, RunStep } from "../../../types/ai";
import { opById } from "../../../utils/toolCatalog";

const props = defineProps<{ job: AiJobStatus | null }>();

const steps = computed<RunStep[]>(() => props.job?.steps ?? props.job?.meta?.steps ?? []);
const plans = computed(() => props.job?.meta?.plans ?? []);
const verifications = computed(() => props.job?.meta?.verifications ?? []);

/** 总耗时：后端 elapsedMs（运行中随 progress 刷新，终态定格）；旧后端没有 → 回落 startedAt 推算 */
const elapsedMs = computed<number>(() => {
  const j = props.job;
  if (!j) return 0;
  if (typeof j.elapsedMs === "number") return j.elapsedMs;
  if (j.status === "running" && typeof j.startedAt === "number" && j.startedAt > 0) {
    return Math.max(0, Date.now() - j.startedAt);
  }
  return 0;
});

/** 每步速度：按 label 聚合（同一步多次出现取平均），只统计已产出耗时的步 */
const stepRows = computed(() => {
  const acc = new Map<string, { label: string; count: number; ms: number; status: string }>();
  for (const s of steps.value) {
    if (!s.ms) continue;
    const label = s.label || opLabel(s.op);
    const row = acc.get(label) ?? { label, count: 0, ms: 0, status: s.status };
    row.count += 1;
    row.ms += s.ms;
    if (s.status === "running") row.status = "running";
    acc.set(label, row);
  }
  return [...acc.values()].map((r) => ({
    label: r.label,
    count: r.count,
    avgText: fmtMs(r.ms / r.count),
    status: r.status,
  }));
});

/** 整体速度：message 是「N/M」（on_done 与逐张标签同口径）→ 每分钟张数 */
const speedText = computed(() => {
  const j = props.job;
  if (!j || j.status !== "running" || elapsedMs.value < 3000) return "";
  const m = /^(\d+)\/(\d+)$/.exec(String(j.message || ""));
  const done = m ? Number(m[1]) : 0;
  const total = m ? Number(m[2]) : 0;
  if (!total || done <= 0) return "";
  const perMin = (done / Math.max(1, elapsedMs.value)) * 60000;
  if (perMin < 0.1) return "";
  return `${perMin >= 10 ? Math.round(perMin) : perMin.toFixed(1)} 张/分钟`;
});

function fmtMs(ms: number): string {
  if (ms >= 60000) {
    const m = Math.floor(ms / 60000);
    const s = Math.round((ms % 60000) / 1000);
    return s ? `${m}分${s}秒` : `${m}分`;
  }
  if (ms >= 1000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.round(ms)}ms`;
}

const elapsedText = computed(() => (elapsedMs.value ? fmtMs(elapsedMs.value) : "…"));

/* 复核结论只做汇总计数：逐图 verdict 串在 200 张时会变成一堵墙，
   明细由工作台的「出片质检」面板（FEAT-173）承担。 */
const passCount = computed(() => verifications.value.filter((v) => v.verdict === "pass").length);
const failCount = computed(() => verifications.value.filter((v) => v.verdict === "fail").length);
const unknownCount = computed(
  () => verifications.value.length - passCount.value - failCount.value,
);
const firstIssue = computed(() => verifications.value.flatMap((v) => v.issues ?? [])[0] ?? "");

function opLabel(op: string): string {
  return opById(op)?.label ?? op;
}
</script>

<template>
  <section v-if="job && (steps.length > 0 || plans.length > 0 || verifications.length > 0 || elapsedMs > 0)" class="job-steps" aria-label="渲染总览">
    <div class="js-bar" aria-hidden="true">
      <i :style="{ width: `${Math.max(0, Math.min(100, job.progress))}%` }" />
    </div>
    <div class="js-overview">
      <span class="js-pct">总进度 {{ Math.max(0, Math.min(100, job.progress)) }}%</span>
      <span class="js-elapsed">总耗时 {{ elapsedText }}</span>
      <span v-if="speedText" class="js-speed">速度 {{ speedText }}</span>
      <span class="js-stage">{{ job.stage }}</span>
    </div>

    <div v-if="stepRows.length" class="js-list">
      <span v-for="r in stepRows" :key="r.label" class="js-item" :class="`is-${r.status}`">
        <span class="js-dot" aria-hidden="true" />
        <span class="js-label">{{ r.label }}</span>
        <span class="js-ms">×{{ r.count }} · {{ r.avgText }}/张</span>
      </span>
    </div>

    <div v-if="plans.length" class="js-plan">
      <span class="js-plan-label">本次计划</span>
      <span class="js-plan-steps">
        {{ plans[0].steps.map((s) => opLabel(s.op)).join(" › ") }}
      </span>
    </div>

    <!-- 复核结论只给汇总：逐图 verdict 串在 200 张时会变成一堵墙，
         明细交给工作台的「出片质检」面板（FEAT-173）。 -->
    <p v-if="verifications.length" class="js-verify">
      复核：
      <span :class="{ 'js-fail': failCount > 0 }">
        {{ verifications.length }} 张中 {{ passCount }} 通过<template v-if="failCount">、{{ failCount }} 异常</template>
        <template v-if="unknownCount">、{{ unknownCount }} 待核</template>
      </span>
      <span v-if="firstIssue" class="js-dim">（{{ firstIssue }}）</span>
    </p>
  </section>
</template>

<style scoped>
.job-steps {
  margin: 12px 0 0;
  padding: 12px 14px;
  border-radius: var(--r-ui);
  border: 1px solid var(--c-rule);
  background: var(--hover, rgba(120, 120, 130, 0.05));
}
.js-bar {
  height: 6px;
  border-radius: 3px;
  background: color-mix(in srgb, var(--fg-3, var(--fg-2)) 18%, transparent);
  overflow: hidden;
}
.js-bar i {
  display: block;
  height: 100%;
  border-radius: 3px;
  background: var(--c-accent);
  transition: width 0.25s ease;
}
.js-overview {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px 16px;
  margin-top: 8px;
  font-size: var(--fs-meta);
  color: var(--fg-2);
}
.js-pct,
.js-elapsed,
.js-speed {
  color: var(--fg);
  font-variant-numeric: tabular-nums;
}
.js-speed {
  color: var(--c-accent);
}
.js-stage {
  margin-left: auto;
  color: var(--fg-2);
}
.js-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
  margin: 10px 0 0;
  padding: 0;
  list-style: none;
}
.js-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--fs-meta);
  color: var(--fg-2);
}
.js-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--fg-3, var(--fg-2));
  flex-shrink: 0;
}
.is-running .js-dot {
  background: var(--c-accent);
}
.is-done .js-dot {
  background: color-mix(in srgb, var(--c-accent) 70%, transparent);
}
.is-failed .js-dot,
.js-fail {
  color: var(--c-danger);
}
.is-failed .js-dot {
  background: var(--c-danger);
}
.js-label {
  color: var(--fg);
}
.js-ms {
  color: var(--fg-2);
  font-variant-numeric: tabular-nums;
}
.js-plan {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--c-rule);
  font-size: var(--fs-meta);
}
.js-plan-label {
  flex-shrink: 0;
  font-size: var(--fs-label);
  letter-spacing: 0.14em;
  color: var(--fg-2);
}
.js-plan-steps {
  color: var(--fg-2);
}
.js-verify {
  margin: 8px 0 0;
  font-size: var(--fs-meta);
  color: var(--fg-2);
}
.js-dim {
  color: var(--fg-2);
}
</style>
