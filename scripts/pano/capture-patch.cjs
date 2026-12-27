// 补抓：albums（清除筛选）与 collection（带参数）
const { chromium } = require("playwright");
const fs = require("fs");

const BASE = "http://localhost:1420";
const OUT = "_pano";

const capturePage = (page) => page.evaluate(async () => {
  document.querySelectorAll("canvas").forEach((c) => {
    try {
      const img = document.createElement("img");
      img.src = c.toDataURL("image/png");
      img.style.cssText = c.style.cssText;
      img.setAttribute("class", c.className);
      img.width = c.width;
      img.height = c.height;
      c.replaceWith(img);
    } catch (e) {}
  });
  const imgUrls = [...new Set(
    [...document.querySelectorAll("img")]
      .map((i) => i.getAttribute("src") || "")
      .filter((s) => s && !s.startsWith("data:") && !s.startsWith("blob:"))
  )];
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
      if (blob.size > 3 * 1024 * 1024) return null;
      return await new Promise((res) => {
        const fr = new FileReader();
        fr.onload = () => res(fr.result);
        fr.onerror = () => res(null);
        fr.readAsDataURL(blob);
      });
    } catch (e) { return null; }
  };
  const imgMap = {};
  let n = 0;
  for (const u of imgUrls) {
    if (n >= 48) break;
    const d = await toData(u);
    if (d) { imgMap[u] = d; n++; }
  }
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

const scroll = async (page, y, wait) => {
  await page.evaluate((v) => window.scrollTo(0, v), y).catch(() => {});
  await page.waitForTimeout(wait);
};

(async () => {
  const browser = await chromium.connectOverCDP("http://127.0.0.1:9222");
  const ctx = browser.contexts()[0];
  let page = ctx.pages().find((p) => p.url().includes("1420"));
  if (!page) page = await ctx.newPage();

  const data = JSON.parse(fs.readFileSync(`${OUT}/data.json`, "utf8"));

  // ---------- albums：进页面后点「全部」清除「未入库」筛选 ----------
  await page.goto(BASE + "/albums", { waitUntil: "domcontentloaded" }).catch(() => {});
  await page.waitForTimeout(4000);
  // 点侧栏「全部」（入库分组里那个），再点「清除筛选」兜底
  const clicked = await page.evaluate(() => {
    const items = [...document.querySelectorAll("button.side-item")];
    const all = items.find((b) => b.textContent.trim().startsWith("全部"));
    if (all) { all.click(); return "side-all"; }
    const reset = document.querySelector(".main-reset") || document.querySelector(".empty-action");
    if (reset) { reset.click(); return "reset"; }
    return "none";
  });
  console.log("albums click:", clicked);
  await page.waitForTimeout(4000);
  await scroll(page, 900, 2000);
  await scroll(page, 0, 900);
  data.pages.albums = await capturePage(page);
  console.log("captured albums v2, bodyH=", data.pages.albums.bodyH);

  // ---------- collection：带参数 ----------
  await page.goto(BASE + "/collection?type=recent", { waitUntil: "domcontentloaded" }).catch(() => {});
  await page.waitForTimeout(8000);
  await scroll(page, 900, 2500);
  await scroll(page, 0, 1000);
  data.pages.collection = await capturePage(page);
  console.log("captured collection v2, bodyH=", data.pages.collection.bodyH);

  fs.writeFileSync(`${OUT}/data.json`, JSON.stringify(data, null, 1));
  console.log("PATCH DONE");
  await browser.close();
})();
