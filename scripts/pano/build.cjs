// 组装最终单文件 HTML：_pano/data.json + _pano/notes.json → 项目根「PhotoMangementSys-全部页面总览.html」
// 用法：node _pano_build.cjs
const fs = require("fs");

const FRAME_W = 1280;
const FRAME_H = 800;

const data = JSON.parse(fs.readFileSync("_pano/data.json", "utf8"));
const notes = JSON.parse(fs.readFileSync("_pano/notes.json", "utf8"));

// ---------- 工具 ----------
const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

async function fetchInline(url) {
  try {
    const base = url.startsWith("/") ? "http://localhost:1420" + url : url;
    const r = await fetch(base);
    if (!r.ok) return null;
    const buf = Buffer.from(await r.arrayBuffer());
    if (buf.length > 2.5 * 1024 * 1024) return null; // >2.5MB 跳过
    const ext = (base.split("?")[0].split(".").pop() || "").toLowerCase();
    const mime = { jpg: "image/jpeg", jpeg: "image/jpeg", png: "image/png", webp: "image/webp", gif: "image/gif", svg: "image/svg+xml", woff2: "font/woff2", woff: "font/woff", ttf: "font/ttf", otf: "font/otf", css: "text/css" }[ext] || "application/octet-stream";
    return `data:${mime};base64,${buf.toString("base64")}`;
  } catch (e) { return null; }
}

// ---------- CSS 处理 ----------
async function buildCss() {
  let css = data.css;
  // 1) viewport 单位换算：1vh=8px(800 高)、1vw=12.8px(1280 宽)
  css = css
    .replace(/(-?[\d.]+)(dvh|svh|lvh)\b/g, (_, n) => `calc(${n} * 8px)`)
    .replace(/(-?[\d.]+)(dvw|svw|lvw)\b/g, (_, n) => `calc(${n} * 12.8px)`)
    .replace(/(-?[\d.]+)vh\b/g, (_, n) => `calc(${n} * 8px)`)
    .replace(/(-?[\d.]+)vw\b/g, (_, n) => `calc(${n} * 12.8px)`);
  // 2) 内嵌 CSS 里 url(...) 的资源（跳过 data: 与已内嵌）
  const urls = new Set();
  const re = /url\(\s*["']?([^"')]+)["']?\s*\)/g;
  let m;
  while ((m = re.exec(css))) {
    const u = m[1];
    if (u && !u.startsWith("data:") && !u.startsWith("#")) urls.add(u);
  }
  console.log("css urls to inline:", urls.size);
  const map = {};
  for (const u of urls) {
    const d = await fetchInline(u);
    if (d) map[u] = d;
  }
  for (const [u, d] of Object.entries(map)) {
    css = css.split(u).join(d);
  }
  // 3) 删除残留 @import（避免运行时再拉外链）
  css = css.replace(/@import[^;]+;/g, "/* @import removed */");
  return css;
}

// ---------- 每页 HTML 处理：把 img src / 内联背景 URL 换成 base64 ----------
function buildPageHtml(pg) {
  let html = pg.app;
  const pairs = [];
  for (const [u, d] of Object.entries(pg.imgMap || {})) pairs.push([u, d]);
  for (const [bg, d] of Object.entries(pg.bgMap || {})) {
    const m = bg.match(/url\(["']?([^"')]+)["']?\)/);
    if (m) pairs.push([m[1], d]);
  }
  for (const [u, d] of pairs) {
    const variants = new Set([u, u.replace(/&/g, "&amp;"), encodeURI(u), u.replace(/&amp;/g, "&")]);
    for (const v of variants) {
      if (v && v.includes("data:")) continue;
      html = html.split(v).join(d);
    }
  }
  return html;
}

// ---------- 组装 ----------
(async () => {
  const css = await buildCss();
  console.log("css final length:", css.length);

  const sections = [];
  const navs = [];

  // 账号卡
  const acc = notes.account;

  notes.pages.forEach((p, i) => {
    const pg = data.pages[p.key];
    if (!pg) { console.log("!! missing page:", p.key); return; }
    const id = `pg-${p.key}`;
    const num = String(i + 1).padStart(2, "0");
    navs.push(`<a class="pn" href="#${id}"><b>${num}</b>${p.title}</a>`);

    const bodyClass = pg.bodyClass || "";
    const htmlClass = pg.htmlClass || "";
    const appHtml = buildPageHtml(pg);

    const backendRows = p.backend.map(([cmd, desc]) =>
      `<div class="bk"><code>${esc(cmd)}</code><span>${esc(desc)}</span></div>`
    ).join("\n");

    sections.push(`
<section class="pp" id="${id}">
  <div class="pp-head">
    <span class="pp-num">${num}</span>
    <div class="pp-titles">
      <h2>${esc(p.title)}<code class="pp-route">${esc(p.route)}</code></h2>
      <p>${esc(p.subtitle)}</p>
    </div>
  </div>
  <div class="pf ${htmlClass} ${bodyClass}">
    <div class="pf-app">${appHtml}</div>
  </div>
  <div class="pp-doc">
    <p class="pp-desc">${esc(p.desc)}</p>
    <h4>后端功能（Tauri invoke 命令）</h4>
    <div class="bk-list">${backendRows}</div>
  </div>
</section>`);
  });

  const html = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>PhotoMangementSys · 全部页面总览</title>
<style>
/* ============ 应用真实 CSS（捕获于运行中的 WebView2，已做 vh/vw 静态化） ============ */
${css}

/* ============ 总览文档自身样式（pano- 前缀隔离） ============ */
html { scroll-behavior: smooth; scroll-padding-top: 64px; }
body.pano-doc {
  margin: 0; padding: 0;
  overflow: auto !important; height: auto !important; position: static !important;
  background: #0d0b16 !important; color: #e6e4f0 !important;
  font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif;
}
.pano-top {
  position: sticky; top: 0; z-index: 99999;
  background: rgba(16, 13, 28, 0.92); backdrop-filter: blur(14px);
  border-bottom: 1px solid rgba(255,255,255,0.1);
  padding: 10px 28px;
}
.pano-brand { display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap; }
.pano-brand h1 { margin: 0; font-size: 17px; color: #fff; letter-spacing: .5px; }
.pano-brand span { font-size: 12px; color: rgba(230,228,240,0.55); }
.pano-acct {
  margin-left: auto; display: flex; gap: 8px; align-items: center;
  font-size: 12.5px; color: #ffd88a;
}
.pano-acct code { background: rgba(255,216,138,0.12); border: 1px solid rgba(255,216,138,0.35); border-radius: 6px; padding: 2px 8px; color: #ffd88a; }
.pano-nav { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
.pn {
  display: inline-flex; align-items: center; gap: 6px; text-decoration: none;
  font-size: 12px; color: rgba(230,228,240,0.75);
  background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.12);
  padding: 4px 10px; border-radius: 999px; transition: all .15s;
}
.pn b { font-size: 10.5px; color: #8f7bff; font-weight: 600; }
.pn:hover { background: rgba(143,123,255,0.18); border-color: rgba(143,123,255,0.5); color: #fff; }
.pano-hero {
  max-width: 1280px; margin: 26px auto 8px; padding: 0 28px;
  font-size: 13px; line-height: 1.75; color: rgba(230,228,240,0.72);
}
.pano-hero b { color: #e6e4f0; }
.pano-hero code { background: rgba(143,123,255,0.14); border: 1px solid rgba(143,123,255,0.3); border-radius: 5px; padding: 1px 6px; color: #b7a9ff; font-size: 12px; }
.pano-wrap { max-width: 1336px; margin: 0 auto; padding: 10px 28px 80px; }

.pp { margin: 34px 0 10px; }
.pp-head { display: flex; align-items: center; gap: 14px; margin-bottom: 12px; }
.pp-num {
  font-size: 15px; font-weight: 700; color: #0d0b16;
  background: linear-gradient(135deg, #8f7bff, #5eead4);
  width: 40px; height: 40px; border-radius: 12px;
  display: grid; place-items: center; flex: none;
}
.pp-titles h2 { margin: 0; font-size: 18px; color: #fff; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.pp-route { font-size: 11.5px; font-weight: 400; color: #7dd3fc; background: rgba(125,211,252,0.1); border: 1px solid rgba(125,211,252,0.3); border-radius: 6px; padding: 2px 8px; }
.pp-titles p { margin: 3px 0 0; font-size: 12.5px; color: rgba(230,228,240,0.55); }

/* 窗口框：还原 1280×800 应用窗口，样式继承自真实 body class */
.pf {
  position: relative; width: ${FRAME_W}px; max-width: 100%; height: ${FRAME_H}px;
  border-radius: 14px; overflow: hidden;
  border: 1px solid rgba(255,255,255,0.16);
  box-shadow: 0 24px 70px rgba(0,0,0,0.55);
  background: #100d1c;
}
.pf-app { position: absolute; inset: 0; }
.pf-app #app { height: 100%; }

/* 说明卡 */
.pp-doc {
  margin-top: 14px; padding: 16px 20px;
  background: rgba(255,255,255,0.045); border: 1px solid rgba(255,255,255,0.1);
  border-radius: 12px;
}
.pp-doc h4 { margin: 14px 0 8px; font-size: 13px; color: #b7a9ff; letter-spacing: 1px; }
.pp-doc h4:first-child { margin-top: 0; }
.pp-desc { margin: 0; font-size: 13px; line-height: 1.8; color: rgba(230,228,240,0.82); }
.bk-list { display: flex; flex-direction: column; gap: 7px; }
.bk { display: flex; gap: 12px; align-items: baseline; }
.bk code {
  flex: none; min-width: 250px; max-width: 380px;
  font-family: Consolas, "Cascadia Code", monospace; font-size: 12px; color: #7dd3fc;
  background: rgba(125,211,252,0.08); border: 1px solid rgba(125,211,252,0.22);
  border-radius: 6px; padding: 3px 9px;
  word-break: break-all;
}
.bk span { font-size: 12.5px; line-height: 1.65; color: rgba(230,228,240,0.72); }
.pano-foot { text-align: center; padding: 40px 20px 60px; font-size: 12px; color: rgba(230,228,240,0.4); }
</style>
</head>
<body class="pano-doc">
<div class="pano-top">
  <div class="pano-brand">
    <h1>PhotoMangementSys · 全部页面总览</h1>
    <span>${notes.pages.length} 个页面 · DOM 与样式捕获自运行中的真实界面</span>
    <span class="pano-acct">演示账号 <code>${esc(acc.name)}</code> <code>${esc(acc.password)}</code> <code>${esc(acc.email)}</code></span>
  </div>
  <nav class="pano-nav">${navs.join("")}</nav>
</div>
<div class="pano-hero">
  本文档把应用的全部界面<b>渲染后的真实 DOM + 生效 CSS</b> 静态化到这一个文件，双击即可查看所有页面（无需启动应用）。
  每页下方附<b>后端功能说明</b>：列出该页通过 Tauri <code>invoke</code> 调用的核心命令与职责。
  ${esc(acc.note)}
  页面框按真实窗口 1280×800 还原；窗内滚动区可看到首屏形态，完整交互请运行应用本体。
</div>
<div class="pano-wrap">
${sections.join("\n")}
</div>
<div class="pano-foot">PhotoMangementSys · 页面总览文档 · 由界面捕获流水线生成（CDP 捕获渲染 DOM + styleSheets）</div>
</body>
</html>`;

  const out = "PhotoMangementSys-全部页面总览.html";
  fs.writeFileSync(out, html);
  const size = fs.statSync(out).size;
  console.log("WROTE", out, (size / 1024 / 1024).toFixed(2), "MB");
})();
