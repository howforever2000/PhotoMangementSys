/* ============================================================
   V3 · V2 + 空库主卡升格（主页）—— 无壳整屏版
   —— 场景：库还是空的（刚装完 / 换机 / 清空重来）。
      这时四个模块地位并不相等：没有照片，相册、工坊、智慧相册全是空壳，
      唯一有意义的动作是「把照片收进来」。所以扫描入库升格为主卡。

   与 V2 的差异只有一处：卡片网格的分配。
     V2：四张等权，2×2
     V3：主卡占满整行，其余三张排下方一行
   品牌头、用户区、页面留白、整屏骨架与 V2 逐字相同 —— 这是对比有效的前提。

   ⚠ 结构性修正（2026-12）：主页是独立路由（src/router/index.ts 的
     { path: "/home", component: Home }），产品里**不套 AppShell**。
     原先 page.html 无条件 renderShell，导致侧栏四个入口 + 主区四张卡重复两套导航。
     现在 PAGE_META 挂 bare: true，整页由 .bare-page 自己撑满，不再有侧栏与顶栏。

   文案为什么只改主卡那张：
     规格里写明「V3 = V2 + 空库主卡升格」，只换扫描入库这一张的动作文案
     （扫描中 68% → 首次入库）。其余三张保留 V2 的状态化文案，
     是为了让「主卡升格」的视觉差异不被文案差异污染。

   ── 缺什么类 ───────────────────────────────────────────────────
   与 V1/V2 相同（整屏骨架 + 中性玻璃图标槽 + 玻璃面卡片 + 玻璃药丸用户区，
   全部内联）。另外主卡需要「琥珀渐变主卡面」：
   .bento-hero 有这套渐变，但它自带 grid-column: span 8 / grid-row: span 2，
   放进本页的 3 列网格会把布局带歪，所以照它的配方内联：
     radial 琥珀 18% + radial 珍珠白 + linear 150deg #f8f1e2 → #fbfaf6 → #fbfcfb
   深色态对应 pages.css 里 :root[data-theme="dark"] .bento-hero 的那一组值。
   两套值由 render(ctx) 的 ctx.theme 选，不靠 CSS 变量 —— 本文件不允许新建 CSS，
   而内联样式写不了主题查询。
   主操作按钮直接借 .btn.btn-primary（唯一的主操作）。
   ============================================================ */
(function () {
  "use strict";

  var PAGES = (window.PAGES = window.PAGES || {});

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }
  function ic(name, size) { return window.icon(name, size || 16); }
  function num(n) {
    return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  }

  /* 未入库相册数：与 V2 同一个口径（3），理由见 home-v2.js 顶部注释。 */
  var PENDING_ALBUMS = 3;

  /* 三个「空库时还用不上」的模块：与 V2 同一份文案，图标也同一套 */
  function minorModules() {
    var D = window.DATA;
    var s = D.stats;

    return [
      {
        id: "albums",
        title: "相册管理",
        desc: "创建相册、绑定本地文件夹、设置封面",
        icon: "albums",
        state: esc(num(s.totalAlbums)) + " 个相册 · " + esc(PENDING_ALBUMS) + " 个待入库 →"
      },
      {
        id: "workshop",
        title: "创意工坊",
        desc: "图像压缩 · 文字提取 · 画质增强 · 主题手账",
        icon: "workshop",
        state: "今日已处理 128 张 →"
      },
      {
        id: "smart",
        title: "智慧相册",
        desc: "时间线、智能搜索、人物总览与回忆",
        icon: "smart",
        state: esc(s.totalPeople) + " 位人物 · 92% 已索引 →"
      }
    ];
  }

  /* ── 品牌块（左上）—— 与 V2 逐字相同 ─────────────────────────── */
  function brandBlock() {
    return '<div class="row" style="gap:13px;flex-wrap:nowrap">' +
      '<span class="brand-mark" style="width:42px;height:42px;border-radius:14px">' +
        '<span class="brand-dot"></span></span>' +
      '<div style="min-width:0">' +
        '<div style="display:flex;align-items:baseline;gap:9px;white-space:nowrap">' +
          '<span style="font-size:28px;font-weight:700;letter-spacing:.01em;line-height:1.1">栖影</span>' +
          '<span style="font-size:12.5px;font-weight:500;letter-spacing:.14em;text-transform:uppercase;opacity:.78">Luma Perch</span>' +
        "</div>" +
        '<div style="display:flex;align-items:center;margin-top:6px;font-size:13.5px;color:var(--ink-muted);white-space:nowrap">' +
          "影栖本机，静享私藏。" +
          '<span style="display:inline-block;width:1px;height:9px;margin:0 9px;background:currentColor;opacity:.42"></span>' +
          '<span style="font-size:11px;letter-spacing:.03em">Your memories perch locally.</span>' +
        "</div>" +
      "</div>" +
    "</div>";
  }

  /* ── 用户区（右上）—— 与 V2 逐字相同 ─────────────────────────── */
  function userBox() {
    var me = window.DATA.me;
    return '<div class="m-pill row" style="gap:2px;padding:6px 8px 6px 10px;border-radius:999px;flex-wrap:nowrap">' +
      '<span class="avatar is-ink is-32" aria-hidden="true">' + esc(me.initial) + "</span>" +
      '<span style="margin-left:7px;font-size:14px;font-weight:600;white-space:nowrap">' + esc(me.name) + "</span>" +
      '<span style="flex:none;width:8px"></span>' +
      '<span class="icon-btn" role="img" aria-label="主题 / 皮肤设置">' + ic("palette", 17) + "</span>" +
      '<span class="icon-btn" role="img" aria-label="设置">' + ic("settings", 17) + "</span>" +
      '<span class="icon-btn" role="img" aria-label="检查更新">' + ic("refresh", 17) + "</span>" +
      '<span style="flex:none;width:1px;height:20px;margin:0 6px;background:var(--line-strong)"></span>' +
      '<span class="btn btn-secondary m-pill" style="height:32px;padding:0 14px;border-radius:999px;font-size:12.5px">退出登录</span>' +
    "</div>";
  }

  /* 主卡：图标槽 + 建议标签 + 大标题 + 一句引导语 + 主操作按钮。
     引导语说清楚「为什么先做这件事」，而不是重复按钮上的字。
     琥珀渐变面用 style 里的 var(--hero-bg) 传值：深浅两态各一套配方。 */
  /* 主卡面：浅 / 深两套渐变，值分别照抄 pages.css 的 .bento-hero 与它的
     :root[data-theme="dark"] 覆盖（琥珀 18% / 15% 主调，珍珠白只做角落提亮）。 */
  var HERO_BG_LIGHT = "radial-gradient(120% 90% at 0% 0%, rgba(200, 145, 47, .18), transparent 58%)," +
    "radial-gradient(90% 80% at 100% 100%, rgba(255, 255, 255, .9), transparent 60%)," +
    "linear-gradient(150deg, #f8f1e2, #fbfaf6 55%, #fbfcfb)";
  var HERO_BG_DARK = "radial-gradient(120% 90% at 0% 0%, rgba(224, 178, 94, .15), transparent 58%)," +
    "linear-gradient(150deg, #241f16, #1a1c1d 60%, #16191a)";

  function heroCard(dark) {
    return '<article class="bare-hero" style="grid-column:1/-1;display:flex;flex-direction:column;gap:14px;' +
        'padding:22px 24px;border-radius:var(--r-md);border:1px solid var(--glass-line);' +
        'background:' + (dark ? HERO_BG_DARK : HERO_BG_LIGHT) + ';box-shadow:var(--edge-strong), var(--e2)">' +
      '<div class="row" style="gap:10px">' +
        '<span style="display:inline-flex;align-items:center;justify-content:center;flex:none;width:46px;height:46px;border-radius:12px;' +
          'background:color-mix(in srgb, var(--ink) 8%, transparent);border:1px solid color-mix(in srgb, var(--ink) 12%, transparent);' +
          'box-shadow:inset 0 1px 0 color-mix(in srgb, #fff 14%, transparent);color:var(--ink)">' +
          ic("scan", 22) + "</span>" +
        /* 徽标不用 .tone-info（琥珀字压在琥珀渐变主卡上只有 2:1），
           改用中性 .tag：ink-muted 字 + 中性底，落在两种主卡面都能读。 */
        '<span class="tag"><span class="tag-dot"></span>建议先做这个</span>' +
      "</div>" +
      '<div class="section-mark">' +
        /* 眉标不用 .eyebrow：它的 --ink-faint 落在琥珀主卡上只有 3.3:1，
           升一档到 --ink-muted（同一套令牌，不引新色）。 */
        '<span class="eyebrow" style="color:var(--ink-muted)">扫描入库</span>' +
        '<span class="page-title">把照片收进来</span>' +
      "</div>" +
      '<p class="page-desc">库还是空的。选一个文件夹开始第一次入库 —— 照片只读不搬，' +
        "EXIF、重复与模糊检测都在本机跑完，随时可以停。</p>" +
      '<div class="row">' +
        '<span class="btn btn-primary">' + ic("upload", 15) + "首次入库 · 把照片收进来 →</span>" +
      "</div>" +
    "</article>";
  }

  /* 小卡：与 V2 的卡逐字相同，只把网格列宽交给外层 3 列网格 */
  function minorCard(m) {
    return '<article class="m-surface" style="display:flex;flex-direction:column;justify-content:space-between;gap:14px;' +
        'min-height:176px;padding:22px 20px;border-radius:var(--r-md)">' +
      '<div class="row" style="gap:16px;flex-wrap:nowrap;align-items:flex-start">' +
        '<span style="display:inline-flex;align-items:center;justify-content:center;flex:none;width:46px;height:46px;border-radius:12px;' +
          'background:color-mix(in srgb, var(--ink) 8%, transparent);border:1px solid color-mix(in srgb, var(--ink) 12%, transparent);' +
          'box-shadow:inset 0 1px 0 color-mix(in srgb, #fff 14%, transparent);color:var(--ink)">' +
          ic(m.icon, 22) + "</span>" +
        /* 标题与图标同排，描述另起一行占满卡宽。
           描述不能和图标同排：那样文本列只剩 208px（312 − 20×2 − 46 − 16），
           「创建相册、绑定本地文件夹、设置封面」的末字会被挤到孤行（13px）。
           状态文案留在底部那一行 —— 它本就不占文本列的宽度，不是断行的原因。 */
        '<div style="flex:1;min-width:0">' +
          '<div style="font-size:18px;font-weight:600;letter-spacing:0">' + esc(m.title) + "</div>" +
        "</div>" +
      "</div>" +
      '<p style="font-size:13px;line-height:1.55;color:var(--ink-muted)">' + esc(m.desc) + "</p>" +
      '<div class="row"><span style="font-size:13px;font-weight:600;letter-spacing:.02em;color:var(--brand)">' +
        m.state + "</span></div>" +
    "</article>";
  }

  window.PAGE_META = window.PAGE_META || {};
  window.PAGE_META["home-v3"] = {
    bare: true,
    active: "home",
    title: "主页"
  };

  PAGES["home-v3"] = function render(ctx) {
    var dark = !!ctx && ctx.theme === "dark";

    return '<div class="bare-page" style="min-height:100vh;background:' +
        "radial-gradient(58% 46% at 90% 0%, var(--ambient-a), transparent 70%)," +
        "radial-gradient(48% 42% at 12% 100%, var(--ambient-b), transparent 70%)," +
        "var(--canvas)" +
      '">' +
      '<div class="bare-content" style="max-width:1040px;margin:0 auto;padding:96px 24px 88px;min-height:100vh;' +
        'display:flex;flex-direction:column;justify-content:flex-start">' +
        '<header class="bare-head" style="display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-bottom:44px">' +
          brandBlock() + userBox() +
        "</header>" +
        '<main class="bare-main" style="display:grid;grid-template-columns:repeat(3, minmax(0, 1fr));gap:28px;margin-bottom:auto">' +
          heroCard(dark) +
          minorModules().map(minorCard).join("") +
        "</main>" +
      "</div>" +
    "</div>";
  };
})();
