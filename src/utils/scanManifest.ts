/**
 * 扫描分组工具 · 逐张识别清单（FEAT-239）
 *
 * ══════════════════════════════════════════════════════════════════════════
 * 为什么清单要跟后端口径逐字对齐
 * ──────────────────────────────────────────────────────────────────────────
 * 清单里的「待移动目录」不是前端自己编的，是**后端真会创建的那个目录**。
 * 后端口径在 `src-tauri/src/test_scan.rs::organize_test_photos_cancellable`：
 *
 *   let year  = p.year.clone().unwrap_or_else(|| { report.no_time += 1; "未知年份" });
 *   let place = p.place.clone().unwrap_or_else(|| { report.no_place += 1; "无地点" });
 *   let folder = root.join(&year).join(sanitize_folder(&place));
 *
 * 三条必须逐字复刻的规则：
 *   1. **无拍摄时间的照片照样被移动**，进 `{根}/未知年份/{地点}/`。
 *      （前端此前写「留在原目录 · 不移动」，与后端实际行为不符 —— 本模块按后端口径。）
 *   2. 缺年份用「未知年份」、缺地点用「无地点」（不是「未识别地点」）。
 *   3. 地点里的 Windows 非法字符被替换成 `_`（后端 `sanitize_folder`），
 *      所以「四川省 · 达州市:万源」实际落在 `四川省 · 达州市_万源`。
 *
 * 分隔符：后端 `Path::join` 用平台分隔符（Windows 是 `\`）。
 * 本模块用 `\` 拼，与 `TestScan.vue` 既有 `joinTarget()` 一致。
 *
 * 本模块只做纯计算，不碰 Vue / Tauri，便于单测钉住口径。
 */

/** 单张照片的清单行（与后端 `TestPhoto` 对齐的最小字段集） */
export interface ManifestPhoto {
  /** 完整路径 */
  path: string;
  /** 文件名（不含路径） */
  file_name: string;
  /** 拍摄时间 "YYYY-MM-DD HH:MM:SS"；缺失为 null */
  shoot_time: string | null;
  /** 年份 "2024"；缺失为 null */
  year: string | null;
  /** 纬度；无 GPS 为 null */
  lat: number | null;
  /** 经度；无 GPS 为 null */
  lon: number | null;
  /** 地点；未解析为 null */
  place: string | null;
}

/** 清单的一行（已算好去向） */
export interface ManifestRow {
  /** 照片完整地址 */
  path: string;
  /** 文件名 */
  fileName: string;
  /** 年份（无拍摄时间时为「未知年份」） */
  year: string;
  /** 年份是否为兜底值（true = 没有拍摄时间） */
  yearUnknown: boolean;
  /** 经纬度（无 GPS 时为 "—"） */
  coord: string;
  /** 地点（未解析时为「无地点」） */
  place: string;
  /** 地点是否为兜底值（true = 没解析出地名） */
  placeUnknown: boolean;
  /** 待移动目录（相对扫描根的 `{年份}/{地点}`） */
  targetRel: string;
  /** 待移动目录完整路径（绝对） */
  targetAbs: string;
}

/** 后端口径：无年份时的占位目录名 */
export const UNKNOWN_YEAR = "未知年份";
/** 后端口径：无地点时的占位目录名 */
export const UNKNOWN_PLACE = "无地点";

/**
 * 文件夹名消毒 —— 复刻后端 `sanitize_folder`（`test_scan.rs:577`）
 *
 * Windows 非法字符 `/\:*?"<>|` → `_`。注意后端**不**处理首尾空白以外的
 * 其它字符（如 `.`），也不截断长度 —— 这里保持一致，不多加规则。
 */
export function sanitizeFolder(name: string): string {
  return name
    .trim()
    .split("")
    .map((c) => ("/\\:*?\"<>|".includes(c) ? "_" : c))
    .join("");
}

/** 坐标格式化：纬度N/S + 经度E/W，4 位小数（与 TestScan 既有 fmtCoord 同款） */
export function formatCoord(lat: number | null, lon: number | null): string {
  if (lat === null || lon === null) return "—";
  return `${Math.abs(lat).toFixed(4)}°${lat >= 0 ? "N" : "S"}, ${Math.abs(lon).toFixed(4)}°${lon >= 0 ? "E" : "W"}`;
}

/** 拼目标目录（与后端 `root.join(year).join(sanitize(place))` 同构） */
export function buildTargetDir(root: string, year: string, place: string): string {
  const base = (root || "").replace(/[\\/]+$/, "");
  const sep = base.includes("/") && !base.includes("\\") ? "/" : "\\";
  return [base, sanitizeFolder(year), sanitizeFolder(place)].filter(Boolean).join(sep);
}

/**
 * 算出一张照片的清单行
 *
 * @param root 扫描根目录（绝对路径）
 * @param p    照片信息
 */
export function buildManifestRow(root: string, p: ManifestPhoto): ManifestRow {
  const yearUnknown = !p.year;
  const year = p.year ?? UNKNOWN_YEAR;
  const placeUnknown = !p.place;
  const place = p.place ?? UNKNOWN_PLACE;
  const targetAbs = buildTargetDir(root, year, place);
  // 相对路径去掉根目录前缀，只留 {年份}/{地点}
  const trimmedRoot = (root || "").replace(/[\\/]+$/, "");
  const targetRel = trimmedRoot && targetAbs.startsWith(trimmedRoot)
    ? targetAbs.slice(trimmedRoot.length).replace(/^[\\/]+/, "")
    : targetAbs;
  return {
    path: p.path,
    fileName: p.file_name,
    year,
    yearUnknown,
    coord: formatCoord(p.lat, p.lon),
    place,
    placeUnknown,
    targetRel,
    targetAbs,
  };
}

/** 算出整份清单（逐张一行，顺序与传入一致） */
export function buildManifestRows(root: string, photos: ManifestPhoto[]): ManifestRow[] {
  return photos.map((p) => buildManifestRow(root, p));
}

/** 清单统计（读数条用） */
export interface ManifestStats {
  /** 总张数 */
  total: number;
  /** 有拍摄时间的张数（= 有真实年份） */
  withTime: number;
  /** 无拍摄时间、进「未知年份」的张数 */
  unknownYear: number;
  /** 有 GPS 的张数 */
  withGps: number;
  /** 有地名的张数 */
  withPlace: number;
  /** 无地名、进「无地点」的张数 */
  unknownPlace: number;
  /** 年份数（去重；含「未知年份」——后端真的会建那个目录） */
  yearCount: number;
  /** 目标文件夹数（去重后的 {年份}/{地点} 组合数） */
  folderCount: number;
}

/** 清单统计：按后端口径算（无时间的照片**也**计入 folderCount） */
export function manifestStats(rows: ManifestRow[], totalPhotos: number): ManifestStats {
  const folders = new Set<string>();
  const years = new Set<string>();
  let withTime = 0;
  let unknownYear = 0;
  let withGps = 0;
  let withPlace = 0;
  let unknownPlace = 0;
  for (const r of rows) {
    folders.add(`${r.year}\u0000${r.place}`);
    years.add(r.year);
    if (r.yearUnknown) unknownYear += 1;
    else withTime += 1;
    if (r.coord !== "—") withGps += 1;
    if (r.placeUnknown) unknownPlace += 1;
    else withPlace += 1;
  }
  return {
    total: totalPhotos,
    withTime,
    unknownYear,
    withGps,
    withPlace,
    unknownPlace,
    yearCount: years.size,
    folderCount: folders.size,
  };
}

/** TSV 清单的表头（与 `toManifestTsv` 的列一一对应） */
export const MANIFEST_TSV_HEADER = [
  "照片地址",
  "文件名",
  "年份",
  "经纬度",
  "地点",
  "待移动目录",
] as const;

/**
 * 清单 → TSV 文本（可直接粘进 Excel / 记事本）
 *
 * 分隔符用 Tab 而不是逗号：地点里本身带逗号（"四川省 · 达州市"）与
 * Windows 路径里的反斜杠，逗号会被引号规则搞乱；Tab 在这些字段里不会出现。
 */
export function toManifestTsv(rows: ManifestRow[]): string {
  const lines: string[] = [MANIFEST_TSV_HEADER.join("\t")];
  for (const r of rows) {
    lines.push([r.path, r.fileName, r.year, r.coord, r.place, r.targetAbs].join("\t"));
  }
  return lines.join("\r\n");
}

/* ══════════════════════════════════════════════════════════════════════════
   文件夹树（最终会创建哪些文件夹）
   ══════════════════════════════════════════════════════════════════════════ */

/** 树里的一个地点叶子（一个待创建文件夹） */
export interface FolderTreePlace {
  /** 地点名（无地点时是「无地点」） */
  place: string;
  /** 该文件夹的照片张数 */
  count: number;
  /** 是否是兜底地点（没解析出地名） */
  isUnknown: boolean;
  /** 该文件夹的完整路径 */
  path: string;
}

/** 树里的一个年份节点（{年份} 这一层） */
export interface FolderTreeYear {
  /** 年份（无拍摄时间时是「未知年份」） */
  year: string;
  /** 是否是兜底年份（没有拍摄时间） */
  isUnknown: boolean;
  /** 该年份下的总张数 */
  count: number;
  /** 该年份的文件夹绝对路径 */
  path: string;
  /** 各地点（按张数降序） */
  places: FolderTreePlace[];
}

/**
 * 清单行 → 文件夹树（年 → 地点）
 *
 * 树是从**清单行**推出来的，不是另算一遍 —— 这样「清单里写的待移动目录」
 * 与「树里画的文件夹」必然一致，不会出现两处口径打架。
 *
 * 排序：年份倒序（新的在前）；同年内地点按张数降序，同张数按名称。
 */
export function buildFolderTree(rows: ManifestRow[]): FolderTreeYear[] {
  const years = new Map<string, { isUnknown: boolean; path: string; places: Map<string, { count: number; isUnknown: boolean; path: string }> }>();
  for (const r of rows) {
    let y = years.get(r.year);
    if (!y) {
      y = { isUnknown: r.yearUnknown, path: r.targetAbs, places: new Map() };
      years.set(r.year, y);
    }
    let p = y.places.get(r.place);
    if (!p) {
      p = { count: 0, isUnknown: r.placeUnknown, path: r.targetAbs };
      y.places.set(r.place, p);
    }
    p.count += 1;
  }
  return [...years.entries()]
    .map(([year, y]) => {
      const places = [...y.places.entries()]
        .map(([place, p]) => ({
          place,
          count: p.count,
          isUnknown: p.isUnknown,
          path: p.path,
        }))
        .sort((a, b) => b.count - a.count || a.place.localeCompare(b.place, "zh"));
      return {
        year,
        isUnknown: y.isUnknown,
        count: places.reduce((n, pl) => n + pl.count, 0),
        path: y.path,
        places,
      };
    })
    .sort((a, b) => {
      // 兜底年份（未知年份）永远排最后 —— 它是兜底档，不是正常年份
      if (a.isUnknown !== b.isUnknown) return a.isUnknown ? 1 : -1;
      return b.year.localeCompare(a.year, "zh");
    });
}
