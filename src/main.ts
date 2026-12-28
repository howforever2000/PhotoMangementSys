import { createApp } from "vue";
import { createPinia } from "pinia";
import { getCurrentWindow } from "@tauri-apps/api/window";
/* FEAT-103 P0：设计令牌必须最先加载 —— main.css 里的组件规则与各页面的
   scoped 样式都可能引用 --fs-* / --sp-* / --dur-* ；放在 main.css 之后会让
   首帧拿不到值（令牌是 CSS 变量，解析顺序不影响生效，但可读性与覆盖关系要清晰）。
   tokens.css 只新增命名空间、不改任何现有变量，所以引入它本身视觉零变化。 */
import "./assets/tokens.css";
import "./assets/widget.css"; /* FEAT-110：Widget 仪表墙（--w-* / .ui-widget*，智慧相册概览专用） */
import "./assets/main.css";
import "./assets/pm-dialog.css"; /* FEAT-086：共享弹窗样式（.pm-*） */
import "./assets/auth.css"; /* FEAT-093：三张鉴权页共用样式（.auth-*） */
/* 2026-12 界面精修层：原生控件主题化 + 键盘焦点环 + 选区。必须在 main.css /
   pm-dialog.css 之后引入 —— 它只补缺（组件自己的规则特异性更高），顺序反了会被兜底盖掉。 */
import "./assets/polish.css";
/* FEAT-243：珍珠玻璃页面级设计层。全部规则作用域化在 `.pg` 之下（令牌 / 材质 /
   控件 / 仪器语法都带前缀），未加 `.pg` 的页面完全不受影响 —— 相册详情页
   （AlbumDetail）是第一个消费方，外壳、左栏与读数带都从这里取令牌。 */
import "./assets/pearl-glass.css";
/* FEAT-252：v-glass —— 材质统一钩子（.m-glass）。新组件写 v-glass 即自动获得当前材质，
   组件侧不写 CSS；材质档位本身由 src/theme/materials.ts 注册表声明。 */
import { installGlassDirective } from "./directives/glass.ts";

/**
 * 多窗口入口：Rust 侧创建的副窗口加载同一份 index.html，这里按窗口 label 分流：
 *   - "dev-logs" → 开发者视角 · 实时日志（LogWindowApp）
 *   - "dev-data" → 开发者视角 · 数据与路径（DataWindowApp）
 *   - "dev-resources" → 开发者视角 · 资源使用情况（ResourceWindowApp，FEAT-178）
 *   - "photo-widget" → 原图查看小组件（PhotoWidgetApp，FEAT-250）
 * 副窗口只挂各自组件 + pinia（主题 store 初始化需要），不装 router
 * ——避开登录守卫把副窗口重定向到 /login。
 */
const winLabel = (() => {
  try {
    return getCurrentWindow().label;
  } catch {
    return "";
  }
})();
const isLogWindow = winLabel === "dev-logs";
const isDataWindow = winLabel === "dev-data";
const isResourceWindow = winLabel === "dev-resources";
/* FEAT-250：右键菜单拉起的原图小窗。与主窗口共用 index.html，靠 label 分流；
   不挂 router / 不初始化数据库相关 store —— 它只显示一张照片。 */
const isPhotoWidget = winLabel === "photo-widget";
const isDevWindow = isLogWindow || isDataWindow || isResourceWindow;

/**
 * 副窗口显式报错（BUG-2026-0910-001 诊断增强）：之前任何加载/执行异常都表现为
 * "纯黑什么都不显示"，无法区分"没数据"和"崩了"。现在把错误直接画到窗口里。
 */
function showFatal(msg: string) {
  const el = document.getElementById("app");
  if (!el) return;
  const name = isLogWindow
    ? "日志窗口"
    : isDataWindow
      ? "数据与路径窗口"
      : isResourceWindow
        ? "资源使用情况窗口"
        : isPhotoWidget
          ? "原图查看窗口"
          : "主窗口";
  const prefix = isDevWindow ? "[开发者视角] " : "";
  el.innerHTML = "";
  const box = document.createElement("pre");
  box.style.cssText =
    "margin:0;padding:16px;color:#ff8585;background:#0c0e14;font:12px/1.6 ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-all;height:100vh;box-sizing:border-box;overflow:auto";
  box.textContent = `${prefix}${name}启动失败：\n\n${msg}`;
  el.appendChild(box);
}

/** 启动期捕获到的最后一条错误（供看门狗诊断文案用） */
let bootError = "";
/** 根组件是否已挂载成功（挂载成功后再出错不再覆盖界面，避免误伤正常业务） */
let mounted = false;

if (isDevWindow || isPhotoWidget) {
  window.addEventListener("error", (e) => showFatal(`${e.message}\n@ ${e.filename}:${e.lineno}`));
  window.addEventListener("unhandledrejection", (e) => showFatal(String(e.reason)));
  // 副窗口固定深色：主题 store 只在主窗口把 theme-dark 挂到 body，
  // 副窗口不会初始化，html/body 会露默认浅色底——渲染滞后时白斑由此而来。
  const dark = "#0c0e14";
  document.documentElement.style.background = dark;
  document.documentElement.style.colorScheme = "dark";
  document.body.style.background = dark;
} else {
  /**
   * 主窗口启动看门狗（BUG-2026-0917-003）：
   * 渲染引擎异常时（WebView2 渲染进程崩溃 / 前端资源加载失败 / 脚本执行出错），
   * 窗口会照常创建但页面永远空白——此前用户只能看到一个"卡死"的白窗口，
   * 得不到任何提示。这里在启动期捕获错误，并在超时未挂载时把诊断信息画到窗口里。
   */
  window.addEventListener("error", (e) => {
    if (mounted) return;
    bootError = `${e.message}\n@ ${e.filename}:${e.lineno}`;
  });
  window.addEventListener("unhandledrejection", (e) => {
    if (mounted) return;
    bootError = String(e.reason);
  });

  const BOOT_TIMEOUT_MS = 10000;
  window.setTimeout(() => {
    if (mounted) return;
    const el = document.getElementById("app");
    if (el && el.childElementCount > 0) return; // 已渲染出内容，不算白屏
    const lines = [
      `页面在 ${BOOT_TIMEOUT_MS / 1000} 秒内没有渲染出任何内容（白屏）。`,
      "",
      "可能原因：",
      "1. WebView2 运行时异常（渲染进程崩溃）—— 检查系统是否安装 / 更新 WebView2 Runtime；",
      "2. 开发模式下前端 dev server 未就绪（默认 http://localhost:1420）；",
      "3. 页面脚本执行出错或资源加载失败。",
      "",
      "可尝试：完全退出应用后重新启动；若持续出现，请查看日志目录下的 app.log。",
    ];
    if (bootError) lines.push("", "最近捕获到的错误：", bootError);
    showFatal(lines.join("\n"));
  }, BOOT_TIMEOUT_MS);
}

/**
 * 按 label 动态拉取根组件（打开慢的来源之一）：原实现虽不挂 router，但 App.vue /
 * router / 全部视图是静态 import——副窗口每次打开都要拉取并执行整套应用模块图
 * （dev 下数百个模块请求）。动态 import 后副窗口只加载自身依赖。
 */
async function bootstrap() {
  try {
    if (isLogWindow) {
      const { default: LogWindowApp } = await import("./dev/LogWindowApp.vue");
      const app = createApp(LogWindowApp);
      app.use(createPinia());
      installGlassDirective(app);
      app.mount("#app");
    } else if (isDataWindow) {
      const { default: DataWindowApp } = await import("./dev/DataWindowApp.vue");
      const app = createApp(DataWindowApp);
      app.use(createPinia());
      installGlassDirective(app);
      app.mount("#app");
    } else if (isResourceWindow) {
      const { default: ResourceWindowApp } = await import("./dev/ResourceWindowApp.vue");
      const app = createApp(ResourceWindowApp);
      app.use(createPinia());
      installGlassDirective(app);
      app.mount("#app");
    } else if (isPhotoWidget) {
      /* FEAT-250：原图查看小组件。仍装 pinia —— PhotoLightbox 内部会建 store；
         但不装 router（它没有路由，也不该被登录守卫接管）。 */
      const { default: PhotoWidgetApp } = await import("./components/PhotoWidgetApp.vue");
      const app = createApp(PhotoWidgetApp);
      app.use(createPinia());
      /* 原图小窗不需要材质切换，但指令注册是全局契约，缺了会让 v-glass 静默失效 */
      installGlassDirective(app);
      app.mount("#app");
    } else {
      const [{ default: App }, { default: router }] = await Promise.all([
        import("./App.vue"),
        import("./router"),
      ]);
      const app = createApp(App);
      app.use(createPinia());
      app.use(router);
      installGlassDirective(app);
      app.mount("#app");
    }
    mounted = true; // 挂载成功——此后启动看门狗不再介入
  } catch (e) {
    // 主窗口挂载失败（模块加载异常 / 渲染崩溃）也要把原因画到窗口里，
    // 而不是留下一个无提示的白窗口（BUG-2026-0917-003）。
    if (!mounted) showFatal(String(e));
    else throw e;
  }
}

void bootstrap();
