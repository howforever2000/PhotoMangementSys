<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { useAlbumStore } from "../stores/album";
import { useThemeStore } from "../stores/theme";
import { trace } from "../utils/trace";
import ConfirmDialog from "../components/ConfirmDialog.vue";
import AlbumMeta from "../components/AlbumMeta.vue";
import ContentSearch from "../components/ContentSearch.vue";
import BreadcrumbNav from "../components/BreadcrumbNav.vue";
import ScanPanel from "../components/ScanPanel.vue";
import PhotoGrid from "../components/PhotoGrid.vue";
import { useNotify } from "../composables/useNotify";
import { useVaultStore } from "../stores/vault";
import AppHeader from "../components/ui/AppHeader.vue";
import RailCollapseButton from "../components/ui/RailCollapseButton.vue";
import RailStub from "../components/ui/RailStub.vue";
import { ALBUM_DETAIL_RAIL_WIDTHS, loadRailLayout, saveRailLayout } from "../utils/railLayout";
import { formatSize } from "../types/album";

/**
 * 相册详情（FEAT-243 · 左栏切换版）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 为什么把「照片搜索 / 组合扫描 / 照片浏览」从三条折叠条改成左栏三项
 * ──────────────────────────────────────────────────────────────────────────
 * 折叠条承载的是**同一张照片列表的三个工具**，而工具是「常驻切换」的循环形态：
 * 折叠条要求用户「展开 A → 收起 A → 展开 B」，每次切换多两个动作，且展开后把
 * 照片网格顶到屏外；左栏是「点一下换工具」，切换零位移，照片区始终在原地。
 * 判断依据不是哪种好看，而是操作的循环形态（FEAT-105 同一条结论）。
 *
 * 结构（四段，与珍珠玻璃外壳语法一致）：
 *   ① 身份横带 AlbumMeta（封面 / 名称 / 路径 / 说明 / 操作 + 右列规格铭牌）
 *   ② 读数带（不套容器，只用发丝线分隔）：总数 / 已扫描 / 待扫描 / 体积
 *   ③ 左栏（216px，选中项 = 槽里被举起的那块玻璃）
 *   ④ 工作窗（三层子组件按 flat 模式嵌入，各自保留内部工具条）
 *
 * 状态纪律：
 *   · 三个面板用 v-show 而不是 v-if —— 扫描进度、缩略图缓存必须跨切换保留
 *     （与 CollapseSection 的 v-show 结论一致）。
 *   · 当前面板存 localStorage（刷新后停在原面板），路由 ?panel= 可显式指定。
 * ══════════════════════════════════════════════════════════════════════════ */

const route = useRoute();
const router = useRouter();
const store = useAlbumStore();
const theme = useThemeStore();
const notify = useNotify();
/** FEAT-095：隐藏相册解锁态（未解锁时禁止直达详情页） */
const vault = useVaultStore();

const albumId = Number(route.params.id);

/** 页面级主题：珍珠玻璃的画布跟随应用深浅（浅色 → 纸面，深色 → 墨面）。
 *  判据用 theme.isDark（与 body.theme-dark 同源），不另建一套开关。 */
const pgTheme = computed(() => (theme.isDark ? "dark" : "light"));

/** FEAT-034-B：来自路由 query.focus 的需要高亮定位的照片路径。 */
const focusPath = computed(() => {
  const v = route.query.focus;
  if (typeof v !== "string" || !v) return undefined;
  try {
    return decodeURIComponent(v);
  } catch {
    return v;
  }
});

const loadError = ref(false);
const settingCover = ref(false);
const deleting = ref(false);
const showDeleteConfirm = ref(false);
const deleteConfirmMessage = ref("");

const load = trace("load", async () => {
  try {
    console.log("[DETAIL] load: albumId=", albumId);
    await store.fetchAlbum(albumId);
    console.log(
      "[DETAIL] load result: folder_id=",
      store.currentAlbum?.folder_id,
      "folder_path=",
      store.currentAlbum?.folder_path,
    );
    loadError.value = false;
  } catch {
    loadError.value = true;
  }
});

/** FEAT-E：返回上一级（优先历史返回，直接进入则回相册列表） */
function goBack() {
  if (window.history.length > 1) {
    router.back();
  } else {
    router.push("/albums");
  }
}

/** 面包屑导航：根据当前相册状态构建路径 */
const breadcrumbs = computed((): { label: string; to?: string }[] => {
  const crumbs: { label: string; to?: string }[] = [{ label: "相册列表", to: "/albums" }];
  if (store.currentAlbum) {
    if (store.currentAlbum.folder_path) {
      const parts = store.currentAlbum.folder_path.split("/").filter(Boolean);
      for (const part of parts) {
        crumbs.push({ label: part });
      }
    }
    crumbs.push({ label: store.currentAlbum.name });
  }
  return crumbs;
});

const deleteAlbum = trace("deleteAlbum", async () => {
  if (deleting.value) return;
  // FEAT-095：归档 / 隐藏是系统内置虚拟相册，删掉会导致标记数据无处安放
  if (isVirtual.value) {
    notify.warning(
      "系统内置相册不可删除",
      "「归档」与「隐藏」相册由系统维护，请通过照片的归档 / 隐藏操作来管理内容。",
    );
    return;
  }
  const name = store.currentAlbum?.name ?? "";
  deleteConfirmMessage.value =
    `确定要删除相册「${name}」吗？\n\n此操作仅删除相册记录，不会删除本地照片文件。`;
  showDeleteConfirm.value = true;
});

const doDelete = async () => {
  showDeleteConfirm.value = false;
  if (deleting.value) return;
  deleting.value = true;
  try {
    await store.deleteAlbum(albumId);
    notify.success("相册已删除");
    router.push("/albums");
  } catch (e) {
    notify.error("删除失败", String(e));
  } finally {
    deleting.value = false;
  }
};

function handleAlbumUpdate(updated: any) {
  store.currentAlbum = updated;
}

/* ══════════════════════════════════════════════════════════════════════════
   左栏面板
   ══════════════════════════════════════════════════════════════════════════ */
type PanelKey = "photos" | "search" | "scan";
const PANEL_KEY = "pm-album-detail-panel";
const PANEL_KEYS: PanelKey[] = ["photos", "search", "scan"];

function isPanelKey(v: unknown): v is PanelKey {
  return typeof v === "string" && (PANEL_KEYS as string[]).includes(v);
}

/** 初始面板：路由 ?panel= 优先 → 上次选择 → 照片浏览。
 *  路由参数优先是为了让「在浏览中定位」这类跳转能明确指定落到哪一栏。 */
function initialPanel(): PanelKey {
  const fromQuery = route.query.panel;
  if (isPanelKey(fromQuery)) return fromQuery;
  try {
    const saved = localStorage.getItem(PANEL_KEY);
    if (isPanelKey(saved)) return saved;
  } catch {
    /* localStorage 不可用时按默认值 */
  }
  return "photos";
}

const panel = ref<PanelKey>(initialPanel());
watch(panel, (v) => {
  try {
    localStorage.setItem(PANEL_KEY, v);
  } catch {
    /* 忽略：不持久化也不影响功能 */
  }
});

/* ══════════════════════════════════════════════════════════════════════════
   左栏收纳（折叠成窄轨，跨会话记住）
   ──────────────────────────────────────────────────────────────────────────
   与创意工坊同一套：展开态是 216 的文字轨，收起态是 34 的窄轨（RailStub，
   整条可点、竖排标签说明是哪一栏、读数说明里面有多少）。

   为什么状态按「页」记而不是按「相册」记：折叠是「我想让照片区更宽」这个
   工作习惯，不是某本相册的属性；按相册记会让换一本相册就得再收一次。

   宽度用 CSS 变量下发（--ad-rail-w），**不写 inline grid-template-columns** ——
   inline 会压过 1100px 那条「左栏落到顶部横排」的媒体查询（见
   knowledge/frontend-style-pitfalls.md）。
   ══════════════════════════════════════════════════════════════════════════ */
const railCollapsed = ref(loadRailLayout().albumDetailRail);

const splitStyle = computed(() => ({
  "--ad-rail-w": `${
    railCollapsed.value ? ALBUM_DETAIL_RAIL_WIDTHS.collapsed : ALBUM_DETAIL_RAIL_WIDTHS.expanded
  }px`,
}));

function setRailCollapsed(v: boolean) {
  railCollapsed.value = v;
  saveRailLayout({ albumDetailRail: v });
}

/** 收起/展开的读屏与悬停文案：把「会变成什么样」说清楚 */
const railToggleLabel = computed(() =>
  railCollapsed.value ? "展开工具栏" : "收起工具栏",
);

/* ══════════════════════════════════════════════════════════════════════════
   读数（唯一事实：全部从相册字段推导，不额外请求）
   ══════════════════════════════════════════════════════════════════════════ */
const totalCount = computed(() => store.currentAlbum?.photo_count ?? 0);
const scannedCount = computed(() => store.currentAlbum?.scanned_photo_count ?? 0);
const pendingCount = computed(() => Math.max(0, totalCount.value - scannedCount.value));
const scannedPct = computed(() =>
  totalCount.value > 0 ? Math.min(100, (scannedCount.value / totalCount.value) * 100) : 0,
);
const pendingPct = computed(() => Math.max(0, 100 - scannedPct.value));
const avgSize = computed(() =>
  totalCount.value > 0 ? (store.currentAlbum?.size_bytes ?? 0) / totalCount.value : 0,
);
const mediaSub = computed(() => {
  const a = store.currentAlbum;
  if (!a) return "";
  const bits: string[] = [];
  if (a.video_count > 0) bits.push(`${a.video_count} 个视频`);
  if (a.animated_count > 0) bits.push(`${a.animated_count} 张动图`);
  return bits.length ? `含 ${bits.join(" · ")}` : "仅静态照片";
});

/* ---- FEAT-095：虚拟相册（归档 / 隐藏）差异化处理 ---- */
const isVirtual = computed(() => {
  const k = store.currentAlbum?.kind;
  return k === "archived" || k === "hidden";
});

const railItems = computed(() => {
  const items: {
    key: PanelKey;
    icon: string;
    title: string;
    meta: string;
    num: string;
  }[] = [
    {
      key: "photos",
      icon: "🖼️",
      title: "照片浏览",
      meta: "按拍摄时间倒序",
      num: totalCount.value.toLocaleString(),
    },
  ];
  // 虚拟相册（归档 / 隐藏）没有可搜索 / 可扫描的相册上下文，只保留浏览
  if (!isVirtual.value) {
    items.push(
      {
        key: "search",
        icon: "🔍",
        title: "照片搜索",
        meta: "关键词 · EXIF · 影调",
        num: "",
      },
      {
        key: "scan",
        icon: "🧩",
        title: "组合扫描",
        meta: pendingCount.value > 0 ? `${pendingCount.value} 张待扫描` : "已全部扫描",
        num: pendingCount.value > 0 ? `${Math.round(scannedPct.value)}%` : "✓",
      },
    );
  }
  return items;
});

/** 虚拟相册没有搜索 / 扫描面板；直接带着 ?panel=scan 进来时回落到浏览 */
watch(
  [isVirtual, panel],
  () => {
    if (isVirtual.value && panel.value !== "photos") panel.value = "photos";
  },
  { immediate: true },
);

/**
 * 隐藏相册在未解锁时不允许直达详情页（绕过相册管理的密码门禁）
 */
const vaultDenied = computed(
  () => store.currentAlbum?.kind === "hidden" && !vault.hiddenUnlocked,
);

/* ══════════════════════════════════════════════════════════════════════════
   页眉导航（抬开页眉后浮现）
   ──────────────────────────────────────────────────────────────────────────
   往下翻长照片墙时，左栏（工具切换）与面包屑都会滚出视野 —— 想换个面板或
   跳回上级，只能一路滚回去。这里把面包屑那一行做成吸顶，并在**左栏那一组
   按钮真的离开视野之后**才补上三个面板切换按钮。

   为什么按钮要「看不见了才出现」而不是一直摆着：同一屏里出现两组一模一样的
   「照片浏览 / 照片搜索 / 组合扫描」，读者会以为它们作用在不同对象上
   （本页页头原来就有一条注释按这个理由拒绝过重复的批量操作）。
   只有左边那组看不见了，页眉这组才接管 —— 任一时刻屏幕上只有一组。

   判据用 IntersectionObserver 观察左栏槽位本身，**不用 scrollY 阈值**：
   读数带高度会随窗口宽度变（窄窗两列），固定像素在某些窗口下会提前
   或滞后一整屏 —— 那时屏幕上就没有任何一组面板按钮，或者两组同时出现。
   ══════════════════════════════════════════════════════════════════════════ */
const showHeadNav = ref(false);
const railEl = ref<HTMLElement | null>(null);
let railObserver: IntersectionObserver | null = null;

/** 左栏顶端一旦抬到吸顶页眉下方，就认为它已不可见 */
function syncRailObserver() {
  railObserver?.disconnect();
  railObserver = null;
  const el = railEl.value;
  if (!el || typeof IntersectionObserver === "undefined") return;
  railObserver = new IntersectionObserver(
    (entries) => {
      const e = entries[0];
      if (!e) return;
      // 未吸顶时（is-stuck 为假）不要因为「本来就不可见」而提前亮出按钮
      showHeadNav.value = !e.isIntersecting && window.scrollY > 60;
    },
    // 页头 54px 是遮挡带：左栏滚到这下面才算真的看不见
    { rootMargin: "-54px 0px 0px 0px", threshold: 0 },
  );
  railObserver.observe(el);
}

watch(railEl, syncRailObserver, { immediate: true, flush: "post" });

/* ══════════════════════════════════════════════════════════════════════════
   回到页眉（FEAT-244）
   ──────────────────────────────────────────────────────────────────────────
   本页现在是「横带 + 读数 + 一张很高的网格」，向下浏览后要回到页头只能一路滚 ——
   给一个只在滚动超过 320px 才出现的浮钮。滚动监听用 rAF 节流（每帧最多算一次），
   离开页面必须摘掉，否则在其它页面会白算一遍 window 滚动。
   ══════════════════════════════════════════════════════════════════════════ */
const showBackTop = ref(false);
let scrollTicking = false;

function onWindowScroll() {
  if (scrollTicking) return;
  scrollTicking = true;
  requestAnimationFrame(() => {
    showBackTop.value = window.scrollY > 320;
    scrollTicking = false;
  });
}

function backToTop() {
  window.scrollTo({ top: 0, behavior: "smooth" });
}

onMounted(() => {
  load();
  window.addEventListener("scroll", onWindowScroll, { passive: true });
  onWindowScroll();
  syncRailObserver();
});
onBeforeUnmount(() => {
  window.removeEventListener("scroll", onWindowScroll);
  railObserver?.disconnect();
  railObserver = null;
});
</script>

<template>
  <div class="pg ad-page" :data-theme="pgTheme">
    <!-- FEAT-105：相册详情属于相册管理模块。页头只说明「你在哪」，不含一级导航 -->
    <AppHeader title="相册管理" icon="📁" :meta="store.currentAlbum?.name || ''" />

    <div class="ad-body">
      <!-- 位置信息只由面包屑承担；危险操作贴同一行右端。
           这一行吸顶：滚长照片墙时它留在顶部，并在左栏滚出视野后
           补上三个面板切换按钮（此时屏幕上看不到左栏那一组）。 -->
      <nav class="ad-crumbs" :class="{ 'is-stuck': showHeadNav }">
        <BreadcrumbNav :crumbs="breadcrumbs" />

        <div v-if="showHeadNav && railItems.length > 1" class="ad-crumbs-panes" role="group" aria-label="切换面板">
          <button
            v-for="it in railItems"
            :key="it.key"
            type="button"
            class="ad-crumbs-pane"
            :class="{ on: panel === it.key }"
            :aria-pressed="panel === it.key"
            @click="panel = it.key"
          >{{ it.title }}</button>
        </div>

        <span class="ad-sp" />
        <button
          v-if="!isVirtual"
          class="pbtn pbtn-sm pbtn-text is-danger"
          :disabled="deleting"
          @click="deleteAlbum"
        >
          {{ deleting ? "删除中…" : "删除相册" }}
        </button>
      </nav>

      <!-- 加载失败 -->
      <div v-if="loadError" class="ad-empty">
        <p>相册不存在或已删除</p>
        <button class="pbtn pbtn-sm pbtn-secondary" @click="goBack">返回列表</button>
      </div>

      <!-- FEAT-095：隐藏相册未解锁（地址栏直达时的兜底拦截） -->
      <div v-else-if="vaultDenied" class="ad-empty">
        <p>🔒 该相册已隐藏，需在「个人信息」中输入密码解锁后才能查看。</p>
        <button class="pbtn pbtn-sm pbtn-secondary" @click="goBack">返回列表</button>
      </div>

      <template v-else-if="store.currentAlbum">
        <!-- FEAT-095：虚拟相册横幅（系统维护，不可删相册本身） -->
        <div v-if="isVirtual" class="virtual-banner">
          <span>{{ store.currentAlbum.kind === "archived" ? "📦" : "🔒" }}</span>
          <b>{{ store.currentAlbum.name }}</b>
          <span class="vb-desc">{{ store.currentAlbum.description }}</span>
          <span class="vb-tip">
            照片仍在原位置，可在此批量打分 / 标签 / 归档 / 删除，或取回原相册。
          </span>
        </div>

        <!-- ① 身份横带（封面 / 名称 / 路径 / 说明 / 操作 + 规格铭牌） -->
        <AlbumMeta
          v-if="!isVirtual"
          :album="store.currentAlbum"
          :setting-cover="settingCover"
          @update:album="handleAlbumUpdate"
          @delete="deleteAlbum"
        />

        <!-- ② 读数带：一屏只有一个最大读数（照片总数），其余降一档 -->
        <section class="ad-reads" aria-label="相册读数">
          <div class="ad-read">
            <div class="metric metric-m">
              <span class="metric-label">照片总数</span>
              <span class="metric-figure tnum">
                {{ totalCount.toLocaleString() }}<sup class="metric-unit">张</sup>
              </span>
            </div>
            <div class="ad-read-sub">{{ mediaSub }}</div>
          </div>

          <div class="ad-read">
            <div class="metric metric-s">
              <span class="metric-label">已扫描内容</span>
              <span class="metric-figure tnum">
                {{ scannedCount.toLocaleString() }}<sup class="metric-unit">张</sup>
              </span>
            </div>
            <div class="ad-read-sub">
              <span class="meter"><i :style="{ width: scannedPct + '%' }" /></span>
              <span class="mono">{{ scannedPct.toFixed(1) }}%</span>
            </div>
          </div>

          <div class="ad-read">
            <div class="metric metric-s">
              <span class="metric-label">待扫描</span>
              <span class="metric-figure tnum">
                {{ pendingCount.toLocaleString() }}<sup class="metric-unit">张</sup>
              </span>
            </div>
            <div class="ad-read-sub">
              <span class="ratio is-hatch"><i :style="{ width: pendingPct + '%' }" /></span>
              <span class="mono">{{ pendingPct.toFixed(1) }}%</span>
            </div>
          </div>

          <div class="ad-read">
            <div class="metric metric-s">
              <span class="metric-label">占用体积</span>
              <span class="metric-figure tnum">
                {{ formatSize(store.currentAlbum.size_bytes) }}
              </span>
            </div>
            <div class="ad-read-sub">
              {{ totalCount > 0 ? `平均 ${formatSize(avgSize)} / 张` : "空相册" }}
            </div>
          </div>
        </section>

        <!-- ③ 左栏 + ④ 工作窗 -->
        <div class="ad-split" :class="{ 'is-collapsed': railCollapsed }" :style="splitStyle">
          <!-- 左栏槽位：收起时是一条 34px 的窄轨（整条可点展开，竖排标签 + 读数），
               展开时是无底板的文字轨（与相册库页左栏同一套语言），
               不再是「一块玻璃板」—— 板与工作窗并列会读成两个抽屉。
               `railEl` 用于判断「这一组面板按钮是否已经滚出视野」，
               滚出去了才在吸顶页眉里补一组（屏幕上永远只有一组）。 -->
          <div ref="railEl" class="ad-rail-slot">
            <RailStub
              v-if="railCollapsed"
              side="left"
              :label="railItems.find((i) => i.key === panel)?.title || '工具'"
              :count="railItems.find((i) => i.key === panel)?.num || ''"
              unit="张"
              :title="`展开工具栏（当前：${railItems.find((i) => i.key === panel)?.title || '工具'}）`"
              @expand="setRailCollapsed(false)"
            />

            <aside v-else class="ad-rail" aria-label="相册工具">
              <div class="ad-rail-head">
                <span class="ad-rail-label">工具</span>
                <RailCollapseButton side="left" :label="railToggleLabel" @collapse="setRailCollapsed(true)" />
              </div>

              <button
                v-for="it in railItems"
                :key="it.key"
                type="button"
                class="ad-rail-item"
                :class="{ on: panel === it.key }"
                :aria-current="panel === it.key ? 'true' : undefined"
                @click="panel = it.key"
              >
                <span class="ri-ico" aria-hidden="true">{{ it.icon }}</span>
                <span class="ri-text">
                  <span class="ri-title">{{ it.title }}</span>
                  <span class="ri-meta">{{ it.meta }}</span>
                </span>
                <span v-if="it.num" class="ri-num">{{ it.num }}</span>
              </button>

              <div class="ad-rail-foot">
                <b>切面板不离开本页</b>
                扫描在后台继续运行，退出相册也不会中断。
              </div>
            </aside>
          </div>

          <div class="ad-panes">
            <!-- 照片浏览：网格自带工具条（标题 / 缩放 / 选择 / 刷新 / 类型），
                 所以本窗不再加一层窗头，避免两条标题叠在一起 -->
            <section v-show="panel === 'photos'" class="ad-pane m-surface" aria-label="照片浏览">
              <!-- FEAT-034-B：路由 query.focus 定位目标照片
                   FEAT-095：albumKind 决定右键菜单是「归档」还是「取消归档」 -->
              <PhotoGrid
                :album-id="albumId"
                :focus-path="focusPath"
                :album-kind="store.currentAlbum.kind"
                flat
              />
            </section>

            <section v-show="panel === 'search'" class="ad-pane m-surface" aria-label="照片搜索">
              <header class="ad-pane-head">
                <h2 class="section-label">照片搜索</h2>
                <span class="pgpanel-meta">在本相册内按内容 / 关键词 / EXIF 过滤</span>
              </header>
              <div class="ad-pane-body">
                <ContentSearch :album-id="albumId" flat />
              </div>
            </section>

            <section v-show="panel === 'scan'" class="ad-pane m-surface" aria-label="组合扫描">
              <header class="ad-pane-head">
                <h2 class="section-label">组合扫描</h2>
                <span class="pgpanel-meta">
                  EXIF / 影调 / AI 统一入口 · 后台执行，退出页面不中断
                </span>
              </header>
              <div class="ad-pane-body">
                <ScanPanel :album-id="albumId" flat />
              </div>
            </section>
          </div>
        </div>
      </template>
    </div>

    <!-- 回到页眉：只在向下滚动超过 320px 时出现 -->
    <transition name="ad-top-fade">
      <button
        v-if="showBackTop"
        class="ad-top"
        type="button"
        title="回到页眉"
        aria-label="回到页眉"
        @click="backToTop"
      >
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" aria-hidden="true">
          <path d="M12 19V6M6 12l6-6 6 6" stroke="currentColor" stroke-width="2.1"
            stroke-linecap="round" stroke-linejoin="round" />
        </svg>
      </button>
    </transition>

    <!-- 删除相册二次确认 -->
    <ConfirmDialog
      :visible="showDeleteConfirm"
      title="删除相册"
      :message="deleteConfirmMessage"
      @confirm="doDelete"
      @cancel="showDeleteConfirm = false"
    />
  </div>
</template>

<style scoped>
/* ══════════════════════════════════════════════════════════════════════════
   页面外壳
   ──────────────────────────────────────────────────────────────────────────
   本页是珍珠玻璃的「整页画布」：底色取 .pg 的 --canvas（浅色纸面 / 深色墨面），
   于是页面不再是「壁纸 + 一堆各自为政的卡片」，而是同一张台上的仪表板。
   两处极淡的环境光只提供色温暗示，opacity 同样在 .18 以下。
   ══════════════════════════════════════════════════════════════════════════ */
/* 页面外壳
   ──────────────────────────────────────────────────────────────────────────
   **不铺底**：整页必须让 App.vue 的背景层（纯色 / 渐变 / 预设皮肤壁纸）透上来。
   原来这里写的是 `background: <radial>..., var(--canvas)`，canvas 是不透明色，
   等于在壁纸上盖了一张纸 —— 用户在「预设设置」里换的皮肤这一页完全看不见，
   而相册库页（.album-page 没有 background）正常，于是看起来像「这一页不跟皮肤」。
   两处极淡的环境光保留：它们是 5~7% 的径向渐变，只做色温暗示，不遮壁纸。 */
.ad-page {
  --ad-pad: 28px;
  /* 本页所有正文共用一个字号（标题是唯一例外）。混用 9.5/10.5/11/12.5 四档
     会让「标签比数值小一半」读成两种信息，实际它们是同一层内容。 */
  --ad-fs: var(--fs-body);
  min-height: 100dvh;
  box-sizing: border-box;
  background:
    radial-gradient(55% 40% at 92% 0%, var(--ambient-a), transparent 70%),
    radial-gradient(45% 38% at 8% 100%, var(--ambient-b), transparent 70%);
  color: var(--ink);
}

/* 顶栏：同样不铺底，只给一层与肤色一致的薄纱 + 模糊，让壁纸透上来，
   同时滚过长照片墙时文字仍有可读的底。 */
.ad-page :deep(.mh) {
  padding: 0 var(--ad-pad);
  background: color-mix(in srgb, var(--canvas) 76%, transparent);
  backdrop-filter: blur(14px) saturate(1.06);
  -webkit-backdrop-filter: blur(14px) saturate(1.06);
  /* 面包屑吸顶时会叠在它下面，层级要压得住 */
  z-index: 12;
}

.ad-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 14px var(--ad-pad) 26px;
}

/* 面包屑行吸顶：滚长照片墙时留在顶部。
   top 取 54px = AppHeader 的高度（它自己 sticky 在 0）；两者叠在同一处会互相遮。
   背景必须给：这一条滚过的是照片缩略图，半透明会把面包屑糊掉。
   未吸顶时不画任何东西（透明背景 + 无下缘线），与原来逐像素一致。 */
.ad-crumbs {
  position: sticky;
  top: 54px;
  z-index: 8;
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 24px;
  transition: background var(--dur-2) var(--ease-out), box-shadow var(--dur-2) var(--ease-out),
    padding var(--dur-2) var(--ease-out);
}
/* 吸顶态：给底色、给下缘发丝线，并往左右补回 .ad-body 的内距，
   否则滚过去的内容会从这条的两端露出来。
   底色用 canvas 的 88% 而不是不透明色：这一条要压住滚过的照片，
   但不该在壁纸上切出一条实心横杠。 */
.ad-crumbs.is-stuck {
  margin: 0 calc(-1 * var(--ad-pad));
  padding: 6px var(--ad-pad);
  background: color-mix(in srgb, var(--canvas) 88%, transparent);
  backdrop-filter: blur(10px) saturate(1.04);
  -webkit-backdrop-filter: blur(10px) saturate(1.04);
  box-shadow: 0 1px 0 var(--line);
}
.ad-sp {
  flex: 1;
}

/* ── 本页字号统一 ──────────────────────────────────────────────────────────
   标题（.am-title 22px）是唯一例外；除它之外的正文、标签、面包屑、读数
   全部读 --ad-fs（= --fs-body）。这些元素来自不同组件（BreadcrumbNav、
   pearl-glass 的 .metric-*），各有各的字阶，直接改公共组件会波及其它页面，
   所以在这里用页面作用域一次压平。 */
.ad-crumbs :deep(.breadcrumb-item),
.ad-crumbs :deep(.breadcrumb-sep) {
  font-size: var(--ad-fs);
}
.ad-reads :deep(.metric-label) {
  font-size: var(--ad-fs);
}
.ad-crumbs-pane {
  font-size: var(--ad-fs);
}

/* 吸顶后接管的三个面板按钮（左栏已滚出视野时才有意义）。
   与左栏同一套「当前项 = 下划线 + 提亮」语言，尺寸压小一档 ——
   它是导航，不是主操作。 */
.ad-crumbs-panes {
  display: flex;
  align-items: center;
  gap: 2px;
  padding-left: 12px;
  border-left: 1px solid var(--line);
}
.ad-crumbs-pane {
  position: relative;
  height: 24px;
  padding: 0 9px;
  border: none;
  border-radius: 6px;
  background: none;
  font: inherit;
  font-size: var(--ad-fs);
  color: var(--ink-muted);
  white-space: nowrap;
  cursor: pointer;
  transition: color var(--dur-2) var(--ease-out), background var(--dur-2) var(--ease-out);
}
.ad-crumbs-pane:hover {
  color: var(--ink);
  background: var(--hover-bg);
}
.ad-crumbs-pane.on {
  color: var(--ink);
  font-weight: 600;
}
.ad-crumbs-pane.on::after {
  content: "";
  position: absolute;
  left: 9px;
  right: 9px;
  bottom: 1px;
  height: 1.5px;
  border-radius: 2px;
  background: var(--lime);
}
.ad-crumbs-pane:focus-visible {
  outline: 2px solid var(--focus);
  outline-offset: 1px;
}

.ad-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
  padding: 64px 16px;
  color: var(--ink-muted);
  font-size: 13px;
}
.ad-empty p {
  margin: 0;
}

/* ── 读数带：不套容器，只靠发丝线分隔 ─────────────────────────────────── */
.ad-reads {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  padding: 14px 0 4px;
  /* 身份区与读数带之间一条发丝线：两块都是平铺信息，没有线会读成一坨；
     有了线才分出「这本相册是谁」和「它现在多大」两层。 */
  border-top: 1px solid var(--line);
}
.ad-read {
  min-width: 0;
  padding: 0 18px;
}
.ad-read:first-child {
  padding-left: 2px; /* 与 crumb / 身份区封面同一条左轴 */
}
.ad-read + .ad-read {
  border-left: 1px solid var(--line);
}
.ad-reads :deep(.metric-m .metric-figure) {
  font-size: 22px;
}
.ad-reads :deep(.metric-s .metric-figure) {
  font-size: 17px;
}
.ad-read-sub {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 7px;
  font-size: var(--ad-fs);
  color: var(--ink-faint);
}
.ad-read-sub .meter,
.ad-read-sub .ratio {
  flex: 1;
}

/* ── 主区栅格 ─────────────────────────────────────────────────────────── */
.ad-split {
  display: grid;
  /* 宽度由页面按「展开 216 / 收起 34」下发（--ad-rail-w）。
     不写 inline grid-template-columns：inline 会压过 1100px 那条
     「左栏落到顶部横排」的媒体查询，窄窗下就永远折不成单栏。 */
  grid-template-columns: var(--ad-rail-w, 216px) minmax(0, 1fr);
  gap: 12px;
  flex: 1;
  min-height: 460px;
  transition: grid-template-columns var(--dur-2) var(--ease-out);
}

/* ── 左栏：文字轨，不是玻璃板 ─────────────────────────────────────────────
   FEAT-245：与相册库页 `.album-side` 同一套语言 —— 左栏承载的是文字列表，
   文字自己会形成一列，不需要底板。原先套 `m-surface` 的结果是「板 + 工作窗」
   读成两个并排的抽屉，一屏里两块带描边的玻璃在争层级。

   **左栏不吸顶**（与相册库页刻意不同，理由要说清）：
   本页的滚动主角是一张很高的照片网格，吸顶的左栏会和吸顶页眉里那组
   「照片浏览 / 照片搜索 / 组合扫描」按钮在同一屏重复出现同一组入口 ——
   读者会以为它们作用在不同对象上。所以这里让左栏随内容滚走，
   由吸顶页眉在它滚出视野后接管切换（屏幕上任一时刻只有一组）。
   栅格项默认 stretch，写 sticky 也没有可移动空间，别再写回去。 */
.ad-rail-slot {
  min-width: 0;
  /* 只占内容高度，不随栅格行拉伸。
     这条不只是美观问题：IntersectionObserver 观察的就是这个槽位，
     若它被 stretch 成整行高（≈1600px），它永远不会离开视口，
     页眉里那组面板按钮就永远不出现 —— 看起来像「吸顶导航坏了」。 */
  align-self: start;
}
.ad-rail {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
  padding-top: 2px;
}

/* 栏头：分组标题 + 收起按钮同一行。收起按钮不另占一行 ——
   那会让「工具」标题上方多出一条只有按钮的空行。 */
.ad-rail-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-height: 22px;
  margin-bottom: 6px;
  padding-right: 2px;
}

.ad-rail-label {
  /* 统一正文档（--ad-fs）。原来这里是 9.5px 大写 + .15em 的字阶，
     与本页其它小字（10.5 / 11 / 12.5）一起构成了「一堆不同小字」的观感。
     现在只用字色与字距区分「这是分组标题」，不再压字号。 */
  font-size: var(--ad-fs);
  font-weight: 600;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: var(--ink-muted);
}

.ad-rail-item {
  position: relative;
  display: grid;
  grid-template-columns: 18px minmax(0, 1fr) auto;
  align-items: center;
  gap: 9px;
  min-height: 46px;
  padding: 6px 7px 6px 2px;
  border: none;
  border-radius: 6px;
  background: none;
  font: inherit;
  color: var(--ink-muted);
  text-align: left;
  cursor: pointer;
  transition: color var(--dur-2) var(--ease-out), background var(--dur-2) var(--ease-out);
}
.ad-rail-item:hover:not(.on) {
  color: var(--ink);
  background: var(--hover-bg);
}
.ri-ico {
  font-size: 14px;
  filter: saturate(0.8);
  justify-self: center;
}
.ri-text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.ri-title {
  font-size: 12.5px;
  font-weight: 600;
  color: inherit;
  white-space: nowrap;
}
.ri-meta {
  font-size: var(--ad-fs);
  /* --ink-soft（不是 --ink-faint）：10.5px 的副标题在 faint 上实测 3.93:1 */
  color: var(--ink-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ri-num {
  font-family: var(--font-mono);
  font-size: var(--ad-fs);
  color: var(--ink-muted);
  font-variant-numeric: tabular-nums;
}

/* 选中 = 文字提亮 + 字重 + 底部 1.5px 青柠线。
   不用整块高亮（一列三项各一块底就成了三个小卡片），
   也不用左侧竖条 —— 圆角盒子上的单侧竖条会被切出弯钩
   （见相册库页 `.side-item.on` 同一条结论）。 */
.ad-rail-item.on {
  color: var(--ink);
  background: var(--hover-bg);
}
.ad-rail-item.on::after {
  content: "";
  position: absolute;
  left: 2px;
  right: 7px;
  bottom: 1px;
  height: 1.5px;
  border-radius: 2px;
  background: var(--lime);
}
.ad-rail-item.on .ri-num {
  color: var(--ink-muted);
}
.ad-rail-item:focus-visible {
  outline: 2px solid var(--focus);
  outline-offset: 1px;
}

/* 栏脚说明：滚出视野后它自然消失即可 —— 不吸底，也不加分隔线
   （左栏已经没有板了，再画一条线等于把板重新描一遍边） */
.ad-rail-foot {
  margin-top: 14px;
  padding: 0 7px 0 2px;
  font-size: var(--ad-fs);
  line-height: 1.65;
  /* 脚注是辅助说明但仍是要读的字：--ink-faint 在这个字号只有 3.93:1 */
  color: var(--ink-muted);
}
.ad-rail-foot b {
  display: block;
  margin-bottom: 2px;
  color: var(--ink-muted);
  font-weight: 620;
}

/* ── 工作窗：一栏三面，v-show 切换（扫描进度 / 缩略图缓存跨切换保留） ─── */
.ad-panes {
  display: flex;
  min-width: 0;
  min-height: 0;
}
.ad-pane {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-width: 0;
  min-height: 0;
  border-radius: var(--r-lg);
  overflow: hidden;
}
.ad-pane-head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  min-height: 58px;
  padding: 0 18px;
  border-bottom: 1px solid var(--line);
}
.ad-pane-body {
  flex: 1;
  min-height: 0;
  padding: 14px 18px 18px;
  overflow: auto;
}

/* 照片窗：让 PhotoGrid 的滚动框吃掉剩余高度，整页不再跟着变长 */
.ad-pane :deep(.photo-grid-panel) {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
  padding: 0 18px 14px;
}
.ad-pane :deep(.pg-scroll) {
  flex: 1;
  min-height: 220px;
  max-height: none;
}

/* ── FEAT-095：虚拟相册横幅 ───────────────────────────────────────────── */
.virtual-banner {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  padding: 12px 16px;
  border-radius: var(--r-md);
  border: 1px solid var(--brand-line);
  background: var(--brand-soft);
  font-size: 12.5px;
  color: var(--ink);
}
.virtual-banner b {
  font-size: 14px;
}
.vb-desc {
  color: var(--ink-muted);
}
.vb-tip {
  color: var(--ink-muted);
  font-size: 11.5px;
}

/* ── 回到页眉浮钮：m-pill 材质的圆形小颗 —— 只在滚动>320px 时出现 ───────── */
.ad-top {
  position: fixed;
  right: 26px;
  bottom: 26px;
  z-index: var(--z-sticky, 20);
  width: 40px;
  height: 40px;
  display: grid;
  place-items: center;
  padding: 0;
  border: 1px solid var(--glass-line);
  border-radius: 999px;
  background: var(--pill-bg);
  box-shadow: var(--e2), var(--edge-strong), var(--pill-inset);
  backdrop-filter: blur(22px) saturate(1.18);
  -webkit-backdrop-filter: blur(22px) saturate(1.18);
  color: var(--ink-muted);
  cursor: pointer;
  transition: color var(--dur-2) var(--ease-out), box-shadow var(--dur-2) var(--ease-out),
    transform var(--dur-2) var(--ease-out);
}
.ad-top:hover {
  color: var(--ink);
  box-shadow: var(--e3), inset 0 0 0 1px var(--glass-line-soft);
  transform: translateY(-2px);
}
.ad-top:active {
  transform: scale(0.96);
}
.ad-top:focus-visible {
  outline: 2px solid var(--focus);
  outline-offset: 2px;
}
.ad-top-fade-enter-active,
.ad-top-fade-leave-active {
  transition: opacity var(--dur-2) var(--ease-out), transform var(--dur-2) var(--ease-out);
}
.ad-top-fade-enter-from,
.ad-top-fade-leave-to {
  opacity: 0;
  transform: translateY(6px);
}
@media (prefers-reduced-motion: reduce) {
  .ad-top,
  .ad-top-fade-enter-active,
  .ad-top-fade-leave-active {
    transition-duration: 0.01ms;
  }
}

/* ── 窄屏：左栏落到顶部横排，读数带两列 ────────────────────────────────── */
@media (max-width: 1100px) {
  .ad-page {
    --ad-pad: 18px;
  }
  /* 整条替换栅格：`--ad-rail-w` 只是列宽，这里不再被变量锁死（窄窗折成单栏）。
     `.is-collapsed` 的窄轨在窄屏也走这条 —— 34px 的竖条横放在顶部没有意义。 */
  .ad-split {
    grid-template-columns: 1fr;
    min-height: 0;
  }
  .ad-rail {
    position: static;
    flex-direction: row;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px;
  }
  .ad-rail-head {
    flex: 1 0 100%;
    margin-bottom: 0;
  }
  .ad-rail-label,
  .ad-rail-foot {
    display: none;
  }
  .ad-rail-item {
    flex: 1 1 160px;
    min-height: 42px;
    padding: 6px 10px;
  }
  .ad-rail-item.on::after {
    top: auto;
    bottom: 0;
    left: 12px;
    right: 12px;
    width: auto;
    height: 2px;
  }
  /* 窄屏的收起态：RailStub 自身已贴顶，栅格折成一列后横放即可 */
  .ad-split.is-collapsed > .rail-stub {
    align-self: flex-start;
  }
  .ad-reads {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    row-gap: 14px;
  }
  .ad-read:nth-child(3) {
    border-left: 0;
    padding-left: 2px;
  }
  .ad-pane :deep(.pg-scroll) {
    min-height: 240px;
  }
}
</style>
