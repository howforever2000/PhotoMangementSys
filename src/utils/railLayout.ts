/**
 * 侧栏布局（折叠状态）持久层 —— 纯函数 + 显式注入存储
 * ===================================================================
 * 创意工坊两页的侧栏宽度占屏比偏大（工作台 1280 宽下 208 + 336 ≈ 42%），
 * 需要「可折叠 + 记住上次的收纳状态」。这里只做三件事：
 *
 *   1. 定义两页的栏宽常量（**唯一真相点**：视图里的 inline grid 与 CSS 都读它，
 *      避免 208 / 336 / 40 这种数字在三个文件里各写一遍然后漂移）；
 *   2. 折叠状态的规范化与读写（坏 JSON / 无 localStorage / 配额满一律静默回默认）；
 *   3. 不做防抖、不碰 store、不 import 组件 —— 与 `toolParamsMemory` 同一分工。
 *
 * ## 为什么折叠状态值得记
 *
 * 折叠是**工作空间的形状**，不是一次性的动作：习惯全屏看对比图的用户每次进来
 * 都先收一遍侧栏，是把「我的工作方式」当成了每次要重复的操作。这与
 * `workbenchMemory` 记滑条是同一个理由 —— 用户调好的东西不该每次重来。
 *
 * 但**专注模式不记**：它是一次性的临时动作（看完就还原），不是偏好。
 * 记了会导致「下次打开发现两个栏都没了，以为坏了」。
 */

/** localStorage 键：一份 JSON 存各模块/编辑器侧栏的折叠状态 */
export const RAIL_LAYOUT_KEY = "pm-rail-layout";
/** 结构版本：不匹配即整份丢弃（升降级都安全，代价只是回到默认展开） */
export const RAIL_LAYOUT_VERSION = 1;

/**
 * 两页的栏宽（px）。
 *
 * 工作台原先 208 / 336 / 40：在 1280 默认窗口下两侧吞掉 42% 的宽度，
 * 中间对比图只剩 672。收窄后靠「折叠 + 专注」把画布还回去，展开态也不再那么挤。
 * 左栏收到 200 而不是更窄：`.sel-actions` 四个小按钮要留在同一行
 * （208 是当时实测的临界值，见 features/workshop.md FEAT-183）。
 */
export const RAIL_WIDTHS = {
  /** 工作台左栏（工作集 / 导入 / 输出）展开宽 */
  workbenchLeft: 200,
  /** 工作台右栏（出片方案五段式）展开宽 */
  workbenchRight: 312,
  /** 任一侧栏收起后的窄轨宽：一个 22px 的展开按钮 + 竖向标签 */
  workbenchStub: 34,
} as const;

/** 创意工坊落地页左侧导航的宽度 */
export const WORKSHOP_NAV_WIDTHS = {
  /** 展开：图标 + 文字（对齐模块工作空间的左栏尺度） */
  expanded: 216,
  /** 收起：只剩图标轨（图标仍可点，不必先展开才能换工具） */
  collapsed: 56,
} as const;

/** 大组件内部分区侧栏（智慧相册 / 图片扫描 / 相册库）的展开与收起宽度 */
export const MODULE_SIDEBAR_WIDTHS = {
  expanded: 232,
  collapsed: 68,
} as const;

/**
 * 相册详情页左栏（工具切换）的宽度。
 *
 * 展开取 216：与 FEAT-243 落地时一致（「照片搜索」的副标题
 * 「关键词 · EXIF · 影调」在这一档刚好一行放得下，再窄就要省略号）。
 * 收起取 34：与工作台窄轨同宽 —— 两处「收起来的一栏」必须是同一个东西。
 */
export const ALBUM_DETAIL_RAIL_WIDTHS = {
  expanded: 216,
  collapsed: 34,
} as const;

/** 各页的折叠状态（true = 已收起） */
export interface RailLayout {
  /** 创意工坊落地页：左侧导航收起为图标轨 */
  workshopNav: boolean;
  /** 工作台：左栏（工作集）收起为窄轨 */
  workbenchLeft: boolean;
  /** 工作台：右栏（出片方案）收起为窄轨 */
  workbenchRight: boolean;
  /**
   * 相册详情页：左栏（照片浏览 / 搜索 / 扫描）收起为窄轨。
   *
   * 为什么按「页」记而不是按「相册」记：折叠是「我想让照片区更宽」这个
   * 工作习惯，不是某本相册的属性。按相册记会让用户换一本相册就得再收一次。
   */
  albumDetailRail: boolean;
  /** 智慧相册：模块内部分区侧栏收起 */
  smartNav: boolean;
  /** 图片扫描：模块内部分区侧栏收起 */
  scanNav: boolean;
  /** 相册库：排序与筛选侧栏收起 */
  albumLibraryRail: boolean;
}

/** 默认全展开：老安装（存储里没有这条键）的界面逐像素不变 */
export const RAIL_LAYOUT_DEFAULTS: RailLayout = {
  workshopNav: false,
  workbenchLeft: false,
  workbenchRight: false,
  albumDetailRail: false,
  smartNav: false,
  scanNav: false,
  albumLibraryRail: false,
};

/**
 * 来路不明的存储值 → 合法的 RailLayout。
 *
 * 逐字段按白名单挑，非布尔的（手改过 / 旧版本写过别的形状）一律回默认；
 * 多出来的键自然丢弃。绝不抛错。
 */
export function normalizeRailLayout(raw: unknown): RailLayout {
  const r = (raw && typeof raw === "object" ? raw : {}) as Record<string, unknown>;
  const bool = (v: unknown, fallback: boolean): boolean =>
    typeof v === "boolean" ? v : fallback;
  return {
    workshopNav: bool(r.workshopNav, RAIL_LAYOUT_DEFAULTS.workshopNav),
    workbenchLeft: bool(r.workbenchLeft, RAIL_LAYOUT_DEFAULTS.workbenchLeft),
    workbenchRight: bool(r.workbenchRight, RAIL_LAYOUT_DEFAULTS.workbenchRight),
    albumDetailRail: bool(r.albumDetailRail, RAIL_LAYOUT_DEFAULTS.albumDetailRail),
    smartNav: bool(r.smartNav, RAIL_LAYOUT_DEFAULTS.smartNav),
    scanNav: bool(r.scanNav, RAIL_LAYOUT_DEFAULTS.scanNav),
    albumLibraryRail: bool(
      r.albumLibraryRail,
      RAIL_LAYOUT_DEFAULTS.albumLibraryRail,
    ),
  };
}

/** 只依赖三个方法，便于单测注入假存储 */
export type RailStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">;

function resolveStorage(storage?: RailStorage | null): RailStorage | null {
  if (storage !== undefined) return storage;
  return typeof localStorage === "undefined" ? null : localStorage;
}

/** 读整份状态：坏 JSON / 版本不符 / 结构不对 → 全展开（绝不半读） */
export function loadRailLayout(storage?: RailStorage | null): RailLayout {
  const s = resolveStorage(storage);
  if (!s) return { ...RAIL_LAYOUT_DEFAULTS };
  try {
    const parsed = JSON.parse(s.getItem(RAIL_LAYOUT_KEY) ?? "null") as unknown;
    if (!parsed || typeof parsed !== "object") return { ...RAIL_LAYOUT_DEFAULTS };
    const rec = parsed as Record<string, unknown>;
    if (rec.v !== RAIL_LAYOUT_VERSION) return { ...RAIL_LAYOUT_DEFAULTS };
    return normalizeRailLayout(rec.rails);
  } catch {
    return { ...RAIL_LAYOUT_DEFAULTS };
  }
}

/**
 * 写入局部状态（只覆盖传进来的键，其余沿用存储里的现值）。
 *
 * 用「读-改-写」而不是整份覆盖：两页各自 toggle 自己的那一项，
 * 整份覆盖会让后写的那个把先写的那个抹回默认。
 */
export function saveRailLayout(patch: Partial<RailLayout>, storage?: RailStorage | null): void {
  const s = resolveStorage(storage);
  if (!s) return;
  const merged: RailLayout = { ...loadRailLayout(s), ...patch };
  try {
    s.setItem(RAIL_LAYOUT_KEY, JSON.stringify({ v: RAIL_LAYOUT_VERSION, rails: merged }));
  } catch {
    /* 配额不足 / 隐私模式：只丢记忆，不影响本次收纳 */
  }
}

/** 全部回到展开态：整条键删掉（空表留着只会让「重置」看起来没生效） */
export function clearRailLayout(storage?: RailStorage | null): void {
  const s = resolveStorage(storage);
  if (!s) return;
  try {
    s.removeItem(RAIL_LAYOUT_KEY);
  } catch {
    /* 删不掉就留着，行为不受影响 */
  }
}
