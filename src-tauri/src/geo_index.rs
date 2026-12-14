//! 本地行政区划反查（离线 · 省/市）
//!
//! 用民政部口径的中国省/市边界数据（阿里 DataV.GeoAtlas，WGS84），
//! 以「bbox 预筛 + 射线法点面判断」把 GPS 坐标解析为 省/市，全程无网络。
//!
//! - 数据：`include_str!` 内嵌 `resources/china_geo.json`（由
//!   `python/download_geo_data.py` 一次性生成，含去重/DP 简化/坐标圆整）
//! - 查询：先在全国 35 个省级面命中省份，再下钻该省市级面（直辖市/港澳台无市级数据，
//!   直接返回省名）；MultiPolygon 逐 polygon 统计全部环交点奇偶，正确处理岛屿与飞地
//! - 缓存：按 0.01°（≈1.1km）网格缓存结果，同地照片批量扫描 O(1) 命中
//! - 性能：~0.05ms/点（万张照片 <1s），相对在线反编码（~2s/张）快 4 个数量级

use std::collections::HashMap;
use std::sync::{Mutex, OnceLock};

use serde::Deserialize;

/// 单个省/市边界要素
///
/// `polygons[i]` = 一个多边形（外环 + 洞环），`polygons[i][j]` = 一个环，
/// 环内点为 `[lon, lat]`（GeoJSON 顺序，注意与照片 EXIF 的 (lat, lon) 相反）。
#[derive(Debug, Clone, Deserialize)]
struct Region {
    /// 行政区划码（省级 6 位，市级 6 位）
    #[allow(dead_code)]
    adcode: u32,
    /// 名称，如 "四川省" / "成都市"
    name: String,
    /// [min_lon, min_lat, max_lon, max_lat]
    #[serde(default)]
    bbox: [f64; 4],
    /// 多边形 → 环 → [lon, lat]
    polygons: Vec<Vec<Vec<[f64; 2]>>>,
}

#[derive(Deserialize)]
struct GeoData {
    provinces: Vec<Region>,
    /// 省级 adcode → 市级列表（直辖市/港澳台无条目）
    #[serde(default)]
    cities: HashMap<u32, Vec<Region>>,
}

/// 全局索引：解析一次，之后只读 + 缓存写锁
struct GeoIndex {
    provinces: Vec<Region>,
    cities: HashMap<u32, Vec<Region>>,
    /// 0.01° 网格 key → 结果（None 表示已查过但未命中，避免重复扫描）
    cache: Mutex<HashMap<(i32, i32), Option<String>>>,
}

const GEO_JSON: &str = include_str!("../resources/china_geo.json");

static INDEX: OnceLock<GeoIndex> = OnceLock::new();

fn index() -> &'static GeoIndex {
    INDEX.get_or_init(|| {
        let data: GeoData =
            serde_json::from_str(GEO_JSON).expect("内嵌行政区划数据解析失败（请重跑 python/download_geo_data.py）");
        GeoIndex {
            provinces: data.provinces,
            cities: data.cities,
            cache: Mutex::new(HashMap::new()),
        }
    })
}

/// 网格 key：0.01° ≈ 1.1km
fn grid_key(lat: f64, lon: f64) -> (i32, i32) {
    ((lat * 100.0).round() as i32, (lon * 100.0).round() as i32)
}

/// 把坐标解析为「省」或「省 · 市」地名（本地离线，无网络请求）
///
/// - 命中省级面但该省无市级数据（直辖市/港澳台）→ 返回省名
/// - 未命中任何面（国外 / 南海公海）→ None
/// - 结果按 0.01° 网格缓存
pub fn find_region(lat: f64, lon: f64) -> Option<String> {
    let idx = index();
    let key = grid_key(lat, lon);
    if let Some(hit) = idx.cache.lock().unwrap().get(&key) {
        return hit.clone();
    }
    let result = lookup(idx, lat, lon);
    idx.cache.lock().unwrap().insert(key, result.clone());
    result
}

/// 无缓存查询
fn lookup(idx: &GeoIndex, lat: f64, lon: f64) -> Option<String> {
    let province = idx
        .provinces
        .iter()
        .find(|r| bbox_hit(lon, lat, r) && point_in_region(lon, lat, r))?;
    let city = idx
        .cities
        .get(&province.adcode)
        .and_then(|cs| cs.iter().find(|r| bbox_hit(lon, lat, r) && point_in_region(lon, lat, r)));
    match city {
        Some(c) => Some(format!("{} · {}", province.name, c.name)),
        None => Some(province.name.clone()),
    }
}

// =====================================================================
// FEAT-260（R5）：手动地点的格式归一化 + 区域代表坐标
//
// 用户在灯箱里手填的地名（「四川达州」「四川/达州」「成都」…）需要：
//   1. 归一化成与自动反查完全一致的官方口径（`find_region` 输出「省 · 市」）；
//   2. 拿到该行政区的代表坐标，让没有 GPS 的照片也能在「地点」地图上落点。
// 全部离线（复用内嵌 china_geo.json），零网络。
// =====================================================================

/// 去掉省级行政区通名，得到匹配用简称（「内蒙古自治区」→「内蒙古」）
fn province_short(name: &str) -> &str {
    for suf in [
        "维吾尔自治区",
        "壮族自治区",
        "回族自治区",
        "特别行政区",
        "自治区",
        "省",
        "市",
    ] {
        if let Some(s) = name.strip_suffix(suf) {
            if !s.is_empty() {
                return s;
            }
        }
    }
    name
}

/// 城市的匹配候选：全名 + 去通名（民族自治地方的前缀候选在 `match_place` 里按需生成）
///
/// 例：「甘孜藏族自治州」→ 甘孜藏族自治州 / 甘孜藏族；再配合前缀候选命中「甘孜」
fn city_candidates(name: &str) -> Vec<&str> {
    let mut out = vec![name];
    let base = name
        .strip_suffix("自治州")
        .or_else(|| name.strip_suffix("地区"))
        .or_else(|| name.strip_suffix("盟"))
        .or_else(|| name.strip_suffix("市"))
        .unwrap_or(name);
    if base != name {
        out.push(base);
    }
    out
}

/// 单次匹配结果（省 + 可选市）
struct Matched<'a> {
    province: &'a Region,
    city: Option<&'a Region>,
}

/// 把用户输入匹配到已知行政区（不区分分隔符，支持简称 / 全名 / 省+市连写）
fn match_place<'a>(idx: &'a GeoIndex, input: &str) -> Option<Matched<'a>> {
    let compact: String = input
        .chars()
        .filter(|c| {
            !c.is_whitespace()
                && !matches!(c, '·' | '/' | '\\' | '＼' | ',' | '，' | '、' | '-' | '－' | '|')
        })
        .collect();
    if compact.is_empty() {
        return None;
    }

    // 1) 省级匹配：取输入中包含的最长省名 / 简称
    let mut best_p: Option<(&Region, usize)> = None;
    for r in &idx.provinces {
        if r.name.is_empty() {
            continue;
        }
        let short = province_short(&r.name);
        let score = [r.name.as_str(), short]
            .iter()
            .filter(|c| c.chars().count() >= 2 && compact.contains(**c))
            .map(|c| c.chars().count())
            .max();
        if let Some(s) = score {
            if best_p.map(|(_, bs)| s > bs).unwrap_or(true) {
                best_p = Some((r, s));
            }
        }
    }

    // 输入本身就是某个省的全名 / 简称 → 只回省（如「吉林」不该被判成吉林市）
    if let Some((p, _)) = best_p {
        if compact == p.name || compact == province_short(&p.name) {
            return Some(Matched { province: p, city: None });
        }
    }

    // 2) 市级匹配：命中省的下属市优先（+1000 分），否则全国范围找
    let mut best_city: Option<(&Region, &Region, usize)> = None;
    for p in &idx.provinces {
        if p.name.is_empty() {
            continue;
        }
        let Some(cities) = idx.cities.get(&p.adcode) else {
            continue;
        };
        for c in cities {
            if c.name.is_empty() || c.name.contains("直辖") {
                continue;
            }
            let mut hit_len = 0usize;
            for cand in city_candidates(&c.name) {
                if cand.chars().count() >= 2 && compact.contains(cand) {
                    hit_len = hit_len.max(cand.chars().count());
                }
            }
            // 民族自治地方：前缀候选（「甘孜藏族」→「甘孜」/「甘孜藏」）
            if hit_len == 0 && c.name.ends_with('州') {
                if let Some(base) = c
                    .name
                    .strip_suffix("自治州")
                    .or_else(|| c.name.strip_suffix("地区"))
                    .or_else(|| c.name.strip_suffix("盟"))
                    .or_else(|| c.name.strip_suffix("市"))
                {
                    let chars: Vec<char> = base.chars().collect();
                    for k in (2..chars.len()).rev() {
                        let pref: String = chars[..k].iter().collect();
                        if compact.contains(pref.as_str()) {
                            hit_len = hit_len.max(k);
                            break;
                        }
                    }
                }
            }
            if hit_len == 0 {
                continue;
            }
            let bonus = if best_p.map(|(bp, _)| bp.adcode == p.adcode).unwrap_or(false) {
                1000
            } else {
                0
            };
            let score = hit_len + bonus;
            if best_city.map(|(_, _, s)| score > s).unwrap_or(true) {
                best_city = Some((p, c, score));
            }
        }
    }

    if let Some((p, c, _)) = best_city {
        return Some(Matched { province: p, city: Some(c) });
    }
    best_p.map(|(p, _)| Matched { province: p, city: None })
}

/// 把用户手填的地名归一化成官方口径：`省 · 市`（直辖市 / 港澳台只有省名）
///
/// 识别不了（境外 / 非行政区描述性文字）返回 None，由调用方保留原文。
///
/// 例：`四川达州` / `四川/达州` / `四川省达州市` / `达州` → `四川省 · 达州市`
pub fn normalize_place(input: &str) -> Option<String> {
    let idx = index();
    let m = match_place(idx, input.trim())?;
    Some(match m.city {
        Some(c) => format!("{} · {}", m.province.name, c.name),
        None => m.province.name.clone(),
    })
}

/// 地名 → 该行政区的代表坐标 (lat, lon)，供无 GPS 的手动地点在地图上落点
///
/// 取面积最大多边形的质心；质心落在区域外（凹形边界）时在主多边形 bbox 内网格探测
/// 一个落在区域内的点；最后兜底省/市 bbox 中心。全部离线，只在手动保存时调用。
pub fn place_center(place: &str) -> Option<(f64, f64)> {
    let idx = index();
    let m = match_place(idx, place.trim())?;
    let r = m.city.unwrap_or(m.province);
    let (lon, lat) = region_center(r)?;
    Some((lat, lon))
}

/// 多边形环的有向面积的两倍（shoelace）
fn ring_area2(ring: &[[f64; 2]]) -> f64 {
    let n = ring.len();
    if n < 3 {
        return 0.0;
    }
    let mut sum = 0.0;
    let mut j = n - 1;
    for i in 0..n {
        sum += ring[j][0] * ring[i][1] - ring[i][0] * ring[j][1];
        j = i;
    }
    sum
}

/// 环形 bbox：[min_lon, min_lat, max_lon, max_lat]
fn ring_bbox(ring: &[[f64; 2]]) -> Option<[f64; 4]> {
    let mut b = [f64::INFINITY, f64::INFINITY, f64::NEG_INFINITY, f64::NEG_INFINITY];
    for p in ring {
        b[0] = b[0].min(p[0]);
        b[1] = b[1].min(p[1]);
        b[2] = b[2].max(p[0]);
        b[3] = b[3].max(p[1]);
    }
    (b[0].is_finite() && b[2] > b[0] && b[3] > b[1]).then_some(b)
}

/// 区域代表点（lon, lat）：主多边形质心 → 网格探测内点 → bbox 中心
fn region_center(r: &Region) -> Option<(f64, f64)> {
    let mut best: Option<(f64, &Vec<Vec<[f64; 2]>>)> = None;
    for poly in &r.polygons {
        let Some(ring) = poly.first() else { continue };
        let area = ring_area2(ring).abs();
        if area <= 0.0 {
            continue;
        }
        if best.map(|(ba, _)| area > ba).unwrap_or(true) {
            best = Some((area, poly));
        }
    }
    // 退化数据（多边形面积全为 0）：用 bbox 中心兜底
    let Some((_, poly)) = best else {
        let b = r.bbox;
        return Some(((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0));
    };
    let ring = poly.first()?;
    // 1) 主多边形质心
    let a2 = ring_area2(ring);
    if a2.abs() > 1e-12 {
        let mut cx = 0.0;
        let mut cy = 0.0;
        let n = ring.len();
        let mut j = n - 1;
        for i in 0..n {
            let cross = ring[j][0] * ring[i][1] - ring[i][0] * ring[j][1];
            cx += (ring[j][0] + ring[i][0]) * cross;
            cy += (ring[j][1] + ring[i][1]) * cross;
            j = i;
        }
        let lon = cx / (3.0 * a2);
        let lat = cy / (3.0 * a2);
        if point_in_region(lon, lat, r) {
            return Some((lon, lat));
        }
    }
    // 2) 主多边形 bbox 网格探测：取离中心最近的内点
    if let Some(b) = ring_bbox(ring) {
        let (mx, my) = ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0);
        let mut best_hit: Option<(f64, f64, f64)> = None;
        const STEPS: usize = 24;
        for iy in 0..=STEPS {
            for ix in 0..=STEPS {
                let lon = b[0] + (b[2] - b[0]) * ix as f64 / STEPS as f64;
                let lat = b[1] + (b[3] - b[1]) * iy as f64 / STEPS as f64;
                if !point_in_region(lon, lat, r) {
                    continue;
                }
                let d = (lon - mx) * (lon - mx) + (lat - my) * (lat - my);
                if best_hit.map(|(bd, _, _)| d < bd).unwrap_or(true) {
                    best_hit = Some((d, lon, lat));
                }
            }
        }
        if let Some((_, lon, lat)) = best_hit {
            return Some((lon, lat));
        }
    }
    // 3) 兜底：区域 bbox 中心
    let b = r.bbox;
    Some(((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0))
}

fn bbox_hit(lon: f64, lat: f64, r: &Region) -> bool {
    let b = &r.bbox;
    lon >= b[0] && lon <= b[2] && lat >= b[1] && lat <= b[3]
}

/// 点在环内（射线法，even-odd）
fn point_in_ring(lon: f64, lat: f64, ring: &[[f64; 2]]) -> bool {
    let mut inside = false;
    let n = ring.len();
    let mut j = n - 1;
    for i in 0..n {
        let (xi, yi) = (ring[i][0], ring[i][1]);
        let (xj, yj) = (ring[j][0], ring[j][1]);
        if ((yi > lat) != (yj > lat)) && (lon < (xj - xi) * (lat - yi) / (yj - yi) + xi) {
            inside = !inside;
        }
        j = i;
    }
    inside
}

/// 点在省/市区域内（逐 polygon 统计全部环交点奇偶：
/// 洞内交点数为偶 → 判外，正确处理「安徽天长在江苏界内」这类飞地）
fn point_in_region(lon: f64, lat: f64, r: &Region) -> bool {
    r.polygons.iter().any(|poly| {
        let mut odd = false;
        for ring in poly {
            odd ^= point_in_ring(lon, lat, ring);
        }
        odd
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn check(lat: f64, lon: f64) -> Option<String> {
        find_region(lat, lon)
    }

    #[test]
    fn test_known_cities() {
        assert_eq!(check(39.9042, 116.4074).as_deref(), Some("北京市"));
        assert_eq!(check(31.2304, 121.4737).as_deref(), Some("上海市"));
        assert_eq!(check(30.6593, 104.0657).as_deref(), Some("四川省 · 成都市"));
        assert_eq!(check(29.6520, 91.1721).as_deref(), Some("西藏自治区 · 拉萨市"));
        assert_eq!(check(45.8038, 126.5349).as_deref(), Some("黑龙江省 · 哈尔滨市"));
        assert_eq!(check(23.1291, 113.2644).as_deref(), Some("广东省 · 广州市"));
        assert_eq!(check(43.8256, 87.6168).as_deref(), Some("新疆维吾尔自治区 · 乌鲁木齐市"));
        assert_eq!(check(25.0330, 121.5654).as_deref(), Some("台湾省"));
        assert_eq!(check(22.3193, 114.1694).as_deref(), Some("香港特别行政区"));
        assert_eq!(check(18.2528, 109.5119).as_deref(), Some("海南省 · 三亚市"));
    }

    #[test]
    fn test_enclave_and_miss() {
        // 安徽天长市位于江苏界内（洞处理必须正确）
        assert_eq!(check(32.688, 118.998).as_deref(), Some("安徽省 · 滁州市"));
        // 公海 / 国外
        assert_eq!(check(17.0, 113.0), None);
        assert_eq!(check(48.8566, 2.3522), None); // 巴黎
    }

    #[test]
    fn test_normalize_place() {
        assert_eq!(normalize_place("四川达州").as_deref(), Some("四川省 · 达州市"));
        assert_eq!(normalize_place("四川/达州").as_deref(), Some("四川省 · 达州市"));
        // 模板写法：省 \ 市（反斜杠划分省市，解析后统一表现为中间点形式）
        assert_eq!(normalize_place("四川省\\成都市").as_deref(), Some("四川省 · 成都市"));
        assert_eq!(normalize_place("四川\\成都").as_deref(), Some("四川省 · 成都市"));
        assert_eq!(normalize_place("四川省＼成都市").as_deref(), Some("四川省 · 成都市"));
        assert_eq!(normalize_place("四川省达州市").as_deref(), Some("四川省 · 达州市"));
        assert_eq!(normalize_place("四川省 · 达州市").as_deref(), Some("四川省 · 达州市"));
        assert_eq!(normalize_place("成都").as_deref(), Some("四川省 · 成都市"));
        assert_eq!(normalize_place("北京").as_deref(), Some("北京市"));
        // 输入就是省名 → 只回省，不能误判成同名的市
        assert_eq!(normalize_place("吉林").as_deref(), Some("吉林省"));
        assert_eq!(normalize_place("吉林市").as_deref(), Some("吉林省 · 吉林市"));
        // 境外 / 描述性文字 → 无法归一化
        assert_eq!(normalize_place("巴黎"), None);
        assert_eq!(normalize_place("老家门口"), None);
    }

    #[test]
    fn test_place_center() {
        // 达州市中心应落在四川盆地东部（约 31.2°N, 107.5°E 附近）
        let (lat, lon) = place_center("四川省 · 达州市").expect("达州市应有代表坐标");
        assert!(lat > 30.0 && lat < 32.5, "lat={lat}");
        assert!(lon > 106.5 && lon < 108.8, "lon={lon}");
        // 归一化后的坐标必须仍能被 find_region 反查回同一地名（落点在区域内）
        assert_eq!(find_region(lat, lon).as_deref(), Some("四川省 · 达州市"));
        // 直辖市
        let (blat, blon) = place_center("北京市").expect("北京市应有代表坐标");
        assert_eq!(find_region(blat, blon).as_deref(), Some("北京市"));
    }

    #[test]
    fn test_cache_consistency() {
        let a = check(30.66, 104.06).unwrap();
        let b = check(30.66, 104.06).unwrap();
        assert_eq!(a, b);
        assert!(a.contains("成都"));
    }
}
