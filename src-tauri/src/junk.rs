//! 废片识别服务（FEAT-237）：按用户勾选规则在全库筛「疑似废片」
//!
//! 职责边界（两块，互相独立）：
//! 1. **判定**（`scan_junk`）：只**读** `photo_content_scan` 里已入库的质量指标
//!    （sharpness / person_partial / eyes_closed_ratio / face_blur_avg / avg_luma）
//!    + 分类结果，不解码图片、不跑模型 —— 秒级「按规则筛选」。
//! 2. **补指标**（`backfill`）：对缺指标的照片**真跑一遍模型**（复用组合扫描的
//!    AI 腿 `vision::classify_paths`，只取回质量指标），再窄口径写回 4 个指标列。
//!    老库里的照片是在本功能之前入库的，没有指标；This 让用户不必重扫全库。
//!
//! 规则可勾选、可组合；规则改了直接重跑判定即可，无需重新扫描。
//! 排除截图/文字类（category='document' 含 paper/screenshot、category='screenshot'）。
//! 判定结果**不落库**（与 dedupe 同哲学：纯内存返回，Pinia store 持有）；
//! 删除走既有 `delete_photos_to_trash`，其级联清行逻辑已覆盖 content/persons。
//!
//! 并发纪律（BUG-2026-1027-006）：两个入口各自单飞（AtomicBool + RunGuard），
//! 且**互斥**——补指标在跑时判定不能抢同一批照片，反之亦然。
//! 停止：补指标支持取消位（`JUNK_CANCEL`），分批之间检查，已处理的保留。

use std::sync::atomic::{AtomicBool, Ordering};

use serde::{Deserialize, Serialize};

/// 单飞运行锁：**判定与补指标共用同一把**。
///
/// 为什么共用而不是各持一把再互相检查：那是两个独立的 CAS，
/// 双方可以同时通过「检查对方」再各自置位（TOCTOU 窗口），
/// 结果是判定读到半新半旧、补分析边读边写。一把锁从根上不可能同时成立。
static JUNK_RUNNING: AtomicBool = AtomicBool::new(false);

/// RAII 运行哨兵：Drop 时自动释放运行位（兜底 panic 不留死锁）
struct RunGuard;
impl RunGuard {
    fn acquire() -> Option<Self> {
        JUNK_RUNNING
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .ok()
            .map(|_| RunGuard)
    }
}
impl Drop for RunGuard {
    fn drop(&mut self) {
        JUNK_RUNNING.store(false, Ordering::SeqCst);
    }
}

/// 供补分析模块共用的单飞入口（同一把锁）
pub(crate) fn try_acquire() -> Option<impl Drop> {
    RunGuard::acquire()
}

/// 判定是否正在跑（补分析要给出准确的拒绝文案）
pub(crate) fn is_running() -> bool {
    JUNK_RUNNING.load(Ordering::SeqCst)
}

/// 用户可勾选的废片规则（前端勾选面板与后端判定共用同一组键）
///
/// 键名是 API 契约的一部分：Tauri invoke **入参**按 camelCase 反序列化
/// （missing field 'tooDark' 的根因就是前端传 snake_case 键）。
/// 注意作用域：只有「入参」是 camelCase；本模块的**出参**（JunkHit / JunkReport）
/// 是 snake_case，别把这条注解套到出参结构体上（BUG-2026-1205-006）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct JunkRules {
    /// 全图失焦（只有低频）：sharpness < 30
    pub blurry: bool,
    /// 过暗无细节：avg_luma < 35
    pub too_dark: bool,
    /// 人物失焦（有人脸但人脸模糊）：face_blur_avg ≥ 0 且 < 40
    pub face_blurry: bool,
    /// 人物闭眼：eyes_closed_ratio ≥ 0.5（一半以上人脸闭眼）
    pub eyes_closed: bool,
    /// 人物半截（主体人物框贴画面边缘）：person_partial = true
    pub person_partial: bool,
}

impl JunkRules {
    /// 是否至少勾了一条（一条没勾就不该开跑）
    pub fn any(&self) -> bool {
        self.blurry || self.too_dark || self.face_blurry || self.eyes_closed || self.person_partial
    }
}

/// 命中一张废片的原因明细（一张图可同时命中多条规则）
///
/// ⚠️ 出参保持 **snake_case**（不要加 `rename_all = "camelCase"`）：
/// 前端 `src/types/junk.ts` 的 JunkHit 按 snake_case 读字段（`file_name` /
/// `parent_dir` / `face_blur_avg` …），与 dedupe / health / content 的出参同一风格。
/// 2026-12-05 BUG-2026-1205-006：这里被误加 camelCase → 前端拿到 `fileName`，
/// 模板里 `h.file_name.slice(0,1)` 抛 TypeError，整块面板的 render 每次 flush 都失败，
/// Vue 调度器卡在 flushing 状态，表现为「点了没反应、切不了页面」。
#[derive(Debug, Clone, Serialize)]
pub struct JunkHit {
    pub path: String,
    pub file_name: String,
    pub album_id: Option<i64>,
    /// 命中的规则键（与 JunkRules 字段同名，供前端展示原因）
    pub reasons: Vec<String>,
    /// 指标快照（-1 / null = 未测），前端 tooltip 展示
    pub sharpness: Option<f64>,
    pub avg_luma: Option<f64>,
    pub face_blur_avg: Option<f64>,
    pub eyes_closed_ratio: Option<f64>,
    pub person_partial: Option<bool>,
    /// 所属相册路径的父目录（前端展示用）
    pub parent_dir: String,
}

/// 废片扫描报告（纯内存返回，不落库）
///
/// 出参同样保持 snake_case（`missing_metrics` / `elapsed_ms`），理由见 JunkHit。
#[derive(Debug, Clone, Serialize)]
pub struct JunkReport {
    pub rules: JunkRules,
    /// 命中总数
    pub total: usize,
    /// 参与判定的照片数（排除截图/文字类、排除未入库行之后的口径）
    pub scanned: usize,
    /// 指标缺失数：勾了某条规则但库里还没有对应指标的照片量 —— 提示「先去扫描入库」
    pub missing_metrics: usize,
    pub hits: Vec<JunkHit>,
    pub elapsed_ms: u128,
}

/// 判定单行是否命中（规则与指标快照分离，便于测试）
fn hit_reasons(
    rules: &JunkRules,
    sharpness: Option<f64>,
    avg_luma: Option<f64>,
    face_blur: Option<f64>,
    eyes_closed: Option<f64>,
    person_partial: Option<bool>,
) -> Vec<String> {
    let mut reasons = Vec::new();
    if rules.blurry && sharpness.is_some_and(|v| v < 30.0) {
        reasons.push("blurry".into());
    }
    if rules.too_dark && avg_luma.is_some_and(|v| v < 35.0) {
        reasons.push("too_dark".into());
    }
    if rules.face_blurry && face_blur.is_some_and(|v| v < 40.0) {
        reasons.push("face_blurry".into());
    }
    if rules.eyes_closed && eyes_closed.is_some_and(|v| v >= 0.5) {
        reasons.push("eyes_closed".into());
    }
    if rules.person_partial && person_partial == Some(true) {
        reasons.push("person_partial".into());
    }
    reasons
}

/// 某规则集需要的指标是否齐全（用于 missing_metrics 统计）
fn metrics_missing(rules: &JunkRules, row: &JunkMetricRow) -> bool {
    if rules.blurry && row.sharpness.is_none() {
        return true;
    }
    if rules.too_dark && row.avg_luma.is_none() {
        return true;
    }
    if (rules.face_blurry && row.face_blur.is_none())
        || (rules.eyes_closed && row.eyes_closed.is_none())
        || (rules.person_partial && row.person_partial.is_none())
    {
        return true;
    }
    false
}

/// 判定用的一行指标（从 photo_content_scan 读出）
pub(crate) struct JunkMetricRow {
    pub path: String,
    pub file_name: String,
    pub album_id: Option<i64>,
    pub parent_dir: String,
    pub category: Option<String>,
    #[allow(dead_code)]
    pub sub_category: Option<String>,
    pub sharpness: Option<f64>,
    pub avg_luma: Option<f64>,
    pub face_blur: Option<f64>,
    pub eyes_closed: Option<f64>,
    pub person_partial: Option<bool>,
}

/// 截图/文字类排除（与 arbitrator/分类 slug 同口径）：
/// - category = 'document'（含 sub_category paper / screenshot）
/// - category = 'screenshot'（宿主侧按文件名现算的独立 slug）
fn is_screenshot_or_document(category: Option<&str>) -> bool {
    matches!(category, Some("document") | Some("screenshot"))
}

/// 单张照片的补测需求（由勾选规则 + 缺失状态算出来的）
///
/// 为什么要「按需取腿」而不是全跑：影调腿是本地解码（实测 256 张/秒级），
/// 人脸腿要过 Python + ONNX（实测每张数十毫秒且要传输），两者成本差两个量级。
/// 只勾「全图失焦」时去跑人脸腿是纯浪费，反过来也一样。
#[derive(Debug, Clone)]
pub struct BackfillTarget {
    pub path: String,
    /// 需要跑本地影调腿（产出 sharpness / avg_luma / tone_type）
    pub needs_tone: bool,
    /// 需要跑 AI 人脸腿（产出 person_partial / eyes_closed_ratio / face_blur_avg）
    pub needs_face: bool,
    /// 人脸腿里是否还需要「半截人物」。它靠 YOLO 人物框算，实测占人脸腿
    /// 一半以上开销（15.5 → 32.3ms/张）；首轮扫描已经补过的不必再跑。
    pub needs_person_partial: bool,
    /// 还缺闭眼 / 人脸清晰度（分别控制，只缺一项就只算一项）
    pub needs_eyes: bool,
    pub needs_face_blur: bool,
}

/// 把所有照片的「指标缺失状态」按勾选规则翻译成「这张要跑哪条腿」。
///
/// 纪律：**只为已勾选规则缺的指标排队**。例如只勾「过暗无细节」时，
/// 已有 avg_luma 的行干脆不进队列（影调腿虽然会顺带算清晰度，但那是额外收益，
/// 不是本次判定的前置条件 —— 排进去会把 2 万张的队列撑成必须跑满）。
/// 人脸三条只有 `person_count > 0` 才有意义：无人脸的照片跑人脸腿永远拿不到值，
/// 会变成一个补不完的死循环。
pub fn plan_backfill(
    states: &[crate::db::JunkMetricState],
    rules: &JunkRules,
) -> Vec<BackfillTarget> {
    let mut out = Vec::new();
    for s in states {
        let needs_tone = (rules.blurry && s.missing_sharpness)
            || (rules.too_dark && s.missing_luma);
        let needs_face = s.person_count > 0
            && ((rules.face_blurry && s.missing_face_blur)
                || (rules.eyes_closed && s.missing_eyes_closed)
                || (rules.person_partial && s.missing_person_partial));
        if !needs_tone && !needs_face {
            continue;
        }
        let face_rules = s.person_count > 0;
        out.push(BackfillTarget {
            path: s.path.clone(),
            needs_tone,
            needs_face,
            needs_person_partial: needs_face && rules.person_partial && s.missing_person_partial,
            needs_eyes: face_rules && rules.eyes_closed && s.missing_eyes_closed,
            needs_face_blur: face_rules && rules.face_blurry && s.missing_face_blur,
        });
    }
    out
}

/// 全库废片判定主入口（服务层；命令层只做参数校验与单飞包装）
pub fn scan_junk(db: &crate::db::Database, user_id: i64, rules: &JunkRules) -> Result<JunkReport, String> {
    let t0 = std::time::Instant::now();
    let rows = load_metric_rows(db, user_id)?;
    let mut hits = Vec::new();
    let mut missing = 0usize;
    for row in &rows {
        let cat = row.category.as_deref();
        if is_screenshot_or_document(cat) {
            continue;
        }
        if metrics_missing(rules, row) {
            missing += 1;
        }
        let reasons = hit_reasons(
            rules,
            row.sharpness,
            row.avg_luma,
            row.face_blur,
            row.eyes_closed,
            row.person_partial,
        );
        if reasons.is_empty() {
            continue;
        }
        hits.push(JunkHit {
            path: row.path.clone(),
            file_name: row.file_name.clone(),
            album_id: row.album_id,
            reasons,
            sharpness: row.sharpness,
            avg_luma: row.avg_luma,
            face_blur_avg: row.face_blur,
            eyes_closed_ratio: row.eyes_closed,
            person_partial: row.person_partial,
            parent_dir: row.parent_dir.clone(),
        });
    }
    // 命中数降序的稳定性：按路径排（同一规则集下结果可复现，前端分页不跳）
    hits.sort_by(|a, b| a.path.cmp(&b.path));
    let scanned = rows
        .iter()
        .filter(|r| !is_screenshot_or_document(r.category.as_deref()))
        .count();
    Ok(JunkReport {
        rules: *rules,
        total: hits.len(),
        scanned,
        missing_metrics: missing,
        hits,
        elapsed_ms: t0.elapsed().as_millis(),
    })
}

/// 读取判定所需的指标行（当前用户的全部入库记录）
///
/// 列下标与 SELECT 清单一一对应（0..9）——曾因 `person_partial` 误写下标 10
/// （SELECT 只有 10 列）触发 `Invalid column index: 10`，改为常量对齐写法防再犯。
fn load_metric_rows(db: &crate::db::Database, user_id: i64) -> Result<Vec<JunkMetricRow>, String> {
    // 下标常量与 SELECT 列顺序绑定，加列时只改这里一处
    const COL_PATH: usize = 0;
    const COL_PARENT: usize = 1;
    const COL_ALBUM: usize = 2;
    const COL_CATEGORY: usize = 3;
    const COL_SUB: usize = 4;
    const COL_SHARP: usize = 5;
    const COL_LUMA: usize = 6;
    const COL_FACE_BLUR: usize = 7;
    const COL_EYES: usize = 8;
    const COL_PARTIAL: usize = 9;
    let mut stmt = db
        .conn()
        .prepare(
            "SELECT path, parent_dir, album_id, category, sub_category,
                    sharpness, avg_luma, face_blur_avg, eyes_closed_ratio, person_partial
             FROM photo_content_scan
             WHERE user_id = ?1",
        )
        .map_err(|e| e.to_string())?;
    let map = |r: &rusqlite::Row| -> rusqlite::Result<JunkMetricRow> {
        let path: String = r.get(COL_PATH)?;
        let file_name = std::path::Path::new(&path)
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        let person_partial: Option<i64> = r.get(COL_PARTIAL)?;
        Ok(JunkMetricRow {
            path,
            file_name,
            album_id: r.get(COL_ALBUM)?,
            parent_dir: r.get(COL_PARENT)?,
            category: r.get(COL_CATEGORY)?,
            sub_category: r.get(COL_SUB)?,
            sharpness: r.get(COL_SHARP)?,
            avg_luma: r.get(COL_LUMA)?,
            face_blur: r.get(COL_FACE_BLUR)?,
            eyes_closed: r.get(COL_EYES)?,
            person_partial: person_partial.map(|v| v != 0),
        })
    };
    let rows = stmt
        .query_map(rusqlite::params![user_id], map)
        .map_err(|e| e.to_string())?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| e.to_string())?;
    Ok(rows)
}


#[cfg(test)]
mod tests {
    use super::*;
    use crate::db::JunkMetricState;

    fn rules_all() -> JunkRules {
        JunkRules {
            blurry: true,
            too_dark: true,
            face_blurry: true,
            eyes_closed: true,
            person_partial: true,
        }
    }

    #[test]
    fn hit_reasons_matches_each_rule() {
        let r = rules_all();
        // 全图失焦
        assert_eq!(hit_reasons(&r, Some(12.0), Some(120.0), Some(90.0), Some(0.0), Some(false)), vec!["blurry"]);
        // 过暗
        assert_eq!(hit_reasons(&r, Some(150.0), Some(20.0), Some(90.0), Some(0.0), Some(false)), vec!["too_dark"]);
        // 人脸模糊
        assert_eq!(hit_reasons(&r, Some(150.0), Some(120.0), Some(20.0), Some(0.0), Some(false)), vec!["face_blurry"]);
        // 闭眼（≥0.5 命中，0.49 不命中）
        assert_eq!(hit_reasons(&r, Some(150.0), Some(120.0), Some(90.0), Some(0.6), Some(false)), vec!["eyes_closed"]);
        assert!(hit_reasons(&r, Some(150.0), Some(120.0), Some(90.0), Some(0.49), Some(false)).is_empty());
        // 半截人物
        assert_eq!(hit_reasons(&r, Some(150.0), Some(120.0), Some(90.0), Some(0.0), Some(true)), vec!["person_partial"]);
        // 指标未测（None）绝不误伤
        assert!(hit_reasons(&r, None, None, None, None, None).is_empty());
        // 一张图多规则同时命中：blurry(10<30) + too_dark(20<35) + eyes_closed(0.9) + person_partial = 4 条
        assert_eq!(hit_reasons(&r, Some(10.0), Some(20.0), Some(90.0), Some(0.9), Some(true)).len(), 4);
    }

    #[test]
    fn metrics_missing_only_for_checked_rules() {
        let mut r = rules_all();
        let row = JunkMetricRow {
            path: "p".into(),
            file_name: "p".into(),
            album_id: None,
            parent_dir: "d".into(),
            category: None,
            sub_category: None,
            sharpness: Some(100.0),
            avg_luma: None, // 只缺亮度
            face_blur: None,
            eyes_closed: None,
            person_partial: None,
        };
        r.too_dark = false;
        // 只勾 blurry（指标齐全）→ 不缺
        r.face_blurry = false;
        r.eyes_closed = false;
        r.person_partial = false;
        assert!(!metrics_missing(&r, &row));
        // 勾 too_dark（avg_luma 缺）→ 缺
        r.too_dark = true;
        assert!(metrics_missing(&r, &row));
    }

    #[test]
    fn screenshot_and_document_excluded() {
        assert!(is_screenshot_or_document(Some("document")));
        assert!(is_screenshot_or_document(Some("screenshot")));
        assert!(!is_screenshot_or_document(Some("portrait")));
        assert!(!is_screenshot_or_document(None));
    }

    fn state(path: &str, person_count: i64) -> JunkMetricState {
        JunkMetricState {
            path: path.into(),
            person_count,
            missing_sharpness: true,
            missing_luma: true,
            missing_face_blur: true,
            missing_eyes_closed: true,
            missing_person_partial: true,
        }
    }

    /// FEAT-237b：补测队列必须「按勾选规则取腿」——这是两万张从两小时降到分钟级的根
    #[test]
    fn plan_backfill_only_queues_requested_legs() {
        let mut r = JunkRules {
            blurry: true,
            too_dark: false,
            face_blurry: false,
            eyes_closed: false,
            person_partial: false,
        };
        let states = vec![state("/a.jpg", 0)];

        // 只勾「全图失焦」→ 只排影调腿，无人脸照片不排人脸腿
        let t = plan_backfill(&states, &r);
        assert_eq!(t.len(), 1);
        assert!(t[0].needs_tone && !t[0].needs_face);

        // 只勾「过暗」，且 avg_luma 已齐全 → 不进队列（影调腿顺带算清晰度只是额外收益）
        let mut full = state("/b.jpg", 0);
        full.missing_luma = false;
        r.blurry = false;
        r.too_dark = true;
        assert!(plan_backfill(&[full.clone()], &r).is_empty());
        // 反过来：缺 avl_luma 时才排
        full.missing_luma = true;
        assert_eq!(plan_backfill(&[full], &r).len(), 1);

        // 只勾人物规则：无人脸照片不进队列（预防止不往的死循环），有人脸照片排人脸腿
        r.too_dark = false;
        r.face_blurry = true;
        assert!(plan_backfill(&[state("/no-face.jpg", 0)], &r).is_empty());
        let t = plan_backfill(&[state("/face.jpg", 2)], &r);
        assert_eq!(t.len(), 1);
        assert!(!t[0].needs_tone && t[0].needs_face);

        // 两条腿都需要时合并成一条队列（同一张只处理一次）
        r.blurry = true;
        let t = plan_backfill(&[state("/both.jpg", 1)], &r);
        assert_eq!(t.len(), 1);
        assert!(t[0].needs_tone && t[0].needs_face);
    }
}
