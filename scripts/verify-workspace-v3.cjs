/**
 * FEAT-302 主页与模块工作空间侧边栏验收（Playwright + Tauri IPC 桩 + 真实本地图片）
 * 用法：先启动 `npx vite --host 127.0.0.1 --port 1425 --strictPort`，再执行：
 *   node scripts/verify-workspace-v3.cjs http://127.0.0.1:1425
 * 截图输出到已忽略的 .visual/v3-check/，不会污染版本库。
 */
const { chromium } = require("playwright");
const path = require("path");
const fs = require("fs");

const BASE = process.argv[2] || "http://127.0.0.1:1425";
const ROOT = path.resolve(__dirname, "..");
const OUT = path.resolve(ROOT, ".visual", "v3-check");
fs.mkdirSync(OUT, { recursive: true });

const imgPaths = [
  path.join(ROOT, "night_city.jpg"),
  path.join(ROOT, "covers", "login-sunset.jpg"),
  path.join(ROOT, "covers", "login-starfield.jpg"),
  path.join(ROOT, "test_fixture_photos", "IMG_0001_camera.jpg"),
  path.join(ROOT, "test_fixture_photos", "IMG_0005_dark.jpg"),
].map((p) => p.replace(/\\/g, "/"));

const albums = Array.from({ length: 8 }, (_, i) => ({
  id: i + 1,
  name: ["山海与远行", "城市漫游", "日常碎片", "人像练习", "四季光影", "家人朋友", "旅途随拍", "建筑线条"][i],
  path: `D:/Photos/album-${i + 1}`,
  description: "本地相册",
  cover_path: imgPaths[i % imgPaths.length],
  created_at: 1760000000 + i,
  updated_at: 1760000000 + i,
  photo_count: 18 + i * 7,
  animated_count: 0,
  video_count: 0,
  shoot_time: `2026-0${(i % 8) + 1}-12`,
  size_bytes: 1024 * 1024 * (40 + i * 12),
  scanned_photo_count: 14 + i * 6,
  location: ["杭州", "上海", "成都"][i % 3],
  tags: ["风景"],
  kind: "normal",
  folder_id: null,
  folder_path: null,
  manual_sort: i,
}));

const recent = Array.from({ length: 6 }, (_, i) => ({
  path: imgPaths[i % imgPaths.length],
  album_id: (i % albums.length) + 1,
  album_name: albums[i % albums.length].name,
  shoot_time: `2026-12-${String(20 - i).padStart(2, "0")} 15:30:00`,
  location: "杭州",
}));

const overviewStats = {
  total_scanned: 158,
  no_time: 2,
  with_face: 43,
  with_gps: 110,
  year_min: 2022,
  year_max: 2026,
  months: [["2026-12", 28]],
  recent,
  on_this_day: recent[0],
  on_this_day_count: 3,
  indexed: 152,
  stale: 0,
  known: 163,
  semantic_categories: 8,
  model: "stub",
  signature: "stub-v1",
  built_at: Date.now(),
};

const persons = Array.from({ length: 25 }, (_, i) => ({
  id: `P${String(i + 1).padStart(3, "0")}`,
  name: `人物 ${i + 1}`,
  face_count: 8 + i,
  photo_count: 6 + i,
  created_at: "2026-01-01",
}));

const STUB = `
(() => {
  const imgPaths = ${JSON.stringify(imgPaths)};
  const albums = ${JSON.stringify(albums)};
  const overviewStats = ${JSON.stringify(overviewStats)};
  const persons = ${JSON.stringify(persons)};
  let cbSeq = 100;
  window.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: () => {} };
  window.__TAURI_INTERNALS__ = {
    unregisterCallback: () => {},
    metadata: { currentWindow: { label: 'main' }, currentWebview: { label: 'main' } },
    transformCallback: (cb) => { const id = ++cbSeq; window['_' + id] = cb; return id; },
    convertFileSrc: (p) => '/@fs/' + String(p).replace(/\\\\/g, '/'),
    invoke: async (cmd, args = {}) => {
      if (cmd === 'plugin:event|listen') return ++cbSeq;
      if (cmd.startsWith('plugin:event|')) return null;
      switch (cmd) {
        case 'get_current_user': return window.__SIGNED_OUT__ ? null : { id: 1, username: 'hao', email: 'hao@example.com', avatar_path: null, created_at: '2026-01-01T00:00:00+08:00' };
        case 'logout': return null;
        case 'get_albums': case 'list_albums': return albums;
        case 'overview_stats': return overviewStats;
        case 'list_persons': return persons;
        case 'get_person_avatars_bulk': case 'get_person_covers_bulk': return (args.pids || []).map(() => null);
        case 'list_person_photos': return [];
        case 'get_person_photos': return [];
        case 'get_photo_thumbs': return (args.paths || []).map((p) => [p, p]);
        case 'workbench_thumb': return args.path || imgPaths[0];
        case 'list_photo_locations': case 'list_categories': case 'list_timeline': case 'list_recently_deleted': return [];
        case 'category_index_stats': return { total: 0, indexed: 0, pending: 0, categories: 0 };
        case 'timeline_index': return { months: [], total: 0, no_time: 0, no_location: 0 };
        case 'timeline_month': case 'timeline_day': case 'timeline_year': case 'timeline_recent': return [];
        case 'scan_library_totals': return { rows: 163, paths: 163, duplicate_rows: 0 };
        case 'semantic_status': return { ready: true, code: 'ok', message: '', backoff_remaining_ms: 0 };
        case 'update_state': return { current: '5.7.0', info: null, download: null };
        case 'get_scan_job': return { status: 'idle', phase: null, dir: '', recursive: false, threads: 4, progress: null, photo_count: 0, place_count: 0, photos_ready: false, organize: null, error: '', started_at: 0, finished_at: 0 };
        case 'get_scan_job_photos': case 'scan_test_photos': return [];
        case 'scan_test_job_status': return { running: false };
        case 'list_model_downloads': return [];
        case 'get_scan_perf': return { threads: 4, batch_size: 16, max_threads: 16 };
        case 'ai_get_settings': return { providers: [], ollama_base_url: 'http://127.0.0.1:11434', lmstudio_base_url: 'http://127.0.0.1:1234/v1', openai_base_url: '', api_key: '' };
        case 'local_models_status': return { ollama: { installed: false, models: [] }, lmstudio: { installed: false, models: [] } };
        default:
          if (cmd.startsWith('list_')) return [];
          return {};
      }
    }
  };
  window.__TAURI__ = { event: { listen: async () => () => {} }, invoke: window.__TAURI_INTERNALS__.invoke };
})();
`;

const MIST_PRESET = {
  id: "lumaperch-mist",
  name: "晨雾蓝",
  mode: "light",
  colors: ["#f3f5fa", "#e9edf6", "#ccd5e8"],
  angle: 135,
  compColor: "#ffffff",
  compAlpha: 0.8,
  material: "plain",
  accent: "#6478d4",
  accent2: "#8798e6",
};

let pass = 0;
let fail = 0;
function check(name, ok, detail = "") {
  if (ok) {
    pass++;
    console.log(`✓ ${name}`);
  } else {
    fail++;
    console.log(`✗ ${name}${detail ? " — " + detail : ""}`);
  }
}

async function applyPreset(page, preset) {
  await page.evaluate((p) => {
    const pinia = document.querySelector("#app").__vue_app__.config.globalProperties.$pinia;
    pinia._s.get("theme").applyPreset(p);
  }, preset);
  await page.waitForTimeout(350);
}

async function overflowInfo(page) {
  return page.evaluate(() => ({
    docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    bodyOverflow: document.body.scrollWidth - document.body.clientWidth,
  }));
}

module.exports = { STUB, MIST_PRESET };

if (require.main === module) {
(async () => {
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  await context.addInitScript(STUB);
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e.message).split("\n")[0]));

  // ---------- 主页 ----------
  await page.goto(BASE + "/home", { waitUntil: "networkidle" });
  await applyPreset(page, MIST_PRESET);
  await page.waitForTimeout(900);

  check("主页 Hero 主标题为新标语", (await page.locator("#home-hero-title").innerText()) === "当回忆有了影子");
  check("主页不残留旧八字标语", !(await page.locator("body").innerText()).includes("影栖本机"));
  check("主页四张模块卡", (await page.locator(".module-card").count()) === 4);
  check("主页最近照片 5 张且缩略图真实加载", await page.locator(".recent-photo img").evaluateAll((imgs) => imgs.length === 5 && imgs.every((i) => i.complete && i.naturalWidth > 0)));
  check("Hero 背景图真实加载", await page.locator(".hero-bg").evaluate((i) => i.complete && i.naturalWidth > 0));
  check("图库概况使用真实聚合读数（8 册共 340 张）", (await page.locator(".stats-inline strong").first().innerText()) === "340");
  const homeText = await page.locator("body").innerText();
  check("主页正文没有搬入设置/公共工具组件", !homeText.includes("开发者视角") && !homeText.includes("公共工具") && !homeText.includes("资源使用情况"));

  await page.screenshot({ path: path.join(OUT, "01-home-light-1440.png"), fullPage: true });

  // 现有设置菜单功能一个不少
  await page.getByRole("button", { name: "设置", exact: true }).click();
  await page.waitForTimeout(220);
  const menuText = await page.locator(".settings-menu").innerText();
  check("⚙ 菜单完整保留开发者三窗口、更新与支持", ["开发者视角", "数据与路径", "资源使用情况", "检查更新", "支持栖影"].every((t) => menuText.includes(t)));
  await page.screenshot({ path: path.join(OUT, "02-home-settings-menu.png") });
  await page.keyboard.press("Escape");
  await page.waitForTimeout(220);
  check("Esc 关闭设置菜单且留在主页", (await page.locator(".settings-menu").count()) === 0 && page.url().endsWith("/home"));

  await page.getByRole("button", { name: "修改基本信息" }).click();
  await page.waitForTimeout(200);
  const profileText = await page.locator(".pm-dialog").innerText();
  check("基本信息弹窗仍含头像/邮箱/密码/隐藏相册解锁", ["头像", "邮箱", "当前密码", "隐藏相册"].every((t) => profileText.includes(t)));
  await page.keyboard.press("Escape");
  await page.waitForTimeout(220);

  await page.getByRole("button", { name: "主题 / 皮肤设置" }).click();
  await page.waitForTimeout(250);
  check("主题设置弹窗仍可从主页打开", (await page.locator(".pm-modal, .theme-dialog, [role='dialog']").count()) >= 1);
  await page.keyboard.press("Escape");
  await page.waitForTimeout(250);

  await page.setViewportSize({ width: 390, height: 844 });
  await page.waitForTimeout(450);
  const ovHomeMobile = await overflowInfo(page);
  check("主页 390×844 无横向溢出", ovHomeMobile.docOverflow <= 1, JSON.stringify(ovHomeMobile));
  await page.screenshot({ path: path.join(OUT, "03-home-mobile-390.png"), fullPage: true });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.waitForTimeout(350);

  // ---------- 智慧相册 ----------
  await page.goto(BASE + "/smart", { waitUntil: "networkidle" });
  await applyPreset(page, MIST_PRESET);
  await page.waitForTimeout(500);
  check("智慧相册左栏 7 个既有分区", (await page.locator(".ms-item").count()) === 7);
  check("智慧相册顶部重复横 tab 已移除", (await page.locator(".mh-nav").count()) === 0);
  check("全局概览默认高亮唯一", (await page.locator(".ms-item.is-active").evaluateAll((els) => els.map((e) => e.textContent || ""))).join("").includes("全局概览"));
  await page.screenshot({ path: path.join(OUT, "04-smart-expanded.png") });

  await page.locator(".ms-collapse").click();
  await page.waitForTimeout(420);
  const smartCol = await page.evaluate(() => parseFloat(getComputedStyle(document.querySelector(".mws-layout")).gridTemplateColumns.split(" ")[0]));
  check("智慧相册侧栏收起为 68px 图标轨", Math.abs(smartCol - 68) <= 1, `width=${smartCol}`);
  await page.screenshot({ path: path.join(OUT, "05-smart-collapsed.png") });

  // 收起态直接点击「人物」图标
  await page.locator(".ms-item", { hasText: "人物" }).click();
  await page.waitForURL(/tab=face/, { timeout: 3000 }).catch(() => {});
  await page.waitForTimeout(450);
  const faceActiveTexts = await page.locator(".ms-item.is-active").evaluateAll((els) => els.map((e) => e.textContent || ""));
  check("收起图标轨可直接切换人物 tab", page.url().includes("tab=face") && faceActiveTexts.length === 1 && faceActiveTexts[0].includes("人物"), JSON.stringify({ url: page.url(), active: faceActiveTexts }));
  check("人物画廊内容仍渲染", (await page.locator(".pg-wrap").count()) >= 1);

  // 刷新后记忆收起状态
  await page.reload({ waitUntil: "networkidle" });
  await applyPreset(page, MIST_PRESET);
  await page.waitForTimeout(350);
  check("智慧相册刷新后记住收起态", (await page.locator(".ms-root").getAttribute("class")).includes("is-collapsed"));

  await page.locator(".ms-item", { hasText: "回忆" }).click();
  await page.waitForURL(/\/memories/, { timeout: 3000 }).catch(() => {});
  await page.waitForTimeout(500);
  const memActive = await page.locator(".ms-item.is-active").evaluateAll((els) => els.map((e) => e.textContent || ""));
  check("左栏跨路由跳回忆且侧栏仍在", page.url().endsWith("/memories") && memActive.length === 1 && memActive[0].includes("回忆"), JSON.stringify({ url: page.url(), active: memActive }));
  await page.locator(".ms-item", { hasText: "时间线" }).click();
  await page.waitForTimeout(500);
  check("左栏跨路由跳时间线且高亮唯一", page.url().endsWith("/timeline") && (await page.locator(".ms-item.is-active").count()) === 1);
  await page.locator(".ms-item", { hasText: "智能搜索" }).click();
  await page.waitForTimeout(500);
  check("左栏跨路由跳智能搜索且输入框保留", page.url().endsWith("/search") && (await page.locator(".ss-input").count()) === 1);

  // 深链附属参数不丢高亮
  await page.evaluate(() => {
    const app = document.querySelector("#app").__vue_app__;
    const router = app.config.globalProperties.$router;
    return router.push("/smart?tab=face&person=P001");
  });
  await page.waitForTimeout(450);
  const deepActive = await page.locator(".ms-item.is-active").evaluateAll((els) => els.map((e) => e.textContent || ""));
  check("深链 tab=face&person 仍高亮人物", page.url().includes("tab=face") && deepActive.length === 1 && deepActive[0].includes("人物"), JSON.stringify({ url: page.url(), active: deepActive }));

  // ---------- 图片扫描 ----------
  await page.goto(BASE + "/scan", { waitUntil: "networkidle" });
  await applyPreset(page, MIST_PRESET);
  await page.waitForTimeout(600);
  check("图片扫描侧栏 5 个真实分区入口", (await page.locator(".ms-item").count()) === 5);
  check("ScanShell 重复横 tab 已撤且状态页头保留", (await page.locator(".scan-tabs").count()) === 0 && (await page.locator(".scan-head").count()) === 1);
  await page.screenshot({ path: path.join(OUT, "06-scan-expanded.png") });

  await page.locator(".ms-settings").click();
  await page.waitForTimeout(300);
  check("扫描左栏「性能与模型」打开既有弹窗", (await page.locator(".psd-dialog").count()) === 1);
  await page.keyboard.press("Escape");
  await page.waitForTimeout(250);
  check("扫描设置弹窗 Esc 关闭", (await page.locator(".psd-dialog").count()) === 0);

  await page.locator(".ms-item", { hasText: "重复清理" }).click();
  await page.waitForTimeout(450);
  check("侧栏切换重复清理并更新 query", page.url().includes("tab=dedupe") && (await page.locator(".ms-item.is-active").textContent()).includes("重复清理"));

  await page.locator(".ms-item", { hasText: "扫描分组工具" }).click();
  await page.waitForTimeout(600);
  check("进入 /scan/test 后同组侧栏保留且工具高亮", page.url().includes("/scan/test") && (await page.locator(".ms-item.is-active").textContent()).includes("扫描分组工具") && (await page.locator(".scan-tabs").count()) === 0);
  await page.locator(".ms-settings").click();
  await page.waitForTimeout(350);
  const toolPerfCount = await page.locator(".perf-dialog").count();
  check("分组工具左栏仍打开它自己的扫描性能弹窗", toolPerfCount === 1, `count=${toolPerfCount}`);
  if (toolPerfCount) await page.locator(".perf-head button").click();
  await page.waitForTimeout(200);

  // ---------- 相册管理 ----------
  await page.goto(BASE + "/albums", { waitUntil: "networkidle" });
  await applyPreset(page, MIST_PRESET);
  await page.waitForTimeout(500);
  check("相册库只有一条整合侧栏且筛选完整", (await page.locator(".album-side").count()) === 1 && (await page.locator(".album-side .side-item").count()) >= 8, `items=${await page.locator(".album-side .side-item").count()}`);
  await page.screenshot({ path: path.join(OUT, "07-albums-expanded.png") });
  await page.locator(".album-side-toggle").click();
  await page.waitForTimeout(380);
  const albumCol = await page.evaluate(() => parseFloat(getComputedStyle(document.querySelector(".album-layout")).gridTemplateColumns.split(" ")[0]));
  check("相册库侧栏收起为 68px 图标轨", Math.abs(albumCol - 68) <= 1, `width=${albumCol}`);
  await page.locator(".album-side .side-item", { hasText: "按地点" }).click({ force: true }).catch(async () => {
    await page.locator(".album-side .side-item").nth(1).click();
  });
  await page.waitForTimeout(250);
  check("收起图标仍可切换「按地点」视图", (await page.locator(".album-side .side-item").nth(1).getAttribute("class")).includes("on"));
  await page.screenshot({ path: path.join(OUT, "08-albums-collapsed.png") });

  // ---------- 创意工坊 ----------
  await page.goto(BASE + "/workshop", { waitUntil: "networkidle" });
  await applyPreset(page, MIST_PRESET);
  await page.waitForTimeout(500);
  await page.locator(".ws-side .side-toggle").first().click();
  await page.waitForTimeout(200);
  check("创意工坊原有工具侧栏与手风琴保留", (await page.locator(".ws-side .side-item").count()) >= 8 && (await page.locator(".ws-side-head-wrap").count()) === 1, `items=${await page.locator(".ws-side .side-item").count()}`);
  await page.screenshot({ path: path.join(OUT, "09-workshop-expanded.png") });
  await page.locator(".ws-side .side-collapse").click();
  await page.waitForTimeout(350);
  const wsCol = await page.evaluate(() => parseFloat(getComputedStyle(document.querySelector(".ws-layout")).gridTemplateColumns.split(" ")[0]));
  check("创意工坊侧栏收起为 68px 可点击图标轨", Math.abs(wsCol - 68) <= 1 && (await page.locator(".ws-side .side-rail").count()) === 1, `width=${wsCol}`);
  await page.screenshot({ path: path.join(OUT, "10-workshop-collapsed.png") });

  // ---------- 四大组件侧栏：统一行样式 + plain/liquid/frost 材质真实调控 ----------
  const matDir = path.join(OUT, "materials");
  fs.mkdirSync(matDir, { recursive: true });
  const matCtx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  await matCtx.addInitScript(STUB);
  const matPage = await matCtx.newPage();
  matPage.on("pageerror", (e) => errors.push("material: " + String(e.message).split("\n")[0]));
  const sidebars = [
    { key: "album", name: "相册管理", route: "/albums", root: ".album-side", item: ".album-side .side-item", label: ".album-side .side-h", home: ".album-side-home" },
    { key: "scan", name: "图片扫描", route: "/scan", root: ".scan-hub .ms-root", item: ".scan-hub .ms-item", label: ".scan-hub .ms-group-label", home: ".ms-home" },
    { key: "workshop", name: "创意工坊", route: "/workshop", root: ".ws-side", item: ".ws-side .side-item", label: ".ws-side .side-h", home: ".ws-side-home" },
    { key: "smart", name: "智慧相册", route: "/smart", root: ".smart-page .ms-root", item: ".smart-page .ms-item", label: ".smart-page .ms-group-label", home: ".ms-home" },
  ];
  const materialSigs = Object.fromEntries(sidebars.map((s) => [s.key, []]));
  const styleSpecs = {};
  for (const s of sidebars) {
    for (const mat of ["plain", "liquid", "frost"]) {
      await matPage.goto(BASE + s.route, { waitUntil: "networkidle" });
      await matPage.evaluate((m) => {
        const pinia = document.querySelector("#app").__vue_app__.config.globalProperties.$pinia;
        const theme = pinia._s.get("theme");
        theme.bgStyle = "image";
        theme.material = m;
      }, mat);
      await matPage.waitForTimeout(450);
      const probe = await matPage.evaluate(({ rootSel, itemSel, labelSel, m }) => {
        const root = document.querySelector(rootSel);
        const item = [...document.querySelectorAll(itemSel)].find((el) => {
          const r = el.getBoundingClientRect();
          return r.width > 0 && r.height > 0;
        });
        const label = document.querySelector(labelSel);
        const cs = getComputedStyle(root);
        const aft = getComputedStyle(root, "::after");
        const ics = getComputedStyle(item);
        const lcs = getComputedStyle(label);
        const rr = root.getBoundingClientRect();
        return {
          rootWidth: Math.round(rr.width),
          mGlass: root.classList.contains("m-glass"),
          glassVariant: root.getAttribute("data-glass-variant"),
          radius: cs.borderRadius,
          itemStyle: [ics.height, ics.borderRadius, ics.paddingLeft, ics.fontSize, ics.fontWeight],
          labelStyle: [lcs.fontSize, lcs.fontWeight, lcs.letterSpacing, lcs.paddingLeft, lcs.textTransform],
          sig: JSON.stringify({ bgImg: cs.backgroundImage, bgColor: cs.backgroundColor, blur: cs.backdropFilter, shadow: cs.boxShadow, afterDisplay: aft.display, afterBlur: aft.backdropFilter, afterBg: aft.backgroundImage }),
          matOk: m === "plain"
            ? aft.display === "none" && cs.backdropFilter === "none"
            : m === "liquid"
              ? cs.backdropFilter !== "none" && cs.backgroundImage.includes("gradient")
              : aft.display !== "none" && aft.backdropFilter.includes("blur") && cs.backdropFilter === "none",
          bodyMat: document.body.className.includes(`mat-${m}`),
        };
      }, { rootSel: s.root, itemSel: s.item, labelSel: s.label, m: mat });
      check(`${s.name} ${mat} 材质由根节点 v-glass 消费且光学生效`, probe.mGlass && probe.matOk && probe.bodyMat, JSON.stringify(probe));
      check(`${s.name} ${mat} 宽度/圆角/导航行/分组小标统一`, probe.rootWidth === 232 && probe.radius === "18px" && JSON.stringify(probe.itemStyle) === JSON.stringify(["40px", "11px", "10px", "12.5px", "650"]) && JSON.stringify(probe.labelStyle) === JSON.stringify(["10.5px", "600", "0.84px", "8px", "none"]), JSON.stringify(probe.itemStyle) + " label=" + JSON.stringify(probe.labelStyle));
      materialSigs[s.key].push(probe.sig);
      await matPage.screenshot({ path: path.join(matDir, `${s.key}-${mat}.png`) });
    }
    const homeLabel = await matPage.locator(s.home).textContent();
    check(`${s.name} 侧栏头部含统一返回主页入口`, (await matPage.locator(s.home).count()) === 1 && homeLabel.trim() === "返回主页");
  }
  for (const s of sidebars) {
    check(`${s.name} 普通/液态/磨砂三种材质表现互不混同`, new Set(materialSigs[s.key]).size === 3);
  }
  await matCtx.close();

  // ---------- 深色模式与多分辨率溢出 ----------
  const DARK_PRESET = { id: "night-check", name: "藏青夜", mode: "dark", colors: ["#151d2c", "#1f2b42", "#101724"], angle: 165, compColor: "#222c42", compAlpha: 0.8, material: "plain", accent: "#8ea2ff", accent2: "#b3c0ff" };
  await page.goto(BASE + "/home", { waitUntil: "networkidle" });
  await applyPreset(page, DARK_PRESET);
  await page.waitForTimeout(500);
  await page.screenshot({ path: path.join(OUT, "11-home-dark-1440.png"), fullPage: true });
  for (const [w, h] of [[1280, 800], [900, 700], [390, 844]]) {
    await page.setViewportSize({ width: w, height: h });
    await page.waitForTimeout(350);
    const ov = await overflowInfo(page);
    check(`深色主页 ${w}×${h} 无横向溢出`, ov.docOverflow <= 1, JSON.stringify(ov));
  }

  // ---------- 各模块跨分辨率与窄窗图标轨可达性 ----------
  await applyPreset(page, MIST_PRESET);
  const routeChecks = [
    ["/home", "主页"],
    ["/smart?tab=category", "智慧相册"],
    ["/scan", "图片扫描"],
    ["/albums", "相册管理"],
    ["/workshop", "创意工坊"],
  ];
  for (const [routePath, label] of routeChecks) {
    await page.goto(BASE + routePath, { waitUntil: "networkidle" });
    await applyPreset(page, MIST_PRESET);
    for (const [w, h] of [[1280, 800], [1024, 768], [900, 700], [390, 844]]) {
      await page.setViewportSize({ width: w, height: h });
      await page.waitForTimeout(350);
      const ov = await overflowInfo(page);
      check(`${label} ${w}×${h} 无页面级横向溢出`, ov.docOverflow <= 1, JSON.stringify(ov));
    }
    if (routePath.startsWith("/smart") || routePath.startsWith("/scan")) {
      const msBox = await page.locator(".ms-root").boundingBox();
      check(`${label} 窄窗保留 68px 图标轨`, !!msBox && Math.abs(msBox.width - 68) <= 1, JSON.stringify(msBox));
      await page.screenshot({ path: path.join(OUT, `narrow-${routePath.split("?")[0].slice(1)}-390.png`) });
    }
    await page.setViewportSize({ width: 1440, height: 900 });
  }

  // 原生最小窗口宽度（tauri.conf minWidth=960）下，扫描各分区内部不出现横向裁切/按钮出界
  for (const routePath of ["/scan?tab=global", "/scan?tab=dedupe", "/scan?tab=junk", "/scan?tab=health", "/scan/test"]) {
    await page.setViewportSize({ width: 960, height: 600 });
    await page.goto(BASE + routePath, { waitUntil: "networkidle" });
    await page.waitForTimeout(350);
    const geom = await page.evaluate(() => {
      const body = document.querySelector(".scan-body");
      const panel = document.querySelector(".scan-panel");
      const pr = panel.getBoundingClientRect();
      const outside = [...body.querySelectorAll("button")].filter((b) => {
        if (getComputedStyle(b).display === "none") return false;
        const r = b.getBoundingClientRect();
        return r.width > 0 && (r.right > pr.right + 2 || r.left < pr.left - 2);
      });
      return { bodyW: body.clientWidth, scrollW: body.scrollWidth, outside: outside.length };
    });
    check(`960×600 ${routePath} 面板内部无横向裁切/按钮出界`, geom.scrollW <= geom.bodyW + 1 && geom.outside === 0, JSON.stringify(geom));
  }
  await page.setViewportSize({ width: 1440, height: 900 });

  // 默认外观（启动封面星空壁纸）不预设主题也应完整可读
  const defaultContext = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  await defaultContext.addInitScript(STUB);
  const defaultPage = await defaultContext.newPage();
  defaultPage.on("pageerror", (e) => errors.push("default: " + String(e.message).split("\n")[0]));
  await defaultPage.goto(BASE + "/home", { waitUntil: "networkidle" });
  await defaultPage.waitForTimeout(700);
  await defaultPage.screenshot({ path: path.join(OUT, "12-home-default-look.png"), fullPage: true });
  check("默认外观主页 Hero/四卡/双面板齐全", (await defaultPage.locator(".module-card").count()) === 4 && (await defaultPage.locator(".home-surface").count()) === 2);
  await defaultContext.close();

  // ---------- 登录页标语 ----------
  const loginPage = await context.newPage();
  await loginPage.addInitScript("window.__SIGNED_OUT__ = true;");
  loginPage.on("pageerror", (e) => errors.push("login: " + String(e.message).split("\n")[0]));
  await loginPage.goto(BASE + "/login", { waitUntil: "networkidle" });
  await loginPage.waitForTimeout(400);
  const loginText = await loginPage.locator("body").innerText();
  check("登录页同步新中英文标语且无旧标语", loginText.includes("当回忆有了影子") && loginText.includes("When memories cast a shadow.") && !loginText.includes("影栖本机"));

  check("全流程无未捕获 pageerror", errors.length === 0, errors.slice(0, 8).join(" | "));
  console.log(`\nRESULT: ${pass} passed, ${fail} failed`);
  await browser.close();
  process.exit(fail ? 1 : 0);
})().catch((e) => {
  console.error(e);
  process.exit(2);
});
}
