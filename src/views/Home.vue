<script setup lang="ts">
import { onBeforeUnmount, onMounted, reactive, ref, computed, watch } from "vue";
import { useRouter } from "vue-router";
import { convertFileSrc, invoke } from "@tauri-apps/api/core";
import { open as openFileDialog } from "@tauri-apps/plugin-dialog";
import { useAuthStore } from "../stores/auth";
import { useThemeStore } from "../stores/theme";
import { useAlbumStore } from "../stores/album";
import { useVaultStore } from "../stores/vault";
import { useUpdateStore } from "../stores/update";
import { useOverviewStore } from "../stores/overview";
import { useUiStore } from "../stores/ui";
import SupportDialog from "../components/SupportDialog.vue";
import BrandMark from "../components/ui/BrandMark.vue";
import WorkspaceIcon from "../components/ui/WorkspaceIcon.vue";
import { isVirtualAlbum } from "../types/album";
import { getThumbs } from "../utils/thumbQueue";
import { trace } from "../utils/trace";

const router = useRouter();
const auth = useAuthStore();
const theme = useThemeStore();
const albumStore = useAlbumStore();
/** FEAT-095：隐藏相册解锁态（会话内存，不落 localStorage） */
const vault = useVaultStore();
/** FEAT-212：应用内更新状态（弹窗由 App.vue 渲染，这里只负责入口与状态） */
const update = useUpdateStore();
const overview = useOverviewStore();
/** 全局界面开关（主题弹窗 / 命令面板由 App.vue 渲染） */
const ui = useUiStore();

/**
 * 弹窗面板主题样式（--pm-* 变量包）：由 theme store 统一下发（FEAT-086 上收），
 * Home 基本信息弹窗与设置菜单消费；颜色随组件色调/材质实时重推。
 */
const pmStyle = computed(() => theme.dialogVarStyle);

/** 当前登录账户名（未登录时显示默认文案） */
const username = () => auth.user?.username ?? "未登录";

/** 深色模式视觉（与背景样式自由搭配） */
const cardStyle = computed(() => theme.cardStyle);
/** 「待开发」徽标：落在玻璃卡上，跟随玻璃等效底色取字色（旧 isDark 二分在浅色卡上融底） */
const badgeStyle = computed(() => ({
  color: theme.subTextColor,
  background: "rgba(120,120,130,.4)",
  border: `1px solid ${theme.cardBorder}`,
}));

/** 退出登录并回到登录页（同时清空隐藏相册解锁态，见 vault.reset 注释） */
async function handleLogout() {
  try {
    await auth.logout();
  } catch (e) {
    console.error("退出登录失败:", e);
  } finally {
    vault.reset();
  }
  router.replace("/login");
}

/** 应用功能板块定义 */
const modules = [
  {
    id: "albums",
    title: "相册管理",
    desc: "创建相册、绑定本地文件夹、设置封面",
    action: "打开相册",
    icon: "album",
    path: "/albums",
    ready: true,
  },
  {
    id: "scan",
    title: "图片扫描",
    desc: "批量扫描入库（EXIF / 影调 / AI）· 重复清理 · 入库体检 · 按年地点整理",
    action: "开始扫描",
    icon: "scan",
    path: "/scan",
    ready: true,
  },
  {
    id: "workshop",
    title: "创意工坊",
    desc: "智能调色 · 胶片模拟 · 人像 · 画质增强 · 工作台",
    action: "打开工坊",
    icon: "workshop",
    path: "/workshop",
    ready: true,
  },
  {
    id: "smart",
    title: "智慧相册",
    desc: "时间线、智能搜索、人物总览与回忆",
    action: "浏览相册",
    icon: "smart",
    path: "/smart",
    ready: true,
  },
] as const;

function openModule(m: (typeof modules)[number]) {
  if (m.ready && m.path) {
    router.push(m.path);
  }
}

/* ---------------- v3 工作空间首页：真实图库概况与最近导入 ---------------- */
const homeLoading = ref(!overview.snapshot);
const homeError = ref("");
const thumbMap = ref<Record<string, string>>({});
const heroFullSrc = ref("");
const heroImageFailed = ref(false);

const normalAlbums = computed(() => albumStore.albums.filter((a) => !isVirtualAlbum(a)));
const totalPhotos = computed(() =>
  normalAlbums.value.reduce((sum, a) => sum + (a.photo_count || 0), 0),
);
const scannedCount = computed(
  () =>
    overview.snapshot?.stats.total_scanned ??
    normalAlbums.value.reduce((sum, a) => sum + (a.scanned_photo_count || 0), 0),
);
const scanPercent = computed(() =>
  totalPhotos.value
    ? Math.min(100, Math.max(0, Math.round((scannedCount.value / totalPhotos.value) * 100)))
    : 0,
);
const personCount = computed(() => overview.snapshot?.persons.length ?? 0);
const recentItems = computed(() => (overview.snapshot?.stats.recent ?? []).slice(0, 5));
const heroCard = computed(() => recentItems.value[0] ?? null);
const heroImageSrc = computed(() => {
  if (heroImageFailed.value) return "";
  const first = heroCard.value;
  return heroFullSrc.value || (first ? thumbMap.value[first.path] || "" : "");
});

const moduleCounts = computed<Record<string, string>>(() => ({
  albums: `${normalAlbums.value.length} 个相册`,
  scan: `${scannedCount.value} 张已入库`,
  workshop: "4 组创作工具",
  smart: personCount.value ? `${personCount.value} 位人物` : "人物与回忆",
}));

async function loadRecentThumbs() {
  const groups = new Map<number, string[]>();
  for (const item of recentItems.value) {
    if (item.album_id == null || thumbMap.value[item.path]) continue;
    const list = groups.get(item.album_id) ?? [];
    list.push(item.path);
    groups.set(item.album_id, list);
  }
  await Promise.all(
    [...groups.entries()].map(async ([albumId, paths]) => {
      try {
        const pairs = await getThumbs(albumId, paths);
        const next = { ...thumbMap.value };
        for (const [path, thumb] of pairs) next[path] = convertFileSrc(thumb);
        thumbMap.value = next;
      } catch {
        /* 单批缩略图失败只显示占位，不阻塞主页 */
      }
    }),
  );
}

const loadHomeData = trace("Home.loadWorkspace", async () => {
  if (!overview.snapshot) homeLoading.value = true;
  homeError.value = "";
  try {
    if (!albumStore.albums.length) await albumStore.fetchAlbums().catch(() => []);
    await overview.load();
    await loadRecentThumbs();
  } catch (e) {
    if (!overview.snapshot) homeError.value = "图库概况暂时没有加载出来，请检查数据库后重试。";
    console.error("[Home] 图库概况加载失败:", e);
  } finally {
    homeLoading.value = false;
  }
});

watch(
  () => recentItems.value.map((r) => r.path).join("|"),
  () => void loadRecentThumbs(),
);

let heroRequestId = 0;
watch(
  () => heroCard.value?.path,
  async (path) => {
    const requestId = ++heroRequestId;
    heroFullSrc.value = "";
    heroImageFailed.value = false;
    if (!path) return;
    try {
      // 复用工作台的限边预览缓存（最长边 1024），避免 Hero 每次解码 24MP 原图
      const preview = await invoke<string>("workbench_thumb", { path, maxEdge: 1024 });
      if (requestId === heroRequestId && preview) {
        heroFullSrc.value = convertFileSrc(preview);
      }
    } catch {
      /* 预览缓存不可用时退回 getThumbs 缩略图或主题底，不在主页强解码原图 */
    }
  },
  { immediate: true },
);

watch(
  () => overview.dirty,
  (dirty) => {
    if (dirty) void loadHomeData();
  },
);

/* ---------------- 基本信息修改（需先验证当前密码） ---------------- */
const profileOpen = ref(false);
const profileForm = reactive({ email: "", current_password: "" });
const profileError = ref("");
const profileSuccess = ref("");
/** FEAT-045：头像资源 URL 时间戳（覆盖写同路径文件后破 webview 图片缓存） */
const avatarTs = ref(Date.now());

/** 头像 asset URL：附时间戳避免同名覆盖后缓存不刷新 */
function avatarUrl(p: string): string {
  return `${convertFileSrc(p)}?t=${avatarTs.value}`;
}

/** FEAT-045：选本地图片设为头像（后端中心方裁 256×256 落盘并写库） */
async function chooseAvatar() {
  profileError.value = "";
  try {
    const picked = await openFileDialog({
      multiple: false,
      directory: false,
      title: "选择头像图片",
      filters: [{ name: "图片", extensions: ["jpg", "jpeg", "png", "webp", "bmp", "gif", "heic", "heif"] }],
    });
    if (typeof picked !== "string") return;
    await auth.setAvatar(picked);
    avatarTs.value = Date.now();
    profileSuccess.value = "头像已更新";
    setTimeout(() => (profileSuccess.value = ""), 2000);
  } catch (e) {
    profileError.value = String(e);
  }
}

/** FEAT-045：移除头像（后端删文件 + 置空） */
async function removeAvatar() {
  profileError.value = "";
  try {
    await auth.clearAvatar();
    avatarTs.value = Date.now();
    profileSuccess.value = "已移除头像";
    setTimeout(() => (profileSuccess.value = ""), 2000);
  } catch (e) {
    profileError.value = String(e);
  }
}

function openProfile() {
  profileForm.email = auth.user?.email ?? "";
  profileForm.current_password = "";
  profileError.value = "";
  profileSuccess.value = "";
  vaultPassword.value = "";
  vaultError.value = "";
  profileOpen.value = true;
}

/* ---------------- FEAT-095：解锁隐藏相册（密码 = 登录密码） ---------------- */

/** 隐藏相册解锁输入框（与「当前密码」独立，避免误把它当成修改密码的凭证） */
const vaultPassword = ref("");
const vaultError = ref("");
/** 隐藏相册里有照片时提示「解锁后可见 N 张」，未解锁时不暴露具体张数以外的信息 */
const hiddenPhotoCount = computed(() => {
  const hidden = albumStore.rawAlbums.find((a) => a.kind === "hidden");
  return hidden?.photo_count ?? 0;
});

/** 输入登录密码解锁隐藏相册；解锁成功后列表立即可见（决策 D3：本次会话一直可见） */
async function unlockHiddenAlbum() {
  vaultError.value = "";
  if (!vaultPassword.value) return (vaultError.value = "请输入登录密码");
  try {
    const ok = await albumStore.unlockHiddenAlbum(vaultPassword.value);
    if (ok) {
      vaultPassword.value = "";
      vaultError.value = "";
    } else {
      vaultError.value = "密码不正确，请重新输入";
    }
  } catch (e) {
    vaultError.value = String(e);
  }
}

/** 主动上锁（隐藏相册重新隐藏） */
function lockHiddenAlbum() {
  vault.lock();
  vaultPassword.value = "";
  vaultError.value = "";
  void albumStore.fetchAlbums();
}

async function submitProfile() {
  profileError.value = "";
  profileSuccess.value = "";
  if (!profileForm.email.trim()) return (profileError.value = "邮箱不能为空");
  if (!profileForm.current_password) return (profileError.value = "请输入当前密码以确认修改");
  try {
    const updated = await auth.updateProfile({
      email: profileForm.email.trim(),
      current_password: profileForm.current_password,
    });
    profileSuccess.value = "已更新，新邮箱即时生效";
    setTimeout(() => {
      profileOpen.value = false;
      console.log("profile updated", updated);
    }, 900);
  } catch (e) {
    profileError.value = String(e);
  }
}

/* ---------------- 主题/皮肤设置 ----------------
   2026-12：弹窗改由 App.vue 全局渲染（任何页面都能开）。主页按钮只负责打开。 */
function openTheme() {
  ui.openTheme();
}

/* ---------------- 设置菜单（⚙） ---------------- */
const settingsOpen = ref(false);

/**
 * 遮罩的存活期要比菜单长：菜单收起有 --dur-2 的过渡动画，
 * 遮罩（点外部关闭的拦截层）必须撑到动画结束。
 * 否则那 180ms 里遮罩先没了，点下面的卡片会「穿透」直接跳走。
 * 遮罩开关独立于菜单开关，由 Transition 的 after-leave 收口。
 */
const settingsMaskOn = ref(false);

function openSettings() {
  settingsOpen.value = true;
  settingsMaskOn.value = true;
}

function closeSettings() {
  settingsOpen.value = false;
}

function toggleSettings() {
  if (settingsOpen.value) closeSettings();
  else openSettings();
}

/**
 * 菜单收起动画结束后的收口：撤遮罩。
 * 期间若用户又把菜单点开了（settingsOpen 为 true），遮罩必须留着 ——
 * 否则菜单还在，遮罩却没了，点菜单外面关不掉它。
 */
function onMenuAfterLeave() {
  if (!settingsOpen.value) settingsMaskOn.value = false;
}

/**
 * 打赏弹窗（FEAT-199）：入口放在设置菜单末尾，与上面的开发者工具用一条分隔线隔开。
 * Esc 由 SupportDialog 自持（capture 监听），这里不接管，也不与 settingsOpen 联动。
 */
const supportOpen = ref(false);

function openSupport() {
  closeSettings();
  supportOpen.value = true;
}

/**
 * 更新弹窗（FEAT-212）：与打赏入口同一分组，但点击后弹窗渲染在 App.vue
 * （全局常驻，下载/安装要能活过菜单关闭）。先关菜单，避免菜单压在弹窗上面。
 */
function openUpdate() {
  closeSettings();
  update.openDialog();
}

/** 打开开发者视角日志窗口（后端保证单例：已开则聚焦） */
async function openDevLog() {
  closeSettings();
  try {
    await invoke("open_dev_log_window");
  } catch (e) {
    console.error("打开开发者视角窗口失败:", e);
  }
}

/** 打开「数据与路径」副窗口（DB/缓存/模型位置 + 只读预览；后端保证单例） */
async function openDevData() {
  closeSettings();
  try {
    await invoke("open_dev_data_window");
  } catch (e) {
    console.error("打开数据与路径窗口失败:", e);
  }
}

/** 打开「资源使用情况」副窗口（全量进程 PID/CPU/内存 + GPU 配置态；后端保证单例） */
async function openDevResources() {
  closeSettings();
  try {
    await invoke("open_dev_resource_window");
  } catch (e) {
    console.error("打开资源使用情况窗口失败:", e);
  }
}

/* ---------------- Esc 关闭打开的弹窗（不依赖 mask focus） ---------------- */
function onGlobalKey(e: KeyboardEvent) {
  if (e.key !== "Escape") return;
  if (profileOpen.value) {
    e.preventDefault();
    e.stopPropagation();
    profileOpen.value = false;
  } else if (settingsOpen.value) {
    e.preventDefault();
    e.stopPropagation();
    closeSettings();
  }
  // themeOpen 的 Esc 由 ThemeDialog 组件自持（capture 监听），这里不重复处理
}
onMounted(() => {
  document.addEventListener("keydown", onGlobalKey);
  /* FEAT-212：左下角版本号要立刻有值。App.vue 的 init 时序不保证在直接落地 /home
     时已经跑完，所以这里补一次快照同步（只读后端 package_info，不联网）。 */
  void update.refresh();
  void loadHomeData();
});
onBeforeUnmount(() => {
  document.removeEventListener("keydown", onGlobalKey);
});
</script>

<template>
  <div
    class="home-page"
    :style="{
      '--card-shadow': 'var(--shadow-2)',
    }"
  >
    <header class="home-topbar">
      <div class="home-topbar-inner">
        <!-- 品牌块：Hero 已展示中文标语，这里避免同屏重复 -->
        <div class="header-text">
          <BrandMark size="home" :slogan="false" />
        </div>
        <div class="topbar-crumb">本地照片管理与创作空间</div>
        <div class="user-box glass-card" :style="cardStyle">
          <button
            class="user-chip"
            type="button"
            aria-label="修改基本信息"
            title="修改基本信息"
            @click="openProfile"
          >
            <img
              v-if="auth.user?.avatar"
              :src="avatarUrl(auth.user.avatar)"
              class="avatar avatar-img"
              alt=""
            />
            <span v-else class="avatar" aria-hidden="true">
              <WorkspaceIcon name="user" :size="16" />
            </span>
            <span class="user-name">{{ username() }}</span>
          </button>
          <!-- 2026-12：⌘K 入口（以前只在顶栏写着快捷键，没有真的面板） -->
          <button
            class="icon-btn cmd-btn"
            type="button"
            aria-label="打开命令面板（Ctrl+K）"
            title="命令面板（Ctrl+K）"
            @click="ui.openPalette()"
          >
            <WorkspaceIcon name="search" :size="16" />
            <span class="cmd-kbd">⌘K</span>
          </button>
          <button
            class="icon-btn"
            type="button"
            aria-label="主题 / 皮肤设置"
            title="主题 / 皮肤设置"
            @click="openTheme"
          >
            <WorkspaceIcon name="palette" :size="17" />
          </button>
          <div class="settings-wrap">
            <button
              class="icon-btn"
              type="button"
              aria-label="设置"
              aria-haspopup="menu"
              :aria-expanded="settingsOpen"
              title="设置"
              @click="toggleSettings"
            >
              <WorkspaceIcon name="settings" :size="17" />
            </button>
              <Transition name="menu-pop" @after-leave="onMenuAfterLeave">
                <div v-if="settingsOpen" class="settings-menu" :style="pmStyle" role="menu">
                  <button class="settings-item" type="button" role="menuitem" @click="openDevLog">
                    <span class="settings-item-icon"><WorkspaceIcon name="flask" :size="16" /></span>
                    <span class="settings-item-text">
                      <b>开发者视角</b>
                      <i>打开实时日志副窗口</i>
                    </span>
                  </button>
                  <button class="settings-item" type="button" role="menuitem" @click="openDevData">
                    <span class="settings-item-icon"><WorkspaceIcon name="database" :size="16" /></span>
                    <span class="settings-item-text">
                      <b>数据与路径</b>
                      <i>DB / 缓存 / 模型位置 · 只读预览</i>
                    </span>
                  </button>
                  <button class="settings-item" type="button" role="menuitem" @click="openDevResources">
                    <span class="settings-item-icon"><WorkspaceIcon name="chart" :size="16" /></span>
                    <span class="settings-item-text">
                      <b>资源使用情况</b>
                      <i>进程 PID / CPU / 内存 / GPU 配置态</i>
                    </span>
                  </button>

                  <!--
                    分组分隔线：独立 1px 元素，**不**用按钮的 border-top。
                    border-top 画在 border-radius:9px 的按钮上会沿圆角弧线收窄、
                    两端向下拐出短竖边（实测截图 y=254~256 行 x=5/x=252 有竖笔），
                    放大看是两条带弯钩的短横线 —— 读起来像两个独立小板块。
                    独立元素两端完全平直。
                    只切这一刀：「检查更新」与「支持栖影」同属「应用级」一组，
                    原来各自再加一条线会把这个组切成两块，碎片感翻倍。
                  -->
                  <span class="settings-sep" role="separator" aria-hidden="true"></span>

                  <button class="settings-item" type="button" role="menuitem" @click="openUpdate">
                    <span class="settings-item-icon"><WorkspaceIcon name="refresh" :size="16" /></span>
                    <span class="settings-item-text">
                      <b>检查更新<span v-if="update.hasUpdate" class="update-dot" aria-hidden="true"></span></b>
                      <i>{{ update.hasUpdate ? `发现新版本 v${update.info?.latest}` : `当前版本 v${update.current || "…"}` }}</i>
                    </span>
                  </button>

                  <button class="settings-item" type="button" role="menuitem" @click="openSupport">
                    <span class="settings-item-icon"><WorkspaceIcon name="heart" :size="16" /></span>
                    <span class="settings-item-text">
                      <b>支持栖影</b>
                      <i>微信公众号 · 自愿赞助，不解锁任何功能</i>
                    </span>
                  </button>
                </div>
              </Transition>
          </div>
          <button class="logout-btn" type="button" @click="handleLogout">退出登录</button>
        </div>
      </div>
    </header>

    <!-- 设置菜单「点外部关闭」遮罩：放在 topbar 外，避免 backdrop-filter 改变 fixed 包含块 -->
    <div v-if="settingsMaskOn" class="settings-mask" @click="closeSettings"></div>

    <div class="home-content">
      <section class="home-hero" aria-labelledby="home-hero-title">
        <img
          v-if="heroImageSrc"
          class="hero-bg"
          :src="heroImageSrc"
          alt=""
          decoding="async"
          @error="heroImageFailed = true"
        />
        <div class="hero-scrim" aria-hidden="true"></div>
        <div class="hero-copy">
          <h1 id="home-hero-title">当回忆有了影子</h1>
          <p>本地优先的照片管理、智能整理与创作空间。照片留在自己的设备上，在需要时被重新发现。</p>
          <div class="hero-actions">
            <button type="button" class="hero-btn primary" @click="openModule(modules[0])">
              <span>打开相册管理</span>
              <WorkspaceIcon name="arrow-right" :size="15" />
            </button>
            <button type="button" class="hero-btn ghost" @click="openModule(modules[3])">
              探索智慧相册
            </button>
          </div>
        </div>
      </section>

      <div class="section-head">
        <div>
          <h2>工作空间</h2>
          <p>选择一个大组件进入；侧边导航只呈现当前大组件内部的小组件。</p>
        </div>
        <div class="section-actions">
          <span class="workspace-pill">4 个主模块</span>
          <button
            class="home-version"
            type="button"
            :class="{ 'has-update': update.hasUpdate }"
            :title="update.hasUpdate ? `发现新版本 v${update.info?.latest}，点击查看` : '查看版本与检查更新'"
            :aria-label="update.hasUpdate ? `当前版本 v${update.current || '未知'}，发现新版本 v${update.info?.latest}，点击查看` : `当前版本 v${update.current || '未知'}，点击检查更新`"
            @click="openUpdate"
          >
            <span class="hv-num">v{{ update.current || "…" }}</span>
            <span v-if="update.hasUpdate" class="hv-state hv-state-new">
              <span class="hv-dot" aria-hidden="true"></span>有新版本 v{{ update.info?.latest }}
            </span>
            <span v-else-if="update.info" class="hv-state hv-state-ok">
              <span class="hv-dot" aria-hidden="true"></span>已是最新
            </span>
          </button>
        </div>
      </div>

      <main class="module-grid" aria-label="主功能模块">
        <article
          v-for="m in modules"
          :key="m.id"
          class="module-card glass-card"
          :class="{ 'module-ready': m.ready, 'module-pending': !m.ready }"
          :style="cardStyle"
          :role="m.ready ? 'link' : undefined"
          :tabindex="m.ready ? 0 : undefined"
          :aria-disabled="m.ready ? undefined : 'true'"
          @click="openModule(m)"
          @keydown.enter.prevent="openModule(m)"
          @keydown.space.prevent="openModule(m)"
        >
          <div class="module-top">
            <div class="module-icon" aria-hidden="true">
              <WorkspaceIcon :name="m.icon" :size="21" />
            </div>
            <span class="module-count">{{ moduleCounts[m.id] }}</span>
          </div>
          <div class="module-body">
            <h2 class="module-title">
              {{ m.title }}
              <span v-if="!m.ready" class="pending-badge" :style="badgeStyle">待开发</span>
            </h2>
            <p class="module-desc">{{ m.desc }}</p>
          </div>
          <div class="module-foot">
            <span>{{ m.ready ? m.action : "暂未开放" }}</span>
            <WorkspaceIcon v-if="m.ready" name="arrow-right" :size="14" />
          </div>
        </article>
      </main>

      <div class="home-bottom">
        <section v-glass class="home-surface recent-panel" aria-labelledby="recent-panel-title">
          <div class="panel-title">
            <div>
              <h3 id="recent-panel-title">最近照片</h3>
              <p>来自你的本地图库 · 最近导入</p>
            </div>
            <button type="button" class="panel-action" @click="router.push('/collection?type=recent')">
              查看全部
            </button>
          </div>

          <div v-if="homeLoading && !recentItems.length" class="recent-strip" aria-label="正在加载最近照片">
            <div v-for="i in 5" :key="i" class="recent-skeleton"></div>
          </div>
          <div v-else-if="recentItems.length" class="recent-strip">
            <button
              v-for="item in recentItems"
              :key="item.path"
              type="button"
              class="recent-photo"
              :title="`${item.album_name || '最近导入'} · 查看最近导入`"
              @click="router.push('/collection?type=recent')"
            >
              <img
                v-if="thumbMap[item.path]"
                :src="thumbMap[item.path]"
                loading="lazy"
                decoding="async"
                alt=""
              />
              <span v-else class="recent-placeholder" aria-hidden="true">
                <WorkspaceIcon name="image" :size="22" />
              </span>
              <span class="recent-caption">{{ item.album_name || item.shoot_time?.slice(0, 10) || "本地照片" }}</span>
            </button>
          </div>
          <div v-else class="recent-empty">
            <WorkspaceIcon name="image" :size="24" />
            <div>
              <strong>还没有最近导入的照片</strong>
              <p>先在「相册管理」绑定本地文件夹，再回来浏览最近照片。</p>
            </div>
            <button type="button" class="panel-action" @click="router.push('/albums')">去相册管理</button>
          </div>
        </section>

        <section v-glass class="home-surface stats-panel" aria-labelledby="stats-panel-title">
          <div class="panel-title">
            <h3 id="stats-panel-title">图库概况</h3>
            <span class="stats-status">本地数据</span>
          </div>
          <div class="stats-inline">
            <div>
              <strong>{{ totalPhotos.toLocaleString() }}</strong>
              <small>照片</small>
            </div>
            <div>
              <strong>{{ normalAlbums.length.toLocaleString() }}</strong>
              <small>相册</small>
            </div>
            <div>
              <strong>{{ personCount.toLocaleString() }}</strong>
              <small>人物</small>
            </div>
          </div>
          <div class="stats-progress" role="progressbar" aria-label="照片入库比例" :aria-valuenow="scanPercent" aria-valuemin="0" aria-valuemax="100">
            <i :style="{ width: `${scanPercent}%` }"></i>
          </div>
          <p v-if="homeError" class="stats-error">
            {{ homeError }}
            <button type="button" @click="loadHomeData">重新加载</button>
          </p>
          <p v-else class="stats-note">
            {{ totalPhotos ? `已入库 ${scannedCount.toLocaleString()} / ${totalPhotos.toLocaleString()} 张（${scanPercent}%）` : "扫描入库后，这里会显示真实的入库进度" }}
          </p>
        </section>
      </div>
    </div>

    <!-- 基本信息修改弹窗（需输入当前密码） -->
    <teleport to="body">
      <transition name="modal">
        <div v-if="profileOpen" class="pm-modal" @click.self="profileOpen = false">
          <div class="pm-dialog" role="dialog" aria-modal="true" :style="pmStyle">
            <div class="pm-dialog-head">
              <h3 :style="{ color: theme.textColor }">基本信息</h3>
              <span class="pm-hint">修改需输入当前密码</span>
            </div>
            <!-- FEAT-045：头像（选图/移除即时生效，无需密码） -->
            <div class="pm-field">
              <label>头像</label>
              <div class="avatar-edit">
                <img
                  v-if="auth.user?.avatar"
                  :key="auth.user.avatar + avatarTs"
                  :src="avatarUrl(auth.user.avatar)"
                  class="avatar-preview"
                  alt=""
                />
                <span v-else class="avatar-preview avatar-ph">👤</span>
                <button class="pm-btn" type="button" @click="chooseAvatar">选择图片</button>
                <button
                  v-if="auth.user?.avatar"
                  class="pm-btn"
                  type="button"
                  @click="removeAvatar"
                >
                  移除头像
                </button>
              </div>
            </div>
            <div class="pm-field">
              <label>用户名</label>
              <input :value="username()" disabled />
            </div>
            <div class="pm-field">
              <label>邮箱</label>
              <input v-model="profileForm.email" type="email" placeholder="用于登录 / 找回密码" />
            </div>
            <div class="pm-field">
              <label>当前密码</label>
              <input v-model="profileForm.current_password" type="password" placeholder="验证身份后才能修改" />
            </div>
            <!--
              FEAT-095：隐藏相册解锁
              与「当前密码」刻意分成两块 —— 前者解锁只读视图，后者是修改资料的凭证，
              混在一处会让人以为解锁也需要改资料。
            -->
            <div class="pm-field pm-field-vault">
              <label>🔒 隐藏相册</label>
              <div v-if="vault.hiddenUnlocked" class="vault-unlocked">
                <span>已解锁，本次会话内「隐藏」相册在相册管理中可见。</span>
                <button class="pm-btn" type="button" @click="lockHiddenAlbum">重新隐藏</button>
              </div>
              <div v-else class="vault-locked">
                <span class="vault-hint">
                  相册管理中存在一个密码保护的「隐藏」相册<template v-if="hiddenPhotoCount > 0">（共 {{ hiddenPhotoCount }} 张）</template>。输入登录密码解锁后即可查看。
                </span>
                <div class="vault-row">
                  <input
                    v-model="vaultPassword"
                    type="password"
                    placeholder="输入登录密码"
                    @keydown.enter.prevent="unlockHiddenAlbum"
                  />
                  <button class="pm-btn pm-btn-primary" type="button" :disabled="vault.unlocking" @click="unlockHiddenAlbum">
                    {{ vault.unlocking ? "校验中…" : "解锁" }}
                  </button>
                </div>
              </div>
              <p v-if="vaultError" class="pm-error">{{ vaultError }}</p>
            </div>
            <p v-if="profileError" class="pm-error">{{ profileError }}</p>
            <p v-if="profileSuccess" class="pm-ok">{{ profileSuccess }}</p>
            <div class="pm-actions">
              <button class="pm-btn" type="button" @click="profileOpen = false">取消</button>
              <button class="pm-btn pm-btn-primary" type="button" @click="submitProfile">保存修改</button>
            </div>
          </div>
        </div>
      </transition>

      <!-- 主题 / 皮肤设置弹窗：2026-12 起由 App.vue 全局渲染（见 ui store），主页不再重复挂 -->
      <SupportDialog v-if="supportOpen" @close="supportOpen = false" />
    </teleport>

  </div>
</template>

<style scoped>
.home-page {
  position: relative;
  min-height: 100vh;
}

/* 主页不再自备封面：背景由 App.vue 全局主题层提供（纯色/渐变/背景图+透明度） */

.home-content {
  position: relative;
  z-index: 2;
  display: flex;
  flex-direction: column;
  /* 比原 1000 略宽：四张卡各自更大、四卡之间也再开一点 */
  max-width: 1040px;
  margin: 0 auto;
  /* 顶部锚定（D1，2026-11-19）：页头离窗口顶恒为 96px，不随窗口高度漂移。
     改前是「整块居中」的思路（靠 module-grid 的 auto 边距），页头 y 在
     1260/1440/1600 下分别是 198/235/283 —— 窗口越大页头越往下掉，
     同一套样式在不同机器上看到的版式不是同一个。锚定后三档视口页头都在 96。
     底部 88px 只做「滚到底时不贴边」的安全垫，不参与定位。 */
  padding: 96px 24px 88px;
  min-height: 100vh;
  /* 显式声明：内容从顶部开始排，剩余空间交给 module-grid 的 margin-bottom 吸收。
     不写也能生效（flex 默认 flex-start），但写下是为了防止以后有人再加
     justify-content:center 把页头又推下去。 */
  justify-content: flex-start;
}

.home-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  /* D1（2026-11-19）：页头与卡片组之间收成固定 44px 的节奏。
     改前是 48，而真正的缝来自 module-grid 的 auto 边距（实测 1440 下页头
     底到卡片顶有 205px）—— 现在那条 auto 边距已经取消，这里才是唯一的缝。 */
  margin-bottom: 44px;
  /* 抬到主内容之上（BUG-2026-0918-005）：user-box 带 backdrop-filter，
     自成层叠上下文；若 header 不抬层，⚙ 下拉菜单会被后面的 module-card
     （同样带 backdrop-filter、且 DOM 在后）盖住，看不见也点不到 */
  position: relative;
  z-index: 20;
  /* BUG-2026-1010-001：窗口收窄时标题把 user-box 顶出视口（退出登录被裁掉）。
     允许换行 + 标题可压缩收缩，user-box 整块换到下一行而不是被挤出屏幕。 */
  flex-wrap: wrap;
}

.header-text {
  text-align: left;
  /* 标题是弹性项里的可变长内容：允许收缩（min-width:0），
     否则它会拒绝收缩并把 user-box 挤出容器（BUG-2026-1010-001） */
  min-width: 0;
  /* 品牌标识的颜色（FEAT-189）：标题/标语的字号与版式在 BrandMark 内部，
     这里只负责下发「坐在什么背景上该用什么色」——
     落在壁纸/渐变之上，用 on-bg 对比色（BUG-2026-0919-004：
     深色模式 + 浅背景时用普通 text 色会被吃掉）。 */
  color: var(--color-on-bg, var(--color-text));
}
/* 标语比主名弱一档：同一个 on-bg 系但取次级色 */
.header-text :deep(.brand-slogan) {
  color: var(--color-on-bg-2, var(--color-text-2));
}

.user-box {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-shrink: 0;
  /* 窗口极窄时：先整块换到下一行（.home-header 的 flex-wrap），
     仍放不下才在药丸内部换行，而不是把子项压成竖排单字/顶出视口 */
  flex-wrap: wrap;
  justify-content: flex-end;
  max-width: 100%;
  padding: 6px 12px;
  /* BUG-2026-1021-001：.glass-card 曾声明 container-type: inline-size（为液态游标亮斑算
     cqw 半径），inline-size 尺寸 containment 会让本元素作为 flex 子项时固有宽度按 0 计算，
     整块只剩左右内边距（实测 24px），头像/用户名/图标/退出登录全部溢出框外。
     M3 已从 .glass-card 删掉 container-type，这里仍显式写回 normal：
     它能保证以后任何人重新加上 containment 时，这颗药丸不会静默塌陷。 */
  container-type: normal;
  /* blur 半径过大（12-16px）会让文字下方的背景"糊一片"，反而发雾。
     改为 6px，仍保留玻璃质感但不再拖累文字。 */
  backdrop-filter: blur(6px);
  -webkit-backdrop-filter: blur(6px);
  border-radius: 999px;
}

/* 液态不再有 :before 图层（M3 把壁厚全部收进 inset 阴影，且 inset 自动跟圆角，
   在小药丸上不需要任何尺寸补偿）。 */

.user-chip {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 4px 6px;
  background: transparent;
  border: none;
  border-radius: 8px;
  cursor: pointer;
  flex-shrink: 0;
  white-space: nowrap;
}

.user-chip:focus-visible,
.icon-btn:focus-visible,
.logout-btn:focus-visible {
  outline: 2px solid color-mix(in srgb, var(--color-primary) 70%, transparent);
  outline-offset: 2px;
}

.avatar {
  /* 2026-12：emoji 兜底换成线性图标；与 26px 的头像图占同一格，避免 chip 高度跳动 */
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: 50%;
  background: color-mix(in srgb, var(--color-text) 10%, transparent);
  color: var(--color-text);
}

/* ⌘K 命令面板入口：图标 + 键帽，窄窗只留图标 */
.home-topbar .cmd-btn {
  width: auto;
  padding: 0 9px;
  gap: 6px;
}
.cmd-kbd {
  padding: 2px 5px;
  border-radius: 5px;
  border: 1px solid color-mix(in srgb, var(--color-text) 18%, transparent);
  font-family: var(--font-mono);
  font-size: 10.5px;
  line-height: 1.2;
  color: var(--color-text-2, var(--color-text));
}
@media (max-width: 760px) {
  .home-topbar .cmd-btn {
    width: 34px;
    padding: 0;
  }
  .cmd-kbd {
    display: none;
  }
}

/* FEAT-045：用户头像（user-chip 圆形小图 + 弹窗预览） */
.avatar-img {
  width: 26px;
  height: 26px;
  border-radius: 50%;
  object-fit: cover;
  display: block;
}
/* FEAT-095：隐藏相册解锁区 */
.pm-field-vault {
  border-top: 1px solid color-mix(in srgb, currentColor 14%, transparent);
  padding-top: 12px;
}
.vault-hint {
  display: block;
  font-size: 12px;
  opacity: 0.72;
  line-height: 1.6;
  margin-bottom: 8px;
}
.vault-row {
  display: flex;
  gap: 8px;
  align-items: center;
}
.vault-row input {
  flex: 1;
  min-width: 0;
}
.vault-unlocked {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 12.5px;
  line-height: 1.6;
}

.avatar-edit {
  display: flex;
  align-items: center;
  gap: 10px;
}
.avatar-preview {
  width: 64px;
  height: 64px;
  border-radius: 50%;
  object-fit: cover;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(127, 127, 127, 0.12);
}
.avatar-ph {
  font-size: 26px;
}

.user-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--color-text);
  /* 用户名永远单行：空间不足时整块换行，不逐字竖排 */
  white-space: nowrap;
}

.icon-btn {
  width: 36px;
  height: 36px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 16px;
  background: transparent;
  border: none;
  border-radius: 9px;
  cursor: pointer;
  transition: background var(--dur-2);
  color: var(--color-text);
}

.icon-btn:hover {
  background: rgba(120, 120, 130, 0.18);
}

/* 设置下拉菜单（⚙）：菜单锚定 user-box，遮罩负责点击外部关闭 */
.settings-wrap {
  position: relative;
  display: inline-flex;
}

/* 遮罩在模板里渲染于 header 之外（那里没有 backdrop-filter 祖先，
   position:fixed 才真正按视口铺满）；z-index 8 = 卡片(0) 之上、header(20) 之下 */
.settings-mask {
  position: fixed;
  inset: 0;
  z-index: 8;
}

.settings-menu {
  position: absolute;
  top: calc(100% + 8px);
  right: 0;
  z-index: 901;
  min-width: 220px;
  /* 菜单的定位祖先只有 .settings-wrap（就 ⚙ 按钮那么宽），绝对定位元素的
     shrink-to-fit 会被这个「可用宽度」夹住 —— 副标题因此被迫折行，
     中文从词中间断开（"…不解锁任 / 何功能"）。
     改用 width:max-content 让菜单按内容本身定宽，文字不再被迫断行；
     max-width 兜底窄屏，左侧超出时由 max-width 收口而不是溢出视口。 */
  width: max-content;
  max-width: min(320px, calc(100vw - 32px));
  padding: 6px;
  border-radius: 12px;
  box-shadow: 0 14px 40px rgba(0, 0, 0, 0.28);
  /* 弹出方向锚定右上角：菜单从 ⚙ 按钮下方展开，缩放/位移的变换原点跟按钮同侧，
     避免菜单在展开时"从左往右生长"造成的错位感。 */
  transform-origin: top right;
}

.settings-item {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 9px 10px;
  text-align: left;
  background: transparent;
  border: none;
  border-radius: 9px;
  cursor: pointer;
  transition: background var(--dur-2);
}

.settings-item:hover {
  background: var(--pm-btn-hover);
}

.settings-item:focus-visible {
  outline: 2px solid var(--color-primary);
  outline-offset: -2px;
}

.settings-item-icon {
  /* 2026-12：emoji 换成线性图标后不再有基线偏移，改为居中对齐 + 统一尺寸 */
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  line-height: 1;
  color: var(--pm-label);
}

.settings-item-text {
  min-width: 0;
}

.settings-item b {
  display: block;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--pm-text);
}

.settings-item i {
  display: block;
  font-style: normal;
  font-size: 11.5px;
  color: var(--pm-hint);
  margin-top: 1px;
}

/* 分组分隔线：独立 1px 元素（见模板注释）。
   独立于按钮的 border-top —— 后者会被 border-radius 沿圆角切断，两端向下拐出
   短竖边，视觉上读作"小板块"而非一条分隔线。
   左右各留 10px 内缩：线不顶到菜单圆角边框，与上方条目文字左缘对齐；
   上下留白对称（5px），避免"上挤下松"的不平滑感。 */
.settings-sep {
  display: block;
  height: 1px;
  margin: 5px 10px;
  background: var(--pm-soft-border);
}

/* 菜单弹出/收起动效：轻量位移+淡入，时长用 --dur-2（与 hover 同档，不拖沓）。 */
.menu-pop-enter-active,
.menu-pop-leave-active {
  transition: opacity var(--dur-2) var(--ease-out), transform var(--dur-2) var(--ease-out);
}
.menu-pop-enter-from,
.menu-pop-leave-to {
  opacity: 0;
  transform: translateY(-6px) scale(0.98);
}

/* 菜单里的「发现新版本」小圆点（FEAT-212）：只做存在感提示，不占独立一行；
   用基线对齐贴在标题文字右侧，字号改变时不会浮起来。 */
.update-dot {
  display: inline-block;
  width: 6px;
  height: 6px;
  margin-left: 6px;
  border-radius: 50%;
  background: var(--color-primary);
  vertical-align: baseline;
}

/* 版本与更新状态（FEAT-212）：左下角常显。
   层级 6 = 卡片(2) 之上、设置菜单遮罩(8) 之下 —— 菜单打开时被遮罩盖住，不会浮在菜单上。
   令牌说明：--pm-* 一组（--pm-btn-bg / --pm-input-bg / --pm-soft-border / --pm-hint / --pm-text）
   只由 theme.dialogVarStyle 内联下发到弹窗根节点，继承不到这里（根节点只挂了 --card-shadow），
   直接写会解析失败 —— 描边与底色整条声明被丢弃，胶囊会变成透明无框。
   因此改用 :root + theme-dark 都有定义的全局令牌，语义一一对应：
   --pm-hint -> --color-text-2、--pm-text -> --color-text、--pm-btn-bg -> --color-neutral-soft、
   --pm-input-bg -> --color-soft-accent（原本就是「选中/高亮软底」的语义）、--pm-soft-border -> --color-border。 */
.home-version {
  position: fixed;
  left: 18px;
  bottom: 14px;
  z-index: 6;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  max-width: calc(100vw - 36px);
  padding: 5px 10px;
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--color-text-2);
  background: var(--color-neutral-soft);
  border: 1px solid var(--color-border);
  border-radius: 999px;
  cursor: pointer;
  font-variant-numeric: tabular-nums;
  transition: color var(--dur-2), border-color var(--dur-2), background var(--dur-2);
}
.home-version:hover,
.home-version:focus-visible {
  color: var(--color-text);
  border-color: var(--color-primary);
}
.home-version:focus-visible {
  outline: 2px solid var(--color-primary);
  outline-offset: 2px;
}
.hv-num {
  font-weight: 600;
  color: var(--color-text);
}
.hv-state {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.hv-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--color-ok-text);
  flex: 0 0 auto;
}
/* 有更新：整块换主题强调色 + 圆点变强调色，扫一眼就能分辨 */
.home-version.has-update {
  color: var(--color-text);
  border-color: var(--color-primary);
  background: var(--color-soft-accent);
}
.home-version.has-update .hv-dot {
  background: var(--color-primary);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--color-primary) 22%, transparent);
}
/* 窄屏：只留版本号与圆点，把「有新版本 vX」文字藏掉（仍可点开弹窗看详情） */
@media (max-width: 560px) {
  .hv-state {
    display: none;
  }
}

.logout-btn {
  height: 32px;
  padding: 0 14px;
  font-size: 13px;
  font-weight: 500;
  color: var(--color-text);
  background: rgba(120, 120, 130, 0.12);
  border: 1px solid rgba(120, 120, 130, 0.22);
  border-radius: 8px;
  cursor: pointer;
  transition: background var(--dur-2), border-color var(--dur-2);
  /* BUG-2026-1010-001：窗口非全屏时 header 变窄，本按钮是 user-box 里
     唯一可压缩的项，被挤成竖排单字（「退/出/登/录」）并溢出视口。
     flex-shrink:0 保住自身宽度，nowrap 禁止换行。 */
  flex-shrink: 0;
  white-space: nowrap;
}

.logout-btn:hover {
  background: rgba(255, 80, 80, 0.18);
  border-color: rgba(255, 120, 120, 0.5);
}

.module-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  /* 两行等高：一行里有 2 行描述、另一行只有 1 行时，卡片也不会一大一小 */
  grid-auto-rows: 1fr;
  /* 横竖都再开一些（原 20），四张卡不挤在一起 */
  gap: 28px;
  /* D1（2026-11-19）：原来是 margin-top/bottom: auto —— 四卡在"剩余空间"里
     垂直居中，于是页头与卡片之间的缝随窗口高度一起变大（1260 下 126px、
     1600 下 175px），页头永远孤零零吊在顶上。
     现在顶部方向归零（紧跟页头的 44px 缝），剩余空间全部由 bottom:auto 吸收 ——
     窗口变高时多出来的白留在卡片下方，页头与卡片的相对关系不动。 */
  margin-top: 0;
  margin-bottom: auto;
}

.module-card {
  display: flex;
  align-items: center;
  gap: 16px;
  /* 四张卡统一的最小框高：描述行数不同也不会让某张卡变矮 */
  min-height: 120px;
  padding: 22px 20px;
  /* 玻璃材质（模糊/高光/阴影）由 :style="cardStyle" 下发，不再写死 blur */
  border-radius: var(--radius-card);
  transition: transform var(--dur-2) cubic-bezier(0.2, 0.7, 0.2, 1), box-shadow var(--dur-2),
    border-color var(--dur-2), background var(--dur-2);
  cursor: pointer;
  text-align: left;
}

.module-card:focus-visible {
  outline: 2px solid color-mix(in srgb, var(--color-primary) 70%, transparent);
  outline-offset: 3px;
}

.module-card:hover {
  box-shadow: var(--card-shadow);
  /* 素化 C8：原来写死蓝描边 rgba(140,180,255,.45) —— 在粉绿背景上是**第三套色相**
     （金强调 + 粉/绿背景 + 蓝描边）。改用中性描边 + 一点强调色，
     悬停态的"被选中"感交给阴影与位移承担，不靠描边换色。 */
  border-color: color-mix(in srgb, var(--color-primary) 38%, var(--color-border));
}

.module-ready:hover {
  transform: translateY(-2px);
}

.module-pending {
  opacity: 0.62;
  cursor: not-allowed;
}

.module-pending:hover {
  transform: none;
}

.module-icon {
  width: 46px;
  height: 46px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  border-radius: 12px;
  /* 中性玻璃图标槽：让四枚 emoji 从「浮在卡上的贴纸」变成卡内对齐的图标单元 */
  background: color-mix(in srgb, var(--color-text) 8%, transparent);
  border: 1px solid color-mix(in srgb, var(--color-text) 12%, transparent);
  box-shadow: inset 0 1px 0 color-mix(in srgb, #fff 14%, transparent);
}

.module-emoji {
  font-size: 26px;
  line-height: 1;
  /* C11：emoji 保留（用户决定），但把四个高饱和色块统一降浓。
     📁黄 / 🔍蓝红 / 🎨彩虹 / 🧠粉 —— 四个色相是整屏最跳的元素，
     saturate(.72) + 一点点提亮让它们退回「素色卡面上的图标」，
     而不是「贴在卡面上的贴纸」。比换成 SVG 更划算：不引依赖、不改模板、
     也不必重画四枚图标（重画还要保证三端一致，而 emoji 反而三端都"认识"）。 */
  filter: saturate(0.72) brightness(1.04) drop-shadow(0 2px 6px rgba(0, 0, 0, 0.3));
}

.module-body {
  flex: 1;
}

.module-title {
  margin: 0 0 5px;
  font-size: 18px;
  font-weight: 600;
  letter-spacing: 0;
  color: var(--color-text);
}

.module-desc {
  margin: 0;
  max-width: 44ch;
  font-size: 13px;
  line-height: 1.55;
  color: var(--color-text-2);
  /* 预留两行描述的高度：一行/两行描述的卡，标题、图标、箭头都落在同一基线 */
  min-height: 40px;
}

.pending-badge {
  display: inline-block;
  margin-left: 8px;
  padding: 1px 8px;
  font-size: 11px;
  font-weight: 600;
  border-radius: 10px;
  vertical-align: middle;
}

.module-arrow {
  margin-left: auto;
  font-size: 13px;
  flex-shrink: 0;
  white-space: nowrap;
  /* 链接色 + 加重：灰色箭头在深绿玻璃上存在感太弱，行动入口应该一眼可见 */
  color: var(--color-link);
  font-weight: 600;
  letter-spacing: 0.02em;
}

@media (max-width: 640px) {
  .module-grid {
    grid-template-columns: 1fr;
  }
  .home-content {
    /* 窄窗（手机竖屏）：96px 的锚定间距在短屏上会把四卡挤出首屏，
       收到 72 仍保留「页头不贴顶」的读数 */
    padding: 72px 16px 48px;
  }
  .home-header {
    flex-direction: column;
    align-items: flex-start;
    gap: 16px;
  }
}
</style>

<style scoped>
/* ===== LumaPerch v3 工作空间视觉：结构对齐参考稿，色彩与材质接项目令牌 ===== */
.home-page {
  isolation: isolate;
  min-height: 100vh;
}
.home-page::before {
  content: "";
  position: fixed;
  inset: 0;
  z-index: 0;
  pointer-events: none;
  background-image:
    radial-gradient(ellipse at 10% 0%, color-mix(in srgb, var(--color-primary) 13%, transparent), transparent 40%),
    radial-gradient(ellipse at 92% 100%, color-mix(in srgb, var(--color-primary) 8%, transparent), transparent 36%);
}

.home-topbar {
  position: sticky;
  top: 0;
  z-index: 20;
  display: flex;
  align-items: center;
  height: 68px;
  padding: 0 34px;
  border-bottom: 1px solid var(--rule);
  background-color: color-mix(in srgb, var(--glass-bg, var(--color-surface)) 84%, transparent);
  -webkit-backdrop-filter: blur(16px);
  backdrop-filter: blur(16px);
}
.home-topbar-inner {
  display: flex;
  align-items: center;
  gap: 20px;
  width: 100%;
  max-width: 1420px;
  margin: 0 auto;
}
.home-topbar .header-text {
  flex: none;
  color: var(--fg, var(--color-text));
}
.home-topbar .header-text :deep(.brand-cn) {
  font-size: 22px;
  letter-spacing: 0.01em;
}
.home-topbar .header-text :deep(.brand-en) {
  font-size: 11px;
  letter-spacing: 0.13em;
  opacity: 0.62;
}
.topbar-crumb {
  flex: 1;
  min-width: 0;
  font-size: 12px;
  color: var(--fg-2, var(--color-text-2));
}
.home-topbar .user-box {
  flex-shrink: 0;
  flex-wrap: nowrap;
  gap: 6px;
  min-height: 44px;
  padding: 4px 6px 4px 8px;
  border-radius: 999px;
  container-type: normal;
}
.home-topbar .icon-btn {
  width: 34px;
  height: 34px;
  border-radius: 10px;
  font-size: 15px;
}
.home-topbar .user-chip {
  min-height: 34px;
  padding: 2px 7px 2px 3px;
  border-radius: 999px;
}
.home-topbar .logout-btn {
  height: 32px;
  padding: 0 12px;
  border-radius: 9px;
  font-size: 12px;
}

.home-content {
  position: relative;
  z-index: 1;
  display: block;
  width: 100%;
  max-width: 1420px;
  min-height: auto;
  margin: 0 auto;
  padding: 26px 34px 92px;
}

.home-hero {
  position: relative;
  display: flex;
  align-items: flex-end;
  min-height: 286px;
  padding: 34px 36px;
  overflow: hidden;
  border-radius: 26px;
  color: #fff;
  background-color: #27314b;
  background-image: linear-gradient(125deg, #1e2942, #495d8f);
  box-shadow: 0 20px 50px rgba(22, 31, 54, 0.14);
}
.hero-bg {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  object-position: center 44%;
}
.hero-scrim {
  position: absolute;
  inset: 0;
  background-image:
    linear-gradient(90deg, rgba(10, 16, 31, 0.86) 0%, rgba(10, 16, 31, 0.52) 44%, rgba(10, 16, 31, 0.1) 100%),
    linear-gradient(0deg, rgba(8, 13, 25, 0.58), transparent 62%);
}
.hero-copy {
  position: relative;
  z-index: 1;
  max-width: 590px;
}
.hero-copy h1 {
  margin: 0 0 12px;
  font-size: 38px;
  line-height: 1.16;
  font-weight: 700;
  letter-spacing: -0.025em;
  color: #fff;
  text-wrap: balance;
}
.hero-copy p {
  max-width: 520px;
  margin: 0 0 22px;
  font-size: 13.5px;
  line-height: 1.65;
  color: rgba(255, 255, 255, 0.86);
}
.hero-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
}
.hero-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 9px;
  min-height: 42px;
  padding: 0 16px;
  border-radius: 11px;
  font-size: 13px;
  font-weight: 650;
  cursor: pointer;
  transition: transform var(--dur-2) var(--ease-out), background-color var(--dur-2) var(--ease-out);
}
.hero-btn.primary {
  border: 1px solid transparent;
  background-color: var(--color-primary);
  color: var(--color-on-primary, #fff);
  box-shadow: 0 8px 22px rgba(10, 16, 31, 0.22);
}
.hero-btn.ghost {
  border: 1px solid rgba(255, 255, 255, 0.3);
  background-color: rgba(255, 255, 255, 0.14);
  color: #fff;
  -webkit-backdrop-filter: blur(8px);
  backdrop-filter: blur(8px);
}
.hero-btn:hover {
  transform: translateY(-1px);
}
.hero-btn:active {
  transform: translateY(0);
}
.hero-btn:focus-visible,
.panel-action:focus-visible,
.recent-photo:focus-visible {
  outline: 2px solid #fff;
  outline-offset: 3px;
}

.section-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 16px;
  margin: 22px 0 12px;
  padding: 10px 14px;
  border: 1px solid var(--glass-border, var(--rule));
  border-radius: 14px;
  background-color: var(--glass-bg, var(--color-surface));
  -webkit-backdrop-filter: blur(14px);
  backdrop-filter: blur(14px);
}
.section-head h2 {
  margin: 0;
  font-size: 18px;
  line-height: 1.3;
  font-weight: 650;
  letter-spacing: -0.015em;
  color: var(--color-text, var(--fg));
}
.section-head p {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--color-text-2, var(--color-text));
}
.section-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: none;
}
.workspace-pill,
.stats-status {
  flex: none;
  padding: 4px 9px;
  border-radius: 999px;
  font-size: 10.5px;
  color: var(--color-link, var(--c-accent));
  background-color: color-mix(in srgb, var(--color-primary) 11%, transparent);
}
.home-page .home-version {
  position: static;
  left: auto;
  bottom: auto;
  z-index: auto;
  min-height: 26px;
  padding: 3px 9px;
  background-color: color-mix(in srgb, var(--color-primary) 10%, transparent);
}
.home-page .home-version:hover {
  background-color: color-mix(in srgb, var(--color-primary) 16%, transparent);
}

.module-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  grid-auto-rows: auto;
  gap: 15px;
  margin: 0;
}
.module-card {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  justify-content: flex-start;
  gap: 0;
  min-height: 190px;
  padding: 19px;
  border-radius: 20px;
  text-align: left;
  transition:
    transform var(--dur-2) var(--ease-out),
    box-shadow var(--dur-2) var(--ease-out),
    border-color var(--dur-2) var(--ease-out);
}
.module-ready:hover {
  transform: translateY(-4px);
}
.module-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
}
.module-card .module-icon {
  display: grid;
  place-items: center;
  width: 43px;
  height: 43px;
  border: 0;
  border-radius: 13px;
  box-shadow: none;
  color: var(--color-link, var(--c-accent));
  background-color: color-mix(in srgb, var(--color-primary) 12%, transparent);
}
.module-count {
  padding: 3px 8px;
  border-radius: 999px;
  font-size: 10px;
  color: var(--color-text-2, var(--color-text));
  background-color: var(--color-surface-2, var(--glass-bg));
  white-space: nowrap;
}
.module-card .module-body {
  flex: 1;
  width: 100%;
  margin-top: 15px;
}
.module-card .module-title {
  margin: 0 0 5px;
  font-size: 16px;
  font-weight: 650;
  letter-spacing: -0.01em;
  color: var(--color-text);
}
.module-card .module-desc {
  min-height: 36px;
  margin: 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--color-text-2);
}
.module-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  width: 100%;
  margin-top: auto;
  padding-top: 14px;
  font-size: 12px;
  font-weight: 650;
  color: var(--color-link, var(--c-accent));
}

.home-bottom {
  display: grid;
  grid-template-columns: minmax(0, 1.35fr) minmax(0, 0.65fr);
  gap: 16px;
  margin-top: 16px;
}
.home-surface {
  min-width: 0;
  padding: 18px;
  border-radius: 20px;
}
.panel-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 13px;
}
.panel-title h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 650;
  color: var(--color-text);
}
.panel-title p {
  margin: 3px 0 0;
  font-size: 11px;
  color: var(--color-text-2);
}
.panel-action {
  flex: none;
  min-height: 30px;
  padding: 0 10px;
  border: 0;
  border-radius: 9px;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--color-link, var(--c-accent));
  background-color: color-mix(in srgb, var(--color-primary) 11%, transparent);
  cursor: pointer;
}
.panel-action:hover {
  background-color: color-mix(in srgb, var(--color-primary) 18%, transparent);
}
.recent-strip {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 9px;
}
.recent-photo {
  position: relative;
  height: 102px;
  padding: 0;
  overflow: hidden;
  border: 0;
  border-radius: 12px;
  background-color: rgba(120, 128, 150, 0.15);
  cursor: pointer;
  box-shadow: var(--cover-inset);
}
.recent-photo img,
.recent-placeholder {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  transition: transform var(--dur-3) var(--ease-out);
}
.recent-photo:hover img {
  transform: scale(1.04);
}
.recent-placeholder {
  display: grid;
  place-items: center;
  color: var(--color-text-2);
}
.recent-photo::after {
  content: "";
  position: absolute;
  inset: 32% 0 0;
  background-image: linear-gradient(transparent, rgba(8, 12, 24, 0.88));
  pointer-events: none;
}
.recent-caption {
  position: absolute;
  left: 8px;
  right: 7px;
  bottom: 7px;
  z-index: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 10px;
  text-align: left;
  color: #fff;
}
.recent-skeleton {
  height: 102px;
  border-radius: 12px;
  background-color: var(--hover);
  animation: homePulse 1.3s ease-in-out infinite alternate;
}
@keyframes homePulse {
  from { opacity: 0.5; }
  to { opacity: 1; }
}
.recent-empty {
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: 102px;
  padding: 12px 14px;
  border: 1px dashed var(--rule);
  border-radius: 13px;
  color: var(--color-text-2);
}
.recent-empty > div {
  flex: 1;
  min-width: 0;
}
.recent-empty strong {
  display: block;
  font-size: 12.5px;
  color: var(--color-text);
}
.recent-empty p {
  margin: 4px 0 0;
  font-size: 11px;
  line-height: 1.5;
}

.stats-inline {
  display: flex;
  align-items: flex-start;
  gap: 28px;
  margin-top: 8px;
}
.stats-inline strong {
  display: block;
  font-size: 23px;
  line-height: 1.2;
  font-weight: 700;
  letter-spacing: -0.02em;
  font-variant-numeric: tabular-nums;
  color: var(--color-text);
}
.stats-inline small {
  display: block;
  margin-top: 4px;
  font-size: 11px;
  color: var(--color-text-2);
}
.stats-progress {
  height: 7px;
  margin-top: 18px;
  overflow: hidden;
  border-radius: 999px;
  background-color: var(--hover);
}
.stats-progress i {
  display: block;
  height: 100%;
  border-radius: inherit;
  background-color: var(--color-primary);
  transform-origin: left center;
}
.stats-note,
.stats-error {
  margin: 10px 0 0;
  font-size: 10.5px;
  line-height: 1.5;
  color: var(--color-text-2);
}
.stats-error button {
  margin-left: 8px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--color-primary);
  font-size: inherit;
  cursor: pointer;
  text-decoration: underline;
  text-underline-offset: 3px;
}

@media (max-width: 1180px) {
  .module-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .home-bottom {
    grid-template-columns: 1fr;
  }
}
@media (max-width: 820px) {
  .home-topbar {
    height: auto;
    min-height: 68px;
    padding: 10px 16px;
  }
  .topbar-crumb {
    display: none;
  }
  .home-topbar .user-box {
    margin-left: auto;
    flex-wrap: wrap;
    justify-content: flex-end;
  }
  .home-content {
    padding: 18px 16px 88px;
  }
  .home-hero {
    min-height: 268px;
    padding: 24px 22px;
    border-radius: 22px;
  }
  .hero-copy h1 {
    font-size: 31px;
  }
  .module-card .module-desc {
    min-height: 0;
  }
}
@media (max-width: 600px) {
  .home-topbar .header-text :deep(.brand-en) {
    display: none;
  }
  .home-topbar .user-name {
    max-width: 86px;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .module-grid {
    grid-template-columns: 1fr;
  }
  .recent-strip {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
  .recent-photo:nth-child(n + 4),
  .recent-skeleton:nth-child(n + 4) {
    display: none;
  }
  .recent-empty {
    flex-wrap: wrap;
  }
  .stats-inline {
    justify-content: space-between;
    gap: 12px;
  }
}
@media (prefers-reduced-motion: reduce) {
  .module-card,
  .hero-btn,
  .recent-photo img,
  .stats-progress i {
    transition: none;
  }
  .recent-skeleton {
    animation: none;
  }
}
</style>

<style>
/* 浅色液态/磨砂顶光下，链接色向深墨压一档以保证 ≥4.5:1（限定 .home-page 作用域） */
body:not(.theme-dark) .home-page .workspace-pill,
body:not(.theme-dark) .home-page .module-foot {
  color: color-mix(in srgb, var(--color-link, var(--c-accent)) 78%, #000);
}
</style>
