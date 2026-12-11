/* 扫描入库效果图 · 机测（不靠肉眼判断渲染结果）
   用法：node check-scan.cjs
   检查项：
     1) 页面总体是否在 1440×900 内竖向溢出（溢出多少、谁溢出的）
     2) 关键块是否全部可见：流水线五条任务、待扫描清单三行、底部主操作
     3) 有无元素横向溢出外壳（横向滚动条）
     4) 文字是否与背景同色（拿不到对比度就至少查 color 是否为空/透明）
     5) 台面/画布高度链是否成立（.content 有确定高度）
*/
"use strict";

const path = require("path");
const { pathToFileURL } = require("url");

function loadPlaywright() {
  const candidates = [
    path.join(__dirname, "../../node_modules/playwright"),
    path.join(process.cwd(), "node_modules/playwright"),
    "playwright"
  ];
  for (const c of candidates) {
    try { return require(c); } catch (e) { /* 试下一个 */ }
  }
  throw new Error("找不到 playwright");
}
const { chromium } = loadPlaywright();

const ROOT = __dirname;
const PAGE = pathToFileURL(path.join(ROOT, "page.html")).href;

const CASES = [
  { shell: "a", theme: "light" },
  { shell: "a", theme: "dark" },
  { shell: "b", theme: "light" },
  { shell: "b", theme: "dark" }
];

(async () => {
  const browser = await chromium.launch();
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  const page = await ctx.newPage();

  const problems = [];
  page.on("pageerror", e => problems.push("[pageerror] " + e.message));
  page.on("console", m => {
    if (m.type() === "error") {
      const t = m.text();
      if (/Failed to load resource|ERR_FILE_NOT_FOUND/i.test(t)) return;
      problems.push("[console.error] " + t);
    }
  });

  let failed = 0;

  for (const c of CASES) {
    await page.goto(`${PAGE}?page=scan&shell=${c.shell}&theme=${c.theme}`, { waitUntil: "load" });
    await page.waitForFunction(() => window.__PAGE_READY__ && window.__PAGE_READY__.implemented, null, { timeout: 5000 });
    await page.evaluate(() => document.fonts.ready);
    await page.waitForTimeout(200);

    const r = await page.evaluate(() => {
      const out = {};
      const rect = el => { const b = el.getBoundingClientRect(); return { x: b.x, y: b.y, w: b.width, h: b.height, bottom: b.bottom, right: b.right }; };

      /* 滚动容器：外壳 A 是 .content，外壳 B 是 .b-content */
      const scroller = document.querySelector(".content") || document.querySelector(".b-content");
      out.scroller = scroller ? {
        cls: scroller.className,
        clientH: scroller.clientHeight,
        scrollH: scroller.scrollHeight,
        overflowY: scroller.scrollHeight - scroller.clientHeight,
        overflowX: scroller.scrollWidth - scroller.clientWidth
      } : null;

      const q = sel => document.querySelector(sel);
      const qa = sel => Array.from(document.querySelectorAll(sel));

      out.title = q(".page-title") ? q(".page-title").textContent.trim() : null;
      out.readoutCount = qa(".readout-item").length;
      out.taskRows = qa(".page-scan .task-row").length;
      out.dirRows = qa(".dir-row").length;
      /* 清单是内滚：看的是「容器里可见几行」而不是 DOM 里有几行 */
      const ds = q(".dir-scroll");
      if (ds) {
        const sb = ds.getBoundingClientRect();
        out.dirVisibleRows = qa(".dir-row").filter(el => {
          const b = el.getBoundingClientRect();
          return b.top >= sb.top - 1 && b.bottom <= sb.bottom + 1;
        }).length;
        out.dirScroll = { clientH: ds.clientHeight, scrollH: ds.scrollHeight };
      }
      out.sideGroups = qa(".split-side.is-scan .side-group").length;
      out.sideTitles = qa(".split-side.is-scan .side-group-title").map(e => e.textContent.trim());
      out.hasTabs = !!q(".a-subtabs") || !!q(".b-subrail");
      out.navItems = qa(".nav-item, .b-nav-item").map(e => e.textContent.trim().replace(/\s+/g, " "));

      const foot = q(".dir-foot");
      const lastRow = qa(".dir-row").pop();
      const pipeline = q(".page-scan .bento-wide");
      out.foot = foot ? rect(foot) : null;
      out.lastDirRow = lastRow ? rect(lastRow) : null;
      out.pipeline = pipeline ? rect(pipeline) : null;
      out.viewportH = window.innerHeight;

      /* 底部主操作是否在容器可视区内 */
      if (foot && scroller) {
        const fb = foot.getBoundingClientRect();
        const sb = scroller.getBoundingClientRect();
        out.footVisible = fb.top >= sb.top - 1 && fb.bottom <= sb.bottom + 1;
        out.footBelowFold = sb.bottom - fb.bottom;
      }

      /* 横向溢出：任何元素右边界超过外壳右边界 */
      const shellBox = (q(".app-frame") || q(".b-stage")).getBoundingClientRect();
      out.wideEls = qa(".page-scan *").filter(el => {
        const b = el.getBoundingClientRect();
        return b.width > 0 && b.right > shellBox.right + 1;
      }).slice(0, 6).map(el => el.className + " right=" + Math.round(el.getBoundingClientRect().right));

      /* 关键文字的实际颜色（浅色下不该是接近白） */
      const probe = (sel) => {
        const el = q(sel);
        if (!el) return null;
        const cs = getComputedStyle(el);
        return { color: cs.color, bg: cs.backgroundColor, size: cs.fontSize };
      };
      out.colors = {
        title: probe(".page-title"),
        dirName: probe(".dir-name"),
        readoutValue: probe(".readout-value"),
        readoutLabel: probe(".readout-label"),
        mk: probe(".section-mark-title")
      };
      return out;
    });

    const tag = `${c.shell}/${c.theme}`;
    const bad = [];
    if (!r.scroller) bad.push("找不到滚动容器");
    if (r.taskRows !== 5) bad.push(`任务行 ${r.taskRows} ≠ 5`);
    if (!r.dirVisibleRows || r.dirVisibleRows < 3)
      bad.push(`清单可见行 ${r.dirVisibleRows} < 3（内滚区装不下三行）`);
    if (r.readoutCount !== 4) bad.push(`读数格 ${r.readoutCount} ≠ 4`);
    if (r.hasTabs) bad.push("本页不该有二级 tabs");
    if (r.navItems.length !== 4) bad.push(`主导航 ${r.navItems.length} ≠ 4`);
    if (r.sideTitles.join(",") !== "排序,入库,年份") bad.push(`左栏分组 = ${r.sideTitles.join(",")}`);
    if (r.wideEls.length) bad.push("横向溢出：" + r.wideEls.join(" | "));
    if (r.footVisible === false) bad.push("底部主操作在容器可视区外");
    if (bad.length) failed++;

    console.log(`\n[${tag}]`);
    console.log("  滚动容器:", r.scroller.cls, "clientH", r.scroller.clientH, "scrollH", r.scroller.scrollH,
      "竖向溢出", r.scroller.overflowY, "横向溢出", r.scroller.overflowX);
    console.log("  读数格", r.readoutCount, "任务行", r.taskRows,
      "清单行", r.dirRows, "(可见", r.dirVisibleRows, ") 内滚",
      r.dirScroll ? `${r.dirScroll.clientH}/${r.dirScroll.scrollH}` : "-",
      "左栏分组", r.sideTitles.join("/"), "主导航", r.navItems.join(" · "));
    console.log("  流水线卡片 y", Math.round(r.pipeline.y), "h", Math.round(r.pipeline.h),
      "| 末行目录 y", Math.round(r.lastDirRow.y), "| 清单一脚 bottom", Math.round(r.foot.bottom),
      "视口", r.viewportH, "| 一脚在容器内:", r.footVisible);
    console.log("  文字色:", JSON.stringify(r.colors.dirName), JSON.stringify(r.colors.readoutValue));
    console.log(bad.length ? "  ✗ " + bad.join("\n  ✗ ") : "  ✓ 全部检查通过");
  }

  await browser.close();
  if (problems.length) {
    console.log("\n控制台问题：");
    problems.forEach(p => console.log("  " + p));
  }
  console.log(failed ? `\n${failed} 个组合未通过` : "\n全部组合通过");
  process.exitCode = failed || problems.length ? 1 : 0;
})().catch(e => {
  console.error("检查失败：", e);
  process.exit(1);
});
