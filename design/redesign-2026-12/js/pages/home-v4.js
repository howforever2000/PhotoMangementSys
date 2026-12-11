/* ============================================================
   V4 · V2 + 一条下一步提示（主页）—— 无壳整屏版
   —— 与 V2 的差异只有一处：卡片网格下方多一条极轻的提示行，
      **只显示一条**最相关的建议。不是通知中心，不是待办列表。
   卡片本身（尺寸、文案、图标、间距）与 V2 逐字相同。

   为什么只放一条、且放在网格下方而不是卡片里：
     · 放一条 → 它读作「建议」，用户不会去「管理」它；放三条 → 立刻变成待办清单，
       主页就从一个入口页变成了工作台，简洁的前提被推翻。
     · 放网格下方 → 卡片仍是四等权的入口，没有被某条建议抢走注意力；
       视线走完四个入口自然落到这一行，顺序对了。

   ⚠ 结构性修正（2026-12）：主页是独立路由（src/router/index.ts 的
     { path: "/home", component: Home }），产品里**不套 AppShell**。
     原先 page.html 无条件 renderShell，导致侧栏四个入口 + 主区四张卡重复两套导航。
     现在 PAGE_META 挂 bare: true，整页由 .bare-page 自己撑满，不再有侧栏与顶栏。

   提示取哪一条：库里有四条候选（48 张重复 / 34 张模糊 / 3 个待命名人物 /
   96 张没有地点），选重复照片 —— 它同时是「可回收 6.2 GB」，
   是唯一一条既省空间又有明确终点的建议。
   数字取自 data.js：albums 里「待整理 · 手机导入」dup = 31，
   stats.dupBytes = 6.2 GB，两处口径一致。

   ── 缺什么类 ───────────────────────────────────────────────────
   与 V2 相同，另加一处：
   缺 .hint-row（一条带上发丝线、12.5px 的提示行）。
   这里用 .row（横向排列 + 8px 间距）+ .eyebrow（11.5px 眉标）+
   .page-desc（13px / ink-muted）+ 品牌色动作文案拼出来。
   代价：没有那条分隔线，提示行与网格之间只靠 16px 留白区分。
   实测观感偏轻但足够 —— 加上分隔线反而会把「一条建议」画成一个板块，
   与「极轻」的要求相反。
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

  /* 四个模块：与 V2 完全同一份（同一处 data.js 取值，同一套图标与文案） */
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

  /* 一张卡：与 V2 的卡逐字相同 */
  function card(m) {
    return '<article class="m-surface" style="display:flex;align-items:center;gap:16px;min-height:120px;padding:22px 20px;border-radius:var(--r-md)">' +
      '<span style="display:inline-flex;align-items:center;justify-content:center;flex:none;width:46px;height:46px;border-radius:12px;' +
        'background:color-mix(in srgb, var(--ink) 8%, transparent);border:1px solid color-mix(in srgb, var(--ink) 12%, transparent);' +
        'box-shadow:inset 0 1px 0 color-mix(in srgb, #fff 14%, transparent);color:var(--ink)">' +
        ic(m.icon, 22) +
      "</span>" +
      '<div style="flex:1;min-width:0">' +
        /* 状态文案放在标题行右端，不再占卡片右端的一整列（理由同 home-v2.js）。 */
        '<div style="display:flex;align-items:baseline;gap:10px;margin-bottom:5px">' +
          '<span style="font-size:18px;font-weight:600;letter-spacing:0">' + esc(m.title) + "</span>" +
          '<span style="flex:none;margin-left:auto;font-size:13px;font-weight:600;letter-spacing:.02em;color:var(--brand);white-space:nowrap">' + m.state + "</span>" +
        "</div>" +
        '<p style="max-width:44ch;min-height:40px;font-size:13px;line-height:1.55;color:var(--ink-muted)">' + esc(m.desc) + "</p>" +
      "</div>" +
    "</article>";
  }

  /* 唯一的那一条建议：先说是什么（重复待清理），再说值多少（6.2 GB 可回收），
     最后给动作。数字全部来自 data.js，换数据这行自己会变。 */
  function hintRow() {
    var D = window.DATA;
    var a = D.albums.filter(function (x) { return /待整理/.test(x.name); })[0];
    var dup = a ? a.dup : 0;

    return '<div class="row" style="gap:10px;margin-top:16px">' +
      /* 眉标不用 .eyebrow：它的 --ink-faint 落在画布上只有 2.4:1，低于正文 4.5:1。
         升一档到 --ink-muted（同一套令牌，不引新色）。 */
      '<span class="eyebrow" style="color:var(--ink-muted)">' + ic("info", 13) + "下一步</span>" +
      '<span style="font-size:13px;color:var(--ink-muted)">iPhone 导入有 ' + esc(dup) + " 张重复待清理 · " +
        esc(D.stats.dupBytes) + " 可回收</span>" +
      '<span style="font-size:13px;font-weight:600;color:var(--brand)">去处理 →</span>' +
    "</div>";
  }

  window.PAGE_META = window.PAGE_META || {};
  window.PAGE_META["home-v4"] = {
    bare: true,
    active: "home",
    title: "主页"
  };

  PAGES["home-v4"] = function render() {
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
        hintRow() +
      "</div>" +
    "</div>";
  };
})();
