// 验收：双击场景（file:// 协议）打开生成的 HTML，检查各页渲染
const { chromium } = require("playwright");
const path = require("path");

(async () => {
  const browser = await chromium.launch({ headless: true, channel: "msedge" });
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push("pageerror: " + e.message));
  page.on("console", (m) => { if (m.type() === "error") errors.push("console: " + m.text()); });

  const file = "file:///D:/YUAN HAO/Documents/PersonalIdeaProject/PhotoMangementSys/PhotoMangementSys-%E5%85%A8%E9%83%A8%E9%A1%B5%E9%9D%A2%E6%80%BB%E8%A7%88.html";
  await page.goto(file, { waitUntil: "load", timeout: 60000 });
  await page.waitForTimeout(3000);

  const stats = await page.evaluate(() => ({
    sections: document.querySelectorAll("section.pp").length,
    frames: document.querySelectorAll(".pf").length,
    navs: document.querySelectorAll(".pn").length,
    imgs: document.querySelectorAll(".pf img").length,
    imgsLoaded: [...document.querySelectorAll(".pf img")].filter((i) => i.complete && i.naturalWidth > 0).length,
    imgsBroken: [...document.querySelectorAll(".pf img")].filter((i) => i.complete && i.naturalWidth === 0).length,
    title: document.title,
    docH: document.body.scrollHeight,
  }));
  console.log(JSON.stringify(stats, null, 2));

  // 每个页面 frame 的文字量（检查 DOM 是否真的渲染出内容）
  const texts = await page.evaluate(() =>
    [...document.querySelectorAll("section.pp")].map((s) => {
      const t = (s.querySelector(".pf")?.innerText || "").replace(/\s+/g, " ").trim();
      return { id: s.id, chars: t.length, head: t.slice(0, 60) };
    })
  );
  texts.forEach((t) => console.log(`${t.id}  ${String(t.chars).padStart(6)}  ${t.head}`));

  // 截三个关键页区域看看
  const shot = async (sel, name) => {
    const el = page.locator(sel).first();
    if (await el.count()) {
      await el.scrollIntoViewIfNeeded();
      await page.waitForTimeout(400);
      await el.screenshot({ path: `_pano/verify-${name}.png` });
      console.log("shot", name);
    }
  };
  await shot("#pg-home .pf", "home.png");
  await shot("#pg-albums .pf", "albums.png");
  await shot("#pg-login .pf", "login.png");
  await shot("#pg-timeline .pf", "timeline.png");
  await shot("#pg-workshop .pf", "workshop.png");

  console.log("ERRORS:", errors.length ? errors.slice(0, 10).join("\n") : "(none)");
  await browser.close();
})();
