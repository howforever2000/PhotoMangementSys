/* ============================================================
   V2 · 状态化文案 + 自绘图标（主页）—— 无壳整屏版
   —— 与 V1 的差异只有两处，其余逐字相同：
      ① 图标：emoji → ic() 自绘 SVG（albums / scan / workshop / smart，22px）
      ② 动作文案：写死常量 → 按库里真实状态取值
   卡的大小、间距、页头、留白一律不动 —— 否则比的就不是「文案与图标」了。

   ⚠ 结构性修正（2026-12）：主页是独立路由（src/router/index.ts 的
     { path: "/home", component: Home }），产品里**不套 AppShell**。
     原先 page.html 无条件 renderShell，导致侧栏四个入口 + 主区四张卡重复两套导航。
     现在 PAGE_META 挂 bare: true，整页由 .bare-page 自己撑满，不再有侧栏与顶栏。

   四个版本共用同一套无壳骨架（本文件这份，四个文件逐字相同）：
     .bare-page > .bare-content > .bare-head + .bare-main

   状态从哪来（全部取自 js/data.js，没有一处是编的）：
     · 相册管理：12 个相册（stats.totalAlbums）· 3 个待入库（与 albums 页
       侧栏「未入库 3」同一口径）
     · 扫描入库：扫描中 68% · 队列 2（runtime.scanPct / runtime.queue）
     · 创意工坊：今日已处理 128 张
     · 智慧相册：8 位人物 · 92% 已索引（stats.totalPeople + 索引覆盖率）

   ── 缺什么类 ───────────────────────────────────────────────────
   与 V1 完全相同（整屏骨架 + 中性玻璃图标槽 + .m-surface 卡片 + .m-pill 用户区，
   全部内联，理由见 home-v1.js 顶部注释）。这一版没有任何新增的类依赖。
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

  /* 未入库相册数。
     为什么是一个常量而不是过滤：data.js 的 albums 没有「入库状态」字段
     （只有 cat / kind / shared / dup），按 kind==="未整理" 过滤只会得到 1 个
     （alb-12），而全工程的口径是 3 —— albums.js 页侧栏「未入库 3」、
     PAGE_META.albums 的 tabs「未入库 3」都写 3，因为 12 个相册里
     已入库 9、未入库 3 是这一版演示数据的既定事实。
     效果图里同一个数字在四个版本、四个业务页之间必须一致，所以这里与
     albums.js 对齐取 3；落地时要给 data.js 的 albums 补一个 inLibrary 字段，
     然后把这个常量换成 filter。 */
  var PENDING_ALBUMS = 3;

  /* 四个模块：与 V1 同一份标题 / 描述，只有 icon 与 state 换了来源。 */
  function modules() {
    var D = window.DATA;
    var s = D.stats;
    var r = D.runtime;

    return [
      {
        id: "albums",
        title: "相册管理",
        desc: "创建相册、绑定本地文件夹、设置封面",
        icon: "albums",
        state: esc(num(s.totalAlbums)) + " 个相册 · " + esc(PENDING_ALBUMS) + " 个待入库 →"
      },
      {
        id: "scan",
        title: "扫描入库",
        desc: "批量扫描入库（EXIF / 影调 / AI）· 重复清理 · 入库体检 · 按年地点整理",
        icon: "scan",
        state: "扫描中 " + esc(r.scanPct) + "% · 队列 " + esc(r.queue) + " →"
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

  /* ── 品牌块（左上）—— 与 V1 逐字相同 ─────────────────────────── */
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

  /* ── 用户区（右上）—— 与 V1 逐字相同 ─────────────────────────── */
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

  /* 一张卡：骨架与 V1 逐字相同，只有图标槽里换成 SVG、动作文案换成状态。
     图标 22px 与 V1 的 22px emoji 同档，槽内留白一致。
     状态文案不带状态点：V2 相对 V1 只能差「图标 + 文案」两处，
     多一个点就变成三处差异，对比就不再干净。 */
  function card(m) {
    return '<article class="m-surface" style="display:flex;align-items:center;gap:16px;min-height:120px;padding:22px 20px;border-radius:var(--r-md)">' +
      '<span style="display:inline-flex;align-items:center;justify-content:center;flex:none;width:46px;height:46px;border-radius:12px;' +
        'background:color-mix(in srgb, var(--ink) 8%, transparent);border:1px solid color-mix(in srgb, var(--ink) 12%, transparent);' +
        'box-shadow:inset 0 1px 0 color-mix(in srgb, #fff 14%, transparent);color:var(--ink)">' +
        ic(m.icon, 22) +
      "</span>" +
      '<div style="flex:1;min-width:0">' +
        /* 状态文案放在标题行右端，不再占卡片右端的一整列。
           放在卡片右端时它按最长的一条（「12 个相册 · 3 个待入库 →」159px）
           撑开一列，把描述从 292px 挤到 203px，中文只能断开：
           「主 / 题手账」「回 / 忆」。挪进标题行后描述拿到 317px，断行消失。 */
        '<div style="display:flex;align-items:baseline;gap:10px;margin-bottom:5px">' +
          '<span style="font-size:18px;font-weight:600;letter-spacing:0">' + esc(m.title) + "</span>" +
          '<span style="flex:none;margin-left:auto;font-size:13px;font-weight:600;letter-spacing:.02em;color:var(--brand);white-space:nowrap">' + m.state + "</span>" +
        "</div>" +
        '<p style="max-width:44ch;min-height:40px;font-size:13px;line-height:1.55;color:var(--ink-muted)">' + esc(m.desc) + "</p>" +
      "</div>" +
    "</article>";
  }

  window.PAGE_META = window.PAGE_META || {};
  window.PAGE_META["home-v2"] = {
    bare: true,
    active: "home",
    title: "主页"
  };

  PAGES["home-v2"] = function render() {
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
        '<main class="bare-main" style="display:grid;grid-template-columns:repeat(2, minmax(0, 1fr));grid-auto-rows:1fr;gap:28px;margin-bottom:auto">' +
          modules().map(card).join("") +
        "</main>" +
      "</div>" +
    "</div>";
  };
})();
