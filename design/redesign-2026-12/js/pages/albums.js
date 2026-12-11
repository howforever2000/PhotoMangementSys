/* ============================================================
   相册管理（albums）效果图页 —— 只做这一页的组件界面，不套应用外壳。

   结构决定（改之前先读，理由比结论重要）：
   1) **无壳（PAGE_META.albums.bare = true）**。顶部四模块导航胶囊与左侧
      232px 导航轨都不出现：这是「相册管理」这一个组件的界面稿，
      检验的是页内的信息组织与控件，不是全站导航。产品里 /albums 仍是
      AppShell 下的路由，落地时把本文件的 .page 内容直接塞进路由即可。
   2) **没有二级 tabs**。入库筛选只在左栏出现一次 —— 同页出现两个同名筛选，
      用户会以为它们在筛不同的东西。
   3) **纵向三层**：页头（标题 + 动作）→ 单行读数条 → （左筛选 + 右封面墙）。
      读数条刻意做成单行（标签 / 数值 / 脚注同基线），不做四个大数字：
      那一行高度要留给封面墙，相册管理的主角是「一屏看见全库有哪几册」。

   版式事实（改尺寸前先算一遍）：
     视口 1440 − 左右内边距 28×2 = 1384，收在 max-width 1400 内
     左栏 260 + gap 18 → 封面墙 1106 → 5 列 × (1106 − 4×12) / 5 ≈ 212px
     12 册 = 主格 2×2 占 4 格 + 11 格 = 15 格 = 5×3，正好铺满，末行不留空槽
     行高用 minmax(130px, 1fr)：屏高够时铺满、不够时整页滚动而不压扁格子

   数据口径：读数全部从 js/data.js 现算，不写死数字；封面指派走
   DATA.albumCoverSrc()（语义规则只有 data.js 一处），本页不留第二份表。

   硬规矩：本文件只产 HTML 字符串，不写外观样式；内联值只有
   ① 以 CSS 自定义属性传入的数据，② 无对应类可用时的版式参数（须在注释说明）。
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
  /* 数据 → CSS 自定义属性（不是样式） */
  function vars(o) {
    return Object.keys(o).map(function (k) { return k + ":" + o[k] + ";"; }).join("");
  }

  /* 分段控件：槽 + 一块玻璃停在选中项上（与 demo 同一份实现） */
  function segmented(items, activeIndex) {
    var w = 100 / items.length;
    return '<div class="segmented m-groove">' +
      '<span class="seg-thumb m-pill" style="' + vars({
        width: "calc(" + w + "% - 6px)",
        left: "calc(" + (activeIndex * w) + "% + 3px)"
      }) + '"></span>' +
      items.map(function (t, i) {
        return '<button type="button" class="' + (i === activeIndex ? "is-active" : "") + '">' +
          (t.icon ? ic(t.icon, 13) : "") + esc(t.label) + "</button>";
      }).join("") + "</div>";
  }

  /* ── 数据：一次算出页面要的全部口径，后面各区块只读这些变量 ───── */
  function buildModel() {
    var D = window.DATA || {};
    var albums = (D.albums || []).slice();

    /* 展示顺序 = 最近变动在前。主格取第一册（本数据里是「待整理 · 手机导入」），
       因为相册页最常见的动作就是处理刚导进来的那一堆。 */
    albums.sort(function (a, b) { return String(b.updated).localeCompare(String(a.updated)); });

    var inLib = albums.filter(function (a) { return a.inLibrary; });
    var outLib = albums.filter(function (a) { return !a.inLibrary; });

    /* 年份分桶：没有确定年份的相册（未整理堆）单独一档，不并进任何一年 */
    var yearMap = {};
    albums.forEach(function (a) {
      var k = a.year == null ? "none" : String(a.year);
      yearMap[k] = (yearMap[k] || 0) + 1;
    });
    var years = Object.keys(yearMap)
      .filter(function (k) { return k !== "none"; })
      .sort(function (a, b) { return Number(b) - Number(a); });

    return {
      albums: albums,
      lead: albums[0],
      rest: albums.slice(1),
      inLib: inLib,
      outLib: outLib,
      yearMap: yearMap,
      years: years,
      dupTotal: albums.reduce(function (n, a) { return n + (a.dup || 0); }, 0),
      dupAlbums: albums.filter(function (a) { return (a.dup || 0) > 0; }).length,
      pendingPhotos: outLib.reduce(function (n, a) { return n + (a.count || 0); }, 0),
      stats: D.stats || {}
    };
  }

  /* ── 一张相册封面 ─────────────────────────────────────────────
     角标分工（.tile-badge 只有 .is-tl / .is-tr 两个角可用）：
       右上：张数。共享相册在数字前加一枚 share 图标而不写「分享」二字 ——
             文字版「分享 · 132 张」实测 103px，会把左上角标顶穿。
       左上：入库状态（未入库 = 琥珀实底，它是「下一步该做的事」）或重复数。
       被勾选时：右上让给勾选圈，张数挪到左上。
     字幕必须叠 .album-strip：同样一行白字压在浅色照片上，只靠 .tile-cap
     自带的底部渐变只有 3.54:1，叠上深色玻璃条后是 9.2:1。 */
  function albumTile(a, opt) {
    opt = opt || {};
    var checked = !!opt.checked;
    var countTxt = num(a.count) + " 张";
    var countBadge = checked
      ? '<span class="tile-badge is-tl">' + countTxt + "</span>"
      : '<span class="tile-badge is-tr">' + (a.shared ? ic("share", 11) : "") + countTxt + "</span>";

    var cornerBadge = "";
    if (!checked) {
      if (!a.inLibrary) cornerBadge = '<span class="tile-badge is-tl is-brand">尚未入库</span>';
      else if (a.dup > 0) cornerBadge = '<span class="tile-badge is-tl">' + ic("compare", 11) + esc(a.dup) + "</span>";
    }

    return '<div class="tile is-hover' + (checked ? " is-checked" : "") + '">' +
      '<img src="' + esc(window.DATA.albumCoverSrc(a)) + '" alt="' + esc(a.name + " · " + a.place) + '" loading="lazy">' +
      countBadge +
      cornerBadge +
      (checked ? '<span class="tile-check">' + ic("check", 12) + "</span>" : "") +
      '<div class="tile-cap album-strip"><span class="ellipsis">' +
        esc(window.DATA.albumShortName(a.name)) + "</span></div>" +
    "</div>";
  }

  /* 主格：占 2×2，比格子多给一层信息。
     为什么值得放大：它是唯一「刚进来、还没整理、量最大」的一册，
     用户进这一页十有八九是为了处理它。其余 11 册保持统一大小以便扫读。 */
  function leadTile(a) {
    return '<div class="tile is-hover wall-lead">' +
      '<img src="' + esc(window.DATA.albumCoverSrc(a)) + '" alt="' + esc(a.name + " · " + a.place) + '" loading="lazy">' +
      '<span class="tile-badge is-tl is-brand">' + ic("upload", 11) + "最近导入</span>" +
      '<span class="tile-badge is-tr">' + num(a.count) + " 张</span>" +
      '<div class="wall-lead-cap">' +
        '<div class="wall-lead-name">' + esc(a.name) + "</div>" +
        '<div class="wall-lead-meta">' +
          '<span class="mono">' + esc(a.updated) + "</span>" +
          '<span class="wall-lead-dot"></span>' +
          "<span>" + esc(a.kind) + " · " + esc(a.place) + "</span>" +
          ((a.dup || 0) > 0 ? '<span class="wall-lead-dot"></span><span>' + a.dup + " 处重复待清</span>" : "") +
        "</div>" +
        '<div class="wall-lead-acts">' +
          '<span class="tag tone-info">' + ic("scanLine", 12) + "待扫描入库</span>" +
          '<span class="spacer"></span>' +
          '<span class="btn btn-sm btn-secondary">' + ic("folderOpen", 13) + "打开</span>" +
        "</div>" +
      "</div>" +
    "</div>";
  }

  /* 侧栏一行：图标 + 名称 + 计数 */
  function sideRow(icon, label, count, active) {
    return '<div class="side-row' + (active ? " is-active" : "") + '">' +
      ic(icon, 14) +
      '<span class="side-label">' + esc(label) + "</span>" +
      (count != null ? '<span class="side-count">' + esc(count) + "</span>" : "") +
      "</div>";
  }

  /* ── 页头：标题 + 一句说明 + 三个动作 ───────────────────────── */
  function headSection(totalAlbums) {
    return '<div class="page-head">' +
      '<div class="page-head-main">' +
        '<h1 class="page-title">相册库</h1>' +
        '<p class="page-desc">相册就是本地文件夹，照片留在原地；封面自动取相册里最新的一张。' +
          "左侧按排序、入库、年份收窄范围，勾选后可合并、移动分组或批量入库。</p>" +
      "</div>" +
      '<div class="page-head-side"><div class="page-actions">' +
        '<button class="btn btn-secondary m-pill" type="button">' + ic("upload", 15) + "批量导入</button>" +
        '<button class="btn btn-secondary m-pill" type="button">' + ic("sliders", 15) + "批量管理</button>" +
        '<button class="btn btn-primary" type="button">' + ic("plus", 15) + "新建相册</button>" +
      "</div></div>" +
    "</div>";
  }

  /* ── 读数条一格：标签 / 数值 / 脚注同一基线，整条只占 47px ─────
     刻意不做「大数字 + 小标签 + 辅助数据 + 强调色」那套英雄读数版式：
     四个大数字会把封面墙压掉一整行（12 册里看不到 4 册）。 */
  function readoutItem(label, figure, unit, foot, alert) {
    return '<div class="readout-item' + (alert ? " is-alert" : "") + '">' +
      '<span class="readout-label">' + esc(label) + "</span>" +
      '<span class="readout-value">' + esc(figure) +
        (unit ? "<small>" + esc(unit) + "</small>" : "") + "</span>" +
      '<span class="readout-foot">' + foot + "</span>" +
    "</div>";
  }

  /* ── 读数条：一条横带，四组读数用发丝线隔开 ─────────────────── */
  function readoutSection(M) {
    return '<div class="readout-strip m-surface">' +
      readoutItem("相册", num(M.albums.length), "个",
        "已入库 " + M.inLib.length + " · 未入库 " + M.outLib.length) +
      readoutItem("照片", num(M.stats.totalPhotos || 0), "张",
        '<span class="delta-pill is-up">' + ic("arrowUpRight", 11) +
          num(M.stats.weekAdded || 0) + "</span>本周新增") +
      readoutItem("重复", num(M.dupTotal), "处",
        M.dupAlbums + " 个相册 · " + esc(M.stats.dupBytes || "")) +
      readoutItem("待入库", num(M.outLib.length), "册",
        num(M.pendingPhotos) + " 张待扫描", true) +
    "</div>";
  }

  /* ── 左：三组筛选（排序 / 入库 / 年份）─────────────────────── */
  function sideSection(M) {
    var yearRows = M.years.map(function (y) {
      return sideRow("calendar", y + " 年", M.yearMap[y], false);
    }).join("");
    if (M.yearMap.none) yearRows += sideRow("calendar", "未分类", M.yearMap.none, false);

    return '<aside class="split-side m-surface is-albums" aria-label="页内筛选">' +
      '<div class="side-group">' +
        '<div class="side-group-title">排序</div>' +
        sideRow("clock", "按时间", null, true) +
        sideRow("mapPin", "按地点", null, false) +
        sideRow("sort", "手动排序", null, false) +
      "</div>" +
      '<div class="side-group">' +
        '<div class="side-group-title">入库</div>' +
        sideRow("albums", "全部", M.albums.length, true) +
        sideRow("check", "已入库", M.inLib.length, false) +
        sideRow("alert", "未入库", M.outLib.length, false) +
      "</div>" +
      '<div class="side-group">' +
        '<div class="side-group-title">年份</div>' +
        sideRow("calendar", "全部年份", M.albums.length, true) +
        yearRows +
      "</div>" +
      '<div class="side-group is-foot">' +
        '<button class="btn btn-ghost btn-sm btn-block" type="button">' + ic("close", 13) + "清除筛选</button>" +
      "</div>" +
    "</aside>";
  }

  /* ── 工具栏：计数 + 密度分段 + 搜索（一页里的全部查询入口都在这一条）── */
  function toolbarSection(totalAlbums) {
    return '<div class="toolbar m-groove">' +
      '<span class="toolbar-label">' + esc(num(totalAlbums)) + " 个相册 · 按时间排序</span>" +
      '<span class="spacer"></span>' +
      segmented([{ label: "拼贴", icon: "grid" }, { label: "平铺", icon: "image" }, { label: "列表", icon: "list" }], 0) +
      '<label class="input-shell is-search">' + ic("search", 15) +
        '<input type="text" placeholder="搜索相册名、地点、标签"></label>' +
    "</div>";
  }

  /* ── 底部浮条：勾选后升起，深色玻璃 ───────────────────────── */
  function floatBarSection() {
    return '<div class="float-bar" role="toolbar" aria-label="批量操作">' +
      '<span class="float-bar-count">已选 <b>2</b> 个</span>' +
      '<span class="float-bar-sep"></span>' +
      '<button class="btn-text" type="button">' + ic("layers", 13) + "合并…</button>" +
      '<button class="btn-text" type="button">' + ic("folderOpen", 13) + "移动分组…</button>" +
      '<button class="btn-text" type="button">' + ic("scanLine", 13) + "批量扫描入库</button>" +
      '<span class="float-bar-sep"></span>' +
      '<button class="btn btn-sm btn-secondary" type="button">取消</button>' +
    "</div>";
  }

  window.PAGE_META = window.PAGE_META || {};
  window.PAGE_META.albums = {
    /* 无壳：这一版只做组件界面本身，page.html 直接把它落进 #root，
       顶部四模块导航与左侧导航轨都不出现。没有 tabs：入库筛选只在左栏。 */
    bare: true,
    active: "albums",
    title: "相册管理"
  };

  PAGES.albums = function render() {
    var M = buildModel();

    /* 勾选的两册：一册在有重复的「城市人像」，一册在「花海」——
       都在墙的中部，不挡主格，也不落在浮条后面。 */
    var checked = { "alb-04": true, "alb-07": true };

    var wall = '<div class="album-wall">' +
      leadTile(M.lead) +
      M.rest.map(function (a) {
        return albumTile(a, { checked: !!checked[a.id] });
      }).join("") +
    "</div>";

    return '<div class="page page-albums is-bare">' +
      '<div class="albums-frame">' +
        headSection(M.albums.length) +
        '<div class="stack">' +
          readoutSection(M) +
          '<div class="split is-albums">' +
            sideSection(M) +
            '<div class="split-main">' + toolbarSection(M.albums.length) + wall + "</div>" +
          "</div>" +
        "</div>" +
      "</div>" +
      floatBarSection() +
    "</div>";
  };
})();
