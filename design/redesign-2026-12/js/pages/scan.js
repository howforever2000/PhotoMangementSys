/* ============================================================
   扫描入库（scan）效果图页 —— 只做「扫描工具」这一个组件本身。

   版式决定（改之前先读，理由比结论重要）：
   1) **保留外壳，不再挂模块内二级导航**。四模块导航（相册管理 / 扫描入库 /
      创意工坊 / 智慧相册）由外壳统一给，页面自己不画导航；页面里也**没有
      tabs** —— 原来那排「全局扫描 / 重复清理 / 入库体检 / 扫描分组工具」是
      四件不同的事，挤在同一页里既抢版面又让人分不清「这一页到底在干什么」。
      重复清理与入库体检各自有独立入口，不属于本组件界面。
   2) **页内筛选收进左栏**（排序 / 入库 / 年份），和相册管理页同一套口径：
      筛选只收窄右下「待扫描清单」，不影响上方流水线 —— 正在跑的任务不会
      因为换了个筛选就消失（那是撒谎）。
   3) **纵向三层**：页头（组件名 + 动作）→ 单行读数条 →（左筛选 + 右主区）。
      右主区再分两块：上「入库流水线」（主角，占 8/12 + 右 4/12 入库质量），
      下「待扫描清单」（可勾选、可开始扫描的那一批）。
   4) **一屏装得下**。1440×900 减去外壳（顶栏 64）与页内留白后只有约 800px
      可用，所以任务行内距压到 10px、清单只露 3 行 —— 主角是「现在跑到哪」，
      不是「把所有行都摆出来」。装不下就整页滚，绝不裁掉清单底部的主操作。

   硬规矩（与 demo / albums 同构）：本文件只产 HTML 字符串，**不写 style 属性**；
   唯一的内联值是以 CSS 自定义属性传入的「数据」——进度百分比、刻度尺格数、
   标记位置。缺的类一律加进 pages.css，不在这里现编。
   ============================================================ */
(function () {
  "use strict";

  var PAGES = (window.PAGES = window.PAGES || {});

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }
  function ic(name, size) { return window.icon(name, size || 16); }
  /* 数据 → CSS 自定义属性（不是样式） */
  function vars(o) {
    return Object.keys(o).map(function (k) { return k + ":" + o[k] + ";"; }).join("");
  }
  function num(n) {
    return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  }

  /* 刻度环：SVG 画 72 条刻度，前 N 条点亮，中心叠读数。
     与 demo.js 同源 —— 环在这套语汇里读作「仪表」，不是装饰。 */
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

  /* ── 页面元信息：外壳靠它排版面包屑。
     刻意**不给 tabs** —— 本页就是扫描组件本身，页内分区属于别的组件。 ── */
  window.PAGE_META = window.PAGE_META || {};
  window.PAGE_META.scan = {
    active: "scan",
    title: "扫描入库",
    meta: "5 个任务 · 队列 2 · 68% 进行中"
  };

  /* ── 数据：一次算清页面要的全部口径，后面各区块只读这些变量 ───── */
  function buildModel() {
    var D = window.DATA || {};
    var albums = (D.albums || []).slice();
    /* 展示顺序 = 最近变动在前：刚导进来的那一堆，正是最该先扫的 */
    albums.sort(function (a, b) { return String(b.updated).localeCompare(String(a.updated)); });

    var inLib = albums.filter(function (a) { return a.inLibrary; });
    var outLib = albums.filter(function (a) { return !a.inLibrary; });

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
      inLib: inLib,
      outLib: outLib,
      yearMap: yearMap,
      years: years,
      /* 已入库照片 = 已入库各册张数之和；待入库 = 未入库各册张数之和。
         两个数来自同一份相册数据，所以读数条自己不会互相矛盾。 */
      inLibPhotos: inLib.reduce(function (n, a) { return n + (a.count || 0); }, 0),
      outLibPhotos: outLib.reduce(function (n, a) { return n + (a.count || 0); }, 0),
      stats: D.stats || {},
      runtime: D.runtime || {},
      tasks: D.scanTasks || []
    };
  }

  /* ── 页头：组件名 + 一句说明 + 三个动作 ───────────────────────── */
  function headSection() {
    return '<div class="page-head">' +
      '<div class="page-head-main">' +
        '<h1 class="page-title">扫描入库</h1>' +
        '<p class="page-desc">把相册目录里的 EXIF / 影调 / 人物与文档 / 语义向量写进内容库。' +
          "后台执行、切模块不中断；左侧按排序、入库、年份收窄下方待扫描清单。</p>" +
      "</div>" +
      '<div class="page-head-side"><div class="page-actions">' +
        '<button class="btn btn-secondary m-pill" type="button">' + ic("folderOpen", 15) + "添加扫描目录</button>" +
        '<button class="icon-btn is-bordered" type="button" aria-label="扫描性能设置">' + ic("sliders", 16) + "</button>" +
        '<button class="btn btn-primary" type="button">' + ic("play", 15) + "开始扫描</button>" +
      "</div></div>" +
    "</div>";
  }

  /* ── 读数条一格：标签 / 数值 / 脚注同一基线 ───────────────────── */
  function readoutItem(label, figure, unit, foot, alert) {
    return '<div class="readout-item' + (alert ? " is-alert" : "") + '">' +
      '<span class="readout-label">' + esc(label) + "</span>" +
      '<span class="readout-value">' + esc(figure) +
        (unit ? "<small>" + esc(unit) + "</small>" : "") + "</span>" +
      '<span class="readout-foot">' + foot + "</span>" +
    "</div>";
  }

  /* ── 读数条：四组读数，发丝线隔开；不做卡片、不做四个大数字 ───── */
  function readoutSection(M) {
    return '<div class="readout-strip m-surface">' +
      readoutItem("已入库", num(M.inLibPhotos), "张",
        M.inLib.length + " 个目录 · 索引已就绪") +
      readoutItem("待入库", num(M.outLibPhotos), "张",
        M.outLib.length + " 个目录待扫描", true) +
      readoutItem("重复可回收", num(M.stats.dupPhotos || 0), "张",
        esc(M.stats.dupBytes || "") + " 可释放") +
      readoutItem("今日吞吐", num(M.stats.todayAdded || 0), "张",
        '<span class="delta-pill is-up">' + ic("arrowUpRight", 11) +
          num(M.stats.weekAdded || 0) + "</span>本周累计") +
    "</div>";
  }

  /* ── 左栏一行：图标 + 名称 + 计数 ─────────────────────────────── */
  function sideRow(icon, label, count, active) {
    return '<div class="side-row' + (active ? " is-active" : "") + '">' +
      ic(icon, 14) +
      '<span class="side-label">' + esc(label) + "</span>" +
      (count != null ? '<span class="side-count">' + esc(count) + "</span>" : "") +
      "</div>";
  }

  /* ── 左：三组筛选（排序 / 入库 / 年份）────────────────────────
     与相册管理页同一套选项与同一套类；这一栏只收窄下方清单，不碰流水线。 */
  function sideSection(M) {
    var yearRows = M.years.map(function (y) {
      return sideRow("calendar", y + " 年", M.yearMap[y], false);
    }).join("");
    if (M.yearMap.none) yearRows += sideRow("calendar", "未分类", M.yearMap.none, false);

    return '<aside class="split-side m-surface is-scan" aria-label="页内筛选">' +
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
      '<p class="scan-side-note">筛选只收窄下方「待扫描清单」，' +
        "正在跑的任务不受影响。</p>" +
    "</aside>";
  }

  /* ── 阶段尺：五个阶段横向排开，标记落在「当前正在跑的那一格」─────
     --ruler-major 是主刻度格数：5 个阶段 = 4 个区间，主刻度才正好落在
     每个标签的锚点上；写成阶段数 5 会落在 0/20/40…，刻度与标签全部错位。 */
  function stageRuler(stages, nowIndex) {
    var labels = stages.map(function (name, i) {
      return '<span style="' + vars({ left: (i / (stages.length - 1)) * 100 + "%" }) + '">' +
        esc(name) + "</span>";
    }).join("");
    return '<div class="ruler stage-strip" style="' + vars({
      "--ruler-major": stages.length - 1,
      "--ruler-minor": 4
    }) + '">' +
      '<div class="ruler-ticks"></div>' +
      '<span class="ruler-marker" style="' +
        vars({ left: (nowIndex / (stages.length - 1)) * 100 + "%" }) + '"></span>' +
      '<div class="ruler-labels">' + labels + "</div>" +
    "</div>";
  }

  /* ── 任务行：四种状态各自长成它该有的样子 ─────────────────────
     running = 进度 + 实时速度；queued = 灰轨道 + 等待中；
     done = 青柠满格 + 勾 + 完成时刻；error = 红轨道 + 失败数 + 原因。 */
  function taskRow(t) {
    var tag, ink, pct, right;

    if (t.state === "running") {
      tag = '<span class="tag tone-info"><span class="tag-dot"></span>进行中</span>';
      ink = "var(--brand)";
      pct = t.pct + "%";
      right = esc(t.speed) + " · 剩 " + esc(String(t.eta).replace("约 ", ""));
    } else if (t.state === "done") {
      tag = '<span class="tag tone-ok">' + ic("check", 11) + "已完成</span>";
      ink = "var(--lime)";
      pct = t.pct + "%";
      right = esc(String(t.eta).replace("已完成", "").trim()) + " 完成";
    } else if (t.state === "error") {
      tag = '<span class="tag tone-danger"><span class="tag-dot"></span>失败 ' + t.fail + "</span>";
      ink = "var(--red)";
      pct = t.pct + "%";
      right = "文件读取失败";
    } else {
      tag = '<span class="tag tone-neutral"><span class="tag-dot"></span>排队中</span>';
      ink = "var(--ink-faint)";
      pct = "—";
      right = "等待中";
    }

    /* 重复数进路径行（等宽小字），不进标题行：标题行只留「状态」这一件事，
       三枚标签并列会把 226px 的标题行直接顶成两行（实测行高 209px）。 */
    var dupNote = t.dup ? " · 重复 " + num(t.dup) : "";
    /* 运行中但已经有文件出错：另一枚红标签，与「进行中」并存才是真实状态 */
    var failTag = (t.state === "running" && t.fail)
      ? '<span class="tag tone-danger"><span class="tag-dot"></span>失败 ' + t.fail + "</span>"
      : "";

    return '<div class="task-row">' +
      '<div class="task-main">' +
        '<span class="task-name"><span class="task-title" title="' + esc(t.name) + '">' +
          esc(t.name) + "</span>" + tag + failTag + "</span>" +
        '<span class="task-path">' + esc(t.path) + dupNote + "</span>" +
      "</div>" +
      '<div class="task-progress">' +
        '<div class="task-progress-head">' +
          '<span class="task-pct">' + esc(pct) + "</span>" +
          '<span class="task-count">' + num(t.done) + " / " + num(t.total) + "</span>" +
        "</div>" +
        '<span class="bar-track is-sm" style="' + vars({ "--fill": t.pct + "%", "--bar-ink": ink }) +
          '"><i></i></span>' +
      "</div>" +
      '<span class="task-speed">' + right + "</span>" +
    "</div>";
  }

  /* ── 左 8 栏：入库流水线（阶段尺是它的表头） ────────────────────
     卡片头压成一行：这一屏的预算是「五条任务 + 清单三行 + 主操作」，
     头部每多一行，清单就少一行。 */
  function pipelineCard(M) {
    var STAGES = ["EXIF", "影调", "语义索引", "人脸聚类", "去重"];
    var STAGE_NOW = 2;
    return '<section class="bento bento-wide pipeline-card">' +
      '<div class="bento-head is-compact">' +
        '<div class="row-tight">' +
          '<span class="section-mark-title">入库流水线</span>' +
          '<span class="bento-meta">第 ' + (STAGE_NOW + 1) + " 阶段 · " + STAGES[STAGE_NOW] +
            "写入中</span>" +
        "</div>" +
        '<div class="row-tight">' +
          '<span class="tag tone-info"><span class="tag-dot"></span>' + esc(M.runtime.scanPct) + "%</span>" +
          '<button class="btn-text" type="button">' + ic("pause", 13) + "暂停全部</button>" +
        "</div>" +
      "</div>" +
      stageRuler(STAGES, STAGE_NOW) +
      '<div class="task-list">' + M.tasks.map(taskRow).join("") + "</div>" +
    "</section>";
  }

  /* ── 右 4 栏：入库质量 ──────────────────────────────────────────
     刻度环回答「索引补到哪了」，下面一小块回答「能回收多少」。
     两块都指向「还差多少」。刻意不放语义分类分布 —— 那是智慧相册的活，
     放进扫描页就是「第二个入口给同一件事」。 */
  function qualityCard(M) {
    return '<aside class="bento bento-narrow quality-card">' +
      '<div class="bento-head is-compact">' +
        '<div class="row-tight">' +
          '<span class="section-mark-title">入库质量</span>' +
          '<span class="bento-meta">索引覆盖</span>' +
        "</div>" +
        '<span class="tag tone-ok"><span class="tag-dot"></span>正常</span>' +
      "</div>" +
      '<div class="row">' +
        '<span class="ring-wrap">' + tickRing(92, "92", "%", "Coverage", 96) + "</span>" +
        '<dl class="kv-rows u-grow">' +
          '<dt>已建索引</dt><dd class="is-mono">16,952</dd>' +
          '<dt>待补索引</dt><dd class="is-mono">1,474</dd>' +
          '<dt>未分类</dt><dd class="is-mono">1,594</dd>' +
        "</dl>" +
      "</div>" +
      '<div class="side-group">' +
        '<div class="row"><span class="bento-meta">' + ic("compare", 12) + " 重复清理</span>" +
          '<span class="spacer"></span>' +
          '<span class="tag tone-danger"><span class="tag-dot"></span>' + num(M.stats.dupPhotos || 0) + " 张</span>" +
        "</div>" +
        '<div class="row u-mt-8">' +
          '<span class="metric metric-s"><span class="metric-figure">6.2<sup class="metric-unit">GB</sup></span>' +
            '<span class="metric-label">可回收空间</span></span>' +
          '<span class="spacer"></span>' +
          '<button class="btn-text" type="button">查看重复组' + ic("chevronRight", 12) + "</button>" +
        "</div>" +
      "</div>" +
    "</aside>";
  }

  /* ── 待扫描清单的一行 ───────────────────────────────────────────
     勾选 = 这一批要扫的目录；「待扫描」列是 act-on 的数字，
     已入库的目录显示下一轮增量，未入库的显示整册张数。 */
  function dirRow(a, checked) {
    var todo = a.inLibrary ? "增量 12" : num(a.count);
    var stateTag = a.inLibrary
      ? '<span class="tag tone-ok">' + ic("check", 11) + "已入库</span>"
      : '<span class="tag tone-info"><span class="tag-dot"></span>未入库</span>';
    return '<div class="dir-row' + (checked ? " is-on" : "") + '">' +
      '<span class="checkbox' + (checked ? " is-on" : "") + '"><span class="checkbox-box">' +
        (checked ? ic("check", 11) : "") + "</span></span>" +
      '<span class="dir-main">' +
        '<span class="dir-name">' + esc(a.name) + "</span>" +
        '<span class="dir-path">' + esc(a.place || "") + " · 变动 " + esc(a.updated) + "</span>" +
      "</span>" +
      '<span class="dir-year">' + (a.year == null ? "未分类" : a.year + " 年") + "</span>" +
      '<span class="dir-count">' + num(a.count) + " 张</span>" +
      '<span class="dir-tag">' + stateTag + "</span>" +
      '<span class="dir-todo' + (a.inLibrary ? "" : " is-alert") + '">' + esc(todo) + "</span>" +
      '<span class="dir-go">' + ic("chevronRight", 14) + "</span>" +
    "</div>";
  }

  /* 本批扫描内容：四类腿的真实开关状态，直接摆在主操作旁边 */
  function scanKinds() {
    var kinds = [
      { label: "EXIF 基础", on: true },
      { label: "影调分析", on: true },
      { label: "人物 · 文档", on: true },
      { label: "语义向量", on: true }
    ];
    return '<div class="scan-kinds">' + kinds.map(function (k) {
      return '<span class="scan-kind' + (k.on ? " is-on" : "") + '">' +
        (k.on ? ic("check", 11) : ic("plus", 11)) + esc(k.label) + "</span>";
    }).join("") + "</div>";
  }

  /* ── 待扫描清单：受左栏筛选控制的那一批，底部是主操作 ─────────────
     卡片头压成一行：这一屏的高度预算是「流水线 5 行 + 清单 3 行 + 主操作」，
     头顶再堆两行标题就会把主操作推进滚示范区。 */
  function pendingCard(M) {
    /* 行数给足。本卡是 flex 列：头部 / 可滚列表 / 一脚，列表自己滚，
       所以页尾主操作永远在屏内，行数多了也只是内滚。 */
    var rows = M.albums.slice(0, 6).map(function (a) {
      return dirRow(a, a.id === "alb-12");
    }).join("");
    var checked = M.albums.filter(function (a) { return a.id === "alb-12"; });
    var checkedPhotos = checked.reduce(function (n, a) { return n + (a.count || 0); }, 0);

    return '<section class="bento pending-card">' +
      '<div class="bento-head is-compact">' +
        '<div class="row-tight">' +
          '<span class="section-mark-title">待扫描清单</span>' +
          '<span class="bento-meta">' + M.albums.length + " 个目录 · " +
            num(M.outLibPhotos) + " 张待入库 · 最近变动在前</span>" +
        "</div>" +
        '<div class="row-tight">' +
          '<label class="input-shell is-search is-sm">' + ic("search", 14) +
            '<input type="text" placeholder="搜索目录名、路径"></label>' +
        "</div>" +
      "</div>" +
      '<div class="dir-scroll">' +
        '<div class="dir-list">' +
          '<div class="dir-head">' +
            "<span></span><span>目录</span><span>年份</span><span>张数</span>" +
            "<span>状态</span><span>本批待扫</span><span></span>" +
          "</div>" +
          rows +
        "</div>" +
      "</div>" +
      '<div class="dir-foot">' +
        '<span class="dir-foot-read">已选 <b>' + checked.length + "</b> 个目录 · 待扫 <b>" +
          num(checkedPhotos) + "</b> 张</span>" +
        '<span class="spacer"></span>' +
        scanKinds() +
        '<button class="btn btn-primary" type="button">' + ic("play", 14) + "开始扫描入库</button>" +
      "</div>" +
    "</section>";
  }

  /* 右栏：上排主角（流水线 + 入库质量）+ 下排工作区（待扫描清单） */
  function mainColumn(M) {
    return '<section class="split-main">' +
      '<div class="bento-grid is-scan-top">' +
        pipelineCard(M) +
        qualityCard(M) +
      "</div>" +
      pendingCard(M) +
    "</section>";
  }

  PAGES.scan = function render() {
    var M = buildModel();
    /* 高度链：.page-scan(flex column) → .stack(flex:1) → .split(grid,1fr)
       → .split-main(flex column) → .pending-card(flex:1) → .dir-scroll(滚动)。
       每一层都得有确定的「可用高度」，最后一层的 1fr 才有分母。

       为什么上排用 grid-auto-rows:min-content、下排用 flex:1：
       上排（流水线 + 入库质量）是主角，高度就该由它的内容定；
       下排（待扫描清单）是工作区，高度由「剩下多少屏幕」定。
       反过来做就会出两种错：清单被流水线挤到屏外，或者流水线被压得只剩标题。 */
    return '<div class="page page-scan">' +
      headSection() +
      '<div class="stack">' +
        readoutSection(M) +
        '<div class="split is-scan">' +
          sideSection(M) +
          mainColumn(M) +
        "</div>" +
      "</div>" +
    "</div>";
  };
})();
