# 栖影 LUMA PERCH · 重设计效果图工程（2026-12）

> **这是一个纯静态效果图工程，不改任何产品代码。**
> 目录之外的 `src/`、`src-tauri/`、`design/preview/` 一律不动。
> 目的：在动产品之前，先把「珍珠玻璃（Pearl Glass）」这套设计语言在栖影的真实业务页上跑一遍，
> 用两版外壳 × 两套主题横着比，再决定改哪版。

---

## 一、怎么打开

零构建、零依赖，双击就开：

| 想看什么 | 打开 |
|---|---|
| 全部效果图总览（iframe 实时渲染） | `index.html` |
| 单页整屏（截图用） | `page.html?page=albums&shell=a&theme=light` |
| 组件样板页（先看这个） | `page.html?page=demo&shell=b&theme=dark` |

`page.html` 的三个 query 参数：

| 参数 | 取值 | 说明 |
|---|---|---|
| `page` | `demo` / `albums` / `scan` / `workshop` / `smart` | 没实现的页会渲染显眼的「本页尚未实现」占位 |
| `shell` | `a` / `b` | 外壳版本，缺省 `a` |
| `theme` | `light` / `dark` | 主题，缺省 `light` |

---

## 二、怎么截图

```powershell
cd "D:\YUAN HAO\Documents\PersonalIdeaProject\PhotoMangementSys\design\redesign-2026-12"
node shot.cjs
```

输出到 `out/{page}-{shell}-{theme}.png`，视口 **1440×900**，`deviceScaleFactor: 2`。

- 全量 = 4 页 × 2 外壳 × 2 主题 = **16 张**，外加样板页 4 张。
- **只跑自己那页**：`node shot.cjs --only=albums` → 只出 4 张，四个 worker 并行不打架。
- 某个 `window.PAGES[x]` 不存在时打印 `skip x` 并继续，**不会中断**。
- 控制台 `error` / `warning` 与 `pageerror` 都会打到终端；有问题时退出码为 1。
  （`file://` 下缺页脚本的 404 是预期行为，已被过滤。）

---

## 三、目录结构

```
design/redesign-2026-12/
├── README.md                 本文件
├── index.html                总览页：16 张效果图的 iframe 网格 + 说明
├── page.html                 单页渲染器：?page=&shell=&theme=
├── shot.cjs                  Playwright 截图脚本
├── css/
│   ├── tokens.css            珍珠玻璃令牌（浅色 :root + 深色 [data-theme="dark"]）
│   ├── base.css              重置、焦点环、选区、滚动条、tabular-nums、颗粒层
│   ├── materials.css         m-rail / m-pill / m-float / m-surface / m-groove
│   ├── components.css        btn / icon-btn / input-shell / segmented / tag / panel /
│   │                         switch / checkbox / kbd / delta-pill / metric / spec-plate /
│   │                         tick-ring / bar-track / float-bar / 仪器化语汇
│   ├── shell-a.css           外壳 A 骨架（舞台留边 + 深色圆角外框 + 左轨 + 顶栏）
│   ├── shell-b.css           外壳 B 骨架（全屏沉浸 + 顶栏玻璃浮带 + 导航胶囊 + 二级 rail）
│   └── pages.css             四个业务页共享的版式类
└── js/
    ├── icons.js              自绘 SVG 图标集（线性，stroke 1.6，viewBox 24）
    ├── data.js               演示数据（相册、照片、人物、工具、扫描任务、读数）
    ├── shell.js              window.renderShell({variant, theme, active, page, …})
    └── pages/
        └── demo.js           组件样板页（window.PAGES.demo）
```

四个业务页由并行的 worker 各自补上：`js/pages/albums.js`、`scan.js`、`workshop.js`、`smart.js`。

---

## 四、A / B 两版外壳是什么

两版**共用同一套令牌、材质、组件类，以及完全相同的页面内容 DOM**。
差异只在骨架 CSS，所以 A/B 比的是**骨架**，不是内容。

### 外壳 A · 舞台外框（参考站原样）

```
.stage                      8px 舞台留边，露出深色底
└─ .app-frame               10px 深色边框 + 38px 圆角，两团静态漫射光
   ├─ .rail.m-rail          232px 导航轨：品牌 → 四个主模块 → 库容量
   └─ .workspace
      ├─ .topbar            64px 顶栏：面包屑 + 搜索胶囊 + 状态胶囊 + 主题 + 用户
      └─ .content           滚动区，可带 .a-subtabs 二级导航横带
         └─ .page
```

观感：像一台摆在珍珠台面上的仪器，外框是「机身」，画布是「屏幕」。

### 外壳 B · 全屏沉浸

```
.b-stage                    100dvh，画布铺满，无留边无外框
├─ .b-topfloat              一条玻璃浮带（m-float 强度略降）：品牌 + 导航胶囊 + 搜索 + 状态 + 用户
└─ .b-content
   ├─ .b-subrail            页面内二级 rail（sticky，滚动时悬在照片上）
   └─ .page
```

观感：照片贴到屏幕边缘，chrome 只剩一条浮带，适合「内容即界面」的浏览场景。

> 两版都支持 `tabs`：页面在 `window.PAGE_META[key].tabs` 里声明，外壳负责排版成
> `.a-subtabs` 或 `.b-subrail`，业务页不用自己画导航。
>
> **导航只保留四个业务模块**（相册管理 / 扫描入库 / 创意工坊 / 智慧相册）。
> 「主页」是入口而不是模块，已从导航移除；每个模块页的页头就是它自己的上一级。
> demo 样板页不属于任何模块，`page.html` 在它上面默认高亮「相册管理」，
> 免得截图里的导航整条是灰的。

---

## 四·五、相册管理页（albums）的版式决定

这一页改过两轮结构，改动的**理由**写在 `js/pages/albums.js` 头部，落地时要一起读：

- **无壳（`bare: true`）**。顶部四模块导航胶囊与左侧 232px 导航轨都不出现：
  这是「相册管理」这一个组件的界面稿，检验的是页内信息组织与控件，不是全站导航。
  `page.html` 直接把页面落进 `#root`，所以 `?shell=a|b` 对它的渲染结果相同，
  只有 `?theme=` 起作用。产品里 `/albums` 仍是 AppShell 下的路由，
  落地时把本页的 `.page` 内容直接塞进该路由即可。
- **没有二级 tabs**。入库筛选只在左栏出现一次 —— 同页出现两个同名筛选，
  用户会以为它们在筛不同的东西。
- **纵向三层**：页头（标题 + 动作）→ 单行读数条 → （左筛选 + 右封面墙）。
  读数条刻意做成单行（标签 / 数值 / 脚注同基线），不做四个大数字：
  那一行高度要留给封面墙，相册管理的主角是「一屏看见全库有哪几册」。
- **整页 `height: 100dvh` + `.albums-frame` 自滚动**。高度链必须是确定值，
  封面墙的 `1fr` 行高才有分母；给 `min-height` 会让 1fr 退化成按内容撑开，
  一屏只看得见 2 行。
- **封面墙 5 列 × 3 行**。12 册 = 主格 2×2 + 11 格 = 15 格，正好铺满，
  末行不留空槽。行高 `minmax(130px, 1fr)`：屏幕够高就铺满，不够就滚动而不压扁格子。
  内容收在 `max-width: 1400px` 居中 —— 无壳后没有导航轨占宽，不限宽一格会到 250px 以上。

---

## 五、加一页怎么做

1. 新建 `js/pages/<page>.js`：

```js
window.PAGES = window.PAGES || {};
window.PAGES.albums = function render(ctx) {
  // ctx = { page, variant: 'a'|'b', theme: 'light'|'dark', active, meta }
  return '<div class="page">…</div>';
};
```

2. 可选：给外壳提供标题、面包屑与二级导航

```js
window.PAGE_META = window.PAGE_META || {};
window.PAGE_META.albums = {
  active: 'albums',            // 高亮哪个一级导航（默认同 page key）
  title: '相册管理',            // 面包屑末级
  meta: '12 个相册 · 18,426 张', // 面包屑后面的灰字
  tabs: [                      // 二级导航；不给就没有
    { label: '全部相册', count: 12, active: true },
    { label: '最近导入', count: 3 },
    { label: '共享给我', count: 2 }
  ]
};
```

3. 截图：`node shot.cjs --only=<page>` → `out/<page>-{a,b}-{light,dark}.png`

4. 在 `index.html` 的 `PAGES` 数组里把该页 `done` 改成 `true`。

### 硬规矩（后面的人会依赖）

- **零构建**：原生 HTML/CSS/JS，`file://` 直接打开。不要 npm 依赖、不要 ES module import
  （用普通 `<script>` + 全局变量，避开 `file://` 的 CORS 限制）。
- **不写内联样式**。唯一允许写 `style` 的地方是**数据**：进度百分比、柱高、缩略图宽度，
  以 CSS 自定义属性传进去（`--fill` / `--h` / `--mosaic-row`）。
- **不自造类名**。需要新样式就加进 `pages.css`，控件外观加进 `components.css`。
- **不用 emoji 当图标**，一律 `window.icon('name', size)`。
- **照片**一律 `../preview/assets/pN.jpg`（`p10` 不存在），全部 `object-fit: cover`。
- **数字**一律 `font-variant-numeric: tabular-nums`；等宽字体只给数字、编码、时间、权限码。
- **卡片不能做成「图标+标题+描述」的同尺寸网格**。相册管理的主体必须是照片墙。

---

## 六、设计令牌速查

| 类别 | 令牌 | 浅色 | 深色 |
|---|---|---|---|
| 舞台 | `--stage` | `#dfe3e2` | `#090b0c` |
| 外框 | `--frame` | `#17191d` | `#000` |
| 画布 | `--canvas` | `#f6f8f7` | `#121517` |
| 主强调 | `--brand` | `#c8912f` 琥珀金 | `#e0b25e` |
| 状态 | `--lime` | `#82dd2d` 青柠（只给「正常/已完成」） | 同 |
| 警示 | `--red` | `#ff5a50` | 同 |

**用色纪律**：琥珀 = 主操作 / 选中 / 焦点；青柠 = 正常 / 已完成 / 已启用；
红 = 错误 / 危险；分类色（`--cat-1..5`）只区分类别，不承载状态含义。

品牌标记是深色圆角方块 + 一颗**琥珀**圆点（参考站原本是青柠点，这里换掉，
因为青柠已收窄成状态色，不该出现在品牌上）。

---

## 七、已知取舍

- **材质是静态的**：`backdrop-filter` 在截图里能正常出效果，但 hover / 指针光等交互态
  只用 `.is-hover` 之类的静态类展示，不接 JS 事件 —— 效果图不是原型。
- **刻度环 / 柱状图 / 趋势线**用手写 SVG 或 CSS 变量传数据，不引图表库。
  理由同上：零依赖优先。
- **`--fill` 注册为 `inherits: true`**。参考站是 `false`，但那会让「值写在轨道上、
  宽度写在子元素上」的进度条读到初始值 0，全部进度条宽度为 0。
- **`.tick-ring` 的 `stroke-width` 用 1.2 / 1.7 而不是参考站的 `.012`**：
  参考站按 `viewBox="0 0 1 1"` 写的，本工程统一 `viewBox="0 0 100 100"`，
  直接照搬会细到不可见。
