/* ============================================================
   创意工坊（workshop）效果图页 —— 占位文件，等待并行 worker 填充。

   ⚠️ 本文件当前**故意不注册** window.PAGES.workshop，也不声明 PAGE_META。
   原因（两条，都是这套地基的既有机制，别绕过）：

   1) page.html 加载 js/pages/<page>.js 时，若 window.PAGES[key] 不是函数，
      就把 null 交给 window.renderShell()，外壳（A/B 两版都）渲染
      「本页尚未实现」占位屏 —— 这同时证明了外壳、令牌、材质是好的。
      一旦这里注册了空函数，占位屏会消失，取而代之的是一屏空白，
      看起来像「写完了但没内容」，比明说没做更糟。

   2) shot.cjs 靠 window.__PAGE_READY__.implemented 判断实现与否：
     注册了就截图，没注册就 console.log('skip workshop') 并跳过。
      注册空函数会让它截出 4 张空白 PNG 塞进 out/，污染总览页对比。

   ── 填充时按这个顺序做 ──────────────────────────────────────
   1. 先读 README「五、加一页怎么做」与「硬规矩」，再读 js/pages/albums.js
      和 scan.js 的文件头 —— 两个已完成的页把踩过的样式坑写在那儿了。
   2. 在 js/pages/ 下把本文件写成真正的实现：

        window.PAGES = window.PAGES || {};
        window.PAGES.workshop = function render(ctx) { … return '<div class="page">…</div>'; };
        window.PAGE_META = window.PAGE_META || {};
        window.PAGE_META.workshop = { active: "workshop", title: "创意工坊", meta: "…", tabs: […] };

   3. 验证：在 design/redesign-2026-12/ 下跑
        node shot.cjs --only=workshop
      应当出 4 张 out/workshop-{a,b}-{light,dark}.png，且退出码 0、无控制台报错。

   ── 已就位、直接可用 ────────────────────────────────────────
   · 版式约定：左侧工具列 + 中央画布 + 右侧参数列（见 index.html 里本页的 desc）。
   · 数据：window.DATA.tools（id / name / sub / group「修|…」/ icon / badge）、
     DATA.photos + DATA.photo(id) + DATA.src(id)、DATA.stats、DATA.runtime。
   · 图标：window.icon('name', size)，图标集在 js/icons.js，**不要用 emoji**。
   · 照片：DATA.src('pN') → assets/pN.jpg（p10 不存在），一律 object-fit: cover。
   · 类名：只用 demo.js / albums.js / scan.js 里出现过的；
     需要新样式加进 css/pages.css，控件外观加进 css/components.css。

   ── 硬规矩（与 demo.js / albums.js / scan.js 同构）────────────
   · 只产 HTML 字符串；**不写 style 属性**。唯一允许的内联值是「数据」——
     进度百分比、柱高、缩略图宽度、滑块位移，以 CSS 自定义属性
     （--fill / --h / --tile / left 等）传进样式。
   · 零构建、file:// 直接打开：普通 <script> + 全局变量，不要 npm 依赖、
     不要 ES module import。
   · 业务页不许自己画导航或顶栏；需要二级导航就把 tabs 交给 PAGE_META。
   · 卡片不能做成「图标 + 标题 + 描述」的同尺寸网格 —— 本页主体必须是画布。
   ============================================================ */

(function () {
  "use strict";

  /* 空实现：见文件头第 1、2 条。填充时整体替换本 IIFE。 */
})();
