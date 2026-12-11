/* ============================================================
   智慧相册效果图截图脚本（多分区版）
   用法（在本目录下）：
     node shot-smart-album.cjs                      # 4 分区 × 浅/深 = 8 张
     node shot-smart-album.cjs --theme=light        # 只出浅色 4 张
     node shot-smart-album.cjs --tab=face,location  # 只出指定分区

   产出（shots/）：
     smart-album-overview-light.png / -dark.png
     smart-album-category-light.png / -dark.png
     smart-album-face-light.png     / -dark.png
     smart-album-location-light.png / -dark.png

   与 redesign-2026-12/shot.cjs 同一口径：1440×900 视口 + deviceScaleFactor 2，
   reducedMotion: reduce。playwright 装在仓库根目录，这里向上解析。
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
    "playwright",
  ];
  for (const c of candidates) {
    try { return require(c); } catch (e) { /* 试下一个 */ }
  }
  throw new Error("找不到 playwright，请确认仓库根目录已安装 node_modules/playwright");
}

const { chromium } = loadPlaywright();

const ROOT = __dirname;
const OUT = path.join(ROOT, "shots");
const TARGET = pathToFileURL(path.join(ROOT, "smart-album.html")).href;

/* tab 真值（取自 src/views/SmartAlbum.vue 的 moduleTabs 状态型那 4 个） */
const TABS = [
  { key: "overview", name: "全局概览" },
  { key: "category", name: "内容分类" },
  { key: "face",     name: "人物" },
  { key: "location", name: "地点" },
];

/* 各分区关键块：截图后顺手把实测尺寸打到终端，缺块/0 高会立刻暴露 */
const PANE_PROBE = {
  overview: [".ov-grid", ".ov-w7", ".ov-w5", ".ov-w12"],
  category: [".readout", ".cat-grid", ".cat-card"],
  face:     [".readout", ".person-grid", ".person-card"],
  location: [".readout", ".loc-body", ".loc-map", ".loc-list"],
};

const themeArg = process.argv.find((a) => a.startsWith("--theme="));
const themeVal = themeArg ? themeArg.slice(8) : "both";
const themes = themeVal === "both" ? ["light", "dark"] : [themeVal];

const tabArg = process.argv.find((a) => a.startsWith("--tab="));
const tabVal = tabArg ? tabArg.slice(6).split(",").map((s) => s.trim()).filter(Boolean) : null;
const tabs = tabVal ? TABS.filter((t) => tabVal.includes(t.key)) : TABS;

if (!tabs.length) {
  console.error("--tab 没有匹配到任何分区，可选：" + TABS.map((t) => t.key).join(","));
  process.exit(1);
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });

  const browser = await chromium.launch();
  const ctx = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    deviceScaleFactor: 2,
    reducedMotion: "reduce",
  });
  const page = await ctx.newPage();

  const problems = [];
  page.on("console", (msg) => {
    if (msg.type() === "error" || msg.type() === "warning") {
      const t = msg.text();
      if (/Failed to load resource|ERR_FILE_NOT_FOUND/i.test(t)) return;
      problems.push(`[console.${msg.type()}] ${t}`);
    }
  });
  page.on("pageerror", (err) => problems.push(`[pageerror] ${err.message}`));

  const written = [];

  for (const tab of tabs) {
    for (const theme of themes) {
      await page.goto(`${TARGET}?tab=${tab.key}&theme=${theme}`, { waitUntil: "load", timeout: 30000 });
      await page.evaluate(() => document.fonts.ready);

      /* 所有可滚区域回到顶部，避免截到滚动条中途位置 */
      await page.evaluate(() => {
        document.querySelectorAll(".panel-body, .cat-grid, .person-grid, .loc-list")
          .forEach((el) => { el.scrollTop = 0; });
      });
      await page.waitForTimeout(420);

      const probe = await page.evaluate((cfg) => {
        const act = document.querySelector(".pane.is-active");
        const de = document.documentElement;
        const panel = document.querySelector(".panel");
        const head = document.querySelector(".panel-head");
        const subnav = document.querySelector(".scan-tabs, .subnav");
        const rect = (sel) => {
          const el = act && act.querySelector(sel);
          if (!el) return null;
          const b = el.getBoundingClientRect();
          return { w: Math.round(b.width), h: Math.round(b.height) };
        };
        const boxes = {};
        cfg.parts.forEach((s) => { boxes[s] = rect(s); });

        const tabItems = Array.from(document.querySelectorAll(".subnav-item"));
        const stateTabs = tabItems.filter((t) => !t.classList.contains("is-route"));
        const routeTabs = tabItems.filter((t) => t.classList.contains("is-route"));
        const activeTabs = tabItems.filter((t) => t.classList.contains("is-active"));

        return {
          theme: document.documentElement.getAttribute("data-theme"),
          tab: act ? act.getAttribute("data-pane") : null,
          docOverflowX: de.scrollWidth - de.clientWidth,
          docOverflowY: de.scrollHeight - de.clientHeight,
          panelOverflow: panel ? panel.scrollHeight - panel.clientHeight : null,
          headBtns: head ? head.querySelectorAll("button, a.btn").length : -1,
          tabCount: tabItems.length,
          stateTabCount: stateTabs.length,
          routeTabCount: routeTabs.length,
          activeTabCount: activeTabs.length,
          activeLabels: activeTabs.map((t) => t.textContent.replace(/\s+/g, "").trim()),
          tabLabels: stateTabs.map((t) => t.textContent.replace(/\s+/g, "").trim()),
          subnavH: subnav ? Math.round(subnav.getBoundingClientRect().height) : 0,
          /* 概览分区按产品行为**不显示**读数条 */
          readoutCells: document.querySelectorAll(".pane.is-active .ro").length,
          boxes,
          imgs: document.querySelectorAll(".pane.is-active img").length,
          imgsLoaded: Array.from(document.querySelectorAll(".pane.is-active img"))
            .filter((i) => i.complete && i.naturalWidth > 0).length,
        };
      }, { parts: PANE_PROBE[tab.key] });

      /* ── 断言 ─────────────────────────────────────────────────── */
      if (probe.tab !== tab.key) problems.push(`[tab 未生效] 期望 ${tab.key}，实际 ${probe.tab}`);
      if (probe.headBtns !== 0) problems.push(`[页头有按钮] ${tab.key}/${theme} 页头 ${probe.headBtns} 个按钮（应为 0）`);
      if (probe.stateTabCount !== 4) problems.push(`[tab 数] ${tab.key}/${theme} 状态型 ${probe.stateTabCount} 枚（应 4）`);
      if (probe.routeTabCount !== 3) problems.push(`[tab 数] ${tab.key}/${theme} 路由型 ${probe.routeTabCount} 枚（应 3）`);
      if (probe.tabCount !== 7) problems.push(`[tab 数] ${tab.key}/${theme} 合计 ${probe.tabCount} 枚（应 7）`);
      if (probe.activeTabCount !== 1) problems.push(`[tab 选中] ${tab.key}/${theme} 选中 ${probe.activeTabCount} 枚（应 1）`);
      if (probe.docOverflowX > 1) problems.push(`[横向溢出] ${tab.key}/${theme} ${probe.docOverflowX}px`);
      if (probe.panelOverflow > 1) problems.push(`[面板溢出] ${tab.key}/${theme} ${probe.panelOverflow}px`);
      /* 概览不显示读数条（与产品一致），其余三个必须有 5 格 */
      if (tab.key === "overview" && probe.readoutCells !== 0) {
        problems.push(`[读数条] overview 不应有读数条，实际 ${probe.readoutCells} 格`);
      }
      if (tab.key !== "overview" && probe.readoutCells !== 5) {
        problems.push(`[读数条] ${tab.key} 读数 ${probe.readoutCells} 格（应 5）`);
      }
      Object.entries(probe.boxes).forEach(([sel, b]) => {
        if (!b) problems.push(`[缺块] ${tab.key}/${theme} ${sel} 不存在`);
        else if (b.h < 8) problems.push(`[缺块] ${tab.key}/${theme} ${sel} 高 ${b.h}px`);
      });
      if (probe.imgs && probe.imgsLoaded !== probe.imgs) {
        problems.push(`[图未就位] ${tab.key}/${theme} ${probe.imgsLoaded}/${probe.imgs}`);
      }

      const file = path.join(OUT, `smart-album-${tab.key}-${theme}.png`);
      const tmp = file + ".tmp";
      /* type: "png" 必须显式给：playwright 按扩展名推格式，.tmp 推不出来会报
         unsupported mime type "null"。 */
      await page.screenshot({ path: tmp, type: "png", animations: "disabled" });

      /* 先写 .tmp 再原子 rename：Windows 上若有看图软件开着旧图会持有句柄，
         直接写目标会报 UNKNOWN errno -4094，整轮断在第一个文件上。 */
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
        problems.push(`[写盘失败] ${path.basename(file)}: ${lastErr.message}`);
        size = fs.existsSync(tmp) ? fs.statSync(tmp).size : 0;
      }
      if (size < 1024) problems.push(`[空图] ${path.basename(file)} 只有 ${size} 字节`);
      written.push({ file: path.basename(file), size });

      console.log(
        `shot ${path.basename(file).padEnd(34)} ${String(Math.round(size / 1024)).padStart(5)} KB` +
        `  ${tab.name}/${theme}` +
        `  overflow ${probe.docOverflowX}/${probe.panelOverflow}` +
        `  tab ${probe.stateTabCount}+${probe.routeTabCount} 选中「${probe.activeLabels.join(",")}」` +
        `  img ${probe.imgsLoaded}/${probe.imgs}`
      );
    }
  }

  await browser.close();

  console.log("\nshots/ 实况：");
  fs.readdirSync(OUT).sort().forEach((f) => {
    const s = fs.statSync(path.join(OUT, f)).size;
    console.log(`  ${f.padEnd(36)} ${String(Math.round(s / 1024)).padStart(5)} KB`);
  });

  if (problems.length) {
    console.log("\n发现问题：");
    problems.forEach((p) => console.log("  ! " + p));
    process.exitCode = 1;
  } else {
    console.log(`\n完成：${written.length} 张，无控制台报错，无溢出。输出目录 ${OUT}`);
  }
})().catch((err) => {
  console.error("截图失败：", err);
  process.exit(1);
});
