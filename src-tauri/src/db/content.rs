//! 内容扫描表持久层（FEAT-022：AI 内容扫描入库 + 照片智能搜索）
//!
//! 对应 schema.sql 的 `photo_content_scan` 表：
//! - `photo_hash`：照片唯一标定（路径+大小+修改时间 组合哈希，见 content.rs `photo_hash`）。
//!   唯一键保证多次扫描不产生重复行；二次扫描以 `INSERT ... ON CONFLICT` 按哈希覆盖更新。
//! - 预留 EXIF 字段：时间 / 地点 / 快门速度 / ISO / 光圈 / 焦段（扫描时一并填充，二次扫描覆盖）。
//! - 索引：以「父目录 + 绝对地址」优化（另有 user_id / album_id 隔离索引）。
//! - 多用户隔离：所有查询限定 `user_id`，可再按 `album_id` 限定单相册范围。
//!
//! 本模块只做持久化（建表/写入/查询），扫描编排与哈希计算在 `content.rs` 服务层完成，
//! 保持分层解耦、单文件轻量。

use std::collections::{HashMap, HashSet};

use rusqlite::{params, Transaction};
use serde::Serialize;

use super::{DbError, Database};

/// FTS5 虚拟表索引损坏（SQLITE_CORRUPT_VTAB = SQLITE_CORRUPT(11) | (1 << 8) = 267）
///
/// `photo_content_fts` 是外部内容表（`content='photo_content_scan'`），索引由触发器维护。
/// 一旦索引与主表失步（典型场景：FTS5 为后续版本新增，旧库主表已有数据但索引为空），
/// UPDATE/DELETE 触发器执行的 `'delete'` 命令会直接抛该错误，
/// 使**整批入库事务回滚**——这正是「全局照片扫描入库」报
/// `database disk image is malformed` 的根因。
const SQLITE_CORRUPT_VTAB: i32 = 267;

/// 是否为 FTS5 索引失步导致的虚拟表损坏错误（可被索引重建自愈）
fn is_fts_corrupt(e: &DbError) -> bool {
    matches!(
        e,
        DbError::Sqlite(rusqlite::Error::SqliteFailure(err, _))
            if err.extended_code == SQLITE_CORRUPT_VTAB
    )
}

/// 全库入库读数（页面「已入库」的唯一口径：**按路径去重**）
///
/// 为什么不能把每册的前缀统计加起来：父子相册 / 重复导入时同一张照片会被
/// 每个包含它的相册各算一次；再加上路径写法漂移产生的历史冗余行，
/// Σ 会超过真实照片数（用户实测 25384 张 → 60585）。
#[derive(Debug, Clone, Copy, Serialize)]
pub struct ScanLibraryTotals {
    /// `photo_content_scan` 行数（含历史冗余行）
    pub rows: i64,
    /// 去重后的照片路径数（页面该显示这个）
    pub paths: i64,
    /// 同一路径的多余行数（`rows - paths`）：> 0 说明库里有可清理的历史冗余
    pub duplicate_rows: i64,
}

/// 待写入的内容扫描记录（一次扫描一行，按 photo_hash upsert）
///
/// `person_ids` / `top3_json` 以 JSON 文本存库（其余为标量），读取时反序列化。
#[derive(Clone)]
pub struct PhotoContentRecord {
    pub photo_hash: String,
    pub path: String,
    pub parent_dir: String,
    pub album_id: Option<i64>,
    pub user_id: i64,
    /// 聚合的可搜索文本（大类+细类+label+人物标号，搜索主字段）
    pub content: String,
    pub category: Option<String>,
    pub sub_category: Option<String>,
    pub label: Option<String>,
    pub confidence: Option<f64>,
    pub top3_json: Option<String>,
    pub person_ids: Option<String>,
    pub person_count: i64,
    // ---- 预留 EXIF 字段 ----
    pub shoot_time: Option<String>,
    pub location: Option<String>,
    pub shutter_speed: Option<String>,
    pub iso: Option<String>,
    pub aperture: Option<String>,
    pub focal_length: Option<String>,
    // FEAT-026：数值化 EXIF（供范围筛选）+ 影调类型 + 平均亮度
    pub iso_num: Option<u32>,
    pub focal_num: Option<f64>,
    pub aperture_num: Option<f64>,
    pub shutter_num: Option<f64>,
    pub tone_type: Option<String>,
    pub avg_luma: Option<f64>,
    // FEAT-237：废片质量指标（AI 腿顺带产出；None = 未采集/未测）
    /// 人物框贴画面边缘（半截人物）
    pub person_partial: Option<bool>,
    /// 闭眼脸占比（0~1）；None = 未测（无人脸/闭眼模型缺失）
    pub eyes_closed_ratio: Option<f64>,
    /// 检出人脸平均清晰度（对齐 112 Laplacian 方差）；None = 未测
    pub face_blur_avg: Option<f64>,
    /// 全图清晰度（256px 缩略 Laplacian 方差；影调腿顺带产出）
    pub sharpness: Option<f64>,
    pub lat: Option<f64>,
    pub lon: Option<f64>,
    /// **P2**：本次写入声明「我产出了哪些字段组」。
    ///
    /// 为什么需要它：同一个 \photo_hash\ 会被两条互不相同的扫描路径写入 ——
    /// AI 分支（category/label/人物/检索串）与非 AI 分支（EXIF/影调）。
    /// 每条分支只该覆盖**自己产出**的字段，另一边的成果必须原样保留。
    ///
    /// 「哪些字段属于本次产出」不能靠「值是否为空」推断，因为**空值有两种含义**：
    ///   ① 本次没做这件事（如没勾影调）→ 必须保留旧值
    ///   ② 本次做了、结果就是空（如 AI 重扫这张确实没识别出任何东西）→ 必须写空
    /// 用 \COALESCE(excluded.x, 旧值)\ 会把 ② 误判成 ①，导致**旧标签永远清不掉**
    /// （用户即便勾「全量覆盖」重扫也无效，是难以解释的顽固脏数据）。
    ///
    /// 因此改为显式声明：本分支负责的字段组，一律**直接覆盖**（含写空）；
    /// 不负责的字段组，SQL 侧用 COALESCE 保留旧值。
    pub owns: FieldGroups,
}

/// 写入方对字段组的所有权声明（见 [\PhotoContentRecord::owns\]）。
///
/// 三组字段分别由不同扫描分支产出，互相独立：
/// - \i\：AI/人物识别的产物（category / label / top3 / 人物 / content 检索串）
/// - \exif\：EXIF 解析的产物（拍摄时间 / 地点 / 快门 / ISO / 光圈 / 焦段 / GPS）
/// - \	one\：影调分析的产物（tone_type / avg_luma）
///
/// FEAT-237：废片质量指标不设独立开关，挂在既有组上 ——
/// person_partial / eyes_closed_ratio / face_blur_avg 随 **ai** 组（Python 侧产出），
/// sharpness 随 **tone** 组（Rust 影调腿顺带产出）。勾对应腿就覆盖，没勾就 COALESCE。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct FieldGroups {
    pub ai: bool,
    pub exif: bool,
    pub tone: bool,
}

/// FEAT-237b：一行照片的「指标缺失状态」——「判定即补测」的规划输入
///
/// 只回答「缺哪几项」，不含任何指标值：用它就能算出这张应该跑哪条腿
/// （影调腿 / 人脸腿 / 都不跑），避免把整库指标读回内存。
#[derive(Debug, Clone)]
pub struct JunkMetricState {
    pub path: String,
    /// 检出人数（0 = 无人脸，人脸三条规则对它天然无意义，不必跑人脸腿）
    pub person_count: i64,
    pub missing_sharpness: bool,
    pub missing_luma: bool,
    pub missing_face_blur: bool,
    pub missing_eyes_closed: bool,
    pub missing_person_partial: bool,
}

/// FEAT-237b：批量写回时的单行补丁（None = 保留原值，与 COALESCE 口径一致）
#[derive(Debug, Clone)]
pub struct JunkMetricsPatch<'a> {
    pub path: &'a str,
    pub person_partial: Option<bool>,
    pub eyes_closed_ratio: Option<f64>,
    pub face_blur_avg: Option<f64>,
    pub sharpness: Option<f64>,
    pub avg_luma: Option<f64>,
    pub tone_type: Option<&'a str>,
}

impl FieldGroups {
    /// AI 分支：产出 AI 字段；EXIF / 影调视本次勾选情况由调用方补齐
    pub const AI: Self = Self { ai: true, exif: false, tone: false };
    /// AI + EXIF（AI 扫描路径顺带读了 EXIF，但不做影调）
    pub const AI_EXIF: Self = Self { ai: true, exif: true, tone: false };
    /// 非 AI 分支（EXIF + 影调）
    pub const EXIF_TONE: Self = Self { ai: false, exif: true, tone: true };
    /// 全量写入（所有字段组都归本次所有 → 全部直接覆盖，含写空）
    pub const ALL: Self = Self { ai: true, exif: true, tone: true };
}

/// 内容搜索结果（命中照片 + 所属相册信息，供前端跳转）
#[derive(Debug, Clone, Serialize)]
pub struct ContentSearchHit {
    pub id: i64,
    /// 照片绝对路径
    pub path: String,
    /// 父目录绝对路径
    pub parent_dir: String,
    /// 归属相册 ID（可能为空）
    pub album_id: Option<i64>,
    /// 归属相册名称（LEFT JOIN albums，可能为空）
    pub album_name: Option<String>,
    /// 归属相册路径（供前端定位/打开）
    pub album_path: Option<String>,
    /// 聚合可搜索文本
    pub content: String,
    pub category: Option<String>,
    pub sub_category: Option<String>,
    pub label: Option<String>,
    pub confidence: Option<f64>,
    /// 人物标号（JSON 反序列化后的列表）
    pub person_ids: Vec<String>,
    pub shoot_time: Option<String>,
    pub location: Option<String>,
    pub iso: Option<String>,
    pub aperture: Option<String>,
    pub shutter_speed: Option<String>,
    pub focal_length: Option<String>,
}

/// 手动修改地点的落库结果（FEAT-260 R5）
///
/// 除归一化后的地名外，一并回传坐标：能匹配到行政区时坐标是区域代表点
/// （让没有 GPS 的照片也能在「地点」地图上落点），前端据此即时刷新地图入口。
#[derive(Debug, Clone, Serialize)]
pub struct PhotoLocationUpdate {
    pub location: Option<String>,
    pub lat: Option<f64>,
    pub lon: Option<f64>,
}

/// 批量设置地点 / 相册地点绑定结果（FEAT-280）
#[derive(Debug, Clone, Serialize)]
pub struct PhotoLocationBatchOutcome {
    /// 实际写入的照片数
    pub updated: usize,
    /// 已有地点被跳过的照片数
    pub skipped: usize,
    /// 尚无扫描记录的路径数（多选时可能出现，等 EXIF 补全入库后再设）
    pub missing: usize,
    /// 归一化后的地点（「省 · 市」）
    pub location: Option<String>,
}

/// 归一化地点文本并解析区域代表坐标（单张 / 批量 / 相册绑定共用同一口径）
pub fn resolve_place(location: &str) -> (String, Option<(f64, f64)>) {
    let raw = location.trim();
    let canonical = crate::geo_index::normalize_place(raw).unwrap_or_else(|| raw.to_string());
    let center = crate::geo_index::place_center(&canonical);
    (canonical, center)
}

/// 单相册内容读表行（FEAT-026）：统一呈现 EXIF / 影调 / AI 全部字段
#[derive(Debug, Clone, Serialize)]
pub struct AlbumContentRow {
    pub id: i64,
    pub path: String,
    pub parent_dir: String,
    pub album_id: Option<i64>,
    pub album_name: Option<String>,
    pub album_path: Option<String>,
    // EXIF
    pub iso: Option<String>,
    pub aperture: Option<String>,
    pub shutter_speed: Option<String>,
    pub focal_length: Option<String>,
    pub shoot_time: Option<String>,
    /// FEAT-095：反查地名（省 / 市级）；无 GPS 或未命中为 None
    pub location: Option<String>,
    /// FEAT-095：GPS 十进制度（信息页「地点」可据此给地图链接）
    pub lat: Option<f64>,
    pub lon: Option<f64>,
    // EXIF 数值版（供前端范围展示）
    pub iso_num: Option<u32>,
    pub focal_num: Option<f64>,
    pub aperture_num: Option<f64>,
    pub shutter_num: Option<f64>,
    // 影调
    pub tone_type: Option<String>,
    pub avg_luma: Option<f64>,
    // AI 内容
    pub content: String,
    pub category: Option<String>,
    pub sub_category: Option<String>,
    pub label: Option<String>,
    pub confidence: Option<f64>,
    pub top3_json: Option<String>,
    pub person_ids: Vec<String>,
    pub person_count: i64,
}

/// `AlbumContentRow` 读取统一列清单
///
/// `read_album_content` / `get_content_by_path` / `search_photo_content_with_filters` /
/// `read_content_by_paths`（FEAT-095 归档 / 隐藏相册）共用，列序与 `map_album_content_row` 严格对应。
const ALBUM_CONTENT_COLS: &str = "p.id, p.path, p.parent_dir, p.album_id, a.name, a.path,
                p.iso, p.aperture, p.shutter_speed, p.focal_length, p.shoot_time,
                p.location, p.lat, p.lon,
                p.iso_num, p.focal_num, p.aperture_num, p.shutter_num,
                p.tone_type, p.avg_luma,
                p.content, p.category, p.sub_category, p.label, p.confidence,
                p.top3_json, p.person_ids, p.person_count";

/// `AlbumContentRow` 统一行映射（列序与 `ALBUM_CONTENT_COLS` 严格对应）
fn map_album_content_row(r: &rusqlite::Row) -> rusqlite::Result<AlbumContentRow> {
    Ok(AlbumContentRow {
        id: r.get(0)?,
        path: r.get(1)?,
        parent_dir: r.get(2)?,
        album_id: r.get(3)?,
        album_name: r.get(4)?,
        album_path: r.get(5)?,
        iso: r.get(6)?,
        aperture: r.get(7)?,
        shutter_speed: r.get(8)?,
        focal_length: r.get(9)?,
        shoot_time: r.get(10)?,
        location: r.get(11)?,
        lat: r.get(12)?,
        lon: r.get(13)?,
        iso_num: r.get(14)?,
        focal_num: r.get(15)?,
        aperture_num: r.get(16)?,
        shutter_num: r.get(17)?,
        tone_type: r.get(18)?,
        avg_luma: r.get(19)?,
        content: r.get::<_, Option<String>>(20)?.unwrap_or_default(),
        category: r.get(21)?,
        sub_category: r.get(22)?,
        label: r.get(23)?,
        confidence: r.get(24)?,
        top3_json: r.get(25)?,
        person_ids: r
            .get::<_, Option<String>>(26)?
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default(),
        person_count: r.get(27)?,
    })
}

/// FEAT-067：描述向量的原始素材（一次读出全部参与拼接的字段）
///
/// `user_tags` / `person_ids` 为库中 JSON 数组文本，交由服务层解析（避免持久层依赖语义）。
#[derive(Debug, Clone)]
pub struct DescSourceRow {
    pub photo_hash: String,
    pub shoot_time: Option<String>,
    pub location: Option<String>,
    pub content: Option<String>,
    pub user_tags: Option<String>,
    pub person_ids: Option<String>,
}

/// 智能搜索结果行（FEAT-034）：检索命中照片 + 展示所需字段（含 location）
#[derive(Debug, Clone, Serialize)]
pub struct SmartHit {
    pub id: i64,
    pub path: String,
    pub album_id: Option<i64>,
    pub album_name: Option<String>,
    pub category: Option<String>,
    pub sub_category: Option<String>,
    pub label: Option<String>,
    pub location: Option<String>,
    pub shoot_time: Option<String>,
    pub tone_type: Option<String>,
    pub person_ids: Vec<String>,
    /// FEAT-SEM：语义命中余弦相似度（0~1）；纯关键词命中为 None（前端据此显示「AI 匹配」徽标）
    ///
    /// FEAT-155 起**不再用于展示**（保留字段是为了不破坏旧调用方）：两路余弦尺度不可比，
    /// 图像塔「最像的」往往只有 0.45，而模板描述能到 0.71 —— 直接乘 100 当百分比会把
    /// 不相干的照片显示得比对的还像。展示改读 [`Self::semantic_rel`]。
    pub semantic_score: Option<f64>,
    /// FEAT-155：**本路相对相关度**（0~1）= (余弦 − 本路中位余弦) / 本路最大提升值
    ///
    /// 只在同一路、同一条 query 内可比（顶部恒为 1.0），前端乘 100 显示为「相关度」。
    pub semantic_rel: Option<f64>,
    /// FEAT-155：这个相关度来自哪一路 —— `"img"`（图像塔）/ `"desc"`（描述塔）
    ///
    /// 徽标据此标注来源：「图像优先、描述兜底」（物体词看像素；日期/地点/文档看描述），
    /// 不再把两路取 max 当作一个可比的数。
    pub semantic_lane: Option<String>,
}

/// 徽标来源标记（前端直接映射成「图 / 文」）
pub const SEM_LANE_IMG: &str = "img";
pub const SEM_LANE_DESC: &str = "desc";

/// 内容搜索过滤条件（FEAT-026）：未设置（None）表示不启用该维度过滤
#[derive(Debug)]
pub struct ContentFilters {
    pub iso_min: Option<u32>,
    pub iso_max: Option<u32>,
    pub shutter_min: Option<f64>,
    pub shutter_max: Option<f64>,
    pub aperture_min: Option<f64>,
    pub aperture_max: Option<f64>,
    pub focal_min: Option<f64>,
    pub focal_max: Option<f64>,
    pub tone_type: Option<String>,
}

/// FEAT-048：内容分类两级聚合行（大类 → 细类，含计数与封面）
#[derive(Debug, Clone, Serialize)]
pub struct CategoryGroupRow {
    pub category: String,
    pub sub_category: Option<String>,
    pub count: i64,
    /// 该大类封面（置信度最高的一张原图路径；可能为 None）
    pub cover_path: Option<String>,
    /// 封面照片归属相册（get_photo_thumbs 复用真实相册缓存命名；可能为 None）
    pub cover_album_id: Option<i64>,
}

/// FEAT-049：地点聚合行（location = None 表示「未记录地点」组）
#[derive(Debug, Clone, Serialize)]
pub struct LocationGroupRow {
    /// 地名（geo_index 省/市级）；None = 无 GPS 或反查未命中（境外）
    pub location: Option<String>,
    pub count: i64,
    pub cover_path: Option<String>,
    pub cover_album_id: Option<i64>,
    /// FEAT-103：该聚合组的**位置中心点**（组内所有照片 lat/lon 的算术均值）。
    /// 前端地图按它点亮城市；`None` 表示组内无一张照片带 GPS
    /// （典型是「未记录地点」组，或老数据只有地名没存坐标）。
    ///
    /// 为什么是均值而不是取第一张：一个城市组里照片可能散布在辖区各处，
    /// 取第一张会让点位随机偏向某一张照片的拍摄点；均值更接近"这个组的位置"。
    /// 为什么不在前端算：前端拿不到全量 lat/lon（地点列表接口只回聚合行），
    /// 要算就得再拉一遍全量照片，代价远高于在 SQL 聚合时顺手累加。
    pub lat: Option<f64>,
    pub lon: Option<f64>,
}

// ═════════════════════════════════════════════════════════════════════
// FEAT-122：时间线按月分页（首包不再拉全量）
//
// 为什么要动这里：`list_timeline` 一次返回 24,980 行 × 18 列 = **15.09 MB**，
// 而时间线首屏真正需要的只是「哪些年月、各多少张」。实测该请求 + 前端对 2.5 万条
// 做四层派生（rows→groups→flatItems→lineRows→monthRowMap），让首屏花 2~4 s；
// 而且 DOM 只增不减，滚到底 = 2.5 万个 <figure> → WebView2 渲染进程被回收
// （BUG-2026-1027-003）。本组接口把「骨架」与「逐月明细」拆开，且把
// `thumb_path` 随行下发，前端不再为每张卡发一次 `get_photo_thumbs`。
// ═════════════════════════════════════════════════════════════════════

/// 时间线索引的一个月分组
#[derive(Debug, Clone, Serialize)]
pub struct TimelineMonthIndex {
    /// 年（"2024"）；无拍摄时间的整组归入 "未记录"
    pub year: String,
    /// 月（"06"）；无拍摄时间为空串
    pub month: String,
    /// 该月照片数
    pub count: i64,
}

/// 时间线骨架（一次查询、实测约 3 KB）
///
/// 前端拿它画左栏、年组统计，以及**每个月的占位高度**，
/// 不再需要 2.5 万行明细就能把滚动条长度算准。
#[derive(Debug, Clone, Serialize)]
pub struct TimelineIndex {
    /// 按月计数（年·月升序；「未记录」组排在最后）
    pub months: Vec<TimelineMonthIndex>,
    /// 已入库照片总数
    pub total: i64,
    /// 无拍摄时间张数
    pub no_time: i64,
    /// 无定位张数（location 为空或 NULL）
    pub no_location: i64,
}

/// 时间线单张卡片：只有时间线用得到的 7 个字段 + 缩略图路径
///
/// 对比 `ContentSearchHit`（18 列、实测约 630 B/行），本结构约 190 B/行，
/// 且 `thumb_path` 随行下发（LEFT JOIN `photo_thumb_cache`，键空间同源）。
#[derive(Debug, Clone, Serialize)]
pub struct TimelineCard {
    pub id: i64,
    /// 照片绝对路径
    pub path: String,
    /// 归属相册 ID（可能为空）
    pub album_id: Option<i64>,
    /// 归属相册名称（可能为空）
    pub album_name: Option<String>,
    /// 拍摄时间（可能为空 = 未记录）
    pub shoot_time: Option<String>,
    /// 反查地名（可能为空）
    pub location: Option<String>,
    /// AI 标签（可能为空）
    pub label: Option<String>,
    /// 网格缩略图缓存绝对路径；`None` = 还没生成，前端走 `get_photo_thumbs` 兜底
    pub thumb_path: Option<String>,
}

/// 内容命中行统一列清单（list_timeline / list_photos_by_category 共用，
/// 列序与 `map_content_search_hit` 严格对应）
const CONTENT_HIT_SELECT: &str = "SELECT p.id, p.path, p.parent_dir, p.album_id, a.name, a.path,
            p.content, p.category, p.sub_category, p.label, p.confidence,
            p.person_ids, p.shoot_time, p.location, p.iso, p.aperture,
            p.shutter_speed, p.focal_length
     FROM photo_content_scan p
     LEFT JOIN albums a ON a.id = p.album_id AND a.user_id = p.user_id";

/// 内容命中行统一映射（与 CONTENT_HIT_SELECT 列序严格对应）
fn map_content_search_hit(r: &rusqlite::Row) -> rusqlite::Result<ContentSearchHit> {
    Ok(ContentSearchHit {
        id: r.get(0)?,
        path: r.get(1)?,
        parent_dir: r.get(2)?,
        album_id: r.get(3)?,
        album_name: r.get(4)?,
        album_path: r.get(5)?,
        content: r.get::<_, Option<String>>(6)?.unwrap_or_default(),
        category: r.get(7)?,
        sub_category: r.get(8)?,
        label: r.get(9)?,
        confidence: r.get(10)?,
        person_ids: r
            .get::<_, Option<String>>(11)?
            .and_then(|s| serde_json::from_str::<Vec<String>>(&s).ok())
            .unwrap_or_default(),
        shoot_time: r.get(12)?,
        location: r.get(13)?,
        iso: r.get(14)?,
        aperture: r.get(15)?,
        shutter_speed: r.get(16)?,
        focal_length: r.get(17)?,
    })
}

impl Database {
    /// 建表/迁移内容扫描表（`IF NOT EXISTS`，应用启动安全调用）
    pub fn init_content_schema(&self) -> Result<(), DbError> {
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS photo_content_scan (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                photo_hash   TEXT    NOT NULL UNIQUE,
                path         TEXT    NOT NULL,
                parent_dir   TEXT    NOT NULL,
                album_id     INTEGER,
                user_id      INTEGER NOT NULL,
                content      TEXT,
                category     TEXT,
                sub_category TEXT,
                label        TEXT,
                confidence   REAL,
                top3_json    TEXT,
                person_ids   TEXT,
                person_count INTEGER DEFAULT 0,
                shoot_time   TEXT,
                location     TEXT,
                shutter_speed TEXT,
                iso          TEXT,
                aperture     TEXT,
                focal_length TEXT,
                lat          REAL,
                lon          REAL,
                user_tags    TEXT,
                scanned_at   INTEGER NOT NULL
            );
            -- 待重做人脸的照片队列（BUG-2026-1001-015）：
            -- 重建人物库后，照片在 photo_content_scan 里已有行 → 增量扫描的 photo_hash
            -- 差集会把它们全部跳过，导致「重建了却永远不再识别人脸」。
            -- 重建时把这些人脸字段被清空的照片登记到这里，扫描（勾选人物）时强制重做，
            -- 做完即删。用独立小表而非给 photo_content_scan 加列：不动既有 upsert 的列清单。
            CREATE TABLE IF NOT EXISTS face_rebuild_queue (
                path     TEXT PRIMARY KEY,
                added_at INTEGER NOT NULL
            );",
        )?;
        // 索引：父目录 + 绝对地址（需求 R3），另加 user_id / album_id 隔离索引
        let _ = self
            .conn
            .execute_batch("CREATE INDEX IF NOT EXISTS idx_pcs_parent ON photo_content_scan(parent_dir);");
        let _ = self
            .conn
            .execute_batch("CREATE INDEX IF NOT EXISTS idx_pcs_path ON photo_content_scan(path);");
        let _ = self
            .conn
            .execute_batch("CREATE INDEX IF NOT EXISTS idx_pcs_user ON photo_content_scan(user_id);");
        let _ = self
            .conn
            .execute_batch("CREATE INDEX IF NOT EXISTS idx_pcs_album ON photo_content_scan(album_id);");
        // FEAT-026 新增列（数值 EXIF + 影调；旧库无这些列，IF NOT EXISTS 等价）
        let _ = self.conn.execute_batch("ALTER TABLE photo_content_scan ADD COLUMN iso_num INTEGER;");
        let _ = self.conn.execute_batch("ALTER TABLE photo_content_scan ADD COLUMN focal_num REAL;");
        let _ = self.conn.execute_batch("ALTER TABLE photo_content_scan ADD COLUMN aperture_num REAL;");
        // FEAT-050：用户标签（评分已有独立 photo_ratings 表，不重复建列）
        let _ = self
            .conn
            .execute_batch("ALTER TABLE photo_content_scan ADD COLUMN user_tags TEXT;");
        let _ = self.conn.execute_batch("ALTER TABLE photo_content_scan ADD COLUMN shutter_num REAL;");
        let _ = self.conn.execute_batch("ALTER TABLE photo_content_scan ADD COLUMN tone_type TEXT;");
        let _ = self.conn.execute_batch("ALTER TABLE photo_content_scan ADD COLUMN avg_luma REAL;");
        // FEAT-237：废片质量指标（旧库幂等加列）
        let _ = self.conn.execute_batch("ALTER TABLE photo_content_scan ADD COLUMN person_partial INTEGER;");
        let _ = self.conn.execute_batch("ALTER TABLE photo_content_scan ADD COLUMN eyes_closed_ratio REAL;");
        let _ = self.conn.execute_batch("ALTER TABLE photo_content_scan ADD COLUMN face_blur_avg REAL;");
        let _ = self.conn.execute_batch("ALTER TABLE photo_content_scan ADD COLUMN sharpness REAL;");
        // FEAT-260 R5：手动地点标记（1 = 用户手填，EXIF/扫描 upsert 不再覆盖）
        let _ = self.conn.execute_batch("ALTER TABLE photo_content_scan ADD COLUMN location_manual INTEGER;");
        // FEAT-237b：影调类型口径统一（PascalCase → kebab-case，幂等）
        // 必须在任何 tone_type 等值筛选（影调下拉）之前跑完，否则筛选命中 0 行。
        match self.migrate_tone_type_kebab() {
            Ok(0) => {}
            Ok(n) => crate::logger::log_info(&format!(
                "[db.migrate] tone_type 口径统一：{n} 行 PascalCase → kebab-case"
            )),
            Err(e) => crate::logger::log_warn(&format!("[db.migrate] tone_type 口径统一失败（不影响启动）: {e}")),
        }

        // P2 FTS5 全文索引：加速内容搜索（label/category/sub_category/person_ids）
        // FTS5 表通过 Porter stemming 分词（中文场景按字分），content 列同步主表
        let _ = self.conn.execute_batch(
            "CREATE VIRTUAL TABLE IF NOT EXISTS photo_content_fts USING fts5(
                photo_hash,
                content,
                tokenize='porter unicode61',
                content='photo_content_scan',
                content_rowid='id'
            );"
        );
        // 同步触发器：INSERT / UPDATE / DELETE 主表时同步 FTS5
        let _ = self.conn.execute_batch(
            "CREATE TRIGGER IF NOT EXISTS pcs_fts_insert AFTER INSERT ON photo_content_scan BEGIN
                INSERT INTO photo_content_fts(rowid, photo_hash, content) VALUES (new.id, new.photo_hash, new.content);
             END;"
        );
        let _ = self.conn.execute_batch(
            "CREATE TRIGGER IF NOT EXISTS pcs_fts_update AFTER UPDATE ON photo_content_scan BEGIN
                INSERT INTO photo_content_fts(photo_content_fts, rowid, photo_hash, content)
                    VALUES ('delete', old.id, old.photo_hash, old.content);
                INSERT INTO photo_content_fts(rowid, photo_hash, content)
                    VALUES (new.id, new.photo_hash, new.content);
             END;"
        );
        let _ = self.conn.execute_batch(
            "CREATE TRIGGER IF NOT EXISTS pcs_fts_delete AFTER DELETE ON photo_content_scan BEGIN
                INSERT INTO photo_content_fts(photo_content_fts, rowid, photo_hash, content)
                    VALUES ('delete', old.id, old.photo_hash, old.content);
             END;"
        );
        // 启动自愈：索引与内容表失步时重建索引。
        // 不修复的话，后续任何一次扫描入库都会因 'delete' 未命中索引抛
        // SQLITE_CORRUPT_VTAB(267) 而整批失败（旧库升级后首次重扫必然触发）。
        // 失败也不阻断启动（写入路径还有一次兜底自愈）。
        let _ = self.repair_fts_index();
        Ok(())
    }

    /// 校验 FTS5 索引与内容表的一致性，不一致则从主表全量重建（自愈）
    ///
    /// 外部内容表（`content='photo_content_scan'`）的索引只由触发器维护，以下情况会失步：
    /// 1. FTS5 为后续版本引入：旧库主表已有数据，索引却是空的；
    /// 2. 索引曾损坏且未修复。
    ///
    /// 失步后再执行一次 `'delete'` 就会抛 SQLITE_CORRUPT_VTAB(267)，
    /// 导致所有写入（扫描入库）全部失败，因此必须在启动与写入失败时自愈。
    ///
    /// 主表为空时索引必然一致，直接跳过，避免每次启动的无谓开销。
    pub fn repair_fts_index(&self) -> Result<(), DbError> {
        let total: i64 = self
            .conn
            .query_row("SELECT COUNT(*) FROM photo_content_scan", [], |r| r.get(0))
            .unwrap_or(0);
        if total == 0 {
            return Ok(());
        }
        // 索引真实条目数：外部内容表的 `SELECT COUNT(*) FROM photo_content_fts` 会退化为
        // 扫描内容表（实测恒等于主表行数，检测不出缺行），故查 docsize 影子表——
        // 每篇已索引文档一行，直接反映索引条目数，且为 O(1) 的 b-tree 计数（启动开销可忽略）。
        match self
            .conn
            .query_row("SELECT COUNT(*) FROM photo_content_fts_docsize", [], |r| r.get::<_, i64>(0))
        {
            Ok(n) if n == total => return Ok(()), // 快路径：行数一致即视为健康
            Ok(_) => {}                           // 缺行/多出 → 落到下方重建
            Err(_) => {
                // 影子表不可读（未来版本改名）：退化为 FTS5 自带完整性校验，
                // 通过则说明索引与内容表一致，可跳过重建。
                if self
                    .conn
                    .execute_batch(
                        "INSERT INTO photo_content_fts(photo_content_fts) VALUES('integrity-check');",
                    )
                    .is_ok()
                {
                    return Ok(());
                }
            }
        }
        // rebuild：以主表为准全量重建索引（幂等，数据不丢）
        self.conn
            .execute_batch("INSERT INTO photo_content_fts(photo_content_fts) VALUES('rebuild');")
            .map_err(DbError::Sqlite)?;
        Ok(())
    }

    /// 写入/覆盖一条内容扫描记录（按 photo_hash 唯一标定）
    ///
    /// 二次扫描同哈希 → 用新结果覆盖（以二次扫描为准，需求 R2）。
    /// 与批量写入共用同一条 UPSERT（含 FEAT-026 全部列），避免两条 SQL 行为分叉。
    pub fn upsert_photo_content(&self, rec: &PhotoContentRecord) -> Result<(), DbError> {
        self.upsert_photo_contents(std::slice::from_ref(rec))
    }

    /// 批量写入内容扫描记录（同一事务，原子性）
    ///
    /// FTS5 索引失步自愈：外部内容表的同步触发器在索引与主表不一致时会抛
    /// SQLITE_CORRUPT_VTAB(267)，使整批事务回滚、扫描入库整体失败。
    /// 这里捕获该错误 → 重建索引 → 重试一次；仍失败才向上抛。
    pub fn upsert_photo_contents(&self, recs: &[PhotoContentRecord]) -> Result<(), DbError> {
        match self.upsert_photo_contents_inner(recs) {
            Ok(()) => Ok(()),
            Err(e) if is_fts_corrupt(&e) => {
                let _ = self.repair_fts_index();
                self.upsert_photo_contents_inner(recs)
            }
            Err(e) => Err(e),
        }
    }

    /// 事务内批量写入（无自愈，供 `upsert_photo_contents` 重试复用）
    fn upsert_photo_contents_inner(&self, recs: &[PhotoContentRecord]) -> Result<(), DbError> {
        // FEAT-118：规则高于识别 —— 相册若绑定了「指定人物」，本批里落在该相册的
        // 记录先把绑定人物并入 person_ids 再落库（人脸识别没认出也照写，智慧相册
        // 人物列表因此必然包含该人物）。一张注入预取绑定表，批量无额外每张开销。
        let mut injected: Vec<PhotoContentRecord> = Vec::with_capacity(recs.len());
        let mut bind_cache: std::collections::HashMap<i64, Option<String>> =
            std::collections::HashMap::new();
        for rec in recs {
            let mut rec = rec.clone();
            if let Some(aid) = rec.album_id {
                let pid = bind_cache
                    .entry(aid)
                    .or_insert_with(|| self.get_album_person_binding(aid).ok().flatten());
                if let Some(pid) = pid {
                    rec.person_ids = inject_person_id(rec.person_ids, pid);
                    rec.person_count = rec.person_count.max(1);
                }
            }
            injected.push(rec);
        }
        let tx: Transaction = self.conn.unchecked_transaction()?;
        for rec in &injected {
            upsert_one(&tx, rec)?;
        }
        tx.commit()?;
        Ok(())
    }

    /// P2 FTS5 全文搜索：利用 photo_content_fts 虚拟表加速关键词匹配
    /// FALLBACK: FTS5 表不存在/查询失败时降级为 LIKE 模糊搜索
    pub fn search_photo_content(
        &self,
        keyword: &str,
        user_id: i64,
        album_id: Option<i64>,
    ) -> Result<Vec<ContentSearchHit>, DbError> {
        // 尝试 FTS5 全文搜索
        let fts_kw = keyword.trim();
        if !fts_kw.is_empty() {
            if let Ok(hits) = self.search_photo_content_fts(fts_kw, user_id, album_id) {
                return Ok(hits);
            }
        }
        // FALLBACK: LIKE 模糊搜索（兼容无 FTS5 表的旧库）
        self.search_photo_content_like(keyword, user_id, album_id)
    }

    /// FTS5 全文搜索实现
    fn search_photo_content_fts(
        &self,
        keyword: &str,
        user_id: i64,
        album_id: Option<i64>,
    ) -> Result<Vec<ContentSearchHit>, DbError> {
        // FTS5 MATCH 支持 * 前缀匹配（label*），转为 rank/bm25 排序
        let fts_query = format!("{}{}",
            keyword.replace(' ', " OR "),
            if keyword.contains('*') { "" } else { "*" }
        );
        let mut stmt = self.conn.prepare(
            "SELECT p.id, p.path, p.parent_dir, p.album_id, a.name, a.path,
                    p.content, p.category, p.sub_category, p.label, p.confidence,
                    p.person_ids, p.shoot_time, p.location, p.iso, p.aperture,
                    p.shutter_speed, p.focal_length
             FROM photo_content_scan p
             JOIN photo_content_fts f ON f.rowid = p.id
             LEFT JOIN albums a ON a.id = p.album_id AND a.user_id = p.user_id
             WHERE f MATCH ?1
               AND p.user_id = ?2
               AND (?3 IS NULL OR p.album_id = ?3)
             ORDER BY rank",
        )?;
        let rows = stmt.query_map(params![fts_query, user_id, album_id], |r| {
            Ok(ContentSearchHit {
                id: r.get(0)?,
                path: r.get(1)?,
                parent_dir: r.get(2)?,
                album_id: r.get(3)?,
                album_name: r.get(4)?,
                album_path: r.get(5)?,
                content: r.get::<_, Option<String>>(6)?.unwrap_or_default(),
                category: r.get(7)?,
                sub_category: r.get(8)?,
                label: r.get(9)?,
                confidence: r.get(10)?,
                person_ids: r
                    .get::<_, Option<String>>(11)?
                    .and_then(|s| serde_json::from_str::<Vec<String>>(&s).ok())
                    .unwrap_or_default(),
                shoot_time: r.get(12)?,
                location: r.get(13)?,
                iso: r.get(14)?,
                aperture: r.get(15)?,
                shutter_speed: r.get(16)?,
                focal_length: r.get(17)?,
            })
        })?;
        let mut out: Vec<ContentSearchHit> = rows.collect::<Result<_, _>>().map_err(DbError::Sqlite)?;
        out.sort_by(|a, b| a.id.cmp(&b.id));
        Ok(out)
    }

    /// LIKE 模糊搜索（降级路径，兼容旧库）
    fn search_photo_content_like(
        &self,
        keyword: &str,
        user_id: i64,
        album_id: Option<i64>,
    ) -> Result<Vec<ContentSearchHit>, DbError> {
        let kw = format!("%{}%", keyword.trim());
        let mut stmt = self.conn.prepare(
            "SELECT p.id, p.path, p.parent_dir, p.album_id, a.name, a.path,
                    p.content, p.category, p.sub_category, p.label, p.confidence,
                    p.person_ids, p.shoot_time, p.location, p.iso, p.aperture,
                    p.shutter_speed, p.focal_length
             FROM photo_content_scan p
             LEFT JOIN albums a ON a.id = p.album_id AND a.user_id = p.user_id
             WHERE p.user_id = ?1
               AND (?2 IS NULL OR p.album_id = ?2)
               AND p.content LIKE ?3
             ORDER BY p.scanned_at DESC, p.id DESC",
        )?;
        let rows = stmt.query_map(params![user_id, album_id, kw], |r| {
            Ok(ContentSearchHit {
                id: r.get(0)?,
                path: r.get(1)?,
                parent_dir: r.get(2)?,
                album_id: r.get(3)?,
                album_name: r.get(4)?,
                album_path: r.get(5)?,
                content: r.get::<_, Option<String>>(6)?.unwrap_or_default(),
                category: r.get(7)?,
                sub_category: r.get(8)?,
                label: r.get(9)?,
                confidence: r.get(10)?,
                person_ids: r
                    .get::<_, Option<String>>(11)?
                    .and_then(|s| serde_json::from_str::<Vec<String>>(&s).ok())
                    .unwrap_or_default(),
                shoot_time: r.get(12)?,
                location: r.get(13)?,
                iso: r.get(14)?,
                aperture: r.get(15)?,
                shutter_speed: r.get(16)?,
                focal_length: r.get(17)?,
            })
        })?;
        rows.collect::<Result<_, _>>().map_err(DbError::Sqlite)
    }

    // ---- FEAT-033（dev-ai002）：跨相册照片时间线 ----

    /// 跨相册照片时间线：把当前用户所有已扫描且有拍摄时间的照片按时间升序返回（空时间置底）
    ///
    /// 复用 `ContentSearchHit`（含 path / album_name / shoot_time / location / category / label），
    /// 供前端按年·月分组展示。
    pub fn list_timeline(&self, user_id: i64) -> Result<Vec<ContentSearchHit>, DbError> {
        let sql = format!(
            "{CONTENT_HIT_SELECT} WHERE p.user_id = ?1
             ORDER BY (p.shoot_time IS NULL), p.shoot_time ASC, p.id ASC"
        );
        let mut stmt = self.conn.prepare(&sql)?;
        let rows = stmt.query_map(params![user_id], map_content_search_hit)?;
        rows.collect::<Result<_, _>>().map_err(DbError::Sqlite)
    }

    // ---- FEAT-122：时间线按月分页（首包不再拉全量） ----

    /// 时间线骨架：按月聚合计数 + 首屏统计读数
    ///
    /// 为什么单独一个命令（FEAT-122）：`list_timeline` 一次返回 24,980 行 = 15 MB，
    /// 而前端首屏真正需要的只是「哪些年月、各多少张」。实测该请求让时间线首屏
    /// 2~4 s（BUG-2026-1027-003）。本命令实测 < 20 ms / 约 3 KB。
    pub fn timeline_index(&self, user_id: i64) -> Result<TimelineIndex, DbError> {
        // 月份归属表达式：空/空串拍摄时间统一归入 ''（前端渲染为「未记录」）
        const YM: &str =
            "CASE WHEN p.shoot_time IS NULL OR p.shoot_time = '' THEN '' \
             ELSE substr(p.shoot_time, 1, 7) END";

        let sql = format!(
            "SELECT {YM} AS ym, COUNT(*)
             FROM photo_content_scan p
             WHERE p.user_id = ?1
             GROUP BY ym
             ORDER BY (ym = '') ASC, ym ASC"
        );
        let mut stmt = self.conn.prepare(&sql)?;
        let rows = stmt.query_map(params![user_id], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
        })?;

        let mut months: Vec<TimelineMonthIndex> = Vec::new();
        let mut total = 0i64;
        let mut no_time = 0i64;
        for row in rows {
            let (ym, count) = row?;
            total += count;
            let (year, month) = if ym.is_empty() {
                no_time += count;
                ("未记录".to_string(), String::new())
            } else {
                // ym = "YYYY-MM"；残缺值（只有年 / 只有月）按「未记录该月」处理
                let year = ym.get(0..4).unwrap_or(&ym).to_string();
                let month = ym.get(5..7).unwrap_or("").to_string();
                (year, month)
            };
            months.push(TimelineMonthIndex {
                year,
                month,
                count,
            });
        }
        drop(stmt);

        let no_location: i64 = self
            .conn
            .query_row(
                "SELECT COUNT(*) FROM photo_content_scan
                 WHERE user_id = ?1 AND (location IS NULL OR location = '')",
                params![user_id],
                |r| r.get(0),
            )
            .unwrap_or(0);

        Ok(TimelineIndex {
            months,
            total,
            no_time,
            no_location,
        })
    }

    /// 取某一个月（"未记录" 组用 `year = "未记录"`）的一页卡片
    ///
    /// - `limit <= 0` 表示不限（内部按 -1 传给 SQLite，语义即"无上限"）
    /// - `thumb_path` 由 `photo_thumb_cache` LEFT JOIN 得到（键空间同源，
    ///   见 `thumbnail::thumb_photo_hash` 与 `content::photo_hash` 的约定）；
    ///   未生成缩略图的 67/24980 张会返回 NULL，前端走兜底命令。
    pub fn timeline_month(
        &self,
        user_id: i64,
        year: &str,
        month: &str,
        limit: i64,
        offset: i64,
    ) -> Result<Vec<TimelineCard>, DbError> {
        const BASE: &str = "SELECT p.id, p.path, p.album_id, a.name, p.shoot_time,
                    p.location, p.label, t.thumb_path
             FROM photo_content_scan p
             LEFT JOIN albums a ON a.id = p.album_id AND a.user_id = p.user_id
             LEFT JOIN photo_thumb_cache t ON t.photo_hash = p.photo_hash
             WHERE p.user_id = ?1 AND ";

        fn map_card(r: &rusqlite::Row) -> rusqlite::Result<TimelineCard> {
            Ok(TimelineCard {
                id: r.get(0)?,
                path: r.get(1)?,
                album_id: r.get(2)?,
                album_name: r.get(3)?,
                shoot_time: r.get(4)?,
                location: r.get(5)?,
                label: r.get(6)?,
                thumb_path: r.get::<_, Option<String>>(7)?,
            })
        }

        let limit = if limit <= 0 { -1 } else { limit };
        let mut out: Vec<TimelineCard> = if year.is_empty() || year == "未记录" {
            let sql = format!(
                "{BASE}(p.shoot_time IS NULL OR p.shoot_time = '') \
                 ORDER BY p.id ASC LIMIT ?2 OFFSET ?3"
            );
            let mut stmt = self.conn.prepare(&sql)?;
            let rows = stmt.query_map(params![user_id, limit, offset], map_card)?;
            rows.collect::<Result<_, _>>().map_err(DbError::Sqlite)?
        } else if month.is_empty() {
            // 该年下残缺的拍摄时间（"2024" / "2024-"）：不丢数据，单独成一组
            let sql = format!(
                "{BASE}substr(p.shoot_time, 1, 4) = ?2 AND length(p.shoot_time) < 7 \
                 ORDER BY p.id ASC LIMIT ?3 OFFSET ?4"
            );
            let mut stmt = self.conn.prepare(&sql)?;
            let rows = stmt.query_map(params![user_id, year, limit, offset], map_card)?;
            rows.collect::<Result<_, _>>().map_err(DbError::Sqlite)?
        } else {
            let sql = format!(
                "{BASE}substr(p.shoot_time, 1, 4) = ?2 AND substr(p.shoot_time, 6, 2) = ?3 \
                 ORDER BY p.id ASC LIMIT ?4 OFFSET ?5"
            );
            let mut stmt = self.conn.prepare(&sql)?;
            let rows = stmt.query_map(params![user_id, year, month, limit, offset], map_card)?;
            rows.collect::<Result<_, _>>().map_err(DbError::Sqlite)?
        };
        out.shrink_to_fit();
        Ok(out)
    }

    /// 时间线卡片行统一列清单（FEAT-201：timeline_day / timeline_recent 与
    /// timeline_month 的 BASE 同源；独立成模块级常量便于新查询复用）
    const TIMELINE_CARD_SELECT: &str = "SELECT p.id, p.path, p.album_id, a.name, p.shoot_time,
                    p.location, p.label, t.thumb_path
             FROM photo_content_scan p
             LEFT JOIN albums a ON a.id = p.album_id AND a.user_id = p.user_id
             LEFT JOIN photo_thumb_cache t ON t.photo_hash = p.photo_hash";

    /// 时间线卡片行映射（与 TIMELINE_CARD_SELECT 列序严格对应，同 timeline_month 的 map_card）
    fn map_timeline_card(r: &rusqlite::Row) -> rusqlite::Result<TimelineCard> {
        Ok(TimelineCard {
            id: r.get(0)?,
            path: r.get(1)?,
            album_id: r.get(2)?,
            album_name: r.get(3)?,
            shoot_time: r.get(4)?,
            location: r.get(5)?,
            label: r.get(6)?,
            thumb_path: r.get::<_, Option<String>>(7)?,
        })
    }

    /// FEAT-201：某拍摄日（YYYY-MM-DD）的一页照片
    ///
    /// 概览「那年今日」全页直达用：substr(shoot_time,1,10) 等值命中，
    /// 日内按拍摄时间升序（与回忆页当日浏览框 openDayBox 的排序同口径）。
    /// 排序含 id 兜底 → OFFSET 翻页不重不漏。
    pub fn timeline_day(
        &self,
        user_id: i64,
        day: &str,
        limit: i64,
        offset: i64,
    ) -> Result<Vec<TimelineCard>, DbError> {
        let sql = format!(
            "{} \
             WHERE p.user_id = ?1 AND length(p.shoot_time) >= 10 AND substr(p.shoot_time, 1, 10) = ?2 \
             ORDER BY p.shoot_time ASC, p.id ASC LIMIT ?3 OFFSET ?4",
            Self::TIMELINE_CARD_SELECT
        );
        let mut stmt = self.conn.prepare(&sql)?;
        let rows = stmt.query_map(params![user_id, day, limit, offset], Self::map_timeline_card)?;
        let out = rows.collect::<Result<Vec<_>, _>>().map_err(DbError::Sqlite)?;
        Ok(out)
    }

    /// FEAT-201：最近导入的一页照片（按入库序 p.id 倒序，与概览快照 recent 同口径）
    ///
    /// 排序键 p.id 单调 → OFFSET 翻页不重不漏；不筛拍摄时间（未扫出时间的
    /// 新导入照片也在最近导入里，与快照 recent 行为一致）。
    pub fn timeline_recent(
        &self,
        user_id: i64,
        limit: i64,
        offset: i64,
    ) -> Result<Vec<TimelineCard>, DbError> {
        let sql = format!(
            "{} \
             WHERE p.user_id = ?1 \
             ORDER BY p.id DESC LIMIT ?2 OFFSET ?3",
            Self::TIMELINE_CARD_SELECT
        );
        let mut stmt = self.conn.prepare(&sql)?;
        let rows = stmt.query_map(params![user_id, limit, offset], Self::map_timeline_card)?;
        let out = rows.collect::<Result<Vec<_>, _>>().map_err(DbError::Sqlite)?;
        Ok(out)
    }

    /// FEAT-205：某拍摄年份（YYYY）的一页照片（回忆页「年度回顾」全页直达）
    ///
    /// 该年全部**有拍摄时间**的行（含 "2024" / "2024-" 残缺值 —— 时间线页把它们
    /// 单独成组，集合页不细分，不丢数据）；年内按 shoot_time 升序、id 兜底 →
    /// OFFSET 翻页不重不漏。整年可能上万张，分页是硬要求。
    pub fn timeline_year(
        &self,
        user_id: i64,
        year: &str,
        limit: i64,
        offset: i64,
    ) -> Result<Vec<TimelineCard>, DbError> {
        let sql = format!(
            "{} \
             WHERE p.user_id = ?1 AND p.shoot_time IS NOT NULL AND length(p.shoot_time) >= 4 \
                   AND substr(p.shoot_time, 1, 4) = ?2 \
             ORDER BY p.shoot_time ASC, p.id ASC LIMIT ?3 OFFSET ?4",
            Self::TIMELINE_CARD_SELECT
        );
        let mut stmt = self.conn.prepare(&sql)?;
        let rows = stmt.query_map(params![user_id, year, limit, offset], Self::map_timeline_card)?;
        let out = rows.collect::<Result<Vec<_>, _>>().map_err(DbError::Sqlite)?;
        Ok(out)
    }

    /// FEAT-048：按大类/细类列出照片（分类浏览二级视图）
    ///
    /// - `sub_category = None` → 该大类全部照片（含细类为空的行）
    /// - 复用时间线行结构（含相册名/拍摄时间等展示字段）；多用户隔离
    pub fn list_photos_by_category(
        &self,
        user_id: i64,
        category: &str,
        sub_category: Option<&str>,
    ) -> Result<Vec<ContentSearchHit>, DbError> {
        let sql = format!(
            "{CONTENT_HIT_SELECT} WHERE p.user_id = ?1 AND p.category = ?2
                AND (?3 IS NULL OR p.sub_category = ?3)
             ORDER BY (p.shoot_time IS NULL), p.shoot_time DESC, p.id DESC"
        );
        let mut stmt = self.conn.prepare(&sql)?;
        let rows =
            stmt.query_map(params![user_id, category, sub_category], map_content_search_hit)?;
        rows.collect::<Result<_, _>>().map_err(DbError::Sqlite)
    }

    /// FEAT-048：内容分类两级聚合（大类 → 细类计数 + 各大类封面）
    ///
    /// - 行粒度 (category, sub_category)，前端聚合为大类卡片 + 细类 chips
    /// - 封面取该大类置信度最高的一张（窗口函数一次取全）
    /// - 多用户隔离
    pub fn list_content_categories(&self, user_id: i64) -> Result<Vec<CategoryGroupRow>, DbError> {
        let mut stmt = self.conn.prepare(
            "SELECT category, sub_category, COUNT(*)
             FROM photo_content_scan
             WHERE user_id = ?1 AND category IS NOT NULL AND category != ''
             GROUP BY category, sub_category
             ORDER BY COUNT(*) DESC",
        )?;
        let mut rows: Vec<(String, Option<String>, i64)> = stmt
            .query_map(params![user_id], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, Option<String>>(1)?,
                    r.get::<_, i64>(2)?,
                ))
            })?
            .collect::<Result<_, _>>()?;

        let mut cover_stmt = self.conn.prepare(
            "SELECT category, path, album_id FROM (
                 SELECT category, path, album_id,
                        ROW_NUMBER() OVER (PARTITION BY category ORDER BY confidence DESC) AS rn
                 FROM photo_content_scan
                 WHERE user_id = ?1 AND category IS NOT NULL AND category != ''
             ) WHERE rn = 1",
        )?;
        let covers: HashMap<String, (String, Option<i64>)> = cover_stmt
            .query_map(params![user_id], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    (r.get::<_, String>(1)?, r.get::<_, Option<i64>>(2)?),
                ))
            })?
            .collect::<Result<_, _>>()?;

        rows.drain(..)
            .map(|(category, sub_category, count)| {
                let (cover_path, cover_album_id) = match covers.get(&category) {
                    Some((p, aid)) => (Some(p.clone()), *aid),
                    None => (None, None),
                };
                Ok(CategoryGroupRow {
                    category,
                    sub_category,
                    count,
                    cover_path,
                    cover_album_id,
                })
            })
            .collect()
    }

    /// FEAT-049：地点聚合（geo_index 离线反查 + 回写 location 列作持久缓存）
    ///
    /// location 列历史上全空（内容扫描管线未做地名反查），本方法：
    /// 1. location 已有值 → 直接计入；
    /// 2. location 为空但 lat/lon 存在 → geo_index 离线反查省/市（万张 <1s），
    ///    计入并**事务回写 location 列**（下次调用 0 反查成本；回写失败不阻塞展示）；
    /// 3. 无 GPS / 反查未命中（境外）→ 归入「未记录地点」（location = None）。
    ///
    /// 返回按 count 降序，「未记录地点」固定排最后。多用户隔离。
    pub fn list_photo_locations(&self, user_id: i64) -> Result<Vec<LocationGroupRow>, DbError> {
        struct Row {
            photo_hash: String,
            path: String,
            album_id: Option<i64>,
            location: Option<String>,
            lat: Option<f64>,
            lon: Option<f64>,
            confidence: Option<f64>,
        }
        let mut stmt = self.conn.prepare(
            "SELECT photo_hash, path, album_id, location, lat, lon, confidence
             FROM photo_content_scan WHERE user_id = ?1",
        )?;
        let rows: Vec<Row> = stmt
            .query_map(params![user_id], |r| {
                Ok(Row {
                    photo_hash: r.get(0)?,
                    path: r.get(1)?,
                    album_id: r.get(2)?,
                    location: r.get(3)?,
                    lat: r.get(4)?,
                    lon: r.get(5)?,
                    confidence: r.get(6)?,
                })
            })?
            .collect::<Result<_, _>>()?;

        // 聚合：key = Some(地名) / None(未记录)
        // 值 = (count, best_conf, cover, cover_album, lat_sum, lon_sum, gps_count)
        //
        // FEAT-103：累加 lat/lon 是为了给前端地图算「组中心点」。
        // 用求和 + 计数而不是平均值累计（后者无法增量更新）。
        // gps_count 与 count 分开计：一个城市组里可能有部分照片没 GPS
        // （老数据只有地名），中心点只应按"有坐标的那些"平均。
        type Agg = (i64, Option<f64>, Option<String>, Option<i64>, f64, f64, i64);
        let mut agg: HashMap<Option<String>, Agg> = HashMap::new();
        let mut to_write: Vec<(String, String)> = Vec::new();
        for r in &rows {
            let mut name = r.location.clone().filter(|s| !s.trim().is_empty());
            if name.is_none() {
                if let (Some(lat), Some(lon)) = (r.lat, r.lon) {
                    if let Some(place) = crate::geo_index::find_region(lat, lon) {
                        name = Some(place.clone());
                        to_write.push((r.photo_hash.clone(), place));
                    }
                }
            }
            let e = agg.entry(name).or_insert((0, None, None, None, 0.0, 0.0, 0));
            e.0 += 1;
            if let (Some(lat), Some(lon)) = (r.lat, r.lon) {
                e.4 += lat;
                e.5 += lon;
                e.6 += 1;
            }
            let conf = r.confidence.unwrap_or(-1.0);
            if e.1.map(|c| conf > c).unwrap_or(true) {
                e.1 = Some(conf);
                e.2 = Some(r.path.clone());
                e.3 = r.album_id;
            }
        }

        // 回写 location（事务；单行失败忽略，下次再补）
        if !to_write.is_empty() {
            if let Ok(tx) = self.conn.unchecked_transaction() {
                for (hash, place) in &to_write {
                    let _ = tx.execute(
                        "UPDATE photo_content_scan SET location = ?1 WHERE photo_hash = ?2",
                        params![place, hash],
                    );
                }
                let _ = tx.commit();
            }
        }

        let mut named: Vec<LocationGroupRow> = Vec::new();
        let mut unknown: Option<LocationGroupRow> = None;
        for (name, (count, _conf, cover, album, lat_sum, lon_sum, gps_count)) in agg {
            // 中心点只在有坐标时给出；否则保持 None，前端据此不在地图上打点
            let (lat, lon) = if gps_count > 0 {
                (Some(lat_sum / gps_count as f64), Some(lon_sum / gps_count as f64))
            } else {
                (None, None)
            };
            let row = LocationGroupRow {
                location: name,
                count,
                cover_path: cover,
                cover_album_id: album,
                lat,
                lon,
            };
            match row.location {
                Some(_) => named.push(row),
                None => unknown = Some(row),
            }
        }
        named.sort_by(|a, b| b.count.cmp(&a.count));
        if let Some(u) = unknown {
            named.push(u);
        }
        Ok(named)
    }

    /// FEAT-049：按地点列出照片（地点浏览二级视图）
    ///
    /// `location = None` → 「未记录地点」组（location 列为空的全部照片）。
    ///
    /// 分页（FEAT-204）：`offset` + `limit` 翻页（首屏 300 / 步进 150），
    /// 与 list_category_photos / get_person_photos 同口径。
    /// 排序末位 `p.id DESC` 稳定兜底 → OFFSET 语义正确（不重不漏）。
    pub fn list_photos_by_location(
        &self,
        user_id: i64,
        location: Option<&str>,
        limit: i64,
        offset: i64,
    ) -> Result<Vec<ContentSearchHit>, DbError> {
        let sql = match location {
            Some(_) => format!(
                "{CONTENT_HIT_SELECT} WHERE p.user_id = ?1 AND p.location = ?2
                 ORDER BY (p.shoot_time IS NULL), p.shoot_time DESC, p.id DESC
                 LIMIT ?3 OFFSET ?4"
            ),
            None => format!(
                "{CONTENT_HIT_SELECT} WHERE p.user_id = ?1
                    AND (p.location IS NULL OR p.location = '')
                 ORDER BY (p.shoot_time IS NULL), p.shoot_time DESC, p.id DESC
                 LIMIT ?2 OFFSET ?3"
            ),
        };
        let mut stmt = self.conn.prepare(&sql)?;
        let mut pv: Vec<Box<dyn rusqlite::ToSql>> = vec![Box::new(user_id)];
        if let Some(loc) = location {
            pv.push(Box::new(loc.to_string()));
        }
        pv.push(Box::new(limit.max(0)));
        pv.push(Box::new(offset.max(0)));
        let params_ref: Vec<&dyn rusqlite::ToSql> = pv.iter().map(|b| b.as_ref()).collect();
        let rows = stmt.query_map(params_ref.as_slice(), map_content_search_hit)?;
        rows.collect::<Result<_, _>>().map_err(DbError::Sqlite)
    }

    /// FEAT-036：批量统计每个相册的已入库照片数。
    ///
    /// 返回 `HashMap<album_id, count>`。用于：
    /// 1. 给相册卡片标记「是否已入库」（count > 0）；
    /// 2. 智慧相册 Hero 聚合「已入库相册数」。
    /// 多用户隔离：仅统计当前用户的相册。
    /// FEAT-036：统计各相册已入库照片数（按相册目录子树前缀匹配，BUG-2026-0909-001 修复）
    ///
    /// 语义：照片文件位于相册目录（含子目录）下且在 photo_content_scan 有行 → 计数，
    /// 不论该行的 album_id 归属哪个相册。
    ///
    /// 为什么不用 album_id 分组统计：父子相册共享同一批照片（父目录递归包含子目录），
    /// 每张照片在表中只有一行、album_id 只有一个归属，谁最后重扫这批照片行就归谁 ——
    /// 「先扫父相册再扫子相册」后父相册计数骤减，UI 表现为「之前入库的照片变未入库」。
    /// 目录前缀统计与 photo_count（递归文件数）口径一致，父子相册各自都显示完整覆盖。
    ///
    /// 实现：单查询取当前用户全部已入库路径，Rust 侧前缀匹配（避免逐相册 LIKE N+1）。
    pub fn count_scanned_by_prefix(
        &self,
        user_id: i64,
        album_paths: &[(i64, String)],
    ) -> Result<HashMap<i64, i64>, DbError> {
        let mut stmt = self
            .conn
            .prepare("SELECT path FROM photo_content_scan WHERE user_id = ?1")?;
        let rows = stmt.query_map(params![user_id], |r| r.get::<_, String>(0))?;
        let mut paths: Vec<String> = Vec::new();
        for r in rows {
            paths.push(r?);
        }
        // 前缀规范化：确保以分隔符结尾，避免「川西合集」误匹配「川西合集备份」
        let prefixes: Vec<(i64, String)> = album_paths
            .iter()
            .map(|(id, p)| {
                let trimmed = p.trim_end_matches(['\\', '/']);
                let sep = if p.contains('/') { '/' } else { '\\' };
                (*id, format!("{trimmed}{sep}"))
            })
            .collect();
        let mut map = HashMap::new();
        for (id, prefix) in &prefixes {
            let cnt = paths.iter().filter(|p| p.starts_with(prefix.as_str())).count() as i64;
            map.insert(*id, cnt);
        }
        Ok(map)
    }

    /// 全库入库读数（**按路径去重**）
    ///
    /// 页面汇总口径：`paths`。每册徽标仍用 `count_scanned_by_prefix`（那里
    /// 语义是「这册覆盖了多少」，父子相册各显示完整覆盖是对的），但页头汇总
    /// 不能把每册的数加起来 —— 同一张照片会被多个相册各算一次。
    ///
    /// `duplicate_rows > 0` 说明表里还留着「同一路径多行」的历史冗余
    /// （行主键是 路径+大小+mtime 的哈希，路径写法或 mtime 一变就是新行），
    /// 前端据此提示可清理；清理走 [`Self::prune_duplicate_scan_rows`]。
    pub fn scan_library_totals(&self, user_id: i64) -> Result<ScanLibraryTotals, DbError> {
        let (rows, paths): (i64, i64) = self.conn.query_row(
            "SELECT COUNT(*), COUNT(DISTINCT path) FROM photo_content_scan WHERE user_id = ?1",
            params![user_id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        Ok(ScanLibraryTotals { rows, paths, duplicate_rows: (rows - paths).max(0) })
    }

    /// 清理「同一路径被记了多行」的历史冗余（每路径保留最新一行）
    ///
    /// 只删扫描记录及其派生数据，**不碰磁盘上的照片**：
    /// - `photo_content_scan`：多余行（`rowid` 非该路径最大者）
    /// - `photo_embeddings` / `photo_text_embeddings`：被删行的向量（按 photo_hash）
    /// - `photo_category_hits`：被删行的分类命中（按 photo_hash）
    /// - `photo_thumb_cache`：被删行的缩略图缓存行（按 photo_hash；文件由既有缓存清理逻辑兜底）
    ///
    /// 保留「最新一行」而不是「任意一行」：新行才带最近一次扫描的 EXIF/AI 结果。
    /// 返回清理掉的多余行数。
    pub fn prune_duplicate_scan_rows(&self, user_id: i64) -> Result<usize, DbError> {
        // 先取待删行（同一 path 只留 rowid 最大的一行）
        let stale: Vec<(i64, String)> = {
            let mut stmt = self.conn.prepare(
                "SELECT rowid, photo_hash FROM photo_content_scan
                 WHERE user_id = ?1 AND rowid NOT IN (
                     SELECT MAX(rowid) FROM photo_content_scan WHERE user_id = ?1 GROUP BY path
                 )",
            )?;
            let rows = stmt.query_map(params![user_id], |r| {
                Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?))
            })?;
            rows.collect::<Result<Vec<_>, _>>()?
        };
        if stale.is_empty() {
            return Ok(0);
        }
        let tx = self.conn.unchecked_transaction()?;
        for (rowid, hash) in &stale {
            tx.execute("DELETE FROM photo_content_scan WHERE rowid = ?1", params![rowid])?;
            tx.execute("DELETE FROM photo_embeddings WHERE photo_hash = ?1", params![hash])?;
            tx.execute("DELETE FROM photo_text_embeddings WHERE photo_hash = ?1", params![hash])?;
            tx.execute("DELETE FROM photo_category_hits WHERE photo_hash = ?1", params![hash])?;
            tx.execute("DELETE FROM photo_thumb_cache WHERE photo_hash = ?1", params![hash])?;
        }
        tx.commit()?;
        Ok(stale.len())
    }

    /// 按 path 读取单张照片已扫描的内容（FEAT-D）
    ///
    /// 大图查看器在打开原图时调用：若 photo_content_scan 中已有该 path 的记录，
    /// 直接返回 AlbumContentRow；若无则返回 None（让上层调 ensure_photo_scanned 触发扫描）。
    /// 多用户隔离：限定 `user_id`。
    /// FEAT-050：设置用户标签（整体覆盖式保存）
    ///
    /// 规范化：去空白、去重、过滤空值，上限 20 个、单个 30 字；存 JSON 数组。
    pub fn set_photo_tags(
        &self,
        user_id: i64,
        path: &str,
        tags: &[String],
    ) -> Result<Vec<String>, DbError> {
        let mut clean: Vec<String> = Vec::new();
        for t in tags {
            let t = t.trim();
            if t.is_empty() || t.chars().count() > 30 {
                continue;
            }
            if !clean.iter().any(|x| x == t) {
                clean.push(t.to_string());
            }
        }
        clean.truncate(20);
        let json = serde_json::to_string(&clean).map_err(|e| DbError::Other(format!("序列化标签失败: {e}")))?;
        self.conn
            .execute(
                "UPDATE photo_content_scan SET user_tags = ?1 WHERE path = ?2 AND user_id = ?3",
                params![json, path, user_id],
            )
            .map_err(DbError::Sqlite)?;
        Ok(clean)
    }

    /// FEAT-067：读出全部已扫描照片的描述素材（按 user_id 隔离）
    ///
    /// 只取描述需要的 6 列，避免把整表 JSON/BLOB 拉进内存。
    pub fn load_desc_sources(&self, user_id: i64) -> Result<Vec<DescSourceRow>, DbError> {
        let mut stmt = self.conn.prepare(
            "SELECT photo_hash, shoot_time, location, content, user_tags, person_ids
             FROM photo_content_scan WHERE user_id = ?1",
        )?;
        let rows = stmt.query_map(params![user_id], |r| {
            Ok(DescSourceRow {
                photo_hash: r.get(0)?,
                shoot_time: r.get(1)?,
                location: r.get(2)?,
                content: r.get(3)?,
                user_tags: r.get(4)?,
                person_ids: r.get(5)?,
            })
        })?;
        rows.collect::<Result<_, _>>().map_err(DbError::Sqlite)
    }

    /// FEAT-050：读取单张照片的用户标签（预览组件自包含拉取用）
    ///
    /// 评分不在本方法内：已有 photo_ratings 表与 get_photo_ratings 命令，前端复用。
    pub fn get_photo_tags(&self, user_id: i64, path: &str) -> Result<Vec<String>, DbError> {
        let mut stmt = self.conn.prepare(
            "SELECT user_tags FROM photo_content_scan WHERE path = ?1 AND user_id = ?2",
        )?;
        let mut rows = stmt.query_map(params![path, user_id], |r| {
            Ok(r.get::<_, Option<String>>(0)?
                .and_then(|s| serde_json::from_str::<Vec<String>>(&s).ok())
                .unwrap_or_default())
        })?;
        match rows.next() {
            Some(r) => r.map_err(DbError::Sqlite),
            None => Ok(Vec::new()),
        }
    }

    /// FEAT-260：手动修改单张照片的地点（大图查看器行内编辑，写入 photo_content_scan.location）
    ///
    /// - `location` 去首尾空白后为空 = 清除地点（写 NULL + 清手动标记，与「未记录地点」组语义一致）；
    /// - 非空时先用 `geo_index::normalize_place` 归一化成官方口径「省 · 市」（识别不了保留原文），
    ///   并置 `location_manual = 1`：后续 EXIF 补全 / 重扫的 upsert 不再覆盖用户手填值；
    /// - 能匹配到行政区时把 lat/lon 写为区域代表点（覆盖已有坐标，支持改到另一省市），
    ///   让地点地图能落点；识别不了则保留原坐标；
    /// - 与 `set_photo_tags` 同一范式：按 `path + user_id` 定位，不影响其它列。
    pub fn set_photo_location(
        &self,
        user_id: i64,
        path: &str,
        location: &str,
    ) -> Result<PhotoLocationUpdate, DbError> {
        let raw = location.trim();
        if raw.is_empty() {
            let n = self
                .conn
                .execute(
                    "UPDATE photo_content_scan SET location = NULL, location_manual = 0
                     WHERE path = ?1 AND user_id = ?2",
                    params![path, user_id],
                )
                .map_err(DbError::Sqlite)?;
            if n == 0 {
                return Err(DbError::Other(format!("未找到照片的扫描记录: {path}")));
            }
            // 清除地点不清 GPS（原坐标仍可用于地图入口）
            let (lat, lon) = self.photo_coords(path, user_id)?;
            return Ok(PhotoLocationUpdate { location: None, lat, lon });
        }

        // 归一化省/市口径（兼容「四川达州」「四川/达州」「成都」等各种写法）
        let (canonical, center) = resolve_place(raw);
        let (lat, lon) = match center {
            Some((lat, lon)) => (Some(lat), Some(lon)),
            None => self.photo_coords(path, user_id)?,
        };
        let n = self
            .conn
            .execute(
                "UPDATE photo_content_scan
                    SET location = ?1, location_manual = 1, lat = ?2, lon = ?3
                  WHERE path = ?4 AND user_id = ?5",
                params![canonical, lat, lon, path, user_id],
            )
            .map_err(DbError::Sqlite)?;
        if n == 0 {
            return Err(DbError::Other(format!("未找到照片的扫描记录: {path}")));
        }
        Ok(PhotoLocationUpdate { location: Some(canonical), lat, lon })
    }

    /// 读单张照片的 GPS 坐标（仅 path + user_id，按最新行）
    fn photo_coords(&self, path: &str, user_id: i64) -> Result<(Option<f64>, Option<f64>), DbError> {
        self.conn
            .query_row(
                "SELECT lat, lon FROM photo_content_scan
                 WHERE path = ?1 AND user_id = ?2 ORDER BY id DESC LIMIT 1",
                params![path, user_id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .map_err(DbError::Sqlite)
    }

    /// FEAT-280：批量设置照片地点（多选入口）
    ///
    /// - `location` 为空 → 报错（批量清地点误操作风险大，单张清除走 set_photo_location）；
    /// - `only_empty = true` → 只对当前无地点的行生效，已有地点的计入 `skipped`；
    /// - 路径在 photo_content_scan 里没有行 → 计入 `missing`（未入库照片等补全入库后再设）；
    /// - 与 set_photo_location 同一口径：归一化「省 · 市」+ 区域代表坐标 + location_manual=1。
    pub fn batch_set_photo_location(
        &self,
        user_id: i64,
        paths: &[String],
        location: &str,
        only_empty: bool,
    ) -> Result<PhotoLocationBatchOutcome, DbError> {
        let raw = location.trim();
        if raw.is_empty() {
            return Err(DbError::Other("地点不能为空".into()));
        }
        let (canonical, center) = resolve_place(raw);
        let center_lat = center.map(|c| c.0);
        let center_lon = center.map(|c| c.1);
        let tx = self.conn.unchecked_transaction()?;
        let mut updated = 0usize;
        let mut skipped = 0usize;
        let mut missing = 0usize;
        {
            let mut q = tx.prepare(
                "SELECT location FROM photo_content_scan WHERE user_id = ?1 AND path = ?2 LIMIT 1",
            )?;
            let mut upd = tx.prepare(
                "UPDATE photo_content_scan
                    SET location = ?1, location_manual = 1,
                        lat = COALESCE(?2, lat), lon = COALESCE(?3, lon)
                  WHERE user_id = ?4 AND path = ?5",
            )?;
            for path in paths {
                let cur = q
                    .query_row(params![user_id, path], |r| r.get::<_, Option<String>>(0))
                    .map(Some)
                    .or_else(|e| match e {
                        rusqlite::Error::QueryReturnedNoRows => Ok(None),
                        other => Err(other),
                    })
                    .map_err(DbError::Sqlite)?;
                let Some(cur_loc) = cur else {
                    missing += 1;
                    continue;
                };
                let has_loc = cur_loc
                    .as_deref()
                    .map(str::trim)
                    .map(|s| !s.is_empty())
                    .unwrap_or(false);
                if only_empty && has_loc {
                    skipped += 1;
                    continue;
                }
                upd.execute(params![canonical.as_str(), center_lat, center_lon, user_id, path])
                    .map_err(DbError::Sqlite)?;
                updated += 1;
            }
        }
        tx.commit().map_err(DbError::Sqlite)?;
        Ok(PhotoLocationBatchOutcome {
            updated,
            skipped,
            missing,
            location: Some(canonical),
        })
    }

    /// FEAT-280：相册绑定地点 → 把相册内「无地点」的照片绑定为相册地点
    ///
    /// 只处理 photo_content_scan 里归属该相册（album_id）的行；已有地点的照片保留不动。
    /// `location` 同样归一化为「省 · 市」并回写区域代表坐标，使这些照片能在地点地图上落点。
    pub fn apply_album_location_to_photos(
        &self,
        user_id: i64,
        album_id: i64,
        location: &str,
    ) -> Result<PhotoLocationBatchOutcome, DbError> {
        let raw = location.trim();
        if raw.is_empty() {
            return Err(DbError::Other("相册未绑定地点".into()));
        }
        let (canonical, center) = resolve_place(raw);
        let center_lat = center.map(|c| c.0);
        let center_lon = center.map(|c| c.1);
        let tx = self.conn.unchecked_transaction()?;
        // 先统计「已有地点」的跳过数（UPDATE 之后 c 也有地点了，不能放在后面查）
        let skipped: i64 = tx
            .query_row(
                "SELECT COUNT(*) FROM photo_content_scan
                  WHERE user_id = ?1 AND album_id = ?2
                    AND location IS NOT NULL AND TRIM(location) != ''",
                params![user_id, album_id],
                |r| r.get(0),
            )
            .map_err(DbError::Sqlite)?;
        let updated = tx
            .execute(
                "UPDATE photo_content_scan
                    SET location = ?1, location_manual = 1,
                        lat = COALESCE(?2, lat), lon = COALESCE(?3, lon)
                  WHERE user_id = ?4 AND album_id = ?5
                    AND (location IS NULL OR TRIM(location) = '')",
                params![canonical.as_str(), center_lat, center_lon, user_id, album_id],
            )
            .map_err(DbError::Sqlite)?;
        tx.commit().map_err(DbError::Sqlite)?;
        Ok(PhotoLocationBatchOutcome {
            updated,
            skipped: skipped as usize,
            missing: 0,
            location: Some(canonical),
        })
    }

    /// 按路径查单张照片的扫描记录（FEAT-095：信息页「拍摄时间 / 地点」兜底数据源）
    pub fn get_photo_content_by_path(
        &self,
        path: &str,
        user_id: i64,
    ) -> Result<Option<AlbumContentRow>, DbError> {
        let sql = format!(
            "SELECT {} FROM photo_content_scan p
             LEFT JOIN albums a ON a.id = p.album_id AND a.user_id = p.user_id
             WHERE p.user_id = ?1 AND p.path = ?2
             LIMIT 1",
            ALBUM_CONTENT_COLS
        );
        let mut stmt = self.conn.prepare(&sql).map_err(DbError::Sqlite)?;
        let mut rows = stmt
            .query_map(params![user_id, path], map_album_content_row)
            .map_err(DbError::Sqlite)?;
        match rows.next() {
            Some(row) => Ok(Some(row.map_err(DbError::Sqlite)?)),
            None => Ok(None),
        }
    }

    /// FEAT-095：按一批路径读扫描记录（归档 / 隐藏虚拟相册的数据源）
    ///
    /// 归档 / 隐藏相册里的照片 `album_id` 仍指向原相册，因此不能走
    /// `read_album_content` 的 `WHERE album_id = ?`。这里改为按 `path IN (...)` 读，
    /// 分批（每批 500）规避 SQLite 变量上限 999。
    pub fn read_content_by_paths(
        &self,
        user_id: i64,
        paths: &[String],
    ) -> Result<Vec<AlbumContentRow>, DbError> {
        if paths.is_empty() {
            return Ok(Vec::new());
        }
        let sql = format!(
            "SELECT {} FROM photo_content_scan p
             LEFT JOIN albums a ON a.id = p.album_id AND a.user_id = p.user_id
             WHERE p.user_id = ? AND p.path IN ({})",
            ALBUM_CONTENT_COLS,
            vec!["?"; 500].join(",")
        );
        let mut out: Vec<AlbumContentRow> = Vec::with_capacity(paths.len());
        for chunk in paths.chunks(500) {
            let mut params: Vec<Box<dyn rusqlite::ToSql>> = Vec::with_capacity(chunk.len() + 1);
            params.push(Box::new(user_id));
            for p in chunk {
                params.push(Box::new(p.clone()));
            }
            let refs: Vec<&dyn rusqlite::ToSql> = params.iter().map(|b| b.as_ref()).collect();
            let mut stmt = self.conn.prepare(&sql).map_err(DbError::Sqlite)?;
            let rows = stmt
                .query_map(refs.as_slice(), map_album_content_row)
                .map_err(DbError::Sqlite)?;
            for row in rows {
                out.push(row.map_err(DbError::Sqlite)?);
            }
        }
        Ok(out)
    }

    // ---- FEAT-026：统一读表 + 条件搜索（数值 EXIF + 影调）----

    /// 单相册内容读表（分页）：把该相册已扫描的全部记录读出
    ///
    /// 返回 `(rows, total)`：`rows` 为当前页数据（`page_size` 条），`total` 为总条数。
    pub fn read_album_content(
        &self,
        album_id: i64,
        user_id: i64,
        page: i64,
        page_size: i64,
    ) -> Result<(Vec<AlbumContentRow>, i64), DbError> {
        let total: i64 = self.conn.query_row(
            "SELECT COUNT(*) FROM photo_content_scan WHERE user_id = ?1 AND album_id = ?2",
            params![user_id, album_id],
            |r| r.get(0),
        )?;
        let offset = (page - 1) * page_size;
        let sql = format!(
            "SELECT {} FROM photo_content_scan p
             LEFT JOIN albums a ON a.id = p.album_id AND a.user_id = p.user_id
             WHERE p.user_id = ?1 AND p.album_id = ?2
             ORDER BY p.scanned_at DESC, p.path ASC
             LIMIT ?3 OFFSET ?4",
            ALBUM_CONTENT_COLS
        );
        let mut stmt = self.conn.prepare(&sql).map_err(DbError::Sqlite)?;
        let rows = stmt
            .query_map(
                params![user_id, album_id, page_size, offset],
                map_album_content_row,
            )
            .map_err(DbError::Sqlite)?;
        Ok((
            rows.collect::<Result<_, _>>().map_err(DbError::Sqlite)?,
            total,
        ))
    }

    // ---- FEAT-034（dev-ai002）：智能搜索（半自然语言解析 + 多维筛选）----

    /// 跨相册智能搜索：`keyword` 宽匹配 + 可选结构化筛选
    ///
    /// 命中字段：聚合内容 / 地点 / 标签 / 子类 / 相册名 / 文件名
    /// 可选筛选：时间区间 / 地点 / 大类 / 标签 / 人物标号 / 影调
    /// 返回 `Vec<AlbumContentRow>`（统一字段），按拍摄时间降序。
    #[allow(clippy::too_many_arguments)]
    pub fn smart_search(
        &self,
        user_id: i64,
        keyword: &str,
        date_from: Option<&str>,
        date_to: Option<&str>,
        location: Option<&str>,
        category: Option<&str>,
        label: Option<&str>,
        person_id: Option<&str>,
        tone_type: Option<&str>,
    ) -> Result<Vec<SmartHit>, DbError> {
        let mut sql = String::from(
            "SELECT p.id, p.path, p.album_id, a.name, p.category, p.sub_category, p.label,
                    p.location, p.shoot_time, p.tone_type, p.person_ids
             FROM photo_content_scan p
             LEFT JOIN albums a ON a.id = p.album_id AND a.user_id = p.user_id
             WHERE p.user_id = ?1",
        );
        let mut binds: Vec<rusqlite::types::Value> = vec![rusqlite::types::Value::Integer(user_id)];
        let mut n = 2usize;

        let kw = keyword.trim();
        if !kw.is_empty() {
            let like = format!("%{kw}%");
            // `user_tags` 必须进关键词命中集（「标签搜索」）：用户自己打的标签存在
            // `photo_content_scan.user_tags`（JSON 数组文本）里，而 AI 的 `label`
            // 是另一列 —— 旧 SQL 只查后者，于是在大图里打的标签永远搜不到。
            sql.push_str(&format!(
                " AND (p.content LIKE ?{n} OR p.location LIKE ?{n} OR p.label LIKE ?{n} OR p.sub_category LIKE ?{n} OR p.user_tags LIKE ?{n} OR a.name LIKE ?{n} OR p.path LIKE ?{n})"
            ));
            binds.push(rusqlite::types::Value::Text(like));
            n += 1;
        }
        if let Some(df) = date_from {
            if !df.trim().is_empty() {
                sql.push_str(&format!(" AND p.shoot_time >= ?{n}"));
                binds.push(rusqlite::types::Value::Text(df.trim().to_string()));
                n += 1;
            }
        }
        if let Some(dt) = date_to {
            if !dt.trim().is_empty() {
                let end = format!("{} 23:59:59", dt.trim());
                sql.push_str(&format!(" AND p.shoot_time <= ?{n}"));
                binds.push(rusqlite::types::Value::Text(end));
                n += 1;
            }
        }
        if let Some(loc) = location {
            if !loc.trim().is_empty() {
                let like = format!("%{}%", loc.trim());
                sql.push_str(&format!(" AND p.location LIKE ?{n}"));
                binds.push(rusqlite::types::Value::Text(like));
                n += 1;
            }
        }
        if let Some(cat) = category {
            if !cat.trim().is_empty() {
                sql.push_str(&format!(" AND p.category = ?{n}"));
                binds.push(rusqlite::types::Value::Text(cat.trim().to_string()));
                n += 1;
            }
        }
        if let Some(lb) = label {
            if !lb.trim().is_empty() {
                let like = format!("%{}%", lb.trim());
                sql.push_str(&format!(" AND p.label LIKE ?{n}"));
                binds.push(rusqlite::types::Value::Text(like));
                n += 1;
            }
        }
        if let Some(pid) = person_id {
            if !pid.trim().is_empty() {
                let like = format!("%{}%", pid.trim());
                sql.push_str(&format!(" AND p.person_ids LIKE ?{n}"));
                binds.push(rusqlite::types::Value::Text(like));
                n += 1;
            }
        }
        if let Some(tone) = tone_type {
            if !tone.trim().is_empty() {
                sql.push_str(&format!(" AND p.tone_type = ?{n}"));
                binds.push(rusqlite::types::Value::Text(tone.trim().to_string()));
            }
        }
        sql.push_str(" ORDER BY (p.shoot_time IS NULL), p.shoot_time DESC, p.id DESC");

        let mut stmt = self.conn.prepare(&sql)?;
        let rows = stmt.query_map(rusqlite::params_from_iter(binds.iter()), |r| {
            Ok(SmartHit {
                id: r.get(0)?,
                path: r.get(1)?,
                album_id: r.get(2)?,
                album_name: r.get(3)?,
                category: r.get(4)?,
                sub_category: r.get(5)?,
                label: r.get(6)?,
                location: r.get(7)?,
                shoot_time: r.get(8)?,
                tone_type: r.get(9)?,
                person_ids: r.get::<_, Option<String>>(10)?.and_then(|s| serde_json::from_str(&s).ok()).unwrap_or_default(),
                semantic_score: None,
                semantic_rel: None,
                semantic_lane: None,
            })
        })?;
        rows.collect::<Result<_, _>>().map_err(DbError::Sqlite)
    }

    /// FEAT-SEM：按 photo_hash 批量取展示字段（语义召回 → SmartHit），**带 hash 返回**
    ///
    /// 数据源两路合并，扫描行优先：
    /// - `photo_content_scan`（有 category/label/人物等完整字段）
    /// - `photo_thumb_cache` 兑底（未跑 AI 扫描的照片也有缩略图/向量，仅 path/相册名）
    ///
    /// FEAT-154：返回 `(photo_hash, SmartHit)` 而不是裸 `SmartHit`。
    /// 调用方要把两路（图像塔 / 文本塔）的排名结果合并成一次回表，
    /// 而 `SmartHit` 本身不带 photo_hash，只按位置 zip 会在「部分 hash 查不到」时错位。
    pub fn lookup_hits_keyed(
        &self,
        user_id: i64,
        hashes: &[String],
    ) -> Result<Vec<(String, SmartHit)>, DbError> {
        if hashes.is_empty() {
            return Ok(Vec::new());
        }
        let mut map: std::collections::HashMap<String, SmartHit> = std::collections::HashMap::new();
        let mut query = |sel_scan: bool| -> Result<(), DbError> {
            // 分片 ≤500 避免 SQL 变量数上限
            for chunk in hashes.chunks(500) {
                let placeholders = std::iter::repeat("?")
                    .take(chunk.len())
                    .collect::<Vec<_>>()
                    .join(",");
                let sql = if sel_scan {
                    format!(
                        "SELECT p.photo_hash, p.id, p.path, p.album_id, a.name, p.category, p.sub_category, p.label, p.location, p.shoot_time, p.tone_type, p.person_ids \
                         FROM photo_content_scan p LEFT JOIN albums a ON a.id = p.album_id AND a.user_id = p.user_id \
                         WHERE p.user_id = ? AND p.photo_hash IN ({placeholders})"
                    )
                } else {
                    format!(
                        "SELECT t.photo_hash, t.rowid, t.source_path, t.album_id, a.name, NULL, NULL, NULL, NULL, NULL, NULL, NULL \
                         FROM photo_thumb_cache t LEFT JOIN albums a ON a.id = t.album_id \
                         WHERE t.user_id = ? AND t.photo_hash IN ({placeholders})"
                    )
                };
                let mut stmt = self.conn.prepare(&sql)?;
                let mut params_vec: Vec<&dyn rusqlite::ToSql> = vec![&user_id];
                for h in chunk {
                    params_vec.push(h);
                }
                let rows = stmt.query_map(params_vec.as_slice(), |r| {
                    let hash: String = r.get(0)?;
                    let person_ids: Option<String> = r.get(11)?;
                    Ok((hash, SmartHit {
                        id: r.get(1)?,
                        path: r.get(2)?,
                        album_id: r.get(3)?,
                        album_name: r.get(4)?,
                        category: r.get(5)?,
                        sub_category: r.get(6)?,
                        label: r.get(7)?,
                        location: r.get(8)?,
                        shoot_time: r.get(9)?,
                        tone_type: r.get(10)?,
                        person_ids: person_ids
                            .and_then(|s| serde_json::from_str(&s).ok())
                            .unwrap_or_default(),
                        semantic_score: None,
                        semantic_rel: None,
                        semantic_lane: None,
                    }))
                })?;
                for row in rows {
                    let (hash, hit) = row?;
                    map.entry(hash).or_insert(hit);
                }
            }
            Ok(())
        };
        query(true)?;
        query(false)?;
        Ok(hashes
            .iter()
            .filter_map(|h| map.get(h).cloned().map(|hit| (h.clone(), hit)))
            .collect())
    }

    /// 按 photo_hash 批量取展示字段（只要 Hit，丢掉 hash）—— 既有调用方兼容壳
    pub fn lookup_hits_by_hashes(
        &self,
        user_id: i64,
        hashes: &[String],
    ) -> Result<Vec<SmartHit>, DbError> {
        Ok(self
            .lookup_hits_keyed(user_id, hashes)?
            .into_iter()
            .map(|(_, h)| h)
            .collect())
    }

    /// 带过滤条件的单相册内容搜索（FEAT-026）
    ///
    /// - `keyword`：空串 → 不启用关键词过滤
    /// - `filters`：数值范围 + 影调类型过滤（未设置即不限）
    pub fn search_photo_content_with_filters(
        &self,
        keyword: &str,
        user_id: i64,
        album_id: Option<i64>,
        filters: &ContentFilters,
    ) -> Result<Vec<AlbumContentRow>, DbError> {
        let kw = if keyword.trim().is_empty() {
            None
        } else {
            Some(format!("%{}%", keyword.trim()))
        };
        let sql = format!(
            "SELECT {} FROM photo_content_scan p
             LEFT JOIN albums a ON a.id = p.album_id AND a.user_id = p.user_id
             WHERE p.user_id = ?1
               AND (?2 IS NULL OR p.album_id = ?2)
               AND (?3 IS NULL OR p.content LIKE ?3)
               AND (?4 IS NULL OR p.iso_num >= ?4)
               AND (?5 IS NULL OR p.iso_num <= ?5)
               AND (?6 IS NULL OR p.shutter_num >= ?6)
               AND (?7 IS NULL OR p.shutter_num <= ?7)
               AND (?8 IS NULL OR p.aperture_num >= ?8)
               AND (?9 IS NULL OR p.aperture_num <= ?9)
               AND (?10 IS NULL OR p.focal_num >= ?10)
               AND (?11 IS NULL OR p.focal_num <= ?11)
               AND (?12 IS NULL OR p.tone_type = ?12)
             ORDER BY p.scanned_at DESC, p.path ASC",
            ALBUM_CONTENT_COLS
        );
        let mut stmt = self.conn.prepare(&sql).map_err(DbError::Sqlite)?;
        let tone_filter = filters.tone_type.clone();
        let rows = stmt
            .query_map(
                params![
                    user_id,
                    album_id,
                    kw,
                    filters.iso_min,
                    filters.iso_max,
                    filters.shutter_min,
                    filters.shutter_max,
                    filters.aperture_min,
                    filters.aperture_max,
                    filters.focal_min,
                    filters.focal_max,
                    tone_filter.as_deref(),
                ],
                map_album_content_row,
            )
            .map_err(DbError::Sqlite)?;
        rows.collect::<Result<_, _>>().map_err(DbError::Sqlite)
    }

    /// 删除某个相册的全部内容扫描记录（删除相册时级联调用）
    /// FEAT-050：批量查询照片归属相册（path → album_id；无记录/无归属为 None）
    pub fn album_ids_by_paths(
        &self,
        paths: &[String],
    ) -> Result<HashMap<String, Option<i64>>, DbError> {
        let mut out = HashMap::new();
        for chunk in paths.chunks(500) {
            let placeholders = std::iter::repeat("?")
                .take(chunk.len())
                .collect::<Vec<_>>()
                .join(",");
            let sql = format!(
                "SELECT path, album_id FROM photo_content_scan WHERE path IN ({placeholders})"
            );
            let params_vec: Vec<&dyn rusqlite::ToSql> =
                chunk.iter().map(|p| p as &dyn rusqlite::ToSql).collect();
            let mut stmt = self.conn.prepare(&sql)?;
            let rows = stmt.query_map(params_vec.as_slice(), |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, Option<i64>>(1)?))
            })?;
            for r in rows {
                let (path, album_id) = r?;
                out.insert(path, album_id);
            }
        }
        Ok(out)
    }

    /// FEAT-237：源路径 → 缓存缩略图路径（废片影调腿用它代替解原图）。
    ///
    /// 为什么不在旧接口上改：`list_thumb_paths_by_sources` 只回 thumb_path，丢掉
    /// 了「哪张对哪张」的对应关系 —— 而影调腿必须把结果对回原路径才能落库。
    /// 不存在的路径不会出现在 map 里（调用方退回解原图）。
    pub fn thumb_paths_by_sources(
        &self,
        paths: &[String],
    ) -> Result<std::collections::HashMap<String, String>, DbError> {
        let mut out = std::collections::HashMap::new();
        for chunk in paths.chunks(500) {
            let placeholders = std::iter::repeat("?")
                .take(chunk.len())
                .collect::<Vec<_>>()
                .join(",");
            let sql = format!(
                "SELECT source_path, thumb_path FROM photo_thumb_cache \
                 WHERE source_path IN ({placeholders})"
            );
            let params_vec: Vec<&dyn rusqlite::ToSql> =
                chunk.iter().map(|p| p as &dyn rusqlite::ToSql).collect();
            let mut stmt = self.conn.prepare(&sql)?;
            let rows = stmt.query_map(params_vec.as_slice(), |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
            })?;
            for r in rows {
                let (src, thumb) = r?;
                out.insert(src, thumb);
            }
        }
        Ok(out)
    }

    /// FEAT-050：按源路径查 photo_thumb_cache 表内记录的缩略图文件路径
    pub fn list_thumb_paths_by_sources(&self, paths: &[String]) -> Result<Vec<String>, DbError> {
        let mut out = Vec::new();
        for chunk in paths.chunks(500) {
            let placeholders = std::iter::repeat("?")
                .take(chunk.len())
                .collect::<Vec<_>>()
                .join(",");
            let sql = format!(
                "SELECT thumb_path FROM photo_thumb_cache WHERE source_path IN ({placeholders})"
            );
            let params_vec: Vec<&dyn rusqlite::ToSql> =
                chunk.iter().map(|p| p as &dyn rusqlite::ToSql).collect();
            let mut stmt = self.conn.prepare(&sql)?;
            let rows = stmt.query_map(params_vec.as_slice(), |r| r.get::<_, String>(0))?;
            for r in rows {
                out.push(r?);
            }
        }
        Ok(out)
    }

    pub fn delete_album_content(&self, album_id: i64) -> Result<(), DbError> {
        self.conn
            .execute("DELETE FROM photo_content_scan WHERE album_id = ?1", params![album_id])?;
        Ok(())
    }

    /// FEAT-SEM：查询相册内已入库照片的 hash 集合（增量扫描跳过用）
    pub fn lookup_scanned_hashes_by_album(&self, album_id: i64) -> Result<HashSet<String>, DbError> {
        let mut stmt = self
            .conn
            .prepare("SELECT photo_hash FROM photo_content_scan WHERE album_id = ?1")?;
        let rows = stmt.query_map(params![album_id], |r| r.get::<_, String>(0))?;
        let mut out = HashSet::new();
        for r in rows {
            out.insert(r?);
        }
        Ok(out)
    }

    // =================================================================
    // 待重做人脸队列（BUG-2026-1001-015）
    // =================================================================

    /// 把人脸字段被清空的照片登记进「待重做人脸」队列（重建人物库时调用）。
    ///
    /// 判据（两条取并，实测数据定的）：
    ///   ① `person_ids` 非空 → 明确有人脸证据被清掉，必须重做；
    ///   ② `person_count > 0` → 这张照片当时跑过人脸通道（该字段来自 YOLO 人数门控
    ///      `_needs_face`），即使 person_ids 早被上一轮清理成 NULL，也该重做。
    ///      只用 ① 会漏掉「已被清过一轮」的库（实测 15185 行里 person_ids 全空、
    ///      但还有 3492 行 person_count>0）——重建就变成了空操作，人脸永远回不来。
    pub fn face_rebuild_mark_from_content(&self, user_id: i64) -> Result<usize, DbError> {
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs() as i64)
            .unwrap_or(0);
        // 多账号隔离：只登记本账号的照片（重建人物库是账号级动作）
        let n = self.conn.execute(
            "INSERT OR IGNORE INTO face_rebuild_queue(path, added_at) \
             SELECT path, ?1 FROM photo_content_scan \
             WHERE user_id = ?2 \
               AND ((person_ids IS NOT NULL AND person_ids NOT IN ('', '[]')) \
                    OR person_count > 0)",
            params![now, user_id],
        )?;
        Ok(n)
    }

    /// 全量待重做人脸路径集合（扫描差集合并用）
    pub fn face_rebuild_paths(&self) -> Result<HashSet<String>, DbError> {
        let mut stmt = self.conn.prepare("SELECT path FROM face_rebuild_queue")?;
        let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
        let mut out = HashSet::new();
        for r in rows {
            out.insert(r?);
        }
        Ok(out)
    }

    /// 清掉已重做完的队列项（按路径分批，避开 SQLite 变量数上限）
    pub fn face_rebuild_clear(&self, paths: &[String]) -> Result<usize, DbError> {
        let mut n = 0usize;
        for chunk in paths.chunks(400) {
            let holders: Vec<String> = (1..=chunk.len()).map(|i| format!("?{i}")).collect();
            let sql = format!(
                "DELETE FROM face_rebuild_queue WHERE path IN ({})",
                holders.join(",")
            );
            let params_vec: Vec<&dyn rusqlite::ToSql> =
                chunk.iter().map(|p| p as &dyn rusqlite::ToSql).collect();
            n += self.conn.execute(&sql, params_vec.as_slice())?;
        }
        Ok(n)
    }

    /// FEAT-237：**只写废片质量指标**的窄口径更新（补指标分析专用）
    ///
    /// 为什么单独一条 SQL，而不是走 `upsert_photo_contents`：
    /// 补指标是「对已入库照片补跑分析」，它**不产出任何 AI/EXIF/影调字段**。
    /// 若复用 upsert，就必须为它声明一整组 `owns`（AI 组会被判为「本次拥有」→
    /// 把已有 category/label/人物按 excluded 的 None 写空，正是 BUG-2026-0910-007 的
    /// 事故形态）。这里只 UPDATE 4 个指标列，其余列纹丝不动 —— 单职责、零回归。
    ///
    /// 语义：只更新**已存在的行**（补指标不建档，没有入库行的照片本就不参与废片判定）；
    /// 返回实际更新行数。
    ///
    /// 口径：`COALESCE(?n, 旧值)` —— 传 None 的项保留原值。补指标可能只跑了一条腿
    /// （例如只补影调不补人脸），不该把另一条腿已有的结果写成空。
    pub fn update_junk_metrics(
        &self,
        path: &str,
        person_partial: Option<bool>,
        eyes_closed_ratio: Option<f64>,
        face_blur_avg: Option<f64>,
        sharpness: Option<f64>,
        avg_luma: Option<f64>,
        tone_type: Option<&str>,
    ) -> Result<usize, DbError> {
        self.conn
            .execute(
                "UPDATE photo_content_scan
                    SET person_partial = COALESCE(?2, person_partial),
                        eyes_closed_ratio = COALESCE(?3, eyes_closed_ratio),
                        face_blur_avg = COALESCE(?4, face_blur_avg),
                        sharpness = COALESCE(?5, sharpness),
                        avg_luma = COALESCE(?6, avg_luma),
                        tone_type = COALESCE(?7, tone_type)
                  WHERE path = ?1",
                params![
                    path,
                    person_partial.map(|v| if v { 1i64 } else { 0i64 }),
                    eyes_closed_ratio,
                    face_blur_avg,
                    sharpness,
                    avg_luma,
                    tone_type,
                ],
            )
            .map_err(DbError::Sqlite)
    }

    /// FEAT-237b：全量指标缺失状态（「判定即补测」的规划输入）
    ///
    /// 与 `list_paths_missing_junk_metrics` 的差别是**口径粒度**：那个方法只回答
    /// 「这张缺不缺」，本方法回答「这张**具体**缺哪几项」。因为补测要按勾选规则
    /// 决定跑哪条腿 —— 只勾「全图失焦」时，已经有 avg_luma 的行根本不该进队列。
    ///
    /// 截图/文字类直接排除（与判定口径同源，避免两处各写一份排除名单）。
    pub fn list_junk_metric_states(
        &self,
        user_id: i64,
    ) -> Result<Vec<JunkMetricState>, DbError> {
        let mut stmt = self.conn.prepare(
            "SELECT path,
                    COALESCE(person_count, 0) AS pcount,
                    sharpness IS NULL,
                    avg_luma IS NULL,
                    face_blur_avg IS NULL,
                    eyes_closed_ratio IS NULL,
                    person_partial IS NULL
               FROM photo_content_scan
              WHERE user_id = ?1
                AND COALESCE(category, '') NOT IN ('document', 'screenshot')
              ORDER BY path",
        )?;
        let rows = stmt
            .query_map(params![user_id], |r| {
                Ok(JunkMetricState {
                    path: r.get(0)?,
                    person_count: r.get(1)?,
                    missing_sharpness: r.get(2)?,
                    missing_luma: r.get(3)?,
                    missing_face_blur: r.get(4)?,
                    missing_eyes_closed: r.get(5)?,
                    missing_person_partial: r.get(6)?,
                })
            })?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows)
    }

    /// 闭眼指标口径升级（2026-12-05）：一次性把旧口径测出的 `eyes_closed_ratio`
    /// 清成 NULL，让下一轮废片判定把它们当「缺指标」自动重测。
    ///
    /// 为什么必须作废而不是只改阈值：旧值是「左右眼概率取平均 ≥0.6」的产物，
    /// 新口径是「眼块质量闸门 + 双眼 min ≥0.75」。拿新阈值去筛旧值，等于用
    /// 新尺子量旧数据——误判样本照旧 ≥0.5 命中（实测 120/120），零改善。
    /// 只动闭眼一列；person_partial / face_blur_avg / 影调列的口径没变，不动。
    /// 返回作废行数（供日志展示「重测 N 张」）。
    pub fn invalidate_legacy_eye_metrics(&self) -> Result<usize, DbError> {
        let n = self
            .conn
            .execute(
                "UPDATE photo_content_scan
                    SET eyes_closed_ratio = NULL
                  WHERE eyes_closed_ratio IS NOT NULL AND eyes_closed_ratio >= 0",
                [],
            )
            .map_err(DbError::Sqlite)?;
        Ok(n)
    }

    /// FEAT-237b：批量写回废片质量指标（一批一次加锁、一个事务）
    ///
    /// 为什么批量而不是逐条 `update_junk_metrics`：补测按批推进（每批数十张），
    /// 逐条写会让全局 DB 锁抖动几十次，旁边的扫描/列表查询全被牵连。
    /// 事务还保证「一批要么全落、要么全不落」，中途被打断不会留下半批脏数据。
    ///
    /// 口径与逐条版完全一致：`COALESCE(?n, 旧值)` —— None 保留原值。
    pub fn update_junk_metrics_batch(
        &self,
        rows: &[JunkMetricsPatch<'_>],
    ) -> Result<usize, DbError> {
        if rows.is_empty() {
            return Ok(0);
        }
        let tx = self.conn.unchecked_transaction()?;
        let mut n = 0usize;
        {
            let mut stmt = tx.prepare(
                "UPDATE photo_content_scan
                    SET person_partial = COALESCE(?2, person_partial),
                        eyes_closed_ratio = COALESCE(?3, eyes_closed_ratio),
                        face_blur_avg = COALESCE(?4, face_blur_avg),
                        sharpness = COALESCE(?5, sharpness),
                        avg_luma = COALESCE(?6, avg_luma),
                        tone_type = COALESCE(?7, tone_type)
                  WHERE path = ?1",
            )?;
            for p in rows {
                n += stmt.execute(params![
                    p.path,
                    p.person_partial.map(|v| if v { 1i64 } else { 0i64 }),
                    p.eyes_closed_ratio,
                    p.face_blur_avg,
                    p.sharpness,
                    p.avg_luma,
                    p.tone_type,
                ])?;
            }
        }
        tx.commit()?;
        Ok(n)
    }

    /// FEAT-237b：影调类型口径统一（历史值 PascalCase → kebab-case）
    ///
    /// 为什么必须迁移：影调筛选是 `tone_type = ?` 的等值查询，前端下拉传的是
    /// `low-key`，而组合扫描长期写的是 Debug 口径 `LowKey` —— 两套值同时存在时
    /// 筛选永远命中 0 行。幂等（WHERE tone_type = 'LowKey'），重复启动不再改任何行。
    pub fn migrate_tone_type_kebab(&self) -> Result<usize, DbError> {
        let mut n = 0usize;
        for (from, to) in [("LowKey", "low-key"), ("MidKey", "mid-key"), ("HighKey", "high-key")] {
            n += self
                .conn
                .execute(
                    "UPDATE photo_content_scan SET tone_type = ?1 WHERE tone_type = ?2",
                    params![to, from],
                )
                .map_err(DbError::Sqlite)?;
        }
        Ok(n)
    }

    /// FEAT-237b：缺指标照片**计数**（SQL 侧 COUNT，不把两万个路径读进内存）
    ///
    /// 与 `list_paths_missing_junk_metrics` 同一判据；面板挂载只需要数字，
    /// 以前用 `list(.., 0).len()` 会白白分配两万条 String。
    pub fn count_missing_junk_metrics(&self, user_id: i64) -> Result<usize, DbError> {
        let n: i64 = self.conn.query_row(
            "SELECT COUNT(*) FROM photo_content_scan
              WHERE user_id = ?1
                AND COALESCE(category, '') NOT IN ('document', 'screenshot')
                AND (sharpness IS NULL
                     OR avg_luma IS NULL
                     OR (face_blur_avg IS NULL AND COALESCE(person_count, 0) > 0))",
            params![user_id],
            |r| r.get(0),
        )?;
        Ok(n.max(0) as usize)
    }

    /// FEAT-237：取出「缺指标」的照片行（补指标分析的输入）
    ///
    /// 判据：`sharpness IS NULL` 或 `avg_luma IS NULL`（影调腿没跑过）
    /// 或 `face_blur_avg IS NULL 且 person_count > 0`（有人物却没跑人脸腿）。
    /// 截图/文字类直接排除 —— 它们不参与废片判定。
    ///
    /// 为什么不复用 `load_metric_rows`：那边是「全量读 + 内存筛」，这里要的是
    /// **只回缺指标的那批**（可能是两万张里的一千张），SQL 侧筛完再交给分析更省内存。
    pub fn list_paths_missing_junk_metrics(
        &self,
        user_id: i64,
        limit: usize,
    ) -> Result<Vec<String>, DbError> {
        let lim = if limit == 0 { -1i64 } else { limit as i64 };
        let mut stmt = self.conn.prepare(
            "SELECT path FROM photo_content_scan
              WHERE user_id = ?1
                AND COALESCE(category, '') NOT IN ('document', 'screenshot')
                AND (sharpness IS NULL
                     OR avg_luma IS NULL
                     OR (face_blur_avg IS NULL AND COALESCE(person_count, 0) > 0))
              ORDER BY path
              LIMIT ?2",
        )?;
        let rows = stmt
            .query_map(params![user_id, lim], |r| r.get::<_, String>(0))?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows)
    }

    /// 按绝对路径批量删除内容扫描记录（照片记录删除/文件删除后级联调用）
    /// 返回实际删除的行数。
    pub fn delete_content_by_paths(&self, paths: &[String]) -> Result<usize, DbError> {        let mut n = 0usize;
        for p in paths {
            n += self
                .conn
                .execute("DELETE FROM photo_content_scan WHERE path = ?1", params![p])
                .map_err(DbError::Sqlite)?;
            // FEAT-SEM：语义向量与扫描记录同生命周期级联清理
            self.delete_embeddings_by_paths(&[p.clone()])?;
            // v5：语义分类命中同生命周期级联清理
            self.delete_category_hits_by_paths(&[p.clone()])?;
        }
        Ok(n)
    }

    /// 人脸归属变更后同步 `photo_content_scan.person_ids`
    ///
    /// 人物页读的是 `faces` 表，但网格徽标、人物筛选、照片描述文本读的是这张表的
    /// JSON 数组 —— 不同步就会出现「人物页已改、别处还是旧名字」。
    ///
    /// - `remove`：从清单里去掉（移出此人 / 移到别处）
    /// - `add`：追加到末尾（移动到目标人物）
    ///
    /// 只改已入库的照片（没扫描过的照片本来就没有 person_ids），返回更新行数。
    pub fn sync_person_ids_for_paths(
        &self,
        paths: &[String],
        remove: Option<&str>,
        add: Option<&str>,
    ) -> Result<usize, DbError> {
        if paths.is_empty() {
            return Ok(0);
        }
        let mut sel = self.conn.prepare(
            "SELECT photo_hash, person_ids FROM photo_content_scan WHERE path = ?1",
        )?;
        let mut upd = self.conn.prepare(
            "UPDATE photo_content_scan SET person_ids = ?1, person_count = ?2 WHERE photo_hash = ?3",
        )?;
        let mut n = 0usize;
        for p in paths {
            let row: Option<(String, Option<String>)> = sel
                .query_row(params![p], |r| Ok((r.get(0)?, r.get(1)?)))
                .ok();
            let Some((hash, raw)) = row else { continue };
            let mut ids: Vec<String> = raw
                .as_deref()
                .and_then(|s| serde_json::from_str::<Vec<String>>(s).ok())
                .unwrap_or_default();
            let before = ids.clone();
            if let Some(rm) = remove {
                ids.retain(|x| x != rm);
            }
            if let Some(a) = add {
                if !ids.iter().any(|x| x == a) {
                    ids.push(a.to_string());
                }
            }
            if ids == before {
                continue;
            }
            let json = if ids.is_empty() {
                None
            } else {
                Some(serde_json::to_string(&ids).unwrap_or_default())
            };
            n += upd.execute(params![json, ids.len() as i64, hash])?;
        }
        Ok(n)
    }

    // ------------------------------------------------------------------
    // FEAT-118：相册 ↔ 人物绑定（「导入时指定人物」规则层）
    //
    // 绑定行存 photos.db 的 album_person_map；person_id 指向 persons.db 的
    // persons.id。跨库无外键，一致性约定：
    //   - 绑定写入方（album 命令层）负责先在 persons.db 落占位人物；
    //   - 删除人物（persons.rs::delete_person）负责连带解绑；
    //   - 读取层对「绑定存在但 persons 行已被重建清掉」的孤儿绑定做兜底
    //     （见 persons.rs 绑定合并逻辑：查无此 id 时跳过展示，不报错）。
    // ------------------------------------------------------------------

    /// 读取某相册的绑定人物 id（无绑定 → None）
    pub fn get_album_person_binding(&self, album_id: i64) -> Result<Option<String>, DbError> {
        match self.conn.query_row(
            "SELECT person_id FROM album_person_map WHERE album_id = ?1",
            params![album_id],
            |r| r.get::<_, String>(0),
        ) {
            Ok(pid) => Ok(Some(pid)),
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            Err(e) => Err(DbError::Sqlite(e)),
        }
    }

    /// 换绑 / 首绑相册人物（覆盖旧行；一个相册最多一个绑定人物）
    pub fn bind_album_person(&self, album_id: i64, person_id: &str) -> Result<(), DbError> {
        self.conn.execute(
            "INSERT OR REPLACE INTO album_person_map (album_id, person_id, created_at) VALUES (?1, ?2, ?3)",
            params![album_id, person_id, Self::now_secs()],
        )?;
        Ok(())
    }

    /// 解绑相册人物（行不存在时静默成功，幂等）
    pub fn unbind_album_person(&self, album_id: i64) -> Result<(), DbError> {
        self.conn
            .execute("DELETE FROM album_person_map WHERE album_id = ?1", params![album_id])?;
        Ok(())
    }

    /// 删除人物后连带解绑：清掉所有指向该人物 id 的绑定行
    pub fn unbind_person_everywhere(&self, person_id: &str) -> Result<(), DbError> {
        self.conn.execute(
            "DELETE FROM album_person_map WHERE person_id = ?1",
            params![person_id],
        )?;
        Ok(())
    }

    /// 删除人物后清理内容库引用：从 photo_content_scan.person_ids 移除该人物 id
    ///
    /// 与 `sync_person_ids_for_paths` 同一套读改写（JSON 数组精确移除，不用
    /// LIKE 子串硬改），返回更新行数。跨库无外键，一致性由调用方（delete_person）维护。
    pub fn remove_person_id_everywhere(&self, person_id: &str) -> Result<usize, DbError> {
        let like = format!("%\"{person_id}\"%");
        let mut upd = self.conn.prepare_cached(
            "UPDATE photo_content_scan SET person_ids = ?1, person_count = ?2 WHERE photo_hash = ?3",
        )?;
        let mut stmt = self.conn.prepare(
            "SELECT photo_hash, person_ids FROM photo_content_scan WHERE person_ids LIKE ?1",
        )?;
        let rows: Vec<(String, Option<String>)> = stmt
            .query_map(params![like], |r| Ok((r.get(0)?, r.get(1)?)))?
            .collect::<Result<Vec<_>, _>>()?;
        let mut n = 0usize;
        for (hash, raw) in rows {
            let mut ids: Vec<String> = raw
                .as_deref()
                .and_then(|s| serde_json::from_str::<Vec<String>>(s).ok())
                .unwrap_or_default();
            let before = ids.len();
            ids.retain(|x| x != person_id);
            if ids.len() == before {
                continue;
            }
            let json = if ids.is_empty() {
                None
            } else {
                Some(serde_json::to_string(&ids).unwrap_or_default())
            };
            n += upd.execute(params![json, ids.len() as i64, hash])?;
        }
        Ok(n)
    }

    /// 列出全部绑定（album_id → person_id），供读取层把绑定人物合并进人物列表。
    /// 相册可能已被删除（绑定行随 delete_album_refs 级联清理，正常不会有孤儿；
    /// 兜底起见调用方对查无此册的绑定自行跳过）。
    pub fn list_album_person_bindings(&self) -> Result<Vec<(i64, String)>, DbError> {
        let mut stmt = self
            .conn
            .prepare("SELECT album_id, person_id FROM album_person_map ORDER BY album_id ASC")?;
        let rows = stmt
            .query_map([], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)))?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows)
    }

    /// 只列**某账号相册**的绑定（人物列表归属注入用，多账号隔离）。
    ///
    /// 为什么必须带账号：绑定行本身没有 user_id，账号从相册来；不过滤就会把
    /// 别账号的「导入时指定人物」也注入到我的名单里。
    pub fn list_album_person_bindings_for_user(
        &self,
        user_id: i64,
    ) -> Result<Vec<(i64, String)>, DbError> {
        let mut stmt = self.conn.prepare(
            "SELECT m.album_id, m.person_id FROM album_person_map m \
             JOIN albums a ON a.id = m.album_id \
             WHERE a.user_id = ?1 ORDER BY m.album_id ASC",
        )?;
        let rows = stmt
            .query_map(params![user_id], |r| {
                Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows)
    }

    /// 相册路径 → 相册 id（读取层把 faces 的 photo_path 归属相册时用）
    pub fn album_path_to_id(&self, album_path: &str) -> Result<Option<i64>, DbError> {
        match self.conn.query_row(
            "SELECT id FROM albums WHERE path = ?1 LIMIT 1",
            params![album_path],
            |r| r.get::<_, i64>(0),
        ) {
            Ok(id) => Ok(Some(id)),
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            Err(e) => Err(DbError::Sqlite(e)),
        }
    }

    /// 参数 `under_dir` 已移除：photo_content_scan 自带 album_id 列，按 id 过滤
    /// 精准且避免路径 LIKE 通配符（`_`/`%`）误伤相邻目录。
    pub fn backfill_person_ids_for_album(
        &self,
        album_id: i64,
        add: &str,
        remove: Option<&str>,
    ) -> Result<usize, DbError> {
        // 读改写与 sync_person_ids_for_paths 相同：先取 (hash, person_ids) 再逐行改。
        // 不用一条 UPDATE + LIKE 的原因：person_ids 是 JSON 数组文本，LIKE 只能做
        // 子串判断，无法去重 / 无法精确移除；读改写量级 = 相册内已入库照片数，可控。
        let mut upd = self.conn.prepare_cached(
            "UPDATE photo_content_scan SET person_ids = ?1, person_count = ?2 WHERE photo_hash = ?3",
        )?;
        let mut apply = |hash: String, raw: Option<String>| -> Result<usize, DbError> {
            let mut ids: Vec<String> = raw
                .as_deref()
                .and_then(|s| serde_json::from_str::<Vec<String>>(s).ok())
                .unwrap_or_default();
            let before = ids.clone();
            if let Some(rm) = remove {
                ids.retain(|x| x != rm);
            }
            if !ids.iter().any(|x| x == add) {
                ids.push(add.to_string());
            }
            if ids == before {
                return Ok(0);
            }
            let json = if ids.is_empty() {
                None
            } else {
                Some(serde_json::to_string(&ids).unwrap_or_default())
            };
            Ok(upd.execute(params![json, ids.len() as i64, hash])?)
        };
        let mut stmt = self
            .conn
            .prepare("SELECT photo_hash, person_ids FROM photo_content_scan WHERE album_id = ?1")?;
        let rows: Vec<(String, Option<String>)> = stmt
            .query_map(params![album_id], |r| Ok((r.get(0)?, r.get(1)?)))?
            .collect::<Result<Vec<_>, _>>()?;
        let mut n = 0usize;
        for (hash, raw) in rows {
            n += apply(hash, raw)?;
        }
        Ok(n)
    }

    /// 某人物经绑定规则出现在多少本相册（读取层展示「绑定标记」与去重计数用）
    pub fn count_album_person_bindings(&self, person_id: &str) -> Result<i64, DbError> {
        self.conn.query_row(
            "SELECT COUNT(*) FROM album_person_map WHERE person_id = ?1",
            params![person_id],
            |r| r.get(0),
        )
        .map_err(DbError::Sqlite)
    }

    /// FEAT-240：person_ids 含指定人物的已入库照片路径（规则层照片来源）。
    ///
    /// 占位人物（零质心、无 faces 行）的全部照片都从这里出；真实人物则作为
    /// faces 来源的并集补集（绑定册里识别没命中的照片）。
    /// LIKE 带引号匹配 `'%"P029"%'`：JSON 数组元素的完整匹配，避免 P02
    /// 作为子串误命中 P029。
    pub fn list_photo_paths_by_person(
        &self,
        user_id: i64,
        person_id: &str,
    ) -> Result<Vec<String>, DbError> {
        let like = format!("%\"{}\"%", person_id);
        // 多账号隔离：person_ids 里的 P 编号虽然全库唯一，但规则层查询曾经
        // 没有 user_id 条件 —— 一旦同一 P 编号被两个账号写过（历史数据），
        // 就会把别账号的照片抖出去。加上 user_id 条件后口径才与 faces 一致。
        let mut stmt = self.conn.prepare_cached(
            "SELECT path FROM photo_content_scan WHERE user_id = ?1 AND person_ids LIKE ?2",
        )?;
        let rows = stmt
            .query_map(params![user_id, like], |r| r.get::<_, String>(0))?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows)
    }

    /// 相册照片总数（album_stats 缓存；无统计行时回退 photo_content_scan 计数）。
    ///
    /// FEAT-118：占位人物的 photo_count 下限 = 各绑定相册的照片总数。优先读
    /// album_stats（导入时写入的文件系统统计，快），缺行时用 content_scan 兜底。
    pub fn album_photo_count(&self, album_id: i64) -> Result<i64, DbError> {
        match self.conn.query_row(
            "SELECT photo_count FROM album_stats WHERE album_id = ?1",
            params![album_id],
            |r| r.get::<_, i64>(0),
        ) {
            Ok(n) => Ok(n),
            Err(rusqlite::Error::QueryReturnedNoRows) => self
                .conn
                .query_row(
                    "SELECT COUNT(*) FROM photo_content_scan WHERE album_id = ?1",
                    params![album_id],
                    |r| r.get(0),
                )
                .map_err(DbError::Sqlite),
            Err(e) => Err(DbError::Sqlite(e)),
        }
    }
}

/// FEAT-118：把绑定人物 id 注入 person_ids JSON 数组文本（已存在则原样返回，幂等）。
///
/// 解析失败（历史脏数据）→ 视为空数组重建；注入后保持 JSON 数组格式。
fn inject_person_id(raw: Option<String>, pid: &str) -> Option<String> {
    let mut ids: Vec<String> = raw
        .as_deref()
        .and_then(|s| serde_json::from_str::<Vec<String>>(s).ok())
        .unwrap_or_default();
    if ids.iter().any(|x| x == pid) {
        return raw;
    }
    ids.push(pid.to_string());
    Some(serde_json::to_string(&ids).unwrap_or_default())
}

/// 事务内写入一条记录（供批量 upsert 复用）
fn upsert_one(tx: &Transaction, rec: &PhotoContentRecord) -> Result<(), DbError> {
    tx.execute(
        "INSERT INTO photo_content_scan
            (photo_hash, path, parent_dir, album_id, user_id, content,
             category, sub_category, label, confidence, top3_json, person_ids, person_count,
             shoot_time, location, shutter_speed, iso, aperture, focal_length, lat, lon,
             iso_num, focal_num, aperture_num, shutter_num, tone_type, avg_luma,
             person_partial, eyes_closed_ratio, face_blur_avg, sharpness, scanned_at)
         VALUES (?1,?2,?3,?4,?5,?6, ?7,?8,?9,?10,?11,?12,?13, ?14,?15,?16,?17,?18,?19,?20,?21,
                 ?22,?23,?24,?25,?26,?27,?28,?29,?30,?31,?32)
         ON CONFLICT(photo_hash) DO UPDATE SET
             path=excluded.path, parent_dir=excluded.parent_dir, album_id=excluded.album_id,
             -- P2：按「谁产出谁负责」分组覆盖，见 `PhotoContentRecord::owns` 的长注释。
             --
             -- 规则：**本分支拥有的字段组 → 直接覆盖（含写空）；不拥有的 → COALESCE 保留旧值。**
             --
             -- 为什么不能用「值为空就保留」这种统一写法：空值有两种含义 ——
             --   ① 本次没做这件事 → 要保留旧值
             --   ② 本次做了、结果就是空（AI 重扫确实没识别出东西）→ 要写空
             -- 统一 COALESCE 会把 ② 误判成 ①，旧标签永远清不掉（勾「全量覆盖」也无效）。
             --
             -- 参数位：?33=own_ai ?34=own_exif ?35=own_tone（数据列 1..32，?32=scanned_at；
             --          改列数时同步核对 VALUES 位、CASE WHEN 与 params! 顺序三者一致）
             content=CASE WHEN ?33 THEN excluded.content
                         ELSE COALESCE(NULLIF(excluded.content, ''), photo_content_scan.content) END,
             category=CASE WHEN ?33 THEN excluded.category
                           ELSE COALESCE(excluded.category, photo_content_scan.category) END,
             sub_category=CASE WHEN ?33 THEN excluded.sub_category
                               ELSE COALESCE(excluded.sub_category, photo_content_scan.sub_category) END,
             label=CASE WHEN ?33 THEN excluded.label
                        ELSE COALESCE(excluded.label, photo_content_scan.label) END,
             confidence=CASE WHEN ?33 THEN excluded.confidence
                             ELSE COALESCE(excluded.confidence, photo_content_scan.confidence) END,
             top3_json=CASE WHEN ?33 THEN excluded.top3_json
                            ELSE COALESCE(excluded.top3_json, photo_content_scan.top3_json) END,
             person_ids=CASE WHEN ?33 THEN excluded.person_ids
                             ELSE COALESCE(excluded.person_ids, photo_content_scan.person_ids) END,
             person_count=CASE WHEN ?33 THEN excluded.person_count
                               ELSE MAX(excluded.person_count, photo_content_scan.person_count) END,
             shoot_time=CASE WHEN ?34 THEN excluded.shoot_time
                             ELSE COALESCE(excluded.shoot_time, photo_content_scan.shoot_time) END,
             location=CASE WHEN COALESCE(photo_content_scan.location_manual, 0) = 1
                           THEN photo_content_scan.location
                           WHEN ?34 THEN excluded.location
                           ELSE COALESCE(excluded.location, photo_content_scan.location) END,
             shutter_speed=CASE WHEN ?34 THEN excluded.shutter_speed
                                ELSE COALESCE(excluded.shutter_speed, photo_content_scan.shutter_speed) END,
             iso=CASE WHEN ?34 THEN excluded.iso
                      ELSE COALESCE(excluded.iso, photo_content_scan.iso) END,
             aperture=CASE WHEN ?34 THEN excluded.aperture
                           ELSE COALESCE(excluded.aperture, photo_content_scan.aperture) END,
             focal_length=CASE WHEN ?34 THEN excluded.focal_length
                               ELSE COALESCE(excluded.focal_length, photo_content_scan.focal_length) END,
             lat=CASE WHEN COALESCE(photo_content_scan.location_manual, 0) = 1
                      THEN photo_content_scan.lat
                      WHEN ?34 THEN excluded.lat
                      ELSE COALESCE(excluded.lat, photo_content_scan.lat) END,
             lon=CASE WHEN COALESCE(photo_content_scan.location_manual, 0) = 1
                      THEN photo_content_scan.lon
                      WHEN ?34 THEN excluded.lon
                      ELSE COALESCE(excluded.lon, photo_content_scan.lon) END,
             iso_num=CASE WHEN ?34 THEN excluded.iso_num
                          ELSE COALESCE(excluded.iso_num, photo_content_scan.iso_num) END,
             focal_num=CASE WHEN ?34 THEN excluded.focal_num
                            ELSE COALESCE(excluded.focal_num, photo_content_scan.focal_num) END,
             aperture_num=CASE WHEN ?34 THEN excluded.aperture_num
                               ELSE COALESCE(excluded.aperture_num, photo_content_scan.aperture_num) END,
             shutter_num=CASE WHEN ?34 THEN excluded.shutter_num
                              ELSE COALESCE(excluded.shutter_num, photo_content_scan.shutter_num) END,
             -- FEAT-SEM 顺带修复：组合扫描未勾影调时 tone 字段为 None，
             -- 不再覆盖已有影调为 NULL（勾影调时以最新扫描为准，行为不变）
             tone_type=CASE WHEN ?35 THEN excluded.tone_type
                            ELSE COALESCE(excluded.tone_type, photo_content_scan.tone_type) END,
             avg_luma=CASE WHEN ?35 THEN excluded.avg_luma
                           ELSE COALESCE(excluded.avg_luma, photo_content_scan.avg_luma) END,
             -- FEAT-237：废片质量指标。AI 组三个随 ?33（own_ai），sharpness 随 ?35（own_tone）；
             -- 未勾对应腿时 COALESCE 保原值（BUG-2026-0910-007 同款纪律）。
             person_partial=CASE WHEN ?33 THEN excluded.person_partial
                            ELSE COALESCE(excluded.person_partial, photo_content_scan.person_partial) END,
             eyes_closed_ratio=CASE WHEN ?33 THEN excluded.eyes_closed_ratio
                            ELSE COALESCE(excluded.eyes_closed_ratio, photo_content_scan.eyes_closed_ratio) END,
             face_blur_avg=CASE WHEN ?33 THEN excluded.face_blur_avg
                            ELSE COALESCE(excluded.face_blur_avg, photo_content_scan.face_blur_avg) END,
             sharpness=CASE WHEN ?35 THEN excluded.sharpness
                            ELSE COALESCE(excluded.sharpness, photo_content_scan.sharpness) END,
             scanned_at=excluded.scanned_at",
        params![
            rec.photo_hash, rec.path, rec.parent_dir, rec.album_id, rec.user_id, rec.content,
            rec.category, rec.sub_category, rec.label, rec.confidence, rec.top3_json,
            rec.person_ids, rec.person_count,
            rec.shoot_time, rec.location, rec.shutter_speed, rec.iso, rec.aperture,
            rec.focal_length, rec.lat, rec.lon,
            rec.iso_num, rec.focal_num, rec.aperture_num, rec.shutter_num,
            rec.tone_type, rec.avg_luma,
            rec.person_partial, rec.eyes_closed_ratio, rec.face_blur_avg, rec.sharpness,
            Database::now_secs(),
            rec.owns.ai,
            rec.owns.exif,
            rec.owns.tone,
        ],
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection;

    fn mem_db() -> Database {
        let conn = Connection::open_in_memory().unwrap();
        let db = Database { conn };
        db.init_schema().unwrap();
        db.init_content_schema().unwrap();
        db
    }

    // =================================================================
    // 待重做人脸队列（BUG-2026-1001-015）
    //
    // 锁住的是：「重建人物库后，增量扫描必须把人脸字段被清空的照片重新做一遍」。
    // 旧行为：清空 person_ids 后这些行仍在 content 表里 → photo_hash 差集全部跳过
    // → 人脸永远回不来（用户现场：“重建后增量扫描依然跳过所有”）。
    // =================================================================

    /// 登记队列：收「有人脸证据」的照片（person_ids 非空，或 person_count>0）
    #[test]
    fn face_rebuild_queue_marks_candidates() {
        let db = mem_db();
        let mut with_person = sample_rec("h1", "D:/a/1.jpg");
        with_person.person_ids = Some("[\"P001\"]".into());
        with_person.person_count = 1;
        // 第二张：无人物（sample_rec 默认带 P001，必须显式清掉才能代表“没脸”的照片）
        let mut without = sample_rec("h2", "D:/a/2.jpg");
        without.person_ids = None;
        without.person_count = 0;
        // 第三张：空数组（历史上可能写入 '' / '[]'）也不能入队
        let mut empty_arr = sample_rec("h3", "D:/a/3.jpg");
        empty_arr.person_ids = Some("[]".into());
        empty_arr.person_count = 0;
        // 第四张（用户现场那种库）：person_ids 已被上一轮清理成 NULL，但 person_count>0
        // —— 这正是“跑过人脸通道”的证据，必须入队，否则重建变空操作
        let mut cleared = sample_rec("h4", "D:/a/4.jpg");
        cleared.person_ids = None;
        cleared.person_count = 3;
        db.upsert_photo_contents(&[with_person, without, empty_arr, cleared])
            .unwrap();

        let n = db.face_rebuild_mark_from_content(1).unwrap();
        assert_eq!(n, 2, "person_ids 非空 + person_count>0 两类都要入队");
        let paths = db.face_rebuild_paths().unwrap();
        assert!(paths.contains("D:/a/1.jpg"));
        assert!(paths.contains("D:/a/4.jpg"), "已清过一轮的库靠 person_count 兜底");
        assert!(!paths.contains("D:/a/2.jpg"));
        assert!(!paths.contains("D:/a/3.jpg"), "空数组不是“有人脸证据”");

        // 重复登记幂等（INSERT OR IGNORE）——重复点「重建人物库」不应堆叠
        assert_eq!(db.face_rebuild_mark_from_content(1).unwrap(), 0);
    }

    /// 出队：只清已重做完的路径，未处理的保留（失败/取消要能下次重试）
    #[test]
    fn face_rebuild_queue_clear_is_selective() {
        let db = mem_db();
        for (h, p) in [("h1", "D:/a/1.jpg"), ("h2", "D:/a/2.jpg"), ("h3", "D:/a/3.jpg")] {
            let mut rec = sample_rec(h, p);
            rec.person_ids = Some("[\"P001\"]".into());
            db.upsert_photo_contents(&[rec]).unwrap();
        }
        db.face_rebuild_mark_from_content(1).unwrap();
        assert_eq!(db.face_rebuild_paths().unwrap().len(), 3);

        let n = db
            .face_rebuild_clear(&["D:/a/1.jpg".to_string(), "D:/a/3.jpg".to_string()])
            .unwrap();
        assert_eq!(n, 2);
        let left = db.face_rebuild_paths().unwrap();
        assert_eq!(left.len(), 1);
        assert!(left.contains("D:/a/2.jpg"), "未处理的必须留着");
    }

    /// 删除人物后的内容库引用清理：只移除精确 id，保留合影里的其他人物
    #[test]
    fn remove_person_id_everywhere_keeps_other_persons() {
        let db = mem_db();
        let mut solo = sample_rec("h1", "D:/a/1.jpg");
        solo.person_ids = Some(r#"["P001"]"#.into());
        solo.person_count = 1;
        let mut shared = sample_rec("h2", "D:/a/2.jpg");
        shared.person_ids = Some(r#"["P001","P002"]"#.into());
        shared.person_count = 2;
        let mut other = sample_rec("h3", "D:/a/3.jpg");
        other.person_ids = Some(r#"["P010"]"#.into());
        other.person_count = 1;
        db.upsert_photo_contents(&[solo, shared, other]).unwrap();

        assert_eq!(db.remove_person_id_everywhere("P001").unwrap(), 2);

        let read = |hash: &str| -> (Option<String>, i64) {
            db.conn
                .query_row(
                    "SELECT person_ids, person_count FROM photo_content_scan WHERE photo_hash = ?1",
                    params![hash],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .unwrap()
        };
        assert_eq!(read("h1"), (None, 0), "独照人物被删后 person_ids 清空");
        assert_eq!(
            read("h2"),
            (Some(r#"["P002"]"#.into()), 1),
            "合影只移除被删人物，其他人物保留"
        );
        assert_eq!(
            read("h3"),
            (Some(r#"["P010"]"#.into()), 1),
            "P001 不得误伤 P010"
        );
        assert_eq!(db.remove_person_id_everywhere("P001").unwrap(), 0, "幂等");
    }

    fn sample_rec(hash: &str, path: &str) -> PhotoContentRecord {
        PhotoContentRecord {
            photo_hash: hash.into(),
            path: path.into(),
            parent_dir: "/x".into(),
            album_id: Some(1),
            user_id: 1,
            content: "动物 狗 golden retriever P001".into(),
            category: Some("animal".into()),
            sub_category: Some("dog".into()),
            label: Some("golden retriever".into()),
            confidence: Some(0.9),
            top3_json: Some(r#"[{"category":"animal","label":"dog","confidence":0.9}]"#.into()),
            person_ids: Some(r#"["P001"]"#.into()),
            person_count: 1,
            shoot_time: Some("2023-01-15 10:30:00".into()),
            location: Some("四川省 · 达州市".into()),
            shutter_speed: Some("1/200s".into()),
            iso: Some("100".into()),
            aperture: Some("f/2.8".into()),
            focal_length: Some("50mm".into()),
            iso_num: Some(100),
            focal_num: Some(50.0),
            aperture_num: Some(2.8),
            shutter_num: Some(0.005),
            tone_type: Some("low-key".into()),
            avg_luma: Some(72.0),
            person_partial: None,
            eyes_closed_ratio: None,
            face_blur_avg: None,
            sharpness: None,
            lat: Some(31.921282),
            lon: Some(107.6375),
            // 测试夹具默认「全字段组归本次所有」= 直接覆盖语义，
            // 与引入 `owns` 之前的旧行为一致（既有测试无需逐条改写）。
            owns: FieldGroups::ALL,
        }
    }

    /// FEAT-201：timeline_day / timeline_recent 的分页与排序语义
    #[test]
    fn timeline_day_and_recent_pagination() {
        let db = mem_db();
        // 4 张：3 张 2023-11-21（往年今天场景），1 张 2024-01-01
        let mut a = sample_rec("h1", "D:/a/1.jpg");
        a.shoot_time = Some("2023-11-21 08:00:00".into());
        let mut b = sample_rec("h2", "D:/a/2.jpg");
        b.shoot_time = Some("2023-11-21 09:30:00".into());
        let mut c = sample_rec("h3", "D:/a/3.jpg");
        c.shoot_time = Some("2023-11-21 07:00:00".into());
        let mut d = sample_rec("h4", "D:/a/4.jpg");
        d.shoot_time = Some("2024-01-01 12:00:00".into());
        // 按时间序写入：h1 → h2 → h3 → h4（p.id 递增）
        db.upsert_photo_contents(&[a, b, c, d]).unwrap();

        // timeline_day：只含当天；日内按拍摄时间升序（与回忆页当日浏览框同口径）
        let day = db.timeline_day(1, "2023-11-21", 2, 0).unwrap();
        assert_eq!(
            day.iter().map(|x| x.path.as_str()).collect::<Vec<_>>(),
            ["D:/a/3.jpg", "D:/a/1.jpg"]
        );
        // offset 翻页不重不漏
        let day2 = db.timeline_day(1, "2023-11-21", 2, 2).unwrap();
        assert_eq!(day2.len(), 1);
        assert_eq!(day2[0].path, "D:/a/2.jpg");
        // 无照片的日期 → 空页（前端据此判「没有更多」）
        assert!(db.timeline_day(1, "2025-11-21", 10, 0).unwrap().is_empty());
        // 多用户隔离
        assert!(db.timeline_day(2, "2023-11-21", 10, 0).unwrap().is_empty());

        // timeline_recent：按入库序 p.id 倒序（最后导入的在前），与概览快照 recent 同口径
        let recent = db.timeline_recent(1, 3, 0).unwrap();
        assert_eq!(
            recent.iter().map(|x| x.path.as_str()).collect::<Vec<_>>(),
            ["D:/a/4.jpg", "D:/a/3.jpg", "D:/a/2.jpg"]
        );
        let recent2 = db.timeline_recent(1, 3, 3).unwrap();
        assert_eq!(recent2.len(), 1);
        assert_eq!(recent2[0].path, "D:/a/1.jpg");

        // FEAT-205 timeline_year：整年聚合（含残缺拍摄时间），年内 shoot_time 升序
        let mut e = sample_rec("h5", "D:/a/5.jpg");
        e.shoot_time = Some("2024-06-01 09:00:00".into());
        let mut f = sample_rec("h6", "D:/a/6.jpg");
        f.shoot_time = Some("2024".into()); // 残缺值：时间线单独成组，集合页不丢
        db.upsert_photo_contents(&[e, f]).unwrap();
        let year = db.timeline_year(1, "2024", 10, 0).unwrap();
        assert_eq!(
            year.iter().map(|x| x.path.as_str()).collect::<Vec<_>>(),
            // "2024" < "2024-01-01…" < "2024-06-01…"（字典序即时间序），id 兜底
            ["D:/a/6.jpg", "D:/a/4.jpg", "D:/a/5.jpg"]
        );
        let year_paged = db.timeline_year(1, "2024", 2, 0).unwrap();
        assert_eq!(year_paged.len(), 2);
        assert_eq!(year_paged[0].path, "D:/a/6.jpg");
        let year_next = db.timeline_year(1, "2024", 2, 2).unwrap();
        assert_eq!(year_next.len(), 1);
        assert_eq!(year_next[0].path, "D:/a/5.jpg");
        // 无照片年份 → 空页
        assert!(db.timeline_year(1, "2020", 10, 0).unwrap().is_empty());
    }

    /// P2 核心安全网：**非 AI 分支的落库不得抹掉 AI 分支的成果**。
    ///
    /// 真实场景复现：用户先勾「人物识别」扫了一遍（照片有了 category/label/人物/
    /// 检索串），之后只勾「影调」补扫一次。此时非 AI 分支写出的记录里 AI 字段
    /// 全是 None —— 若 SQL 是 `label=excluded.label` 直接覆盖，这张照片的标签
    /// 会被清成 NULL，用户视角就是「补扫一次，标签全没了」，且没有任何报错。
    ///
    /// 这条测试同时锁住 `content`（检索串）：EXIF-only 扫描算不出检索串，
    /// 若被空串覆盖，「以图搜文」会静默失效。
    #[test]
    fn p2_non_ai_upsert_preserves_ai_fields() {
        let db = mem_db();
        // 第一次：AI 分支写入（含全部 AI 字段）
        let ai_rec = sample_rec("HASH1", "/x/a.jpg");
        db.upsert_photo_content(&ai_rec).unwrap();
        // 第二次：非 AI 分支补扫（只带 EXIF/影调，AI 字段按 P2 纪律留空）
        // `owns` 是关键：声明「本分支只产出 EXIF + 影调」，
        // AI 字段组交给 COALESCE 保护 —— 这正是被测的行为。
        let exif_only = PhotoContentRecord {
            content: String::new(),
            category: None,
            sub_category: None,
            label: None,
            confidence: None,
            top3_json: None,
            person_ids: None,
            person_count: 0,
            tone_type: Some("high-key".into()),
            avg_luma: Some(180.0),
            person_partial: None,
            eyes_closed_ratio: None,
            face_blur_avg: None,
            sharpness: Some(120.0),
            owns: FieldGroups::EXIF_TONE,
            ..ai_rec.clone()
        };
        db.upsert_photo_content(&exif_only).unwrap();

        // 仍是同一行
        let n: i64 = db
            .conn
            .query_row(
                "SELECT COUNT(*) FROM photo_content_scan WHERE photo_hash='HASH1'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(n, 1, "同哈希不得新增行");

        // AI 字段必须原样保留
        let (cat, label, conf, pids, pcount, content): (
            Option<String>,
            Option<String>,
            Option<f64>,
            Option<String>,
            i64,
            String,
        ) = db
            .conn
            .query_row(
                "SELECT category, label, confidence, person_ids, person_count, content
                 FROM photo_content_scan WHERE photo_hash='HASH1'",
                [],
                |r| {
                    Ok((
                        r.get(0)?,
                        r.get(1)?,
                        r.get(2)?,
                        r.get(3)?,
                        r.get(4)?,
                        r.get(5)?,
                    ))
                },
            )
            .unwrap();
        assert_eq!(cat.as_deref(), Some("animal"), "非 AI 补扫不得清空 category");
        assert_eq!(label.as_deref(), Some("golden retriever"), "不得清空 label");
        assert_eq!(conf, Some(0.9), "不得清空 confidence");
        assert_eq!(pids.as_deref(), Some(r#"["P001"]"#), "不得清空 person_ids");
        assert_eq!(pcount, 1, "person_count=0 视为无产出，不得清零");
        assert!(content.contains("狗"), "检索串不得被空串覆盖（否则以图搜文失效）");

        // 本次真正产出的字段照常生效
        let (tone, luma): (Option<String>, Option<f64>) = db
            .conn
            .query_row(
                "SELECT tone_type, avg_luma FROM photo_content_scan WHERE photo_hash='HASH1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(tone.as_deref(), Some("high-key"), "本次产出的影调应生效");
        assert_eq!(luma, Some(180.0));
    }

    /// P2 反向安全网：**声明了所有权就必须真的写空**，不能被 COALESCE 挡住。
    ///
    /// 与 `p2_non_ai_upsert_preserves_ai_fields` 互为反面，二者缺一不可：
    /// - 上一条锁「没产出 → 别动旧值」（COALESCE 该生效时生效）
    /// - 本条锁「产出了但是空 → 必须写空」（COALESCE 不该生效时别生效）
    ///
    /// 为什么必须有：COALESCE 无法区分「本次没做这件事」与「本次做了但结果为空」。
    /// 若图省事统一用 `COALESCE(excluded.x, 旧值)`，第二条语义就永久丢失 ——
    /// 用户重扫发现 AI 没识别出任何标签（照片是纯风景、没人没物体），
    /// 期望旧标签被清掉，实际却**一直保留**，且勾「全量覆盖」也无效。
    #[test]
    fn p2_owned_empty_fields_really_overwrite() {
        let db = mem_db();
        // 第一次：AI 扫描识别出一堆标签
        db.upsert_photo_content(&sample_rec("HASH1", "/x/a.jpg"))
            .unwrap();
        // 第二次：全量重扫，本次 AI 也跑了，但什么都没识别出来
        // → owns 声明 AI 归本次所有，字段为 None 表示「结果就是空」
        let empty_ai = PhotoContentRecord {
            content: String::new(),
            category: None,
            sub_category: None,
            label: None,
            confidence: None,
            top3_json: None,
            person_ids: None,
            person_count: 0,
            owns: FieldGroups::ALL,
            ..sample_rec("HASH1", "/x/a.jpg")
        };
        db.upsert_photo_content(&empty_ai).unwrap();

        let (cat, label, content): (Option<String>, Option<String>, String) = db
            .conn
            .query_row(
                "SELECT category, label, content FROM photo_content_scan WHERE photo_hash='HASH1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap();
        assert_eq!(cat, None, "声明拥有 → 空结果必须真的写空");
        assert_eq!(label, None, "声明拥有 → 空结果必须真的写空");
        assert_eq!(content, "", "声明拥有 → 空检索串必须真的写空");
    }

    /// FEAT-260 R5：手动地点落库 + 归一化为「省 · 市」+ 回写区域坐标 + 防 EXIF 补全覆盖
    ///
    /// 对应 BUG-2026-1214-005：手填地点后再次打开灯箱 / 切换照片会触发
    /// `backfill_photo_exif`（`owns.exif = true`）把 `location` 写回 NULL。
    #[test]
    fn manual_location_persists_and_survives_exif_upsert() {
        let db = mem_db();
        // 无地址、无 GPS、无拍摄时间的照片（复现现场）
        let mut rec = sample_rec("HASH_L", "D:/a/noloc.jpg");
        rec.location = None;
        rec.lat = None;
        rec.lon = None;
        rec.shoot_time = None;
        db.upsert_photo_content(&rec).unwrap();

        // 1) 口语写法「四川达州」→ 归一化为「四川省 · 达州市」，并写代表坐标
        let upd = db.set_photo_location(1, "D:/a/noloc.jpg", "四川达州").unwrap();
        assert_eq!(upd.location.as_deref(), Some("四川省 · 达州市"));
        assert!(upd.lat.is_some() && upd.lon.is_some(), "应回写区域坐标让无 GPS 照片能上地图");
        let row = db.get_photo_content_by_path("D:/a/noloc.jpg", 1).unwrap().unwrap();
        assert_eq!(row.location.as_deref(), Some("四川省 · 达州市"));
        assert!(row.lat.is_some() && row.lon.is_some());
        // 地点聚合里出现该组且有坐标（地图上可见）
        let groups = db.list_photo_locations(1).unwrap();
        let dz = groups
            .iter()
            .find(|g| g.location.as_deref() == Some("四川省 · 达州市"))
            .expect("地点组应存在");
        assert!(dz.lat.is_some() && dz.lon.is_some(), "聚组应有坐标");

        // 2) EXIF 补全（owns.exif=true 且无 GPS → location/lat/lon 为 None）不得覆盖手填地点
        let mut exif_rec = sample_rec("HASH_L", "D:/a/noloc.jpg");
        exif_rec.location = None;
        exif_rec.lat = None;
        exif_rec.lon = None;
        exif_rec.shoot_time = Some("2026-02-10 22:17:24".into());
        exif_rec.owns = FieldGroups { ai: false, exif: true, tone: false };
        db.upsert_photo_content(&exif_rec).unwrap();
        let row = db.get_photo_content_by_path("D:/a/noloc.jpg", 1).unwrap().unwrap();
        assert_eq!(row.location.as_deref(), Some("四川省 · 达州市"), "EXIF 补全不得抹掉手填地点");
        assert!(row.lat.is_some() && row.lon.is_some(), "手填地点的坐标也不得被抹掉");

        // 3) 支持覆盖已有地点（改成另一省市，坐标随之更新）
        let upd2 = db.set_photo_location(1, "D:/a/noloc.jpg", "成都").unwrap();
        assert_eq!(upd2.location.as_deref(), Some("四川省 · 成都市"));
        assert_ne!(upd2.lat, upd.lat, "换成另一市后坐标应更新");

        // 4) 留空 = 清除，并解开手动标记
        let upd3 = db.set_photo_location(1, "D:/a/noloc.jpg", "  ").unwrap();
        assert_eq!(upd3.location, None);
        let row = db.get_photo_content_by_path("D:/a/noloc.jpg", 1).unwrap().unwrap();
        assert_eq!(row.location, None);
    }

    /// FEAT-280：多选批量设置地点（只对无地点的生效）+ 相册绑定地点
    #[test]
    fn batch_set_location_only_empty_and_album_binding() {
        let db = mem_db();
        // 同一相册两张：a 已有地点，b 无地点
        let mut a = sample_rec("H1", "D:/a/1.jpg");
        a.location = Some("北京市".into());
        a.lat = None;
        a.lon = None;
        let mut b = sample_rec("H2", "D:/a/2.jpg");
        b.location = None;
        b.lat = None;
        b.lon = None;
        db.upsert_photo_contents(&[a, b]).unwrap();

        // 多选：只对无地点生效；已有地点跳过；无扫描记录计入 missing
        let out = db
            .batch_set_photo_location(
                1,
                &[
                    "D:/a/1.jpg".into(),
                    "D:/a/2.jpg".into(),
                    "D:/a/missing.jpg".into(),
                ],
                "四川省\\成都市",
                true,
            )
            .unwrap();
        assert_eq!(out.location.as_deref(), Some("四川省 · 成都市"));
        assert_eq!((out.updated, out.skipped, out.missing), (1, 1, 1));
        let r1 = db.get_photo_content_by_path("D:/a/1.jpg", 1).unwrap().unwrap();
        assert_eq!(r1.location.as_deref(), Some("北京市"), "已有地点不覆盖");
        let r2 = db.get_photo_content_by_path("D:/a/2.jpg", 1).unwrap().unwrap();
        assert_eq!(r2.location.as_deref(), Some("四川省 · 成都市"));
        assert!(r2.lat.is_some() && r2.lon.is_some(), "应回写区域坐标");

        // 相册绑定地点：相册内无地点的照片用相册地点，有地点的不动
        let mut c = sample_rec("H3", "D:/a/3.jpg");
        c.location = None;
        c.lat = None;
        c.lon = None;
        db.upsert_photo_content(&c).unwrap();
        let bind = db.apply_album_location_to_photos(1, 1, "四川达州").unwrap();
        assert_eq!(bind.location.as_deref(), Some("四川省 · 达州市"));
        assert_eq!(bind.updated, 1, "只给无地点的 c 绑定");
        assert_eq!(bind.skipped, 2, "已有地点的 a/b 跳过");
        let r3 = db.get_photo_content_by_path("D:/a/3.jpg", 1).unwrap().unwrap();
        assert_eq!(r3.location.as_deref(), Some("四川省 · 达州市"));
        assert!(r3.lat.is_some() && r3.lon.is_some());
        assert_eq!(
            db.get_photo_content_by_path("D:/a/1.jpg", 1)
                .unwrap()
                .unwrap()
                .location
                .as_deref(),
            Some("北京市")
        );
        // 空地点 = 未绑定 → 报错（不批量写空）
        assert!(db.apply_album_location_to_photos(1, 1, "  ").is_err());
    }

    #[test]
    fn upsert_dedup_by_hash_second_wins() {
        let db = mem_db();
        let r1 = sample_rec("HASH1", "/x/a.jpg");
        db.upsert_photo_content(&r1).unwrap();
        // 同哈希二次扫描 → 覆盖，不新增行
        let r2 = PhotoContentRecord { label: Some("labrador".into()), ..r1 };
        db.upsert_photo_content(&r2).unwrap();
        // content 仍含 "狗"，应命中 1 行，且 label 为二次扫描结果
        let hits = db.search_photo_content("狗", 1, None).unwrap();
        assert_eq!(hits.len(), 1, "同哈希应只保留一行（二次结果覆盖）");
        assert_eq!(hits[0].label.as_deref(), Some("labrador"));
        // 不同哈希 → 独立一行
        db.upsert_photo_content(&sample_rec("HASH2", "/x/b.jpg")).unwrap();
        let all = db.search_photo_content("狗", 1, None).unwrap();
        assert_eq!(all.len(), 2);
    }

    /// FEAT-SEM：组合扫描勾 AI 不勾影调（tone 字段 None）时，已有影调不被清 NULL；
    /// 重新勾影调后以最新扫描值为准
    #[test]
    fn upsert_keeps_existing_tone_when_none() {
        let db = mem_db();
        let r1 = sample_rec("HASH1", "/x/a.jpg"); // tone: low-key / 72.0
        db.upsert_photo_content(&r1).unwrap();
        // 二次扫描：影调未勾选 → tone 字段 None；AI label 变化照常覆盖
        // `owns.tone=false` 才是「本轮没做影调」的正确表达（不是「做了但结果为空」）
        let r2 = PhotoContentRecord {
            label: Some("new-label".into()),
            tone_type: None,
            avg_luma: None,
            owns: FieldGroups { ai: true, exif: true, tone: false },
            ..r1
        };
        db.upsert_photo_content(&r2).unwrap();
        let hits = db.search_photo_content("狗", 1, None).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].label.as_deref(), Some("new-label"), "AI 字段应照常覆盖");
        let (tone, luma): (Option<String>, Option<f64>) = db
            .conn
            .query_row(
                "SELECT tone_type, avg_luma FROM photo_content_scan WHERE photo_hash='HASH1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(tone.as_deref(), Some("low-key"), "未勾影调应保留原值");
        assert_eq!(luma, Some(72.0), "未勾影调应保留原亮度");
        // 三次扫描：重新勾影调 → 以最新扫描值为准（owns.tone 回到 true）
        let r3 = PhotoContentRecord {
            tone_type: Some("high-key".into()),
            avg_luma: Some(200.0),
            owns: FieldGroups { ai: true, exif: true, tone: true },
            ..r2
        };
        db.upsert_photo_content(&r3).unwrap();
        let (tone, luma): (Option<String>, Option<f64>) = db
            .conn
            .query_row(
                "SELECT tone_type, avg_luma FROM photo_content_scan WHERE photo_hash='HASH1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(tone.as_deref(), Some("high-key"));
        assert_eq!(luma, Some(200.0));
    }


    /// FEAT-237b：批量写回必须保持 COALESCE 语义（只跑一条腿时不得把另一条腿写成空）
    #[test]
    fn junk_metrics_batch_write_is_coalesced() {
        let db = mem_db();
        db.upsert_photo_contents(&[sample_rec("b1", "/b/1.jpg"), sample_rec("b2", "/b/2.jpg")])
            .unwrap();

        // 第一轮：两条腿都产出
        let n = db
            .update_junk_metrics_batch(&[
                JunkMetricsPatch {
                    path: "/b/1.jpg",
                    person_partial: Some(true),
                    eyes_closed_ratio: Some(0.6),
                    face_blur_avg: Some(20.0),
                    sharpness: Some(12.0),
                    avg_luma: Some(30.0),
                    tone_type: Some("low-key"),
                },
                JunkMetricsPatch {
                    path: "/b/2.jpg",
                    person_partial: None,
                    eyes_closed_ratio: None,
                    face_blur_avg: None,
                    sharpness: Some(120.0),
                    avg_luma: None,
                    tone_type: None,
                },
            ])
            .unwrap();
        assert_eq!(n, 2, "两行都应被更新");

        // 第二轮：只补人脸（影调项 None）→ 清晰度必须保留
        db.update_junk_metrics_batch(&[JunkMetricsPatch {
            path: "/b/2.jpg",
            person_partial: Some(false),
            eyes_closed_ratio: Some(0.0),
            face_blur_avg: Some(88.0),
            sharpness: None,
            avg_luma: None,
            tone_type: None,
        }])
        .unwrap();
        let (sharp, face): (Option<f64>, Option<f64>) = db
            .conn
            .query_row(
                "SELECT sharpness, face_blur_avg FROM photo_content_scan WHERE path='/b/2.jpg'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(sharp, Some(120.0), "COALESCE 必须保留上一轮补上的清晰度");
        assert_eq!(face, Some(88.0));

        // 空批次：不发 SQL、不报错
        assert_eq!(db.update_junk_metrics_batch(&[]).unwrap(), 0);
    }

    /// FEAT-237b：影调口径迁移幂等，且只动历史 PascalCase 值
    #[test]
    fn migrate_tone_type_kebab_is_idempotent() {
        let db = mem_db();
        let mut legacy = sample_rec("L1", "/t/legacy.jpg");
        legacy.tone_type = Some("LowKey".into());
        let mut modern = sample_rec("N1", "/t/new.jpg");
        modern.tone_type = Some("mid-key".into());
        db.upsert_photo_contents(&[legacy, modern]).unwrap();

        assert_eq!(db.migrate_tone_type_kebab().unwrap(), 1, "只应改一行历史值");
        let v: Option<String> = db
            .conn
            .query_row(
                "SELECT tone_type FROM photo_content_scan WHERE path='/t/legacy.jpg'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(v.as_deref(), Some("low-key"));
        // 第二次跑不得再改任何行（幂等）
        assert_eq!(db.migrate_tone_type_kebab().unwrap(), 0);
    }

    ///
    /// - 勾 AI（owns.ai=true）：person_partial / eyes_closed_ratio / face_blur_avg 直接覆盖
    ///   （含写空——「本次做了但无人脸」≠「没做」，必须把上次的旧值清掉）
    /// - 不勾 AI：三个指标 COALESCE 保留旧值，绝不被非 AI 分支清掉
    /// - sharpness 随影调腿（owns.tone），纪律同上
    #[test]
    fn junk_metric_upsert_follows_owns_groups() {
        let db = mem_db();
        // 第一次：AI + 影调全勾，写入指标
        let mut r1 = sample_rec("HASH1", "/x/a.jpg");
        r1.person_partial = Some(true);
        r1.eyes_closed_ratio = Some(0.8);
        r1.face_blur_avg = Some(35.0);
        r1.sharpness = Some(90.0);
        db.upsert_photo_content(&r1).unwrap();

        // 第二次：只勾 EXIF（非 AI 分支），指标字段全为 None —— 不得清掉旧值
        let r2 = PhotoContentRecord {
            person_partial: None,
            eyes_closed_ratio: None,
            face_blur_avg: None,
            sharpness: None,
            owns: FieldGroups { ai: false, exif: true, tone: false },
            ..r1.clone()
        };
        db.upsert_photo_content(&r2).unwrap();
        let (pp, ecr, fba, sh): (Option<bool>, Option<f64>, Option<f64>, Option<f64>) = db
            .conn
            .query_row(
                "SELECT person_partial, eyes_closed_ratio, face_blur_avg, sharpness
                 FROM photo_content_scan WHERE photo_hash='HASH1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .unwrap();
        assert_eq!(pp, Some(true), "未勾 AI 不得清掉 person_partial");
        assert_eq!(ecr, Some(0.8), "未勾 AI 不得清掉 eyes_closed_ratio");
        assert_eq!(fba, Some(35.0), "未勾 AI 不得清掉 face_blur_avg");
        assert_eq!(sh, Some(90.0), "未勾影调不得清掉 sharpness");

        // 第三次：AI + 影调全勾但结果为空（无人脸/未测）——声明拥有必须真的写空
        let r3 = PhotoContentRecord {
            person_partial: Some(false),
            eyes_closed_ratio: None,
            face_blur_avg: None,
            sharpness: None,
            owns: FieldGroups::ALL,
            ..r1.clone()
        };
        db.upsert_photo_content(&r3).unwrap();
        let (pp, ecr, sh): (Option<bool>, Option<f64>, Option<f64>) = db
            .conn
            .query_row(
                "SELECT person_partial, eyes_closed_ratio, sharpness
                 FROM photo_content_scan WHERE photo_hash='HASH1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap();
        assert_eq!(pp, Some(false), "声明拥有 → 空结果必须真的写空");
        assert_eq!(ecr, None, "声明拥有 → 空结果必须真的写空");
        assert_eq!(sh, None, "声明拥有 → 空结果必须真的写空");
    }

    /// FEAT-237 补分析：窄口径 UPDATE 只动 6 个指标列，**绝不动 AI/EXIF 列**。
    ///
    /// 这是本功能最危险的一处：补分析跑的是同一套模型，但它只想要质量指标。
    /// 若误用 upsert_photo_contents，AI 组会被判为「本次拥有」，
    /// category/label/person_ids 会被 None 覆盖 —— BUG-2026-0910-007 的事故形态。
    #[test]
    fn update_junk_metrics_never_touches_ai_columns() {
        let db = mem_db();
        let mut rec = sample_rec("HASH1", "/alb1/a.jpg");
        rec.category = Some("person".into());
        rec.label = Some("狗".into());
        rec.person_ids = Some("[1,2]".into());
        rec.person_count = 2;
        db.upsert_photo_content(&rec).unwrap();

        // 只补影调 + 人脸指标
        let n = db
            .update_junk_metrics(
                "/alb1/a.jpg",
                Some(true),
                Some(0.75),
                Some(28.0),
                Some(150.0),
                Some(40.0),
                Some("low-key"),
            )
            .unwrap();
        assert_eq!(n, 1, "已存在的行必须被更新");

        let (cat, label, pids, pcount): (Option<String>, Option<String>, Option<String>, i64) = db
            .conn()
            .query_row(
                "SELECT category, label, person_ids, person_count FROM photo_content_scan WHERE photo_hash='HASH1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .unwrap();
        assert_eq!(cat.as_deref(), Some("person"), "补分析不得清掉 category");
        assert_eq!(label.as_deref(), Some("狗"), "补分析不得清掉 label");
        assert_eq!(pids.as_deref(), Some("[1,2]"), "补分析不得清掉 person_ids");
        assert_eq!(pcount, 2, "补分析不得清掉 person_count");

        let (pp, ecr, fba, sh, luma, tone): (
            Option<i64>, Option<f64>, Option<f64>, Option<f64>, Option<f64>, Option<String>,
        ) = db
            .conn()
            .query_row(
                "SELECT person_partial, eyes_closed_ratio, face_blur_avg, sharpness, avg_luma, tone_type
                   FROM photo_content_scan WHERE photo_hash='HASH1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?, r.get(5)?)),
            )
            .unwrap();
        assert_eq!(pp, Some(1), "true → 1");
        assert_eq!(ecr, Some(0.75));
        assert_eq!(fba, Some(28.0));
        assert_eq!(sh, Some(150.0));
        assert_eq!(luma, Some(40.0));
        assert_eq!(tone.as_deref(), Some("low-key"), "tone_type 必须是 kebab-case");
    }

    /// FEAT-237 补分析：只补一条腿时，另一条腿的旧值必须保留（COALESCE 语义）
    #[test]
    fn update_junk_metrics_coalesce_keeps_untested() {
        let db = mem_db();
        db.upsert_photo_content(&sample_rec("HASH1", "/alb1/a.jpg")).unwrap();
        // 第一轮：补全部
        db.update_junk_metrics(
            "/alb1/a.jpg",
            Some(false),
            Some(0.0),
            Some(60.0),
            Some(200.0),
            Some(120.0),
            Some("mid-key"),
        )
        .unwrap();
        // 第二轮：只补 sharpness（其余传 None）
        let n = db
            .update_junk_metrics("/alb1/a.jpg", None, None, None, Some(90.0), None, None)
            .unwrap();
        assert_eq!(n, 1);
        let (pp, ecr, fba, sh, luma): (
            Option<i64>, Option<f64>, Option<f64>, Option<f64>, Option<f64>,
        ) = db
            .conn()
            .query_row(
                "SELECT person_partial, eyes_closed_ratio, face_blur_avg, sharpness, avg_luma
                   FROM photo_content_scan WHERE photo_hash='HASH1'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
            )
            .unwrap();
        assert_eq!(sh, Some(90.0), "本次测到的要覆盖");
        assert_eq!(pp, Some(0), "None 必须保留旧值，不得写成 NULL");
        assert_eq!(ecr, Some(0.0));
        assert_eq!(fba, Some(60.0));
        assert_eq!(luma, Some(120.0));
    }

    /// FEAT-237 补分析：缺指标候选集的口径（排除截图/文字类，含有人物但没跑人脸腿）
    #[test]
    fn list_missing_junk_metrics_scope() {
        let db = mem_db();
        // 1. 全缺 → 入选
        let mut a = sample_rec("HA", "/alb1/a.jpg");
        a.sharpness = None;
        a.avg_luma = None;
        db.upsert_photo_content(&a).unwrap();
        // 2. 指标齐全 → 不入选
        let mut b = sample_rec("HB", "/alb1/b.jpg");
        b.sharpness = Some(100.0);
        b.avg_luma = Some(100.0);
        b.face_blur_avg = Some(50.0);
        b.person_count = 1;
        db.upsert_photo_content(&b).unwrap();
        // 3. 截图 → 排除（即便缺指标）
        let mut c = sample_rec("HC", "/alb1/c.jpg");
        c.category = Some("screenshot".into());
        c.sharpness = None;
        c.avg_luma = None;
        db.upsert_photo_content(&c).unwrap();
        // 4. 有人物但没跑人脸腿 → 入选
        let mut d = sample_rec("HD", "/alb1/d.jpg");
        d.sharpness = Some(100.0);
        d.avg_luma = Some(100.0);
        d.face_blur_avg = None;
        d.person_count = 2;
        db.upsert_photo_content(&d).unwrap();

        let got = db.list_paths_missing_junk_metrics(1, 0).unwrap();
        assert!(got.contains(&"/alb1/a.jpg".to_string()), "全缺的必须入选");
        assert!(got.contains(&"/alb1/d.jpg".to_string()), "有人物缺人脸指标的必须入选");
        assert!(!got.contains(&"/alb1/b.jpg".to_string()), "指标齐全的不该入选");
        assert!(!got.contains(&"/alb1/c.jpg".to_string()), "截图必须排除");
    }

    #[test]
    fn search_scope_user_and_album() {
        let db = mem_db();
        db.upsert_photo_content(&sample_rec("A", "/alb1/a.jpg")).unwrap();
        // 用户隔离：user_id=2 看不到
        assert!(db.search_photo_content("狗", 2, None).unwrap().is_empty());
        // 单相册范围：album_id=2 看不到 album_id=1 的记录
        assert!(db.search_photo_content("狗", 1, Some(2)).unwrap().is_empty());
        // 正确范围命中
        let hits = db.search_photo_content("狗", 1, Some(1)).unwrap();
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].path, "/alb1/a.jpg");
    }

    #[test]
    fn delete_album_content() {
        let db = mem_db();
        db.upsert_photo_content(&sample_rec("A", "/alb1/a.jpg")).unwrap();
        db.delete_album_content(1).unwrap();
        assert!(db.search_photo_content("狗", 1, None).unwrap().is_empty());
    }

    /// FEAT-036 + BUG-2026-0909-001：按相册目录前缀统计已入库照片数。
    /// 父子相册共享照片时各自都应显示完整覆盖（行归属谁不影响计数）。
    #[test]
    fn count_scanned_by_prefix_covers_shared_subtrees() {
        let db = mem_db();
        // 父相册 1（/alb1）目录树下 3 张：2 张归属 1，1 张归属子相册 4；相册 2 无记录
        db.upsert_photo_content(&sample_rec("A", "/alb1/a.jpg")).unwrap();
        db.upsert_photo_content(&sample_rec("B", "/alb1/sub/b.jpg")).unwrap();
        let mut rc = sample_rec("C", "/alb1/sub/c.jpg");
        rc.album_id = Some(4);
        db.upsert_photo_content(&rc).unwrap();
        let mut rd = sample_rec("D", "/alb3/d.jpg");
        rd.album_id = Some(3);
        db.upsert_photo_content(&rd).unwrap();

        let pairs = vec![
            (1i64, "/alb1".to_string()),
            (4i64, "/alb1/sub".to_string()),
            (2i64, "/alb2".to_string()),
            (3i64, "/alb3".to_string()),
        ];
        let map = db.count_scanned_by_prefix(1, &pairs).unwrap();
        // 父相册 1：目录树下 3 行（A/B/C），无论行归属 album 1 还是子相册 4
        assert_eq!(map.get(&1), Some(&3), "父相册应按目录子树统计到 3 张");
        // 子相册 4：自己的子树 2 行（B/C）
        assert_eq!(map.get(&4), Some(&2));
        // 相册 2 无记录 → 0；相册 3 → 1
        assert_eq!(map.get(&2), Some(&0));
        assert_eq!(map.get(&3), Some(&1));

        // 分隔符兜底：/alb11 不该被计入 /alb1（前缀必须以分隔符结尾）
        db.upsert_photo_content(&sample_rec("E", "/alb11/e.jpg")).unwrap();
        let map2 = db.count_scanned_by_prefix(1, &pairs).unwrap();
        assert_eq!(map2.get(&1), Some(&3), "/alb11 不该被计入 /alb1");

        // 其他用户看不到
        let map_u2 = db.count_scanned_by_prefix(2, &pairs).unwrap();
        assert_eq!(map_u2.get(&1), Some(&0));
    }

    /// BUG-2026-1122-005：同一路径被记了两行（路径写法/mtime 漂移）时，
    /// 页面读数必须按路径去重，且能一键清掉多余行。
    ///
    /// 真实症状：相册 25384 张照片、页头「已入库 60585」——那个数原先是
    /// Σ 每册前缀统计，行数一旦多于照片数就会超过 100%。
    #[test]
    fn scan_totals_and_prune_duplicate_paths() {
        let db = mem_db();
        // 同一张照片两条不同哈希的行（模拟 mtime / 路径写法漂移）
        db.upsert_photo_content(&sample_rec("H1", "/alb1/a.jpg")).unwrap();
        db.upsert_photo_content(&sample_rec("H2", "/alb1/a.jpg")).unwrap();
        // 另一张正常照片
        db.upsert_photo_content(&sample_rec("H3", "/alb1/b.jpg")).unwrap();

        let t = db.scan_library_totals(1).unwrap();
        assert_eq!(t.rows, 3, "行数把同一路径的两行都算进去");
        assert_eq!(t.paths, 2, "页面读数必须按路径去重");
        assert_eq!(t.duplicate_rows, 1);

        // 其他用户的口径互不影响
        let other = db.scan_library_totals(2).unwrap();
        assert_eq!(other.paths, 0);

        let removed = db.prune_duplicate_scan_rows(1).unwrap();
        assert_eq!(removed, 1, "只清掉同一路径里较旧的那一行");
        let after = db.scan_library_totals(1).unwrap();
        assert_eq!(after.rows, 2);
        assert_eq!(after.paths, 2);
        assert_eq!(after.duplicate_rows, 0);

        // 保留的是**最新**一行（H2），不是任意一行
        let kept: String = db
            .conn
            .query_row(
                "SELECT photo_hash FROM photo_content_scan WHERE path = '/alb1/a.jpg'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(kept, "H2");
    }

    /// 构造「FTS5 索引与主表失步」状态：主表保留数据，索引被替换为空表
    ///
    /// 还原旧库升级场景：FTS5（commit 0f1e1ff）晚于 photo_content_fts 所属主表引入，
    /// 旧库主表已有数据而索引为空。此处不经过 `init_content_schema`，
    /// 以免其自带的启动自愈把索引提前修好。
    fn desync_fts_index(db: &Database) {
        db.conn.execute_batch("DROP TABLE photo_content_fts;").unwrap();
        db.conn
            .execute_batch(
                "CREATE VIRTUAL TABLE photo_content_fts USING fts5(
                    photo_hash,
                    content,
                    tokenize='porter unicode61',
                    content='photo_content_scan',
                    content_rowid='id'
                );",
            )
            .unwrap();
    }

    /// 锁定根因：索引失步后，未经自愈的写入确实抛 SQLITE_CORRUPT_VTAB(267)
    ///
    /// 这正是「全局照片扫描入库」报 `database disk image is malformed` 的直接来源：
    /// 二次扫描走 `ON CONFLICT DO UPDATE` → 触发 'delete' 未命中索引 → 整批事务回滚。
    #[test]
    fn fts_desync_write_reports_corrupt_vtab() {
        let db = mem_db();
        db.upsert_photo_content(&sample_rec("H1", "/x/a.jpg")).unwrap();
        desync_fts_index(&db);

        let again = PhotoContentRecord {
            label: Some("labrador".into()),
            ..sample_rec("H1", "/x/a.jpg")
        };
        let err = db
            .upsert_photo_contents_inner(std::slice::from_ref(&again))
            .expect_err("索引失步时写入应失败");
        assert!(
            is_fts_corrupt(&err),
            "期望 SQLITE_CORRUPT_VTAB(267)，实际: {err:?}"
        );
    }

    /// 写入路径自愈：索引失步时重建索引并重试，入库不失败
    #[test]
    fn upsert_self_heals_when_fts_index_desynced() {
        let db = mem_db();
        db.upsert_photo_content(&sample_rec("H1", "/x/a.jpg")).unwrap();
        desync_fts_index(&db);

        // 二次扫描同一哈希 → 走 ON CONFLICT DO UPDATE → 触发 'delete' 未命中索引
        let again = PhotoContentRecord {
            label: Some("labrador".into()),
            ..sample_rec("H1", "/x/a.jpg")
        };
        db.upsert_photo_contents(std::slice::from_ref(&again))
            .expect("索引失步应自愈重试，不应抛 CORRUPT_VTAB");

        // 自愈后索引已重建：搜索命中且为二次扫描结果
        let hits = db.search_photo_content("狗", 1, None).unwrap();
        assert_eq!(hits.len(), 1, "重建索引后应能搜到该照片");
        assert_eq!(hits[0].label.as_deref(), Some("labrador"));
    }

    /// 启动自愈：`repair_fts_index` 检测失步并重建，后续写入恢复正常
    #[test]
    fn repair_fts_index_rebuilds_when_desynced() {
        let db = mem_db();
        db.upsert_photo_content(&sample_rec("H1", "/x/a.jpg")).unwrap();
        desync_fts_index(&db);

        db.repair_fts_index().expect("失步索引应重建成功");

        // 重建后可直接写入（不再触发 'delete' 未命中）
        let again = PhotoContentRecord {
            label: Some("labrador".into()),
            ..sample_rec("H1", "/x/a.jpg")
        };
        db.upsert_photo_contents_inner(std::slice::from_ref(&again))
            .expect("重建后写入应正常");
        // 主表幂等：仍是 1 行
        let total: i64 = db
            .conn
            .query_row("SELECT COUNT(*) FROM photo_content_scan", [], |r| r.get(0))
            .unwrap();
        assert_eq!(total, 1);
    }

    /// 索引正常时 `repair_fts_index` 应为空操作（不误伤已有索引、不重建）
    #[test]
    fn repair_fts_index_noop_when_healthy() {
        let db = mem_db();
        db.upsert_photo_content(&sample_rec("H1", "/x/a.jpg")).unwrap();
        db.repair_fts_index().unwrap();
        // 重建会改动索引，但主表数据不变、搜索仍命中
        let hits = db.search_photo_content("狗", 1, None).unwrap();
        assert_eq!(hits.len(), 1);
    }
}
