/* ============================================================
   扫描工具效果图截图脚本（多分区版）
   用法（在本目录下）：
     node shot-scan-tool.cjs                     # 4 分区 × 浅/深 = 8 张
     node shot-scan-tool.cjs --theme=light       # 只出浅色 4 张
     node shot-scan-tool.cjs --tab=dedupe,health # 只出指定分区

   产出（shots/）：
     scan-tool-global-light.png   / scan-tool-global-dark.png
     scan-tool-dedupe-light.png   / scan-tool-dedupe-dark.png
     scan-tool-health-light.png   / scan-tool-health-dark.png
     scan-tool-tool-light.png     / scan-tool-tool-dark.png

   与 redesign-2026-12/shot.cjs 同一条口径：1440×900 视口 + deviceScaleFactor 2，
   reducedMotion: reduce，多等一拍让字体与内联图就位。
   playwright 装在仓库根目录，这里从 __dirname 向上解析，不额外装依赖。

   旧命名 scan-tool-1440x900-{light,dark}.png 只有「全局扫描」一页的内容，
   已被 scan-tool-global-*.png 取代；脚本启动时会顺手删掉它们，
   避免 shots/ 里出现两套图、看图的人不知道哪张才是当前版本。
   ============================================================ */
"use strict";

const path = require("path");
const fs = require("fs");
const { pathToFileURL } = require("url");

function loadPlaywright() {
  const candidates = [
    path.join(__dirname, "../../../node_modules/playwright"),
    path.join(__dirname, "../../node_modules/playwright"),
    path.join(process.cwd(), "node_modules/playwright"),
    "playwright"
  ];
  for (const c of candidates) {
    try { return require(c); } catch (e) { /* 试下一个 */ }
  }
  throw new Error("找不到 playwright，请确认仓库根目录已安装 node_modules/playwright");
}

const { chromium } = loadPlaywright();

const ROOT = __dirname;
const OUT = path.join(ROOT, "shots");
const TARGET = pathToFileURL(path.join(ROOT, "scan-tool.html")).href;

/* 分区清单：与 scan-tool.html 的 data-tab 一一对应 */
const TABS = [
  { key: "global", name: "全局扫描" },
  { key: "dedupe", name: "重复清理" },
  { key: "health", name: "入库体检" },
  { key: "tool",   name: "扫描分组工具" }
];

/* 旧的单页命名：本脚本会删除，避免与新图混在一起 */
const LEGACY = ["scan-tool-1440x900-light.png", "scan-tool-1440x900-dark.png"];

const themeArg = process.argv.find(a => a.startsWith("--theme="));
const themeVal = themeArg ? themeArg.slice(8) : "both";
const themes = themeVal === "both" ? ["light", "dark"] : [themeVal];

const tabArg = process.argv.find(a => a.startsWith("--tab="));
const tabVal = tabArg ? tabArg.slice(6).split(",").map(s => s.trim()).filter(Boolean) : null;
const tabs = tabVal ? TABS.filter(t => tabVal.includes(t.key)) : TABS;

if (!tabs.length) {
  console.error("--tab 没有匹配到任何分区，可选：" + TABS.map(t => t.key).join(","));
  process.exit(1);
}

/* 各分区自己的「关键块」：截图后顺手把实测尺寸打到终端。
   某个分区如果没渲染出来，这一行会立刻暴露（0/缺），不用等看图。 */
const PANE_PROBE = {
  global: [".readout", ".topgrid", ".scan-hero", ".sources", ".recent"],
  dedupe: [".readout", ".dupe-grid", ".group-list", ".cmp-pair"],
  health: [".readout", ".hc-list", ".hc"],
  tool:   [".readout", ".rule-grid", ".tree"]
};

(async () => {
  fs.mkdirSync(OUT, { recursive: true });

  /* 1) 清掉旧命名的两张（只有全局扫描一页的内容，已被取代） */
  const removed = [];
  for (const f of LEGACY) {
    const p = path.join(OUT, f);
    if (fs.existsSync(p)) { fs.unlinkSync(p); removed.push(f); }
  }
  if (removed.length) console.log("已删除旧图：", removed.join(", "));

  const browser = await chromium.launch();
  const ctx = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    deviceScaleFactor: 2,
    reducedMotion: "reduce"
  });
  const page = await ctx.newPage();

  const problems = [];
  page.on("console", msg => {
    if (msg.type() === "error" || msg.type() === "warning") {
      problems.push(`[console.${msg.type()}] ${msg.text()}`);
    }
  });
  page.on("pageerror", err => problems.push(`[pageerror] ${err.message}`));

  const written = [];

  for (const tab of tabs) {
    for (const theme of themes) {
      await page.goto(`${TARGET}?tab=${tab.key}&theme=${theme}`, { waitUntil: "load", timeout: 30000 });
      await page.evaluate(() => document.fonts.ready);

      /* 所有可滚区域回到顶部：避免截到滚动条中途的位置 */
      await page.evaluate(() => {
        document.querySelectorAll(".rrows, .group-list, .hc-list, .tree, .host, .panel-body")
          .forEach(el => { el.scrollTop = 0; });
      });
      await page.waitForTimeout(450);

      const probe = await page.evaluate((cfg) => {
        const act = document.querySelector(".pane.is-active");
        const de = document.documentElement;
        const panel = document.querySelector(".panel");
        const rect = sel => {
          const el = act && act.querySelector(sel);
          if (!el) return null;
          const b = el.getBoundingClientRect();
          return { w: Math.round(b.width), h: Math.round(b.height) };
        };
        const boxes = {};
        cfg.parts.forEach(s => { boxes[s] = rect(s); });
        return {
          theme: document.documentElement.getAttribute("data-theme"),
          tab: act ? act.getAttribute("data-pane") : null,
          docOverflow: de.scrollHeight - de.clientHeight,
          panelOverflow: panel ? panel.scrollHeight - panel.clientHeight : null,
          boxes,
          imgs: document.querySelectorAll(".pane.is-active img").length,
          imgsLoaded: Array.from(document.querySelectorAll(".pane.is-active img"))
            .filter(i => i.complete && i.naturalWidth > 0).length,
          topbar: !!document.querySelector(".topbar"),
          filters: !!document.querySelector(".frow")
        };
      }, { parts: PANE_PROBE[tab.key] });

      /* 分区对了才允许继续：?tab= 若失效，八张图会变成同一页的八个副本 */
      if (probe.tab !== tab.key) problems.push(`[tab 未生效] 期望 ${tab.key}，实际 ${probe.tab}`);
      if (probe.docOverflow > 1) problems.push(`[溢出] ${tab.key}/${theme} 文档溢出 ${probe.docOverflow}px`);
      if (probe.panelOverflow > 1) problems.push(`[溢出] ${tab.key}/${theme} 面板溢出 ${probe.panelOverflow}px`);
      if (probe.topbar || probe.filters) problems.push(`[残留] ${tab.key}/${theme} 有顶栏或筛选栏`);
      Object.entries(probe.boxes).forEach(([sel, b]) => {
        if (!b) problems.push(`[缺块] ${tab.key}/${theme} ${sel} 不存在`);
        else if (b.h < 8) problems.push(`[缺块] ${tab.key}/${theme} ${sel} 高 ${b.h}px`);
      });
      if (probe.imgs && probe.imgsLoaded !== probe.imgs) {
        problems.push(`[图未就位] ${tab.key}/${theme} ${probe.imgsLoaded}/${probe.imgs}`);
      }

      /* 写盘策略：先写 .tmp，再原子替换目标。
         为什么：Windows 上如果有人在看图软件里开着上一版 png（实测“照片”App
         会持续持有句柄），直接写目标文件会报 UNKNOWN errno -4094，
         整轮截图就断在第一个文件名上。先写新文件、再 rename，失败可重试。 */
      const file = path.join(OUT, `scan-tool-${tab.key}-${theme}.png`);
      const tmp = file + ".tmp";
      /* type: "png" 必须显式给：playwright 按**扩展名**推图片格式，
         .tmp 推不出来会直接报 unsupported mime type "null"。 */
      await page.screenshot({ path: tmp, type: "png", animations: "disabled" });

      let size = 0;
      let lastErr = null;
      for (let attempt = 0; attempt < 5; attempt++) {
        try {
          fs.renameSync(tmp, file);
          size = fs.statSync(file).size;
          lastErr = null;
          break;
        } catch (e) {
          lastErr = e;
          await page.waitForTimeout(300);
        }
      }
      if (lastErr) {
        /* 替换不掉就保留 .tmp，并把原因说清楚 —— 让脚本以失败退出，
           而不是默默留下旧图假装成功。 */
        problems.push(`[写盘失败] ${path.basename(file)}: ${lastErr.message}（新图已存为 ${path.basename(tmp)}）`);
        size = fs.existsSync(tmp) ? fs.statSync(tmp).size : 0;
      }
      if (size < 1024) problems.push(`[空图] ${path.basename(file)} 只有 ${size} 字节`);
      written.push({ file: path.basename(file), size });

      console.log(
        `shot ${path.basename(file).padEnd(30)} ${String(Math.round(size / 1024)).padStart(5)} KB` +
        `  ${tab.name}/${theme}` +
        `  overflow ${probe.docOverflow}/${probe.panelOverflow}` +
        `  img ${probe.imgsLoaded}/${probe.imgs}`
      );
    }
  }

  await browser.close();

  /* 收尾：列一下 shots/ 的实际内容，确认数量与体积 */
  console.log("\nshots/ 实况：");
  fs.readdirSync(OUT).sort().forEach(f => {
    const s = fs.statSync(path.join(OUT, f)).size;
    console.log(`  ${f.padEnd(30)} ${String(Math.round(s / 1024)).padStart(5)} KB`);
  });

  if (problems.length) {
    console.log("\n发现问题：");
    problems.forEach(p => console.log("  ! " + p));
    process.exitCode = 1;
  } else {
    console.log(`\n完成：${written.length} 张，无控制台报错，无溢出。输出目录 ${OUT}`);
  }
})().catch(err => {
  console.error("截图失败：", err);
  process.exit(1);
});
