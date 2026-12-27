<script setup lang="ts">
/**
 * ScanPanel —— 「扫描入库」组件的**外壳**（FEAT-SCAN-2026-12 改版）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 为什么抽出一层外壳
 * ──────────────────────────────────────────────────────────────────────────
 * 改版前：`/scan` 是「AppHeader（模块页头 + 分区 tab）+ StatBand + 分区组件」，
 * 分区组件各自带一层自己的工具栏，于是同一个动作（开始扫描 / 性能设置）
 * 在不同分区里的位置各不一样，页头那排全局动作又对三个分区都无意义。
 *
 * 现在按效果图（design/redesign-2026-12/scan-tool-mockup）落地为一块**自洽面板**：
 *
 *   .scan-panel
 *   ├─ .scan-head      只放身份 + 状态 + 右侧只读尾巴（**不挂动作按钮**）
 *   ├─ .scan-tabs      子功能 tab 条（外层已挂模块侧栏时由 SCAN_EXTERNAL_SIDEBAR 关闭）
 *   └─ .scan-body
 *      ├─ slot="readout"  该分区自己的读数条（每个分区口径不同）
 *      └─ <slot>          分区内容
 *
 * 为什么读数条由调用方给：四个分区的读数口径完全不同（扫描吞吐 / 可回收空间 /
 * 体检覆盖 / 待分组张数），外壳统一算会变成一堆 if。
 *
 * 页头为什么没有动作按钮（这一条被用户明确点名过）：
 *   暂停 / 停止 → 归「扫描任务」卡（作用于正在跑的那条任务）
 *   添加扫描源 / 性能设置 → 归「扫描源与设备」卡
 * 挂在面板页头时，它们在「重复清理」「入库体检」页里依然可见，而那些页
 * 根本没有“扫描任务”可暂停 —— 位置本身就是错的。
 */
import { computed, inject } from "vue";
import { useRoute } from "vue-router";
import type { HeaderTab } from "../../types/ui";
import { SCAN_EXTERNAL_SIDEBAR } from "../../utils/scanNavContext";
import ScanTabIcon from "./ScanTabIcon.vue";

/** 外层已提供左侧模块导航时，隐藏重复的横排分区 tab */
const externalSidebar = inject(SCAN_EXTERNAL_SIDEBAR, false);

const props = withDefaults(
  defineProps<{
    /** 组件名（页头大标题） */
    title?: string;
    /** 状态标签文字；空则不显示 */
    status?: string;
    statusTone?: "info" | "ok" | "danger" | "neutral";
    /** 状态行的读数（「5 个扫描源 · 进行中 1 · 排队 2」） */
    meta?: string;
    /** 页头说明（一句话说清这块干什么） */
    desc?: string;
    /** 页头右下角的只读尾巴（**不是动作**，用于把行配平 + 说明“现在跑到哪”） */
    tail?: string;
    /** 子功能 tab（一般直接传 scanModuleTabs()） */
    tabs?: HeaderTab[];
    /** 当前分区 key（状态型 tab 高亮用） */
    active?: string;
  }>(),
  {
    title: "图片扫描",
    status: "",
    statusTone: "info",
    meta: "",
    desc: "",
    tail: "",
    tabs: () => [],
    active: "",
  },
);

const emit = defineEmits<{ pick: [key: string] }>();

const route = useRoute();

/**
 * 路由型 tab 是否处于当前页面。
 *
 * 为什么不能只看 `active` prop：`active` 是**状态型分区 key**（global/dedupe/health）。
 * 扫描分组工具是另一个路由（/scan/test），它不在那个枚举里 ——
 * 上一版把它写成 `is-active: false`，结果停在 /scan/test 时四枚 tab 全灰，
 * 用户不知道自己在哪（运行时验证直接报“选中 0 枚”）。
 * 这里按当前路由路径判定，前缀匹配以兼顾带 query 的情况。
 */
const currentPath = computed(() => route.path);
function isRouteOn(to?: string): boolean {
  if (!to) return false;
  return currentPath.value === to || currentPath.value.startsWith(to.replace(/\/$/, "") + "/");
}

/** 是否有任意一枚状态型 tab 命中 —— 决定状态标签是否显示 */
const hasStatus = computed(() => !!props.status);
</script>

<template>
  <section class="scan-panel glass-surface glass-card" :aria-label="`${title} 组件`">
    <!-- ① 组件页头：身份 + 状态 + 只读尾巴。这里**不放任何按钮**。 -->
    <header class="scan-head">
      <span class="sh-mark" aria-hidden="true">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"
             stroke-linecap="round" stroke-linejoin="round">
          <path d="M3 8.2V5.7A2.7 2.7 0 0 1 5.7 3H8.2" />
          <path d="M15.8 3h2.5A2.7 2.7 0 0 1 21 5.7v2.5" />
          <path d="M21 15.8v2.5A2.7 2.7 0 0 1 18.3 21h-2.5" />
          <path d="M8.2 21H5.7A2.7 2.7 0 0 1 3 18.3v-2.5" />
          <path d="M3.2 12h17.6" />
        </svg>
      </span>

      <div class="sh-identity">
        <div class="sh-line">
          <h1 class="sh-title">{{ title }}</h1>
          <span v-if="hasStatus" class="sh-tag" :class="`tone-${statusTone}`">
            <span class="sh-dot"></span>{{ status }}
          </span>
          <span v-if="meta" class="sh-meta">{{ meta }}</span>
        </div>
        <p v-if="desc" class="sh-desc">{{ desc }}</p>
      </div>

      <!-- 尾巴：只读读数。去掉页头动作后靠它把行配平，否则右侧空一大块。 -->
      <div v-if="tail" class="sh-tail">
        <span class="sh-mono">{{ tail }}</span>
      </div>
    </header>

    <!-- ② 组件内子功能 tab 条：状态型 emit pick，路由型直接给 to（RouterLink 自己判高亮） -->
    <nav v-if="tabs.length && !externalSidebar" class="scan-tabs" aria-label="组件内分区">
      <template v-for="t in tabs" :key="t.key || t.label">
        <RouterLink
          v-if="t.to && !t.disabled"
          :to="t.to"
          class="st-item is-route"
          :class="{ 'is-active': isRouteOn(t.to) }"
          :aria-current="isRouteOn(t.to) ? 'page' : undefined"
        >
          <ScanTabIcon :name="t.key || 'tool'" />
          <span>{{ t.label }}</span>
          <svg class="st-jump" viewBox="0 0 24 24" fill="none" stroke="currentColor"
               stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M9.5 5.5 16 12l-6.5 6.5" />
          </svg>
        </RouterLink>
        <button
          v-else
          type="button"
          class="st-item"
          :class="{ 'is-active': !!t.key && t.key === active, 'is-off': t.disabled }"
          :disabled="t.disabled"
          :title="t.disabled ? t.why : undefined"
          :aria-current="t.key === active ? 'page' : undefined"
          @click="!t.disabled && t.key && emit('pick', t.key)"
        >
          <ScanTabIcon :name="t.key || 'tool'" />
          <span>{{ t.label }}</span>
          <span v-if="t.count !== undefined && t.count !== ''" class="st-count">{{ t.count }}</span>
        </button>
      </template>
    </nav>

    <!-- ③ 正文：读数条（调用方给） + 分区内容 -->
    <div class="scan-body">
      <slot name="readout" />
      <slot />
    </div>
  </section>
</template>

<style scoped>
/* ── 面板：整块铺满宿主给的高度 ──────────────────────────────────────
   ⚠️ 材质绑定（BUG-FIX 2026-12 / 修订）：**只有这块主面板**吃材质系统。
   内层小卡走 .slip（纸片）—— 用户原话「不需要所有材质都绑定材质设定，
   可以就主要材质绑定，大部分还是用普通更好看」。
   液态下满屏玻璃板会把文字压灰、把层级洗平；只让主面板透一次，
   材质切换看得见，内容却始终落在实色纸片上。

   材质系统怎么工作：
     theme store 的 applyMaterial() 在 <body> 上挂 mat-plain / mat-liquid；
     main.css 据此覆写 --glass-blur / --glass-saturate / --shadow-1 等令牌；
     卡片只要加 .glass-surface / .glass-card 类，就自动拿到：
       填充色 var(--glass-bg)、模糊 var(--glass-blur)、阴影 var(--shadow-1) */
.scan-panel {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
  border-radius: 20px;
  /* 填充 / 模糊 / 阴影 / 边框全部由 .glass-surface + .glass-card 下发 */
  overflow: hidden;
}

/* ── ① 页头 ──────────────────────────────────────────────────────────── */
.scan-head {
  flex: none;
  display: flex;
  align-items: center;
  gap: var(--sp-4);
  padding: var(--sp-3) var(--sp-4);
  border-bottom: 1px solid var(--rule);
}
.sh-mark {
  width: 34px;
  height: 34px;
  border-radius: 11px;
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--brand-ink);
  background: var(--brand-soft);
  box-shadow: inset 0 0 0 1px var(--brand-line);
}
.sh-mark svg {
  width: 18px;
  height: 18px;
}
.sh-identity {
  min-width: 0;
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.sh-line {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  min-width: 0;
}
.sh-title {
  margin: 0;
  font-size: 16.5px;
  font-weight: 700;
  letter-spacing: -0.022em;
  line-height: 1.3;
  white-space: nowrap;
  color: var(--fg);
}
/* 状态标签：面 + 墨分档，不靠白字压亮底（那套在浅色下必挂） */
.sh-tag {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 21px;
  padding: 0 9px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
  white-space: nowrap;
  flex: none;
}
.sh-tag.tone-info {
  color: var(--brand-ink);
  background: var(--brand-soft);
}
.sh-tag.tone-ok {
  color: var(--c-accent);
  background: var(--brand-soft);
}
.sh-tag.tone-danger {
  color: var(--c-danger);
  background: var(--hover);
}
.sh-tag.tone-neutral {
  color: var(--fg-2);
  background: var(--hover);
}
.sh-dot {
  width: 5.5px;
  height: 5.5px;
  border-radius: 999px;
  background: currentColor;
  flex: none;
}
.sh-meta {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 10.5px;
  font-variant-numeric: tabular-nums;
  color: var(--fg-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}
.sh-desc {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--fg-2);
  max-width: 760px;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
/* 尾巴：只读，不是动作。右端紧贴内边距 —— 审计断言“右侧余量 ≤40px”。 */
.sh-tail {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: none;
  color: var(--fg-2);
  white-space: nowrap;
}
.sh-mono {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 10.5px;
  font-variant-numeric: tabular-nums;
  color: var(--fg-2);
}

/* ── ② tab 条 ────────────────────────────────────────────────────────── */
.scan-tabs {
  flex: none;
  display: flex;
  align-items: center;
  gap: 2px;
  padding: 0 var(--sp-4);
  border-bottom: 1px solid var(--rule);
  overflow-x: auto;
  scrollbar-width: none;
}
.scan-tabs::-webkit-scrollbar {
  display: none;
}
.st-item {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 38px;
  padding: 0 11px;
  border: 0;
  background: none;
  cursor: pointer;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--fg-2);
  white-space: nowrap;
  flex: none;
  border-radius: 8px 8px 0 0;
  transition: color 0.18s ease, background 0.18s ease;
}
.st-item:hover {
  color: var(--fg);
  background: var(--hover);
}
.st-item.is-active {
  color: var(--brand-ink);
  font-weight: 660;
  background: var(--brand-soft);
}
/* 指示条压在分隔线上：bottom:-1px 才与那条发丝线重合，否则差半像素 */
.st-item.is-active::after {
  content: "";
  position: absolute;
  left: 8px;
  right: 8px;
  bottom: -1px;
  height: 2px;
  border-radius: 2px 2px 0 0;
  background: var(--brand);
}
.st-item.is-off {
  opacity: 0.45;
  cursor: not-allowed;
}
/* 计数角标：选中态用实底深墨胶囊。
   ⚠️ 不能用「淡琥珀底 + 琥珀字」—— 两层都把亮度往中间拉，
   效果图阶段实测 4.21:1（浅）/ 3.88:1（深），都不达 4.5:1。 */
.st-count {
  font-family: var(--font-mono, ui-monospace, monospace);
  font-size: 10px;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  min-width: 16px;
  height: 16px;
  padding: 0 4px;
  border-radius: 5px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--fg-2);
  background: var(--hover);
}
.st-item.is-active .st-count {
  color: #f6e6c4;
  background: #8a5f16;
}
body.theme-dark .st-item.is-active .st-count {
  color: var(--on-brand);
  background: var(--brand);
}
/* 路由型 tab：靠 › 箭头区分“会离开本页”，不靠颜色（颜色已归选中态） */
.st-item.is-route {
  text-decoration: none;
}
.st-jump {
  width: 12px;
  height: 12px;
  flex: none;
  opacity: 0.7;
}

/* ── ③ 正文 ──────────────────────────────────────────────────────────── */
.scan-body {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 14px 14px;
  overflow-y: auto;
  overscroll-behavior: contain;
}

@media (max-width: 900px) {
  .scan-head {
    padding: var(--sp-3);
    gap: var(--sp-2);
  }
  .sh-tail {
    display: none;
  }
  .scan-tabs {
    padding: 0 var(--sp-3);
  }
  .scan-body {
    padding: var(--sp-3);
  }
}
</style>
