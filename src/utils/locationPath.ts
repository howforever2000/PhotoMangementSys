/**
 * 地点字符串 →「省 / 市」两级（FEAT-229）
 *
 * 为什么需要解析而不是结构化字段：
 *   `albums.location` 是一个单字符串，后端三条路径都会往里写字，格式并不统一：
 *     · 离线行政区划（src-tauri/src/geo_index.rs）："四川省 · 达州市"，直辖市只有 "北京市"
 *     · 联网兜底（src-tauri/src/photo_scan.rs BigDataCloud）："中国 · 四川省 · 达州市 · 宣汉县"
 *     · 手动改地点（用户自由输入）：可能只有 "杭州"，也可能是一整句
 *   所以这里做**宽松解析**：能判出省就取省，能判出市就取市；判不出市就是 null（省级一项）。
 *   宁可少一级，不要把 "中国" 当成省。
 *
 * 本模块只做纯计算，不碰 Vue / Tauri，便于单测钉住各种格式。
 */

/** 无地点（null / 空串 / 判不出省市）的桶名，与右侧地点墙的「未知地点」保持一致 */
export const UNKNOWN_LOCATION = "未知地点";

export interface LocationPath {
  /** 省级名称，保留原始后缀（"四川省" / "北京市"） */
  province: string;
  /** 市级名称；无市级信息（直辖市 / 只反查到省）为 null */
  city: string | null;
}

/** 左栏地点筛选：省必填、市可选（null = 整个省） */
export interface LocationFilter {
  province: string;
  city: string | null;
}

export interface LocationCityBucket {
  city: string | null;
  count: number;
}

export interface LocationProvinceBucket {
  province: string;
  /** 稳定的展开 / 折叠 key（不与右侧地点墙的 `loc-<全串>` 混用） */
  key: string;
  count: number;
  cities: LocationCityBucket[];
}

const COUNTRY_NAMES = new Set(["中国", "中华人民共和国", "China", "PRC"]);
const PROVINCE_SUFFIX = /(省|自治区|特别行政区)$/;
const CITY_SUFFIX = /(市|自治州|地区|盟|区|县|旗)$/;

/** 拆段：后端用「 · 」，Nominatim 用逗号；用户手填的还可能带顿号 / 斜杠 */
function splitTokens(raw: string): string[] {
  return raw
    .split(/[·•,，、|/]+/)
    .map((s) => s.trim())
    .filter((s) => s.length > 0 && !COUNTRY_NAMES.has(s));
}

/**
 * 解析地点字符串。
 * @returns null = 地点为空；否则至少给出省，市可能为 null
 */
export function splitLocation(raw: string | null | undefined): LocationPath | null {
  const text = raw?.trim();
  if (!text) return null;
  const tokens = splitTokens(text);
  if (tokens.length === 0) return null;

  /* 先找带省级后缀的段：这样 "中国 · 四川省 · 达州市" 不会把国家当省，
     也能容忍 Nominatim 的逆序写法 "达州市, 四川省, 中国"。 */
  const provinceIdx = tokens.findIndex((t) => PROVINCE_SUFFIX.test(t));
  if (provinceIdx >= 0) {
    const after = tokens.slice(provinceIdx + 1);
    const before = tokens.slice(0, provinceIdx).reverse();
    const city =
      after.find((t) => CITY_SUFFIX.test(t)) ?? before.find((t) => CITY_SUFFIX.test(t)) ?? null;
    return { province: tokens[provinceIdx], city };
  }

  /* 没有省级后缀：直辖市本身即省级；其余一律把第一段当省、第二段当市，
     保证「判不出」时仍能在左栏形成一组，而不是掉进未知地点。 */
  const [first, ...rest] = tokens;
  const city = rest.find((t) => CITY_SUFFIX.test(t)) ?? null;
  return { province: first, city };
}

/**
 * 省 → 市 两级桶（左栏「地点」区）。
 * 计数口径是**相册数**，与年份区一致；「未知地点」永远排最后。
 */
export function buildLocationBuckets(
  locations: Array<string | null | undefined>,
): LocationProvinceBucket[] {
  const map = new Map<string, { province: string; count: number; cities: Map<string | null, number> }>();

  for (const raw of locations) {
    const path = splitLocation(raw);
    const province = path?.province ?? UNKNOWN_LOCATION;
    let entry = map.get(province);
    if (!entry) {
      entry = { province, count: 0, cities: new Map<string | null, number>() };
      map.set(province, entry);
    }
    entry.count += 1;
    const city = path?.city ?? null;
    entry.cities.set(city, (entry.cities.get(city) ?? 0) + 1);
  }

  return [...map.values()]
    .sort((a, b) => {
      if (a.province === UNKNOWN_LOCATION) return 1;
      if (b.province === UNKNOWN_LOCATION) return -1;
      return a.province.localeCompare(b.province, "zh-Hans-CN");
    })
    .map(({ province, count, cities }) => ({
      province,
      key: province === UNKNOWN_LOCATION ? "loc-unknown" : `loc-prov-${province}`,
      count,
      cities: [...cities.entries()]
        .map(([city, n]) => ({ city, count: n }))
        .sort((a, b) => {
          if (a.city === null) return 1;
          if (b.city === null) return -1;
          return a.city.localeCompare(b.city, "zh-Hans-CN");
        }),
    }));
}

/**
 * 该省是否需要展示第二级。
 *
 * 只有一个市时，点省和点市的效果完全相同，再展开一行只会让人以为漏了什么；
 * 但「一个市 + 若干无市级信息的相册」要展开 —— 否则那批相册（其他地区）没有入口。
 */
export function hasCityLevel(bucket: LocationProvinceBucket): boolean {
  const named = bucket.cities.filter((c) => c.city !== null).length;
  return named > 1 || (named === 1 && bucket.cities.length > 1);
}

/** 某个相册的地点和左栏筛选是否匹配（未知地点单独判定） */
export function matchesLocation(
  raw: string | null | undefined,
  filter: LocationFilter,
): boolean {
  const path = splitLocation(raw);
  if (filter.province === UNKNOWN_LOCATION) return path === null;
  if (!path || path.province !== filter.province) return false;
  return filter.city === null || path.city === filter.city;
}
