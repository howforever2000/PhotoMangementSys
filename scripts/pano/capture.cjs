// 全景捕获：逐页抓取渲染后的 DOM + CSS + 图片(base64)，写入 _pano/data.json
// 用法：node _pano_capture.cjs
const { chromium } = require("playwright");
const fs = require("fs");

const BASE = "http://localhost:1420";
const OUT = "_pano";

if (!fs.existsSync(OUT)) fs.mkdirSync(OUT);

const fillByValue = async (page, selector, value) => {
  await page.evaluate(({ sel, val }) => {
    const el = document.querySelector(sel);
    if (!el) return false;
    const proto = Object.getPrototypeOf(el);
    const desc = Object.getOwnPropertyDescriptor(proto, "value");
    desc.set.call(el, val);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    return true;
  }, { sel: selector, val: value });
};

// 页面内捕获：canvas→img、图片转 base64、返回 DOM
const capturePage = (page) => page.evaluate(async () => {
  // 1) canvas 全部转成 img（保留尺寸与样式）
  document.querySelectorAll("canvas").forEach((c) => {
    try {
      const img = document.createElement("img");
      img.src = c.toDataURL("image/png");
      img.style.cssText = c.style.cssText;
      img.setAttribute("class", c.className);
      img.width = c.width;
      img.height = c.height;
      c.replaceWith(img);
    } catch (e) { /* 跨域 canvas 忽略 */ }
  });

  // 2) 收集 <img> 的 src
  const imgUrls = [...new Set(
    [...document.querySelectorAll("img")]
      .map((i) => i.getAttribute("src") || "")
      .filter((s) => s && !s.startsWith("data:") && !s.startsWith("blob:"))
  )];

  // 3) 收集内联背景图
  const bgSet = new Set();
  document.querySelectorAll("*").forEach((el) => {
    const b = getComputedStyle(el).backgroundImage;
    if (b && b !== "none" && b.includes("url(")) bgSet.add(b);
  });

  const toData = async (u) => {
    try {
      const r = await fetch(u, { mode: "cors" });
      if (!r.ok) return null;
      const blob = await r.blob();
      if (blob.size > 3 * 1024 * 1024) return null; // 单图 >3MB 跳过
      return await new Promise((res) => {
        const fr = new FileReader();
        fr.onload = () => res(fr.result);
        fr.onerror = () => res(null);
        fr.readAsDataURL(blob);
      });
    } catch (e) { return null; }
  };

  // 4) img → base64（每页上限 48 张）
  const imgMap = {};
  let n = 0;
  for (const u of imgUrls) {
    if (n >= 48) break;
    const d = await toData(u);
    if (d) { imgMap[u] = d; n++; }
  }

  // 5) 背景图 url(...) → base64
  const bgMap = {};
  for (const b of bgSet) {
    const m = b.match(/url\(["']?([^"')]+)["']?\)/);
    if (!m) continue;
    const d = await toData(m[1]);
    if (d) bgMap[b] = b.replace(m[1], d);
  }

  return {
    app: document.getElementById("app").outerHTML,
    htmlClass: document.documentElement.className,
    bodyClass: document.body.className,
    imgMap,
    bgMap,
    bodyH: document.body.scrollHeight,
  };
});

(async () => {
  const browser = await chromium.connectOverCDP("http://127.0.0.1:9222");
  const ctx = browser.contexts()[0];
  let page = ctx.pages().find((p) => p.url().includes("1420"));
  if (!page) page = await ctx.newPage();

  const data = { pages: {}, css: "" };

  // ---------- 阶段一：登出，抓三个公开页 ----------
  await page.goto(BASE + "/home", { waitUntil: "domcontentloaded" }).catch(() => {});
  await page.waitForTimeout(1500);
  await page.evaluate(async () => {
    try { await window.__TAURI_INTERNALS__.invoke("logout"); } catch (e) {}
    location.href = "/login";
  });
  await page.waitForTimeout(2500);
  console.log("after logout URL:", page.url());

  // /login：填入 test / 044353 再抓
  await page.goto(BASE + "/login", { waitUntil: "domcontentloaded" }).catch(() => {});
  await page.waitForTimeout(2200);
  await fillByValue(page, 'input[placeholder="输入账户名或邮箱"]', "test");
  await fillByValue(page, 'input[placeholder="输入密码"]', "044353");
  await page.waitForTimeout(600);
  data.pages.login = await capturePage(page);
  console.log("captured login");

  // /register、/forgot-password
  for (const [name, path, wait] of [
    ["register", "/register", 2200],
    ["forgot-password", "/forgot-password", 2200],
  ]) {
    await page.goto(BASE + path, { waitUntil: "domcontentloaded" }).catch(() => {});
    await page.waitForTimeout(wait);
    data.pages[name] = await capturePage(page);
    console.log("captured", name);
  }

  // ---------- 阶段二：登录 test / 044353 ----------
  const user = await page.evaluate(async () => {
    try {
      return await window.__TAURI_INTERNALS__.invoke("login", { input: { account: "test", password: "044353" } });
    } catch (e) { return { __err: String(e) }; }
  });
  console.log("LOGIN:", JSON.stringify(user));
  if (user && user.__err) { console.log("登录失败，中止"); process.exit(1); }

  // ---------- 阶段三：逐页抓取 ----------
  const routes = [
    ["home", "/home", 3500],
    ["albums", "/albums", 4500],
    ["scan", "/scan", 4500],
    ["scan-test", "/scan/test", 4500],
    ["smart", "/smart", 9000],
    ["timeline", "/timeline", 8000],
    ["memories", "/memories", 8000],
    ["collection", "/collection", 8000],
    ["search", "/search", 6000],
    ["workshop", "/workshop", 6500],
    ["workbench", "/workshop/workbench", 6500],
  ];

  for (const [name, path, wait] of routes) {
    await page.goto(BASE + path, { waitUntil: "domcontentloaded", timeout: 30000 }).catch((e) => console.log("goto fail", path, e.message));
    await page.waitForTimeout(wait);
    // 滚一屏促发懒加载，回顶
    await page.evaluate(() => window.scrollTo(0, 1000)).catch(() => {});
    await page.waitForTimeout(2200);
    await page.evaluate(() => window.scrollTo(0, 0)).catch(() => {});
    await page.waitForTimeout(900);
    data.pages[name] = await capturePage(page);
    console.log("captured", name, "bodyH=", data.pages[name].bodyH);
  }

  // 相册详情：第一个相册
  const albums = await page.evaluate(async () => {
    try { return await window.__TAURI_INTERNALS__.invoke("get_albums"); }
    catch (e) { return { __err: String(e) }; }
  });
  const list = Array.isArray(albums) ? albums : (albums && albums.albums) || [];
  console.log("ALBUMS:", list.length, list[0] ? JSON.stringify(list[0]).slice(0, 200) : "none");
  if (list.length && list[0].id) {
    await page.goto(BASE + `/album/${list[0].id}`, { waitUntil: "domcontentloaded" }).catch(() => {});
    await page.waitForTimeout(8000);
    await page.evaluate(() => window.scrollTo(0, 1000)).catch(() => {});
    await page.waitForTimeout(2500);
    await page.evaluate(() => window.scrollTo(0, 0)).catch(() => {});
    await page.waitForTimeout(1000);
    data.pages["album-detail"] = await capturePage(page);
    data.firstAlbumId = list[0].id;
    console.log("captured album-detail");
  }

  // ---------- 阶段四：汇总全部样式（此时所有路由的样式都已加载） ----------
  data.css = await page.evaluate(() => {
    let out = "";
    for (const sheet of document.styleSheets) {
      try {
        for (const rule of sheet.cssRules) out += rule.cssText + "\n";
      } catch (e) { /* 跨域 sheet 忽略 */ }
    }
    return out;
  });
  console.log("CSS length:", data.css.length);

  fs.writeFileSync(`${OUT}/data.json`, JSON.stringify(data, null, 1));
  console.log("ALL DONE, data.json written");
  await browser.close();
})();
