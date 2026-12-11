/* ============================================================
   自绘图标集：线性图标，stroke 1.6，viewBox 24，currentColor 描边。
   为什么自绘：效果图要 100% 离线（file:// 打开），且 emoji 会随系统换字形、
   粗细不齐，落在「仪器化」语汇里会立刻掉档。
   用法：ICONS.name（字符串）或 window.icon('name', 18)（带尺寸的 <svg>）。
   ============================================================ */
(function () {
  "use strict";

  /* 每个图标只写 <path>/<circle> 等形状，外层的 <svg> 由 ICONS 统一包，
     保证线宽、圆头、线帽、填充全部一致。 */
  var SHAPES = {
    /* ── 导航 ── */
    home: '<path d="M4 10.6 12 4l8 6.6V19a1 1 0 0 1-1 1h-4v-5.5H9V20H5a1 1 0 0 1-1-1z"/>',
    albums: '<rect x="3.2" y="5" width="12" height="14" rx="2.2"/><path d="M18.4 6.4v11.2M21 8.2v7.6"/><path d="M6.4 14.4l2.6-2.6 2.4 2.4 1.4-1.3 1.4 1.4"/>',
    scan: '<path d="M4 8.4V6a2 2 0 0 1 2-2h2.4M15.6 4H18a2 2 0 0 1 2 2v2.4M20 15.6V18a2 2 0 0 1-2 2h-2.4M8.4 20H6a2 2 0 0 1-2-2v-2.4"/><path d="M4 12h16"/>',
    workshop: '<path d="M14.6 4.6 19.4 9.4 9.8 19H5v-4.8z"/><path d="M13 6.2l4.8 4.8"/><path d="M17.6 3.4l3 3"/>',
    smart: '<path d="M12 3.4l1.9 4.3 4.6.5-3.5 3.1 1 4.6L12 13.6l-4 2.3 1-4.6L5.5 8.2l4.6-.5z"/><path d="M18.6 16.4l.8 1.9 2 .8-2 .8-.8 1.9-.8-1.9-2-.8 2-.8z"/>',

    /* ── 通用动作 ── */
    search: '<circle cx="10.8" cy="10.8" r="6"/><path d="M15.2 15.2 20 20"/>',
    sidebar: '<rect x="3.4" y="4.4" width="17.2" height="15.2" rx="2.6"/><path d="M9.4 4.4v15.2"/>',
    contrast: '<circle cx="12" cy="12" r="8.2"/><path d="M12 3.8v16.4a8.2 8.2 0 0 0 0-16.4z" fill="currentColor" stroke="none"/>',
    chevronRight: '<path d="M9.5 5.5 16 12l-6.5 6.5"/>',
    chevronDown: '<path d="M5.5 9.5 12 16l6.5-6.5"/>',
    chevronLeft: '<path d="M14.5 5.5 8 12l6.5 6.5"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    minus: '<path d="M5 12h14"/>',
    close: '<path d="M6.2 6.2l11.6 11.6M17.8 6.2 6.2 17.8"/>',
    check: '<path d="M5 12.6 9.6 17.2 19 7.4"/>',
    more: '<circle cx="6" cy="12" r="1.3"/><circle cx="12" cy="12" r="1.3"/><circle cx="18" cy="12" r="1.3"/>',
    filter: '<path d="M4 6h16M7 12h10M10 18h4"/>',
    sort: '<path d="M7 4.6v14.8M4 16.4 7 19.4l3-3"/><path d="M17 19.4V4.6M14 7.6 17 4.6l3 3"/>',
    grid: '<rect x="4" y="4" width="6.4" height="6.4" rx="1.6"/><rect x="13.6" y="4" width="6.4" height="6.4" rx="1.6"/><rect x="4" y="13.6" width="6.4" height="6.4" rx="1.6"/><rect x="13.6" y="13.6" width="6.4" height="6.4" rx="1.6"/>',
    list: '<path d="M8.4 6.6h11.6M8.4 12h11.6M8.4 17.4h11.6"/><circle cx="4.6" cy="6.6" r="1.1"/><circle cx="4.6" cy="12" r="1.1"/><circle cx="4.6" cy="17.4" r="1.1"/>',
    refresh: '<path d="M19.2 12a7.2 7.2 0 1 1-2.2-5.1"/><path d="M19.4 4.4v4.2h-4.2"/>',
    play: '<path d="M8.4 5.6 18.4 12l-10 6.4z"/>',
    pause: '<path d="M9 5.6v12.8M15 5.6v12.8"/>',
    settings: '<circle cx="12" cy="12" r="2.8"/><path d="M12 3.6v2.2M12 18.2v2.2M4.6 12H6.8M17.2 12h2.2M6.8 6.8l1.6 1.6M15.6 15.6l1.6 1.6M17.2 6.8l-1.6 1.6M8.4 15.6l-1.6 1.6"/>',
    sliders: '<path d="M4 7.4h9M17 7.4h3M4 16.6h3M11 16.6h9"/><circle cx="15" cy="7.4" r="2.2"/><circle cx="9" cy="16.6" r="2.2"/>',

    /* ── 文件与库 ── */
    folder: '<path d="M3.6 7.6a2 2 0 0 1 2-2h3.3l2 2.4h7.5a2 2 0 0 1 2 2v7.6a2 2 0 0 1-2 2H5.6a2 2 0 0 1-2-2z"/>',
    folderOpen: '<path d="M3.6 8.4a2 2 0 0 1 2-2h3.2l2 2.2h6.8a2 2 0 0 1 2 2"/><path d="M3.6 8.4 5.4 17a2 2 0 0 0 2 1.6h9.4a2 2 0 0 0 2-1.6l1.4-5.4H6.2"/>',
    image: '<rect x="3.6" y="5" width="16.8" height="14" rx="2.4"/><circle cx="8.8" cy="9.8" r="1.6"/><path d="M4.4 16.6l4.6-4.2 3.4 3 2.6-2.2 4.4 4"/>',
    camera: '<path d="M3.6 8.8a2 2 0 0 1 2-2h1.9l1.4-2h6.2l1.4 2h1.9a2 2 0 0 1 2 2v8.4a2 2 0 0 1-2 2H5.6a2 2 0 0 1-2-2z"/><circle cx="12" cy="12.8" r="3.4"/>',
    film: '<rect x="3.6" y="5" width="16.8" height="14" rx="2.2"/><path d="M8.2 5v14M15.8 5v14M3.6 9.6h4.6M3.6 14.4h4.6M15.8 9.6h4.6M15.8 14.4h4.6"/>',
    upload: '<path d="M12 16.4V5.2M7.6 9.6 12 5.2l4.4 4.4"/><path d="M4.6 15.6v2.4a2 2 0 0 0 2 2h10.8a2 2 0 0 0 2-2v-2.4"/>',
    download: '<path d="M12 4.6v11.2M7.6 11.4 12 15.8l4.4-4.4"/><path d="M4.6 15.6v2.4a2 2 0 0 0 2 2h10.8a2 2 0 0 0 2-2v-2.4"/>',
    trash: '<path d="M4.8 7.2h14.4M9.6 7.2V5.4a1.4 1.4 0 0 1 1.4-1.4h2a1.4 1.4 0 0 1 1.4 1.4v1.8"/><path d="M6.6 7.2l.9 11.2a2 2 0 0 0 2 1.8h5a2 2 0 0 0 2-1.8l.9-11.2"/><path d="M10.4 10.8v5.6M13.6 10.8v5.6"/>',
    hardDrive: '<rect x="3.4" y="5.6" width="17.2" height="6.4" rx="2"/><rect x="3.4" y="12" width="17.2" height="6.4" rx="2"/><path d="M7 8.8h.01M7 15.2h.01"/>',
    layers: '<path d="M12 3.8 20 8l-8 4.2L4 8z"/><path d="M4 12.4 12 16.6l8-4.2M4 16.2 12 20.4l8-4.2"/>',
    box: '<path d="M12 3.8 20 8v8l-8 4.2L4 16V8z"/><path d="M4 8l8 4.2L20 8M12 12.2v8"/>',

    /* ── 人、标签、地点、时间 ── */
    users: '<circle cx="9.4" cy="9" r="3.2"/><path d="M3.8 19.2a5.6 5.6 0 0 1 11.2 0"/><path d="M16 6.2a3 3 0 0 1 0 5.6M17.4 19.2a5.4 5.4 0 0 0-2.2-4.2"/>',
    user: '<circle cx="12" cy="8.6" r="3.6"/><path d="M5 20a7 7 0 0 1 14 0"/>',
    tag: '<path d="M11.2 3.8H5.4a1.6 1.6 0 0 0-1.6 1.6v5.8l9 9 7.4-7.4z"/><circle cx="8.2" cy="8.2" r="1.4"/>',
    mapPin: '<path d="M12 21s6.4-6.1 6.4-10.6a6.4 6.4 0 1 0-12.8 0C5.6 14.9 12 21 12 21z"/><circle cx="12" cy="10.2" r="2.4"/>',
    calendar: '<rect x="3.6" y="5.4" width="16.8" height="15" rx="2.4"/><path d="M3.6 10h16.8M8.4 3.4v3.6M15.6 3.4v3.6"/>',
    clock: '<circle cx="12" cy="12" r="8.2"/><path d="M12 7.6V12l3.2 2"/>',

    /* ── 智能 / 创作 ── */
    sparkles: '<path d="M9.4 3.8l1.5 3.6 3.6 1.5-3.6 1.5-1.5 3.6L7.9 10.4 4.3 8.9l3.6-1.5z"/><path d="M16.6 13.4l1 2.4 2.4 1-2.4 1-1 2.4-1-2.4-2.4-1 2.4-1z"/>',
    wand: '<path d="M5 19 15.6 8.4"/><path d="M14 5.2l1 2.2 2.2 1-2.2 1-1 2.2-1-2.2-2.2-1 2.2-1z"/><path d="M19.4 13.6l.6 1.4 1.4.6-1.4.6-.6 1.4-.6-1.4-1.4-.6 1.4-.6z"/>',
    crop: '<path d="M6.4 3.4v13.2a1 1 0 0 0 1 1h13.2"/><path d="M3.4 6.4h13.2a1 1 0 0 1 1 1v13.2"/>',
    palette: '<path d="M12 3.6a8.4 8.4 0 0 0 0 16.8c1.4 0 2-.9 2-1.9 0-1.5 1.1-2.2 2.4-2.2h1.4a3 3 0 0 0 3-3 9.6 9.6 0 0 0-8.8-9.7z"/><circle cx="8.4" cy="10.4" r="1.2"/><circle cx="12" cy="7.6" r="1.2"/><circle cx="15.8" cy="10.2" r="1.2"/>',
    sun: '<circle cx="12" cy="12" r="4"/><path d="M12 3.4v2M12 18.6v2M3.4 12h2M18.6 12h2M6 6l1.4 1.4M16.6 16.6 18 18M18 6l-1.4 1.4M7.4 16.6 6 18"/>',
    moon: '<path d="M20 14.4A8.4 8.4 0 0 1 9.6 4 8.6 8.6 0 1 0 20 14.4z"/>',
    target: '<circle cx="12" cy="12" r="8.2"/><circle cx="12" cy="12" r="4.2"/><circle cx="12" cy="12" r="1.1" fill="currentColor" stroke="none"/>',
    zap: '<path d="M13.4 3.6 6 13.4h4.8L10.6 20.4 18 10.6h-4.8z"/>',
    cpu: '<rect x="6.4" y="6.4" width="11.2" height="11.2" rx="2.2"/><rect x="10" y="10" width="4" height="4" rx="1"/><path d="M9.6 3.6v2.8M14.4 3.6v2.8M9.6 17.6v2.8M14.4 17.6v2.8M3.6 9.6h2.8M3.6 14.4h2.8M17.6 9.6h2.8M17.6 14.4h2.8"/>',
    scanLine: '<path d="M4 8.4V6a2 2 0 0 1 2-2h2.4M15.6 4H18a2 2 0 0 1 2 2v2.4M20 15.6V18a2 2 0 0 1-2 2h-2.4M8.4 20H6a2 2 0 0 1-2-2v-2.4"/><path d="M8 12h8"/>',
    eye: '<path d="M2.6 12S6 6.4 12 6.4 21.4 12 21.4 12 18 17.6 12 17.6 2.6 12 2.6 12z"/><circle cx="12" cy="12" r="3"/>',
    star: '<path d="M12 4.2l2.4 5 5.4.7-4 3.8 1 5.4L12 16.6l-4.8 2.5 1-5.4-4-3.8 5.4-.7z"/>',
    heart: '<path d="M12 20s-7.6-4.6-7.6-9.6A4.4 4.4 0 0 1 12 7.6a4.4 4.4 0 0 1 7.6 2.8C19.6 15.4 12 20 12 20z"/>',
    share: '<circle cx="17.6" cy="6" r="2.6"/><circle cx="6.4" cy="12" r="2.6"/><circle cx="17.6" cy="18" r="2.6"/><path d="M8.7 10.7 15.3 7.3M8.7 13.3l6.6 3.4"/>',
    lock: '<rect x="4.8" y="10.4" width="14.4" height="9.6" rx="2.4"/><path d="M8.4 10.4V8a3.6 3.6 0 0 1 7.2 0v2.4"/>',
    key: '<circle cx="8.4" cy="15.6" r="3.4"/><path d="M10.9 13.1 19 5M16.4 7.6l2 2M18.4 5.6l2 2"/>',
    logout: '<path d="M9.6 4.6H6a2 2 0 0 0-2 2v10.8a2 2 0 0 0 2 2h3.6"/><path d="M14.6 8.2 18.4 12l-3.8 3.8M18.4 12H9.2"/>',
    info: '<circle cx="12" cy="12" r="8.2"/><path d="M12 11v5.4"/><circle cx="12" cy="7.8" r=".9" fill="currentColor" stroke="none"/>',
    alert: '<path d="M12 4.4 20.8 19.6H3.2z"/><path d="M12 10v4"/><circle cx="12" cy="16.8" r=".9" fill="currentColor" stroke="none"/>',
    arrowRight: '<path d="M4.6 12h14.8M13.6 6.2 19.4 12l-5.8 5.8"/>',
    arrowUpRight: '<path d="M7 17 17 7M9.4 7H17v7.6"/>',
    maximize: '<path d="M9 4.6H4.6V9M15 4.6h4.4V9M15 19.4h4.4V15M9 19.4H4.6V15"/>',
    compare: '<rect x="3.6" y="5" width="7.4" height="14" rx="2"/><rect x="13" y="5" width="7.4" height="14" rx="2"/>'
  };

  /* 统一外壳：stroke 1.6、圆头、圆角连接、不填充。
     只给需要实心的小点（circle r<1.4）留 fill:currentColor，其它一律描边。 */
  function wrap(inner, size, extra) {
    var s = size || 18;
    return '<svg class="ico' + (extra ? ' ' + extra : '') + '" width="' + s + '" height="' + s +
      '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' +
      inner + "</svg>";
  }

  var ICONS = {};
  Object.keys(SHAPES).forEach(function (name) {
    ICONS[name] = wrap(SHAPES[name], 18);
  });

  /* 便捷函数：icon('albums', 20) → 指定尺寸的 svg 字符串 */
  window.icon = function (name, size) {
    var inner = SHAPES[name];
    if (!inner) {
      /* 缺图标时画一个问号方块，而不是静默空白 —— 效果图里空位比丑更糟 */
      inner = '<rect x="4.6" y="4.6" width="14.8" height="14.8" rx="3"/><path d="M9.8 9.6a2.3 2.3 0 1 1 2.9 2.2v1.4"/><circle cx="12.7" cy="16.4" r=".9" fill="currentColor" stroke="none"/>';
    }
    return wrap(inner, size);
  };

  window.ICONS = ICONS;
})();
