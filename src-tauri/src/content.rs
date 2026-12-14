//! 内容扫描服务层（FEAT-022：AI 内容扫描入库 + 照片智能搜索）
//!
//! 职责：
//! 1. `scan_album_content`：对相册执行 AI 内容识别（复用 `vision` 微服务）+ EXIF
//!    提取（复用 `photo_scan`），为每张照片计算唯一哈希（路径+大小+修改时间），
//!    按哈希 upsert 落库（二次扫描以二次结果为准）。
//! 2. `search_photo_content`：按关键词搜索照片内容（群相册全局 / 单相册内部，范围由
//!    `album_id` 决定），复用 `db::content` 持久层。
//!
//! 解耦原则（C4，文件不过重）：
//! - 持久化（建表/写入/查询）全部在 `db::content`，本模块只做编排
//! - 识别/EXIF 分别复用 `vision` / `photo_scan`，不重复实现
//! - 命令定义为薄壳（`commands` 子模块），`lib.rs` 仅注册
//! - 接入公共 logger 出入口日志（CS2）

use std::collections::HashMap;
use std::path::Path;
use std::sync::{Arc, Mutex};
use std::time::UNIX_EPOCH;

use serde::{Deserialize, Serialize};
use tauri::Emitter;

use crate::db::{SEM_LANE_DESC, SEM_LANE_IMG};
use crate::vecindex::LaneRank;
use crate::AppState;

use crate::db::PhotoContentRecord;

// 语义向量缓存（`EmbedCacheEntry` / `EMBED_CACHE`）现定义在下方 `image_index` 旁边，
// 与「取索引」逻辑同处一段 —— 改缓存形状时不用在文件两头来回跳。

/// 扫描单飞锁：同一时刻只允许一个 `scan_album_combined` 在跑。
///
/// 为什么后端还要再管一次（前端已有 `job.running` 守卫）：前端的守卫是 **JS 内存状态**，
/// 只在同一个 Pinia 实例内有效—— 多开一个窗口、页面重新加载、两个 app 进程并存时，
/// 各自的 `running` 都是 false，互相看不见。实测事故（BUG-2026-1027-006）：
/// album=126 的 776 张照片被完整扫了两遍（205s + 147s），第二遍正好在第一次的
/// 收尾阶段启动，UI 还显示「扫描中」，用户完全无从察觉。
static SCAN_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
/// 当前正在扫描的相册 id（0 = 空闲）—— 只用于把拒绝原因说清楚
static SCAN_ALBUM: std::sync::atomic::AtomicI64 = std::sync::atomic::AtomicI64::new(0);

/// 扫描占位槽的清道夫：无论正常返回还是提前 `?` 退出，都会把 SCAN_ALBUM 归零
struct ScanSlotGuard;
impl Drop for ScanSlotGuard {
    fn drop(&mut self) {
        SCAN_ALBUM.store(0, std::sync::atomic::Ordering::SeqCst);
    }
}

/// 语义召回置信度默认阈值
///
/// ⚠️ FEAT-155 起这个常量**不再用作召回闸**。旧实现用一个绝对余弦（0.30 → 0.45）
/// 同时卡图像塔与描述塔，但两路的余弦绝对尺度差了一倍以上（本机实测：图像塔全库
/// 中位 0.325、p99 0.392，「自行车」最像的那张只有 0.4501；描述塔全库中位 0.645，
/// 「2019年6月」这种模板描述就 0.7104）：
/// - 对图像塔，0.45 落在真命中簇的尾部 —— 一条 query 只能过 0~2 张；
/// - 对描述塔，0.45 放过 99% 的行 —— 单路候选直接打满上限，整页被同分项占满。
///
/// 现在召回改用 `rank_rel` 的**分路相对相关度**（见 [`crate::vecindex::LaneRank`]），
/// 这个常量只保留为调用方显式传参时的**相对下限**默认值（语义已变，故重命名）。
pub const SEMANTIC_REL_FLOOR_DEFAULT: f64 = 0.005;
/// 单路相关度峰值低于此值 → 该路对这条 query 没有可信命中（整路不参与融合）
///
/// 依据：本机实测正例（「自行车」）的 rel 峰值为 0.125；无意义 query 的峰值只有
/// 噪声级（0.01~0.02）。取 0.02 是「宁可这次不出语义结果，也不推噪声」的界线。
pub const SEMANTIC_LANE_MIN_LIFT: f64 = 0.02;
/// 图像路候选池（FEAT-155）
///
/// 只决定「谁来参与 RRF」，不决定展示条数（展示由调用方 `limit` 定）。
/// 图像塔是物体词的主路，给到 300（≈ 一页）；描述塔是兜底路，给到 200 且叠加折叠。
pub const SEMANTIC_IMG_CANDIDATES: usize = 300;
/// 描述路候选池（FEAT-155：原 600，折叠后不需要那么大）
pub const SEMANTIC_DESC_CANDIDATES: usize = 200;
/// 物体词 query 下，同一段描述文本最多允许进入候选池的张数（FEAT-155）
const DESC_FOLD_PER_TEXT_OBJECT: usize = 2;
/// RRF 融合常数（标准取值 60）
const RRF_K: f64 = 60.0;

/// query 类型（FEAT-155）：决定三路权重与描述路是否折叠
///
/// 只在「同一个绝对阈值卡两路」被废弃后才有意义：像不像由像素回答的 query，
/// 与「日期/地点/文档名」这种像素里根本不存在的 query，主路不是同一条。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum QueryKind {
    /// 日期（2024年 / 6月 / 春天 / 去年）
    Date,
    /// 地点（省市区县镇村路街 / 景区 / 旅游）
    Place,
    /// 文档类（文档 / 截图 / 发票 / 合同 / 扫描）
    Document,
    /// 其他一律当物体词（自行车 / 火锅 / 猫）
    Object,
}

impl QueryKind {
    pub fn as_str(&self) -> &'static str {
        match self {
            QueryKind::Date => "date",
            QueryKind::Place => "place",
            QueryKind::Document => "document",
            QueryKind::Object => "object",
        }
    }
}

/// query 分类（纯函数，无 IO）
///
/// 与 `python/bench/eval_search_quality.py::query_kind` **必须同口径** —— 评测台离线
/// 复算的是同一套规则，两边改一处必须改另一处（`query_kind_matches_eval_script` 单测
/// 把这批样例钉住）。用 `contains` 而不是正则：整个项目没引 `regex` 依赖，
/// 这几个词表已经足够覆盖中文 query 的常见结构。
pub fn query_kind(q: &str) -> QueryKind {
    let q = q.trim().to_lowercase();
    if q.is_empty() {
        return QueryKind::Object;
    }
    // 日期：4 位年 / N月 / 四季 / 相对时间
    let is_date = q.contains('年')
        && q.chars().any(|c| c.is_ascii_digit())
        || (q.contains('月') && q.chars().any(|c| c.is_ascii_digit()))
        || ["春天", "夏天", "秋天", "冬天", "今天", "昨天", "今年", "去年", "前天"]
            .iter()
            .any(|w| q.contains(w));
    if is_date {
        return QueryKind::Date;
    }
    // 地点：行政区划后缀 / 常见场所词
    const PLACE_MARKS: &[&str] = &[
        "省", "市", "区", "县", "镇", "村", "路", "街", "大道", "景区", "公园", "广场", "广州",
        "旅游",
    ];
    if PLACE_MARKS.iter().any(|w| q.contains(w)) {
        return QueryKind::Place;
    }
    // 文档
    const DOC_MARKS: &[&str] = &[
        "文档", "文件", "截图", "发票", "合同", "证件", "票据", "扫描", "paper", "document",
    ];
    if DOC_MARKS.iter().any(|w| q.contains(w)) {
        return QueryKind::Document;
    }
    QueryKind::Object
}

/// 三路权重 `(图像路, 描述路)`（FEAT-155；关键字路恒 1.0）
///
/// 物体词：像不像由像素回答 → 图像 1.0，描述降为兜底 0.2（它的余弦主要来自日期/地点
/// 这类模板文本，对物体词基本是噪声）。
/// 结构化（日期/地点/文档）：日期、地点、文档名都不在像素里 → 图像降为 0.2，描述 0.5
/// （关键字路仍以 1.0 主导精确匹配，比如「文档」有 3969 张内容命中）。
///
/// 图像路也要降权的原因（实测）：图像路每页都给 300 条候选，若它恒为 1.0，那么
/// 「图像榜第 300 名」也压过「描述榜第 1 名」（1/361 > 0.5/61），结构化 query 会
/// 被 300 条像素噪声冲掉（「2019年6月」P@10 从 100% 掉到 10%）。
pub fn lane_weights(kind: QueryKind) -> (f64, f64) {
    match kind {
        QueryKind::Object => (1.0, 0.2),
        _ => (0.2, 0.5),
    }
}

/// 徽标取哪一路的相关度（FEAT-155「图像优先、描述兜底」）
///
/// 与 [`lane_weights`] 的主路一致：物体词先看图像路，结构化先看描述路；主路没命中
/// 才用另一路，且徽标会标出来源。
fn badge_lane(kind: QueryKind) -> &'static str {
    match kind {
        QueryKind::Object => SEM_LANE_IMG,
        _ => SEM_LANE_DESC,
    }
}

/// 查询文本 → 语义查询向量（L2 归一化）
///
/// FEAT-154：从「召回」里单独拆出来 —— 图像路与描述路用的是**同一个关键词**，
/// 旧代码两路各调一次 `/embed_text`（实测 45ms/次，外加一次服务 ensure）。
/// 现在整条搜索只编码一次，同一个向量喂给两路排名。
async fn semantic_query_vector(keyword: &str, app: &tauri::AppHandle) -> Result<Vec<f32>, String> {
    if crate::vision::semantic_backoff_active() {
        return Err("CLIP 服务暂不可用（退避中）".into());
    }
    let mut q = match crate::vision::embed_text_query(keyword, app).await {
        Ok(q) => {
            crate::vision::clear_semantic_down();
            q
        }
        Err(e) => {
            // 只有确定性失败（模型缺失 / 端口不通 / 组件过期）才进退避；
            // 「服务未就绪·加载中」这类可重试型失败只跳过本次——否则重启后 CLIP
            // 首次加载的一次 503 会把之后数十秒内所有搜索都锁成纯关键词，
            // 表现正是「向量在库里却搜不出来」（BUG-2026-0920-008）
            crate::vision::note_semantic_failure(&e);
            return Err(e);
        }
    };
    let qnorm = q.iter().map(|x| x * x).sum::<f32>().sqrt();
    if qnorm > 1e-6 {
        for x in q.iter_mut() {
            *x /= qnorm;
        }
    }
    Ok(q)
}

/// 图像向量索引内存缓存（user_id → (版本信号, 扁平索引)）
///
/// - 向量为服务端已 L2 归一化的 512 维 f32，检索端点积即余弦
/// - 版本信号 = photo_embeddings 的 (count, max_rowid)，任一变化（新扫描/删除）时懒重载
/// - FEAT-154：payload 由 `Vec<(hash, album, path, Vec<f32>)>` 换成 `VecIndex`
///   （连续 f32 + rayon 并行点积）。album/path 在打分路径上从来没被用过，
///   一并丢掉后内存不升反降（少了两万个 `Vec` 头与路径字符串）。
type EmbedCacheEntry = Arc<(crate::db::EmbeddingVersion, crate::vecindex::VecIndex)>;
static EMBED_CACHE: Mutex<Option<HashMap<i64, EmbedCacheEntry>>> = Mutex::new(None);

/// 取（或构建）图像向量索引：版本信号未变时零 IO
async fn image_index(
    app: &tauri::AppHandle,
    state: &tauri::State<'_, AppState>,
    user_id: i64,
) -> Result<EmbedCacheEntry, String> {
    // v5：按当前语义档位模型过滤 —— 换档后旧向量维度/空间不同，绝不能混用
    let model = crate::vision::clip_model_id(app).await?;
    let version = {
        let db = state.0.lock().map_err(|e| format!("{e}"))?;
        db.embedding_version(user_id, &model).map_err(|e| format!("{e}"))?
    };
    let cached: Option<EmbedCacheEntry> = {
        let cache = EMBED_CACHE.lock().map_err(|e| format!("{e}"))?;
        cache
            .as_ref()
            .and_then(|m| m.get(&user_id))
            .filter(|e| e.0 == version)
            .cloned()
    };
    if let Some(e) = cached {
        return Ok(e);
    }
    let list = {
        let db = state.0.lock().map_err(|e| format!("{e}"))?;
        db.load_all_embeddings(user_id, &model).map_err(|e| format!("{e}"))?
    };
    let rows = list.into_iter().map(|(hash, _album, _path, v)| (hash, v));
    let e: EmbedCacheEntry = Arc::new((version, crate::vecindex::VecIndex::from_rows(rows)));
    // 索引是 100MB 级的常驻内存（2.5 万张 × 512 维 f32），重建时留一行台账
    crate::logger::log_info(&format!(
        "[smart_search] 图像向量索引重载：{} 条 · 维度 {} · {:.1} MB",
        e.1.len(),
        e.1.dim(),
        e.1.heap_bytes() as f64 / 1048576.0
    ));
    if let Ok(mut cache) = EMBED_CACHE.lock() {
        cache.get_or_insert_with(HashMap::new).insert(user_id, e.clone());
    }
    Ok(e)
}

/// 图像向量排名（FEAT-155）：走分路相对相关度，不再用绝对余弦当召回闸
async fn image_rank(
    app: &tauri::AppHandle,
    state: &tauri::State<'_, AppState>,
    user_id: i64,
    q: &[f32],
    rel_floor: f64,
) -> Result<LaneRank, String> {
    let entry = image_index(app, state, user_id).await?;
    let idx = &entry.1;
    if idx.is_empty() {
        return Err("图像向量索引为空（请先勾选「语义向量」做一次扫描）".into());
    }
    // 图像塔不存在同文本折叠（一图一向量），max_per_group 传 0
    Ok(idx.rank_rel(
        q,
        SEMANTIC_IMG_CANDIDATES,
        rel_floor as f32,
        0,
        SEMANTIC_LANE_MIN_LIFT as f32,
    ))
}

/// 两路排名 + FTS 榜 → **一次**回表 → 三路加权 RRF 融合（FEAT-154 / FEAT-155）
///
/// 旧版每条路各自调一次 `lookup_hits_by_hashes(2000)`（内部 4 分片 × 2 张表 = 8 条 SQL），
/// 两路就是 16 条 SQL、两次结果构造。现在把两路 hash 取并集**只查一次**，
/// 再把命中回填到各自的排名序列里。
async fn fuse_ranked(
    fts: Vec<crate::db::SmartHit>,
    img: LaneRank,
    desc: LaneRank,
    kind: QueryKind,
    user_id: i64,
    state: &tauri::State<'_, AppState>,
) -> Result<Vec<crate::db::SmartHit>, String> {
    // 并集（保序去重）：图像路在前，描述路在后
    let mut union: Vec<String> = Vec::with_capacity(img.hits.len() + desc.hits.len());
    {
        let mut seen: std::collections::HashSet<&str> =
            std::collections::HashSet::with_capacity(img.hits.len() + desc.hits.len());
        for (h, _) in img.hits.iter().chain(desc.hits.iter()) {
            if seen.insert(h.as_str()) {
                union.push(h.clone());
            }
        }
    }
    let pairs = {
        let db = state.0.lock().map_err(|e| format!("{e}"))?;
        db.lookup_hits_keyed(user_id, &union)
            .map_err(|e| format!("{e}"))?
    };
    let map: HashMap<String, crate::db::SmartHit> = pairs.into_iter().collect();
    let lane = |ranked: Vec<(String, f32)>| -> Vec<(crate::db::SmartHit, f64)> {
        ranked
            .into_iter()
            .filter_map(|(h, rel)| map.get(&h).map(|hit| (hit.clone(), rel as f64)))
            .collect()
    };
    Ok(fuse_hits3_weighted(
        fts,
        lane(img.hits),
        lane(desc.hits),
        kind,
    ))
}

/// FEAT-067 步骤 5 + FEAT-155：三路**加权** RRF（FTS + 图像向量语义 + 描述向量语义）
///
/// 与旧版的差别：
/// 1. 语义两路各自乘自己的权重（[`lane_weights`]），而不再是「两路同权、位置定生死」；
/// 2. `rel` 是本路相对相关度，不是原始余弦 —— 写进 `semantic_rel` 并标出来源路，
///    不再把两路取 max 当一个可比的数展示；
/// 3. tie-break 补一条「主路优先」：同分时物体词优先图像命中、结构化优先描述命中，
///    保证同一页不会因为哈希次序而反复跳动。
///
/// `desc` 传空时行为等价于两路（且权重对 fused 后的排序无影响以外的副作用）。
fn fuse_hits3_weighted(
    fts: Vec<crate::db::SmartHit>,
    img: Vec<(crate::db::SmartHit, f64)>,
    desc: Vec<(crate::db::SmartHit, f64)>,
    kind: QueryKind,
) -> Vec<crate::db::SmartHit> {
    let (w_img, w_desc) = lane_weights(kind);
    let mut score: HashMap<String, f64> = HashMap::new();
    let mut rank: HashMap<String, usize> = HashMap::new();
    // (行, 图像路 rel, 描述路 rel)
    let mut by_path: HashMap<String, (crate::db::SmartHit, Option<f64>, Option<f64>)> = HashMap::new();
    for (i, h) in fts.into_iter().enumerate() {
        *score.entry(h.path.clone()).or_default() += 1.0 / (RRF_K + i as f64 + 1.0);
        rank.insert(h.path.clone(), i);
        by_path.insert(h.path.clone(), (h, None, None));
    }
    for (lane_weight, is_img, lane) in [(w_img, true, img), (w_desc, false, desc)] {
        for (i, (h, rel)) in lane.into_iter().enumerate() {
            *score.entry(h.path.clone()).or_default() += lane_weight / (RRF_K + i as f64 + 1.0);
            rank.entry(h.path.clone()).or_insert(usize::MAX);
            let e = by_path.entry(h.path.clone()).or_insert((h, None, None));
            if is_img {
                e.1 = Some(rel);
            } else {
                e.2 = Some(rel);
            }
        }
    }
    let primary = badge_lane(kind);
    let mut merged: Vec<(f64, usize, usize, crate::db::SmartHit)> = score
        .into_iter()
        .map(|(path, s)| {
            let (mut h, img_rel, desc_rel) = by_path.remove(&path).expect("path 已登记");
            // 徽标「图像优先、描述兜底」：主路有命中用主路，否则降到另一路
            let (rel, lane) = match (primary == SEM_LANE_IMG, img_rel, desc_rel) {
                (true, Some(v), _) => (Some(v), SEM_LANE_IMG),
                (true, None, Some(v)) => (Some(v), SEM_LANE_DESC),
                (false, _, Some(v)) => (Some(v), SEM_LANE_DESC),
                (false, Some(v), None) => (Some(v), SEM_LANE_IMG),
                _ => (None, primary),
            };
            h.semantic_rel = rel;
            h.semantic_lane = rel.map(|_| lane.to_string());
            // 旧调用方兼容：`semantic_score` 跟 `semantic_rel` 同值（语义已从「原始余弦」
            // 变为「本路相对相关度」，两个字段只是历史命名）
            h.semantic_score = rel;
            // tie-break：同分且同 RRF 名次时，先推本条 query 的**主路**命中
            let primary_hit = usize::from(lane == primary);
            (s, rank.get(&path).copied().unwrap_or(usize::MAX), primary_hit, h)
        })
        .collect();
    merged.sort_by(|a, b| {
        b.0.partial_cmp(&a.0)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then(a.1.cmp(&b.1))
            .then(b.2.cmp(&a.2))
            .then(a.3.path.cmp(&b.3.path))
    });
    merged.into_iter().map(|(_, _, _, h)| h).collect()
}

/// 支持向上游上报的扫描进度事件载荷
#[derive(Debug, Clone, Serialize)]
pub struct ContentScanProgress {
    pub current: usize,
    pub total: usize,
    pub file_name: String,
}

/// 一次内容扫描的报告
///
/// ⚠️ 字段口径（BUG-2026-0922-008）：
///
/// `total` 曾经是「本次处理/识别的张数」。增量差集引入后，这个含义在
/// 「已入库相册」上会退化成 0（差集为空），而前端表格按「共 N 张」展示 ——
/// 于是全局扫描完毕后，十几个明明有照片的相册全部显示「共 0 张」。
///
/// 现在把三件事拆开，各自只有一个含义，**不再复用**：
/// - `total`：**该相册目录内的图片总数**（不随增量模式变化，是稳定的「相册有多大」）
/// - `processed`：本次真正处理（识别/解码/写库）的张数 = 差集大小
/// - `skipped`：因已入库且文件未变化而跳过的张数
///
/// 恒等式（增量与全量均成立）：`total == processed + skipped`
///
/// 保留 `total` 为「目录总数」而非改名，是为了不破坏既有前端消费点；
/// `skipped` 用 `#[serde(default)]` 以兼容仅传三个字段的旧载荷。
#[derive(Debug, Clone, Serialize)]
pub struct ScanReport {
    /// 该相册目录内的图片总数（**不是**本次处理数）
    pub total: usize,
    /// 成功写入/更新的记录数
    pub written: usize,
    /// 识别失败（未落库）数
    pub failed: usize,
    /// 本次真正处理（进入识别/解码/写库）的张数 = 增量差集大小
    pub processed: usize,
    /// 因已入库且文件未变化而跳过的张数
    #[serde(default)]
    pub skipped: usize,
}

impl ScanReport {
    /// 由「相册目录总数 + 本次处理数」构造报告（其余字段各自传入）。
    ///
    /// 抽成构造函数而不是让每个分支各自手写字面量：上一轮的 bug 正是
    /// 「AI 分支填差集、非 AI 分支填写入数」这类**各写各的**造成的语义漂移。
    /// 统一入口后，`total`/`processed`/`skipped` 的三角关系只有一处实现，
    /// 单测可以直接断言恒等式（见 `scan_report_identity_holds`）。
    pub(crate) fn new(
        dir_total: usize,
        processed: usize,
        written: usize,
        failed: usize,
    ) -> ScanReport {
        // clamped：`processed` 由各分支独立统计，理论上可能因「缩略图失败重算」
        // 等边角情况略大于目录总数。宁可钳到 0 也不要出现负数溢出（usize 减法会 panic）。
        let skipped = dir_total.saturating_sub(processed);
        ScanReport {
            total: dir_total,
            written,
            failed,
            processed,
            skipped,
        }
    }
}

/// 合并语义腿（向量）的报告到主报告 —— 纯函数，便于单测
///
/// BUG-2026-0928-002：旧实现是 `written += written`，于是 412 张照片的相册在
/// 「入库」列里显示 **824**（实测日志：`total=412 written=824`）。两条腿写的是
/// **同一批照片的两个不同表**：
///   AI / EXIF 腿 → `photo_content_scan`（每张 1 行）
///   语义腿       → `photo_embeddings`（每张 1 条向量）
/// 相加既违反 `written <= total`（相册只有 412 张），也与本文件里
/// 「避免单独调用时出现 total < written 的矛盾报告」的自洽要求相左 ——
/// **它不是扫描了两遍**（日志里只有一次 `scan_album_combined`，
/// classify/embed 各汇总一次 412 张），只是两张表的行数被加在了一个叫「入库」的列上。
///
/// 口径：
/// - `written` 是**照片维度**的量（UI 列名「入库」）→ 取 max：两腿最多都只覆盖
///   同一批照片，取大者即「至少写入过一次」的照片数，且恒 `<= total`；
///   只跑语义时基线 written=0（非 AI 分支若 EXIF/影调都没勾则 0 条），max 也能取到 412。
/// - `failed` 是**任务维度**的量（内容失败与向量失败是两件事，任一都会影响用户）
///   → 保持相加。
/// - `total` / `processed` / `skipped` 是**相册目录**维度的量，两条腿跑的是同一份
///   差集，**绝不能**在这里累加（翻倍的教训见 BUG-2026-0922-008）。
pub(crate) fn merge_semantic_report(base: &mut ScanReport, sem: &ScanReport) {
    base.written = base.written.max(sem.written);
    base.failed += sem.failed;
}

/// 内容扫描命令返回值：报告 + 识别明细（供前端复用现有识别表格展示）
#[derive(Debug, Clone, Serialize)]
pub struct ScanOutcome {
    pub report: ScanReport,
    /// 本次识别的照片明细（含类别/细类/label/人物/耗时等，复用 `vision` 结果）
    pub results: Vec<crate::vision::VisionResult>,
}

// ---- FEAT-026：组合扫描 + 读表 + 条件搜索 ----

/// 组合扫描统一展示行：合并 EXIF / 影调 / AI 三类结果
#[derive(Debug, Clone, Serialize)]
pub struct UnifiedScanRow {
    pub file_name: String,
    pub path: String,
    // EXIF
    pub iso: Option<String>,
    pub aperture: Option<String>,
    pub shutter_speed: Option<String>,
    pub focal_length: Option<String>,
    pub shoot_time: Option<String>,
    pub iso_num: Option<u32>,
    pub focal_num: Option<f64>,
    pub aperture_num: Option<f64>,
    pub shutter_num: Option<f64>,
    // 影调
    pub tone_type: Option<String>,
    pub avg_luma: Option<f64>,
    // AI
    pub category: Option<String>,
    pub sub_category: Option<String>,
    pub label: Option<String>,
    pub confidence: Option<f64>,
    pub top3: Vec<crate::vision::VisionTopItem>,
    pub person_ids: Vec<String>,
    pub person_count: i64,
}

/// 组合扫描结果：报告 + 统一行
#[derive(Debug, Clone, Serialize)]
pub struct CombinedScanOutcome {
    pub report: ScanReport,
    pub rows: Vec<UnifiedScanRow>,
}

/// 内容搜索过滤条件（前端下拉/预设直接映射）
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ContentScanFilters {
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

/// 照片唯一哈希：路径 + 文件大小 + 修改时间（纳秒）组合，FNV-1a 64 位 → 16 位十六进制
///
/// - 不整读文件内容，快速稳定（跨进程/重启一致，可持久化去重）
/// - 二次扫描同哈希 → `db` 层 upsert 覆盖更新（以二次结果为准）
/// - 文件内容变化但大小/mtime 不变（极少）时可能不识别为新文件，可接受
pub(crate) fn photo_hash(path: &str, len: u64, mtime_ns: u128) -> String {
    let input = format!("{len}|{mtime_ns}|{path}");
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for b in input.as_bytes() {
        h ^= *b as u64;
        h = h.wrapping_mul(0x100_0000_01b3);
    }
    format!("{h:016x}")
}

/// 扫描编排：识别 + 提取 EXIF + 计算哈希 → 构建待写入记录
///
/// 在阻塞线程执行（含逐张文件 IO），通过 `app` 实时上报 `content-scan-progress` 事件。
/// 返回待写入记录列表；识别失败的照片跳过（不落库）。
fn build_records(
    album_id: i64,
    user_id: i64,
    results: &[crate::vision::VisionResult],
    app: &tauri::AppHandle,
) -> Result<Vec<PhotoContentRecord>, String> {
    let mut recs: Vec<PhotoContentRecord> = Vec::with_capacity(results.len());
    let total = results.len();
    let mut current = 0usize;

    for r in results {
        current += 1;
        // 识别失败的照片跳过落库
        if r.error.is_some() {
            continue;
        }
        let path = Path::new(&r.path);
        // 唯一哈希：路径 + 大小 + 修改时间
        let (len, mtime_ns) = match std::fs::metadata(path) {
            Ok(md) => (
                md.len(),
                md.modified()
                    .ok()
                    .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                    .map(|d| d.as_nanos())
                    .unwrap_or(0),
            ),
            Err(_) => (0, 0),
        };
        let hash = photo_hash(&r.path, len, mtime_ns);
        // 父目录（绝对地址索引用）
        let parent_dir = path
            .parent()
            .map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_default();

        // 预留 EXIF 字段：复用 photo_scan 提取
        let name = path
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        let ex = crate::photo_scan::read_photo_exif(path, &name);
        // FEAT-067：地点补齐（GPS → 离线行政区划反查）
        let place = resolve_location(&ex);

        // 聚合可搜索文本（大类+细类+label+Top3 细类+人物标号）
        let mut parts: Vec<String> = Vec::new();
        if !r.category.is_empty() {
            parts.push(r.category.clone());
        }
        if !r.sub_category.is_empty() {
            parts.push(r.sub_category.clone());
        }
        if !r.label.is_empty() {
            parts.push(r.label.clone());
        }
        for t in &r.top3 {
            if !t.label.is_empty() {
                parts.push(t.label.clone());
            }
        }
        parts.extend(r.person_ids.iter().cloned());

        let top3_json = if r.top3.is_empty() {
            None
        } else {
            serde_json::to_string(&r.top3).ok()
        };
        let person_ids_json = if r.person_ids.is_empty() {
            None
        } else {
            serde_json::to_string(&r.person_ids).ok()
        };

        recs.push(PhotoContentRecord {
            photo_hash: hash,
            path: r.path.clone(),
            parent_dir,
            album_id: Some(album_id),
            user_id,
            content: parts.join(" ").to_lowercase(),
            category: opt_nonempty(&r.category),
            sub_category: opt_nonempty(&r.sub_category),
            label: opt_nonempty(&r.label),
            confidence: Some(r.confidence),
            top3_json,
            person_ids: person_ids_json,
            person_count: r.person_count as i64,
            shoot_time: ex.shoot_time,
            location: place,
            shutter_speed: ex.shutter_speed,
            iso: ex.iso,
            aperture: ex.aperture,
            focal_length: ex.focal_length,
            iso_num: ex.iso_num,
            focal_num: ex.focal_num,
            aperture_num: ex.aperture_num,
            shutter_num: ex.shutter_num,
            tone_type: None,
            avg_luma: None,
            person_partial: None,
            eyes_closed_ratio: None,
            face_blur_avg: None,
            sharpness: None,
            lat: ex.lat,
            lon: ex.lon,
            // 本函数同时产出 AI 字段与 EXIF（影调不在此路径）→ 声明 AI+EXIF 所有权
            owns: crate::db::FieldGroups::AI_EXIF,
        });

        let _ = app.emit(
            "content-scan-progress",
            ContentScanProgress {
                current,
                total,
                file_name: r.file_name.clone(),
            },
        );
    }
    Ok(recs)
}

/// FEAT-026：组合扫描（EXIF + 影调 + AI）统一记录构造
///
/// - 参数与 `build_records` 一致 + `tone_scan` 可选（`None` 跳过影调字段）
/// - 影调按路径匹配合并；未命中则 tone 字段留 None
/// - **P4**：`exif_scan` 由调用方传入（第 1 步已读过的那一份），本函数不再自己
///   `read_photo_exif`。此前同一份 EXIF 被读两遍（第 1 步一遍、这里一遍），
///   而第 1 步读出的 `exifs` 在 AI 分支完全不参与 → 读了就丢，纯浪费。
///   现在 EXIF 也纳入增量差集，这个「一份数据两处读」必须先消除，
///   否则增量逻辑会建立在双读的错误前提上。
/// - 返回 `(records, unified_rows)`：records 供落库，unified_rows 供前端统一表格展示
#[allow(clippy::too_many_arguments)]
fn build_records_combined(
    album_id: i64,
    user_id: i64,
    results: &[crate::vision::VisionResult],
    tone_scan: Option<&Vec<crate::tone::PhotoTone>>,
    exif_scan: &[crate::photo_scan::PhotoExif],
    app: &tauri::AppHandle,
) -> Result<(Vec<PhotoContentRecord>, Vec<UnifiedScanRow>), String> {
    // 影调按路径建索引（命中才填充，未命中仍返回 EXIF + AI 行）
    let tone_map: std::collections::HashMap<String, &crate::tone::PhotoTone> =
        tone_scan
            .map(|v| {
                v.iter()
                    .map(|t| (t.path.clone(), t))
                    .collect()
            })
            .unwrap_or_default();

    // P4：EXIF 也按路径建索引，复用第 1 步读出的那一份（不再逐张重读）。
    // 未命中时退化为「字段全空」的行 —— 与旧行为一致（旧代码读失败也是 None 字段），
    // 但省掉一次完整的 EXIF 解析。
    let exif_map: std::collections::HashMap<&str, &crate::photo_scan::PhotoExif> =
        exif_scan.iter().map(|e| (e.path.as_str(), e)).collect();

    let mut recs: Vec<PhotoContentRecord> = Vec::with_capacity(results.len());
    let mut rows: Vec<UnifiedScanRow> = Vec::with_capacity(results.len());
    let total = results.len();
    let mut current = 0usize;

    for r in results {
        current += 1;
        if r.error.is_some() {
            // BUG-2026-0909-001：识别失败被静默跳过（损坏文件每次扫描都缺、
            // 且换相册归属也无法解释），留痕到日志方便事后定位
            // 「已入库 N/M 差额」到底缺了哪几张、为什么缺。
            crate::logger::log_info(&format!(
                "[scan] 识别失败跳过: {} ({})",
                r.path,
                r.error.as_deref().unwrap_or("未知错误")
            ));
            continue;
        }
        let path = Path::new(&r.path);
        let (len, mtime_ns) = match std::fs::metadata(path) {
            Ok(md) => (
                md.len(),
                md.modified()
                    .ok()
                    .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                    .map(|d| d.as_nanos())
                    .unwrap_or(0),
            ),
            Err(_) => (0, 0),
        };
        let hash = photo_hash(&r.path, len, mtime_ns);
        let parent_dir = path
            .parent()
            .map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_default();

        let name = path
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        // P4：优先复用第 1 步已读出的 EXIF；未命中才现读。
        // 正常路径下必然命中（esults\ 的路径来自同一次 walk），
        // 兜底现读只是保证「未勾 basic 时本分支仍能自给自足」。
        let ex_owned;
        let ex: &crate::photo_scan::PhotoExif = match exif_map.get(r.path.as_str()) {
            Some(e) => e,
            None => {
                ex_owned = crate::photo_scan::read_photo_exif(path, &name);
                &ex_owned
            }
        };
        // FEAT-067：地点补齐（GPS → 离线行政区划反查）
        let place = resolve_location(ex);

        // 影调匹配（按路径；未命中留 None）
        let tone = tone_map.get(&r.path);
        let (tone_type, avg_luma, sharpness) = if let Some(t) = tone {
            // FEAT-237b：落库口径走 ToneType::key()（kebab-case），与影调筛选同源
            (t.tone_type.map(|e| e.key().to_string()), t.avg_luma, t.sharpness)
        } else {
            (None, None, None)
        };

        let mut parts: Vec<String> = Vec::new();
        if !r.category.is_empty() {
            parts.push(r.category.clone());
        }
        if !r.sub_category.is_empty() {
            parts.push(r.sub_category.clone());
        }
        if !r.label.is_empty() {
            parts.push(r.label.clone());
        }
        for t in &r.top3 {
            if !t.label.is_empty() {
                parts.push(t.label.clone());
            }
        }
        parts.extend(r.person_ids.iter().cloned());

        let top3_json = if r.top3.is_empty() {
            None
        } else {
            serde_json::to_string(&r.top3).ok()
        };
        let person_ids_json = if r.person_ids.is_empty() {
            None
        } else {
            serde_json::to_string(&r.person_ids).ok()
        };

        recs.push(PhotoContentRecord {
            photo_hash: hash,
            path: r.path.clone(),
            parent_dir,
            album_id: Some(album_id),
            user_id,
            content: parts.join(" ").to_lowercase(),
            category: opt_nonempty(&r.category),
            sub_category: opt_nonempty(&r.sub_category),
            label: opt_nonempty(&r.label),
            confidence: Some(r.confidence),
            top3_json,
            person_ids: person_ids_json,
            person_count: r.person_count as i64,
            shoot_time: ex.shoot_time.clone(),
            location: place,
            shutter_speed: ex.shutter_speed.clone(),
            iso: ex.iso.clone(),
            aperture: ex.aperture.clone(),
            focal_length: ex.focal_length.clone(),
            iso_num: ex.iso_num,
            focal_num: ex.focal_num,
            aperture_num: ex.aperture_num,
            shutter_num: ex.shutter_num,
            tone_type,
            avg_luma,
            // FEAT-237：废片质量指标随 AI 腿产出（owns.ai=true 时覆盖，未跑腿时 None + COALESCE）
            person_partial: Some(r.person_partial),
            eyes_closed_ratio: Some(r.eyes_closed_ratio),
            face_blur_avg: Some(r.face_blur_avg),
            sharpness,
            lat: ex.lat,
            lon: ex.lon,
            // P2：AI 分支**必定**产出 AI 字段；
            // EXIF 每次都会读到（exif_map 命中或兜底现读）⇒ 归本次所有，可直接覆盖；
            // 影调只在本轮跑了才拥有 —— 未跑时 `tone_type/avg_luma` 恒为 None，
            // 若声明拥有就会把旧影调写成空（勾「只做 AI」时反而毁掉上次的影调结果）。
            owns: crate::db::FieldGroups {
                ai: true,
                exif: true,
                tone: tone_scan.is_some(),
            },
        });

        rows.push(UnifiedScanRow {
            file_name: r.file_name.clone(),
            path: r.path.clone(),
            iso: ex.iso.clone(),
            aperture: ex.aperture.clone(),
            shutter_speed: ex.shutter_speed.clone(),
            focal_length: ex.focal_length.clone(),
            shoot_time: ex.shoot_time.clone(),
            iso_num: ex.iso_num,
            focal_num: ex.focal_num,
            aperture_num: ex.aperture_num,
            shutter_num: ex.shutter_num,
            tone_type: tone
                .map(|t| t.tone_type.map(|e| e.key().to_string()))
                .unwrap_or(None),
            avg_luma: tone.map(|t| t.avg_luma).unwrap_or(None),
            category: opt_nonempty(&r.category),
            sub_category: opt_nonempty(&r.sub_category),
            label: opt_nonempty(&r.label),
            confidence: Some(r.confidence),
            top3: r.top3.clone(),
            person_ids: r.person_ids.clone(),
            person_count: r.person_count as i64,
        });

        let _ = app.emit(
            "content-scan-progress",
            ContentScanProgress {
                current,
                total,
                file_name: r.file_name.clone(),
            },
        );
    }
    Ok((recs, rows))
}

/// FEAT-067 步骤 3：扫描期地点补齐
///
/// `photo_scan::read_photo_exif` 走的是快路径（不反查地名），`place` 恒为 None；
/// 这里补一步**离线**反查（GPS → 省/市，见 `geo_index`），让 `location` 不再只有
/// 个位数百分比的填充率。无网络依赖，未命中（国外/无 GPS）留 None。
///
/// 只负责「把数据搞到」，不做嵌入 —— 符合「扫描与嵌入分两步」的定稿（决策⑥）。
fn resolve_location(ex: &crate::photo_scan::PhotoExif) -> Option<String> {
    if let Some(p) = ex.place.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        return Some(p.to_string());
    }
    match (ex.lat, ex.lon) {
        (Some(lat), Some(lon)) => crate::geo_index::find_region(lat, lon),
        _ => None,
    }
}

/// 空字符串 → None（落库为 NULL），否则保留
fn opt_nonempty(s: &str) -> Option<String> {
    if s.is_empty() {
        None
    } else {
        Some(s.to_string())
    }
}

/// P2：非 AI 分支（只勾 EXIF / 影调）的记录构造 —— 让「做过」这件事留下证据。
///
/// 为什么必须有：增量扫描的**唯一判据**是 `photo_content_scan` 里有没有这一行。
/// 此前非 AI 分支扫完只在内存里拼 `UnifiedScanRow` 给前端看，一条也不落库
/// ⇒ ① 刷新/重进页面数据就没了（用户视角：白扫）② 下次扫描的差集算不出这一张
/// ⇒ 永远全量重做，增量功能对「只勾影调」的用户完全失效。
///
/// 字段填写纪律（**只看自己产出的那几个**）：
/// - 填：`path` / `parent_dir` / `album_id` / `user_id` / EXIF 全字段 / 影调两字段
/// - 留 `None`：`category` / `sub_category` / `label` / `confidence` / `top3_json` /
///   `person_ids` / `person_count` / `content`
///   —— 这些是 AI 分支的产出。留空不是偷懒，而是靠 `owns` 所有权声明来保护：
///   AI 字段组不归本次所有时，`upsert_one` 用 `COALESCE` 保留旧值，不动老标签。
///   若这里硬塞空串/0，会把该照片此前 AI 扫描的标签整片抹掉（见 `db/content.rs`
///   里 `upsert_one` 的长注释）。
///
/// `owns` 归属：纯影调路径 → 只拥有 `tone`；以 EXIF 为轴的路径 → 拥有 `exif`，
/// 影调看本轮是否命中。**AI 字段组恒为 `false`**。
///
/// 影调沿用与 AI 分支同一套匹配口径（按 `path` 索引），保证两条路径写出的
/// `tone_type` 字符串完全一致（都走 `ToneType::key()`，即 `low-key`/`mid-key`/`high-key`）。
fn build_records_from_exif_tone(
    album_id: i64,
    user_id: i64,
    exifs: &[crate::photo_scan::PhotoExif],
    tones: &[crate::tone::PhotoTone],
) -> Vec<PhotoContentRecord> {
    let tone_map: HashMap<&str, &crate::tone::PhotoTone> =
        tones.iter().map(|t| (t.path.as_str(), t)).collect();

    // 只用 EXIF 列表作主轴（勾 basic 时它涵盖全部差集照片）。
    // 未勾 basic 只勾影调时，`exifs` 为空 → 改以影调列表为轴，保证影调结果是完整的。
    let mut recs: Vec<PhotoContentRecord> = Vec::with_capacity(exifs.len().max(tones.len()));

    if exifs.is_empty() {
        for t in tones {
            let path = Path::new(&t.path);
            let (len, mtime_ns) = stat_len_mtime(path);
            recs.push(PhotoContentRecord {
                photo_hash: photo_hash(&t.path, len, mtime_ns),
                path: t.path.clone(),
                parent_dir: parent_dir_of(path),
                album_id: Some(album_id),
                user_id,
                content: String::new(),
                category: None,
                sub_category: None,
                label: None,
                confidence: None,
                top3_json: None,
                person_ids: None,
                person_count: 0,
                shoot_time: None,
                location: None,
                shutter_speed: None,
                iso: None,
                aperture: None,
                focal_length: None,
                iso_num: None,
                focal_num: None,
                aperture_num: None,
                shutter_num: None,
                tone_type: t.tone_type.map(|e| e.key().to_string()),
                avg_luma: t.avg_luma,
                person_partial: None,
                eyes_closed_ratio: None,
                face_blur_avg: None,
                sharpness: t.sharpness,
                lat: None,
                lon: None,
                // 纯影调路径：AI 字段一概不碰（含 content），只拥有影调。
                // 这里 exifs 为空 ⇒ 没有 EXIF 可写，故 exif 也声明为「不拥有」，
                // 否则会把此前 basic 扫出的 EXIF 整片清空。
                owns: crate::db::FieldGroups { ai: false, exif: false, tone: true },
            });
        }
        return recs;
    }

    for ex in exifs {
        let path = Path::new(&ex.path);
        let (len, mtime_ns) = stat_len_mtime(path);
        let tone = tone_map.get(ex.path.as_str());
        recs.push(PhotoContentRecord {
            photo_hash: photo_hash(&ex.path, len, mtime_ns),
            path: ex.path.clone(),
            parent_dir: parent_dir_of(path),
            album_id: Some(album_id),
            user_id,
            content: String::new(),
            category: None,
            sub_category: None,
            label: None,
            confidence: None,
            top3_json: None,
            person_ids: None,
            person_count: 0,
            shoot_time: ex.shoot_time.clone(),
            location: resolve_location(ex),
            shutter_speed: ex.shutter_speed.clone(),
            iso: ex.iso.clone(),
            aperture: ex.aperture.clone(),
            focal_length: ex.focal_length.clone(),
            iso_num: ex.iso_num,
            focal_num: ex.focal_num,
            aperture_num: ex.aperture_num,
            shutter_num: ex.shutter_num,
            tone_type: tone.and_then(|t| t.tone_type.map(|e| e.key().to_string())),
            avg_luma: tone.and_then(|t| t.avg_luma),
            person_partial: None,
            eyes_closed_ratio: None,
            face_blur_avg: None,
            sharpness: tone.and_then(|t| t.sharpness),
            lat: ex.lat,
            lon: ex.lon,
            // 以 EXIF 为轴的路径：EXIF 全字段直接覆盖；
            // 影调仅在命中（本轮影调结果里有这一张）时才拥有 ——
            // 未勾影调 / 未命中时 `tone_type` 为 None，不拥有才不会误清旧值。
            owns: crate::db::FieldGroups {
                ai: false,
                exif: true,
                tone: tone.is_some(),
            },
        });
    }
    recs
}

/// 取 `(len, mtime_ns)` 供 `photo_hash` 使用；stat 失败返回 `(0, 0)`。
///
/// 与 `build_records_combined` 内的同款逻辑抽出，避免三处各写一遍。
/// 失败时并非「静默丢弃」：`photo_hash(path, 0, 0)` 仍会产出一个确定的哈希，
/// 该照片照常入库；若文件真的不可读，下游 EXIF/解码阶段会走各自的失败留痕路径。
fn stat_len_mtime(path: &Path) -> (u64, u128) {
    match std::fs::metadata(path) {
        Ok(md) => (
            md.len(),
            md.modified()
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_nanos())
                .unwrap_or(0),
        ),
        Err(_) => (0, 0),
    }
}

/// 取父目录字符串（无父目录时为空串，与 `build_records_combined` 口径一致）
fn parent_dir_of(path: &Path) -> String {
    path.parent()
        .map(|p| p.to_string_lossy().into_owned())
        .unwrap_or_default()
}

/// FEAT-044：扫描入库成功后预热本批缩略图，让智慧相册子页面首屏 0 IO 命中。
///
/// 与 lib.rs `prewarm_thumbs` 独立：这里不返回计数（入库主路径不希望预热失败
/// 拖到入库失败）；且本函数为 async 供扫描主路径调用。
async fn prewarm_thumbs_after_scan(
    app: &tauri::AppHandle,
    state: &tauri::State<'_, AppState>,
    album_id: i64,
    user_id: i64,
    paths: &[String],
) -> Result<(), String> {
    use std::collections::HashMap;
    use std::sync::Arc;

    let thumbs_dir = match crate::thumbs_dir(app) {
        Ok(t) => t,
        Err(_) => return Ok(()), // 拿不到 thumbs 目录 → 静默跳过，不影响入库
    };

    // 1. 主流程加锁查表（短锁）
    let hit_map_outer: Arc<HashMap<String, String>> = {
        let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
        let hashes: Vec<String> = paths
            .iter()
            .filter_map(|p| {
                let path = std::path::Path::new(p);
                let (len, mtime) = std::fs::metadata(path).ok().map(|md| {
                    (
                        md.len(),
                        md.modified()
                            .ok()
                            .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                            .map(|d| d.as_nanos())
                            .unwrap_or(0),
                    )
                })?;
                Some(crate::thumbnail::thumb_photo_hash(path, len, mtime))
            })
            .collect();
        match db.lookup_thumb_caches(&hashes) {
            Ok(hits) => Arc::new(
                hits.into_iter()
                    .filter(|h| {
                        !h.thumb_path.is_empty()
                            && std::path::Path::new(&h.thumb_path).is_file()
                    })
                    .map(|h| (h.photo_hash, h.thumb_path))
                    .collect(),
            ),
            Err(_) => Arc::new(HashMap::new()),
        }
    };

    // 2. spawn_blocking 内走生成
    #[derive(Default)]
    struct GenBuf(std::sync::Mutex<Vec<(String, String, u64, u128)>>);
    let gen_buf = Arc::new(GenBuf::default());
    let gen_buf_for_cb = gen_buf.clone();
    let hit_for_cb = hit_map_outer.clone();
    let paths_owned: Vec<String> = paths.to_vec();
    let thumbs_dir_clone = thumbs_dir.clone();
    let _ = tauri::async_runtime::spawn_blocking(move || {
        crate::thumbnail::ensure_grid_thumbs_with_lookup(
            album_id,
            &paths_owned,
            &thumbs_dir_clone,
            &move |hashes| -> HashMap<String, String> {
                let mut out = HashMap::new();
                for h in hashes {
                    if let Some(t) = hit_for_cb.get(h) {
                        out.insert(h.clone(), t.clone());
                    }
                }
                out
            },
            move |generated| {
                if let Ok(mut g) = gen_buf_for_cb.0.lock() {
                    g.extend(generated.iter().cloned());
                }
            },
        )
    })
    .await
    .map_err(|e| format!("缩略图预热任务失败: {e}"))?;

    // 3. 写表（主流程加锁）
    let items = gen_buf.0.lock().map_err(|e| format!("{:?}", e))?;
    if !items.is_empty() {
        let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
        let recs: Vec<crate::db::ThumbCacheRecord> = items
            .iter()
            .map(|(src, thumb, len, mtime)| {
                let path = std::path::Path::new(src.as_str());
                let hash = crate::thumbnail::thumb_photo_hash(path, *len, *mtime);
                crate::db::ThumbCacheRecord {
                    photo_hash: hash,
                    source_path: src.clone(),
                    thumb_path: thumb.clone(),
                    album_id: Some(album_id),
                    user_id,
                    size_bytes: *len,
                    mtime_ns: *mtime,
                }
            })
            .collect();
        let _ = db.upsert_thumb_caches(&recs); // 写表失败不阻塞
    }
    Ok(())
}

/// 语义向量扫描（FEAT-SEM）：相册内照片 → 缩略图 → CLIP 编码 → photo_embeddings 落库
///
/// 流程：路径由调用方传入（同一次 walk 的产物 + 已算好的增量差集）→ 缩略图映射（查表优先，
/// 缺失现场生成）→ 同档位向量差集（跳过已编码）→ 分批 `vision::embed_images_batch`
/// （fp16，batch 可选默认 8）→ 500/批事务 upsert → 返回报告与明细行（供前端统一表格展示）。
async fn scan_album_embeddings(
    album_id: i64,
    user_id: i64,
    paths: &[std::path::PathBuf],
    batch_size: usize,
    overwrite: bool,
    app: &tauri::AppHandle,
    state: &tauri::State<'_, AppState>,
    cancel: std::sync::Arc<std::sync::atomic::AtomicBool>,
) -> Result<(ScanReport, Vec<UnifiedScanRow>), String> {
    use std::collections::HashMap;

    use crate::db::{embedding::EmbeddingRecord, DbError};

    // 路径由调用方传入（同一次 walk 的产物 + 已算好的增量差集），
    // 本函数不再自己 `collect_images(dir)` 重走一遍目录，也不再自己判断增量
    // （判据已统一到 `photo_hash` 差集，见 `scan_album_combined` 的 P8 段）。
    let photos: Vec<String> = paths
        .iter()
        .map(|p| p.to_string_lossy().into_owned())
        .collect();
    if photos.is_empty() {
        return Ok((ScanReport::new(0, 0, 0, 0), Vec::new()));
    }
    let thumbs_dir = crate::thumbs_dir(app)?;


    // 1. 短锁查表：源图路径 → (hash, thumb_path)
    let mut meta: Vec<(String, String, String)> = Vec::with_capacity(photos.len()); // (source, hash, thumb)
    let mut missing: Vec<(String, String)> = Vec::new(); // (source, hash)
    {
        let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
        let hashes: Vec<String> = photos
            .iter()
            .filter_map(|p| {
                let path = std::path::Path::new(p);
                let (len, mtime) = std::fs::metadata(path).ok().map(|md| {
                    (
                        md.len(),
                        md.modified()
                            .ok()
                            .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                            .map(|d| d.as_nanos())
                            .unwrap_or(0),
                    )
                })?;
                Some(crate::thumbnail::thumb_photo_hash(path, len, mtime))
            })
            .collect();
        let hit_map: HashMap<String, String> = db
            .lookup_thumb_caches(&hashes)
            .unwrap_or_default()
            .into_iter()
            .filter(|h| !h.thumb_path.is_empty() && std::path::Path::new(&h.thumb_path).is_file())
            .map(|h| (h.photo_hash, h.thumb_path))
            .collect();
        for (p, h) in photos.iter().zip(hashes.iter()) {
            match hit_map.get(h) {
                Some(tp) => meta.push((p.clone(), h.clone(), tp.clone())),
                None => missing.push((p.clone(), h.clone())),
            }
        }
    }

    // 2. 缺失缩略图现场生成（阻塞线程**并行**，db=None 只生成文件不写表；写表随向量批次一并完成）
    //
    // P19：原先这里是 `missing.iter().filter_map(...)` 单线程串行 —— 实测 412 张耗时
    // 169.8s（412ms/张），占该相册总耗时 203s 的 83%，且全程无日志（跑完才返回），
    // 因而它是三腿并发里的关键路径：AI 腿 41.6s 跑完后空等 154s。见 BUG-2026-0929-010。
    // 改用 thumbnail::ensure_grid_thumbs_missing_parallel（按核数分块并行 + 进度回调）。
    if !missing.is_empty() {
        let thumbs_dir2 = thumbs_dir.clone();
        // 已消费掉 missing，后续不再需要（这里直接 take 省一次 412 项的 clone）
        let missing2 = std::mem::take(&mut missing);
        let n_total = missing2.len();
        let workers = std::thread::available_parallelism()
            .map(|w| w.get())
            .unwrap_or(4)
            .min(8);
        let t_thumb = std::time::Instant::now();
        crate::logger::log_info(&format!(
            "[scan.thumb] album={album_id} 缩略图 | 待生成 {n_total} 张 · {workers} 线程（并行）"
        ));
        let generated: Vec<(String, String, String)> = tauri::async_runtime::spawn_blocking(move || {
            crate::thumbnail::ensure_grid_thumbs_missing_parallel(
                album_id,
                &missing2,
                &thumbs_dir2,
                user_id,
                Some(&|done: usize, total: usize| {
                    // 每 100 张上报一次 + 末张（避免 412 条日志刷屏）
                    if done % 100 == 0 || done == total {
                        crate::logger::log_info(&format!(
                            "[scan.thumb] album={album_id} 缩略图进度 {done}/{total}"
                        ));
                    }
                }),
            )
        })
        .await
        .map_err(|e| format!("缩略图生成任务失败: {e}"))?;
        let ms_thumb = t_thumb.elapsed().as_millis();
        crate::logger::log_info(&format!(
            "[scan.thumb] album={album_id} 缩略图完成 {}/{n_total} 张 · {ms_thumb}ms · {:.0}ms/张",
            generated.len(),
            (ms_thumb as f64) / n_total as f64
        ));
        meta.extend(generated);
    }
    if meta.is_empty() {
        // 缩略图全部生成失败 → 这一批（差集）一张都处理不了。
        // `processed` 记 0（确实没有成功处理的），`failed` 记差集大小（全部失败）。
        return Ok((ScanReport::new(photos.len(), 0, 0, photos.len()), Vec::new()));
    }

    // 3. 同档位向量差集：已有向量的照片跳过（重复扫描秒级完成；按当前档位模型隔离）
    //
    // ⚠ 这里**绝不能**用一个写死的模型标识兜底。历史上写成
    // `clip_model_id(app).await.unwrap_or_else(|_| "…-fp16")`：一旦 /health 拿不到
    // model_id（服务刚起、模型还在加载），向量就会被贴上「fp16」标签落库。若真实
    // 档位是 fp32，这批向量在查询侧永远匹配不上——**向量在库里，却一条都搜不出来**
    // （BUG-2026-0921-004）。宁可显式失败，也不要静默写错标。
    let model = crate::vision::clip_model_id(app)
        .await
        .map_err(|e| format!("无法确定当前语义模型档位，已中止向量写入以免写错标签：{e}"))?;
    // overwrite（全量覆盖）必须传导到向量腿：历史缺陷是只传导到照片差集，
    // 向量腿仍按「已有同档位向量跳过」过滤 → 模型档位未变时坏向量永远
    // 无法被重编替换（覆盖扫描形同虚设）。覆盖模式下直接全量重编。
    let existing: std::collections::HashSet<String> = if overwrite {
        std::collections::HashSet::new()
    } else {
        let all_hashes: Vec<String> = meta.iter().map(|(_, h, _)| h.clone()).collect();
        let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
        db.lookup_embedding_hashes(&all_hashes, &model).unwrap_or_default()
    };
    let meta_len = meta.len();
    // `photo_hash` 差集已在调用方统一算过（P8），走到这里 `photos` 本身**就是**差集；
    // 此处再叠一层「已有同档位向量」的过滤，是因为两条判据不同源：
    //   - `photo_hash` 差集 ⊆ `photo_content_scan`（EXIF/AI/影调表的记录）
    //   - 向量表单独的「已编码」记录按 (photo_hash, model) 存
    // 换过 CLIP 档位时，照片在 `photo_content_scan` 有记录但向量表没有 → 必须补齐。
    // 因此这一层**不能删**，它不是重复判断，而是覆盖「模型切档后向量需重建」的场景。
    let todo: Vec<(String, String, String)> = meta
        .into_iter()
        .filter(|(_, h, _)| !existing.contains(h))
        .collect();
    // 日志口径：`photos.len() - todo.len()` 会把**缩略图生成失败**的照片
    // 也算成「已有向量跳过」—— 这两件事完全不同：前者是失败（需排查文件），
    // 后者是正常的增量跳过（预期行为）。混在一起会让「跳过 N 张」这个数字失去意义。
    let skipped = meta_len - todo.len();
    let thumb_failed = photos.len() - meta_len;
    // 增量决策必须可见 —— 此前只有 AI 分支打了「跳过 N 张」，
    // 向量分支跳过多少张、为什么跳过完全看不出来，导致「选了增量还是慢」无法归因。
    crate::logger::log_info(&format!(
        "[scan.incr] album={album_id} 向量 | 输入 {total} 张 · 待编码 {todo_n} 张 · 已有同档位向量跳过 {skipped} 张 · 缩略图失败 {thumb_failed} 张",
        total = photos.len(),
        todo_n = todo.len(),
    ));

    // 4. 分批编码（进度事件由 embed_images_batch 内部 emit "embed-progress"）
    let thumb_to_src: HashMap<String, (String, String)> = todo
        .iter()
        .map(|(src, h, tp)| (tp.clone(), (src.clone(), h.clone())))
        .collect();
    let thumb_paths: Vec<String> = todo.iter().map(|(_, _, tp)| tp.clone()).collect();
    let results = crate::vision::embed_images_batch(&thumb_paths, batch_size, app, Some(cancel)).await?;

    // 5. 500/批事务写库（f32 小端 BLOB，服务端已归一化）
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs().to_string())
        .unwrap_or_default();
    let mut written = 0usize;
    let mut buf: Vec<EmbeddingRecord> = Vec::new();
    let mut rows: Vec<UnifiedScanRow> = Vec::new();
    let flush = |buf: &Vec<EmbeddingRecord>, written: &mut usize| -> Result<(), String> {
        if buf.is_empty() {
            return Ok(());
        }
        let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
        db.upsert_embeddings(buf).map_err(|e: DbError| format!("向量写入失败: {e}"))?;
        *written += buf.len();
        Ok(())
    };
    for r in &results {
        if let (Some(vec), Some((src, hash))) = (&r.embedding, thumb_to_src.get(&r.path)) {
            buf.push(EmbeddingRecord {
                photo_hash: hash.clone(),
                user_id,
                album_id: Some(album_id),
                path: src.clone(),
                dim: vec.len() as i64,
                model: model.clone(),
                embedding: vec.clone(),
                generated_at: now.clone(),
            });
            rows.push(UnifiedScanRow {
                file_name: std::path::Path::new(src)
                    .file_name()
                    .map(|f| f.to_string_lossy().into_owned())
                    .unwrap_or_default(),
                path: src.clone(),
                iso: None, aperture: None, shutter_speed: None, focal_length: None,
                shoot_time: None, iso_num: None, focal_num: None, aperture_num: None,
                shutter_num: None, tone_type: None, avg_luma: None,
                category: None, sub_category: None, label: None, confidence: None,
                top3: Vec::new(), person_ids: Vec::new(), person_count: 0,
            });
            if buf.len() >= 500 {
                flush(&buf, &mut written)?;
                buf.clear();
            }
        }
    }
    flush(&buf, &mut written)?;
    let failed = results.iter().filter(|r| r.embedding.is_none()).count() + (photos.len() - meta_len);

    Ok((
        // `photos.len()` 在外层合并逻辑里只被用于累加 written / failed
        // （total / processed / skipped 由调用方按相册目录口径自己持有），
        // 但这里仍要给出自洽的一组值，避免单独调用时出现 total < written 的矛盾报告。
        // `processed` = 实际进入编码的照片数（`meta_len`，即缩略图可用的那批）。
        ScanReport::new(photos.len(), meta_len, written, failed),
        rows,
    ))
}

/// 命令层（薄壳，逻辑见上；`lib.rs` 仅注册）
use std::sync::atomic::Ordering;

pub mod commands {
    use super::*;
    use crate::{db, logger, require_user, AppState, SessionState};

    /// 对相册执行 AI 内容扫描并落库（二次扫描按哈希覆盖更新）
    ///
    /// - 识别与 EXIF 提取在阻塞线程执行，不冻结 UI
    /// - `batch_size`：推理批次（默认 8），经 vision 透传给 Python 服务
    /// - 通过 `content-scan-progress` 事件实时上报进度
    /// - 多用户隔离：仅能扫描归属当前登录用户的相册
    #[tauri::command]
    pub async fn scan_album_content(
        album_id: i64,
        batch_size: Option<i64>,
        app: tauri::AppHandle,
        scan: tauri::State<'_, crate::ScanState>,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<ScanOutcome, String> {
        let _t = log_call!("scan_album_content", &format!("album_id={album_id} batch={batch_size:?}"));
        let user_id = require_user(&session)?;
        // 获取相册路径（多用户隔离）
        let path = {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.get_album(album_id, user_id).map_err(|e| format!("{:?}", e))?.path
        };
        // AI 内容识别（async，复用 vision 微服务）；支持停止
        let batch = batch_size.unwrap_or(8).max(1) as usize;
        scan.0.store(false, std::sync::atomic::Ordering::SeqCst);
        let results = crate::vision::classify_album(&path, batch, &app, Some(scan.0.clone()), user_id).await?;
        let total = results.len();
        let failed = results.iter().filter(|r| r.error.is_some()).count();
        // 构建记录（阻塞线程：逐张 EXIF + 哈希 + 上报进度）
        let app2 = app.clone();
        let results_for_block = results.clone();
        let recs = tauri::async_runtime::spawn_blocking(move || {
            build_records(album_id, user_id, &results_for_block, &app2)
        })
        .await
        .map_err(|e| format!("任务线程失败: {e}"))??;

        // 落库（单事务批量 upsert）
        let written = recs.len();
        let upsert = (|| -> Result<ScanReport, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.upsert_photo_contents(&recs).map_err(|e| format!("{:?}", e))?;
            // `total` 是整册识别出的张数（此路径为全量识别，故 processed == total）
            Ok(ScanReport::new(total, total, written, failed))
        })();
        // FEAT-044：扫描入库完成后预热缩略图（为智慧相册子页面提供首屏 0 IO 命中）
        // 独立 try，避免预热失败不影响入库结果。
        if upsert.is_ok() {
            let paths: Vec<String> = recs.iter().map(|r| r.path.clone()).collect();
            if !paths.is_empty() {
                let _ = prewarm_thumbs_after_scan(&app, &state, album_id, user_id, &paths).await;
            }
        }
        let outcome = upsert.map(|rep| ScanOutcome { report: rep, results });

        match &outcome {
            Ok(o) => logger::log_call_end_with(
                "scan_album_content",
                _t,
                &format!("OK | total={} written={} failed={}", o.report.total, o.report.written, o.report.failed),
            ),
            Err(e) => logger::log_call_end_with("scan_album_content", _t, &format!("ERR | {e}")),
        }
        outcome
    }

    /// 按关键词搜索照片内容（智能搜索）
    ///
    /// - `album_id`：`None` → 群相册/全局搜索；`Some(id)` → 单相册内部搜索（需求 R4）
    /// - 多用户隔离：仅搜索当前登录用户的照片内容
    #[tauri::command]
    pub async fn search_photo_content(
        keyword: String,
        album_id: Option<i64>,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<db::ContentSearchHit>, String> {
        let _t = log_call!("search_photo_content", &format!("keyword={keyword} album_id={album_id:?}"));
        let user_id = require_user(&session)?;
        let kw = keyword.trim().to_string();
        if kw.is_empty() {
            return Ok(Vec::new());
        }
        let r = (|| -> Result<Vec<db::ContentSearchHit>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.search_photo_content(&kw, user_id, album_id).map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(list) => logger::log_call_end_with(
                "search_photo_content",
                _t,
                &format!("OK | hits={}", list.len()),
            ),
            Err(e) => logger::log_call_end_with("search_photo_content", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// FEAT-D：确保单张照片已扫描并落库（用于大图查看器点击原图时）
    ///
    /// 行为：
    /// 1. 若 photo_content_scan 中已有该 path 的记录 → 直接返回（复用已有信息）。
    /// 2. 否则 → 调 vision::classify_album 识别该单张图片（最小扫描开销），
    ///    提取 EXIF + 计算哈希 → 落库 → 返回单条 AlbumContentRow。
    /// 3. 照片不存在 / 识别失败 → 返回 None（让前端继续展示原图）。
    ///
    /// 与 scan_album_content 区别：仅扫描 1 张（最小 IO），用于“打开原图时静默补全”。
    /// 多用户隔离：限定 user_id。
    #[tauri::command]
    pub async fn ensure_photo_scanned(
        album_id: i64,
        path: String,
        app: tauri::AppHandle,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Option<db::AlbumContentRow>, String> {
        let _t = log_call!("ensure_photo_scanned", &format!("album_id={album_id} path={path}"));
        let user_id = require_user(&session)?;

        // 1. 先查表：已有就直接返回
        let existing = (|| -> Result<Option<db::AlbumContentRow>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.get_photo_content_by_path(&path, user_id)
                .map_err(|e| format!("{:?}", e))
        })()?;
        if let Some(row) = existing {
            logger::log_call_end_with("ensure_photo_scanned", _t, "HIT | from_db");
            return Ok(Some(row));
        }

        // 2. 没有 → 识别单张图片
        let result = crate::vision::classify_single(&path, &app, user_id).await?;

        // 3. 构建记录（哈希 + EXIF + 拍摄时间 + 人物）
        let app2 = app.clone();
        let recs = tauri::async_runtime::spawn_blocking(move || {
            build_records(album_id, user_id, std::slice::from_ref(&result), &app2)
        })
        .await
        .map_err(|e| format!("任务线程失败: {e}"))??;

        let wrote = (|| -> Result<usize, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.upsert_photo_contents(&recs).map_err(|e| format!("{:?}", e))?;
            Ok(recs.len())
        })()?;

        // 4. 再读一次返回（拿 AlbumContentRow 全字段）
        let out = (|| -> Result<Option<db::AlbumContentRow>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.get_photo_content_by_path(&path, user_id)
                .map_err(|e| format!("{:?}", e))
        })()?;

        logger::log_call_end_with(
            "ensure_photo_scanned",
            _t,
            &format!("SCAN | wrote={wrote} returned={}", out.is_some()),
        );
        Ok(out)
    }

    /// FEAT-096：单张照片 EXIF 后台补全（**不依赖 AI 服务**）
    ///
    /// 修的根因：`ensure_photo_scanned` 走的是 `vision::classify_single`，AI 服务没启动时
    /// 整条命令直接失败 —— 但 EXIF 读取（`read_exif_paths`）与地名反查（`geo_index::find_region`）
    /// **都是纯本地 IO / 离线索引**，根本不需要 AI。结果就是「相册里有 EXIF，
    /// 打开大图却看不到拍摄时间和地点」。
    ///
    /// 关键约束：
    /// - `owns = { ai: false, exif: true, tone: false }` → 只写 EXIF 字段，
    ///   `upsert_one` 的 COALESCE 逻辑保证已扫好的 AI 分类 / 影调 / 人脸不被覆盖；
    /// - `album_id` 由 `resolve_album_id_for_path` 解析（优先沿用已有行），
    ///   否则 `album_id=excluded.album_id` 会把已有归属抹成 NULL；
    /// - 静默：任何失败只记日志并返回 `None`，不阻塞预览。
    #[tauri::command]
    pub fn backfill_photo_exif(
        path: String,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Option<db::AlbumContentRow>, String> {
        let _t = log_call!("backfill_photo_exif", &format!("path={path}"));
        let user_id = require_user(&session)?;

        // 1. 已入库且 EXIF 字段齐全 → 直接返回，不重复读盘（C4：只补真正缺失的）
        if let Some(existing) = {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.get_photo_content_by_path(&path, user_id)
                .ok()
                .flatten()
        } {
            let has_shoot = existing.shoot_time.as_deref().map(str::trim).filter(|s| !s.is_empty()).is_some();
            let has_place = existing.location.as_deref().map(str::trim).filter(|s| !s.is_empty()).is_some();
            if has_shoot && has_place {
                logger::log_call_end_with("backfill_photo_exif", _t, "SKIP | already complete");
                return Ok(Some(existing));
            }
        }

        // 2. 纯本地读 EXIF（不解码像素，仅解析文件头，比 AI 分类快几个数量级）
        let p = Path::new(&path);
        if !p.is_file() {
            logger::log_call_end_with("backfill_photo_exif", _t, "MISS | file not found");
            return Ok(None);
        }
        let name = p
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        let ex = crate::photo_scan::read_photo_exif(p, &name);
        // 离线反查地名（geo_index 内存索引，无网络请求）
        let place = resolve_location(&ex);

        let (len, mtime_ns) = stat_len_mtime(p);
        let rec = db::PhotoContentRecord {
            photo_hash: photo_hash(&path, len, mtime_ns),
            path: path.clone(),
            parent_dir: parent_dir_of(p),
            album_id: None, // 下面按行解析后回填
            user_id,
            content: String::new(),
            category: None,
            sub_category: None,
            label: None,
            confidence: None,
            top3_json: None,
            person_ids: None,
            person_count: 0,
            shoot_time: ex.shoot_time,
            location: place,
            shutter_speed: ex.shutter_speed,
            iso: ex.iso,
            aperture: ex.aperture,
            focal_length: ex.focal_length,
            iso_num: ex.iso_num,
            focal_num: ex.focal_num,
            aperture_num: ex.aperture_num,
            shutter_num: ex.shutter_num,
            tone_type: None,
            avg_luma: None,
            person_partial: None,
            eyes_closed_ratio: None,
            face_blur_avg: None,
            sharpness: None,
            lat: ex.lat,
            lon: ex.lon,
            // 只声明 EXIF 归属：AI / 影调字段一律不碰
            owns: db::FieldGroups { ai: false, exif: true, tone: false },
        };

        let mut rec = rec;
        {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            // album_id 必须解析后再写：upsert_one 对该列是无条件覆盖
            rec.album_id = db
                .resolve_album_id_for_path(user_id, &path)
                .map_err(|e| format!("{:?}", e))?;
        }
        {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            if let Err(e) = db.upsert_photo_contents(std::slice::from_ref(&rec)) {
                // 补全是「锦上添花」，失败只记日志，不该让预览报错
                logger::log_error("backfill_photo_exif", &format!("upsert failed: {e:?}"));
                logger::log_call_end_with("backfill_photo_exif", _t, "ERR | upsert failed");
                return Ok(None);
            }
        }

        // 3. 读回完整行给前端直接渲染
        let out = {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.get_photo_content_by_path(&path, user_id)
                .map_err(|e| format!("{:?}", e))?
        };
        logger::log_call_end_with(
            "backfill_photo_exif",
            _t,
            &format!(
                "OK | shoot_time={} place={}",
                out.as_ref().and_then(|r| r.shoot_time.clone()).unwrap_or_default(),
                out.as_ref().and_then(|r| r.location.clone()).unwrap_or_default()
            ),
        );
        Ok(out)
    }

    /// FEAT-095：按路径读单张照片的扫描记录（信息页「拍摄时间 / 地点」兜底）
    ///
    /// 智慧相册的人物 / 分类 / 地点画廊打开 Lightbox 时不传 meta，
    /// 这些页面的信息页若没有本命令就永远缺地点。纯 SQL 单行查询，零 IO。
    #[tauri::command]
    pub fn get_photo_content_by_path(
        path: String,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Option<db::AlbumContentRow>, String> {
        let _t = log_call!("get_photo_content_by_path", &format!("path={path}"));
        let user_id = require_user(&session)?;
        let r = (|| -> Result<Option<db::AlbumContentRow>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.get_photo_content_by_path(&path, user_id)
                .map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(row) => logger::log_call_end_with(
                "get_photo_content_by_path",
                _t,
                if row.is_some() { "OK | HIT" } else { "OK | MISS" },
            ),
            Err(e) => logger::log_call_end_with(
                "get_photo_content_by_path",
                _t,
                &format!("ERR | {e}"),
            ),
        }
        r
    }

    // ---- FEAT-026：组合扫描 + 读表 + 条件搜索 ----

    /// P0（原 T2）：扫描成功后重建描述向量索引 —— 修「扫完的照片用时间/地点搜不到」。
    ///
    /// 背景：`rebuild_text_index` 全仓仅有两个调用点（`persons.rs` 人物改名、
    /// `textdesc.rs` 手动命令），**扫描流程零调用**。它原本借道 T3 的后台收尾通道，
    /// T3/T4 整体回退时被连带删除 —— 通道没了，借道的东西静默消失。实测后果：
    /// `photo_content_scan` 14621 行，描述向量只有 5801 条，**60.3%（8820 张）用
    /// 「2024年2月」/「杭州」搜不到**；album 57/36 等整册 0 条。见 BUG-2026-0929-009。
    ///
    /// **两条路径都必须调用**：
    /// 1. **正常路径**：必须排在 `upsert_photo_contents` 之后 —— 描述分段的年份来自
    ///    `shoot_time`、地点来自 `location`，二者都由该 upsert 写入。若在落库前编码，
    ///    `source_hash`（基于描述分段算）会把「缺年份地点」的错误指纹固化下来、之后
    ///    永不重算 —— 比不建索引更糟。**这是硬约束，不得上移。**
    /// 2. **增量早退路径**（差集为空直接返回）：那些照片在 `photo_content_scan` 里
    ///    **已经存在**，所以 diff 恒为空 —— 若不在这里也重建，重扫「内容已入库但描述
    ///    向量缺失」的相册永远补不回来，表现为「修好了却验不过」。
    ///
    /// 为什么刻意不按 `scan_types` 过滤：`rebuild_text_index` 自带 `source_hash` 增量
    /// 短路 + 文本去重，无缺口时只读表算指纹（实测 14621 行 ≈10~30ms 持锁）、不编码
    /// 不写库。无条件调用才能让任何一次扫描成功都顺手补上历史缺口（自愈）。
    ///
    /// 失败策略与上方「分类重建」一致：只落日志、不阻塞扫描结果 —— 模型未下载 /
    /// 识别服务未就绪时 `clip_model_id` 在函数首行快速失败，零副作用，下次扫描自愈。
    ///
    /// 成本（实测本机库）：已建且指纹未变的 5801 条直接短路；8820 张待编码照片去重后
    /// 仅 ≈3130 种唯一描述（去重率 78.6%）→ 首次补建几秒到十几秒，**只发生一次**，
    /// 之后 pending 为空、整体几十毫秒。
    async fn rebuild_desc_index_after_scan(
        app: &tauri::AppHandle,
        state: &tauri::State<'_, AppState>,
        user_id: i64,
        timing: &mut crate::scan_timing::ScanTiming,
    ) {
        let t = std::time::Instant::now();
        match crate::textdesc::rebuild_text_index(app, state, user_id).await {
            Ok(rep) => {
                logger::log_info(&format!(
                    "[scan.desc] 描述索引已重建 | 素材 {} · 重算 {} · 未变 {} · 空描述 {} · 去重文本 {} · {}ms",
                    rep.total, rep.built, rep.unchanged, rep.empty, rep.unique_texts, rep.ms
                ));
                timing.span_with("描述索引", t, &format!("重算{}张", rep.built));
            }
            Err(e) => {
                logger::log_info(&format!("[scan.desc] 描述索引跳过（不影响扫描结果）：{e}"));
                timing.span_with("描述索引", t, "跳过");
            }
        }
    }

    /// 组合扫描（EXIF + 影调 + AI 可选组合）并统一入库
    ///
    /// - `scan_types`：允许的集合为 `["basic", "tone", "ai"]`，前端勾选项直接映射
    /// - 至少勾选一项；三项全勾则同时执行并合并结果
    /// - 落库到 `photo_content_scan`，前端返回统一行（`UnifiedScanRow`）用于表格展示
    #[tauri::command]
    pub async fn scan_album_combined(
        album_id: i64,
        scan_types: Vec<String>,
        batch_size: Option<i64>,
        // FEAT-SEM：覆盖/增量。true（默认）= 全量重扫并覆盖已入库结果；
        // false = 跳过已入库照片，只处理新照片
        overwrite: Option<bool>,
        // 调用方标识（窗口 label / 页面会话 id / 调用点，前端拼接后传入）
        // 只用于日志：出现「跑两遍」时第一行就能看出是谁发的（BUG-2026-1027-006）
        client_tag: Option<String>,
        app: tauri::AppHandle,
        scan: tauri::State<'_, crate::ScanState>,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<CombinedScanOutcome, String> {
        let overwrite = overwrite.unwrap_or(true);
        let _t = log_call!("scan_album_combined", &format!("album_id={album_id} scan_types={scan_types:?} overwrite={overwrite}"));
        let user_id = require_user(&session)?;
        let client = client_tag.unwrap_or_else(|| "-".to_string());
        // 入口即留痕：`[AOP:CALL]` 是 DEBUG 级，默认 info 日志里看不到请求参数与调用方
        logger::log_info(&format!(
            "[scan] 请求 | album={album_id} types={scan_types:?} overwrite={overwrite} client={client}"
        ));

        if scan_types.is_empty() {
            return Err("scan_types 不能为空".to_string());
        }
        if !scan_types
            .iter()
            .all(|s| ["basic", "tone", "person", "ai", "semantic"].contains(&s.as_str()))
        {
            return Err("非法 scan_types，允许 basic / tone / person / semantic".to_string());
        }

        // 单飞：抢不到锁说明已有扫描在跑 → 直接拒绝，绝不允许两个扫描并行。
        // 必须放在重置取消标记**之前**：被拒绝的请求不得动别人的取消位。
        let _scan_guard = match SCAN_LOCK.try_lock() {
            Ok(g) => g,
            Err(_) => {
                let running = SCAN_ALBUM.load(std::sync::atomic::Ordering::SeqCst);
                logger::log_warn(&format!(
                    "[scan] 拒绝重复扫描 | 请求 album={album_id} client={client} | 已有 album={running} 在跑"
                ));
                return Err(if running > 0 {
                    format!("已有扫描进行中（相册 {running}），请等待其完成或停止后再试")
                } else {
                    "已有扫描进行中，请等待其完成或停止后再试".to_string()
                });
            }
        };
        SCAN_ALBUM.store(album_id, std::sync::atomic::Ordering::SeqCst);
        let _scan_slot = ScanSlotGuard;

        // 重置取消标记：本次扫描全新开始；前端「停止」→ `cancel_scan` 置位后提前结束
        scan.0.store(false, std::sync::atomic::Ordering::SeqCst);
        let cancel = scan.0.clone();

        let dir = {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.get_album(album_id, user_id).map_err(|e| format!("{:?}", e))?.path
        };

        let do_basic = scan_types.contains(&"basic".to_string());
        let do_tone = scan_types.contains(&"tone".to_string());
        // v5：「ai」更名为「person」（分类模型下线后该分支只做人物/夜景/文档规则识别）；
        // 旧前端可能仍传 "ai"，一并兼容
        let do_ai = scan_types.contains(&"person".to_string()) || scan_types.contains(&"ai".to_string());
        // FEAT-SEM：语义向量扫描（独立于 AI 分支，缩略图直编码，增量跳过已有向量）
        let do_semantic = scan_types.contains(&"semantic".to_string());
        let batch = batch_size.unwrap_or(8).clamp(4, 64) as usize;

        // 细粒度耗时记账：每个板块一段，命令结束前打一行汇总（见 scan_timing 模块说明）。
        // 纯记账 —— 不参与任何判断分支，出问题最多是少一行日志。
        let mut timing = crate::scan_timing::ScanTiming::new(album_id);

        // ===================================================================
        // T10/P5：目录只走一遍（且不阻塞异步运行时）
        //
        // 此前 AI 识别、影调、EXIF 三个分支各自 walkdir 一遍同一目录（语义分支
        // 内部还会再走一次），同一棵树被走 4 遍。机械盘/网络盘上每次遍历都是一串
        // 随机 IO，这是纯粹的重复浪费。现在统一 walk 一次，各分支复用产物。
        // walk_image_paths 是同步 IO，包进 spawn_blocking 避免占死异步 worker。
        // ===================================================================
        let t_walk = std::time::Instant::now();
        let all_paths = {
            let dir2 = dir.clone();
            tauri::async_runtime::spawn_blocking(move || crate::vision::walk_image_paths(&dir2))
                .await
                .map_err(|e| format!("目录遍历任务线程失败: {e}"))??
        };
        timing.span_with("walk", t_walk, &format!("{}张", all_paths.len()));

        // ===================================================================
        // P8：增量统一判据 —— photo_hash 差集
        //
        // 旧实现里每条腿各自为政：AI 分支自己查一次 hash 差集、向量分支自己查一次，
        // 影调/EXIF 则完全不看增量。判据分散导致「某条腿漏判/误判」
        // 且无法统一解释「这次扫描到底跳过了什么」。
        //
        // 现在统一在这里算一次差集。成本极低：`photo_hash` 只取
        // (文件长度, mtime, 路径) 三项 —— 微秒级 stat，而解码是毫秒级，差三个数量级。
        //
        // ⚠️ 诚实边界：差集省不掉 walk + stat。要确定「文件没变」就必须看文件；
        //    能省的只有解码（本地耗时的 90%+）。
        //
        // 判据表是 `photo_content_scan`（EXIF/AI/影调共同落库的那张表），
        // 与旧 AI 分支用的 `lookup_scanned_hashes_by_album` 是同一张表 → 口径一致。
        // ===================================================================
        let t_diff = std::time::Instant::now();
        // 待重做人脸队列（重建人物库后登记）：只影响勾了「人物」的扫描。
        // 读在差集前：空集时零开销，且后续早退判据 must 看到它。
        let queue_face: std::collections::HashSet<String> = if do_ai {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.face_rebuild_paths().map_err(|e| format!("{e}"))?
        } else {
            std::collections::HashSet::new()
        };
        let pending: Vec<std::path::PathBuf> = if overwrite {
            logger::log_info(&format!(
                "[scan.incr] album={album_id} 全量覆盖模式 | 目录 {} 张 · 待处理 {} 张 · 跳过 0 张",
                all_paths.len(),
                all_paths.len()
            ));
            all_paths.clone()
        } else {
            let scanned: std::collections::HashSet<String> = {
                let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
                db.lookup_scanned_hashes_by_album(album_id)
                    .map_err(|e| format!("{e}"))?
            };
            let kept: Vec<std::path::PathBuf> = all_paths
                .iter()
                .filter(|p| {
                    let ps = p.to_string_lossy();
                    let hash = match std::fs::metadata(p) {
                        Ok(md) => {
                            let mtime = md
                                .modified()
                                .ok()
                                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                                .map(|d| d.as_nanos())
                                .unwrap_or(0);
                            photo_hash(&ps, md.len(), mtime)
                        }
                        // stat 失败（权限/已删除）→ 保守地算作「待处理」，
                        // 让后面对它的读取失败走既有错误路径并留痕，而不是静默丢弃。
                        Err(_) => String::new(),
                    };
                    // 「待重做人脸」队列里的照片必须重做（BUG-2026-1001-015）：
                    // 重建人物库后它们的行还在 content 表里（photo_hash 未变），
                    // 不例外就会被差集跳过 → 人脸永远回不来。队列只影响勾了人物的扫描。
                    if do_ai && queue_face.contains(ps.as_ref()) {
                        return true;
                    }
                    hash.is_empty() || !scanned.contains(&hash)
                })
                .cloned()
                .collect();
            let queued_hit = if do_ai {
                all_paths
                    .iter()
                    .filter(|p| queue_face.contains(p.to_string_lossy().as_ref()))
                    .count()
            } else {
                0
            };
            let skipped = all_paths.len() - kept.len();
            logger::log_info(&format!(
                "[scan.incr] album={album_id} 增量模式（统一判据 photo_hash）| 目录 {} 张 · 待处理 {} 张 · 跳过 {skipped} 张（其中待重做人脸 {} 张）",
                all_paths.len(),
                kept.len(),
                queued_hit
            ));
            kept
        };
        timing.span_with("差集", t_diff, &format!("待处理{}张", pending.len()));

        // ===================================================================
        // P10：相册级「零变化」早退
        //
        // 全局批量增量扫几十个已入库相册时，每个都要走完全部阶段（含多次 spawn_blocking
        // 与 microservice 调用），绝大部分相册其实一张新照片都没有。
        //
        // 正确表达是「**文件级差集为空**」而不是「凭记录不看目录」——
        // 后者会漏掉外部改动（用户在资源管理器里换了图但路径未变）。
        // 这里已经真的 walk 过、真的逐张 stat 过，所以早退是安全的。
        // ===================================================================
        if pending.is_empty() {
            logger::log_info(&format!(
                "[scan.incr] album={album_id} 差集为空 → 本相册无变化，跳过全部阶段"
            ));
            logger::log_call_end_with(
                "scan_album_combined",
                _t,
                &format!("OK | 增量无变化 | 目录 {} 张 · 全部跳过", all_paths.len()),
            );
            // BUG-2026-0922-008：这里曾经返回 `total: 0` —— 前端据此显示
            // 「共 0 张」，与「相册里明明有照片」直接矛盾（全局扫描一结束，
            // 所有已入库相册全变成 0/0）。早退只说明「本次没有要处理的」，
            // **不等于相册是空的**，所以 total 必须填真实目录张数。
            // P0（原 T2）：早退路径**也要**补描述索引 —— 这些照片在 photo_content_scan
            // 里已存在，差集恒为空；若跳过，重扫「内容已入库但描述向量缺失」的相册
            // （如 album 57/36，整册 0 条向量）永远补不回来，表现为「修好了却验不过」。
            rebuild_desc_index_after_scan(&app, &state, user_id, &mut timing).await;
            timing.emit("早退·无变化");
            return Ok(CombinedScanOutcome {
                report: ScanReport::new(all_paths.len(), 0, 0, 0),
                rows: Vec::new(),
            });
        }

        // 本地并行线程数：EXIF / 影调是纯本地 IO+CPU 任务，多线程真实摊薄延迟；
        // 夹在 [1,8]，避免小机器上线程过多互抢。
        let threads_local = std::thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or(4)
            .clamp(1, 8);

        // EXIF 扫描（AI 与非 AI 分支都要：AI 分支的 build_records_combined 复用这份数据，
        // 消除此前「同一份 EXIF 读两遍」的浪费）→ 放入阻塞线程
        let t_exif = std::time::Instant::now();
        let exifs = if do_basic {
            let paths2 = pending.clone();
            tauri::async_runtime::spawn_blocking(move || {
                crate::photo_scan::read_exif_paths_parallel(&paths2, threads_local)
            })
            .await
            .map_err(|e| format!("EXIF 任务线程失败: {e}"))?
        } else {
            Vec::new()
        };
        if do_basic {
            timing.span_with("EXIF", t_exif, &format!("{}线程·{}张", threads_local, exifs.len()));
        }

        // ===================================================================
        // P-OPT3（点 1）：三腿并发 —— 影调 ∥ 语义向量 ∥ AI 识别
        //
        // 现状是三条腿严格串行 await，但三者**彼此零依赖**：
        //   - 影调是纯本地解码+直方图，与任何模型无关；
        //   - 语义腿打 /embed_batch（CLIP 图像塔），AI 腿打 /classify_batch
        //     （det/face/ocr），不同端点、不同会话，互不消费对方输出；
        //   - 三者输入都只是上面算好的不可变差集 `pending`。
        // 串行 await 白白丢掉重叠：实测（bench_cpu_gpu_modes.py --overlap 4，P=6）
        // 语义腿 ∥ AI 腿 = 顺序 9905ms → 并发 7636ms，**1.30x**（同一份 CPU 预算
        // 争用使其达不到理论 max() 的 1.67x，但重叠确实发生）。
        //
        // 硬约束照旧：EXIF 是阶段 0，**先跑完**再启动三腿（时间+地点先于语义向量）。
        // 取消语义照旧：两条 HTTP 腿仍只在批次之间检查 `cancel`。
        //
        // ⚠ **并发段的记时纪律**：`span_*` 都是 join 返回之后才调的，
        // 因此每条腿必须把「起点 + 终点」都在 future 内部读出来再带出去，用 `span_ms`
        // 记两者的差。若只把起点带出来、用 `span_with(起点)`，记到的就是
        //「本腿起点 → join 返回」= **最慢那条腿的时长**（实测三段全是 195529ms，
        //  毫无区分度，还会把「阶段重叠」算大）。详见 scan_timing 模块头注释。
        // ===================================================================

        // AI 腿的增量日志：内容在并发前算好，避免把 all_paths 移进 future
        // （future 是 async move，引用不 Copy 的值会被整体搬走）。
        let ai_paths: Vec<String> = if do_ai {
            let v: Vec<String> = pending
                .iter()
                .map(|p| p.to_string_lossy().into_owned())
                .collect();
            logger::log_info(&format!(
                "[scan.incr] album={album_id} AI 识别 | 目录 {} 张 · 待识别 {} 张 · 跳过 {} 张（增量判据：photo_hash）",
                all_paths.len(),
                v.len(),
                all_paths.len().saturating_sub(v.len()),
            ));
            v
        } else {
            Vec::new()
        };

        // 腿 1：影调（本地 CPU，spawn_blocking 不占异步 worker）
        let tone_fut = {
            let paths2 = pending.clone();
            async move {
                if do_tone {
                    // 不在 future 内用 `?`：`?` 会让块的错误类型变成「待推断」，
                    // else 分支的 `Ok(..)` 又给不出约束（E0283）。改成整条 map_err→map。
                    let t0 = std::time::Instant::now();
                    tauri::async_runtime::spawn_blocking(move || {
                        crate::tone::analyze_paths_parallel(&paths2, threads_local)
                    })
                    .await
                    .map_err(|e| format!("影调任务线程失败: {e}"))
                    .map(|r| (t0, std::time::Instant::now(), r))
                } else {
                    Ok((std::time::Instant::now(), std::time::Instant::now(), Vec::new()))
                }
            }
        };

        // 腿 2：语义向量（异步 HTTP → vcr-clip）。**起止都在 future 内**（见上方记时纪律）。
        // 引用一律显式绑定后再进 future：async move 会把非 Copy 的捕获整体搬走，
        // 而 `pending` / `app` / `state` 后面还要用。
        let sem_fut = {
            let pending_ref: &[std::path::PathBuf] = &pending;
            let app_ref = &app;
            let state_ref = &state;
            let cancel_sem = cancel.clone();
            async move {
                if do_semantic {
                    let t0 = std::time::Instant::now();
                    let r = scan_album_embeddings(
                        album_id,
                        user_id,
                        pending_ref,
                        batch,
                        overwrite,
                        app_ref,
                        state_ref,
                        cancel_sem,
                    )
                    .await;
                    Some((t0, std::time::Instant::now(), r))
                } else {
                    None
                }
            }
        };

        // 腿 3：AI 识别（异步 HTTP → vcr-ai）。P8/P9：差集已统一算好，
        // 这里不再自己查一遍 hash（判据统一，也省一次遍历）。
        let ai_fut = {
            let app_ref = &app;
            let cancel_ai = cancel.clone();
            async move {
                if do_ai {
                    let t0 = std::time::Instant::now();
                    crate::vision::classify_paths(&ai_paths, batch, app_ref, Some(cancel_ai), user_id)
                        .await
                        .map(|v| (t0, std::time::Instant::now(), v))
                } else {
                    Ok((
                        std::time::Instant::now(),
                        std::time::Instant::now(),
                        Vec::new(),
                    ))
                }
            }
        };

        let (tone_res, sem_res, ai_res) = tokio::join!(tone_fut, sem_fut, ai_fut);

        // 并发段耗时 = future 自己的 (终点 - 起点)，见上方记时纪律
        let ms = |a: std::time::Instant, b: std::time::Instant| -> f64 {
            b.duration_since(a).as_secs_f64() * 1000.0
        };

        let (t_tone0, t_tone1, tones) = tone_res?;
        if do_tone {
            timing.span_ms(
                "影调",
                ms(t_tone0, t_tone1),
                &format!("{}线程·{}张", threads_local, tones.len()),
            );
        }

        // FEAT-SEM：语义向量扫描与 AI 识别同为异步 HTTP，在 outcome 构建前完成，
        // 结果合并进 CombinedScanOutcome（report 累加，rows 追加）。
        let semantic_outcome: Option<Result<(ScanReport, Vec<UnifiedScanRow>), String>> =
            match sem_res {
                Some((t_sem0, t_sem1, r)) => {
                    timing.span_ms(
                        "语义向量",
                        ms(t_sem0, t_sem1),
                        &format!("批次{}（与AI腿并发）", batch),
                    );
                    Some(r)
                }
                None => None,
            };

        let (t_ai0, t_ai1, vision_results) = ai_res?;
        if do_ai {
            timing.span_ms(
                "AI识别",
                ms(t_ai0, t_ai1),
                &format!("批次{}·{}张（与语义腿并发）", batch, vision_results.len()),
            );
        }

        let t_store = std::time::Instant::now();
        let mut outcome: Result<CombinedScanOutcome, String> = (|| -> Result<CombinedScanOutcome, String> {
            if do_ai {
                let tone_ref = if do_tone { Some(&tones) } else { None };
                // P4：EXIF 由上面第 1 步已读出的那一份传入，本函数不再自己逐张重读
                // （此前同一份 EXIF 被读两遍：第 1 步一遍、这里一遍）。
                let (recs, rows) =
                    build_records_combined(album_id, user_id, &vision_results, tone_ref, &exifs, &app)?;
                let written_count = recs.len();
                {
                    let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
                    db.upsert_photo_contents(&recs).map_err(|e| format!("{:?}", e))?;
                    // 人脸已重做完 → 出队（BUG-2026-1001-015）。只清「本次真的写了的路径」，
                    // 失败/被取消的照片继续留在队列里，下次扫描自动重试。
                    if do_ai && !queue_face.is_empty() {
                        let done: Vec<String> = recs
                            .iter()
                            .map(|r| r.path.clone())
                            .filter(|p| queue_face.contains(p))
                            .collect();
                        match db.face_rebuild_clear(&done) {
                            Ok(n) if n > 0 => logger::log_info(&format!(
                                "[scan.face] album={album_id} 待重做人脸出队 {n} 张"
                            )),
                            Ok(_) => {}
                            Err(e) => logger::log_info(&format!(
                                "[scan.face] album={album_id} 出队失败（下次扫描会重试）: {e}"
                            )),
                        }
                    }
                }
                // BUG-2026-0922-008：`total` 曾经填 `vision_results.len()`（= 差集大小）。
                // 增量模式下差集常常为 0，前端就把有照片的相册显示成「共 0 张」。
                // 现在 total = 目录真实张数；本次处理了多少交给 `processed`。
                let report = ScanReport::new(
                    all_paths.len(),
                    vision_results.len(),
                    written_count,
                    vision_results.iter().filter(|r| r.error.is_some()).count(),
                );
                Ok(CombinedScanOutcome { report, rows })
            } else {
                // P2：非 AI 分支也必须落库。
                //
                // 旧行为：只在内存拼 `UnifiedScanRow` 给前端看 → `written: 0`。
                // 三个后果，按严重度排序：
                //   ① **增量扫描对它永久失效**：差集判据是 `photo_content_scan` 有没有这一行，
                //      不落库 ⇒ 每次扫描都把它当新照片，全量重做（这是用户最直观的「白等」）。
                //   ② **数据丢失缺陷**：刷新页面/切走再回来，刚扫出的 EXIF/影调全没了。
                //   ③ 前端表格显示的 `total` 有值而 `written` 恒为 0，语义自相矛盾。
                //
                // 实现上**先造 records、再由 records 派生 rows**（而不是像旧代码那样
                // 两个循环各拼一遍）：DB 与 UI 同源，杜绝「表里有、库里没有」这类漂移。
                let recs = build_records_from_exif_tone(album_id, user_id, &exifs, &tones);

                // 供前端表格展示：影调/EXIF 按路径索引（与 recs 同一份数据）
                let tone_map: std::collections::HashMap<&str, &crate::tone::PhotoTone> =
                    tones.iter().map(|t| (t.path.as_str(), t)).collect();
                let exif_map: std::collections::HashMap<&str, &crate::photo_scan::PhotoExif> =
                    exifs.iter().map(|e| (e.path.as_str(), e)).collect();

                let mut all_rows: Vec<UnifiedScanRow> = Vec::with_capacity(recs.len());
                for rec in &recs {
                    let ex = exif_map.get(rec.path.as_str());
                    let tone = tone_map.get(rec.path.as_str());
                    let file_name = Path::new(&rec.path)
                        .file_name()
                        .map(|s| s.to_string_lossy().into_owned())
                        .unwrap_or_default();
                    all_rows.push(UnifiedScanRow {
                        file_name,
                        path: rec.path.clone(),
                        iso: ex.and_then(|e| e.iso.clone()),
                        aperture: ex.and_then(|e| e.aperture.clone()),
                        shutter_speed: ex.and_then(|e| e.shutter_speed.clone()),
                        focal_length: ex.and_then(|e| e.focal_length.clone()),
                        shoot_time: ex.and_then(|e| e.shoot_time.clone()),
                        iso_num: ex.and_then(|e| e.iso_num),
                        focal_num: ex.and_then(|e| e.focal_num),
                        aperture_num: ex.and_then(|e| e.aperture_num),
                        shutter_num: ex.and_then(|e| e.shutter_num),
                        tone_type: tone.and_then(|t| t.tone_type.map(|e| e.key().to_string())),
                        avg_luma: tone.and_then(|t| t.avg_luma),
                        category: None,
                        sub_category: None,
                        label: None,
                        confidence: None,
                        top3: Vec::new(),
                        person_ids: Vec::new(),
                        person_count: 0,
                    });
                }

                // P2 落库：写失败必须报错而不是静默通过 —— 否则 `written` 会撒谎，
                // 用户以为扫完了，实际下次仍是全量。
                let written_count = recs.len();
                {
                    let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
                    db.upsert_photo_contents(&recs).map_err(|e| format!("{:?}", e))?;
                }
                logger::log_info(&format!(
                    "[scan.incr] album={album_id} 非AI分支落库 | EXIF {} 张 · 影调 {} 张 → 写入 {written_count} 条（照片级去重后）",
                    exifs.len(),
                    tones.len(),
                ));
                Ok(CombinedScanOutcome {
                    // BUG-2026-0922-008：同样不能把 `written_count` 当 total。
                    // 非 AI 分支只处理 diff 里的照片，写库数与「相册有多大」是两件事。
                    report: ScanReport::new(all_paths.len(), recs.len(), written_count, 0),
                    rows: all_rows,
                })
            }
        })();
        let store_note = match &outcome {
            Ok(o) => format!("写入{}条", o.report.written),
            Err(_) => "失败".to_string(),
        };
        timing.span_with("构建+落库", t_store, &store_note);

        // FEAT-SEM：合并语义向量扫描结果；语义子任务失败则整体报错（用户明确勾选，
        // 部分成功无意义——向量未入库，搜索仍搜不到）
        match semantic_outcome {
            Some(Err(e)) => outcome = Err(format!("语义扫描失败: {e}")),
            Some(Ok((report, rows))) => {
                if let Ok(o) = outcome.as_mut() {
                    // BUG-2026-0922-008：**只能累加 failed，written 取 max**。
                    //
                    // `total` / `processed` / `skipped` 都是「相册目录」维度的量，
                    // 而两条腿跑的是**同一个相册的同一份差集**：
                    //   total      两侧完全相同 → 相加会翻倍成 2N
                    //   processed  两侧都是同一个差集大小 → 相加会翻倍
                    //   skipped    相加同样翻倍
                    // 旧代码只累加 total 而 total 恰好是差集大小，所以「翻倍」被掩盖了。
                    //
                    // `written` 也不能相加（BUG-2026-0928-002）：内容表与向量表各 412 行，
                    // 相加后「入库 824」> 「共 412 张」。口径与理由见 merge_semantic_report。
                    // 语义分支的跳过数另有归因，走独立日志（见 `[scan.incr] … 向量 |`），
                    // 不往相册级报告里混。
                    merge_semantic_report(&mut o.report, &report);
                    o.rows.extend(rows);
                }
            }
            None => {}
        }

        match &outcome {
            Ok(o) => logger::log_call_end_with(
                "scan_album_combined",
                _t,
                &format!("OK | total={} written={}", o.report.total, o.report.written),
            ),
            Err(e) => logger::log_call_end_with("scan_album_combined", _t, &format!("ERR | {e}")),
        }
        // FEAT-044：组合扫描入库成功后预热缩略图（仅 do_ai 路径写库，prewarm 也只对 do_ai 生效）
        let t_prewarm = std::time::Instant::now();
        if do_ai && outcome.is_ok() {
            let prewarm_paths: Vec<String> = vision_results
                .iter()
                .filter(|r| r.error.is_none())
                .map(|r| r.path.clone())
                .collect();
            if !prewarm_paths.is_empty() {
                let _ = prewarm_thumbs_after_scan(&app, &state, album_id, user_id, &prewarm_paths).await;
                timing.span_with("缩略图预热", t_prewarm, &format!("{}张", prewarm_paths.len()));
            }
        }
        // v5 语义分类：扫描完成后自动重建分类命中（关键词向量已缓存，成本毫秒~秒级）。
        // 失败不阻塞扫描结果——用户仍可在分类页手动「重建」。
        let t_rebuild = std::time::Instant::now();
        if outcome.is_ok() && (do_ai || do_semantic) {
            match crate::category::rebuild_semantic_hits(&app, &state, user_id).await {
                Ok(rep) => {
                    if rep.skipped {
                        // 输入指纹未变：命中表就是当前输入的结果，不必重写 2 万行
                        logger::log_info(&format!(
                            "[scan] 分类命中未变，跳过重建（沿用 {} 条命中）· {}ms",
                            rep.hits, rep.ms
                        ));
                        timing.span_with("分类重建", t_rebuild, "跳过·输入未变");
                    } else {
                        logger::log_info(&format!(
                            "[scan] 分类命中已重建：分类 {} · 命中 {} · 索引 {} · {}ms",
                            rep.categories, rep.hits, rep.indexed, rep.ms
                        ));
                        timing.span_with("分类重建", t_rebuild, &format!("命中{}", rep.hits));
                    }
                }
                Err(e) => {
                    logger::log_info(&format!("[scan] 分类重建跳过（不影响扫描）：{e}"));
                    timing.span_with("分类重建", t_rebuild, "跳过");
                }
            }
        }
        // P0（原 T2）：正常路径 —— 必须在 `upsert_photo_contents` 之后（EXIF 依赖已满足）
        if outcome.is_ok() {
            rebuild_desc_index_after_scan(&app, &state, user_id, &mut timing).await;
        }
        // 细粒度耗时汇总（一行看清本次扫描每个板块各花了多少）
        timing.emit(&format!(
            "{} | 目录{}张",
            if overwrite { "全量" } else { "增量" },
            all_paths.len()
        ));
        outcome
    }

    /// 单相册内容读表（分页）：把已扫描入库的记录读出供前端表格展示
    ///
    /// - 返回 `Vec<db::AlbumContentRow>`（统一字段：EXIF + 影调 + AI）
    /// - 返回同时通过 `meta` 字段（前端用）返回 total 供分页计算
    #[tauri::command]
    pub async fn read_album_content(
        album_id: i64,
        page: i64,
        page_size: i64,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<(Vec<db::AlbumContentRow>, i64), String> {
        let _t = log_call!("read_album_content", &format!("album_id={album_id} page={page} page_size={page_size}"));
        let user_id = require_user(&session)?;

        let r = (|| -> Result<(Vec<db::AlbumContentRow>, i64), String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            // FEAT-095：归档 / 隐藏虚拟相册分支 —— 其照片的 album_id 仍指向原相册，
            // 不能走 `WHERE album_id = ?`，改按 photo_marks 的路径集合读（分页在此之前一次性取全量，
            // 归档 / 隐藏量级远小于普通相册）。
            let kind: String = db
                .conn()
                .query_row(
                    "SELECT kind FROM albums WHERE id = ?1 AND user_id = ?2",
                    rusqlite::params![album_id, user_id],
                    |r| r.get::<_, Option<String>>(0),
                )
                .ok()
                .flatten()
                .unwrap_or_else(|| db::ALBUM_KIND_NORMAL.to_string());
            if db::is_virtual_album_kind(&kind) {
                let mark_state = if kind == db::ALBUM_KIND_ARCHIVED {
                    db::MARK_ARCHIVED
                } else {
                    db::MARK_HIDDEN
                };
                let marked = db
                    .list_photo_marks(user_id, mark_state)
                    .map_err(|e| format!("{:?}", e))?;
                let rows = db
                    .read_content_by_paths(user_id, &marked)
                    .map_err(|e| format!("{:?}", e))?;
                let total = rows.len() as i64;
                let offset = ((page - 1) * page_size).max(0) as usize;
                let page_rows: Vec<db::AlbumContentRow> =
                    rows.into_iter().skip(offset).take(page_size.max(0) as usize).collect();
                return Ok((page_rows, total));
            }
            db.read_album_content(album_id, user_id, page, page_size).map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok((rows, total)) => logger::log_call_end_with(
                "read_album_content",
                _t,
                &format!("OK | rows={} total={}", rows.len(), total),
            ),
            Err(e) => logger::log_call_end_with("read_album_content", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// 带过滤条件的内容搜索（FEAT-026）
    ///
    /// - `keyword` 空串不启用关键词过滤
    /// - `filters` 各字段 `None` 不启用该维度过滤；有值才参与范围/枚举限定
    #[tauri::command]
    pub async fn search_photo_content_with_filters(
        keyword: String,
        album_id: i64,
        filters: ContentScanFilters,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<db::AlbumContentRow>, String> {
        let _t = log_call!("search_photo_content_with_filters", &format!("album_id={album_id} keyword={keyword} filters={filters:?}"));
        let user_id = require_user(&session)?;

        let r = (|| -> Result<Vec<db::AlbumContentRow>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            let db_filters = db::ContentFilters {
                iso_min: filters.iso_min,
                iso_max: filters.iso_max,
                shutter_min: filters.shutter_min,
                shutter_max: filters.shutter_max,
                aperture_min: filters.aperture_min,
                aperture_max: filters.aperture_max,
                focal_min: filters.focal_min,
                focal_max: filters.focal_max,
                tone_type: filters.tone_type,
            };
            db.search_photo_content_with_filters(
                &keyword,
                user_id,
                Some(album_id),
                &db_filters,
            )
            .map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(list) => logger::log_call_end_with(
                "search_photo_content_with_filters",
                _t,
                &format!("OK | hits={}", list.len()),
            ),
            Err(e) => logger::log_call_end_with(
                "search_photo_content_with_filters",
                _t,
                &format!("ERR | {e}"),
            ),
        }
        r
    }

    /// 跨相册照片时间线（FEAT-033）：返回当前用户全部已扫描照片按时间升序
    #[tauri::command]
    pub async fn list_timeline(
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<db::ContentSearchHit>, String> {
        let _t = log_call!("list_timeline", "");
        let user_id = require_user(&session)?;

        let r = (|| -> Result<Vec<db::ContentSearchHit>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.list_timeline(user_id).map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(list) => logger::log_call_end_with("list_timeline", _t, &format!("OK | rows={}", list.len())),
            Err(e) => logger::log_call_end_with("list_timeline", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// FEAT-122：时间线骨架（按月计数 + 统计读数）
    ///
    /// 实测 24,980 张的库：< 20 ms / 约 3 KB（对比 `list_timeline` 的 15 MB）。
    /// 前端拿它画左栏、年组统计 + 算出每个月的**占位高度**。
    #[tauri::command]
    pub async fn timeline_index(
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<db::TimelineIndex, String> {
        let _t = log_call!("timeline_index", "");
        let user_id = require_user(&session)?;
        let r = (|| -> Result<db::TimelineIndex, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.timeline_index(user_id).map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(idx) => logger::log_call_end_with(
                "timeline_index",
                _t,
                &format!("OK | months={} total={}", idx.months.len(), idx.total),
            ),
            Err(e) => logger::log_call_end_with("timeline_index", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// 把磁盘上已不存在的缩略图路径置 None，返回过滤条数（BUG-2026-1028-014）
///
/// 为什么必须做：`thumb_path` 来自 `photo_thumb_cache`，那只是一张**缓存表** ——
/// 行在 ≠ 文件在。实测 24,917 行里 13,292 行（53.3%）指向的文件已被清掉。
/// 时间线以前把它当事实直接下发，前端就渲染 `<img src=死路径>` → 空白卡片；
/// 而前端的兜底 `ensureThumbs` 只看 `thumb_path == null`，死路径永远进不了兜底队列。
///
/// 成本：每页 ≤300 次 `is_file()`（实测 < 2ms），且只对带 thumb 的卡片做。
/// 置 None 后前端会走 `get_photo_thumbs` 当场重生成，那条链路校验存活并 upsert，
/// 所以死行会随着浏览被逐条覆盖，越用越自愈。
pub(super) fn drop_dead_thumb_links(cards: &mut [db::TimelineCard]) -> usize {
    let mut dropped = 0;
    for c in cards.iter_mut() {
        let dead = c
            .thumb_path
            .as_deref()
            .map(|t| !Path::new(t).is_file())
            .unwrap_or(false);
        if dead {
            c.thumb_path = None;
            dropped += 1;
        }
    }
    dropped
}

/// FEAT-122：取某个月的一页时间线卡片（带 `thumb_path`）
    ///
    /// - `year = "未记录"` → 无拍摄时间的那一组
    /// - `limit <= 0` → 不限（按月整包拉，最大月 952 张）
    #[tauri::command]
    pub async fn timeline_month(
        year: String,
        month: String,
        limit: Option<i64>,
        offset: Option<i64>,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<db::TimelineCard>, String> {
        let _t = log_call!("timeline_month", &format!("{year}-{month}"));
        let user_id = require_user(&session)?;
        let mut r = (|| -> Result<Vec<db::TimelineCard>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.timeline_month(user_id, &year, &month, limit.unwrap_or(0), offset.unwrap_or(0))
                .map_err(|e| format!("{:?}", e))
        })();
        let mut dead_links = 0usize;
        if let Ok(cards) = r.as_mut() {
            dead_links = drop_dead_thumb_links(cards);
        }
        match &r {
            Ok(cards) => logger::log_call_end_with(
                "timeline_month",
                _t,
                &format!("OK | rows={} with_thumb={} dead_thumb={dead_links}", cards.len(), cards.iter().filter(|c| c.thumb_path.is_some()).count()),
            ),
            Err(e) => logger::log_call_end_with("timeline_month", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// FEAT-201：某拍摄日（YYYY-MM-DD）的一页照片（概览「那年今日」全页直达）
    ///
    /// 与 timeline_month 同款分页 + 死链缩略图清理；首屏 300 张，前端滚动追加。
    #[tauri::command]
    pub async fn timeline_day(
        day: String,
        limit: Option<i64>,
        offset: Option<i64>,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<db::TimelineCard>, String> {
        let _t = log_call!("timeline_day", &format!("{day}"));
        let user_id = require_user(&session)?;
        let mut r = (|| -> Result<Vec<db::TimelineCard>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.timeline_day(user_id, &day, limit.unwrap_or(300).clamp(1, 20000), offset.unwrap_or(0).max(0))
                .map_err(|e| format!("{:?}", e))
        })();
        let mut dead_links = 0usize;
        if let Ok(cards) = r.as_mut() {
            dead_links = drop_dead_thumb_links(cards);
        }
        match &r {
            Ok(cards) => logger::log_call_end_with(
                "timeline_day",
                _t,
                &format!("OK | rows={} with_thumb={} dead_thumb={dead_links}", cards.len(), cards.iter().filter(|c| c.thumb_path.is_some()).count()),
            ),
            Err(e) => logger::log_call_end_with("timeline_day", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// FEAT-201：最近导入的一页照片（按入库序倒序，概览「最近导入」全页直达）
    #[tauri::command]
    pub async fn timeline_recent(
        limit: Option<i64>,
        offset: Option<i64>,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<db::TimelineCard>, String> {
        let _t = log_call!("timeline_recent", "");
        let user_id = require_user(&session)?;
        let mut r = (|| -> Result<Vec<db::TimelineCard>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.timeline_recent(user_id, limit.unwrap_or(300).clamp(1, 20000), offset.unwrap_or(0).max(0))
                .map_err(|e| format!("{:?}", e))
        })();
        let mut dead_links = 0usize;
        if let Ok(cards) = r.as_mut() {
            dead_links = drop_dead_thumb_links(cards);
        }
        match &r {
            Ok(cards) => logger::log_call_end_with(
                "timeline_recent",
                _t,
                &format!("OK | rows={} with_thumb={} dead_thumb={dead_links}", cards.len(), cards.iter().filter(|c| c.thumb_path.is_some()).count()),
            ),
            Err(e) => logger::log_call_end_with("timeline_recent", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// FEAT-205：某拍摄年份（YYYY）的一页照片（回忆页「年度回顾」全页直达）
    ///
    /// 与 timeline_month 同款分页 + 死链缩略图清理；整年上万张时分页是硬要求。
    #[tauri::command]
    pub async fn timeline_year(
        year: String,
        limit: Option<i64>,
        offset: Option<i64>,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<db::TimelineCard>, String> {
        let _t = log_call!("timeline_year", &format!("{year}"));
        let user_id = require_user(&session)?;
        let mut r = (|| -> Result<Vec<db::TimelineCard>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.timeline_year(user_id, &year, limit.unwrap_or(300).clamp(1, 20000), offset.unwrap_or(0).max(0))
                .map_err(|e| format!("{:?}", e))
        })();
        let mut dead_links = 0usize;
        if let Ok(cards) = r.as_mut() {
            dead_links = drop_dead_thumb_links(cards);
        }
        match &r {
            Ok(cards) => logger::log_call_end_with(
                "timeline_year",
                _t,
                &format!("OK | rows={} with_thumb={} dead_thumb={dead_links}", cards.len(), cards.iter().filter(|c| c.thumb_path.is_some()).count()),
            ),
            Err(e) => logger::log_call_end_with("timeline_year", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// FEAT-123：全局概览快照
    ///
    /// 改前：概览页要拉 `list_timeline`（24,980 行 / 14,438 KB）+ 5 个命令，
    /// 实测一次构建横跨 3~44 秒。现在：后端算一次聚合（带签名缓存，落
    /// `overview_cache` 表，重启后仍命中），返回 2~4 KB 快照；
    /// 照片库没变时**一句聚合都不跑**。
    #[tauri::command]
    pub async fn overview_stats(
        today_md: String,
        today_year: i32,
        force: Option<bool>,
        app: tauri::AppHandle,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<db::OverviewStats, String> {
        let _t = log_call!("overview_stats", &format!("md={today_md} y={today_year}"));
        let user_id = require_user(&session)?;
        let r = async {
            let model = crate::category::current_model_id(&app).await?;
            let db = state.0.lock().map_err(|e| format!("{e}"))?;
            db.overview_stats(user_id, &model, &today_md, today_year, force.unwrap_or(false))
                .map_err(|e| format!("{e}"))
        }
        .await;
        match &r {
            Ok(s) => logger::log_call_end_with(
                "overview_stats",
                _t,
                &format!(
                    "OK | total={} months={} known={} indexed={}",
                    s.total_scanned,
                    s.months.len(),
                    s.known,
                    s.indexed
                ),
            ),
            Err(e) => logger::log_call_end_with("overview_stats", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// 内容分类两级聚合（FEAT-048）：大类 → 细类计数 + 各大类封面（置信度最高）
    #[tauri::command]
    pub async fn list_content_categories(
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<db::CategoryGroupRow>, String> {
        let _t = log_call!("list_content_categories", "");
        let user_id = require_user(&session)?;
        let r = (|| -> Result<Vec<db::CategoryGroupRow>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.list_content_categories(user_id)
                .map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(list) => logger::log_call_end_with(
                "list_content_categories",
                _t,
                &format!("OK | groups={}", list.len()),
            ),
            Err(e) => logger::log_call_end_with("list_content_categories", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// 按大类/细类列出照片（FEAT-048 分类浏览二级视图）
    #[tauri::command]
    pub async fn list_photos_by_category(
        category: String,
        sub_category: Option<String>,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<db::ContentSearchHit>, String> {
        let _t = log_call!(
            "list_photos_by_category",
            &format!("category={category} sub={sub_category:?}")
        );
        let user_id = require_user(&session)?;
        let r = (|| -> Result<Vec<db::ContentSearchHit>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.list_photos_by_category(user_id, &category, sub_category.as_deref())
                .map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(list) => logger::log_call_end_with(
                "list_photos_by_category",
                _t,
                &format!("OK | rows={}", list.len()),
            ),
            Err(e) => logger::log_call_end_with("list_photos_by_category", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// 地点聚合（FEAT-049）：geo_index 离线反查 + 回写 location 缓存
    #[tauri::command]
    pub async fn list_photo_locations(
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<db::LocationGroupRow>, String> {
        let _t = log_call!("list_photo_locations", "");
        let user_id = require_user(&session)?;
        let r = (|| -> Result<Vec<db::LocationGroupRow>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.list_photo_locations(user_id)
                .map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(list) => logger::log_call_end_with(
                "list_photo_locations",
                _t,
                &format!(
                    "OK | groups={} named_photos={}",
                    list.len(),
                    list.iter().filter(|g| g.location.is_some()).map(|g| g.count).sum::<i64>()
                ),
            ),
            Err(e) => logger::log_call_end_with("list_photo_locations", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// 按地点列出照片（FEAT-049 地点浏览二级视图；None = 未记录地点组）
    ///
    /// 分页（FEAT-204）：limit/offset 可选——不传时回退全量（兼容旧调用方）；
    /// 前端地点详情页按「首屏 300 / 步进 150」翻页 + 缩略图按页生成。
    #[tauri::command]
    pub async fn list_photos_by_location(
        location: Option<String>,
        limit: Option<i64>,
        offset: Option<i64>,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<db::ContentSearchHit>, String> {
        let _t = log_call!(
            "list_photos_by_location",
            &format!("location={location:?} limit={limit:?} offset={offset:?}")
        );
        let user_id = require_user(&session)?;
        let r = (|| -> Result<Vec<db::ContentSearchHit>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.list_photos_by_location(
                user_id,
                location.as_deref(),
                limit.unwrap_or(1_000_000),
                offset.unwrap_or(0),
            )
            .map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(list) => logger::log_call_end_with(
                "list_photos_by_location",
                _t,
                &format!("OK | rows={}", list.len()),
            ),
            Err(e) => logger::log_call_end_with("list_photos_by_location", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// 设置照片用户标签（FEAT-050 覆盖式保存；返回规范化后的标签列表）
    ///
    /// 评分走既有 photo_ratings 体系（set_photo_rating / get_photo_ratings）。
    #[tauri::command]
    pub async fn set_photo_tags(
        path: String,
        tags: Vec<String>,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<String>, String> {
        let _t = log_call!("set_photo_tags", &format!("path={path} tags={}", tags.len()));
        let user_id = require_user(&session)?;
        let r = (|| -> Result<Vec<String>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.set_photo_tags(user_id, &path, &tags)
                .map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(list) => logger::log_call_end_with("set_photo_tags", _t, &format!("OK | tags={}", list.len())),
            Err(e) => logger::log_call_end_with("set_photo_tags", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// 读取照片用户标签（FEAT-050；无记录/无标签返回空数组）
    #[tauri::command]
    pub async fn get_photo_tags(
        path: String,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<String>, String> {
        let _t = log_call!("get_photo_tags", &format!("path={path}"));
        let user_id = require_user(&session)?;
        let r = (|| -> Result<Vec<String>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.get_photo_tags(user_id, &path)
                .map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(list) => logger::log_call_end_with("get_photo_tags", _t, &format!("OK | tags={}", list.len())),
            Err(e) => logger::log_call_end_with("get_photo_tags", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// 手动修改单张照片的地点（FEAT-260：大图查看器地点行内编辑）
    ///
    /// 写 photo_content_scan.location；空串 = 清除地点。
    /// 非空时归一化为官方「省 · 市」口径并回写区域代表坐标（让无 GPS 照片也能上地图）。
    /// 返回归一化后的地点与坐标，前端据此即时刷新面板。
    #[tauri::command]
    pub async fn set_photo_location(
        path: String,
        location: String,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<db::PhotoLocationUpdate, String> {
        let _t = log_call!("set_photo_location", &format!("path={path}"));
        let user_id = require_user(&session)?;
        let r = (|| -> Result<db::PhotoLocationUpdate, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.set_photo_location(user_id, &path, &location)
                .map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(v) => logger::log_call_end_with(
                "set_photo_location",
                _t,
                &format!("OK | location={:?} lat={:?} lon={:?}", v.location, v.lat, v.lon),
            ),
            Err(e) => logger::log_call_end_with("set_photo_location", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// FEAT-280：批量设置照片地点（多选设置；`only_empty` 默认 true，只对无地点的照片生效）
    ///
    /// 地点先归一化为官方「省 · 市」口径并回写区域代表坐标；
    /// 已有地点的照片（only_empty=true）跳过，尚无扫描记录的路径计入 missing。
    #[tauri::command]
    pub async fn batch_set_photo_location(
        paths: Vec<String>,
        location: String,
        only_empty: Option<bool>,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<db::PhotoLocationBatchOutcome, String> {
        let _t = log_call!("batch_set_photo_location", &format!("n={} loc={location}", paths.len()));
        let user_id = require_user(&session)?;
        let only_empty = only_empty.unwrap_or(true);
        let r = (|| -> Result<db::PhotoLocationBatchOutcome, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.batch_set_photo_location(user_id, &paths, &location, only_empty)
                .map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(v) => logger::log_call_end_with(
                "batch_set_photo_location",
                _t,
                &format!(
                    "OK | updated={} skipped={} missing={} loc={:?}",
                    v.updated, v.skipped, v.missing, v.location
                ),
            ),
            Err(e) => logger::log_call_end_with("batch_set_photo_location", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// FEAT-280：相册绑定地点 → 把相册内无地点的照片绑定为相册地点
    ///
    /// 相册地点先归一化为「省 · 市」并回写区域代表坐标；已有地点的照片保留不动。
    #[tauri::command]
    pub async fn sync_album_location_to_photos(
        album_id: i64,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<db::PhotoLocationBatchOutcome, String> {
        let _t = log_call!("sync_album_location_to_photos", &format!("album_id={album_id}"));
        let user_id = require_user(&session)?;
        let r = (|| -> Result<db::PhotoLocationBatchOutcome, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            let album = db.get_album(album_id, user_id).map_err(|e| format!("{:?}", e))?;
            let loc = album.location.unwrap_or_default();
            db.apply_album_location_to_photos(user_id, album_id, &loc)
                .map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(v) => logger::log_call_end_with(
                "sync_album_location_to_photos",
                _t,
                &format!(
                    "OK | updated={} skipped={} loc={:?}",
                    v.updated, v.skipped, v.location
                ),
            ),
            Err(e) => logger::log_call_end_with("sync_album_location_to_photos", _t, &format!("ERR | {e}")),
        }
        r
    }

    /// 智能搜索（FEAT-034）：关键词宽匹配 + 多维筛选，跨相册
    #[allow(clippy::too_many_arguments)]
    #[tauri::command]
    pub async fn smart_search(
        keyword: String,
        date_from: Option<String>,
        date_to: Option<String>,
        location: Option<String>,
        category: Option<String>,
        label: Option<String>,
        person_id: Option<String>,
        tone_type: Option<String>,
        // FEAT-154：结果条数上限（None = 不截断，老调用方行为不变）
        limit: Option<usize>,
        // FEAT-SEM：语义融合开关与相对相关度下限（默认开启 / 0.005，见 SEMANTIC_REL_FLOOR_DEFAULT）
        include_semantic: Option<bool>,
        min_similarity: Option<f64>,
        // 星级过滤：只要评分 ≥ N 的照片（None / 0 = 不限）。
        //
        // 为什么在**命令层**过滤而不是写进 SQL：语义召回的两路（图像塔 / 描述塔）
        // 走的是 `lookup_hits_keyed`，根本不经过关键词那段 SQL —— 只在 SQL 里加条件
        // 会造成「标签模式下按星级筛了，语义模式下没筛」的诡异差异。
        // 这里对**融合后的全集**统一筛一遍，再截断 limit，两个模式行为一致。
        min_rating: Option<i64>,
        app: tauri::AppHandle,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<Vec<db::SmartHit>, String> {
        let _t = log_call!("smart_search", &format!("keyword={keyword}"));
        let user_id = require_user(&session)?;

        let r = (|| -> Result<Vec<db::SmartHit>, String> {
            let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
            db.smart_search(
                user_id,
                &keyword,
                date_from.as_deref(),
                date_to.as_deref(),
                location.as_deref(),
                category.as_deref(),
                label.as_deref(),
                person_id.as_deref(),
                tone_type.as_deref(),
            )
            .map_err(|e| format!("{:?}", e))
        })();
        match &r {
            Ok(list) => {
                logger::log_call_end_with("smart_search", _t, &format!("OK | hits={}", list.len()))
            }
            Err(e) => logger::log_call_end_with("smart_search", _t, &format!("ERR | {e}")),
        }
        let mut hits = r?;

        // FEAT-SEM：语义融合（keyword 非空 + 未显式关闭 + CLIP 已就绪）
        // 任何环节不可用 → 静默降级纯关键词结果，对用户无感
        let kw = keyword.trim().to_string();
        if !kw.is_empty() && include_semantic != Some(false) {
            // FEAT-155：`minSimilarity` 的语义已从「绝对余弦」改为「本路相对相关度下限」。
            // 旧语义（0.30/0.45 绝对余弦）已废弃：图像塔与描述塔的余弦尺度差一倍以上，
            // 同一个绝对值不可能同时对两路成立。前端关键词搜索不传此参（只有以图搜图传）。
            let rel_floor = min_similarity.unwrap_or(SEMANTIC_REL_FLOOR_DEFAULT).clamp(0.0, 0.5);
            let kind = query_kind(&kw);
            let (w_img, w_desc) = lane_weights(kind);
            // FEAT-155：描述路折叠只对物体词生效。结构化 query（日期/地点/文档）下，
            // 「同一段描述」的那一大批照片**就是答案**（「2019年6月」有 239 张），
            // 折叠反而会把正确答案挡在门外（实测 P@10 从 100% 掉到 10%）。
            let fold = match kind {
                QueryKind::Object => DESC_FOLD_PER_TEXT_OBJECT,
                _ => 0,
            };
            // FEAT-154：整条搜索**只编码一次** —— 图像路与描述路共用同一个查询向量。
            // 旧代码两路各调一次 /embed_text（实测 45ms/次 + 一次服务 ensure）。
            match semantic_query_vector(&kw, &app).await {
                Err(e) => logger::log_info(&format!("[smart_search] 语义编码降级: {e}")),
                Ok(q) => {
                    // 第一路：图像向量语义（扁平索引 + rayon 并行点积）
                    let img_lane = match image_rank(&app, &state, user_id, &q, rel_floor).await {
                        Ok(v) => v,
                        Err(e) => {
                            // 降级是预期行为（模型未下载/服务未启动/向量库为空），不打扰用户；
                            // 但**必须落日志**：此前只 eprintln!，用户与排查者都看不到原因，
                            // 导致「语义检索突然失效但无任何提示」（BUG-2026-0920-006）
                            logger::log_info(&format!("[smart_search] 图像语义降级: {e}"));
                            LaneRank::default()
                        }
                    };
                    // FEAT-067 第二路：描述向量语义（时间/地点/场景/标签/人物真名）
                    let desc_lane = match crate::textdesc::rank_by_text_with_query(
                        &app,
                        &state,
                        user_id,
                        &q,
                        rel_floor,
                        SEMANTIC_DESC_CANDIDATES,
                        fold,
                    )
                    .await
                    {
                        Ok(v) => v,
                        Err(e) => {
                            logger::log_info(&format!("[smart_search] 描述语义降级: {e}"));
                            LaneRank::default()
                        }
                    };
                    if !img_lane.hits.is_empty() || !desc_lane.hits.is_empty() {
                        // 两路的基线/峰值必须落进日志：下一次「匹配度看着不对」时，
                        // 第一件事就是看这两条值是不是又漂了（`median` 差一倍以上＝换档/换预处理）
                        logger::log_info(&format!(
                            "[smart_search] query类型={} 权重=图{:.1}/描{:.1} 折叠={} | \
                             图像路 中位{:.4} 峰值rel{:.4} 命中{} / {} 行 | \
                             描述路 中位{:.4} 峰值rel{:.4} 命中{} / {} 行",
                            kind.as_str(),
                            w_img,
                            w_desc,
                            fold,
                            img_lane.median,
                            img_lane.rel_max,
                            img_lane.hits.len(),
                            img_lane.total,
                            desc_lane.median,
                            desc_lane.rel_max,
                            desc_lane.hits.len(),
                            desc_lane.total,
                        ));
                        let (n_img, n_desc, before) =
                            (img_lane.hits.len(), desc_lane.hits.len(), hits.len());
                        hits = fuse_ranked(hits, img_lane, desc_lane, kind, user_id, &state).await?;
                        logger::log_call_end_with(
                            "smart_search.semantic",
                            _t,
                            &format!(
                                "OK | 图像语义 {} · 描述语义 {} · 融合 {} → {}",
                                n_img,
                                n_desc,
                                before,
                                hits.len()
                            ),
                        );
                    }
                }
            }
        }
        // FEAT-154：按需截断 —— 前端一页只渲染 limit 条，剩下的不查缩略图
        // 星级过滤必须发生在截断**之前**：先取 300 条再筛掉 290 条，用户看到的是 10 张，
        // 而不是「本来有 40 张 ≥4 星的」。
        if let Some(min) = min_rating {
            if min > 0 && !hits.is_empty() {
                // 空结果时不要查库：`get_photo_ratings` 会拼出 `IN ()` 这种非法 SQL，
                // 一次空命中不该把整次搜索变成报错（"没有结果"本来就是合法答案）。
                let db = state.0.lock().map_err(|e| format!("{:?}", e))?;
                let paths: Vec<String> = hits.iter().map(|h| h.path.clone()).collect();
                let rated: std::collections::HashMap<String, i64> = db
                    .get_photo_ratings(user_id, &paths)
                    .map_err(|e| format!("{:?}", e))?
                    .into_iter()
                    .collect();
                let before = hits.len();
                hits.retain(|h| rated.get(&h.path).copied().unwrap_or(0) >= min);
                logger::log_info(&format!(
                    "[smart_search] 星级 ≥{min} 过滤: {before} → {}",
                    hits.len()
                ));
            }
        }
        if let Some(l) = limit {
            if l > 0 && hits.len() > l {
                hits.truncate(l);
            }
        }
        Ok(hits)
    }

    /// FEAT-SEM：语义服务预热（搜索页进入时后台调用，fire-and-forget）
    ///
    /// 背景：重启应用后 VCR 服务未运行、CLIP 会话未加载，若等用户真正搜索时才做
    /// 会多等数秒。此处提前预热。模型未下载 → 返回 false（不拉起无谓进程）；
    /// 退避窗口内 → 跳过。
    #[tauri::command]
    pub async fn warmup_semantic_service(app: tauri::AppHandle) -> Result<bool, String> {
        if !crate::vision::clip_model_present() || crate::vision::semantic_backoff_active() {
            return Ok(false);
        }
        let _t = log_call!("warmup_semantic_service", "");
        match crate::vision::warmup_clip(&app).await {
            Ok(()) => {
                logger::log_call_end_with("warmup_semantic_service", _t, "OK");
                Ok(true)
            }
            Err(e) => {
                logger::log_call_end_with("warmup_semantic_service", _t, &format!("ERR | {e}"));
                Err(e)
            }
        }
    }

    /// FEAT-SEM：语义链路状态（前端据此给出**分档**提示 + 重试入口）
    ///
    /// 与 `warmup_semantic_service` 的区别：后者只返回一个 bool，前端拿到 false 只能
    /// 渲染同一句「CLIP 模型未下载」；而真实原因可能是退避中、服务没起来、或索引与当前
    /// 模型档位不一致（BUG-2026-0920-006/007）——用户照提示去「下载模型」当然没用。
    ///
    /// **只读探测**：不拉起服务、不改动退避状态。否则「看一眼状态」本身就变成一次冷启动。
    #[tauri::command]
    pub async fn semantic_status(
        app: tauri::AppHandle,
        state: tauri::State<'_, AppState>,
        session: tauri::State<'_, SessionState>,
    ) -> Result<crate::vision::SemanticStatus, String> {
        use crate::vision::{
            clip_model_present, clip_ready, semantic_backoff_remaining, SemanticStatus,
        };

        // 1. 模型文件缺失（先于退避判断：缺文件不会自愈，退避期里也必须如实告知，
        //    否则前端要等 20s 退避结束才弹「下载模型」）
        if !clip_model_present() {
            return Ok(SemanticStatus {
                ready: false,
                code: "model_missing".into(),
                message: "CLIP 语义模型尚未下载，当前只能做关键词匹配。点「下载模型」即可在应用内补齐（无需重启）。".into(),
                backoff_remaining_ms: 0,
            });
        }
        // 2. 退避窗口（模型已在位：这里的失败才是服务/加载层面的瞬时问题）
        if let Some(rest) = semantic_backoff_remaining() {
            return Ok(SemanticStatus {
                ready: false,
                code: "backoff".into(),
                message: format!(
                    "语义服务刚失败过一次，正在约 {} 秒的短暂退避内；本次已自动降级为关键词匹配，稍后会重试。",
                    rest.as_secs().max(1)
                ),
                backoff_remaining_ms: rest.as_millis() as u64,
            });
        }
        // 3. 服务未运行 / 模型未加载完成
        if !clip_ready(&app).await {
            return Ok(SemanticStatus {
                ready: false,
                code: "service_unreachable".into(),
                message: "语义识别服务未就绪（尚未启动，或正在加载模型）。直接搜索就会触发启动，也可点「重试」立即拉起。".into(),
                backoff_remaining_ms: 0,
            });
        }
        // 4. 索引与当前档位不一致：向量确实在库里，但没有一条属于当前模型 —— 换档后
        //    未重建的典型症状，用户看到的就是「向量存在却搜不出任何东西」。
        let user_id = require_user(&session)?;
        if let Ok(model) = crate::vision::clip_model_id(&app).await {
            let stats = {
                let db = state.0.lock().map_err(|e| format!("{e:?}"))?;
                db.category_index_stats(user_id, &model).ok()
            };
            if let Some(s) = stats {
                if s.indexed == 0 && s.stale > 0 {
                    return Ok(SemanticStatus {
                        ready: false,
                        code: "index_model_mismatch".into(),
                        message: format!(
                            "语义索引与当前模型档位「{model}」不匹配：库中 {} 条向量出自其它档位，无法参与检索。请在「扫描中心」重建语义向量索引。",
                            s.stale
                        ),
                        backoff_remaining_ms: 0,
                    });
                }
            }
        }
        Ok(SemanticStatus {
            ready: true,
            code: "ready".into(),
            message: String::new(),
            backoff_remaining_ms: 0,
        })
    }
}


// =====================================================================
// 以下命令自 lib.rs 迁入（lib.rs 瘦身）：智能分类命令层（薄包装）
// =====================================================================


/// 视觉内容识别（YOLOv8n-cls，测试功能，不落库）
///
/// 启动/复用独立 Python 微服务，批量识别相册目录内图片的内容，
/// 通过 `classify-progress` 事件实时上报进度。识别逻辑全部在
/// 独立模块 `vision` 中，此处仅保留薄命令壳（功能解耦）。
#[tauri::command]
pub async fn classify_album(
    path: String,
    batch_size: Option<i64>,
    app: tauri::AppHandle,
    scan: tauri::State<'_, crate::ScanState>,
    session: tauri::State<'_, crate::SessionState>,
) -> Result<Vec<crate::vision::VisionResult>, String> {
    let _t = log_call!("classify_album", &format!("path={path}"));
    let user_id = crate::require_user(&session)?;
    scan.0.store(false, Ordering::SeqCst);
    let r = crate::vision::classify_album(
        &path,
        batch_size.unwrap_or(8).max(1) as usize,
        &app,
        Some(scan.0.clone()),
        user_id,
    )
    .await;
    match &r {
        Ok(list) => crate::logger::log_call_end_with(
            "classify_album",
            _t,
            &format!("OK | photos={}", list.len()),
        ),
        Err(e) => crate::logger::log_call_end_with("classify_album", _t, &format!("ERR | {e}")),
    }
    r
}


#[cfg(test)]
mod semantic_tests {
    use super::{fuse_hits3_weighted, lane_weights, query_kind, QueryKind};
    use crate::db::{SmartHit, SEM_LANE_DESC, SEM_LANE_IMG};

    /// 两路融合参考（FTS + 单路语义，权重恒 1.0）：钉住「加第三路之前」的排序语义
    fn fuse_hits(fts: Vec<SmartHit>, sem: Vec<(SmartHit, f64)>) -> Vec<SmartHit> {
        fuse_hits3_weighted(fts, sem, Vec::new(), QueryKind::Object)
    }

    fn hit(path: &str) -> SmartHit {
        SmartHit {
            id: 0,
            path: path.into(),
            album_id: None,
            album_name: None,
            category: None,
            sub_category: None,
            label: None,
            location: None,
            shoot_time: None,
            tone_type: None,
            person_ids: vec![],
            semantic_score: None,
            semantic_rel: None,
            semantic_lane: None,
        }
    }

    /// 三路融合（开关默认参数：物体词权重 1.0 / 0.2）
    fn fuse_hits3(
        fts: Vec<SmartHit>,
        img: Vec<(SmartHit, f64)>,
        desc: Vec<(SmartHit, f64)>,
    ) -> Vec<SmartHit> {
        fuse_hits3_weighted(fts, img, desc, QueryKind::Object)
    }

    #[test]
    fn rrf_fuse_ranks_dual_hits_first_and_keeps_semantic_order() {
        // c.jpg 仅 FTS 命中（第 1 位）、a.jpg 双命中、b.jpg 仅语义命中（余弦最高）
        let fts = vec![hit("c.jpg"), hit("a.jpg")];
        let sem = vec![(hit("b.jpg"), 0.46), (hit("a.jpg"), 0.44)];
        let out = fuse_hits(fts, sem);
        let paths: Vec<&str> = out.iter().map(|h| h.path.as_str()).collect();
        // a.jpg 双榜命中 RRF 分最高（2/62）；b 与 c 同为 1/61 同分，
        // tie-break 规则：FTS 原生顺序优先于语义-only（保住关键词用户预期）
        assert_eq!(paths, vec!["a.jpg", "c.jpg", "b.jpg"]);
        // 语义命中附加余弦徽标；纯关键词命中不带
        let a = out.iter().find(|h| h.path == "a.jpg").unwrap();
        assert!((a.semantic_score.unwrap() - 0.44).abs() < 1e-9);
        let c = out.iter().find(|h| h.path == "c.jpg").unwrap();
        assert!(c.semantic_score.is_none());
    }

    /// FEAT-067 步骤 5：加一路描述语义后，既有两路融合结果不变（回归第 8 条）
    #[test]
    fn three_lane_fuse_keeps_two_lane_result_when_desc_empty() {
        let fts = vec![hit("c.jpg"), hit("a.jpg")];
        let sem = vec![(hit("b.jpg"), 0.46), (hit("a.jpg"), 0.44)];
        let two = fuse_hits(fts.clone(), sem.clone());
        let three = fuse_hits3(fts, sem, Vec::new());
        let p2: Vec<&str> = two.iter().map(|h| h.path.as_str()).collect();
        let p3: Vec<&str> = three.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(p2, p3, "描述路为空时三路融合必须等价于既有两路");
    }

    /// 描述路带来的命中是**追加**而非替换：原命中集合不缩水
    #[test]
    fn three_lane_fuse_only_adds_hits() {
        let fts = vec![hit("c.jpg"), hit("a.jpg")];
        let img = vec![(hit("b.jpg"), 0.46)];
        let desc = vec![(hit("d.jpg"), 0.52)];
        let out = fuse_hits3(fts, img, desc);
        let paths: Vec<&str> = out.iter().map(|h| h.path.as_str()).collect();
        for p in ["a.jpg", "b.jpg", "c.jpg", "d.jpg"] {
            assert!(paths.contains(&p), "融合后不应丢失任何一路的命中: {p}");
        }
        // FEAT-155：徽标「图像优先、描述兜底」——物体词下两路都命中时展示**图像路**的
        // 相对相关度，并标出来源，不再把两路取 max 当一个可比的数。
        let both = fuse_hits3(
            vec![hit("x.jpg")],
            vec![(hit("x.jpg"), 0.40)],
            vec![(hit("x.jpg"), 0.61)],
        );
        assert!((both[0].semantic_rel.unwrap() - 0.40).abs() < 1e-9, "物体词应取图像路的 rel");
        assert_eq!(both[0].semantic_lane.as_deref(), Some(SEM_LANE_IMG));
        // 结构化 query：同一张图两路都命中时应取描述路
        let both = fuse_hits3_weighted(
            vec![hit("x.jpg")],
            vec![(hit("x.jpg"), 0.40)],
            vec![(hit("x.jpg"), 0.61)],
            QueryKind::Date,
        );
        assert!((both[0].semantic_rel.unwrap() - 0.61).abs() < 1e-9, "结构化 query 应取描述路的 rel");
        assert_eq!(both[0].semantic_lane.as_deref(), Some(SEM_LANE_DESC));
    }

    /// query 分类与权重：与 `python/bench/eval_search_quality.py` 必须同口径
    #[test]
    fn query_kind_matches_eval_script() {
        // (query, 期望类型, 图像权重, 描述权重)
        let cases = [
            ("自行车", QueryKind::Object, 1.0, 0.2),
            ("火锅", QueryKind::Object, 1.0, 0.2),
            ("雪山", QueryKind::Object, 1.0, 0.2),
            ("2019年6月", QueryKind::Date, 0.2, 0.5),
            ("2024", QueryKind::Object, 1.0, 0.2),
            ("春天", QueryKind::Date, 0.2, 0.5),
            ("成都市", QueryKind::Place, 0.2, 0.5),
            ("四川省 · 成都市", QueryKind::Place, 0.2, 0.5),
            ("文档", QueryKind::Document, 0.2, 0.5),
            ("发票截图", QueryKind::Document, 0.2, 0.5),
            ("", QueryKind::Object, 1.0, 0.2),
        ];
        for (q, kind, wi, wd) in cases {
            assert_eq!(query_kind(q), kind, "query 分类不符: {q}");
            let (i, d) = lane_weights(kind);
            assert!((i - wi).abs() < 1e-9 && (d - wd).abs() < 1e-9, "权重不符: {q}");
        }
    }

    /// 权重真的会改变顺序：同一批命中，描述路在物体词下不能把图像路顶掉
    #[test]
    fn object_query_prefers_image_lane_over_long_desc_lane() {
        let fts: Vec<SmartHit> = Vec::new();
        // 图像路第 1 名 vs 描述路第 1 名
        let img = vec![(hit("img1.jpg"), 0.10), (hit("img2.jpg"), 0.09)];
        let desc = vec![(hit("desc1.jpg"), 0.10)];
        let out = fuse_hits3_weighted(fts.clone(), img, desc, QueryKind::Object);
        let paths: Vec<&str> = out.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths[0], "img1.jpg", "物体词应图像优先: {paths:?}");
        // 结构化 query 下反过来：描述路第 1 名应压过图像路第 1 名
        let img = vec![(hit("img1.jpg"), 0.10)];
        let desc = vec![(hit("desc1.jpg"), 0.10)];
        let out = fuse_hits3_weighted(fts, img, desc, QueryKind::Date);
        let paths: Vec<&str> = out.iter().map(|h| h.path.as_str()).collect();
        assert_eq!(paths[0], "desc1.jpg", "日期 query 应描述优先: {paths:?}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// BUG-2026-1028-014：`thumb_path` 是**缓存表指路**，文件可能已不在磁盘上。
    /// 死链必须当场置 None 交给前端兜底（否则前端只会渲染一张破图/空白卡）。
    #[test]
    fn drop_dead_thumb_links_nulls_missing_files_only() {
        let dir = std::env::temp_dir().join(format!("thumb_deadlink_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let alive = dir.join("alive.jpg");
        std::fs::write(&alive, b"x").unwrap();
        let dead = dir.join("dead.jpg");

        let card = |id: i64, thumb: Option<&str>| crate::db::TimelineCard {
            id,
            path: format!("/p/{id}.jpg"),
            album_id: Some(1),
            album_name: None,
            shoot_time: None,
            location: None,
            label: None,
            thumb_path: thumb.map(|t| t.to_string()),
        };
        let mut cards = vec![
            card(1, Some(alive.to_str().unwrap())),
            card(2, Some(dead.to_str().unwrap())),
            card(3, None),
        ];
        let dropped = super::commands::drop_dead_thumb_links(&mut cards);
        assert_eq!(dropped, 1, "只应过滤掉那个不存在的文件");
        assert!(cards[0].thumb_path.is_some(), "存活文件不被改动");
        assert!(cards[1].thumb_path.is_none(), "死链必须置 None");
        assert!(cards[2].thumb_path.is_none());
        std::fs::remove_dir_all(&dir).ok();
    }

    /// FEAT-067 步骤 3：地点补齐 —— EXIF 地名优先，其次 GPS 离线反查，都没有则 None
    #[test]
    fn resolve_location_prefers_exif_place_then_geo() {
        // 不存在的文件 → read_photo_exif 返回全 None（快路径本身不做反查）
        let mut base = crate::photo_scan::read_photo_exif(Path::new("/nonexistent/x.jpg"), "x.jpg");
        assert_eq!(resolve_location(&base), None, "无 GPS 无地名 → None");
        base.lat = Some(30.6593);
        base.lon = Some(104.0657);
        assert_eq!(resolve_location(&base).as_deref(), Some("四川省 · 成都市"));
        // EXIF 已带地名 → 直接用，不被覆盖
        base.place = Some("杭州西湖".into());
        assert_eq!(resolve_location(&base).as_deref(), Some("杭州西湖"));
    }

    #[test]
    fn hash_is_stable_and_distinct() {
        let a = photo_hash("/x/a.jpg", 100, 1234567890);
        let b = photo_hash("/x/a.jpg", 100, 1234567890);
        assert_eq!(a, b, "同输入哈希应稳定一致（跨重启去重）");
        let c = photo_hash("/x/b.jpg", 100, 1234567890);
        assert_ne!(a, c, "不同路径哈希应不同");
        let d = photo_hash("/x/a.jpg", 101, 1234567890);
        assert_ne!(a, d, "不同大小哈希应不同");
        let e = photo_hash("/x/a.jpg", 100, 1234567891);
        assert_ne!(a, e, "不同 mtime 哈希应不同");
    }

    // =====================================================================
    // BUG-2026-0922-008：ScanReport 三字段恒等式
    //
    // 这组断言锁住的是「前端为什么能看到 0」这件事不再复发：
    //   total == processed + skipped  必须**永远**成立
    // 且「相册里有多少张」这个数（total）绝不能随增量模式变化。
    // =====================================================================

    /// 恒等式：total 永远等于 processed + skipped（各分支共用同一构造函数）
    #[test]
    fn scan_report_identity_holds() {
        // 全量扫描：目录 10 张，全部处理
        let full = ScanReport::new(10, 10, 10, 0);
        assert_eq!(full.total, 10);
        assert_eq!(full.processed, 10);
        assert_eq!(full.skipped, 0);
        assert_eq!(
            full.total,
            full.processed + full.skipped,
            "全量：total 必须 = processed + skipped"
        );

        // 增量扫描：目录 10 张、差集 3 张 → 跳过 7 张
        let incr = ScanReport::new(10, 3, 3, 0);
        assert_eq!(incr.total, 10, "total 是目录张数，不随增量模式缩水");
        assert_eq!(incr.skipped, 7);
        assert_eq!(incr.total, incr.processed + incr.skipped);

        // 零变化早退：目录 10 张、差集空 → total 仍须是 10，绝不是 0
        let noop = ScanReport::new(10, 0, 0, 0);
        assert_eq!(noop.total, 10, "无变化 ≠ 空相册：total 必须保留真实张数");
        assert_eq!(noop.skipped, 10);
        assert_eq!(noop.total, noop.processed + noop.skipped);
    }

    /// 缩略图全失败等边角情况：processed 由各分支独立统计可能略大于目录总数，
    /// `skipped` 必须钳到 0 而不是下溢 panic（usize 减法溢出在 debug 下会直接崩）。
    #[test]
    fn scan_report_never_underflows_when_processed_exceeds_total() {
        let odd = ScanReport::new(5, 7, 0, 7);
        assert_eq!(odd.total, 5);
        assert_eq!(odd.skipped, 0, "processed > total 时 skipped 必须钳为 0，不得下溢");
    }

    /// 真实空相册：目录 0 张 → 三数全 0，此时前端显示「共 0 张」才是正确的。
    #[test]
    fn scan_report_for_truly_empty_album_is_all_zero() {
        let empty = ScanReport::new(0, 0, 0, 0);
        assert_eq!((empty.total, empty.processed, empty.skipped), (0, 0, 0));
    }

    // =====================================================================
    // BUG-2026-0928-002：语义腿报告合并 —— 「入库 824 / 共 412 张」回归防线
    // =====================================================================

    /// 用户实测案例：412 张相册，内容表写了 412 行、向量表写了 412 条，
    /// 旧实现 `written +=` 得 824，前端「入库」列就显示 824（> 共 412 张）。
    /// 取 max 后必须仍是 412 —— **不是扫描了两遍，是两张表的行数被加在了一起**。
    #[test]
    fn merge_semantic_report_does_not_double_written() {
        let mut base = ScanReport::new(412, 412, 412, 0);
        let sem = ScanReport::new(412, 412, 412, 0);
        merge_semantic_report(&mut base, &sem);
        assert_eq!(base.written, 412, "两条腿写同一批照片，入库数不得相加成 824");
        assert!(base.written <= base.total, "恒有 written <= total");
    }

    /// 只跑语义（非 AI 分支因 EXIF/影调都没勾而 0 条）→ 语义腿的 412 必须顶上来，
    /// 否则「只扫向量」的相册会显示成入库 0。
    #[test]
    fn merge_semantic_report_promotes_semantic_written_when_base_is_zero() {
        let mut base = ScanReport::new(412, 412, 0, 0);
        let sem = ScanReport::new(412, 412, 412, 0);
        merge_semantic_report(&mut base, &sem);
        assert_eq!(base.written, 412);
    }

    /// 两腿写入集合不一致（内容 400 张成功、向量 412 条都成功）→ 取大者；
    /// 失败是**任务维度**的量（内容失败与向量失败是两件事）→ 仍相加。
    /// total/processed/skipped 是相册目录维度，合并不碰它们（BUG-2026-0922-008）。
    #[test]
    fn merge_semantic_report_uses_max_for_written_and_sum_for_failed() {
        let mut base = ScanReport::new(412, 412, 400, 3);
        let sem = ScanReport::new(412, 412, 412, 12);
        merge_semantic_report(&mut base, &sem);
        assert_eq!(base.written, 412, "written 取 max 而非相加");
        assert_eq!(base.failed, 15, "failed 是两个任务的失败之和");
        assert_eq!(base.total, 412);
        assert_eq!(base.processed, 412);
        assert_eq!(base.skipped, 0);
        assert!(base.written <= base.total);
    }

    // =====================================================================
    // P2：非 AI 分支落库 —— 记录构造的字段分区纪律
    //
    // 这三条断言锁住的是「增量扫描能否生效」的前提：非 AI 分支必须造出记录，
    // 且造出的记录**不能带 AI 字段的假值**（否则会经 upsert 覆盖掉 AI 结果）。
    // =====================================================================

    /// 构造一个只填了 EXIF 字段的样本（模拟 `read_exif_paths_parallel` 的产出）
    fn sample_exif(path: &str) -> crate::photo_scan::PhotoExif {
        let mut ex = crate::photo_scan::read_photo_exif(Path::new("/nonexistent/p.jpg"), "p.jpg");
        ex.path = path.to_string();
        ex.file_name = Path::new(path)
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        ex.shoot_time = Some("2024-02-10 18:30:00".into());
        ex.iso = Some("400".into());
        ex.iso_num = Some(400);
        ex.aperture = Some("f/1.8".into());
        ex.aperture_num = Some(1.8);
        ex.shutter_speed = Some("1/125s".into());
        ex.shutter_num = Some(0.008);
        ex.focal_length = Some("35mm".into());
        ex.focal_num = Some(35.0);
        ex
    }

    fn sample_tone(path: &str, luma: f64) -> crate::tone::PhotoTone {
        crate::tone::PhotoTone {
            file_name: Path::new(path)
                .file_name()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_default(),
            path: path.to_string(),
            histogram: vec![0u32; 256],
            avg_luma: Some(luma),
            tone_type: Some(if luma < 85.0 {
                crate::tone::ToneType::LowKey
            } else if luma > 170.0 {
                crate::tone::ToneType::HighKey
            } else {
                crate::tone::ToneType::MidKey
            }),
            sharpness: Some(150.0),
        }
    }

    /// P2 正向：EXIF+影调必须产出记录（否则增量判据缺失，每次都全量重做）
    #[test]
    fn p2_exif_tone_path_writes_records_without_ai_fields() {
        let exifs = vec![sample_exif("/a/1.jpg")];
        let tones = vec![sample_tone("/a/1.jpg", 60.0)];
        let recs = build_records_from_exif_tone(1, 1, &exifs, &tones);
        assert_eq!(recs.len(), 1, "非 AI 分支必须产出记录（落库是增量判据的前提）");
        let r = &recs[0];
        assert!(r.category.is_none(), "category 是 AI 产出，非 AI 分支必须留 None");
        assert!(r.sub_category.is_none());
        assert!(r.label.is_none());
        assert!(r.confidence.is_none());
        assert!(r.top3_json.is_none());
        assert!(r.person_ids.is_none());
        assert_eq!(r.person_count, 0, "0 由 SQL 侧 CASE 判为「无产出」");
        assert!(r.content.is_empty(), "空串由 SQL 侧 NULLIF 判为「无产出」");
        assert!(!r.owns.ai, "声明 owns.ai=false 才是保留旧标签的充分条件");
    }

    /// P2 兜底：只勾影调不勾 EXIF 时，记录仍以影调列表为轴产出 ——
    /// 否则「只统计影调」这个选项永远不落库。
    #[test]
    fn p2_tone_only_path_still_writes_records() {
        let tones = vec![sample_tone("/a/1.jpg", 200.0), sample_tone("/a/2.jpg", 100.0)];
        let recs = build_records_from_exif_tone(3, 1, &[], &tones);
        assert_eq!(recs.len(), 2, "只勾影调也必须落库");
        assert_eq!(recs[0].tone_type.as_deref(), Some("high-key"));
        assert_eq!(recs[1].tone_type.as_deref(), Some("mid-key"));
        // EXIF 字段全空（本次没读）
        assert!(recs[0].iso.is_none());
        assert!(recs[0].shoot_time.is_none());
        // 关键：本次没读 EXIF ⇒ **不能**声明拥有 exif，
        // 否则会把此前 basic 扫出的拍摄时间/地点整片清空。
        assert!(!recs[0].owns.exif, "没读 EXIF 就不得声明拥有");
        assert!(!recs[0].owns.ai);
        assert!(recs[0].owns.tone, "影调是本轴数据，归本次所有");
    }

    /// P2 口径一致性：两条分支写出的 `tone_type` 字符串必须**逐字节相同**。
    ///
    /// 这条容易被忽略但后果实在：若一边写 `"LowKey"`（`{:?}`）、另一边写
    /// `"low-key"`（serde kebab-case），那么按影调筛选时会漏掉一半照片，
    /// 而且因为两批数据都「看起来正常」，极难发现。
    #[test]
    fn p2_tone_type_string_matches_other_branch() {
        let tones = vec![sample_tone("/a/1.jpg", 60.0)];
        let recs = build_records_from_exif_tone(1, 1, &[], &tones);
        assert_eq!(
            recs[0].tone_type.as_deref(),
            Some("low-key"),
            "影调口径必须与 build_records_combined 一致（ToneType::key()，不得用 Debug 格式化）"
        );
    }

    /// P0（原 T2）回归防线：扫描流程必须在**两条路径**上都重建描述索引。
    ///
    /// 为什么用源码断言而不用集成测试：真跑需要 Tauri `AppHandle` + 识别服务，测试里
    /// 造不出来；而这个缺陷的**实际失败模式恰恰就是「调用点被删」** —— T3 收尾后台化
    /// 整体回退时，借道它的 `rebuild_text_index` 调用一起消失，不报错、不崩溃，只表现
    /// 为「搜不到」，且因 `source_hash` 指纹机制不会自愈。源码断言正好锁住这个模式：
    /// 任何重构/回退只要动了任一调用点或顺序，这里立刻红。
    ///
    /// 两条路径缺一不可：
    /// - **正常路径**（EXIF 落库后）：负责新扫的照片；
    /// - **增量早退路径**（差集为空）：负责「内容已入库但描述向量缺失」的相册
    ///   （如 album 57/36 整册 0 向量），否则重扫永远补不回来。
    #[test]
    fn desc_index_rebuild_called_on_both_scan_paths() {
        let src_path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("src").join("content.rs");
        let src = std::fs::read_to_string(&src_path).expect("应能读到 content.rs 源码");

        // 只看生产代码：截到第一个 #[cfg(test)] 之前，否则本测试自身的字符串会自匹配
        let prod = &src[..src.find("#[cfg(test)]").expect("content.rs 应含 cfg(test)")];

        let def = prod
            .lines()
            .filter(|l| l.trim_start().starts_with("async fn rebuild_desc_index_after_scan"))
            .count();
        assert_eq!(def, 1, "函数应恰好定义一次，实际 {def}");

        let calls: Vec<usize> = prod
            .lines()
            .enumerate()
            .filter(|(_, l)| {
                let t = l.trim();
                t.starts_with("rebuild_desc_index_after_scan(&app") && t.ends_with(".await;")
            })
            .map(|(i, _)| i)
            .collect();
        assert_eq!(
            calls.len(),
            2,
            "必须在「正常路径」与「增量早退路径」各调用一次，实际 {} 处（行号 {:?}）",
            calls.len(),
            calls
        );

        // EXIF 依赖：至少要有一处调用排在最后一次 upsert 之后
        // （描述分段的年份来自 shoot_time、地点来自 location，两者都由 upsert 写入；
        //   提前编码会把缺年份地点的错误 source_hash 固化，之后永不重算）
        let last_upsert = prod.rfind("db.upsert_photo_contents(").expect("应有 upsert 调用");
        let last_call = prod
            .rfind("rebuild_desc_index_after_scan(&app")
            .expect("应有重建调用");
        assert!(
            last_call > last_upsert,
            "描述索引重建必须有一处排在 upsert_photo_contents 之后，否则 EXIF 未落库就编码"
        );
    }
}
