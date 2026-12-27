<script setup lang="ts">
/**
 * 「回忆」页面 —— 百度网盘智能相册风格
 *
 * 数据源：
 *  - `list_timeline` 跨相册按拍摄时间聚合的全部已扫描照片
 *  - `list_persons` 人物注册表（取出现次数 top N 作「近期人物」）
 *  - 主页：渐变 Hero + 故事海报（按月聚合）+ 本月精选 + 年度回顾横滚
 *
 * 视觉参考：
 *  - 故事卡：3:4 大图、渐变叠加、月份 + 张数 + 主地点，水平滚动
 *  - 年度回顾：每年一张 16:9 大图 + 年份 + 张数 + 主人物
 *  - Hero：紫蓝渐变 + 关键统计（总照片/总人物/总相册/本月）
 */
import { computed, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { invoke, convertFileSrc } from "@tauri-apps/api/core";
import { getThumbs } from "../utils/thumbQueue";
import { useAlbumStore } from "../stores/album";
import { useNotify } from "../composables/useNotify";
import type { ContentSearchHit } from "../types/content";
import type { PersonInfo } from "../types/photo";
import PhotoLightbox from "../components/PhotoLightbox.vue";
import EmptyState from "../components/EmptyState.vue";
import AppHeader from "../components/ui/AppHeader.vue";
import ModuleSidebarLayout from "../components/ui/ModuleSidebarLayout.vue";
import { smartSidebarGroups } from "../utils/moduleNav";
import { loadRailLayout, saveRailLayout } from "../utils/railLayout";
import StatBand, { type StatItem } from "../components/ui/StatBand.vue";

const router = useRouter();
const route = useRoute();
const store = useAlbumStore();
const notify = useNotify();

const loading = ref(true);
const error = ref("");
const rows = ref<ContentSearchHit[]>([]);
const persons = ref<PersonInfo[]>([]);
/** path → 已缓存缩略图路径（用现有网格缩略图管线） */
const thumbMap = ref<Record<string, string>>({});

function fileUrl(p: string) {
  return p ? convertFileSrc(p) : "";
}

/* -------------------- 数据聚合 -------------------- */
interface MonthGroup {
  key: string; // "2025-08"
  year: number;
  month: number; // 1~12
  label: string; // "2025 年 8 月"
  items: ContentSearchHit[];
  /** 用于故事卡封面的代表照片 */
  hero: ContentSearchHit | null;
  /** 主地点：出现最多的 location */
  topLocation: string;
}
interface YearGroup {
  year: number;
  total: number;
  items: ContentSearchHit[];
  /** 年封面：mid 位置 + 有 person */
  hero: ContentSearchHit | null;
}

/** 把 timeline 数据按年→月聚合，同时挑故事卡封面 */
const monthGroups = computed<MonthGroup[]>(() => {
  const map = new Map<string, ContentSearchHit[]>();
  for (const r of rows.value) {
    if (!r.shoot_time) continue;
    const key = r.shoot_time.slice(0, 7); // "YYYY-MM"
    if (!map.has(key)) map.set(key, []);
    map.get(key)!.push(r);
  }
  const out: MonthGroup[] = [];
  for (const [key, items] of map) {
    const [y, m] = key.split("-").map(Number);
    // 故事卡封面优先：含人脸 → 有地点 → 较新
    const hero = pickHero(items);
    const locCount = new Map<string, number>();
    for (const it of items) {
      if (it.location) locCount.set(it.location, (locCount.get(it.location) ?? 0) + 1);
    }
    let topLocation = "";
    let topCount = 0;
    for (const [loc, n] of locCount) if (n > topCount) { topLocation = loc; topCount = n; }
    out.push({
      key,
      year: y,
      month: m,
      label: `${y} 年 ${m} 月`,
      items: items.sort((a, b) => (a.shoot_time || "").localeCompare(b.shoot_time || "")),
      hero,
      topLocation,
    });
  }
  out.sort((a, b) => b.key.localeCompare(a.key));
  return out;
});

/** 按年聚合（仅用于「年度回顾」模块） */
const yearGroups = computed<YearGroup[]>(() => {
  const map = new Map<number, ContentSearchHit[]>();
  for (const r of rows.value) {
    if (!r.shoot_time) continue;
    const y = Number(r.shoot_time.slice(0, 4));
    if (!map.has(y)) map.set(y, []);
    map.get(y)!.push(r);
  }
  const out: YearGroup[] = [];
  for (const [year, items] of map) {
    out.push({ year, total: items.length, items, hero: pickHero(items) });
  }
  out.sort((a, b) => b.year - a.year);
  return out;
});

/** 当前月：含数据则展示「本月精选」 */
const currentMonthKey = computed(() => {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`;
});
const thisMonth = computed(() => monthGroups.value.find((m) => m.key === currentMonthKey.value));
const thisMonthItems = computed(() => (thisMonth.value ? thisMonth.value.items.slice(0, 12) : []));

/** 关键统计：总照片/总人物/总相册/本月新增 */
const stats = computed(() => {
  const total = rows.value.length;
  const personTotal = persons.value.length;
  const albumTotal = store.albums.length;
  const thisMonthTotal = thisMonth.value ? thisMonth.value.items.length : 0;
  return { total, personTotal, albumTotal, thisMonthTotal };
});

/** 数据带：沿用原统计格的四个读数（不删任何一项） */
const statItems = computed<StatItem[]>(() => [
  { label: "照片", value: stats.value.total, unit: "张" },
  { label: "人物", value: stats.value.personTotal, unit: "位" },
  { label: "相册", value: stats.value.albumTotal, unit: "个" },
  {
    label: "本月新增",
    value: stats.value.thisMonthTotal,
    unit: "张",
    tone: "mute",
    // 本月新增占总照片的比例（今年这个月出了多少）
    progress: stats.value.total ? stats.value.thisMonthTotal / stats.value.total : 0,
    progressTone: "muted",
  },
]);

/** 智慧相册跨路由共用左侧分区：顺序由 smartSidebarGroups() 统一，页间切换不跳位。 */
const sidebarGroups = smartSidebarGroups();
const sidebarCollapsed = ref(loadRailLayout().smartNav);
watch(sidebarCollapsed, (v) => saveRailLayout({ smartNav: v }));

/** 故事卡封面挑选：含人脸(>0) → 有地点 → 时间居中（取中位附近） */
function pickHero(items: ContentSearchHit[]): ContentSearchHit | null {
  if (!items.length) return null;
  const withFace = items.filter((r) => r.person_ids && r.person_ids.length > 0);
  const pool = withFace.length ? withFace : items;
  // 选时间居中（避免首张永远是月初）
  const mid = pool[Math.floor(pool.length / 2)];
  return mid;
}

/* -------------------- 缩略图加载 -------------------- */
/**
 * 只为「给定子集」补缩略图（按 album_id 分组批量取，复用指纹缓存）。
 * 不再一次性对全量时间线照片生成缩略图 —— 照片一多首屏非常重；
 * 改为按需：首屏只取封面/本月精选；月/年集合页由共享 PhotoCollectionPage 按页取（FEAT-205）。
 */
async function loadThumbs(items: ContentSearchHit[]) {
  const byAlbum = new Map<number, string[]>();
  for (const r of items) {
    if (thumbMap.value[r.path]) continue; // 已有缓存：跳过
    const aid = r.album_id ?? 0;
    if (!byAlbum.has(aid)) byAlbum.set(aid, []);
    byAlbum.get(aid)!.push(r.path);
  }
  await Promise.all(
    [...byAlbum.entries()].map(async ([aid, paths]) => {
      if (!paths.length) return;
      try {
        // 分批（路由到全局队列：单批 ≤60、在飞 ≤3，避免一次拖全月硬干）
        for (let i = 0; i < paths.length; i += 300) {
          const pairs = await getThumbs(aid, paths.slice(i, i + 300));
          for (const [path, thumb] of pairs) if (!thumbMap.value[path]) thumbMap.value[path] = thumb;
        }
      } catch {
        /* 缺图不阻塞：卡片回退占位 */
      }
    }),
  );
}

/* -------------------- 近期人物（FEAT-046：真实头像 + 点击跳转） -------------------- */
/** 展示前 8 位（按去重照片数降序，与副标题「出现次数 top 8」一致）；pid → 头像 asset URL（获取失败无键，回退首字占位） */
const topPersons = computed(() =>
  [...persons.value].sort((a, b) => b.photo_count - a.photo_count).slice(0, 8),
);
const personAvatarMap = ref<Record<string, string>>({});

async function loadPersonAvatars() {
  // BUG-2026-0910-002 同源（N+1 往返）：改用批量命令，1 次往返替代逐个 8 次 +
  // 8 次逐条重渲染；未命中（需现场裁剪）保留首字占位，点击跳转后由画廊按需补
  const pids = topPersons.value.filter((p) => !personAvatarMap.value[p.id]).map((p) => p.id);
  if (!pids.length) return;
  try {
    const paths = await invoke<(string | null)[]>("get_person_avatars_bulk", { pids });
    const next = { ...personAvatarMap.value };
    pids.forEach((pid, i) => {
      const path = paths[i];
      if (path) next[pid] = convertFileSrc(path);
    });
    personAvatarMap.value = next;
  } catch {
    /* 无代表脸 / 原图缺失：保留首字占位 */
  }
}

/** 点击人物 → 智慧相册人物 tab 并自动打开该人物照片（PersonGallery focusPid） */
function gotoPerson(p: PersonInfo) {
  router.push({ path: "/smart", query: { tab: "face", person: p.id } });
}

/* -------------------- 故事 / 年度卡底色（FEAT-105 已删） --------------------
   原来这里有一张 8 色的糖果渐变表（paletteFor 按 key 哈希取色），给每月/每年故事卡
   上不同底色。删掉的理由：卡片本身已经是一张照片，再叠一层与照片无关的强饱和底色，
   等于让底色和内容抢注意力；而且 8 个色相落在一屏上，整页没有主色。
   现在卡片是裸照片 + 底部 scrim，层次来自尺寸与留白，与全站主张一致。 */

/* -------------------- 看图器 -------------------- */
const lightboxOpen = ref(false);
const lightboxIndex = ref(0);
const lightboxPhotos = computed(() => rows.value.map((r) => ({ path: r.path, albumId: r.album_id })));
function openLightbox(photoPath: string) {
  const idx = rows.value.findIndex((r) => r.path === photoPath);
  if (idx < 0) return;
  lightboxIndex.value = idx;
  lightboxOpen.value = true;
}

/* -------------------- 故事/年度卡点击 → 共享集合全页（FEAT-205） -------------------- */
/**
 * 月度/年度卡不再弹「月度浏览框」小窗：与地点/人物画廊一致，跳共享
 * PhotoCollectionPage 全页（FEAT-200 同款分页热加载 + PhotoZoomBar 格子
 * 缩放 + 灯箱），由 timeline_month / timeline_year 按页拉取 —— 整月整年
 * 不再一次性灌进弹窗。需要跨月对比时，仍可在时间线页按年月定位。
 */
function gotoMonthCollection(m: MonthGroup) {
  router.push(`/collection?type=month&year=${m.year}&month=${m.month}`);
}

/** 年度卡：旧版跳 /timeline?year=…（要拉全量时间线），改共享集合页 */
function gotoYearCollection(y: YearGroup) {
  router.push(`/collection?type=year&year=${y.year}`);
}

/* -------------------- 「那年今日」按天直达（概览 ?day=YYYY-MM-DD） -------------------- */
/**
 * 概览「那年今日」自 FEAT-201 起直接跳 /collection?type=day（不再经本页）；
 * 这里只保留对旧 deep-link /memories?day=… 的兼容 —— 历史链接仍能落到
 * 那一天的集合页。日期格式不对时不动作。
 */
function openDayBox(day: string) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) return;
  router.push(`/collection?type=day&date=${day}`);
}

/* -------------------- 初始化 -------------------- */
onMounted(async () => {
  try {
    const [tl, pl] = await Promise.all([
      invoke<ContentSearchHit[]>("list_timeline"),
      invoke<PersonInfo[]>("list_persons"),
    ]);
    rows.value = tl;
    persons.value = pl;
    // FEAT-046：近期人物头像异步填充（不阻塞首屏）
    void loadPersonAvatars();
    // 同时确保 store 有最新相册列表（统计用）
    if (!store.albums.length) {
      store.fetchAlbums().catch(() => {});
    }
    await loadThumbs(initialThumbItems());
    // FEAT-153：概览「那年今日」?day=YYYY-MM-DD 直达当日浏览框（数据就绪后再弹）
    const dayQuery = String(route.query.day ?? "");
    if (dayQuery) openDayBox(dayQuery);
  } catch (e) {
    error.value = String(e);
    notify.error("加载回忆失败", String(e));
  } finally {
    loading.value = false;
  }
});

/** 首屏只需：故事卡封面 + 年度卡封面 + 本月精选（其余按打开浏览框时再补） */
function initialThumbItems(): ContentSearchHit[] {
  const covers = [
    ...monthGroups.value.map((m) => m.hero),
    ...yearGroups.value.map((y) => y.hero),
  ].filter((x): x is ContentSearchHit => !!x);
  return [...covers, ...thisMonthItems.value];
}
/** 大图工具栏「📁 在相册中查看」：关掉看图器，跳相册并带 ?focus 定位高亮该照片 */
function goAlbumFromLightbox(albumId: number) {
  lightboxOpen.value = false;
  const path = lightboxPhotos.value[lightboxIndex.value]?.path;
  router.push({ path: `/album/${albumId}`, query: path ? { focus: path } : undefined });
}
</script>

<template>
  <div class="memories-page" :style="{ color: 'var(--fg)' }">
    <AppHeader title="智慧相册" icon="🌟" meta="回忆" compact />

    <ModuleSidebarLayout
      v-model:collapsed="sidebarCollapsed"
      title="智慧相册"
      description="从人物、地点、分类和时间理解照片"
      icon="smart"
      :groups="sidebarGroups"
      default-tab="overview"
    >
      <div class="mem-main">
    <!-- 数据带：取代原彩虹 Hero 的统计格（统计信息一条不少） -->
    <StatBand :items="statItems" class="mem-stats" />

    <!-- 加载 -->
    <div v-if="loading" class="mem-loading">
      <div class="sk-hero"></div>
      <div class="sk-row">
        <div v-for="i in 3" :key="i" class="sk-card"></div>
      </div>
    </div>

    <!-- 错误 -->
    <EmptyState
      v-else-if="error"
      icon="⚠️"
      title="加载失败"
      :description="error"
      action-label="返回主页"
      tone="error"
      @action="router.push('/home')"
    />

    <!-- 空数据 -->
    <EmptyState
      v-else-if="!rows.length"
      icon="🌅"
      title="还没有可展示的回忆"
      description="请先在相册详情页执行「综合扫描」，把照片的拍摄时间、地点和人物信息写入数据库。"
      action-label="去相册扫描"
      @action="router.push('/albums')"
    />

    <!-- 故事卡：按月聚合，水平滚动 -->
    <section v-else class="mem-section">
      <header class="mem-section-head">
        <h2>故事 · 按月</h2>
        <span class="mem-section-sub">横向滚动查看所有月份</span>
      </header>
      <div class="mem-row">
        <article
          v-for="m in monthGroups"
          :key="m.key"
          class="mem-story"
          @click="gotoMonthCollection(m)"
        >
          <div class="mem-story-photo">
            <img
              v-if="m.hero && thumbMap[m.hero.path]"
              :src="fileUrl(thumbMap[m.hero.path])"
              loading="lazy"
              alt=""
            />
            <div v-else class="mem-story-ph">📷</div>
            <div class="mem-story-fade"></div>
          </div>
          <div class="mem-story-body">
            <h3 class="mem-story-title">{{ m.label }}</h3>
            <p class="mem-story-meta">
              <span>{{ m.items.length }} 张</span>
              <span v-if="m.topLocation">· 📍 {{ m.topLocation }}</span>
            </p>
            <span class="mem-story-cta">查看全部 →</span>
          </div>
        </article>
      </div>
    </section>

    <!-- 本月精选（若有当月数据） -->
    <section v-if="thisMonth" class="mem-section">
      <header class="mem-section-head">
        <h2>本月精选</h2>
        <span class="mem-section-sub">{{ thisMonth.label }} · {{ thisMonth.items.length }} 张</span>
      </header>
      <div class="mem-grid">
        <figure
          v-for="r in thisMonthItems"
          :key="r.id"
          class="mem-photo"
          :title="[r.label, r.location].filter(Boolean).join(' · ')"
          @click="openLightbox(r.path)"
        >
          <img v-if="thumbMap[r.path]" :src="fileUrl(thumbMap[r.path])" loading="lazy" alt="" />
          <div v-else class="mem-ph">🖼</div>
          <figcaption v-if="r.label || r.location" class="mem-cap">
            <span v-if="r.label">{{ r.label }}</span>
            <span v-if="r.location">📍 {{ r.location }}</span>
          </figcaption>
        </figure>
      </div>
    </section>

    <!-- 年度回顾：按年横滚，每行一张大封面 -->
    <section v-if="yearGroups.length" class="mem-section">
      <header class="mem-section-head">
        <h2>年度回顾</h2>
        <span class="mem-section-sub">精选每年代表性瞬间</span>
      </header>
      <div class="mem-year-row">
        <article
          v-for="y in yearGroups"
          :key="y.year"
          class="mem-year"
          @click="gotoYearCollection(y)"
        >
          <div class="mem-year-photo">
            <img
              v-if="y.hero && thumbMap[y.hero.path]"
              :src="fileUrl(thumbMap[y.hero.path])"
              loading="lazy"
              alt=""
            />
            <div v-else class="mem-story-ph">📷</div>
            <div class="mem-year-fade"></div>
          </div>
          <div class="mem-year-body">
            <h3 class="mem-year-title">{{ y.year }}</h3>
            <p class="mem-year-meta">{{ y.total }} 张 · 点击查看全部</p>
          </div>
        </article>
      </div>
    </section>

    <!-- 近期人物 -->
    <section v-if="persons.length" class="mem-section">
      <header class="mem-section-head">
        <h2>近期人物</h2>
        <span class="mem-section-sub">照片数 top 8</span>
      </header>
      <div class="mem-person-row">
        <div
          v-for="p in topPersons"
          :key="p.id"
          class="mem-person"
          :title="`查看 ${p.name} 的照片`"
          @click="gotoPerson(p)"
        >
          <div class="mem-person-avatar">
            <img
              v-if="personAvatarMap[p.id]"
              :src="personAvatarMap[p.id]"
              alt=""
            />
            <div v-else class="mem-person-fb">{{ p.name.slice(0, 1) }}</div>
          </div>
          <div class="mem-person-name">{{ p.name }}</div>
          <div class="mem-person-count">{{ p.photo_count }} 张照片</div>
        </div>
      </div>
    </section>

      </div>
    </ModuleSidebarLayout>

    <!-- 看图器：仅传原图路径（meta 可选；timeline 中使用轻量场景不需） -->
    <PhotoLightbox
      v-if="lightboxOpen"
      :photos="lightboxPhotos"
      :index="lightboxIndex"
      @close="lightboxOpen = false"
      @open-album="goAlbumFromLightbox"
    />
  </div>
</template>

<style scoped>
/* 页面壳：不改宽度（FEAT-105）。
   旧版 max-width:1200 + padding:20 会让页头/二级 tab 跟内容对不齐：
   页头是 52px 内边距、内容是 20px + 居中偏 1200 —— 两者各算各的。
   现在壳只管底边距，左右留白由页头/数据带/内容各自用 --sp-8 统一。 */
.memories-page {
  min-height: 100vh;
  padding-bottom: 0;
  box-sizing: border-box;
}
.mem-main {
  min-width: 0;
  padding-top: 14px;
  padding-bottom: 40px;
  --sp-8: 26px;
  --gutter: 26px;
}
.mem-back {
  margin-bottom: 14px;
}

/* ---- 数据带（FEAT-105：取代原彩虹 Hero 的统计格）----
   FEAT-106：顶栏改成浮起的玻璃板后，数据带与板之间留 16px 空气。 */
/* 数据带（FEAT-107）自带 padding + 下缘发丝线，外层只控纵向节奏。 */
.mem-stats { margin: 0 0 18px; }


/* ---- Section 通用 ----
   FEAT-105：左右留白从页面壳搬到这里 —— 页头/二级 tab/数据带都自己带 --sp-8，
   内容必须用同一个值，否则会像上一版那样整体往里缩 32px。 */
.mem-section {
  padding: 0 var(--sp-8);
  margin-bottom: 30px;
}
.mem-section-head {
  display: flex;
  align-items: baseline;
  gap: 12px;
  margin-bottom: 14px;
}
.mem-section-head h2 {
  margin: 0;
  font-size: 22px;
  font-weight: 620;
  letter-spacing: -0.5px;
  color: var(--fg);
}
.mem-section-sub {
  font-size: 11px;
  color: var(--fg-3);
}

/* ---- 故事行（月度）水平滚动 ---- */
.mem-row {
  display: flex;
  gap: 16px;
  overflow-x: auto;
  overflow-y: hidden;
  padding: 6px 2px 14px;
  scroll-snap-type: x proximity;
}
.mem-row::-webkit-scrollbar {
  height: 8px;
}
.mem-row::-webkit-scrollbar-thumb {
  background: rgba(127, 127, 127, 0.25);
  border-radius: 4px;
}

.mem-story {
  flex: 0 0 220px;
  scroll-snap-align: start;
  height: 280px;
  border-radius: 16px;
  overflow: hidden;
  position: relative;
  cursor: pointer;
  color: #fff;
  /* FEAT-115：卡片不再是玻璃/糖果釉面 —— 只留封面内描边做必要边界。
     封面上本来就有名字与张数（白色裸字 + 底部渐变兜底），
     再套一层投影只是让整行"浮"起来，与相邻的「本月精选」网格材质不一致。 */
  box-shadow: inset 0 0 0 1px var(--cover-line);
  transition: filter var(--dur-2) var(--ease-out);
}
.mem-story:hover {
  filter: brightness(1.06);
}
/* candy-surface 颗粒层必须在照片/暗纱之上（absolute 子元素按 DOM 顺序盖住伪元素） */
.mem-story::before,
.mem-story::after {
  z-index: 1;
}
.mem-story-photo {
  position: absolute;
  inset: 0;
}
.mem-story-photo img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.mem-story-ph {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 42px;
  opacity: 0.45;
}
.mem-story-fade {
  position: absolute;
  inset: 0;
  /* 鲜艳底 + 白字：黑纱从 27% 就开始起、压到 0.9，把标题区顶到 ≥4.5:1 */
  background: linear-gradient(180deg, rgba(0, 0, 0, 0) 27%, rgba(0, 0, 0, 0.9) 100%);
}
.mem-story-body {
  position: absolute;
  inset: auto 0 0 0;
  padding: 14px 16px 16px;
  z-index: 2;
}
.mem-story-title {
  margin: 0 0 4px;
  font-size: 18px;
  font-weight: 700;
  text-shadow: 0 1px 4px rgba(0, 0, 0, 0.4);
}
.mem-story-meta {
  margin: 0 0 8px;
  font-size: 12.5px;
  opacity: 0.92;
  display: flex;
  gap: 4px;
  flex-wrap: wrap;
}
.mem-story-cta {
  display: inline-block;
  font-size: 12px;
  padding: 4px 10px;
  background: rgba(255, 255, 255, 0.18);
  border: 1px solid rgba(255, 255, 255, 0.45);
  border-radius: 999px;
  backdrop-filter: blur(4px);
  transition: background var(--dur-2);
}
.mem-story:hover .mem-story-cta {
  background: rgba(255, 255, 255, 0.3);
}

/* ---- 本月精选 网格 ---- */
.mem-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
  gap: 10px;
}
.mem-photo {
  margin: 0;
  position: relative;
  aspect-ratio: 1 / 1;
  border-radius: 10px;
  overflow: hidden;
  cursor: pointer;
  background: rgba(127, 127, 127, 0.1);
  transition: transform var(--dur-1) ease;
}
.mem-photo:hover {
  transform: translateY(-2px);
}
.mem-photo img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.mem-ph {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 30px;
  opacity: 0.6;
}
.mem-cap {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 6px 8px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 11px;
  color: #fff;
  background: linear-gradient(transparent, rgba(0, 0, 0, 0.65));
}

/* ---- 年度回顾 ---- */
.mem-year-row {
  display: flex;
  gap: 16px;
  overflow-x: auto;
  padding: 6px 2px 14px;
}
.mem-year-row::-webkit-scrollbar {
  height: 8px;
}
.mem-year-row::-webkit-scrollbar-thumb {
  background: rgba(127, 127, 127, 0.25);
  border-radius: 4px;
}
.mem-year {
  flex: 0 0 320px;
  height: 200px;
  border-radius: 16px;
  overflow: hidden;
  position: relative;
  color: #fff;
  cursor: pointer;
  box-shadow: var(--shadow-1);
  transition: transform var(--dur-2) ease, box-shadow var(--dur-2) ease;
}
.mem-year:hover {
  transform: translateY(-3px);
  box-shadow: var(--shadow-2);
}
/* 同 mem-story：颗粒/高光层提到照片之上，正文再提一级 */
.mem-year::before,
.mem-year::after {
  z-index: 1;
}
.mem-year-photo {
  position: absolute;
  inset: 0;
}
.mem-year-photo img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.mem-year-fade {
  position: absolute;
  inset: 0;
  /* 同上：年度卡也是鲜艳底 + 白字 */
  background: linear-gradient(180deg, rgba(0, 0, 0, 0.25) 0%, rgba(0, 0, 0, 0.85) 100%);
}
.mem-year-body {
  position: absolute;
  inset: auto 0 0 0;
  padding: 16px 20px;
  z-index: 2;
}
.mem-year-title {
  margin: 0 0 4px;
  font-size: 28px;
  font-weight: 800;
  letter-spacing: 1px;
  text-shadow: 0 2px 6px rgba(0, 0, 0, 0.35);
}
.mem-year-meta {
  margin: 0;
  font-size: 13px;
  opacity: 0.95;
}

/* ---- 近期人物 ---- */
.mem-person-row {
  display: flex;
  gap: 14px;
  overflow-x: auto;
  padding: 6px 2px 14px;
}
.mem-person-row::-webkit-scrollbar {
  height: 8px;
}
.mem-person-row::-webkit-scrollbar-thumb {
  background: rgba(127, 127, 127, 0.25);
  border-radius: 4px;
}
.mem-person {
  flex: 0 0 92px;
  text-align: center;
  cursor: pointer;
}
.mem-person-avatar {
  width: 72px;
  height: 72px;
  margin: 0 auto 6px;
  border-radius: 50%;
  overflow: hidden;
  background: var(--glass-bg);
  border: 1px solid var(--glass-border);
  display: flex;
  align-items: center;
  justify-content: center;
  /* 单点强调：首字母用强调色 */
  color: var(--color-link);
  font-size: 28px;
  font-weight: 600;
  box-shadow: var(--shadow-1);
}
.mem-person-avatar img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.mem-person-name {
  font-size: 13px;
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.mem-person-count {
  font-size: 11px;
  opacity: 0.6;
}

/* ---- 加载 / 空态 ---- */
.mem-loading {
  padding: 20px var(--sp-8);
}
.sk-hero,
.sk-card {
  background: rgba(127, 127, 127, 0.18);
  border-radius: 12px;
  animation: skpulse 1.2s infinite;
}
.sk-hero {
  height: 180px;
  margin-bottom: 20px;
}
.sk-row {
  display: flex;
  gap: 14px;
}
.sk-card {
  flex: 0 0 200px;
  height: 240px;
}
@keyframes skpulse {
  50% { opacity: 0.4; }
}

@media (max-width: 640px) {
  .memories-page { padding: 12px; }
  .mem-story { flex: 0 0 180px; height: 240px; }
  .mem-year { flex: 0 0 260px; height: 170px; }
  .mem-person { flex: 0 0 80px; }
}
</style>
