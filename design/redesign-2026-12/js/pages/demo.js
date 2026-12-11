/* ============================================================
   组件样板页：把「全部材质 + 全部组件 + 全部页面版式」摆在一屏里，
   后续四个业务页照着这一页的类名写，就不会各自发明一套。

   硬规矩：本文件只产 HTML 字符串，**不写 style 属性**。
   唯一允许出现内联 style 的地方是「数据」——进度百分比、柱高、缩略图宽度
   这类会变的数值，以 CSS 自定义属性（--fill / --h / --tile）传进样式。
   ============================================================ */
(function () {
  "use strict";

  var PAGES = (window.PAGES = window.PAGES || {});

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }
  function ic(name, size) { return window.icon(name, size || 16); }
  /* 数据 → 自定义属性（不是样式） */
  function vars(o) {
    return Object.keys(o).map(function (k) { return k + ":" + o[k] + ";"; }).join("");
  }

  /* 单张照片：三种比例、常驻角标、勾选、悬停字幕 */
  function tile(p, opt) {
    opt = opt || {};
    return '<figure class="tile' + (opt.cls ? " " + opt.cls : "") + (opt.checked ? " is-checked" : "") +
      (opt.hover ? " is-hover" : "") + '">' +
      '<img src="' + p.src + '" alt="' + esc(p.tag.join(" · ")) + '" loading="lazy">' +
      (opt.badge ? '<span class="tile-badge is-tl' + (opt.badgeTone ? " " + opt.badgeTone : "") + '">' + esc(opt.badge) + "</span>" : "") +
      (opt.count != null ? '<span class="tile-badge is-tr">' + esc(opt.count) + "</span>" : "") +
      (opt.checkable ? '<span class="tile-check">' + ic("check", 12) + "</span>" : "") +
      '<figcaption class="tile-cap"><span class="ellipsis">' + esc(opt.cap || p.place) + "</span>" +
      '<span class="tile-time">' + esc(p.time.slice(5, 10).replace("-", "/")) + "</span></figcaption>" +
      "</figure>";
  }

  /* 刻度环：SVG 画 72 条刻度，前 N 条是「已用」，中心叠读数。
     为什么用刻度环而不是饼图：仪器化语汇里，环读作「仪表」，饼图读作「占比报表」。 */
  function tickRing(pct, value, unit, label, size) {
    var n = 72;
    var on = Math.round(n * pct / 100);
    var ticks = "";
    for (var i = 0; i < n; i++) {
      var major = i % 6 === 0;
      ticks += '<line class="ring-tick' + (major ? " is-major" : "") + (i < on ? " is-on" : "") +
        '" x1="50" y1="4" x2="50" y2="' + (major ? 11 : 9) + '" transform="rotate(' + (i * (360 / n)) + ' 50 50)"/>';
    }
    return '<div class="tick-ring" style="' + vars({ width: (size || 148) + "px", height: (size || 148) + "px" }) + '">' +
      '<svg viewBox="0 0 100 100" width="100%" height="100%">' + ticks +
      '<circle class="ring-cap" cx="50" cy="4" r="1.7"/></svg>' +
      '<div class="tick-ring-center"><span class="tick-ring-value">' + esc(value) +
      (unit ? "<sup>" + esc(unit) + "</sup>" : "") + "</span>" +
      '<span class="tick-ring-label">' + esc(label) + "</span></div></div>";
  }

  /* 分段控件：槽 + 一块玻璃停在选中项上 */
  function segmented(items, activeIndex) {
    var w = 100 / items.length;
    return '<div class="segmented m-groove">' +
      '<span class="seg-thumb m-pill" style="' + vars({
        width: "calc(" + w + "% - 6px)",
        left: "calc(" + (activeIndex * w) + "% + 3px)"
      }) + '"></span>' +
      items.map(function (t, i) {
        return '<button type="button" class="' + (i === activeIndex ? "is-active" : "") + '">' + esc(t.label) +
          (t.count != null ? ' <span class="seg-count">' + esc(t.count) + "</span>" : "") + "</button>";
      }).join("") + "</div>";
  }

  /* 页面元信息：外壳靠它排版面包屑与二级导航。
     样板页故意带上 tabs，因为「二级导航在 A/B 两版长什么样」是 worker 必看的，
     而这两个容器（.a-subtabs / .b-subrail）完全由外壳生成，业务页不用自己写。 */
  window.PAGE_META = window.PAGE_META || {};
  window.PAGE_META.demo = {
    /* 样板页不属于任何业务模块：导航收窄成四个模块后没有对应项，
       给「相册管理」让导航里有一处高亮，否则整条轨是灰的，看着像坏了 */
    active: "albums",
    title: "组件样板",
    meta: "材质 5 · 控件 14 · 版式 9",
    tabs: [
      { label: "材质", count: 5, active: true },
      { label: "控件", count: 14 },
      { label: "版式", count: 9 },
      { label: "仪器化", count: 6 }
    ]
  };

  PAGES.demo = function render(ctx) {
    var D = window.DATA;
    var s = D.stats;
    var photos = D.photos;

    /* ── 页头 ───────────────────────────────────────────────── */
    var head =
      '<div class="page-head">' +
        '<div class="page-head-main">' +
          '<span class="eyebrow">' + ic("layers", 13) + "组件样板 · " +
            esc(ctx.variant === "b" ? "外壳 B 全屏沉浸" : "外壳 A 舞台外框") + "</span>" +
          '<h1 class="page-title">组件与材质总览</h1>' +
          '<p class="page-desc">四个业务页照着这一页取类名：令牌在 tokens.css，材质在 materials.css，' +
          '控件在 components.css，版式在 pages.css。页面里不写内联样式，也不另造新类。</p>' +
        "</div>" +
        '<div class="page-head-side"><div class="page-actions">' +
          '<button class="btn btn-secondary m-pill" type="button">' + ic("download", 15) + "导出样板</button>" +
          '<button class="btn btn-primary" type="button">' + ic("plus", 15) + "新建相册</button>" +
        "</div></div>" +
      "</div>";

    /* ── 读数带 + 规格铭牌 ──────────────────────────────────── */
    var statband =
      '<div class="statband m-surface is-with-plate">' +
        '<div class="statband-cells" style="' + vars({ "--band-cols": 4 }) + '">' +
          '<div class="metric metric-m"><span class="metric-label">库内照片</span>' +
            '<span class="metric-figure">18,426<sup class="metric-unit">张</sup></span>' +
            '<span class="metric-foot"><span class="delta-pill is-up">' + ic("arrowUpRight", 11) + "1,284</span>本周新增</span></div>" +
          '<div class="metric metric-m"><span class="metric-label">相册</span>' +
            '<span class="metric-figure">12<sup class="metric-unit">个</sup></span>' +
            '<span class="metric-foot">已命名 9 · 待整理 3</span></div>' +
          '<div class="metric metric-m"><span class="metric-label">人物</span>' +
            '<span class="metric-figure">8<sup class="metric-unit">位</sup></span>' +
            '<span class="metric-foot">待命名 3 簇</span></div>' +
          '<div class="metric metric-m is-alert"><span class="metric-label">重复图片</span>' +
            '<span class="metric-figure">48<sup class="metric-unit">张</sup></span>' +
            '<span class="metric-foot"><span class="delta-pill is-down">' + ic("alert", 11) + "6.2 GB</span>可回收</span></div>" +
        "</div>" +
        '<dl class="spec-plate">' +
          '<div class="spec-title">Library Spec</div>' +
          '<div class="spec-row"><dt>容量</dt><dd>' + esc(s.librarySize) + " / " + esc(s.capacity) + "</dd></div>" +
          '<div class="spec-row"><dt>索引</dt><dd class="is-lime">' + esc(s.indexState) + "</dd></div>" +
          '<div class="spec-row"><dt>模型</dt><dd>' + esc(s.modelState) + "</dd></div>" +
          '<div class="spec-row"><dt>最近扫描</dt><dd>' + esc(s.lastScan) + "</dd></div>" +
        "</dl>" +
      "</div>";

    /* ── 主区：左 8 栏照片墙 + 右 4 栏刻度环；下排三个尺寸不一的卡 ── */
    /* 拼贴主图：4 张刚好填满 4×2（主图 2×2 + 竖图 1×2 + 两张 1×1），
       多一张就会溢出被切 —— 数量与 is-mosaic 的格子数必须对得上 */
    var heroTiles = photos.slice(0, 4).map(function (p, i) {
      return tile(p, {
        cls: i === 0 ? "is-lead" : (i === 2 ? "is-tall" : ""),
        badge: i === 0 ? "封面" : null,
        badgeTone: i === 0 ? "is-brand" : "",
        cap: p.tag[0] + " · " + p.place,
        checkable: i === 1,
        checked: i === 1,
        hover: i === 0
      });
    }).join("");

    var dist = [["旅行", 5, 78, 1], ["人物", 2, 46, 4], ["风光", 2, 34, 2], ["家庭", 2, 28, 5], ["未整理", 1, 92, 3]]
      .map(function (r) {
        return '<li class="dist-row cat-' + r[3] + '">' +
          '<span class="dist-name">' + r[0] + "</span>" +
          '<span class="bar-track is-sm" style="' + vars({ "--fill": r[2] + "%" }) + '"><i></i></span>' +
          '<span class="dist-value">' + r[1] + " 个</span></li>";
      }).join("");

    var week = [42, 58, 31, 76, 64, 88, 52];
    var sparkBars = week.map(function (v, i) {
      return '<span class="bar-track" style="' + vars({
        "--h": v + "%",
        "--bar-ink": i === 5 ? "var(--lime)" : "var(--brand)"
      }) + '"><i></i></span>';
    }).join("");
    var sparkLabels = ["一", "二", "三", "四", "五", "六", "日"].map(function (d, i) {
      return '<span' + (i === 5 ? ' class="is-peak"' : "") + ">" + d + "</span>";
    }).join("");

    var bento =
      '<div class="bento-grid">' +
        '<section class="bento bento-hero">' +
          '<div class="hero-head">' +
            '<div class="section-mark"><span class="eyebrow">照片墙 · mosaic</span>' +
              '<span class="section-mark-title">照片才是主角</span></div>' +
            '<div class="row-tight">' + segmented([{ label: "拼贴" }, { label: "平铺" }, { label: "列表" }], 0) + "</div>" +
          "</div>" +
          '<div class="gallery-grid is-mosaic">' + heroTiles + "</div>" +
        "</section>" +

        '<aside class="bento bento-side">' +
          '<div class="bento-head is-flush">' +
            '<div class="section-mark"><span class="eyebrow">索引健康</span></div>' +
            '<span class="tag tone-ok"><span class="tag-dot"></span>正常</span>' +
          "</div>" +
          '<div class="ring-wrap">' + tickRing(92, "92", "%", "Coverage", 152) + "</div>" +
          '<dl class="hero-readouts is-2col">' +
            "<div><dt>已建索引</dt><dd>16,952</dd></div>" +
            "<div><dt>待补索引</dt><dd>1,474</dd></div>" +
          "</dl>" +
        "</aside>" +

        '<section class="bento bento-third">' +
          '<div class="bento-head"><div class="section-mark"><span class="eyebrow">相册分布</span>' +
            '<span class="section-mark-title">按类别</span></div>' +
            '<span class="bento-meta">12 ALBUMS</span></div>' +
          '<ul class="dist-list">' + dist + "</ul>" +
        "</section>" +

        '<section class="bento bento-narrow">' +
          '<div class="bento-head"><div class="section-mark"><span class="eyebrow">入库吞吐</span>' +
            '<span class="section-mark-title">本周</span></div>' +
            '<span class="bento-meta">3,540 张</span></div>' +
          '<div class="spark-bars">' + sparkBars + "</div>" +
          '<div class="spark-labels">' + sparkLabels + "</div>" +
        "</section>" +

        '<section class="bento bento-narrow">' +
          '<div class="bento-head"><div class="section-mark"><span class="eyebrow">素材</span>' +
            '<span class="section-mark-title">最近导入</span></div></div>' +
          '<div class="filmstrip is-mini">' +
            photos.slice(5, 10).map(function (p) { return tile(p, {}); }).join("") +
          "</div>" +
        "</section>" +
      "</div>";

    /* ── 控件展台 ───────────────────────────────────────────── */
    var controls =
      '<section class="bento bento-full">' +
        '<div class="bento-head">' +
          '<div class="section-mark"><span class="eyebrow">Components</span>' +
            '<span class="section-mark-title">控件</span></div>' +
          '<span class="bento-meta">BTN / INPUT / TAG / SWITCH / KBD</span>' +
        "</div>" +
        '<div class="ctrl-grid">' +

          '<div class="field"><span class="field-label">按钮 · 四档</span>' +
            '<div class="row">' +
              '<button class="btn btn-primary" type="button">' + ic("upload", 15) + "导入照片</button>" +
              '<button class="btn btn-secondary m-pill" type="button">' + ic("filter", 15) + "筛选</button>" +
            "</div>" +
            '<div class="row">' +
              '<button class="btn btn-ghost" type="button">' + ic("refresh", 15) + "重新扫描</button>" +
              '<button class="btn btn-dark" type="button">' + ic("zap", 15) + "立即整理</button>" +
            "</div>" +
            '<div class="row">' +
              '<button class="btn btn-sm btn-secondary m-pill" type="button">小号</button>' +
              '<button class="btn btn-sm btn-primary" type="button">小号主操作</button>' +
              '<button class="btn btn-sm btn-danger" type="button">' + ic("trash", 13) + "删除</button>" +
            "</div>" +
            '<div class="row-tight">' +
              '<button class="btn-text" type="button">纯文字按钮</button>' +
              '<button class="btn-text is-danger" type="button">危险文字按钮</button>' +
            "</div>" +
          "</div>" +

          '<div class="field"><span class="field-label">输入 · input-shell</span>' +
            '<label class="input-shell">' + ic("search", 15) +
              '<input type="text" placeholder="搜索相册、人物、地点" value="京都"></label>' +
            '<label class="input-shell is-search">' + ic("search", 15) +
              '<input type="text" placeholder="胶囊搜索壳（页头与顶栏用）"></label>' +
            '<label class="input-shell is-invalid">' + ic("folder", 15) +
              '<input type="text" value="D:\\不存在的路径"><span class="input-clear">' + ic("close", 13) + "</span></label>" +
            '<span class="field-hint">焦点环画在外壳上，跟随圆角走</span>' +
          "</div>" +

          '<div class="field"><span class="field-label">分段 / 开关 / 勾选</span>' +
            segmented([{ label: "全部", count: 12 }, { label: "已命名", count: 9 }, { label: "待整理", count: 3 }], 0) +
            '<label class="switch is-on"><span class="switch-track"><span class="switch-knob"></span></span>扫描后自动建索引</label>' +
            '<label class="switch"><span class="switch-track"><span class="switch-knob"></span></span>导入时跳过重复图片</label>' +
            '<label class="checkbox is-on"><span class="checkbox-box">' + ic("check", 11) + "</span>记住本次筛选条件</label>" +
            '<label class="checkbox"><span class="checkbox-box"></span>包含手机截图</label>' +
          "</div>" +

          '<div class="field"><span class="field-label">标签 · 三种色调</span>' +
            '<div class="row">' +
              '<span class="tag tone-ok"><span class="tag-dot"></span>索引完成</span>' +
              '<span class="tag tone-info"><span class="tag-dot"></span>识别中</span>' +
              '<span class="tag tone-danger"><span class="tag-dot"></span>读取失败</span>' +
            "</div>" +
            '<div class="row">' +
              '<span class="tag tone-neutral"><span class="tag-dot"></span>未分类</span>' +
              '<span class="tag cat-1">旅行</span>' +
              '<span class="tag cat-5">家庭</span>' +
              '<span class="tag cat-2">风光</span>' +
            "</div>" +
            '<div class="row">' +
              '<span class="delta-pill is-up">' + ic("arrowUpRight", 11) + "12.4%</span>" +
              '<span class="delta-pill is-down">' + ic("alert", 11) + "3.1%</span>" +
              '<span class="delta-pill is-new">新增</span>' +
            "</div>" +
            '<div class="row-tight"><span class="kbd">Ctrl</span><span class="kbd">K</span>' +
              '<span class="faint field-hint">打开命令面板</span></div>' +
          "</div>" +

          '<div class="field"><span class="field-label">图标按钮 / 头像</span>' +
            '<div class="row-tight">' +
              '<button class="icon-btn is-bordered" type="button">' + ic("grid", 16) + "</button>" +
              '<button class="icon-btn is-bordered" type="button">' + ic("list", 16) + "</button>" +
              '<button class="icon-btn" type="button">' + ic("sliders", 16) + "</button>" +
              '<button class="icon-btn" type="button">' + ic("share", 16) + "</button>" +
              '<button class="icon-btn is-danger" type="button">' + ic("trash", 16) + "</button>" +
            "</div>" +
            '<div class="row">' +
              '<span class="avatar is-photo is-36"><img src="' + D.src("p3") + '" alt=""></span>' +
              '<span class="avatar is-photo is-36"><img src="' + D.src("p6") + '" alt=""></span>' +
              '<span class="avatar is-photo is-36"><img src="' + D.src("p11") + '" alt=""></span>' +
              '<span class="avatar is-ink is-36">林</span>' +
              '<span class="faint field-hint">人物用照片，本机用户用墨块单字</span>' +
            "</div>" +
          "</div>" +
        "</div>" +
      "</section>";

    /* ── 照片网格两种密度 + 胶卷条 + 空状态 ──────────────────── */
    var gridSamples =
      '<section class="bento bento-wide">' +
        '<div class="bento-head">' +
          '<div class="section-mark"><span class="eyebrow">Gallery</span>' +
            '<span class="section-mark-title">照片墙 · 平铺与胶卷</span></div>' +
          '<span class="bento-meta">OBJECT-FIT: COVER</span>' +
        "</div>" +
        '<div class="gallery-grid is-tight is-thumbs">' +
          photos.slice(0, 8).map(function (p, i) {
            return tile(p, { cls: "is-square", count: i === 1 ? 486 : null, cap: p.tag[0] });
          }).join("") +
        "</div>" +
        '<div class="filmstrip is-tall u-mt-16">' +
          photos.slice(3, 9).map(function (p) { return tile(p, {}); }).join("") +
          '<a class="film-more" href="#">' + ic("arrowRight", 16) + "查看全部</a>" +
        "</div>" +
      "</section>" +

      '<section class="bento bento-narrow">' +
        '<div class="bento-head"><div class="section-mark"><span class="eyebrow">Empty</span>' +
          '<span class="section-mark-title">空状态</span></div></div>' +
        '<div class="empty">' +
          '<span class="empty-ico m-groove">' + ic("image", 22) + "</span>" +
          '<span class="empty-title">这个相册还没有照片</span>' +
          "<span>把照片拖进来，或从扫描入库里选一个目录</span>" +
          '<button class="btn btn-sm btn-secondary m-pill u-mt-8" type="button">' + ic("upload", 13) + "导入</button>" +
        "</div>" +
      "</section>" +

      '<section class="bento bento-full">' +
        '<div class="bento-head"><div class="section-mark"><span class="eyebrow">Tasks</span>' +
          '<span class="section-mark-title">任务行 · 扫描入库</span></div>' +
          '<span class="bento-meta">' + D.scanTasks.length + " TASKS</span></div>" +
        '<div class="task-list">' +
          D.scanTasks.map(function (t) {
            var tone = t.state === "done" ? '<span class="tag tone-ok"><span class="tag-dot"></span>已完成</span>'
              : t.state === "error" ? '<span class="tag tone-danger"><span class="tag-dot"></span>出错</span>'
              : t.state === "running" ? '<span class="tag tone-info"><span class="tag-dot"></span>进行中</span>'
              : '<span class="tag tone-neutral"><span class="tag-dot"></span>排队中</span>';
            var ink = t.state === "error" ? "var(--red)" : t.state === "done" ? "var(--lime)" : "var(--brand)";
            return '<div class="task-row">' +
              '<div class="task-main"><span class="task-name">' + esc(t.name) + tone + "</span>" +
                '<span class="task-path">' + esc(t.path) + "</span></div>" +
              '<div class="task-progress"><div class="task-progress-head">' +
                '<span class="task-pct">' + t.pct + "%</span>" +
                '<span class="task-count">' + t.done + " / " + t.total + "</span></div>" +
                '<span class="bar-track is-sm" style="' + vars({ "--fill": t.pct + "%", "--bar-ink": ink }) +
                  '"><i></i></span></div>' +
              '<span class="task-speed">' + esc(t.speed) + "</span>" +
            "</div>";
          }).join("") +
        "</div>" +
      "</section>";

    /* ── 人物聚类 + 语义标签云 ──────────────────────────────── */
    var peopleBlock =
      '<section class="bento bento-half">' +
        '<div class="bento-head"><div class="section-mark"><span class="eyebrow">People</span>' +
          '<span class="section-mark-title">人物聚类</span></div>' +
          '<span class="bento-meta">8 CLUSTERS</span></div>' +
        '<div class="person-grid">' +
          D.people.slice(0, 5).map(function (p) {
            return '<div class="person cat-' + p.cat + '">' +
              '<span class="person-face"><img src="' + D.src(p.face) + '" alt="">' +
              (p.named ? "" : '<span class="tile-badge">待命名</span>') + "</span>" +
              '<span class="person-name">' + esc(p.name) + "</span>" +
              '<span class="person-count">' + p.count + " 张</span></div>";
          }).join("") +
        "</div>" +
      "</section>" +

      '<section class="bento bento-half">' +
        '<div class="bento-head"><div class="section-mark"><span class="eyebrow">Semantic</span>' +
          '<span class="section-mark-title">语义标签</span></div>' +
          '<span class="bento-meta">CLIP · 中文</span></div>' +
        '<div class="chip-cloud">' +
          D.semanticTags.map(function (t, i) {
            return '<span class="chip' + (t.hot ? " is-hot" : "") + (i === 0 ? " is-on" : "") + '">' +
              esc(t.text) + "<small>" + t.hits + "</small></span>";
          }).join("") +
        "</div>" +
        '<div class="search-row u-mt-16">' +
          '<label class="input-shell is-search">' + ic("sparkles", 15) +
            '<input type="text" placeholder="用一句话找照片，例如「雪地里的家人合影」"></label>' +
          '<button class="btn btn-primary" type="button">' + ic("search", 15) + "检索</button>" +
        "</div>" +
      "</section>";

    /* ── 五种材质各自摊开一格：说明差别只在配方 ──────────────── */
    var materials =
      '<section class="bento bento-full">' +
        '<div class="bento-head"><div class="section-mark"><span class="eyebrow">Materials</span>' +
          '<span class="section-mark-title">五种材质</span></div>' +
          '<span class="bento-meta">RAIL / PILL / FLOAT / SURFACE / GROOVE</span></div>' +
        '<div class="materials-grid">' +
          [
            ["m-rail", "导航轨", "几乎实色，只留一点通透"],
            ["m-pill", "高亮玻璃块", "白边最亮，用于选中与次级按钮"],
            ["m-float", "浮层", "模糊最重，压住底下的一切"],
            ["m-surface", "阅读面", "接近实色，卡片与表格容器"],
            ["m-groove", "槽", "凹下去，滑块与轨道的底"]
          ].map(function (m) {
            return '<div class="material-swatch ' + m[0] + '">' +
              '<span class="material-token">.' + m[0] + "</span>" +
              '<div><div class="material-title">' + m[1] + "</div>" +
              '<div class="material-desc">' + m[2] + "</div></div></div>";
          }).join("") +
        "</div>" +
        '<div class="row u-mt-16"><span class="eyebrow">' + ic("info", 13) +
          "材质只做照片之外的壳；照片本身不加边框不加阴影</span></div>" +
      "</section>";

    /* ── 底部浮条：批量操作。样板页里用 is-static 摆进流内，
       否则它会盖住上面的照片，看起来像布局 bug ─────────────────── */
    var floatBar =
      '<section class="bento bento-full">' +
        '<div class="bento-head"><div class="section-mark"><span class="eyebrow">Float bar</span>' +
          '<span class="section-mark-title">底部浮条 · 批量操作</span></div>' +
          '<span class="bento-meta">POSITION: FIXED</span></div>' +
        '<div class="float-bar is-static">' +
          '<span class="float-bar-count">已选 <b>12</b> 张</span>' +
          '<span class="float-bar-sep"></span>' +
          '<button class="btn-text" type="button">加入相册</button>' +
          '<button class="btn-text" type="button">打标签</button>' +
          '<button class="btn-text is-danger" type="button">删除</button>' +
          '<span class="float-bar-sep"></span>' +
          '<button class="btn btn-sm btn-secondary" type="button">取消选择</button>' +
        "</div>" +
      "</section>";

    return '<div class="page">' +
      head +
      '<div class="stack">' +
        statband +
        bento +
        controls +
        '<div class="bento-grid">' + gridSamples + "</div>" +
        '<div class="bento-grid">' + peopleBlock + "</div>" +
        materials +
        floatBar +
      "</div>" +
    "</div>";
  };
})();
