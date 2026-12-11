/* ============================================================
   主页优化方案对比 · 截图脚本
   用法（在 design/redesign-2026-12/ 下）：node shot-home.cjs

   输出：out/home-v{1..4}-{light|dark}.png（1440×900 @2x）= 8 张

   为什么不再有 shell=a/b 这一维：主页在真实产品里是**独立路由**
   （src/router/index.ts 的 { path: "/home", component: Home }），
   不套 AppShell —— 产品里它没有侧栏也没有顶栏。四个 home 页现在都声明
   PAGE_META.bare = true，page.html 不再给它们调 renderShell，
   所以「外壳 A / 外壳 B」这两个取值对主页毫无意义（页面根本读不到它）。
   硬留着只会产出 8 张完全相同的图，评审时反而干扰。

   与 shot.cjs 的区别只有两处：页面清单换成四个主页版本、缺页直接判失败
   （这一轮四个版本都是刚写的，谁没注册就是真 bug，不能像业务页那样跳过）。
   ============================================================ */
"use strict";

const path = require("path");
const fs = require("fs");
const { pathToFileURL } = require("url");

/* playwright 装在仓库根目录（design/redesign-2026-12 的上两级），
   从 __dirname 上溯解析，保证在子目录里 node shot-home.cjs 也能找到 */
function loadPlaywright() {
  const candidates = [
    path.join(__dirname, "../../node_modules/playwright"),
    path.join(process.cwd(), "node_modules/playwright"),
    "playwright"
  ];
  for (const c of candidates) {
    try {
      return require(c);
    } catch (e) {
      /* 继续试下一个候选路径 */
    }
  }
  throw new Error("找不到 playwright，请确认仓库根目录已安装 node_modules/playwright");
}

const { chromium } = loadPlaywright();

const ROOT = __dirname;
const OUT = path.join(ROOT, "out");
const PAGE_FILE = pathToFileURL(path.join(ROOT, "page.html")).href;

/* 四版主页 × 两主题 = 8 张（主页无壳，shell 维度已取消） */
const PAGES = ["home-v1", "home-v2", "home-v3", "home-v4"];
const THEMES = ["light", "dark"];

(async () => {
  fs.mkdirSync(OUT, { recursive: true });

  const browser = await chromium.launch();
  const ctx = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    deviceScaleFactor: 2,
    reducedMotion: "reduce" /* 效果图要静止的终态，不要入场动画的中间帧 */
  });
  const page = await ctx.newPage();

  /* 控制台与页面异常都要打到终端：布局溢出常常先在这里露头 */
  const problems = [];
  page.on("console", msg => {
    if (msg.type() === "error" || msg.type() === "warning") {
      const t = msg.text();
      /* file:// 下缺页脚本的 404 是预期行为（业务页还没写），不算问题 */
      if (/Failed to load resource|net::ERR_FILE_NOT_FOUND/i.test(t)) return;
      problems.push(`[console.${msg.type()}] ${t}`);
    }
  });
  page.on("pageerror", err => problems.push(`[pageerror] ${err.message}`));

  let shotCount = 0;

  for (const p of PAGES) {
    for (const theme of THEMES) {
      /* 不再传 shell：主页是 bare 页，外壳参数对它没有意义 */
      const url = `${PAGE_FILE}?page=${p}&theme=${theme}`;
      await page.goto(url, { waitUntil: "load", timeout: 30000 });

      /* 页面脚本是按需注入的：等它自己声明就绪，最多等 3 秒 */
      await page.waitForFunction(
        key => window.__PAGE_READY__ && window.__PAGE_READY__.page === key,
        p,
        { timeout: 3000 }
      ).catch(() => {});

      const ready = await page.evaluate(() => window.__PAGE_READY__ || null);

      /* 四个主页版本是本轮新写的：没注册就是真 bug，记下来继续跑完 */
      if (!ready || !ready.implemented) {
        problems.push(`[fatal] ${p} 未注册 window.PAGES["${p}"]`);
        console.log("skip", p);
        break; /* 同页其余主题不必再试 */
      }

      await page.evaluate(() => document.fonts.ready);
      await page.waitForTimeout(400);

      const file = path.join(OUT, `${p}-${theme}.png`);
      await page.screenshot({ path: file, animations: "disabled" });
      shotCount++;
      console.log("shot", path.basename(file));
    }
  }

  await browser.close();

  if (problems.length) {
    console.log("\n发现问题：");
    problems.forEach(p => console.log("  " + p));
    process.exitCode = 1;
  } else {
    console.log(`\n完成：${shotCount} 张，无控制台报错。输出目录 ${OUT}`);
  }
})().catch(err => {
  console.error("截图失败：", err);
  process.exit(1);
});
