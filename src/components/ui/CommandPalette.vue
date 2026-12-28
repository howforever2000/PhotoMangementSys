<script setup lang="ts">
/**
 * 命令面板（⌘K / Ctrl+K，2026-12 界面精修新增）
 * ────────────────────────────────────────────────────────────────────────────
 * 顶栏一直写着「搜索照片（⌘K）」，但此前没有任何地方监听这个组合键 ——
 * 快捷键是"写着好看"的。这里把它补成真的：一个面板同时覆盖三类高频动作：
 *   ① 跳转（主页 / 相册库 / 智慧相册各分区 / 扫描各分区 / 工坊）；
 *   ② 外观（换材质、套预设、打开主题设置）—— 换材质不必再回主页；
 *   ③ 检索（去智能搜索）。
 *
 * 交互：输入即筛（大小写不敏感、子串匹配）、↑↓ 移动、Enter 执行、Esc 关闭、
 * 鼠标悬停即选中。面板按需渲染（App.vue 里 v-if），关闭即销毁。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { useThemeStore } from "../../stores/theme";
import { useUiStore } from "../../stores/ui";
import { PRESET_GROUPS, presetGradient } from "../../utils/presets";
import { MATERIALS, type MaterialId } from "../../theme/materials";
import WorkspaceIcon from "./WorkspaceIcon.vue";

interface PaletteItem {
  id: string;
  group: string;
  label: string;
  hint?: string;
  icon: string;
  /** 预设 / 材质条目带一个色块，左侧图标位换成渐变 */
  swatch?: string;
  run: () => void;
}

const emit = defineEmits<{ close: [] }>();

const router = useRouter();
const theme = useThemeStore();
const ui = useUiStore();

const query = ref("");
const active = ref(0);
const inputEl = ref<HTMLInputElement | null>(null);
const listEl = ref<HTMLElement | null>(null);

/** 跳转类条目：与侧栏（moduleNav.ts）同一套路由，不新增入口 */
const NAV_ITEMS: PaletteItem[] = [
  { id: "nav-home", group: "跳转", label: "主页", hint: "工作台", icon: "home", run: () => router.push("/home") },
  { id: "nav-albums", group: "跳转", label: "相册库", hint: "全部相册", icon: "album", run: () => router.push("/albums") },
  { id: "nav-smart", group: "跳转", label: "智慧相册 · 全局概览", icon: "overview", run: () => router.push("/smart?tab=overview") },
  { id: "nav-category", group: "跳转", label: "智慧相册 · 内容分类", icon: "category", run: () => router.push("/smart?tab=category") },
  { id: "nav-face", group: "跳转", label: "智慧相册 · 人物", icon: "face", run: () => router.push("/smart?tab=face") },
  { id: "nav-location", group: "跳转", label: "智慧相册 · 地点", icon: "location", run: () => router.push("/smart?tab=location") },
  { id: "nav-memories", group: "跳转", label: "回忆", icon: "memories", run: () => router.push("/memories") },
  { id: "nav-timeline", group: "跳转", label: "时间线", icon: "timeline", run: () => router.push("/timeline") },
  { id: "nav-search", group: "跳转", label: "智能搜索", hint: "按内容找照片", icon: "search", run: () => router.push("/search") },
  { id: "nav-scan", group: "跳转", label: "扫描中心 · 全量扫描", icon: "scan", run: () => router.push("/scan?tab=global") },
  { id: "nav-dedupe", group: "跳转", label: "扫描中心 · 重复照片", icon: "dedupe", run: () => router.push("/scan?tab=dedupe") },
  { id: "nav-junk", group: "跳转", label: "扫描中心 · 废片清理", icon: "junk", run: () => router.push("/scan?tab=junk") },
  { id: "nav-health", group: "跳转", label: "扫描中心 · 健康检查", icon: "health", run: () => router.push("/scan?tab=health") },
  { id: "nav-tool", group: "跳转", label: "扫描中心 · 整理工具", icon: "tool", run: () => router.push("/scan/test") },
  { id: "nav-workshop", group: "跳转", label: "创意工坊", hint: "修图 / 裁剪 / 画框", icon: "workshop", run: () => router.push("/workshop") },
];

/** 外观类条目：材质（注册表驱动）+ 内置预设 + 打开主题设置 */
const LOOK_ITEMS = computed<PaletteItem[]>(() => {
  const materials: PaletteItem[] = MATERIALS.map((m) => ({
    id: `mat-${m.id}`,
    group: "外观",
    label: `材质：${m.label}`,
    hint: theme.material === m.id ? "当前使用" : "切换卡片材质",
    icon: "layers",
    run: () => setMaterial(m.id),
  }));
  const presets: PaletteItem[] = PRESET_GROUPS.flatMap((g) =>
    g.items.map((p) => ({
      id: `preset-${p.id}`,
      group: "外观",
      label: `预设：${p.name}`,
      hint: `${p.mode === "dark" ? "深色" : "浅色"} · ${Math.round(p.compAlpha * 100)}%`,
      icon: "palette",
      swatch: presetGradient(p, p.angle),
      run: () => theme.applyPreset(p),
    })),
  );
  const openDialog: PaletteItem = {
    id: "open-theme",
    group: "外观",
    label: "打开主题 / 皮肤设置",
    hint: "配色、材质、自定义预设",
    icon: "settings",
    run: () => ui.openTheme(),
  };
  return [...materials, ...presets, openDialog];
});

function setMaterial(id: MaterialId) {
  theme.material = id;
  theme.persist();
}

const allItems = computed<PaletteItem[]>(() => [...NAV_ITEMS, ...LOOK_ITEMS.value]);

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase();
  if (!q) return allItems.value;
  return allItems.value.filter(
    (it) =>
      it.label.toLowerCase().includes(q) ||
      (it.hint ?? "").toLowerCase().includes(q) ||
      it.group.toLowerCase().includes(q),
  );
});

/** 按组切段（保持出现顺序，不做字母排序 —— 常用项在前） */
const groups = computed(() => {
  const out: { name: string; items: { item: PaletteItem; index: number }[] }[] = [];
  filtered.value.forEach((item, index) => {
    const last = out[out.length - 1];
    if (last && last.name === item.group) last.items.push({ item, index });
    else out.push({ name: item.group, items: [{ item, index }] });
  });
  return out;
});

watch(query, () => {
  active.value = 0;
});
watch(active, () => void scrollActiveIntoView());

function scrollActiveIntoView() {
  void nextTick(() => {
    const el = listEl.value?.querySelector<HTMLElement>(`[data-idx="${active.value}"]`);
    el?.scrollIntoView({ block: "nearest" });
  });
}

function move(delta: number) {
  const n = filtered.value.length;
  if (!n) return;
  active.value = (active.value + delta + n) % n;
}

function runActive() {
  const item = filtered.value[active.value];
  if (!item) return;
  emit("close");
  item.run();
}

function runIndex(index: number) {
  const item = filtered.value[index];
  if (!item) return;
  emit("close");
  item.run();
}

function onKey(e: KeyboardEvent) {
  if (e.key === "Escape") {
    e.preventDefault();
    e.stopPropagation();
    emit("close");
    return;
  }
  if (e.key === "ArrowDown") {
    e.preventDefault();
    move(1);
    return;
  }
  if (e.key === "ArrowUp") {
    e.preventDefault();
    move(-1);
    return;
  }
  if (e.key === "Enter") {
    e.preventDefault();
    runActive();
  }
}

/* 捕获阶段监听：面板打开时优先吃掉 Esc，避免 App.vue 的全局 Esc 触发路由后退 */
onMounted(() => {
  document.addEventListener("keydown", onKey, true);
  void nextTick(() => inputEl.value?.focus());
});
onBeforeUnmount(() => document.removeEventListener("keydown", onKey, true));
</script>

<template>
  <teleport to="body">
    <div class="cp-mask" @click.self="emit('close')">
      <div
        class="cp-panel"
        role="dialog"
        aria-modal="true"
        aria-label="命令面板"
        :style="theme.dialogVarStyle"
      >
        <div class="cp-input-row">
          <WorkspaceIcon name="search" :size="17" class="cp-search-icon" />
          <input
            ref="inputEl"
            v-model="query"
            class="cp-input"
            type="text"
            placeholder="跳转、换材质、套预设…"
            aria-label="命令面板输入"
            autocomplete="off"
            spellcheck="false"
          />
          <kbd class="cp-kbd">Esc</kbd>
        </div>

        <div ref="listEl" class="cp-list" role="listbox" aria-label="可执行命令">
          <template v-if="groups.length">
            <div v-for="g in groups" :key="g.name + g.items[0].index" class="cp-group">
              <div class="cp-group-name">{{ g.name }}</div>
              <button
                v-for="{ item, index } in g.items"
                :key="item.id"
                class="cp-item"
                :class="{ on: index === active }"
                type="button"
                role="option"
                :aria-selected="index === active"
                :data-idx="index"
                @mouseenter="active = index"
                @click="runIndex(index)"
              >
                <span v-if="item.swatch" class="cp-swatch" :style="{ background: item.swatch }"></span>
                <WorkspaceIcon v-else :name="item.icon" :size="16" class="cp-icon" />
                <span class="cp-label">{{ item.label }}</span>
                <span v-if="item.hint" class="cp-hint">{{ item.hint }}</span>
              </button>
            </div>
          </template>
          <p v-else class="cp-empty">没有匹配「{{ query }}」的命令</p>
        </div>

        <div class="cp-foot">
          <span><kbd class="cp-kbd">↑</kbd><kbd class="cp-kbd">↓</kbd> 选择</span>
          <span><kbd class="cp-kbd">Enter</kbd> 执行</span>
          <span class="cp-foot-count">{{ filtered.length }} 项</span>
        </div>
      </div>
    </div>
  </teleport>
</template>

<style scoped>
.cp-mask {
  position: fixed;
  inset: 0;
  z-index: 1200;
  display: flex;
  justify-content: center;
  align-items: flex-start;
  padding: 11vh 16px 24px;
  background: rgba(10, 14, 28, 0.42);
  backdrop-filter: blur(3px);
}

.cp-panel {
  width: min(580px, 100%);
  max-height: min(560px, 76vh);
  display: flex;
  flex-direction: column;
  border-radius: 16px;
  overflow: hidden;
  color: var(--pm-text);
}

.cp-input-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px 14px;
  border-bottom: 1px solid var(--pm-soft-border);
  flex: none;
}
.cp-search-icon {
  flex: none;
  color: var(--pm-label);
}
.cp-input {
  flex: 1;
  min-width: 0;
  height: 30px;
  border: none;
  outline: none;
  background: transparent;
  color: var(--pm-text);
  font-size: 14.5px;
}
.cp-input::placeholder {
  color: var(--pm-label);
  opacity: 0.8;
}

.cp-kbd {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 20px;
  height: 19px;
  padding: 0 5px;
  margin: 0 1px;
  border-radius: 5px;
  border: 1px solid var(--pm-soft-border);
  background: var(--pm-btn-bg);
  color: var(--pm-label);
  font-family: var(--font-mono);
  font-size: 10.5px;
  line-height: 1;
}

.cp-list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 6px 8px 8px;
  scrollbar-width: thin;
}

.cp-group + .cp-group {
  margin-top: 6px;
}
.cp-group-name {
  padding: 6px 8px 4px;
  font-size: 10.5px;
  letter-spacing: 0.08em;
  color: var(--pm-label);
}

.cp-item {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  height: 34px;
  padding: 0 10px;
  border: none;
  border-radius: 9px;
  background: transparent;
  color: var(--pm-text);
  font-size: 13px;
  text-align: left;
  cursor: pointer;
}
.cp-item.on {
  background: color-mix(in srgb, var(--color-primary) 14%, transparent);
}
.cp-icon {
  flex: none;
  color: var(--pm-label);
}
.cp-item.on .cp-icon {
  color: var(--color-link, var(--color-primary));
}
.cp-swatch {
  flex: none;
  width: 16px;
  height: 16px;
  border-radius: 5px;
  box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.35);
}
.cp-label {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.cp-item.on .cp-label {
  font-weight: 600;
}
.cp-hint {
  flex: none;
  max-width: 42%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 11.5px;
  color: var(--pm-label);
}

.cp-empty {
  margin: 26px 0;
  text-align: center;
  font-size: 13px;
  color: var(--pm-label);
}

.cp-foot {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 8px 14px;
  border-top: 1px solid var(--pm-soft-border);
  font-size: 11.5px;
  color: var(--pm-label);
  flex: none;
}
.cp-foot-count {
  margin-left: auto;
}
</style>
