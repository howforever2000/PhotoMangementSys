/**
 * 颜色数学 + 「组件色调」派生（FEAT-084）
 *
 * 从 stores/theme.ts 抽出：主题里的背景对比度计算与组件色调派生要用同一套
 * RGB/WCAG 工具，放在纯函数模块里既避免两份实现漂移，也能被 node:test 直接单测
 * （不依赖 DOM / Pinia）。
 */

export type Rgb = [number, number, number];

/** 浅色模式主文字（组件底色对比基准） */
export const TEXT_DARK: Rgb = [0x1f, 0x27, 0x33];
/** 深色模式主文字 */
export const TEXT_LIGHT: Rgb = [0xf5, 0xf7, 0xff];

const HEX_RE = /^#?[0-9a-fA-F]{3,8}$/;

/** 解析 #rgb / #rrggbb；不合法时返回 fallback（默认白），避免把坏值写进 CSS 变量 */
export function normalizeHex(hex: string, fallback = "#ffffff"): string {
  const raw = String(hex ?? "").trim();
  if (!HEX_RE.test(raw)) return fallback;
  let h = raw.replace("#", "");
  if (h.length === 3) h = h.split("").map((c) => c + c).join("");
  if (h.length !== 6) return fallback;
  return `#${h.toLowerCase()}`;
}

export function hexToRgb(hex: string): Rgb {
  const h = normalizeHex(hex).slice(1);
  const n = Number.parseInt(h, 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

export function rgbToHex([r, g, b]: Rgb): string {
  const p = (v: number) =>
    Math.max(0, Math.min(255, Math.round(v))).toString(16).padStart(2, "0");
  return `#${p(r)}${p(g)}${p(b)}`;
}

/** #rrggbb + alpha → rgba() 文本（供内联 style 使用） */
export function hexToRgba(hex: string, alpha: number): string {
  const [r, g, b] = hexToRgb(hex);
  return `rgba(${r},${g},${b},${alpha})`;
}

/** WCAG 相对亮度（sRGB 线性化） */
export function relLum(rgb: Rgb): number {
  const f = (v: number) => {
    const s = v / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  };
  return 0.2126 * f(rgb[0]) + 0.7152 * f(rgb[1]) + 0.0722 * f(rgb[2]);
}

export function contrastRatio(a: number, b: number): number {
  const hi = Math.max(a, b);
  const lo = Math.min(a, b);
  return (hi + 0.05) / (lo + 0.05);
}

/** 线性插值：t=0 → a，t=1 → b */
export function mixRgb(a: Rgb, b: Rgb, t: number): Rgb {
  return [
    Math.round(a[0] + (b[0] - a[0]) * t),
    Math.round(a[1] + (b[1] - a[1]) * t),
    Math.round(a[2] + (b[2] - a[2]) * t),
  ];
}

/** RGB → HSL（h∈[0,360), s/l∈[0,1]）。饱和度统一管线的基础变换。 */
export function rgbToHsl([r, g, b]: Rgb): [number, number, number] {
  const rn = r / 255;
  const gn = g / 255;
  const bn = b / 255;
  const max = Math.max(rn, gn, bn);
  const min = Math.min(rn, gn, bn);
  const l = (max + min) / 2;
  const d = max - min;
  if (d === 0) return [0, 0, l];
  const s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
  let h: number;
  if (max === rn) h = ((gn - bn) / d + (gn < bn ? 6 : 0)) * 60;
  else if (max === gn) h = ((bn - rn) / d + 2) * 60;
  else h = ((rn - gn) / d + 4) * 60;
  return [h, s, l];
}

/** HSL → RGB（h 任意角度自动归一化） */
export function hslToRgb(h: number, s: number, l: number): Rgb {
  const hh = (((h % 360) + 360) % 360) / 360;
  const ss = Math.max(0, Math.min(1, s));
  const ll = Math.max(0, Math.min(1, l));
  if (ss === 0) {
    const v = Math.round(ll * 255);
    return [v, v, v];
  }
  const q = ll < 0.5 ? ll * (1 + ss) : ll + ss - ll * ss;
  const p = 2 * ll - q;
  const f = (t: number) => {
    let tt = t;
    if (tt < 0) tt += 1;
    if (tt > 1) tt -= 1;
    if (tt < 1 / 6) return p + (q - p) * 6 * tt;
    if (tt < 1 / 2) return q;
    if (tt < 2 / 3) return p + (q - p) * (2 / 3 - tt) * 6;
    return p;
  };
  return [
    Math.round(f(hh + 1 / 3) * 255),
    Math.round(f(hh) * 255),
    Math.round(f(hh - 1 / 3) * 255),
  ];
}

/**
 * 在给定 HSL 色相/饱和度下，求「WCAG 相对亮度最接近 targetLum」的 RGB。
 *
 * 抽出来是因为两条管线都要它：饱和度缩放（saturateColor）与色温（applyTemperature）。
 * 单独抽成函数后，锁亮度的行为只有一份实现，改一处两条管线同时受益。
 *
 * 两步扫描（粗 256 步 + 局部细化）把误差压到 1e-5 量级 ——
 * 单次二分后再取整会因 8bit 量化漂移 ~0.002（实测主色 0.7 档就超了），
 * 而这一点漂移就能让白字对比从 5.02 跌到 4.96（验收阈值 4.5，安全余量不翼而飞）。
 */
export function hslAtTargetLum(h: number, s: number, targetLum: number): Rgb {
  const errAt = (L: number) => Math.abs(relLum(hslToRgb(h, s, L)) - targetLum);
  let bestL = 0.5;
  let bestErr = Infinity;
  for (let i = 0; i <= 256; i += 1) {
    const L = i / 256;
    const e = errAt(L);
    if (e < bestErr) {
      bestErr = e;
      bestL = L;
    }
  }
  const span = 1 / 256;
  for (let i = -16; i <= 16; i += 1) {
    const L = Math.max(0, Math.min(1, bestL + (i * span) / 16));
    const e = errAt(L);
    if (e < bestErr) {
      bestErr = e;
      bestL = L;
    }
  }
  return hslToRgb(h, s, bestL);
}

/**
 * 饱和度缩放（全局风格统一管线的核心变换）：HSL 空间把 S 乘以 factor，
 * **同时锁定 WCAG 相对亮度**——以 HSL 亮度 L 为变量二分回原亮度。
 *
 * 为什么必须锁亮度：HSL 的 L 不等于 WCAG 亮度，单纯缩放 S 会连带改变亮度
 * （实测：主色降到 0.4 饱和后白字对比从 4.8 跌到 4.12；升到 2.0 后
 * 危险色白字跌到 3.97）—— 对比度随滑块漂移是不可接受的。
 * 锁定后：饱和度只改"多浓"，不改"多亮"，白字/黑字的对比度全档恒定。
 *
 * - factor = 1 → 原色不变（老配置逐像素零变化）
 * - 灰度色（S=0）无彩色可缩，直接返回
 */
export function saturateColor(hex: string, factor: number): string {
  const rgb = hexToRgb(hex);
  if (!Number.isFinite(factor) || factor === 1) return rgbToHex(rgb);
  const [h, s] = rgbToHsl(rgb);
  if (s === 0) return rgbToHex(rgb);
  const s2 = Math.max(0, Math.min(1, s * factor));
  return rgbToHex(hslAtTargetLum(h, s2, relLum(rgb)));
}

/** 色温锚点：暖端取落日晨光的米金，冷端取天光的灰蓝（两端同为高明度锚，位移幅度可控） */
export const TEMP_WARM = "#ffd9b0";
export const TEMP_COOL = "#b0cdf5";

/**
 * 色温位移（Q3）：沿「暖锚 ↔ 冷锚」的色相轴插值，**同时锁定 WCAG 亮度**。
 *
 * 与 saturateColor 同源的关键约束：锁亮度。没有它的话，
 * 色温往暖推会顺带把颜色提亮（米金锚比原色亮），链接/文字对比会随滑块漂移 ——
 * 这正是上一条里「饱和度缩放曾把白字对比从 4.8 跌到 4.12」的同一个坑。
 *
 * - t = 0 → 原色不变（老用户零位移，外观逐像素不变）
 * - 灰度色（S=0）无色相可移，原样返回
 * - 饱和度只朝锚点靠拢 60%，避免低饱和的「素色系」被染色相推成彩色
 */
export function applyTemperature(hex: string, t: number): string {
  const rgb = hexToRgb(hex);
  const clamped = Math.max(-1, Math.min(1, Number.isFinite(t) ? t : 0));
  if (clamped === 0) return rgbToHex(rgb);
  const [h, s] = rgbToHsl(rgb);
  if (s === 0) return rgbToHex(rgb);
  const anchor = rgbToHsl(hexToRgb(clamped > 0 ? TEMP_WARM : TEMP_COOL));
  const amt = Math.abs(clamped);
  // 色相沿**最短弧**插值：0°/358° 之间只走 2°，不走 358°
  let dh = anchor[0] - h;
  if (dh > 180) dh -= 360;
  if (dh < -180) dh += 360;
  const h2 = (((h + dh * amt) % 360) + 360) % 360;
  const s2 = Math.max(0, Math.min(1, s + (anchor[1] - s) * amt * 0.6));
  return rgbToHex(hslAtTargetLum(h2, s2, relLum(rgb)));
}

/** 深玻璃上的链接浅金档（≈7:1 起，唯一被允许直接写死的一档） */
export const LINK_GOLD_LIGHT = "#ffd9a0";
/** 链接的金相：色相 38（落日金所在色相）、饱和度 0.77 —— 只在亮度轴上滑动 */
export const LINK_GOLD_HUE = 38;
export const LINK_GOLD_SAT = 0.77;

/**
 * 玻璃卡上的链接色（Q5=A 的 Bug 修复）。
 *
 * 旧实现用 `isDark` 二分给一个固定深金（#8a5a12），但链接实际落在**玻璃等效底色**上 ——
 * 浅玻璃 + 恒定 dark mode 时那个组合正好是最差情况，实测 5 套预设只有 2.20~2.64:1
 * （远低于 AA 4.5:1，Home 的「进入 →」因此发灰看不见）。
 *
 * 现在按目标底色现算：深底沿用浅金档（观感零变化），浅底固定金相、在亮度轴上
 * 从 0.60 向下扫，取**首个**达到 target 的色。这样既保住「金」这个品牌相，
 * 又让深浅两档自然由玻璃明暗决定，不需要第二套手工色板。
 */
export function linkOnGlass(glassHex: string, target = 4.5): string {
  const glass = normalizeHex(glassHex, "#ffffff");
  const lum = relLum(hexToRgb(glass));
  if (componentTone(glass).onDark && contrastRatio(relLum(hexToRgb(LINK_GOLD_LIGHT)), lum) >= target) {
    return LINK_GOLD_LIGHT;
  }
  for (let L = 0.6; L >= 0.04; L -= 0.004) {
    const c = hslToRgb(LINK_GOLD_HUE, LINK_GOLD_SAT, L);
    if (contrastRatio(relLum(c), lum) >= target) return rgbToHex(c);
  }
  return "#000000";
}

/**
 * 三段渐变（0 → mid → 1 各占一半）的平均色：(from + 2·mid + to) / 4。
 * 分段线性插值在整个区间上的积分均值——用于把三段渐变折算成
 * 「等效纯色背景」，供文字对比度计算（FEAT-086 三段渐变预设）。
 */
export function gradientAverage(from: Rgb, mid: Rgb, to: Rgb): Rgb {
  return [
    Math.round((from[0] + 2 * mid[0] + to[0]) / 4),
    Math.round((from[1] + 2 * mid[1] + to[1]) / 4),
    Math.round((from[2] + 2 * mid[2] + to[2]) / 4),
  ];
}

/**
 * 直接落在页面背景上的文字取色（标题/副标题）：
 *   a. 首选色（跟随模式）对比 ≥4.5:1 → 用首选；
 *   b. 首选不足 → 深/浅两档里取 ≥4.5:1 的一侧；
 *   c. 两档都不足（等效背景落在中灰区）→ 黑/白两端取对比更高者，
 *      保证任何背景 ≥4.5:1（FEAT-086：预设中灰背景可达 4.26:1，需黑白兜底）。
 * 返回颜色文本（#rrggbb 或常量色）。
 */
export function onBgText(bg: Rgb, prefersLight: boolean): string {
  const lum = relLum(bg);
  const preferred = prefersLight ? TEXT_LIGHT : TEXT_DARK;
  const preferredHex = prefersLight ? "#f5f7ff" : "#1f2733";
  if (contrastRatio(relLum(preferred), lum) >= 4.5) return preferredHex;

  const cLight = contrastRatio(relLum(TEXT_LIGHT), lum);
  const cDark = contrastRatio(relLum(TEXT_DARK), lum);
  if (Math.max(cLight, cDark) >= 4.5) return cLight >= cDark ? "#f5f7ff" : "#1f2733";

  // 双双不足 → 纯黑/纯白两端取更高（纯色端点对比总 ≥ 5.9:1，除非背景恰为中灰）
  const cWhite = contrastRatio(relLum([255, 255, 255]), lum);
  const cBlack = contrastRatio(relLum([0, 0, 0]), lum);
  return cWhite >= cBlack ? "#ffffff" : "#000000";
}

/** 文字色是否属于「深色文字」（决定阴影方向） */
export function isDarkText(color: string): boolean {
  const [r, g, b] = hexToRgb(color);
  return r + g + b < 384;
}

/**
 * 组件透明度（α）能低到多少的实测量尺（FEAT-094）。
 *
 * 为什么要它：整个主题体系里**文字色只有一个**，而且按背景的**均值**推出；
 * 而背景的局部亮度可能相差十倍（落日壁纸：山影 0.05 → 天空 0.55；
 * 预设「粉绿晨光」：顶带 #ffd7d7 → 底带 #195e53）。
 * 卡片填充 α 正是那层「把局部差异向组件色调收敛」的东西 ——
 * α 越小，各色带的差异越裸露，均值算出的文字色就会在某一带上不够看。
 * 本函数逐带算出「当前 α 下最差的那条带到底多少:1」，
 * 让界面能把这句话说出来，而不是靠一个拍脑袋的下限把人拦住。
 *
 * @param bands 背景在该场景下的代表性色带（渐变的 f/m/t；背景图的暗/中/亮分位色）
 * @param avg   主题用来推文字色的均值背景色
 * @param fill  组件填充色（已含材质提亮）
 * @param alpha 组件透明度
 */
export interface BandContrast {
  /** 按均值选出的文字色 */
  text: string;
  /** 逐带对比度的最小值 */
  worst: number;
  /** 最差的那条带的等效玻璃色 */
  worstGlass: string;
}

export function glassBandContrast(bands: Rgb[], avg: Rgb, fill: string, alpha: number): BandContrast {
  const tone = hexToRgb(normalizeHex(fill, "#ffffff"));
  const textRgb = hexToRgb(componentTone(rgbToHex(mixRgb(avg, tone, alpha))).text);
  let worst = Infinity;
  let worstGlass = rgbToHex(tone);
  for (const band of bands) {
    const glass = mixRgb(band, tone, alpha);
    const r = contrastRatio(relLum(textRgb), relLum(glass));
    if (r < worst) {
      worst = r;
      worstGlass = rgbToHex(glass);
    }
  }
  return {
    text: rgbToHex(textRgb),
    worst: Number.isFinite(worst) ? worst : 0,
    worstGlass,
  };
}

/** 组件色调派生结果：一次算出要下发的整组令牌 */
export interface ComponentTone {
  /** 组件底色偏深 → 文字需翻成浅色 */
  onDark: boolean;
  /** 组件底色（归一化 hex） */
  surface: string;
  /** 次级面板 / 控件底色：浅底压暗 4%，深底提亮 8%，保持层级 */
  surface2: string;
  /** 描边：浅底混黑 12%，深底用半透明白 */
  border: string;
  text: string;
  text2: string;
  text3: string;
}

/**
 * 由「组件色调」单色派生整组组件令牌。
 * 文字不硬编码深/浅，而是在深/浅两档文字里取**对比度更高**的一档
 * —— 用户选到中间灰时两档都谈不上 4.5:1，至少取可读性更好的一侧。
 */
export function componentTone(hex: string): ComponentTone {
  const surface = normalizeHex(hex, "#ffffff");
  const rgb = hexToRgb(surface);
  const lum = relLum(rgb);
  const onDark =
    contrastRatio(relLum(TEXT_LIGHT), lum) > contrastRatio(relLum(TEXT_DARK), lum);

  return {
    onDark,
    surface,
    surface2: rgbToHex(
      onDark ? mixRgb(rgb, [255, 255, 255], 0.08) : mixRgb(rgb, [0, 0, 0], 0.04),
    ),
    border: onDark ? "rgba(255,255,255,.16)" : rgbToHex(mixRgb(rgb, [0, 0, 0], 0.12)),
    text: onDark ? "#f5f7ff" : "#1f2733",
    // 弱化文字提亮（原 .86/.82 在深绿玻璃上小字号发灰，实测提升到 .92/.88）
    text2: onDark ? "rgba(228,235,255,.92)" : "rgba(36,48,68,.9)",
    text3: onDark ? "rgba(219,226,245,.88)" : "#4b5b6e",
  };
}

/* ── HSV 双向换算（FEAT-118：取色器的色盘用）──────────────────────────────
   色盘的状态天然是 HSV（色相是角度、饱和度是半径、明度是纵向），
   但这套界面其余部分一律用 #rrggbb 作为唯一真值。
   所以这里只做两个方向的转换，色盘自己不持有"颜色"，只持有短暂的 h/s/v 交互态，
   避免出现「色盘里的颜色和令牌里的颜色不一致」这种双真值问题。 */

export interface Hsv {
  /** 0~360 */
  h: number;
  /** 0~1 */
  s: number;
  /** 0~1 */
  v: number;
}

export function hexToHsv(hex: string): Hsv {
  const [r0, g0, b0] = hexToRgb(hex);
  const r = r0 / 255, g = g0 / 255, b = b0 / 255;
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  const d = max - min;
  let h = 0;
  if (d > 1e-9) {
    if (max === r) h = ((g - b) / d) % 6;
    else if (max === g) h = (b - r) / d + 2;
    else h = (r - g) / d + 4;
    h *= 60;
    if (h < 0) h += 360;
  }
  const s = max <= 1e-9 ? 0 : d / max;
  return { h, s, v: max };
}

/* ── 色相环的极坐标约定（FEAT-118 取色器，BUG：色环与选中色相差 90°）────────
   约定只有一句话：**色相 = 从 12 点起顺时针的角度**，0°（红）在正上方。

   为什么要把这两条换算抽出来：环的朝向由 CSS 与 JS 各写一半 ——
   CSS 的 `conic-gradient(from ?deg, …)` 决定「角度 → 颜色」，
   这两个函数决定「颜色 ↔ 坐标」。两半必须用同一个起点，
   写岔了就是实测那个症状：指到环上的红色，内方块却显示紫色。

   实测（Playwright 采样 264px 环的四方位像素）：
     from 90deg → 12 点 hue 270、3 点 0、6 点 90、9 点 180
     from 0deg  → 12 点 hue 0、3 点 90、6 点 180、9 点 270  ← 与下面的换算一致
   所以 CSS 必须写 `from 0deg`，改这里之前先改那边。

   x/y 是色盘外接方形的归一化坐标（0~1），圆心固定在 (0.5, 0.5)。 */

/** 归一化坐标 → 色相（0~360，红=0，顺时针递增）。圆心无角度，返回 0。 */
export function wheelHueFromPoint(x: number, y: number): number {
  // atan2 的 0° 指向右侧（3 点），要向 12 点起算的顺时针角靠，就 +90°
  const deg = (Math.atan2(y - 0.5, x - 0.5) * 180) / Math.PI + 90;
  return ((deg % 360) + 360) % 360;
}

/** 色相 → 归一化坐标（wheelHueFromPoint 的逆运算）。半径固定 50%（色盘外接方形的外沿），
 *  与组件里 knob 的百分比定位一致。 */
export function wheelPointForHue(h: number): { x: number; y: number } {
  const rad = (((h - 90) % 360) * Math.PI) / 180;
  return { x: 0.5 + Math.cos(rad) * 0.5, y: 0.5 + Math.sin(rad) * 0.5 };
}

export function hsvToHex({ h, s, v }: Hsv): string {
  const hh = ((h % 360) + 360) % 360;
  const c = v * s;
  const x = c * (1 - Math.abs(((hh / 60) % 2) - 1));
  const m = v - c;
  let r = 0, g = 0, b = 0;
  if (hh < 60) [r, g, b] = [c, x, 0];
  else if (hh < 120) [r, g, b] = [x, c, 0];
  else if (hh < 180) [r, g, b] = [0, c, x];
  else if (hh < 240) [r, g, b] = [0, x, c];
  else if (hh < 300) [r, g, b] = [x, 0, c];
  else [r, g, b] = [c, 0, x];
  return rgbToHex([
    Math.round((r + m) * 255),
    Math.round((g + m) * 255),
    Math.round((b + m) * 255),
  ]);
}
