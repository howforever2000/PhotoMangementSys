/* ============================================================
   V1 · 现状对照（主页）—— 无壳整屏版
   —— 这一版的任务不是「设计」，是**当基准**：把当前产品主页原样搬进来，
      让 V2 / V3 / V4 的差异有东西可比。

   现状是什么（对照 src/views/Home.vue，2026-12 抓的一版）：
     · 2×2 四张等权玻璃卡，grid-auto-rows: 1fr（四张卡永远等高）
     · 每张卡 = 左侧 46px 中性玻璃图标槽（26px emoji）+ 标题 18px + 描述 13px
       + 右侧品牌色动作文案「打开相册 →」
     · 动作文案是写死的常量，不随库里状态变化

   ⚠ 结构性修正（2026-12）：主页在真实产品里是**独立路由**
     src/router/index.ts:  { path: "/home", name: "home", component: Home }
     它不套 AppShell —— src/views/Home.vue 的 .home-page 是 min-height:100vh
     的全屏页，页面上只有「左上品牌 + 右上用户区 + 2×2 四张卡」，
     没有左侧导航轨，也没有顶栏。
     效果图工程原先让 page.html 无条件调 renderShell 给所有页面套壳，
     于是屏幕上出现两套导航：侧栏四个入口 + 主区四张卡，入口重复了一遍。
     现在 PAGE_META 挂 bare: true，page.html 直接落 body，不再套壳。

   四个版本共用同一套无壳骨架（本文件这份，四个文件逐字相同）：
     .bare-page > .bare-content > .bare-head + .bare-main

   ── 缺什么类（不新建 CSS 文件，以下全部内联，代价写在这里）─────────
   1) .bare-page / .bare-content / .bare-head / .bare-main：整屏骨架。
      设计系统里没有对应类 —— 外壳类（.stage / .app-frame / .b-stage）
      只服务「套壳页面」，借过来就等于又套了一层壳，正是本次要拆的东西。
      背景用工程已有的 --canvas + --ambient-a/--ambient-b 两团漫射光，
      与 .app-frame 的画布配方同源，不引入新颜色。
   2) .module-icon：46×46 中性玻璃图标槽。.brand-mark 是 34×34 深色面，
      与产品那个「中性浅玻璃槽」不是同一个东西，借它整张卡会跑色，故内联画
      （配方照抄 Home.vue：--ink 8% 底 + 12% 描边 + 内高光）。
   3) .module-card：用 .m-surface（卡片玻璃面：描边 + --surface + --edge/--e1）
      再内联 padding / 圆角 / min-height / 横向 flex。
      代价：圆角取 var(--r-md)=16，产品是 14 —— 令牌里最接近的一档。
   4) .user-box：用 .m-pill（玻璃药丸）+ 内联 999px 圆角与内边距拼出来。
   5) .brand-block：品牌标识（方块标记 + 中文主名 + 拉丁辅助标识 + 双语标语）。
      壳里的 .brand-name/.brand-sub 是导航轨用的 15px/10px 档，主页要 28px/12.5px，
      内联字号覆盖，其余（字距、主次关系、标语竖线）照 BrandMark.vue 的取值。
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

  /* 现状的四个模块：标题 / 描述 / 写死的动作文案 / emoji。
     标题用「扫描入库」而不是产品卡面上的「图片扫描」—— 本工程导航与二级导航
     都叫扫描入库，四个版本必须同一个模块名，否则对比时对不上号。 */
  var MODULES = [
    {
      id: "albums",
      title: "相册管理",
      desc: "创建相册、绑定本地文件夹、设置封面",
      action: "打开相册 →",
      emoji: "📁"
    },
    {
      id: "scan",
      title: "扫描入库",
      desc: "批量扫描入库（EXIF / 影调 / AI）· 重复清理 · 入库体检 · 按年地点整理",
      action: "开始扫描 →",
      emoji: "🔍"
    },
    {
      id: "workshop",
      title: "创意工坊",
      desc: "图像压缩 · 文字提取 · 画质增强 · 主题手账",
      action: "打开工坊 →",
      emoji: "🎨"
    },
    {
      id: "smart",
      title: "智慧相册",
      desc: "时间线、智能搜索、人物总览与回忆",
      action: "浏览相册 →",
      emoji: "🧠"
    }
  ];

  /* ── 品牌块（左上）───────────────────────────────────────────
     文案取自产品 utils/brand.ts：中文主名「栖影」+ 拉丁辅助标识「LumaPerch」
     + 双语标语。拉丁标识按 uppercase + .14em 字距排版，是「同一个标识的两半」，
     不并列成两个名字。 */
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
          /* 拉丁标语不再降透明度：降了就只有 2.9:1（实测），低于正文 4.5:1。
             主次关系改由字号（13.5 → 11）与字距拉开，不动颜色。 */
          '<span style="font-size:11px;letter-spacing:.03em">Your memories perch locally.</span>' +
        "</div>" +
      "</div>" +
    "</div>";
  }

  /* ── 用户区（右上）───────────────────────────────────────────
     头像 + 用户名 + 三个图标按钮（主题 / 设置 / 检查更新）+ 退出登录。
     整块坐在 .m-pill 的玻璃药丸里 —— 产品 .user-box 也是玻璃药丸（blur 6px）。
     图标按钮用 .icon-btn 的静态态（span 而非 button：效果图不接交互）。 */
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

  /* 一张卡：中性玻璃图标槽（26px emoji）+ 标题 + 描述，动作文案靠右。
     图标槽是唯一的版本差异位（V1 放 emoji，V2 起放 ic()）。 */
  function card(m) {
    return '<article class="m-surface" style="display:flex;align-items:center;gap:16px;min-height:120px;padding:22px 20px;border-radius:var(--r-md)">' +
      '<span style="display:inline-flex;align-items:center;justify-content:center;flex:none;width:46px;height:46px;border-radius:12px;' +
        'background:color-mix(in srgb, var(--ink) 8%, transparent);border:1px solid color-mix(in srgb, var(--ink) 12%, transparent);' +
        'box-shadow:inset 0 1px 0 color-mix(in srgb, #fff 14%, transparent)">' +
        '<span style="font-size:26px;line-height:1;filter:saturate(.72) brightness(1.04) drop-shadow(0 2px 6px rgba(0,0,0,.3))">' +
          esc(m.emoji) + "</span>" +
      "</span>" +
      '<div style="flex:1;min-width:0">' +
        '<div style="margin-bottom:5px;font-size:18px;font-weight:600;letter-spacing:0">' + esc(m.title) + "</div>" +
        '<p style="max-width:44ch;min-height:40px;font-size:13px;line-height:1.55;color:var(--ink-muted)">' + esc(m.desc) + "</p>" +
      "</div>" +
      '<span style="flex:none;margin-left:auto;font-size:13px;font-weight:600;letter-spacing:.02em;color:var(--brand);white-space:nowrap">' +
        esc(m.action) + "</span>" +
    "</article>";
  }

  window.PAGE_META = window.PAGE_META || {};
  window.PAGE_META["home-v1"] = {
    bare: true,
    active: "home",
    title: "主页"
  };

  PAGES["home-v1"] = function render() {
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
          MODULES.map(card).join("") +
        "</main>" +
      "</div>" +
    "</div>";
  };
})();
