<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { convertFileSrc } from "@tauri-apps/api/core";
import { openPath } from "@tauri-apps/plugin-opener";
import { useAlbumStore } from "../stores/album";
import { useContentStore } from "../stores/content";
import type { AlbumContentRow, ContentScanFilters, ContentSearchHit } from "../types/content";
import { useNotify } from "../composables/useNotify";
import { categoryLabel } from "../utils/categoryLabel";
import PhotoLightbox from "./PhotoLightbox.vue";

const props = defineProps<{
  albumId: number;
  /** FEAT-243：嵌入式模式 —— 外框 / 内距由父级工作窗提供（避免双容器） */
  flat?: boolean;
}>();
const contentStore = useContentStore();
const albumStore = useAlbumStore();
const notify = useNotify();

const contentKeyword = ref("");
const contentHits = ref<ContentSearchHit[]>([]);
const contentSearching = ref(false);
let contentSearchTimer: ReturnType<typeof setTimeout> | null = null;

// ---------- P1 搜索历史（localStorage 持久化） ----------
const SEARCH_HISTORY_KEY = "photo_search_history";
const MAX_HISTORY = 8;
const searchHistory = ref<string[]>([]);
const showSuggestions = ref(false);

onMounted(() => {
  try {
    const raw = localStorage.getItem(SEARCH_HISTORY_KEY);
    if (raw) searchHistory.value = JSON.parse(raw);
  } catch { /* ignore */ }
});

function saveSearchHistory(kw: string) {
  const trimmed = kw.trim();
  if (!trimmed) return;
  const filtered = searchHistory.value.filter((h) => h !== trimmed);
  searchHistory.value = [trimmed, ...filtered].slice(0, MAX_HISTORY);
  localStorage.setItem(SEARCH_HISTORY_KEY, JSON.stringify(searchHistory.value));
}

function clearHistory() {
  searchHistory.value = [];
  localStorage.removeItem(SEARCH_HISTORY_KEY);
}

/** 搜索建议过滤（匹配输入前缀） */
const suggestions = computed(() => {
  const kw = contentKeyword.value.toLowerCase().trim();
  if (!kw) return [];
  return searchHistory.value.filter((h) => h.toLowerCase().startsWith(kw)).slice(0, 5);
});

/** 防抖搜索 */
function onContentSearchInput() {
  showSuggestions.value = contentKeyword.value.length > 0;
  if (contentSearchTimer) clearTimeout(contentSearchTimer);
  contentSearchTimer = setTimeout(async () => {
    const kw = contentKeyword.value.trim();
    if (!kw) {
      contentHits.value = [];
      showSuggestions.value = false;
      return;
    }
    showSuggestions.value = false;
    saveSearchHistory(kw);
    contentSearching.value = true;
    try {
      contentHits.value = await contentStore.searchPhotoContent(kw, props.albumId);
    } catch {
      contentHits.value = [];
    } finally {
      contentSearching.value = false;
    }
  }, 300);
}

function applySuggestion(s: string) {
  contentKeyword.value = s;
  showSuggestions.value = false;
  void onContentSearchInput();
}

function hideSuggestionsDelayed() {
  globalThis.setTimeout(() => { showSuggestions.value = false; }, 150);
}

function clearContentSearch() {
  contentKeyword.value = "";
  contentHits.value = [];
}

// ---- 过滤条件 ----
const contentFilter = ref<ContentScanFilters>({
  iso_min: null,
  iso_max: null,
  shutter_min: null,
  shutter_max: null,
  aperture_min: null,
  aperture_max: null,
  focal_min: null,
  focal_max: null,
  tone_type: null,
});
const contentFilterHits = ref<AlbumContentRow[]>([]);
const contentFilterSearching = ref(false);

// ---- 分页（关键词结果与过滤结果各自独立分页，10 / 20 / 50 每页，默认 10） ----
const PAGE_SIZES = [10, 20, 50];
const pageSize = ref(10);
const keywordPage = ref(1);
const filterPage = ref(1);

const keywordPageCount = computed(() =>
  Math.max(1, Math.ceil(contentHits.value.length / pageSize.value)),
);
const pagedKeywordHits = computed(() => {
  const start = (keywordPage.value - 1) * pageSize.value;
  return contentHits.value.slice(start, start + pageSize.value);
});

const filterPageCount = computed(() =>
  Math.max(1, Math.ceil(contentFilterHits.value.length / pageSize.value)),
);
const pagedFilterHits = computed(() => {
  const start = (filterPage.value - 1) * pageSize.value;
  return contentFilterHits.value.slice(start, start + pageSize.value);
});

watch(pageSize, () => { keywordPage.value = 1; filterPage.value = 1; });
watch(contentHits, () => {
  if (keywordPage.value > keywordPageCount.value) keywordPage.value = keywordPageCount.value;
});
watch(contentFilterHits, () => {
  if (filterPage.value > filterPageCount.value) filterPage.value = filterPageCount.value;
});

function changeKeywordPage(p: number) {
  keywordPage.value = Math.min(Math.max(1, p), keywordPageCount.value);
}
function changeFilterPage(p: number) {
  filterPage.value = Math.min(Math.max(1, p), filterPageCount.value);
}

async function searchPhotoContentWithFilters() {
  contentFilterSearching.value = true;
  try {
    const filters = buildFilterParams();
    contentFilterHits.value = await contentStore.searchPhotoContentWithFilters(
      contentKeyword.value,
      props.albumId,
      filters,
    );
    contentHits.value = [];
  } catch (e) {
    notify.error("过滤搜索失败", String(e));
  } finally {
    contentFilterSearching.value = false;
  }
}

function clearContentFilters() {
  contentFilter.value = {
    iso_min: null,
    iso_max: null,
    shutter_min: null,
    shutter_max: null,
    aperture_min: null,
    aperture_max: null,
    focal_min: null,
    focal_max: null,
    tone_type: null,
  };
  contentFilterHits.value = [];
}

/**
 * 下拉框值为字符串，后端 `search_photo_content_with_filters` 期望 f64 / u32，
 * 需在调用前转为数字；空字符串 / null / 非数字一律视为「不限」（null）。
 * 修复报错：invalid type: string "1.4", expected f64
 */
function toNum(v: unknown): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function buildFilterParams(): ContentScanFilters {
  const f = contentFilter.value;
  return {
    iso_min: toNum(f.iso_min),
    iso_max: toNum(f.iso_max),
    shutter_min: toNum(f.shutter_min),
    shutter_max: toNum(f.shutter_max),
    aperture_min: toNum(f.aperture_min),
    aperture_max: toNum(f.aperture_max),
    focal_min: toNum(f.focal_min),
    focal_max: toNum(f.focal_max),
    tone_type: f.tone_type,
  };
}

/** FEAT-243：点文件名 = 用**软件内**大图查看器看原图。
 *  旧实现 openPath 会拉起系统看图器 —— 看不到 EXIF / 分类 / 影调，也没法左右翻页。
 *  list 传入表示“以哪一组结果为浏览序列”：关键词命中与条件过滤是两组独立列表，
 *  各自翻页；不传则默认用关键词命中集。
 *  路径不在序列里时（理论不该发生）退回系统打开，不当成失败。 */
const lbPhotos = ref<{ path: string; albumId: number }[]>([]);
const lbIndex = ref(-1);

function openContentHit(path: string, list?: { path: string }[]) {
  const source = list ?? contentHits.value;
  const i = source.findIndex((h) => h.path === path);
  if (i < 0) {
    void openPath(path).catch((e) => notify.error("无法打开图片", `${path}\n${e}`));
    return;
  }
  lbPhotos.value = source.map((h) => ({ path: h.path, albumId: props.albumId }));
  lbIndex.value = i;
}

/** 取文件名（跨盘符/正反斜杠），网格图注与扫描结果表用同一个名字 */
function fileName(path: string): string {
  const i = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\"));
  return i >= 0 ? path.slice(i + 1) : path;
}

/* ══════════════════════════════════════════════════════════════════════
   FEAT-244：结果从「条目行」改成「图片网格」
   ──────────────────────────────────────────────────────────────────────
   搜索的目的是看照片，不是看文件名 —— 旧版每条结果只有一行路径 + 几枚
   浅底芯片，用户得先点开才知道搜对没搜对。现在直接给 256px 缩略图网格，
   指纹缓存（get_photo_thumbs）只在当前页范围内分批 60 张取，不压后端。
   ══════════════════════════════════════════════════════════════════════ */
const thumbMap = ref<Record<string, string>>({});
const thumbPending = new Set<string>();

function thumbSrc(path: string): string {
  return convertFileSrc(thumbMap.value[path]);
}

async function ensureThumbs(list: { path: string }[]) {
  const need = list
    .map((h) => h.path)
    .filter((p) => p && !thumbMap.value[p] && !thumbPending.has(p));
  if (!need.length) return;
  for (let i = 0; i < need.length; i += 60) {
    const batch = need.slice(i, i + 60);
    batch.forEach((p) => thumbPending.add(p));
    try {
      const pairs = await albumStore.getPhotoThumbs(props.albumId, batch);
      for (const [path, thumb] of pairs) thumbMap.value[path] = thumb;
    } catch {
      /* 缩略图失败 → 占位图，不阻塞搜索 */
    } finally {
      batch.forEach((p) => thumbPending.delete(p));
    }
  }
}

watch(
  [() => pagedKeywordHits.value, () => pagedFilterHits.value],
  ([kw, fl]) => {
    void ensureThumbs([...kw, ...fl]);
  },
  { immediate: true },
);

/** 影调映射 */
const toneLabelMap: Record<string, string> = {
  "low-key": "低调",
  "mid-key": "中间调",
  "high-key": "高调",
  LowKey: "低调",
  MidKey: "中间调",
  HighKey: "高调",
};
</script>

<template>
  <div class="content-search-area" :class="{ 'is-flat': flat }">
    <div class="search-header">
      <div class="content-search-input-wrap">
        <input
          v-model="contentKeyword"
          class="content-search-input"
          placeholder="在本相册内按内容搜索照片，如：狗 / 人物 / 建筑 / P001…"
          @input="onContentSearchInput"
          @focus="showSuggestions = contentKeyword.length > 0 && suggestions.length > 0"
          @blur="hideSuggestionsDelayed()"
          @keydown.enter.prevent="suggestions.length ? applySuggestion(suggestions[0]) : undefined"
          autocomplete="off"
        />
        <button v-if="contentKeyword" class="search-clear" @click="clearContentSearch">×</button>
        <!-- P1 搜索建议下拉 -->
        <div v-if="showSuggestions && suggestions.length > 0" class="suggestions-dropdown">
          <div class="suggestions-header">
            <span class="suggestions-label">搜索历史</span>
            <button class="suggestions-clear" @click.stop="clearHistory">清除</button>
          </div>
          <button
            v-for="s in suggestions"
            :key="s"
            class="suggestion-item"
            @mousedown.prevent="applySuggestion(s)"
          >{{ s }}</button>
        </div>
      </div>
      <p class="search-hint">💡 提示：可输入关键词搜索，如「人像」「风景」「夜景」「建筑」「美食」；也可配合下方 ISO / 快门 / 光圈 / 焦段 / 影调 过滤条件缩小范围。</p>
    </div>

    <div class="search-body">

    <!-- 过滤条 -->
    <div class="content-search-filters">
      <div class="filter-group">
        <label class="filter-label">ISO</label>
        <select v-model="contentFilter.iso_min" class="filter-select" title="ISO 下限">
          <option :value="null">不限</option>
          <option value="80">80+</option>
          <option value="200">200+</option>
          <option value="400">400+</option>
          <option value="800">800+</option>
          <option value="1600">1600+</option>
        </select>
        <select v-model="contentFilter.iso_max" class="filter-select" title="ISO 上限">
          <option :value="null">不限</option>
          <option value="200">≤200</option>
          <option value="400">≤400</option>
          <option value="800">≤800</option>
          <option value="1600">≤1600</option>
          <option value="3200">≤3200</option>
        </select>
      </div>
      <div class="filter-group">
        <label class="filter-label">快门</label>
        <select v-model="contentFilter.shutter_min" class="filter-select" title="快门下限">
          <option :value="null">不限</option>
          <option value="0.001">≥1/1000</option>
          <option value="0.005">≥1/200</option>
          <option value="0.01">≥1/100</option>
          <option value="0.02">≥1/50</option>
          <option value="0.1">≥1/10</option>
        </select>
        <select v-model="contentFilter.shutter_max" class="filter-select" title="快门上限">
          <option :value="null">不限</option>
          <option value="0.01">≤1/100</option>
          <option value="0.05">≤1/20</option>
          <option value="0.1">≤1/10</option>
          <option value="1">≤1s</option>
          <option value="10">≤10s</option>
        </select>
      </div>
      <div class="filter-group">
        <label class="filter-label">光圈</label>
        <select v-model="contentFilter.aperture_min" class="filter-select" title="光圈下限">
          <option :value="null">不限</option>
          <option value="1.4">≥f/1.4</option>
          <option value="2">≥f/2</option>
          <option value="2.8">≥f/2.8</option>
          <option value="4">≥f/4</option>
          <option value="5.6">≥f/5.6</option>
        </select>
        <select v-model="contentFilter.aperture_max" class="filter-select" title="光圈上限">
          <option :value="null">不限</option>
          <option value="2.8">≤f/2.8</option>
          <option value="4">≤f/4</option>
          <option value="5.6">≤f/5.6</option>
          <option value="8">≤f/8</option>
          <option value="16">≤f/16</option>
        </select>
      </div>
      <div class="filter-group">
        <label class="filter-label">焦段</label>
        <select v-model="contentFilter.focal_min" class="filter-select" title="焦段下限">
          <option :value="null">不限</option>
          <option value="24">≥24mm</option>
          <option value="35">≥35mm</option>
          <option value="50">≥50mm</option>
          <option value="85">≥85mm</option>
          <option value="135">≥135mm</option>
        </select>
        <select v-model="contentFilter.focal_max" class="filter-select" title="焦段上限">
          <option :value="null">不限</option>
          <option value="35">≤35mm</option>
          <option value="50">≤50mm</option>
          <option value="85">≤85mm</option>
          <option value="135">≤135mm</option>
          <option value="200">≤200mm</option>
        </select>
      </div>
      <div class="filter-group">
        <label class="filter-label">影调</label>
        <select v-model="contentFilter.tone_type" class="filter-select">
          <option :value="null">不限</option>
          <option value="low-key">低调</option>
          <option value="mid-key">中间调</option>
          <option value="high-key">高调</option>
        </select>
      </div>
      <div class="filter-actions">
        <button class="btn btn-primary btn-sm" @click="searchPhotoContentWithFilters">
          🔍 过滤搜索
        </button>
        <button class="btn btn-ghost btn-sm" @click="clearContentFilters">重置</button>
      </div>
    </div>

    <div v-if="contentKeyword.trim()" class="content-search-results">
      <div v-if="contentSearching" class="scan-empty">正在搜索照片内容…</div>
      <div v-else-if="contentHits.length === 0" class="scan-empty">
        未在本相册中找到匹配的照片（可先点击上方「内容识别」写入内容库）
      </div>
      <div v-else class="cs-grid">
        <figure
          v-for="hit in pagedKeywordHits"
          :key="hit.id"
          class="cs-tile"
          :title="hit.path"
          @click="openContentHit(hit.path, contentHits)"
        >
          <img
            v-if="thumbMap[hit.path]"
            class="cs-thumb"
            :src="thumbSrc(hit.path)"
            loading="lazy"
            alt=""
          />
          <div v-else class="cs-thumb cs-thumb-empty" aria-hidden="true">🖼</div>
          <span v-if="hit.label" class="cs-chip">{{ hit.label }}</span>
          <figcaption class="cs-cap">{{ fileName(hit.path) }}</figcaption>
        </figure>
      </div>
      <div v-if="contentHits.length > pageSize" class="content-pager">
        <label class="pager-size">每页<select v-model="pageSize"><option v-for="s in PAGE_SIZES" :key="s" :value="s">{{ s }}</option></select>条</label>
        <div class="pager-nav">
          <button class="btn-mini" :disabled="keywordPage <= 1" @click="changeKeywordPage(keywordPage - 1)">上一页</button>
          <span class="pager-info">第 {{ keywordPage }} / {{ keywordPageCount }} 页 · 共 {{ contentHits.length }} 条</span>
          <button class="btn-mini" :disabled="keywordPage >= keywordPageCount" @click="changeKeywordPage(keywordPage + 1)">下一页</button>
        </div>
      </div>
    </div>

    <!-- 过滤搜索结果 -->
    <div v-if="contentFilterHits.length > 0 || contentFilterSearching" class="content-search-results">
      <div v-if="contentFilterSearching" class="scan-empty">正在按条件过滤…</div>
      <div v-else-if="contentFilterHits.length === 0" class="scan-empty">
        未在当前相册中找到匹配过滤条件的照片
      </div>
      <div v-else class="cs-grid">
        <figure
          v-for="hit in pagedFilterHits"
          :key="hit.id"
          class="cs-tile"
          :title="hit.path"
          @click="openContentHit(hit.path, contentFilterHits)"
        >
          <img
            v-if="thumbMap[hit.path]"
            class="cs-thumb"
            :src="thumbSrc(hit.path)"
            loading="lazy"
            alt=""
          />
          <div v-else class="cs-thumb cs-thumb-empty" aria-hidden="true">🖼</div>
          <span v-if="hit.category" class="cs-chip">{{ categoryLabel(hit.category) }}</span>
          <span v-if="hit.tone_type" class="cs-chip cs-chip-r">
            {{ toneLabelMap[hit.tone_type] || hit.tone_type }}
          </span>
          <figcaption class="cs-cap">{{ fileName(hit.path) }}</figcaption>
        </figure>
      </div>
      <div v-if="contentFilterHits.length > pageSize" class="content-pager">
        <label class="pager-size">每页<select v-model="pageSize"><option v-for="s in PAGE_SIZES" :key="s" :value="s">{{ s }}</option></select>条</label>
        <div class="pager-nav">
          <button class="btn-mini" :disabled="filterPage <= 1" @click="changeFilterPage(filterPage - 1)">上一页</button>
          <span class="pager-info">第 {{ filterPage }} / {{ filterPageCount }} 页 · 共 {{ contentFilterHits.length }} 条</span>
          <button class="btn-mini" :disabled="filterPage >= filterPageCount" @click="changeFilterPage(filterPage + 1)">下一页</button>
        </div>
      </div>
    </div>
    </div>

    <!-- FEAT-243：文件名 → 软件内大图查看器（保留 ★/标签/信息栏，可左右翻页） -->
    <PhotoLightbox v-if="lbIndex >= 0" :photos="lbPhotos" :index="lbIndex" @close="lbIndex = -1" />
  </div>
</template>

<style scoped>
.content-search-area {
  border: 1px solid var(--color-border, #e5e7eb);
  border-radius: 8px;
  background: var(--color-surface, #fff);
  padding: 14px;
  color: var(--color-text);
}

/* FEAT-243：嵌入左栏工作窗后不再自带边框 / 底色 / 内距 */
.content-search-area.is-flat {
  border: 0;
  border-radius: 0;
  background: none;
  padding: 0;
}

.search-header {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.search-body {
  margin-top: 12px;
}

.search-hint {
  font-size: 12px;
  color: var(--color-text-2);
  margin: 4px 0 0;
  line-height: 1.5;
}

.search-collapse {
  background: transparent;
  border: none;
  cursor: pointer;
  color: var(--color-text-2);
  padding: 2px;
  border-radius: 4px;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  align-self: flex-start;
}

.search-collapse:hover {
  background: var(--color-primary-soft, #eef1f6);
  color: var(--color-text);
}

.collapse-icon {
  width: 16px;
  height: 16px;
  display: block;
}

/* 分页 */
.content-pager {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-top: 8px;
  flex-wrap: wrap;
}

.pager-size {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  color: var(--color-text-2);
}

.pager-size select {
  padding: 2px 4px;
  border: 1px solid var(--color-border, #d0d5dd);
  border-radius: 4px;
  font-size: 12px;
  background: var(--color-surface, #fff);
  color: var(--color-text);
}

.pager-nav {
  display: flex;
  align-items: center;
  gap: 6px;
}

.pager-info {
  font-size: 12px;
  color: var(--color-text-2);
}

.content-search-input-wrap {
  display: flex;
  align-items: center;
  gap: 4px;
}

.content-search-input {
  flex: 1;
  padding: 8px 12px;
  border: 1px solid var(--color-border, #d0d5dd);
  border-radius: 6px;
  font-size: 13px;
  outline: none;
  transition: border-color var(--dur-2);
  background: var(--color-surface, #fff);
  color: var(--color-text);
}

.content-search-input:focus {
  border-color: var(--color-primary);
}

.search-clear {
  background: transparent;
  border: none;
  font-size: 18px;
  cursor: pointer;
  color: var(--color-text-2);
  padding: 4px 8px;
}

.search-clear:hover {
  color: var(--color-danger);
}

.content-search-results {
  margin-top: 8px;
}

/* FEAT-244：搜索结果 = 图片网格。
   旧版每条结果是「一行路径 + 几枚浅底芯片」—— 搜图的目的是看照片，
   却要逐条点开才知道搜对没搜对，且芯片在白底/深底之间反复翻车。
   现在直接给 256px 缩略图（后端的指纹缓存），文件名只作为悬停图注。 */
.cs-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(128px, 1fr));
  gap: 8px;
}
.cs-tile {
  position: relative;
  margin: 0;
  aspect-ratio: 1 / 1;
  border-radius: var(--r-xs, 8px);
  overflow: hidden;
  background: var(--groove-bg, rgba(120, 130, 150, 0.1));
  box-shadow: var(--e1, 0 1px 2px rgba(0, 0, 0, 0.08)), inset 0 0 0 1px var(--line, rgba(0, 0, 0, 0.06));
  cursor: pointer;
  transition: box-shadow var(--dur-2) var(--ease-out), transform var(--dur-2) var(--ease-out);
}
.cs-tile:hover {
  box-shadow: var(--e2, 0 4px 14px rgba(0, 0, 0, 0.12)), inset 0 0 0 1px var(--line-strong, rgba(0, 0, 0, 0.1));
}
.cs-tile:active {
  transform: scale(0.985);
}
.cs-thumb {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.cs-thumb-empty {
  display: grid;
  place-items: center;
  font-size: 20px;
  color: var(--ink-faint, #99a2a5);
}
.cs-chip {
  position: absolute;
  left: 6px;
  top: 6px;
  height: 18px;
  padding: 0 6px;
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  font-size: 9.5px;
  font-weight: 640;
  color: var(--ink, #101418);
  background: var(--float-fill, rgba(255, 255, 255, 0.9));
  border: 1px solid var(--line-strong, rgba(0, 0, 0, 0.1));
  backdrop-filter: blur(8px);
}
/* 影调徽标贴右上角（分类在左上），两枚不打架 */
.cs-chip-r {
  left: auto;
  right: 6px;
}
.cs-cap {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 16px 7px 5px;
  font-family: var(--font-mono, ui-monospace, Consolas, monospace);
  font-size: 9.5px;
  color: var(--plate-ink, #fff);
  background: linear-gradient(transparent, var(--plate-bg, rgba(0, 0, 0, 0.72)) 58%);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  opacity: 0;
  transition: opacity var(--dur-2) var(--ease-out);
}
.cs-tile:hover .cs-cap,
.cs-tile:focus-visible .cs-cap {
  opacity: 1;
}

/* 过滤条 */
.content-search-filters {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  padding: 10px 12px;
  background: rgba(120, 130, 150, 0.06);
  border-radius: 6px;
  margin-bottom: 8px;
  align-items: flex-end;
  margin-top: 8px;
}

.filter-group {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.filter-label {
  font-size: 10px;
  font-weight: 600;
  color: var(--color-text-2);
  text-transform: uppercase;
  letter-spacing: 0.04em;
}

.filter-select {
  font-size: 12px;
  padding: 2px 4px;
  border: 1px solid var(--color-border, #d0d5dd);
  border-radius: 4px;
  background: var(--color-surface, #fff);
  color: var(--color-text);
  min-width: 68px;
}

.filter-actions {
  display: flex;
  gap: 4px;
  padding-left: 8px;
  margin-left: auto;
}

/* 复用标签 */
.scan-empty {
  padding: 12px;
  color: var(--color-text-2);
  font-size: 13px;
}

.top3-chip {
  display: inline-block;
  padding: 1px 6px;
  border-radius: 3px;
  background: #eef3fb;
  color: var(--color-primary-ink);
  font-size: 11px;
}

.person-chip {
  display: inline-block;
  padding: 1px 6px;
  border-radius: 3px;
  background: #fef3c7;
  color: #9a6b00;
  font-size: 11px;
}

.tone-badge {
  display: inline-block;
  padding: 1px 6px;
  border-radius: 3px;
  font-size: 11px;
}

.tone-badge.tone-low-key,
.tone-badge.tone-low_key {
  background: #2a2a2a;
  color: #fff;
}

.tone-badge.tone-mid-key,
.tone-badge.tone-mid_key {
  background: #667085;
  color: #fff;
}

.tone-badge.tone-high-key,
.tone-badge.tone-high_key {
  background: #e5e7eb;
  color: #1f2328;
}

/* P1 搜索建议下拉 */
.content-search-input-wrap {
  position: relative;
}
.suggestions-dropdown {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  right: 0;
  z-index: 100;
  background: var(--color-surface, #fff);
  border: 1px solid var(--color-border, #d0d5dd);
  border-radius: 8px;
  box-shadow: 0 4px 16px rgba(0,0,0,.12);
  overflow: hidden;
}
.suggestions-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 6px 10px 4px;
  border-bottom: 1px solid var(--color-border, #e5e7eb);
}
.suggestions-label {
  font-size: 11px;
  color: var(--color-text-2, #667085);
  font-weight: 600;
}
.suggestions-clear {
  background: transparent;
  border: none;
  font-size: 11px;
  color: var(--color-primary-text);
  cursor: pointer;
  padding: 0;
}
.suggestions-clear:hover { text-decoration: underline; }
.suggestion-item {
  display: block;
  width: 100%;
  padding: 7px 12px;
  background: transparent;
  border: none;
  text-align: left;
  font-size: 13px;
  color: var(--color-text, #2c3e50);
  cursor: pointer;
  transition: background var(--dur-1);
}
.suggestion-item:hover { background: color-mix(in srgb, var(--color-primary) 8%, transparent); }

/* P1 搜索结果关键词高亮 */
.content-hit-name mark {
  background: #ffe066;
  color: #1f1f1f;
  border-radius: 2px;
  padding: 0 2px;
}
</style>