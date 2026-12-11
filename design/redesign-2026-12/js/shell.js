/* ============================================================
   外壳渲染器
   window.renderShell({ variant, theme, active, title, meta, tabs, page })
   → 返回整页 HTML 字符串（不含 <html>/<head>）。

   设计约定（后续 worker 必须遵守）：
   · A / B 两版**共用同一份 page 字符串**，差异只在外层骨架类名：
     A: .stage > .app-frame > .rail + .workspace(.topbar + .content)
     B: .b-stage > .b-topfloat + .b-content
   · 业务页不许自己画导航或顶栏；需要二级导航就把 tabs 交给外壳。
   ============================================================ */
(function () {
  "use strict";

  /* 主导航只保留四个业务模块：相册管理 / 扫描入库 / 创意工坊 / 智慧相册。
     主页是「入口」而不是模块，已经从导航里移除 —— 它把四个模块挤成一行小字，
     而且每个模块页的页头都能回到上一层，不需要再占一格导航。
     模块顺序 = 用户一天里真实的动作顺序：找相册 → 导新照片 → 出片 → 按人和内容找。 */
  var NAV = [
    { key: "albums",   label: "相册管理", icon: "albums" },
    { key: "scan",     label: "扫描入库", icon: "scan" },
    { key: "workshop", label: "创意工坊", icon: "workshop" },
    { key: "smart",    label: "智慧相册", icon: "smart" }
  ];

  var MAIN = NAV;

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function hrefFor(key, opt) {
    return "page.html?page=" + key + "&shell=" + opt.variant + "&theme=" + opt.theme;
  }

  function navLabel(key) {
    for (var i = 0; i < NAV.length; i++) if (NAV[i].key === key) return NAV[i].label;
    return "相册管理";
  }

  /* ── 顶栏右侧通用件（A/B 共用 HTML，靠各自的骨架 CSS 定位） ── */
  function statusPill() {
    var r = (window.DATA && window.DATA.runtime) || {};
    if (r.scanning) {
      return '<span class="top-status"><span class="dot is-busy"></span>扫描中 <b>' + esc(r.scanPct) +
        '%</b> · 队列 <b>' + esc(r.queue) + '</b></span>';
    }
    return '<span class="top-status"><span class="dot"></span>索引就绪</span>';
  }

  function searchPill(opt) {
    return '<a class="cmd-trigger m-pill" href="page.html?page=smart&shell=' + opt.variant + '&theme=' + opt.theme +
      '" aria-label="搜索照片">' +
      window.icon("search", 15) +
      '<span class="cmd-text">搜索照片、人物、地点</span>' +
      '<span class="kbd">Ctrl K</span></a>';
  }

  function themeToggle(opt) {
    var next = opt.theme === "dark" ? "light" : "dark";
    var href = "page.html?page=" + opt.pageKey + "&shell=" + opt.variant + "&theme=" + next;
    return '<a class="icon-btn" href="' + href + '" aria-label="切换到' + (next === "dark" ? "深色" : "浅色") + '">' +
      window.icon(next === "dark" ? "moon" : "sun", 17) + "</a>";
  }

  function userChip(opt) {
    var me = (window.DATA && window.DATA.me) || { name: "本机用户", role: "本机库", initial: "栖" };
    return '<a class="user-chip" href="page.html?page=demo&shell=' + opt.variant + '&theme=' + opt.theme +
      '" aria-label="账户">' +
      '<span class="avatar is-ink is-32">' + esc(me.initial) + "</span>" +
      '<span class="user-meta"><span class="user-name" style="display:block">' + esc(me.name) + "</span>" +
      '<span class="user-role" style="display:block">' + esc(me.role) + "</span></span>" +
      window.icon("chevronDown", 14) + "</a>";
  }

  /* ── 导航项 ───────────────────────────────────────────────────
     参考站用一块绝对定位的 .nav-thumb 在项之间滑；效果图是静态的，
     滑动的终点就是「选中项自己」，所以直接给 .is-active 上玻璃材质，
     省掉索引换算与内联定位，视觉结果完全一致。 */
  function railItems(items, opt) {
    return items.map(function (item) {
      var on = item.key === opt.active;
      return '<a class="nav-item' + (on ? " is-active" : "") + '" href="' + hrefFor(item.key, opt) + '"' +
        (on ? ' aria-current="page"' : "") + ">" +
        '<span class="nav-ico">' + window.icon(item.icon, 18) + "</span>" +
        '<span class="nav-label">' + esc(item.label) + "</span>" +
        (item.count ? '<span class="nav-count">' + esc(item.count) + "</span>" : "") +
        "</a>";
    }).join("");
  }

  function bNav(opt) {
    function item(it) {
      var on = it.key === opt.active;
      return '<a class="b-nav-item' + (on ? " is-active" : "") + '" href="' + hrefFor(it.key, opt) + '"' +
        (on ? ' aria-current="page"' : "") + ">" +
        '<span class="nav-ico">' + window.icon(it.icon, 16) + "</span>" +
        '<span class="nav-label">' + esc(it.label) + "</span></a>";
    }
    return '<div class="b-nav m-groove">' + MAIN.map(item).join("") + "</div>";
  }

  /* ── 二级导航（tabs）────────────────────────────────────────── */
  function subtabs(tabs, opt, cls) {
    if (!tabs || !tabs.length) return "";
    var items = tabs.map(function (t) {
      return '<a class="' + cls + '-item' + (t.active ? " is-active" : "") + '" href="#">' +
        esc(t.label) + (t.count != null ? ' <span class="count">' + esc(t.count) + "</span>" : "") + "</a>";
    }).join("");
    return '<div class="' + cls + '">' + items + '<span class="spacer"></span></div>';
  }

  /* ── 占位页：本页尚未实现时也要看得出外壳是对的 ─────────────── */
  function placeholder(pageKey) {
    return '<div class="placeholder-page">' +
      '<div class="placeholder-title">本页尚未实现</div>' +
      '<div class="placeholder-desc">' + esc(navLabel(pageKey)) +
      ' 的效果图由后续 worker 补齐。在 <code class="placeholder-code">js/pages/' + esc(pageKey) +
      ".js</code> 里实现 <code class=\"placeholder-code\">window.PAGES." + esc(pageKey) +
      "</code> 即可，外壳、令牌、材质、组件都已就位。</div>" +
      '<a class="btn btn-secondary m-pill" href="page.html?page=demo&shell=a&theme=light">' +
      window.icon("layers", 16) + "先看组件样板页</a></div>";
  }

  function crumbs(opt) {
    var group = "主模块";
    return '<div class="crumbs" aria-label="当前位置"><span>' + esc(group) + "</span>" +
      '<span class="crumb-sep">' + window.icon("chevronRight", 12) + "</span>" +
      '<span class="crumb-current">' + esc(opt.title || navLabel(opt.active)) + "</span>" +
      (opt.meta ? '<span class="crumb-meta faint">· ' + esc(opt.meta) + "</span>" : "") + "</div>";
  }

  /* ── 外壳 A：参考站原样 ─────────────────────────────────────── */
  function shellA(opt, body) {
    var usage = (window.DATA && window.DATA.stats) || {};
    var usedPct = usage.usedPct || 0;
    return '<div class="stage">' +
      '<div class="app-frame">' +
        '<aside class="rail m-rail" aria-label="主导航">' +
          '<div class="rail-brand">' +
            '<span class="brand-mark" aria-hidden="true"><span class="brand-dot"></span></span>' +
            '<span class="brand-text"><span class="brand-name">栖影</span>' +
            '<span class="brand-sub">Luma Perch</span></span>' +
          "</div>" +
          '<nav class="rail-nav">' +
            '<div class="nav-group-title">主模块</div>' +
            '<div class="nav-list">' + railItems(MAIN, opt) + "</div>" +
          "</nav>" +
          '<div class="rail-foot">' +
            '<div class="rail-usage">' +
              '<div class="rail-usage-row"><span class="rail-usage-label">库容量</span>' +
              '<span class="rail-usage-value">' + esc(usage.librarySize) + " / " + esc(usage.capacity) + "</span></div>" +
              /* 进度宽度是数据，不是样式：用 --fill 传值，样式仍写在 CSS 里 */
              '<span class="bar-track" style="--fill:' + usedPct + '%"><i></i></span>' +
            "</div>" +
            '<div class="rail-version">' + esc(((window.DATA || {}).runtime || {}).version || "v1.8.2") + " · 本地库</div>" +
          "</div>" +
        "</aside>" +
        '<div class="workspace">' +
          '<header class="topbar">' +
            '<button class="icon-btn" type="button" aria-label="收起导航">' + window.icon("sidebar", 17) + "</button>" +
            crumbs(opt) +
            '<span class="spacer"></span>' +
            searchPill(opt) +
            statusPill() +
            themeToggle(opt) +
            userChip(opt) +
          "</header>" +
          '<main class="content" tabindex="-1">' +
            subtabs(opt.tabs, opt, "a-subtabs") +
            body +
          "</main>" +
        "</div>" +
      "</div>" +
    "</div>";
  }

  /* ── 外壳 B：全屏沉浸 ───────────────────────────────────────── */
  function shellB(opt, body) {
    return '<div class="b-stage">' +
      '<header class="b-topfloat">' +
        '<a class="b-brand" href="index.html">' +
          '<span class="brand-mark" aria-hidden="true"><span class="brand-dot"></span></span>' +
          '<span class="brand-text"><span class="brand-name">栖影</span>' +
          '<span class="brand-sub">Luma Perch</span></span>' +
        "</a>" +
        '<span class="b-divider"></span>' +
        bNav(opt) +
        '<span class="spacer"></span>' +
        searchPill(opt) +
        statusPill() +
        '<span class="b-divider"></span>' +
        themeToggle(opt) +
        userChip(opt) +
      "</header>" +
      '<main class="b-content" tabindex="-1">' +
        subtabs(opt.tabs, opt, "b-subrail") +
        body +
      "</main>" +
    "</div>";
  }

  window.renderShell = function (opts) {
    var o = opts || {};
    var opt = {
      variant: o.variant === "b" ? "b" : "a",
      theme: o.theme === "dark" ? "dark" : "light",
      active: o.active || "albums",
      pageKey: o.pageKey || o.active || "albums",
      title: o.title || "",
      meta: o.meta || "",
      tabs: o.tabs || null
    };

    var body;
    if (typeof o.page === "string" && o.page.length) {
      body = o.page;
    } else {
      body = placeholder(opt.pageKey);
    }

    return opt.variant === "b" ? shellB(opt, body) : shellA(opt, body);
  };

  /* 页面脚本拿来自查：当前外壳版本，方便 demo 页展示对应说明 */
  window.SHELL_NAV = NAV;
})();
