// 智慧相册 · 小组件优化稿截图
// 用法：node shot-widgets.cjs [--only=08] [--theme=light|dark]
// 输出：shots/<编号>-<名>-<主题>.png（2x） + shots/all-<主题>.png（1x 长图）
const path = require("path");
const fs = require("fs");

function loadPlaywright() {
  try { return require("playwright"); } catch {}
  const root = path.resolve(__dirname, "../..");
  return require(path.join(root, "node_modules", "playwright"));
}

const { chromium } = loadPlaywright();

const BOARD_NAMES = {
  "01": "header",
  "02": "band",
  "03": "library",
  "04": "months",
  "05": "albums-faces",
  "06": "place-years",
  "07": "today-recent",
  "08": "category-overview",
  "09": "category-detail",
  "10": "people",
  "11": "person-photos",
  "12": "location",
  "13": "location-photos",
};

const args = process.argv.slice(2);
const only = (args.find((a) => a.startsWith("--only=")) || "").split("=")[1] || "";
const themeArg = (args.find((a) => a.startsWith("--theme=")) || "").split("=")[1] || "";
const themes = themeArg ? [themeArg] : ["light", "dark"];

const url = "file://" + path.resolve(__dirname, "widgets.html").replace(/\\/g, "/");
const outDir = path.join(__dirname, "shots");
fs.mkdirSync(outDir, { recursive: true });

async function settle(page) {
  await page.evaluate(async () => {
    await Promise.all(
      Array.from(document.images).map((img) =>
        img.complete ? Promise.resolve() : new Promise((r) => { img.onload = img.onerror = r; })
      )
    );
    if (document.fonts && document.fonts.ready) await document.fonts.ready;
  });
}

(async () => {
  const browser = await chromium.launch();
  let failed = 0;

  for (const theme of themes) {
    const ctx = await browser.newContext({
      viewport: { width: 1440, height: 1000 },
      deviceScaleFactor: 2,
      reducedMotion: "reduce",
    });
    const page = await ctx.newPage();
    page.on("console", (m) => {
      if (m.type() === "error" || m.type() === "warning") {
        const t = m.text();
        if (!/favicon|net::ERR_FILE_NOT_FOUND/i.test(t)) console.log(`[console.${m.type()}]`, t);
      }
    });
    page.on("pageerror", (e) => { failed++; console.log("[pageerror]", e.message); });

    await page.goto(`${url}?theme=${theme}`, { waitUntil: "load" });
    await settle(page);

    const boards = await page.$$eval("[data-board]", (els) =>
      els.map((el) => ({
        no: el.getAttribute("data-board"),
        broken: Array.from(el.querySelectorAll("img")).filter((i) => !i.naturalWidth).length,
      }))
    );

    for (const b of boards) {
      if (b.broken) { failed++; console.log(`board ${b.no}: ${b.broken} 张图片未加载`); }
      if (only && b.no !== only) continue;
      const name = BOARD_NAMES[b.no] || b.no;
      const file = path.join(outDir, `${b.no}-${name}-${theme}.png`);
      const el = page.locator(`[data-board="${b.no}"]`);
      await el.scrollIntoViewIfNeeded();
      await el.screenshot({ path: file, animations: "disabled" });
      console.log("write", path.relative(process.cwd(), file));
    }

    if (!only) {
      // 长图用 1x，避免 13000px 级别的位图
      const tallCtx = await browser.newContext({
        viewport: { width: 1440, height: 1200 },
        deviceScaleFactor: 1,
        reducedMotion: "reduce",
      });
      const p2 = await tallCtx.newPage();
      await p2.goto(`${url}?theme=${theme}`, { waitUntil: "load" });
      await settle(p2);
      const file = path.join(outDir, `all-${theme}.png`);
      await p2.screenshot({ path: file, fullPage: true });
      console.log("write", path.relative(process.cwd(), file));
      await tallCtx.close();
    }

    await ctx.close();
  }

  await browser.close();
  console.log(failed ? `完成，但有 ${failed} 个问题` : "完成，无报错");
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
