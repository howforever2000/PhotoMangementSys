import { createRouter, createWebHistory } from "vue-router";
import Home from "../views/Home.vue";
import AlbumList from "../views/AlbumList.vue";
import Login from "../views/Login.vue";
import Register from "../views/Register.vue";
import ForgotPassword from "../views/ForgotPassword.vue";
import { useAuthStore } from "../stores/auth";
import { notify } from "../composables/useNotify";
import {
  CHUNK_LOAD_MESSAGE,
  isChunkLoadError,
  savePendingNav,
  shouldAutoReload,
  takePendingNav,
} from "../utils/routeLoadError";

/**
 * 路由配置 —— 对应需求 §5.1 页面层级
 *
 * App
 * ├── /login           登录页（无需登录）
 * ├── /register        注册页（无需登录）
 * ├── /forgot-password 忘记密码页（无需登录）
 * ├── /home      主页（功能板块导航）
 * │   └── /albums    相册列表页（相册管理板块）
 * │        └── /album/:id  相册详情页
 *
 * 多用户登录守卫：除登录/注册/忘记密码外，其余页面均需登录后才能访问，
 * 未登录跳转 /login 并携带 redirect 参数，登录后回跳。
 */
const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: "/",
      redirect: "/home",
    },
    {
      path: "/login",
      name: "login",
      component: Login,
      meta: { public: true },
    },
    {
      path: "/register",
      name: "register",
      component: Register,
      meta: { public: true },
    },
    {
      path: "/forgot-password",
      name: "forgot-password",
      component: ForgotPassword,
      meta: { public: true },
    },
    {
      path: "/home",
      name: "home",
      component: Home,
    },
    {
      path: "/albums",
      name: "album-list",
      component: AlbumList,
    },
    {
      // 图片扫描板块 Hub（FEAT-038）：模仿智慧相册，
      // 包含「全局照片扫描入库」子功能（默认 tab）与「扫描测试工具」子页面
      path: "/scan",
      name: "scan-hub",
      component: () => import("../views/ScanHub.vue"),
    },
    {
      // 扫描测试工具子页面（按时间/地点组织移动，原 TestScan 独立功能）
      // FEAT-051：对外名称为「相册扫描分组工具」（路由 path/name 保持不变，避免破坏引用）
      path: "/scan/test",
      name: "test-scan",
      component: () => import("../views/TestScan.vue"),
    },
    {
      // 智慧相册：人脸/人物识别结果总览（FEAT-030）
      path: "/smart",
      name: "smart-album",
      component: () => import("../views/SmartAlbum.vue"),
    },
    {
      // 跨相册照片时间线（FEAT-033）
      path: "/timeline",
      name: "timeline",
      component: () => import("../views/Timeline.vue"),
    },
    {
      // 回忆页 —— 百度网盘智能相册风格（故事海报 + 月度/年度回顾）
      path: "/memories",
      name: "memories",
      component: () => import("../views/Memories.vue"),
    },
    {
      // 通用照片集合全页（FEAT-201）：概览「那年今日」按天 /「最近导入」直达；
      // 共享 PhotoCollectionPage（FEAT-200 同款分页热加载）
      path: "/collection",
      name: "photo-collection",
      component: () => import("../views/CollectionView.vue"),
    },
    {
      // 智能搜索（FEAT-034）
      path: "/search",
      name: "smart-search",
      component: () => import("../views/SmartSearch.vue"),
    },
    {
      // 懒加载详情页
      path: "/album/:id",
      name: "album-detail",
      component: () => import("../views/AlbumDetail.vue"),
    },
    {
      // 创意工坊（FEAT-063 → FEAT-150）：图像加工工具台
      // 调色 / 胶片 / 人像 / 画质增强 / 主题手账；旧调色台已整体下线
      path: "/workshop",
      name: "workshop",
      component: () => import("../views/Workshop.vue"),
    },
    {
      // 工作台（独立视图）：从创意工坊「工作台」进入的批量修图空间
      // 两页按新定位互补（FEAT-168 / FEAT-197）：单张一键出片 vs 工作台（三条路线 + 群图批量出片），共用 RecipePicker
      // 路由名保持 ai-workbench 不变（书签 / 深链兼容），只是页面标题统一叫「工作台」
      path: "/workshop/workbench",
      name: "ai-workbench",
      component: () => import("../views/AiWorkbench.vue"),
    },
  ],
});

/**
 * 懒加载路由取不到 chunk 时的兜底（BUG：扫描分组工具点不进去）
 *
 * `/scan/test`（扫描分组工具）是独立的按需 chunk，而其余扫描分区都在 ScanHub
 * 同一份 chunk 里。dev server 重启 / 前端资源更新后，旧页面手上的 chunk 名已失效，
 * 点它只会 reject —— 而调用处本来就用 `.catch(() => {})` 吞掉错误，
 * 表现为「能 hover、点了完全没反应」。
 *
 * 这里把这类错误从「静默失败」变成「可执行」：
 *   · 首次失败 → 记下目标路径并整页重载，重载后由 `router.afterEach` 前的守卫
 *     把用户送回原目标（只重载不补跳等于「闪一下还是打不开」）；
 *   · 60s 内再次失败 → 不再重载（防死循环），给常驻提示。
 */
router.onError((err, to) => {
  if (!isChunkLoadError(err)) {
    console.error("[router] 导航失败", err, to?.fullPath);
    return;
  }
  console.error("[router] 页面组件加载失败", err, to?.fullPath);
  if (shouldAutoReload()) {
    savePendingNav(to?.fullPath ?? "");
    window.location.reload();
    return;
  }
  try {
    notify.error("页面没能加载", CHUNK_LOAD_MESSAGE, 12000);
  } catch {
    /* Pinia 尚未就绪（极早期错误）：console 已记录，不再二次抛错 */
  }
});

/**
 * 重载后的补跳：上次没打开的目标，这一次替用户打开
 *
 * 挂在登录守卫**之前**的初始导航上（`router.isReady()` 之后执行一次），
 * 避免与首屏渲染抢路由；失败只记日志 —— 补跳是补偿，不是主流程。
 */
router.isReady().then(() => {
  const target = takePendingNav(router.currentRoute.value.fullPath);
  if (!target) return;
  router.replace(target).catch((e) => {
    console.warn("[router] 补跳失败", target, e);
  });
});

/** 登录守卫：未登录访问受保护页面 → 跳转登录页；已登录访问登录页 → 跳转主页 */
router.beforeEach(async (to) => {
  const auth = useAuthStore();
  if (!auth.checked) {
    await auth.checkSession();
  }
  if (to.meta.public) {
    // 已登录用户再访问登录页 → 直接进主页
    if (auth.user && to.name === "login") {
      return { path: "/home" };
    }
    return true;
  }
  if (!auth.user) {
    return {
      path: "/login",
      query: { redirect: to.fullPath },
    };
  }
  return true;
});

export default router;
