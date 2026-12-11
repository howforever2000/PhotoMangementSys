/* ============================================================
   效果图截图脚本
   用法（在 design/redesign-2026-12/ 下）：node shot.cjs [--only=demo,albums]

   输出：out/{page}-{shell}-{theme}.png（1440×900 @2x）
   为什么逐页容错：四个业务页由不同 worker 并行补上，
   谁没写就让脚本 console.log('skip', x) 跳过，绝不因为缺页整体失败。
   ============================================================ */
"use strict";

const path = require("path");
const fs = require("fs");
const { pathToFileURL } = require("url");

/* playwright 装在仓库根目录（design/redesign-2026-12 的上两级），
   从 __dirname 上溯解析，保证在子目录里 node shot.cjs 也能找到 */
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

/* 四页 × 两外壳 × 两主题 = 16 张；demo 是样板页，单独也会出 4 张 */
const PAGES = ["albums", "scan", "workshop", "smart"];
const EXTRA = ["demo"];
const SHELLS = ["a", "b"];
const THEMES = ["light", "dark"];

/* --only=demo 之类：worker 各自跑自己的页时用，避免互相等 */
const onlyArg = process.argv.find(a => a.startsWith("--only="));
const only = onlyArg ? onlyArg.slice(7).split(",").map(s => s.trim()).filter(Boolean) : null;

function wanted(list) {
  const base = only ? list.filter(p => only.includes(p)) : list;
  return base;
}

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
  const skipped = [];

  for (const p of wanted(PAGES.concat(EXTRA))) {
    for (const shell of SHELLS) {
      for (const theme of THEMES) {
        const url = `${PAGE_FILE}?page=${p}&shell=${shell}&theme=${theme}`;
        await page.goto(url, { waitUntil: "load", timeout: 30000 });

        /* 页面脚本是按需注入的：等它自己声明就绪，最多等 3 秒 */
        await page.waitForFunction(
          key => window.__PAGE_READY__ && window.__PAGE_READY__.page === key,
          p,
          { timeout: 3000 }
        ).catch(() => {});

        const ready = await page.evaluate(() => window.__PAGE_READY__ || null);

        /* 业务页没实现就跳过（demo 例外：它是地基自检，缺了必须报错） */
        if (!ready || !ready.implemented) {
          if (p === "demo") {
            problems.push(`[fatal] demo 页未注册，地基不完整`);
          } else {
            skipped.push(p);
            console.log("skip", p);
          }
          break; /* 同页其余组合不必再试 */
        }

        await page.evaluate(() => document.fonts.ready);
        await page.waitForTimeout(400);

        const file = path.join(OUT, `${p}-${shell}-${theme}.png`);
        await page.screenshot({ path: file, animations: "disabled" });
        shotCount++;
        console.log("shot", path.basename(file));
      }
    }
  }

  await browser.close();

  if (skipped.length) {
    console.log("skipped pages (尚未实现):", Array.from(new Set(skipped)).join(", "));
  }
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
