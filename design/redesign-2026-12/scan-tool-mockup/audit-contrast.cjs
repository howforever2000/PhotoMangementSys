/* ============================================================
   渲染像素对比度审计（WCAG 1.4.3）—— 背景板法
   用法：node audit-contrast.cjs

   为什么不能用「读 CSS 推算底色」：本页文字大量压在 linear-gradient 卡面、
   毛玻璃顶栏、以及 ::before/::after 材质层上，解析式模型必然漏层 → 假通过。

   为什么也不该「在元素框内取样」：中文首字从 x=0 起笔，框内取样会点到笔画本身；
   而「在框外贴边取样」在密集排版里会点到邻居的文字（实测把品牌副标量成
   rgb(16,20,24)、把用户角色量成用户名），两种都会给出假失败。

   正确做法（本脚本）：把整页文字的 color 全部 transparent 后再截一张
   纯背景板（文字不会画背景，所以背景像素完全不变），然后在元素框**内部**
   自由取样，取最坏情况。图标是 currentColor 描边，同样一起隐掉。
   ============================================================ */
"use strict";
const path = require("path");
const { pathToFileURL } = require("url");

function lp() {
  for (const x of ["../../../node_modules/playwright", "../../node_modules/playwright", "playwright"]) {
    try { return require(path.join(__dirname, x)); } catch (e) {}
  }
  try { return require("playwright"); } catch (e) {}
  throw new Error("no playwright");
}
const { chromium } = lp();
const TARGET = pathToFileURL(path.join(__dirname, "scan-tool.html")).href;

/* 这一版没有顶栏：导航 / 品牌 / 搜索 / 状态胶囊 / 用户全部已删，
   所以列表里不再有它们 —— 取而代之的是组件自己的页头三件（题名 / 读数 / 说明）
   与两个新按钮（暂停 / 停止）。留着旧条目只会得到一堆假失败“未找到”。

   按分区分组：某个选择器所在 pane 未激活时，该条会“未找到”。
   所以每条都带 tab 字段，只在该 tab 下去查。 */
const TARGETS = [
  /* —— 所有分区共有 —— */
  { tab: "*", sel: ".cm-title",                     name: "组件·题名" },
  { tab: "*", sel: ".cm-sub",                       name: "组件·状态读数" },
  { tab: "*", sel: ".cm-desc",                      name: "组件·说明" },
  { tab: "*", sel: ".panel-head .tag.tone-info",    name: "组件·扫描中标签" },
  /* 页头动作已下沉，原来这里的「暂停/停止/添加扫描源」三条不再属于页头。
     改成页头尾巴（配平用的读数），以及下沉后的三个新位置。 */
  { tab: "*", sel: ".cm-tail .mono",                name: "组件·页头尾巴读数" },
  { tab: "*", sel: ".cm-tail span:not(.mono)",      name: "组件·页头尾巴分隔" },
  { tab: "*", sel: ".subnav-item:not(.is-active) span:not(.sn-count)", name: "tab·未选中" },
  { tab: "*", sel: ".subnav-item.is-active span:not(.sn-count)", name: "tab·选中" },
  { tab: "*", sel: ".subnav-item:not(.is-active) .sn-count", name: "tab·计数未选中" },
  { tab: "*", sel: ".subnav-item.is-active .sn-count",       name: "tab·计数选中", optional: true },
  { tab: "*", sel: ".subnav-item.is-route span",            name: "tab·路由型" },
  { tab: "*", sel: ".ro-label",                      name: "读数·标签", optional: true },
  { tab: "*", sel: ".ro-value",                      name: "读数·数值(大字)", large: true, optional: true },
  { tab: "*", sel: ".ro-foot",                       name: "读数·脚注", optional: true },
  { tab: "*", sel: ".ro-foot b",                     name: "读数·脚注强调", optional: true },
  { tab: "*", sel: ".card-title",                    name: "卡片标题", optional: true },
  { tab: "*", sel: ".card-meta",                     name: "卡片元信息", optional: true },
  { tab: "*", sel: ".foot-read",                     name: "一脚读数", optional: true },
  { tab: "*", sel: ".btn-text",                      name: "文字按钮", optional: true },
  { tab: "*", sel: ".btn-ghost.is-sm",               name: "次要按钮(小)", optional: true },
  { tab: "*", sel: ".btn-secondary.is-sm",           name: "中性按钮(小)", optional: true },
  { tab: "*", sel: ".tag.tone-ok",                   name: "标签·已完成", optional: true },
  { tab: "*", sel: ".tag.tone-danger",               name: "标签·失败", optional: true },
  { tab: "*", sel: ".tag.tone-info",                 name: "标签·进行中", optional: true },
  { tab: "*", sel: ".tag.tone-neutral",              name: "标签·中性", optional: true },
  { tab: "*", sel: ".btn-primary.is-sm",             name: "主按钮(小)", optional: true },

  /* —— 全局扫描 —— */
  /* 下沉后的三个动作：暂停/停止在任务卡头，添加扫描源/性能设置在源卡头 */
  { tab: "global", sel: ".hero-acts .btn-ghost",     name: "任务卡·暂停按钮" },
  { tab: "global", sel: ".hero-acts .btn-outline",   name: "任务卡·停止按钮" },
  { tab: "global", sel: ".sources .btn-text",        name: "源卡·添加扫描源" },
  { tab: "global", sel: ".task-name",                name: "任务名" },
  { tab: "global", sel: ".task-path",                name: "任务路径" },
  { tab: "global", sel: ".stage span",               name: "阶段标签" },
  { tab: "global", sel: ".stage.is-current span",    name: "阶段·当前" },
  { tab: "global", sel: ".hero-kv dt",               name: "任务·键" },
  { tab: "global", sel: ".hero-kv dd",               name: "任务·值" },
  { tab: "global", sel: ".ring-label",               name: "环·标签" },
  { tab: "global", sel: ".ring-foot",                name: "环·脚注" },
  { tab: "global", sel: ".qh-title",                 name: "队列·标题" },
  { tab: "global", sel: ".qpath",                    name: "队列·路径" },
  { tab: "global", sel: ".src-name",                 name: "源·名" },
  { tab: "global", sel: ".src-path",                 name: "源·路径" },
  { tab: "global", sel: ".src-num",                  name: "源·张数" },
  { tab: "global", sel: ".src-state.is-on",          name: "源·在线" },
  { tab: "global", sel: ".src-state.is-warn",        name: "源·失败" },
  { tab: "global", sel: ".rhead span",               name: "表头" },
  { tab: "global", sel: ".rsrc-name",                name: "结果·来源名" },
  { tab: "global", sel: ".rtime",                    name: "结果·时间" },
  { tab: "global", sel: ".num.is-add",               name: "结果·新增" },
  { tab: "global", sel: ".num.is-bad",               name: "结果·失败数" },

  /* —— 重复清理 —— */
  { tab: "dedupe", sel: ".grp-name",                 name: "组·名" },
  { tab: "dedupe", sel: ".grp-sub",                  name: "组·说明" },
  { tab: "dedupe", sel: ".grp-num.is-big",           name: "组·可回收" },
  { tab: "dedupe", sel: ".cmp-meta",                 name: "对比·元信息" },
  { tab: "dedupe", sel: ".cmp-badge.is-keep",        name: "对比·保留徽标" },
  { tab: "dedupe", sel: ".cmp-badge.is-drop",        name: "对比·可删徽标" },
  { tab: "dedupe", sel: ".btn-danger-soft",          name: "危险软按钮" },
  { tab: "dedupe", sel: ".sec-title",                name: "小节标题" },

  /* —— 入库体检 —— */
  { tab: "health", sel: ".pill.is-on",               name: "胶囊·选中" },
  { tab: "health", sel: ".pill.is-danger",           name: "胶囊·需处理" },
  { tab: "health", sel: ".pill.is-warn",             name: "胶囊·有缺口" },
  { tab: "health", sel: ".pill:not(.is-on):not(.is-warn):not(.is-danger)", name: "胶囊·普通" },
  { tab: "health", sel: ".hc-name",                  name: "册·名" },
  { tab: "health", sel: ".hc-path",                  name: "册·路径" },
  { tab: "health", sel: ".hc-bl",                    name: "册·条标签" },
  { tab: "health", sel: ".hc-bv",                    name: "册·条读数" },

  /* —— 扫描分组工具 —— */
  { tab: "tool", sel: ".rule-label",                 name: "规则·标签" },
  { tab: "tool", sel: ".field .mono",                name: "规则·值" },
  { tab: "tool", sel: ".field.is-static .mono",      name: "规则·只读值" },
  { tab: "tool", sel: ".seg-mini span.is-on",        name: "分段·选中" },
  { tab: "tool", sel: ".seg-mini span:not(.is-on)",  name: "分段·未选中" },
  { tab: "tool", sel: ".tree-yr-name",               name: "树·年份" },
  { tab: "tool", sel: ".tree-yr-path",               name: "树·路径" },
  { tab: "tool", sel: ".tree-mo",                    name: "树·月份行" },
  { tab: "tool", sel: ".tree-mo .mono",              name: "树·月份" },
];

/* 隐掉一切「文字墨迹」：color 透明带走文字与 currentColor 图标；
   额外给 img 加透明（缩略图是照片，不属于背景材质） */
const INK_OFF = `*{color:transparent !important;text-shadow:none !important;
  -webkit-text-fill-color:transparent !important}
  img{opacity:0 !important}`;

(async () => {
  const browser = await chromium.launch();
  let fails = 0;
  let checks = 0;

  /* 外层循环 = 分区，内层 = 主题。每个组合单独开 context：
     对比度审计要把整页文字隐成 transparent 再截背景板，
     同一页面反复改会污染后面的测量。 */
  for (const tab of ["global", "dedupe", "health", "tool"]) {
  for (const theme of ["light", "dark"]) {
    /* 只查与该分区相关的条目（tab: "*" 或 tab 等于本分区）*/
    const targets = TARGETS.filter(t => t.tab === "*" || t.tab === tab);
    const ctx = await browser.newContext({
      viewport: { width: 1440, height: 900 }, deviceScaleFactor: 2, reducedMotion: "reduce"
    });
    const page = await ctx.newPage();
    await page.goto(`${TARGET}?tab=${tab}&theme=${theme}`, { waitUntil: "load" });
    await page.evaluate(() => document.fonts.ready);
    await page.waitForTimeout(300);

    /* 1) 先量墨色与排版信息（此时页面还没被改）*/
    const meta = await page.evaluate((targets) => {
      return targets.map(t => {
        /* 关键：先在**当前激活的 pane** 里找，找不到再回退到 document。
           两个坑都踩过：
             ① 只用 document.querySelector 会命中排在前面但 display:none 的
               pane，全部量到 0x0，每页报一堆“尺寸为 0”；
             ② 只用 active scope 又找不到外壳级的 .cm-title / .subnav，
               于是每页都报“未找到”。 */
        const act = document.querySelector(".pane.is-active");
        const el = (t.tab === "*"
          ? (act && act.querySelector(t.sel)) || document.querySelector(t.sel)
          : (act ? act.querySelector(t.sel) : null));
        if (!el) return { name: t.name, sel: t.sel, missing: true, optional: !!t.optional };
        const cs = getComputedStyle(el);
        const m = cs.color.match(/[\d.]+/g).map(Number);
        const r = el.getBoundingClientRect();

        /* 文字墨迹矩形：只取 **文本节点** 的矩形并集。
           不能用 selectNodeContents 直接取 —— 它会把带自己底色的子元素
           （状态圆点 .dot、按钮里的 svg 图标）也算进来，
           实测把「在线」量成 lime-on-lime 的 1:1、把主按钮量成偏暗的假失败。 */
        let tb = null;
        try {
          const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
          const rects = [];
          let n;
          while ((n = walker.nextNode())) {
            if (!n.nodeValue || !n.nodeValue.trim()) continue;
            const rg = document.createRange();
            rg.selectNodeContents(n);
            Array.from(rg.getClientRects())
              .filter(q => q.width > 1 && q.height > 1)
              .forEach(q => rects.push(q));
          }
          if (rects.length) {
            const left = Math.min(...rects.map(q => q.left));
            const top = Math.min(...rects.map(q => q.top));
            const right = Math.max(...rects.map(q => q.right));
            const bottom = Math.max(...rects.map(q => q.bottom));
            tb = { x: left, y: top, w: right - left, h: bottom - top };
          }
        } catch (e) { /* 回退到元素框 */ }

        return {
          name: t.name, sel: t.sel, ink: [m[0], m[1], m[2]], optional: !!t.optional,
          fontSize: parseFloat(cs.fontSize), weight: parseInt(cs.fontWeight, 10) || 400,
          box: { x: r.x, y: r.y, w: r.width, h: r.height }, textBox: tb, large: !!t.large
        };
      });
    }, targets);

    /* 2) 隐墨后截纯背景板 */
    await page.addStyleTag({ content: INK_OFF });
    await page.waitForTimeout(120);
    const plate = await page.screenshot({ type: "png" });
    const dataUrl = "data:image/png;base64," + plate.toString("base64");

    /* 3) 回页面用 canvas 采样（无需 Node 端 PNG 解码）*/
    const results = await page.evaluate(async ({ dataUrl, meta }) => {
      const img = new Image();
      await new Promise((res, rej) => { img.onload = res; img.onerror = rej; img.src = dataUrl; });
      const cv = document.createElement("canvas");
      cv.width = img.width; cv.height = img.height;
      const cx = cv.getContext("2d", { willReadFrequently: true });
      cx.drawImage(img, 0, 0);
      const sx = cv.width / window.innerWidth;
      const sy = cv.height / window.innerHeight;
      const at = (x, y) => {
        const d = cx.getImageData(
          Math.max(0, Math.min(cv.width - 1, Math.round(x * sx))),
          Math.max(0, Math.min(cv.height - 1, Math.round(y * sy))), 1, 1).data;
        return [d[0], d[1], d[2]];
      };
      const lum = c => {
        const f = v => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
        return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]);
      };
      const ratio = (a, b) => {
        const l1 = lum(a), l2 = lum(b);
        return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
      };

      return meta.map(m => {
        if (m.missing) return m;
        const { x, y, w, h } = m.box;
        if (w < 2 || h < 2) return { ...m, zero: true };

        /* 采样框用 **文字实际墨迹矩形**（Range 包围盒），而不是元素框：
           元素框包含圆角、边框、以及兄弟/子元素自带的底色圆点（状态点、
           按钮圆角与阴影），在框内取样会把它们当成“背景”，
           实测把在线状态量成 lime-on-lime 的 1:1、把主按钮量成 4.38 的假失败。
           文字矩形内部才是「字到底压在什么上面」的正确答案。 */
        const sx0 = m.textBox ? m.textBox.x : x;
        const sy0 = m.textBox ? m.textBox.y : y;
        const sw = m.textBox ? m.textBox.w : w;
        const sh = m.textBox ? m.textBox.h : h;

        /* 多条文字（如两行说明）的 Range 包围盒含行间空隙，那也属于背景，无害。
           垂直方向只取中段，避开行首行尾的抗锯齿与下划线类装饰。 */
        const samples = [];
        for (let iy = 0; iy <= 6; iy++) {
          for (let ix = 0; ix <= 10; ix++) {
            samples.push(at(
              sx0 + (sw - 1) * (ix / 10),
              sy0 + (sh - 1) * (0.2 + 0.6 * (iy / 6))
            ));
          }
        }
        const inkLum = lum(m.ink);
        const ls = samples.map(lum);
        /* 深字取最暗背景 = 最坏；浅字取最亮背景 = 最坏 */
        const worstLum = inkLum < 0.5 ? Math.min(...ls) : Math.max(...ls);
        const worstBg = samples[ls.indexOf(worstLum)];
        const worst = ratio(m.ink, worstBg);
        const large = m.large || m.fontSize >= 24 || (m.fontSize >= 18.66 && m.weight >= 700);
        const need = large ? 3 : 4.5;
        return {
          name: m.name, ink: m.ink, bg: worstBg, ratio: +worst.toFixed(2),
          need, size: m.fontSize, weight: m.weight, pass: worst >= need
        };
      });
    }, { dataUrl, meta });

    const TAB_NAME = { global: "全局扫描", dedupe: "重复清理", health: "入库体检", tool: "扫描分组工具" };
    console.log(`\n================ ${TAB_NAME[tab]} · ${theme} ================`);
    /* optional 的条目（共有组件）允许在某页不存在；但既然同时标了 tab:"*"，
       它一旦存在就仍是必检项，所以只有“未找到 / 尺寸为 0”才放过，
       FAIL 照样算。 */
    const bad = results.filter(r => {
      if (r.missing || r.zero) return !r.optional;
      return !r.pass;
    });
    for (const r of results) {
      if (r.missing) { console.log(`  ?? 未找到 ${r.name} (${r.sel})`); continue; }
      if (r.zero) { console.log(`  ?? 尺寸为 0：${r.name}`); continue; }
      console.log(`  ${r.pass ? "OK  " : "FAIL"} ${String(r.ratio).padStart(5)}:1 ≥${r.need}  ` +
        `${String(r.size).padStart(4)}px/${String(r.weight).padStart(3)}  ${r.name.padEnd(16)} ` +
        `rgb(${r.ink.join(",")}) on rgb(${r.bg.join(",")})`);
    }
    console.log(`  —— 不达标 ${bad.length} / ${results.length}`);
    fails += bad.length;
    checks += results.length;
    await ctx.close();
  }
  }

  await browser.close();
  console.log(fails ? `\n共 ${fails} 项不达标（共测 ${checks} 个采样点）`
                    : `\n全部达标（共测 ${checks} 个采样点）`);
  if (fails) process.exitCode = 1;
})().catch(e => { console.error(e); process.exit(1); });
