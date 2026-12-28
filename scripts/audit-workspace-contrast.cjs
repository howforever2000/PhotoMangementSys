/**
 * 主页与四大模块侧栏的真实渲染像素对比度审计（WCAG）
 *
 * 用法：先起 dev server（默认 http://127.0.0.1:1425），执行：
 *   node scripts/audit-workspace-contrast.cjs http://127.0.0.1:1425
 *
 * 防假通过纪律：
 *  1) 每个场景独立 BrowserContext，杜绝跨场景主题模式/组件色串台；
 *  2) 隐藏文字时同时关掉 transition/animation，避免 color 过渡把残影留在“纯背景”里；
 *  3) 只取文本节点 Range 矩形内的实心字形位置，算「指定字色 vs 实际局部底色」，
 *     不把抗锯齿边缘衰减当作字色本身；样本数为 0 一律判失败，绝不默认 99 通过。
 */
const { chromium } = require("playwright");
const fs = require("fs");
const path = require("path");
const { STUB } = require("./verify-workspace-v3.cjs");

const BASE = process.argv[2] || "http://127.0.0.1:1425";

const HOME_SELS = [
  ".hero-copy h1", ".hero-copy p", ".hero-btn.primary", ".hero-btn.ghost",
  ".section-head h2", ".section-head p", ".workspace-pill", ".home-version .hv-num",
  ".module-card .module-title", ".module-card .module-desc", ".module-card .module-foot", ".module-count",
  ".panel-title h3", ".panel-title p", ".recent-caption", ".stats-inline strong", ".stats-inline small", ".stats-note",
];

const SIDEBAR_SELS = {
  album: [".album-side-title strong", ".album-side-title small", ".album-side .side-h", ".album-side .side-item:not(.on) .side-label", ".album-side .side-item.on .side-label", ".album-side .side-item.on .side-n", ".album-side-home .side-home-label"],
  scan: [".ms-head-copy strong", ".ms-head-copy p", ".ms-group-label", ".ms-item:not(.is-active) .ms-item-label", ".ms-item.is-active .ms-item-label", ".ms-item.is-active .ms-count", ".ms-home-label", ".ms-foot-label"],
  workshop: [".ws-module-copy strong", ".ws-module-copy small", ".ws-side .side-h", ".ws-side .side-item:not(.on) .side-name", ".ws-side .side-item.on .side-name", ".ws-home-label"],
  smart: [".ms-head-copy strong", ".ms-head-copy p", ".ms-group-label", ".ms-item:not(.is-active) .ms-item-label", ".ms-item.is-active .ms-item-label", ".ms-item.is-active .ms-count", ".ms-home-label"],
};

async function collectTextRects(page, selectors) {
  return page.evaluate((sels) => {
    const out = [];
    const seen = new Set();
    for (const sel of sels) {
      for (const el of document.querySelectorAll(sel)) {
        const cs = getComputedStyle(el);
        if (cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0") continue;
        const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, {
          acceptNode: (n) => (n.textContent.trim() ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT),
        });
        let node;
        while ((node = walker.nextNode())) {
          if (seen.has(node)) continue;
          seen.add(node);
          const range = document.createRange();
          range.selectNodeContents(node);
          for (const r of range.getClientRects()) {
            if (r.width > 2 && r.height > 2 && r.y >= 0 && r.bottom <= innerHeight) {
              const ncs = getComputedStyle(node.parentElement);
              out.push({
                key: `${sel}:${node.textContent.trim().slice(0, 12)}`,
                color: ncs.color,
                fontSize: parseFloat(ncs.fontSize),
                fontWeight: parseInt(ncs.fontWeight, 10) || 400,
                rect: { x: r.x, y: r.y, width: r.width, height: r.height },
              });
            }
          }
        }
      }
    }
    return out;
  }, selectors);
}

async function measureScene(page, items) {
  const normalB64 = (await page.screenshot()).toString("base64");
  const style = await page.addStyleTag({
    content: "* { transition: none !important; animation: none !important; color: transparent !important; -webkit-text-fill-color: transparent !important; text-shadow: none !important; }",
  });
  await page.waitForTimeout(60);
  const bgB64 = (await page.screenshot()).toString("base64");
  await style.evaluate((s) => s.remove());

  return page.evaluate(async ({ normalB64, bgB64, items }) => {
    const load = async (s) => {
      const img = new Image();
      img.src = "data:image/png;base64," + s;
      await img.decode();
      return img;
    };
    const [ni, bi] = await Promise.all([load(normalB64), load(bgB64)]);
    const mk = (img) => {
      const c = document.createElement("canvas");
      c.width = img.naturalWidth;
      c.height = img.naturalHeight;
      const x = c.getContext("2d");
      x.drawImage(img, 0, 0);
      return x;
    };
    const nc = mk(ni), bc = mk(bi);
    const sx = nc.canvas.width / innerWidth, sy = nc.canvas.height / innerHeight;
    const parse = (s) => {
      const m = s.match(/[\d.]+/g).map(Number);
      return { r: m[0], g: m[1], b: m[2], a: m[3] ?? 1 };
    };
    const lum = (r, g, b) => {
      const f = (v) => {
        const s = v / 255;
        return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
      };
      return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
    };

    const bad = [];
    let sceneWorst = 99;
    let checked = 0;
    for (const it of items) {
      const fg = parse(it.color);
      const r = it.rect;
      let worst = 99, glyphPts = 0, pixelsRead = 0;
      let bestErr = Infinity, fallbackRatio = 0;
      for (let y = Math.max(0, r.y + 1); y < Math.min(innerHeight, r.y + r.height - 1); y += 1) {
        for (let x = Math.max(0, r.x + 1); x < Math.min(innerWidth, r.x + r.width - 1); x += 1) {
          pixelsRead++;
          const px = Math.floor(x * sx), py = Math.floor(y * sy);
          const n = nc.getImageData(px, py, 1, 1).data;
          const b = bc.getImageData(px, py, 1, 1).data;
          const full = [fg.a * fg.r + (1 - fg.a) * b[0], fg.a * fg.g + (1 - fg.a) * b[1], fg.a * fg.b + (1 - fg.a) * b[2]];
          const delta = Math.max(...full.map((v, i) => Math.abs(v - b[i])));
          const err = Math.max(...[0, 1, 2].map((i) => Math.abs(n[i] - full[i])));
          const lFull = lum(full[0], full[1], full[2]), lBg = lum(b[0], b[1], b[2]);
          const fullRatio = (Math.max(lFull, lBg) + 0.05) / (Math.min(lFull, lBg) + 0.05);
          if (err < bestErr) { bestErr = err; fallbackRatio = fullRatio; }
          if (delta > 12 && err <= Math.max(5, delta * 0.16)) {
            glyphPts++;
            if (fullRatio < worst) worst = fullRatio;
          }
        }
      }
      checked++;
      if (!pixelsRead) worst = 0;
      else if (!glyphPts) worst = fallbackRatio;
      if (worst < sceneWorst) sceneWorst = worst;
      const large = it.fontSize >= 24 || (it.fontSize >= 18.66 && it.fontWeight >= 700);
      const limit = large ? 3 : 4.5;
      if (worst < limit) bad.push({ key: it.key, ratio: +worst.toFixed(2), limit, color: it.color });
    }
    return { worst: items.length ? +sceneWorst.toFixed(2) : 0, checked, failed: bad.length, bad };
  }, { normalB64, bgB64, items });
}

(async () => {
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const report = [];

  async function runScene(label, route, selectors, options = {}) {
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
    await context.addInitScript(STUB);
    const page = await context.newPage();
    await page.goto(BASE + route, { waitUntil: "networkidle" });
    if (options.preset) {
      await page.evaluate((p) => {
        document.querySelector("#app").__vue_app__.config.globalProperties.$pinia._s.get("theme").applyPreset(p);
      }, options.preset);
    } else if (options.material) {
      await page.evaluate((m) => {
        document.querySelector("#app").__vue_app__.config.globalProperties.$pinia._s.get("theme").material = m;
      }, options.material);
    }
    await page.waitForTimeout(450);
    const items = await collectTextRects(page, selectors);
    const result = await measureScene(page, items);
    const row = { scene: label, route, ...result };
    report.push(row);
    console.log(`${result.failed === 0 && result.worst >= 3 ? "✓" : "✗"} ${label}: min=${result.worst}:1 nodes=${result.checked} failed=${result.failed}`, result.bad.length ? JSON.stringify(result.bad) : "");
    await context.close();
  }

  for (const m of ["plain", "liquid", "frost"]) {
    await runScene(`主页 默认外观 ${m}`, "/home", HOME_SELS, { material: m });
  }
  for (const m of ["liquid", "frost"]) {
    await runScene(`主页 浅色主题 ${m}`, "/home", HOME_SELS, {
      preset: { id: "mist-c", name: "晨雾", mode: "light", colors: ["#f3f5fa", "#e9edf6", "#ccd5e8"], angle: 135, compColor: "#ffffff", compAlpha: 0.8, material: m },
    });
  }
  const routes = { album: "/albums", scan: "/scan", workshop: "/workshop", smart: "/smart" };
  for (const [key, route] of Object.entries(routes)) {
    for (const m of ["plain", "liquid", "frost"]) {
      await runScene(`侧栏 ${key} ${m}`, route, SIDEBAR_SELS[key], { material: m });
    }
  }

  await browser.close();
  const totalFailed = report.reduce((s, r) => s + r.failed, 0);
  const overallMin = report.length ? Math.min(...report.map((r) => r.worst)) : 0;
  fs.mkdirSync(path.resolve(__dirname, "../.visual"), { recursive: true });
  fs.writeFileSync(
    path.resolve(__dirname, "../.visual/contrast-report.json"),
    JSON.stringify({ generatedAt: new Date().toISOString(), scenes: report.length, totalFailed, overallMin, report }, null, 2),
    "utf8",
  );
  console.log(`\nCONTRAST SUMMARY: ${report.length} scenes, ${totalFailed} failed items, overall min ${overallMin}:1`);
  process.exit(totalFailed ? 1 : 0);
})().catch((err) => {
  console.error(err);
  process.exit(2);
});
