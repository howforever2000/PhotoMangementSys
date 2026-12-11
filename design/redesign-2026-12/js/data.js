/* ============================================================
   演示数据：栖影真实语义的相册库（不是占位数据）
   为什么集中放一份：四个业务页要共享同一批照片、人物与任务，
   否则 A/B 对比时两版看到的相册名都不一样，比较就失效了。

   图片一律 assets/pN.jpg（与本文件同级目录下的素材库；p10.jpg 已下载
   但没有照片记录引用它，别在业务页里写 p10）。
   每张照片的 tag 按**素材真实内容**写，否则效果图里会出现
   「海边日落」配一张花海这种一眼假的对不上。
   ============================================================ */
(function () {
  "use strict";

  var ASSET = "assets/";

  /* 照片：id / 文件名 / 真实像素尺寸 / 拍摄时间 / 地点 / 语义标签 */
  var photos = [
    /* 比例口径：w/h > 1.4 → wide；1.15–1.4 → land；< 0.85 → portrait；
       0.85–1.15 → square；特别高的竖图（h/w > 1.3）→ tall。
       w/h 均为磁盘上素材的真实像素（System.Drawing 读出，非估算）。 */
    { id: "p1",  file: "p1.jpg",  w: 800, h: 533,  ratio: "wide",     time: "2024-10-06 06:32", place: "黄山 · 光明顶", tag: ["云海", "日出", "雪山"], cam: "SONY A7M4 · 70mm", size: "15.1 MB" },
    { id: "p2",  file: "p2.jpg",  w: 800, h: 533,  ratio: "wide",     time: "2024-11-17 09:06", place: "京都 · 岚山",   tag: ["森林", "晨光", "小径"], cam: "SONY A7M4 · 50mm", size: "11.8 MB" },
    { id: "p3",  file: "p3.jpg",  w: 600, h: 900,  ratio: "tall",     time: "2024-10-04 17:20", place: "上海 · 外滩",   tag: ["人像", "笑容", "城市"], cam: "FUJIFILM X-T5 · 56mm", size: "9.6 MB" },
    { id: "p4",  file: "p4.jpg",  w: 800, h: 1200, ratio: "tall",     time: "2024-09-22 11:15", place: "美国 · 峡谷公路", tag: ["公路", "峡谷", "竖构图"], cam: "SONY A7M4 · 24mm", size: "14.2 MB" },
    { id: "p5",  file: "p5.jpg",  w: 800, h: 477,  ratio: "wide",     time: "2024-08-30 06:55", place: "云南 · 山谷",   tag: ["山谷", "云层", "晨光"], cam: "iPhone 15 Pro", size: "6.8 MB" },
    { id: "p6",  file: "p6.jpg",  w: 600, h: 400,  ratio: "wide",     time: "2024-06-15 13:08", place: "家中 · 客厅",   tag: ["猫", "宠物", "室内"], cam: "SONY A7M4 · 35mm", size: "8.1 MB" },
    { id: "p7",  file: "p7.jpg",  w: 800, h: 533,  ratio: "wide",     time: "2024-05-02 10:34", place: "青海 · 湖畔",   tag: ["湖泊", "小船", "山"], cam: "FUJIFILM X-T5 · 23mm", size: "10.5 MB" },
    { id: "p8",  file: "p8.jpg",  w: 600, h: 400,  ratio: "wide",     time: "2024-03-11 16:47", place: "加州 · 羚羊谷", tag: ["花海", "野花", "晴天"], cam: "iPhone 15 Pro", size: "5.2 MB" },
    { id: "p9",  file: "p9.jpg",  w: 800, h: 533,  ratio: "wide",     time: "2024-01-28 19:12", place: "西藏 · 然乌湖", tag: ["倒影", "日落", "雪山"], cam: "SONY A7M4 · 24mm", size: "13.7 MB" },
    { id: "p11", file: "p11.jpg", w: 600, h: 400,  ratio: "wide",     time: "2023-12-24 19:30", place: "家中 · 餐桌",   tag: ["食物", "晚餐", "室内"], cam: "iPhone 15 Pro", size: "4.9 MB" },
    { id: "p12", file: "p12.jpg", w: 800, h: 534,  ratio: "wide",     time: "2023-10-06 22:20", place: "西藏 · 珠峰大本营", tag: ["银河", "星空", "雪山"], cam: "SONY A7M4 · 20mm", size: "16.4 MB" }
  ];
  photos.forEach(function (p) { p.src = ASSET + p.file; });

  /* 相册：真实相册库该有的样子 —— 有封面、有归属、有最近一次变动。
     year：相册的年份归属（页内「年份」筛选按它分桶；未整理堆没有确定年份，
     用 null 表示，视图里单独归到「未分类」一档）。 */
  var albums = [
    { id: "alb-01", name: "2024 京都秋叶",   count: 486,  cover: "p2",  place: "日本 · 京都",   updated: "2024-11-18", year: 2024, kind: "旅行",  cat: 1, shared: false, dup: 0 },
    { id: "alb-02", name: "猫的日常",         count: 132,  cover: "p6",  place: "本地",          updated: "2024-12-02", year: 2024, kind: "宠物",  cat: 5, shared: true,  dup: 2 },
    { id: "alb-03", name: "山谷与云层",       count: 74,   cover: "p5",  place: "云南",          updated: "2024-08-30", year: 2024, kind: "风光",  cat: 2, shared: false, dup: 0 },
    { id: "alb-04", name: "城市人像",         count: 58,   cover: "p3",  place: "上海 · 外滩",   updated: "2024-10-04", year: 2024, kind: "人像",  cat: 4, shared: true,  dup: 5 },
    { id: "alb-05", name: "峡谷公路",         count: 91,   cover: "p4",  place: "美国 · 犹他",   updated: "2024-09-22", year: 2024, kind: "旅行",  cat: 1, shared: false, dup: 1 },
    { id: "alb-06", name: "湖畔小船",         count: 63,   cover: "p7",  place: "青海",          updated: "2024-05-02", year: 2024, kind: "风光",  cat: 5, shared: false, dup: 0 },
    { id: "alb-07", name: "花海",             count: 117,  cover: "p8",  place: "加州",          updated: "2024-03-11", year: 2024, kind: "风光",  cat: 2, shared: false, dup: 3 },
    { id: "alb-08", name: "黄山云海日出",     count: 42,   cover: "p1",  place: "黄山 · 光明顶", updated: "2024-10-06", year: 2024, kind: "风光",  cat: 3, shared: false, dup: 0 },
    { id: "alb-09", name: "星空与银河",       count: 208,  cover: "p12", place: "西藏",          updated: "2023-10-06", year: 2023, kind: "风光",  cat: 4, shared: false, dup: 7 },
    { id: "alb-10", name: "圣诞晚餐",         count: 26,   cover: "p11", place: "家中",          updated: "2023-12-24", year: 2023, kind: "家庭",  cat: 5, shared: true,  dup: 0 },
    { id: "alb-11", name: "岚山竹林晨光",     count: 55,   cover: "p2",  place: "日本 · 京都",   updated: "2024-11-17", year: 2024, kind: "旅行",  cat: 3, shared: false, dup: 0 },
    { id: "alb-12", name: "待整理 · 手机导入", count: 1284, cover: "p9", place: "iPhone 15 Pro", updated: "2024-12-08", year: null, kind: "未整理", cat: 1, shared: false, dup: 31 }
  ];

  /* 入库状态：效果图上只有「待整理 · 手机导入」这一册整册未入库，
     其余 11 册已入库 —— 与 stats.totalPhotos 的 18,426 张口径一致
     （18,426 − 1,284 = 17,142 张已入库）。 */
  albums.forEach(function (a) { a.inLibrary = a.kind !== "未整理"; });

  /* 相册封面指派：按相册名的语义关键词挑一张对得上的素材。
     为什么不能直接用 albums[].cover —— 那里有几处错配：alb-01（京都秋叶）
     与 alb-11（岚山竹林）共用 p2，效果图上就是「两个京都相册同一张森林图」；
     alb-12（待整理）拿的是 lake 的 p9。12 条规则正好用满 12 张素材，
     p1~p12 各出现一次，不重复，也不串味。
     p10 在 photos 里没有记录（那批素材里没有它的拍摄信息），
     所以封面直接用文件名拼 src，别走 DATA.photo() 的兜底（会退回 p1）。 */
  var COVER_RULES = [
    [/猫|宠物/, "p6"],            /* 猫的日常        → 室内猫 */
    [/峡谷|公路/, "p4"],          /* 峡谷公路        → 公路峡谷（竖图） */
    [/竹林|森林|岚山/, "p2"],     /* 岚山竹林晨光    → 森林小径 */
    [/山谷|云层/, "p5"],          /* 山谷与云层      → 山谷云层 */
    [/云海|日出|雪山/, "p1"],     /* 黄山云海日出    → 雪山云海日出 */
    [/银河|星空/, "p12"],         /* 星空与银河      → 星空银河 */
    [/湖|小船/, "p7"],            /* 湖畔小船        → 湖泊小船 */
    [/花海/, "p8"],               /* 花海            → 花海 */
    [/人像/, "p3"],               /* 城市人像        → 街头人像（竖图） */
    [/晚餐|餐桌/, "p11"],         /* 圣诞晚餐        → 餐桌晚餐 */
    [/京都|秋叶/, "p9"],          /* 2024 京都秋叶   → 湖面倒影日落（素材里最接近秋色的一张） */
    [/待整理|手机/, "p10"]        /* 待整理 · 手机导入 → 城市街景（未整理堆的泛用兜底） */
  ];

  function albumCoverOf(a) {
    var name = String((a && a.name) || "");
    for (var i = 0; i < COVER_RULES.length; i++) {
      if (COVER_RULES[i][0].test(name)) return COVER_RULES[i][1];
    }
    return (a && a.cover) || "p1";
  }

  function albumCoverSrc(a) {
    return ASSET + albumCoverOf(a) + ".jpg";
  }

  /* 封面字幕的显示文案：一格封面去掉两边内边距只剩一百出头像素，
     12px 的字放得下 8 个汉字。「待整理 · 手机导入」硬塞进去会被截成
     「待整理 · 手…」，信息反而丢了 —— 所以长名在封面上只留主名（数据不动）。 */
  function albumShortName(name) {
    return String(name == null ? "" : name).replace(/\s*·\s*手机导入$/, "");
  }

  /* 人物：智慧相册的人脸聚类结果。素材里只有 p3 是人像，
     所以「已命名」的人物头像都用 p3 的裁切（object-fit: cover 会把脸留在框里），
     宠物簇用 p6，未命名簇给「无头像」态 —— 真实产品里也是这么降级的。 */
  var people = [
    { id: "per-01", name: "林知远",   face: "p3",  count: 386, named: true,  cat: 1, kind: "person" },
    { id: "per-02", name: "苏念",     face: "p3",  count: 274, named: true,  cat: 5, kind: "person" },
    { id: "per-03", name: "林小满",   face: "p3",  count: 198, named: true,  cat: 4, kind: "person" },
    { id: "per-04", name: "小橘",     face: "p6",  count: 96,  named: true,  cat: 2, kind: "pet" },
    { id: "per-05", name: "待命名 1", face: "p3",  count: 41,  named: false, cat: 3, kind: "person" },
    { id: "per-06", name: "待命名 2", face: "p3",  count: 28,  named: false, cat: 3, kind: "person" },
    { id: "per-07", name: "陈屿",     face: "p3",  count: 63,  named: true,  cat: 2, kind: "person" },
    { id: "per-08", name: "待命名 3", face: "p3",  count: 17,  named: false, cat: 3, kind: "person" }
  ];

  /* 创意工坊工具：真实产品里的能力，按「修 / 造 / 换」三组 */
  var tools = [
    { id: "auto-grade", name: "自动调色",     sub: "按场景匹配胶片曲线", group: "修", icon: "sliders",  badge: "本地" },
    { id: "beauty",     name: "人像美化",     sub: "磨皮 / 亮眼 / 液化",  group: "修", icon: "user",     badge: "本地" },
    { id: "film-sim",   name: "胶片模拟",     sub: "14 种胶片预设",       group: "修", icon: "film",     badge: "本地" },
    { id: "compress",   name: "批量压缩",     sub: "保持 EXIF 与色彩",    group: "修", icon: "box",      badge: "" },
    { id: "color-transfer", name: "色彩迁移", sub: "以参考图定调",        group: "造", icon: "palette",  badge: "AI" },
    { id: "ai-expand",  name: "智能扩图",     sub: "补边不补糊",          group: "造", icon: "maximize", badge: "AI" },
    { id: "ai-erase",   name: "去除杂物",     sub: "圈选即抹除",          group: "造", icon: "wand",     badge: "AI" },
    { id: "face-swap",  name: "换脸合成",     sub: "需人物库已命名",      group: "换", icon: "compare",  badge: "AI" },
    { id: "restore",    name: "老照片修复",   sub: "去划痕 / 上色",       group: "换", icon: "sparkles", badge: "AI" }
  ];

  /* 扫描任务：入库流水线的真实状态组合（跑 / 排队 / 完成 / 出错） */
  var scanTasks = [
    { id: "sc-01", name: "iPhone 15 Pro 导入", path: "D:\\Photo\\2024-12-08-手机", state: "running", pct: 68, done: 874, total: 1284, dup: 31, fail: 0,  speed: "42 张/秒", eta: "约 1 分 20 秒" },
    { id: "sc-02", name: "外置硬盘 · 旅行归档", path: "E:\\Archive\\Travel", state: "running", pct: 34, done: 1204, total: 3540, dup: 88, fail: 3, speed: "38 张/秒", eta: "约 3 分 05 秒" },
    { id: "sc-03", name: "NAS · 家庭相册",     path: "\\\\NAS\\family\\2023", state: "queued", pct: 0, done: 0, total: 2860, dup: 0, fail: 0, speed: "—", eta: "等待中" },
    { id: "sc-04", name: "SD 卡 · 相机直读",   path: "F:\\DCIM\\100MSDCF",  state: "done", pct: 100, done: 486, total: 486, dup: 12, fail: 0, speed: "55 张/秒", eta: "已完成 14:26" },
    { id: "sc-05", name: "旧电脑 · 2019 备份", path: "G:\\Backup\\2019",    state: "error", pct: 12, done: 62, total: 512, dup: 0, fail: 8, speed: "—", eta: "8 个文件读取失败" }
  ];

  /* 语义检索：智慧相册里可以直接点的自然语言问句 */
  var queries = [
    { text: "雪山日出", hits: 42, hot: true },
    { text: "星空银河", hits: 208, hot: true },
    { text: "湖面倒影", hits: 63, hot: true },
    { text: "森林小径", hits: 486 },
    { text: "花海", hits: 117 },
    { text: "公路旅行", hits: 91 },
    { text: "带猫的照片", hits: 132 },
    { text: "餐桌美食", hits: 26 },
    { text: "逆光人像", hits: 58 },
    { text: "模糊照片", hits: 34 },
    { text: "重复图片", hits: 48 },
    { text: "没有地点的照片", hits: 96 }
  ];

  /* 语义标签云：命中数决定字号档位 */
  var semanticTags = [
    { text: "风光", hits: 908, hot: true },
    { text: "旅行", hits: 1840, hot: true },
    { text: "雪山", hits: 512, hot: true },
    { text: "湖泊", hits: 466, hot: true },
    { text: "星空", hits: 208 },
    { text: "人像", hits: 386 },
    { text: "宠物", hits: 132 },
    { text: "食物", hits: 96 },
    { text: "室内", hits: 288 },
    { text: "文档翻拍", hits: 23 },
    { text: "屏幕截图", hits: 312 },
    { text: "表情包", hits: 57 }
  ];

  /* 库整体读数：所有页的 statband 都从这里取，保证数字互相自洽 */
  var stats = {
    totalPhotos: 18426,
    totalAlbums: 12,
    totalPeople: 8,
    totalPlaces: 34,
    librarySize: "412.6 GB",
    capacity: "2.0 TB",
    usedPct: 21,
    dupPhotos: 48,
    dupBytes: "6.2 GB",
    blurry: 34,
    noPlace: 96,
    lastScan: "2024-12-08 14:26",
    indexState: "已就绪",
    modelState: "VCR v2 · 已加载",
    todayAdded: 1284,
    weekAdded: 3540
  };

  /* 顶栏状态胶囊用的小读数 */
  var runtime = {
    scanning: true,
    scanPct: 68,
    queue: 2,
    gpu: "Vulkan · RTX 4070",
    model: "VLM 2.6",
    version: "v1.8.2"
  };

  var me = { name: "林知远", role: "本机库 · 管理员", initial: "林" };

  window.DATA = {
    asset: ASSET,
    photos: photos,
    albums: albums,
    people: people,
    tools: tools,
    scanTasks: scanTasks,
    queries: queries,
    semanticTags: semanticTags,
    stats: stats,
    runtime: runtime,
    me: me,
    /* 便捷取图：src('p1') → assets/p1.jpg */
    src: function (id) {
      var p = photos.filter(function (x) { return x.id === id; })[0];
      return p ? p.src : ASSET + "p1.jpg";
    },
    /* 相册封面（唯一指派口）：封面语义规则只写在上面一处，
       业务页一律调这两个，不再各自维护第二份关键词表。 */
    albumCoverOf: albumCoverOf,
    albumCoverSrc: albumCoverSrc,
    albumShortName: albumShortName,
    /* 按 id 取整条照片记录（业务页要读比例、标签、时间） */
    photo: function (id) {
      return photos.filter(function (x) { return x.id === id; })[0] || photos[0];
    }
  };
})();
