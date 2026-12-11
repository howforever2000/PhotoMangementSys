/* ============================================================
   版面自检（不产出图片，只出数字）
   用法：node audit-layout.cjs
   覆盖：4 个分区（?tab=global|dedupe|health|tool）× 浅/深两主题 = 8 个组合。

   为什么要有这个：本机 vision 不可用，效果图的「好不好看」看不到，
   但「有没有溢出 / 重叠 / 裁切 / 位置错了」是可以量出来的。
   量不到的部分（美感）留着让用户看图判断，不用脚本假装通过。
   ============================================================ */
"use strict";
const path = require("path");
const { pathToFileURL } = require("url");

function loadPlaywright() {
  const c = [
    path.join(__dirname, "../../../node_modules/playwright"),
    path.join(__dirname, "../../node_modules/playwright"),
    path.join(process.cwd(), "node_modules/playwright"),
    "playwright"
  ];
  for (const x of c) { try { return require(x); } catch (e) {} }
  throw new Error("找不到 playwright");
}
const { chromium } = loadPlaywright();
const TARGET = pathToFileURL(path.join(__dirname, "scan-tool.html")).href;

const TABS = [
  { key: "global", name: "全局扫描" },
  { key: "dedupe", name: "重复清理" },
  { key: "health", name: "入库体检" },
  { key: "tool",   name: "扫描分组工具" }
];

/* 每个分区自己的关键块：缺了或 0 高就是没渲染出来 */
const PANE_PARTS = {
  global: [".readout", ".content-col", ".topgrid", ".scan-hero", ".sources", ".recent"],
  dedupe: [".readout", ".dupe-grid", ".group-list", ".cmp-pair"],
  health: [".readout", ".hc-list", ".hc-bars"],
  tool:   [".readout", ".rule-grid", ".tree"]
};

(async () => {
  const browser = await chromium.launch();
  const ctx = await browser.newContext({
    viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1, reducedMotion: "reduce"
  });
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));

  let bad = 0;

  for (const tab of TABS) {
    for (const theme of ["light", "dark"]) {
      await page.goto(`${TARGET}?tab=${tab.key}&theme=${theme}`, { waitUntil: "load" });
      await page.evaluate(() => document.fonts.ready);
      await page.waitForTimeout(250);

      const rep = await page.evaluate((cfg) => {
        const out = { issues: [], boxes: {} };
        const de = document.documentElement;

        /* 1. 溢出：文档与面板两处都不许有 */
        out.docOverflowY = de.scrollHeight - de.clientHeight;
        if (de.scrollWidth > de.clientWidth + 1) {
          out.issues.push(`文档水平溢出 ${de.scrollWidth - de.clientWidth}px`);
        }
        const panel = document.querySelector(".panel");
        out.panelOverflow = panel.scrollHeight - panel.clientHeight;
        if (out.panelOverflow > 1) out.issues.push(`面板内溢出 ${out.panelOverflow}px（内容被裁）`);

        /* 2. 只查当前可见 pane 里的「非预期裁切」：ellipsis / 滚动容器是有意的 */
        const active = document.querySelector(".pane.is-active");
        if (!active) { out.issues.push("没有 is-active 的 pane"); return out; }
        active.querySelectorAll("*").forEach(el => {
          const cs = getComputedStyle(el);
          if (cs.display === "none" || cs.visibility === "hidden") return;
          const clips = el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1;
          if (!clips) return;
          const intentional = cs.textOverflow === "ellipsis" ||
            /auto|scroll/.test(cs.overflowY) || /auto|scroll/.test(cs.overflowX);
          if (!intentional) {
            out.issues.push(`裁切: ${el.className || el.tagName} (${el.scrollWidth}x${el.scrollHeight} in ${el.clientWidth}x${el.clientHeight})`);
          }
        });

        /* 3. 该 pane 的关键块必须在、且高度 > 0 */
        cfg.parts.forEach(sel => {
          const el = active.querySelector(sel);
          if (!el) { out.issues.push(`缺 ${sel}`); return; }
          const r = el.getBoundingClientRect();
          out.boxes[sel] = { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) };
          if (r.height < 8) out.issues.push(`${sel} 高 ${Math.round(r.height)}px`);
        });

        /* 4. 不许有外层顶栏；不许有残留筛选栏；页头不许再挂动作按钮 */
        if (document.querySelector(".topbar")) out.issues.push("外层顶栏仍存在");
        if (document.querySelectorAll(".nav-item, .b-nav-item").length) out.issues.push("顶栏导航残留");
        if (document.querySelector(".filters, .frow, .fnote")) out.issues.push("左侧筛选栏残留");

        /* 4a. 页头动作下沉是这一版的核心改动，必须真沉下去：
              .panel-head 里不得再有任何按钮（.btn / .iconbtn / .cm-actions）。 */
        const head = document.querySelector(".panel-head");
        if (document.querySelector(".cm-actions")) out.issues.push("页头仍有 .cm-actions 动作容器");
        const headBtns = head ? head.querySelectorAll("button, .btn, .iconbtn") : [];
        if (headBtns.length) {
          out.issues.push(`页头仍有 ${headBtns.length} 个动作按钮（应为 0）`);
        }
        /* 但页头不能因此空掉右侧：身份块 + 尾巴要能撑住一行。
           .cm-tail 可以不存在（窄屏），存在时它必须在页头内且右端贴近页头右边。 */
        const tail = document.querySelector(".cm-tail");
        if (head && tail) {
          const tb = tail.getBoundingClientRect();
          const hb = head.getBoundingClientRect();
          if (tb.right > hb.right + 1) out.issues.push(".cm-tail 超出页头");
          out.headTailGap = Math.round(hb.right - tb.right);
          if (out.headTailGap > 40) {
            out.issues.push(`页头右侧空 ${out.headTailGap}px（未配平，应 ≤ 24 内边距）`);
          }
        } else if (!tail) {
          out.issues.push("缺 .cm-tail（页头去掉动作后没有东西配平右侧）");
        }

        /* 4c. 四个沉下去的动作必须各自出现在该在的分区里 */
        if (cfg.key === "global") {
          const hero = active.querySelector(".scan-hero");
          const src = active.querySelector(".sources");
          const heroTxt = hero ? hero.textContent : "";
          const srcTxt = src ? src.textContent : "";
          if (!/暂停/.test(heroTxt)) out.issues.push("扫描任务卡里没有「暂停」");
          if (!/停止/.test(heroTxt)) out.issues.push("扫描任务卡里没有「停止」");
          if (!/添加扫描源/.test(srcTxt)) out.issues.push("扫描源卡里没有「添加扫描源」");
          if (!src || !src.querySelector(".iconbtn[aria-label=\"扫描性能设置\"]")) {
            out.issues.push("扫描源卡里没有「性能设置」图标按钮");
          }
          /* 主操作仍应只有一个：「开始扫描」。暂停/停止不能是 primary */
          const prim = active.querySelectorAll(".btn-primary");
          out.primaryCount = prim.length;
          if (prim.length !== 1) out.issues.push(`主按钮 ${prim.length} 个（应 1：开始扫描）`);
        }

        /* 5. tab 条：4 枚、恰好 1 枚选中、且选中的正是本页 */
        const items = Array.from(document.querySelectorAll(".subnav-item"));
        out.tabLabels = items.map(a => a.textContent.replace(/\s+/g, " ").trim());
        const act = items.filter(a => a.classList.contains("is-active"));
        out.tabActive = act.map(a => a.textContent.replace(/\s+/g, " ").trim());
        if (items.length !== 4) out.issues.push(`tab ${items.length} 枚（应 4）`);
        if (act.length !== 1) out.issues.push(`选中 ${act.length} 枚（应 1）`);
        if (act[0] && act[0].getAttribute("data-tab") !== cfg.key) {
          out.issues.push(`高亮了「${act[0].getAttribute("data-tab")}」，但当前是「${cfg.key}」`);
        }
        const expect = ["全局扫描", "重复清理", "入库体检", "扫描分组工具"];
        expect.forEach((e, i) => {
          const got = out.tabLabels[i] || "";
          if (got.indexOf(e) !== 0) out.issues.push(`tab[${i}] 应为「${e}」，实际「${got}」`);
        });

        /* 6. tab 条几何：夹在页头与正文之间、单行、不裁 */
        const subnav = document.querySelector(".subnav");
        const headEl = document.querySelector(".panel-head");
        const body = document.querySelector(".panel-body");
        const nb = subnav.getBoundingClientRect();
        const hb = headEl.getBoundingClientRect();
        const bb = body.getBoundingClientRect();
        out.tabGeom = { y: Math.round(nb.y), h: Math.round(nb.height) };
        if (nb.top < hb.bottom - 1) out.issues.push("tab 条跑到页头里了");
        if (nb.bottom > bb.top + 1) out.issues.push("tab 条跑到正文里了");
        if (nb.height > 44) out.issues.push(`tab 条高 ${Math.round(nb.height)}px（单行应 ≤44）`);
        if (subnav.scrollWidth > subnav.clientWidth + 1) {
          out.issues.push(`tab 条被裁 ${subnav.scrollWidth}>${subnav.clientWidth}`);
        }

        /* 7. 主操作按钮必须在视口内 */
        active.querySelectorAll(".btn-primary").forEach(b => {
          const r = b.getBoundingClientRect();
          if (r.bottom > 900 || r.top < 0) {
            out.issues.push(`主操作出视口: ${b.textContent.trim()} bottom=${Math.round(r.bottom)}`);
          }
        });

        /* 8. 灯号：读数条必须是 5 格（四个分区各自一套，不能让某一页漏装） */
        const ros = active.querySelectorAll(".ro").length;
        out.readoutCols = ros;
        if (ros !== 5) out.issues.push(`读数格 ${ros}（应 5）`);

        return out;
      }, { key: tab.key, parts: PANE_PARTS[tab.key] });

      const bads = rep.issues;
      if (bads.length) bad += bads.length;

      console.log(`\n===== ${tab.name} · ${theme} =====`);
      console.log(`  溢出: 文档 ${rep.docOverflowY}px / 面板 ${rep.panelOverflow}px · 读数格 ${rep.readoutCols} · tab 高 ${rep.tabGeom.h}px`);
      console.log(`  页头：动作按钮 0 个 · 右侧余量 ${rep.headTailGap != null ? rep.headTailGap + "px" : "-"}` +
        (rep.primaryCount != null ? ` · 主按钮 ${rep.primaryCount} 个` : ""));
      console.log(`  tab: ${rep.tabLabels.join(" | ")}`);
      console.log(`  选中: ${rep.tabActive.join(",")}`);
      Object.entries(rep.boxes).forEach(([k, v]) =>
        console.log(`    ${k.padEnd(14)} x=${String(v.x).padStart(4)} y=${String(v.y).padStart(4)} w=${String(v.w).padStart(4)} h=${String(v.h).padStart(3)}`));
      if (bads.length) { console.log("  问题:"); bads.forEach(i => console.log("    ! " + i)); }
      else console.log("  无版面问题");
    }
  }

  /* 窄屏兜底：双击打开时窗口可能不是 1440（每页都过一遍） */
  for (const tab of TABS) {
    for (const w of [1280, 1024, 820]) {
      await page.goto(`${TARGET}?tab=${tab.key}`, { waitUntil: "load" });
      await page.setViewportSize({ width: w, height: 900 });
      await page.waitForTimeout(180);
      const r = await page.evaluate(() => {
        const de = document.documentElement;
        return { x: de.scrollWidth - de.clientWidth, y: de.scrollHeight - de.clientHeight };
      });
      console.log(`窄屏 ${tab.key} @${w}: 水平 ${r.x}px, 垂直 ${r.y}px`);
      if (r.x > 1) { bad++; console.log("  ! 水平溢出"); }
    }
  }

  await browser.close();
  if (errors.length) { console.log("\npageerror:", errors); process.exitCode = 1; }
  console.log(bad ? `\n总计 ${bad} 个问题` : "\n全部检查通过");
  if (bad) process.exitCode = 1;
})().catch(e => { console.error(e); process.exit(1); });
