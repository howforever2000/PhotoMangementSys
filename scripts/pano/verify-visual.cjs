// 验收 v2：程序化视觉断言
const { chromium } = require("playwright");

(async () => {
  const browser = await chromium.launch({ headless: true, channel: "msedge" });
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const missing = [];
  page.on("response", (r) => { if (r.status() === 404) missing.push(r.url()); });

  await page.goto("file:///D:/YUAN HAO/Documents/PersonalIdeaProject/PhotoMangementSys/PhotoMangementSys-%E5%85%A8%E9%83%A8%E9%A1%B5%E9%9D%A2%E6%80%BB%E8%A7%88.html", { waitUntil: "load", timeout: 60000 });
  await page.waitForTimeout(2500);

  // 1) CSS 变量继承检查：每个 frame 上主题变量是否有值
  const vars = await page.evaluate(() => {
    const out = [];
    document.querySelectorAll(".pf").forEach((pf) => {
      const cs = getComputedStyle(pf);
      out.push({
        id: pf.closest("section").id,
        fg: cs.getPropertyValue("--fg").trim().slice(0, 24),
        bg: cs.getPropertyValue("--c-bg").trim().slice(0, 24),
        brand: cs.getPropertyValue("--brand").trim().slice(0, 24),
      });
    });
    return out;
  });
  console.log("== CSS 变量继承 ==");
  vars.forEach((v) => console.log(`${v.id.padEnd(20)} --fg=${(v.fg || "∅").padEnd(26)} --brand=${v.brand || "∅"}`));

  // 2) 内容覆盖率：每个 frame 5x5 采样 elementFromPoint
  const cover = await page.evaluate(() => {
    const out = [];
    document.querySelectorAll(".pf").forEach((pf) => {
      const r = pf.getBoundingClientRect();
      let hit = 0, total = 0;
      for (let x = 0.1; x <= 0.9; x += 0.2) {
        for (let y = 0.1; y <= 0.9; y += 0.2) {
          total++;
          const el = document.elementFromPoint(r.left + r.width * x, r.top + r.height * y);
          if (el && (pf.contains(el) || el === pf)) hit++;
        }
      }
      out.push({ id: pf.closest("section").id, hit, total });
    });
    return out;
  });
  console.log("\n== 内容覆盖（命中/25 采样点）==");
  cover.forEach((c) => console.log(`${c.id.padEnd(20)} ${c.hit}/${c.total}`));

  // 3) 每页可见文字元素数
  const vis = await page.evaluate(() => {
    const out = [];
    document.querySelectorAll(".pf").forEach((pf) => {
      let n = 0;
      pf.querySelectorAll("*").forEach((el) => {
        const r = el.getBoundingClientRect();
        if (r.width > 2 && r.height > 2 && el.offsetParent !== null) n++;
      });
      out.push({ id: pf.closest("section").id, n });
    });
    return out;
  });
  console.log("\n== 可见元素数 ==");
  vis.forEach((v) => console.log(`${v.id.padEnd(20)} ${v.n}`));

  console.log("\n== 404 资源 ==", missing.length ? missing : "(none)");
  await browser.close();
})();
