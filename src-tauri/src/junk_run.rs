//! 废片判定 + 指标补测一体流水线（FEAT-237b）
//!
//! ══════════════════════════════════════════════════════════════════════════
//! 为什么要合并（FEAT-237 的两个入口合成一个）
//! ──────────────────────────────────────────────────────────────────────────
//! 旧形态是两个按钮、两次点击：「判定」（只读库，60ms）与「补指标」（真跑模型，
//! 两万张约两小时）。用户的心智是「扫描一遍就该出结果 / 点一次给我结果」，
//! 却被要求先理解「指标」「缺指标」这些内部概念，还得自己判断该点哪个。
//!
//! 现在的语义：**判定就是补测的入口**。
//!   1. `judge` 阶段：先读库判一遍（毫秒级）→ 立刻把结果推给前端
//!   2. `backfill` 阶段：按勾选规则算出「谁缺什么」，两条腿**各自并发推进**，
//!      每批写库；主循环每 ~2.5s 重判一次并推增量结果（命中数边跑边长）
//!   3. `done` 阶段：终判一次，推最终结果
//!
//! ══════════════════════════════════════════════════════════════════════════
//! 性能纪律（这一版的重点，都是可测量的浪费）
//! ──────────────────────────────────────────────────────────────────────────
//! · **只跑需要的腿**：影调腿（本地解码）与人脸腿（Python + ONNX）成本差两个量级。
//!   只勾「全图失焦/过暗」时根本不碰 AI；人脸三条只对 `person_count > 0` 的照片跑
//!   （用户库实测 20643 张里只有 6646 张有人 → 直接砍掉 68% 的 AI 负载）。
//! · **两条腿分道并发**：旧实现把两条腿塞进同一个 `tokio::join!` 等最慢的那条，
//!   于是一轮里人脸腿的每一批都要白等影调腿 —— 批次越多，浪费越大。现在
//!   `tone_worker` 与 `face_worker` 是两个独立任务，互不等待。
//! · **预检只做一次**：`classify_paths` 每次都 `ensure_service_ready` +
//!   `ensure_face_channel_ready`（冷加载实测 1.1~1.3s）。按 32 张一批循环调用，
//!   两万张就是六百多次预检。现在整轮只预检一次，批循环里走
//!   `classify_paths_prepared`（不做 ensure，其余行为完全一致）。
//! · **批量写库**：每批一次锁 + 一个事务（`update_junk_metrics_batch`），
//!   不再逐条 UPDATE 把全局 DB 锁抖成筛子。
//! · **进度事件有节流**：增量结果每 ~2.5s 才推一次（不是每批），
//!   避免几百 KB 的命中列表在 IPC 上反复搬运、前端整表重渲染。
//!
//! ══════════════════════════════════════════════════════════════════════════
//! 可停止 / 不卡界面（上一版的两个真实事故）
//! ──────────────────────────────────────────────────────────────────────────
//! · 取消位直通两条腿的**批边界**（AI 腿内部每 8 张还再检查一次），最迟一批内收手；
//!   已补上的指标保留，终判按已补上的口径给出。
//! · 整条流水线是 async 命令（Tauri 非 async 命令跑在主线程，会把整个界面事件
//!   循环一起卡住）；DB 锁只在「读一批状态」「写一批结果」两个短窗口内持有。
//!
//! 写库纪律（照旧）：只走 `update_junk_metrics_batch`（窄口径 COALESCE），
//! **绝不能**复用 `upsert_photo_contents`（BUG-2026-0910-007 的事故形态：
//! 会把 AI 组判为「本次拥有」，用 None 覆盖已有 category/label/人物）。

use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, OnceLock};

use serde::Serialize;
use tauri::{Emitter, Manager};

use crate::junk::{self, BackfillTarget, JunkReport, JunkRules};

/// 进度事件名（前端 `stores/junk.ts` 唯一订阅点）
const PROGRESS_EVENT: &str = "junk-run-progress";

/// 影调腿每批张数：本地解码，批越大调度开销越小；64 张约 0.3~2.5s，
/// 也是「停止」的响应粒度。
const TONE_BATCH: usize = 64;

/// 人脸腿每批张数：每批 ≈ 4 个 HTTP 请求（内部 8 张一请求），32 张约 5~12s。
/// 比影调批小是刻意的 —— 跨进程调用一旦被阻塞，用户点「停止」要等的是这一批。
const FACE_BATCH: usize = 32;

/// 人脸腿熔断阀值：连续这么多批都失败 = 整条腿挂了（服务 500 / 模型缺失 /
/// 端口不通），继续逐批重试只会把日志刷满、白跑几百批。
/// BUG-2026-1204-002 的现场就是 Python 侧 UnboundLocalError 让每批都 500，
/// 日志里刷了上万行「解析识别结果失败」，真正的原因一行也没露。
const FACE_FAIL_LIMIT: usize = 3;

/// 增量结果的推送间隔：重判本身只 60ms，但命中列表在 IPC 上不小，
/// 按批次推会把带宽和前端渲染都烧掉（两万张 = 数百次全表替换）。
const REPORT_INTERVAL_MS: u64 = 2500;

/// 取消位：全局单例（命令层置位，两条腿在批边界读）。
///
/// 用 `Arc<AtomicBool>` 而不是裸 `AtomicBool`：`vision::classify_paths` 的形参
/// 就是 `Option<Arc<AtomicBool>>`，共享同一个实例才能让「停止」穿透到 HTTP 批间。
fn cancel_flag() -> Arc<AtomicBool> {
    static CANCEL: OnceLock<Arc<AtomicBool>> = OnceLock::new();
    CANCEL
        .get_or_init(|| Arc::new(AtomicBool::new(false)))
        .clone()
}

/// 两条腿的实时计数（主循环据此推进度；`AtomicUsize` 避免额外加锁）
#[derive(Default)]
struct Counters {
    tone_done: AtomicUsize,
    tone_total: AtomicUsize,
    face_done: AtomicUsize,
    face_total: AtomicUsize,
    filled: AtomicUsize,
    failed: AtomicUsize,
}

impl Counters {
    fn done(&self) -> usize {
        self.tone_done.load(Ordering::Relaxed) + self.face_done.load(Ordering::Relaxed)
    }
    fn total(&self) -> usize {
        self.tone_total.load(Ordering::Relaxed) + self.face_total.load(Ordering::Relaxed)
    }
    fn filled(&self) -> usize {
        self.filled.load(Ordering::Relaxed)
    }
    fn failed(&self) -> usize {
        self.failed.load(Ordering::Relaxed)
    }
}

/// 进度载荷（前端进度条 + 增量结果）
#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RunProgress {
    /// judge（先行判定）/ backfill（补测中）/ done（完成）
    pub stage: String,
    /// 已补测张数（两条腿合并口径）
    pub done: usize,
    /// 待补测总张数（0 = 无需补测）
    pub total: usize,
    /// 已成功补上的张数
    pub filled: usize,
    /// 一句话说清当前在做什么
    pub message: String,
    /// 当前命中张数（**只给数**，不给列表）
    ///
    /// 为什么单独一个字段：命中两千多张时，`report` 的 hits 数组序列化出来
    /// 就是 MB 级，每 2.5s 发一条 → 前端每 2.5s 重建两千多行 DOM（还带缩略图
    /// 与 IntersectionObserver 注册），界面直接卡死到点不动导航。
    /// 现在进度只带计数，列表只在首判与终判各发一次。
    #[serde(default)]
    pub hits_total: usize,
    /// 增量结果：**仅在 judge 首判与 done 终判时携带**；补测中为 None
    pub report: Option<JunkReport>,
    /// 影调腿细分（前端画「影调 a/b · 人脸 c/d」）
    pub tone_done: usize,
    pub tone_total: usize,
    pub face_done: usize,
    pub face_total: usize,
}

/// 流水线结果
#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct RunOutcome {
    /// 最终判定结果（前端据此渲染列表，不必再单独调一次判定）
    pub report: JunkReport,
    /// 本轮排队待补测的张数（两条腿合计）
    pub candidates: usize,
    /// 实际补上指标的张数
    pub filled: usize,
    /// 补测失败/跳过张数（文件不可读、行已不存在等）
    pub failed: usize,
    /// 是否被用户停止
    pub cancelled: bool,
    pub elapsed_ms: u128,
}

/* ==========================================================================
 * 服务层
 * ========================================================================== */

/// 短窗口持锁的辅助：读完立即释放，绝不把 `LockGuard` 带过 `await`
fn with_db<T>(
    app: &tauri::AppHandle,
    f: impl FnOnce(&crate::db::Database) -> Result<T, String>,
) -> Result<T, String> {
    let state = app.state::<crate::AppState>();
    let db = state.0.lock().map_err(|e| format!("{e:?}"))?;
    f(&db)
}

/// 跑一次判定（纯读库，两万张实测 38~62ms）
fn judge(app: &tauri::AppHandle, user_id: i64, rules: &JunkRules) -> Result<JunkReport, String> {
    with_db(app, |db| junk::scan_junk(db, user_id, rules))
}

/// 按勾选规则算出本轮要补测的照片（一次读库，之后全在内存里）
fn plan(
    app: &tauri::AppHandle,
    user_id: i64,
    rules: &JunkRules,
) -> Result<Vec<BackfillTarget>, String> {
    with_db(app, |db| {
        let states = db
            .list_junk_metric_states(user_id)
            .map_err(|e| format!("查询指标缺失状态失败: {e}"))?;
        Ok(junk::plan_backfill(&states, rules))
    })
}

/// 一批的补测产出（影调腿 + 人脸腿合并后，按 path 索引）
#[derive(Default, Clone)]
struct Patch {
    person_partial: Option<bool>,
    eyes_closed_ratio: Option<f64>,
    face_blur_avg: Option<f64>,
    sharpness: Option<f64>,
    avg_luma: Option<f64>,
    tone_type: Option<String>,
}

impl Patch {
    fn is_empty(&self) -> bool {
        self.sharpness.is_none()
            && self.avg_luma.is_none()
            && self.face_blur_avg.is_none()
            && self.eyes_closed_ratio.is_none()
            && self.person_partial.is_none()
    }
}

/// 把一批产出写回库（一个事务、一次加锁），返回（写入行数, 未写入行数）
fn store_batch(
    app: &tauri::AppHandle,
    paths: &[String],
    patches: &std::collections::HashMap<String, Patch>,
) -> Result<(usize, usize), String> {
    let mut rowbuf: Vec<crate::db::JunkMetricsPatch<'_>> = Vec::with_capacity(paths.len());
    let mut empty = 0usize;
    for p in paths {
        let Some(patch) = patches.get(p) else {
            empty += 1;
            continue;
        };
        // 一条腿都没产出 → 不写（多半文件不可读），但算「处理过」
        if patch.is_empty() {
            empty += 1;
            continue;
        }
        rowbuf.push(crate::db::JunkMetricsPatch {
            path: p,
            person_partial: patch.person_partial,
            eyes_closed_ratio: patch.eyes_closed_ratio,
            face_blur_avg: patch.face_blur_avg,
            sharpness: patch.sharpness,
            avg_luma: patch.avg_luma,
            tone_type: patch.tone_type.as_deref(),
        });
    }
    let written = with_db(app, |db| {
        db.update_junk_metrics_batch(&rowbuf)
            .map_err(|e| format!("写回指标失败: {e}"))
    })?;
    Ok((written, empty + rowbuf.len().saturating_sub(written)))
}

/// 影调腿（本地 CPU 多线程）：分批解码 → 算清晰度/亮度/影调 → 写回
async fn tone_worker(
    app: tauri::AppHandle,
    paths: Vec<String>,
    threads: usize,
    cancel: Arc<AtomicBool>,
    ctr: Arc<Counters>,
) {
    let t0 = std::time::Instant::now();
    // 一次把整轮的「原图 → 缓存缩略图」映射拿到手（分批查也就 21 条 SQL，
    // 但每 64 张查一次会把库锁碎碎地拿上百次，反而拖慢别人）。
    let thumbs = with_db(&app, |db| {
        db.thumb_paths_by_sources(&paths)
            .map_err(|e| format!("查缩略图路径失败: {e}"))
    })
    .unwrap_or_default();
    let mut from_thumb = 0usize;
    for chunk in paths.chunks(TONE_BATCH) {
        if cancel.load(Ordering::SeqCst) {
            break;
        }
        let t_batch = std::time::Instant::now();
        // 有缓存缩略图就用缩略图（256px / ~59KB）：影调与清晰度都是 256px 口径，
        // 解缩略图实测 1.9ms/张，解原图（5~10MB JPEG）是它的 4~8 倍。
        // 缩略图文件缺失时逐张退回原图，不因缓存不全少算指标。
        let thumb_hit = chunk
            .iter()
            .filter(|p| thumbs.get(*p).map(|t| std::path::Path::new(t).is_file()).unwrap_or(false))
            .count();
        let srcs: Vec<crate::tone::ToneSrc> = chunk
            .iter()
            .map(|p| match thumbs.get(p) {
                Some(t) if std::path::Path::new(t).is_file() => {
                    from_thumb += 1;
                    crate::tone::ToneSrc {
                        origin: p.clone(),
                        decode: std::path::PathBuf::from(t),
                        from_thumb: true,
                    }
                }
                _ => crate::tone::ToneSrc {
                    origin: p.clone(),
                    decode: std::path::PathBuf::from(p),
                    from_thumb: false,
                },
            })
            .collect();
        let tones = tauri::async_runtime::spawn_blocking(move || {
            crate::tone::analyze_srcs_parallel(&srcs, threads)
        })
        .await
        .unwrap_or_default();

        let mut patches: std::collections::HashMap<String, Patch> =
            std::collections::HashMap::with_capacity(chunk.len());
        for t in &tones {
            let p = patches.entry(t.path.clone()).or_default();
            p.sharpness = t.sharpness;
            p.avg_luma = t.avg_luma;
            // 落库口径必须是 kebab-case（ToneType::key()），不能 format!("{:?}")
            p.tone_type = t.tone_type.map(|e| e.key().to_string());
        }
        match store_batch(&app, chunk, &patches) {
            Ok((written, failed)) => {
                ctr.filled.fetch_add(written, Ordering::Relaxed);
                ctr.failed.fetch_add(failed, Ordering::Relaxed);
            }
            Err(e) => crate::logger::log_warn(&format!("[junk.run] 影调批写回失败: {e}")),
        }
        ctr.tone_done.fetch_add(chunk.len(), Ordering::Relaxed);
        let batch_ms = t_batch.elapsed().as_millis();
        // 每批一行：张数 / 批耗时 / 均摊单张（R4：判别过程可回溯，不逐张刷日志）
        crate::logger::log_info(&format!(
            "[junk.run] 影调批：{} 张 · {}ms · 均摊 {:.1}ms/张 · 缩略图命中 {}/{}",
            chunk.len(),
            batch_ms,
            batch_ms as f64 / chunk.len().max(1) as f64,
            thumb_hit,
            chunk.len()
        ));
    }
    crate::logger::log_info(&format!(
        "[junk.run] 影调腿结束：{} 张（缩略图 {} 张 / 原图 {} 张）· {}ms",
        ctr.tone_done.load(Ordering::Relaxed),
        from_thumb,
        ctr.tone_done.load(Ordering::Relaxed).saturating_sub(from_thumb),
        t0.elapsed().as_millis()
    ));
}

/// 人脸腿（HTTP → Python）：分批请求，只要质量指标，写回后继续
async fn face_worker(
    app: tauri::AppHandle,
    paths: Vec<String>,
    needs: &std::collections::HashMap<String, (bool, bool)>,
    cancel: Arc<AtomicBool>,
    ctr: Arc<Counters>,
) {
    if paths.is_empty() {
        return;
    }
    let t0 = std::time::Instant::now();
    let mut fails = 0usize;
    let mut no_face = 0usize;
    let mut closed_n = 0usize;
    let client = match crate::vision::build_client() {
        Ok(c) => c,
        Err(e) => {
            crate::logger::log_warn(&format!("[junk.run] 人脸腿建客户端失败: {e}"));
            return;
        }
    };
    for chunk in paths.chunks(FACE_BATCH) {
        if cancel.load(Ordering::SeqCst) {
            break;
        }
        // FEAT-237d：走瘦身接口（/junk_face_metrics）—— 不跑 ArcFace / 人物库 /
        // OCR / 仲裁，实测 15.5ms/张 vs 整链条 36.8ms/张，指标口径逐位一致。
        // 一批里只要有一张还要闭眼，就带 need_eyes（同一批共用一次请求）
        let need_eyes = chunk.iter().any(|p| needs.get(p).map(|v| v.0).unwrap_or(true));
        let need_blur = chunk.iter().any(|p| needs.get(p).map(|v| v.1).unwrap_or(true));
        let t_batch = std::time::Instant::now();
        let metrics = match crate::vision::junk_face_metrics(
            &client,
            chunk,
            FACE_BATCH,
            false,
            need_eyes,
            need_blur,
            Some(cancel.clone()),
        )
        .await
        {
            Ok(v) => {
                fails = 0;
                v
            }
            Err(e) => {
                // 熔断：整条人脸腿挂掉时（服务 500 / 模型加载失败 / 端口不通）
                // 逐批重试只会把日志刷满并白跑六百多批。连续 3 批失败就直接放弃，
                // 把原因留在**一条**日志里 —— 已补的指标保留，下次重跑会从断点继续。
                fails += 1;
                ctr.face_done.fetch_add(chunk.len(), Ordering::Relaxed);
                if fails >= FACE_FAIL_LIMIT {
                    crate::logger::log_warn(&format!(
                        "[junk.run] 人脸腿连续 {fails} 批失败，放弃剩余人脸照片（影调腿不受影响）: {e}"
                    ));
                    break;
                }
                crate::logger::log_warn(&format!("[junk.run] 人脸腿失败（本批跳过）: {e}"));
                continue;
            }
        };
        let batch_ms = t_batch.elapsed().as_millis();

        let mut patches: std::collections::HashMap<String, Patch> =
            std::collections::HashMap::with_capacity(chunk.len());
        let mut batch_closed = 0usize;
        for m in &metrics {
            if m.path.is_empty() {
                continue;
            }
            if m.faces == 0 {
                no_face += 1;
            }
            // 闭眼计数（判别过程可观测：每批报一次，不逐张刷日志）
            if m.eyes_closed_ratio >= 0.5 {
                closed_n += 1;
                batch_closed += 1;
            }
            let p = patches.entry(m.path.clone()).or_default();
            // < 0 = Python 侧「未测」（无人脸 / 模型缺失）→ 落库 NULL 表示未测
            p.eyes_closed_ratio = (m.eyes_closed_ratio >= 0.0).then_some(m.eyes_closed_ratio);
            p.face_blur_avg = (m.face_blur_avg >= 0.0).then_some(m.face_blur_avg);
            p.person_partial = m.person_partial;
        }
        match store_batch(&app, chunk, &patches) {
            Ok((written, failed)) => {
                ctr.filled.fetch_add(written, Ordering::Relaxed);
                ctr.failed.fetch_add(failed, Ordering::Relaxed);
            }
            Err(e) => crate::logger::log_warn(&format!("[junk.run] 人脸批写回失败: {e}")),
        }
        ctr.face_done.fetch_add(chunk.len(), Ordering::Relaxed);
        // 每批一行：张数 / 批耗时 / 均摊单张 / 闭眼命中 —— 判别过程可回溯（R4）
        crate::logger::log_info(&format!(
            "[junk.run] 人脸批：{} 张 · {}ms · 均摊 {:.1}ms/张 · 闭眼命中 {} · 累计闭眼 {}",
            chunk.len(),
            batch_ms,
            batch_ms as f64 / chunk.len().max(1) as f64,
            batch_closed,
            closed_n
        ));
        // 慢张逐条 WARN（阈值 = 单张 > 500ms：正常 15~50ms，超过就是卡解码/卡服务）
        for m in &metrics {
            if m.elapsed_ms > 500.0 {
                crate::logger::log_warn(&format!(
                    "[junk.run] 慢张：{} · {}ms（faces={}）",
                    m.path,
                    m.elapsed_ms as u64,
                    m.faces
                ));
            }
        }
    }
    crate::logger::log_info(&format!(
        "[junk.run] 人脸腿结束：{} 张 · 闭眼命中 {} · 无人脸 {} · 总耗时 {}ms · 均摊 {:.1}ms/张",
        ctr.face_done.load(Ordering::Relaxed),
        closed_n,
        no_face,
        t0.elapsed().as_millis(),
        t0.elapsed().as_millis() as f64 / ctr.face_done.load(Ordering::Relaxed).max(1) as f64
    ));
}

/// 闭眼指标口径标记（app_settings 的 key）：2026-12-05 口径升级
/// （眼块质量闸门 + 双眼 min ≥0.75，Python eye_service.py）后旧值全部作废重测。
/// 一次性：第一次跑废片判定时作废 + 置标记，之后零开销。
const EYE_METRICS_EPOCH_KEY: &str = "junk.eye_metrics_epoch";
const EYE_METRICS_EPOCH: &str = "2026-12-05-gate0.75";

/// 口径升级落地：旧闭眼指标还没作废过就清 NULL（下一轮规划自动重测）。
/// 独立小函数：失败只记日志不阻塞判定（旧值顶多再陪跑一轮）。
fn maybe_invalidate_legacy_eye_metrics(app: &tauri::AppHandle) {
    let r: Result<bool, String> = with_db(app, |db| {
        let already = match db.get_setting(EYE_METRICS_EPOCH_KEY).map_err(|e| e.to_string())? {
            Some(v) => v == EYE_METRICS_EPOCH,
            None => false,
        };
        if already {
            return Ok(false);
        }
        let n = db.invalidate_legacy_eye_metrics().map_err(|e| e.to_string())?;
        db.set_setting(EYE_METRICS_EPOCH_KEY, EYE_METRICS_EPOCH)
            .map_err(|e| e.to_string())?;
        crate::logger::log_info(&format!(
            "[junk.run] 闭眼口径升级（质量闸门 + 双眼min≥0.75）：作废旧指标 {n} 行，本轮将自动重测"
        ));
        Ok(true)
    });
    if let Err(e) = r {
        crate::logger::log_warn(&format!("[junk.run] 闭眼口径升级检查失败（不影响本轮判定）: {e:?}"));
    }
}

/// 主流水线（服务层；命令层只做单飞与取消位复位）
pub async fn run(
    app: &tauri::AppHandle,
    user_id: i64,
    rules: JunkRules,
    threads: usize,
) -> Result<RunOutcome, String> {
    let t0 = std::time::Instant::now();
    let cancel = cancel_flag();
    let threads = threads.max(1);
    let ctr = Arc::new(Counters::default());

    // ── 0. 口径升级检查：旧闭眼指标一次性作废（在规划前，作废行会被当成缺指标排队）──
    maybe_invalidate_legacy_eye_metrics(app);

    // ── 1. 先行判定：毫秒级，让用户立刻看到「基于已有指标」的结果 ─────────
    emit(app, progress("judge", &ctr, "正在按当前规则判定…", None));
    let mut report = judge(app, user_id, &rules)?;
    emit(
        app,
        progress(
            "judge",
            &ctr,
            &format!("已判定 {} 张（命中 {} 张）", report.scanned, report.total),
            Some(report.clone()),
        ),
    );

    // ── 2. 规划：谁缺什么（按勾选规则，只给需要的腿排队）─────────────────
    let targets = plan(app, user_id, &rules)?;
    let tone_paths: Vec<String> = targets
        .iter()
        .filter(|t| t.needs_tone)
        .map(|t| t.path.clone())
        .collect();
    let face_paths: Vec<String> = targets
        .iter()
        .filter(|t| t.needs_face)
        .map(|t| t.path.clone())
        .collect();
    ctr.tone_total.store(tone_paths.len(), Ordering::Relaxed);
    ctr.face_total.store(face_paths.len(), Ordering::Relaxed);

    let mut outcome = RunOutcome {
        report: report.clone(),
        candidates: targets.len(),
        filled: 0,
        failed: 0,
        cancelled: false,
        elapsed_ms: 0,
    };

    if targets.is_empty() {
        crate::logger::log_info("[junk.run] 指标齐全，无需补测（纯判定路径）");
        outcome.elapsed_ms = t0.elapsed().as_millis();
        emit(
            app,
            progress("done", &ctr, "判定完成", Some(report.clone())),
        );
        return Ok(outcome);
    }

    crate::logger::log_info(&format!(
        "[junk.run] 待补测 {} 张（影调 {} · 人脸 {}）· 本地线程 {}",
        targets.len(),
        tone_paths.len(),
        face_paths.len(),
        threads
    ));

    // ── 3. 两条腿分道并发 + 主循环定期重判推增量 ─────────────────────────
    // 人脸腿要先预检一次（服务就绪 + 人脸通道 + 人物库模型口径），
    // 预检失败不该连累本地影调腿 —— 所以失败只跳过人脸腿。
    let face_ready = if face_paths.is_empty() {
        true
    } else {
        match crate::vision::build_client() {
            // 人物库模型口径按**本账号**判（多账号可处于不同向量空间）；
            // 废片人脸腿只读 kps/指标，不往库里写脸，所以模型不一致不会让它失效。
            Ok(client) => match crate::vision::prepare_for_batches(&client, app, true, user_id).await {
                Ok(()) => true,
                Err(e) => {
                    crate::logger::log_warn(&format!(
                        "[junk.run] 人脸通道不可用，本轮只补影调指标: {e}"
                    ));
                    ctr.face_total.store(0, Ordering::Relaxed);
                    false
                }
            },
            Err(e) => {
                crate::logger::log_warn(&format!("[junk.run] 建 HTTP 客户端失败: {e}"));
                ctr.face_total.store(0, Ordering::Relaxed);
                false
            }
        }
    };

    let tone_task = {
        let app = app.clone();
        let ctr = ctr.clone();
        let cancel = cancel.clone();
        // 用 tauri::async_runtime::spawn（不直接 tokio::spawn）：保证跑在 Tauri 托管的
        // 那个 runtime 上，不会在无 reactor 上下文里 panic。
        tauri::async_runtime::spawn(async move {
            if tone_paths.is_empty() {
                return;
            }
            tone_worker(app, tone_paths, threads, cancel, ctr).await;
        })
    };
    let face_task = {
        let app = app.clone();
        let ctr = ctr.clone();
        let cancel = cancel.clone();
        // 每张照片到底缺哪一项：只算缺的那一项（闭眼与清晰度是两回事，
        // 对齐 + Laplacian 与两次小模型推理各算一遍都是钱）
        let needs: std::collections::HashMap<String, (bool, bool)> = targets
            .iter()
            .filter(|t| t.needs_face)
            .map(|t| (t.path.clone(), (t.needs_eyes, t.needs_face_blur)))
            .collect();
        tauri::async_runtime::spawn(async move {
            if face_paths.is_empty() || !face_ready {
                return;
            }
            // 「人物半截」规则已移除（2026-12-05）：不再跑 YOLO det 分组，
            // 全部走 need_partial=false 的纯指标通道（15.5ms/张，不再有 32.3ms 的 det 档）。
            face_worker(app, face_paths, &needs, cancel, ctr).await;
        })
    };

    let both = async move {
        let (a, b) = tokio::join!(tone_task, face_task);
        if let Err(e) = a {
            crate::logger::log_warn(&format!("[junk.run] 影调腿任务异常退出: {e}"));
        }
        if let Err(e) = b {
            crate::logger::log_warn(&format!("[junk.run] 人脸腿任务异常退出: {e}"));
        }
    };
    tokio::pin!(both);

    let mut ticker = tokio::time::interval(std::time::Duration::from_millis(REPORT_INTERVAL_MS));
    // 进度条每 2.5s 一跳（纯内存计数，不碰库），但「重判一次」要读全表 2.4 万行，
    // 且要拿全局库锁 —— 每 2.5s 干一次会让同时打开的其他页面（相册/列表）
    // 在等锁，表现为「点了导航半天不响应」。所以重判降到每 4 跳（10s）一次。
    let mut tick_n = 0usize;
    loop {
        tokio::select! {
            _ = ticker.tick() => {
                tick_n += 1;
                if tick_n % 4 == 1 {
                    if let Ok(r) = judge(app, user_id, &rules) {
                        report = r;
                    }
                }
                emit(
                    app,
                    progress_lite(
                        "backfill",
                        &ctr,
                        &started_message(&ctr, report.total),
                        report.total,
                    ),
                );
            }
            _ = &mut both => break,
        }
    }

    // ── 4. 终判：把补上的指标全部纳入结果 ────────────────────────────────
    report = judge(app, user_id, &rules)?;
    outcome.report = report.clone();
    outcome.filled = ctr.filled();
    outcome.failed = ctr.failed();
    outcome.cancelled = cancel.load(Ordering::SeqCst);
    outcome.elapsed_ms = t0.elapsed().as_millis();
    crate::logger::log_info(&format!(
        "[junk.run] 完成：候选 {} · 补上 {} · 失败 {} · 停止={} · 命中 {} · {}ms",
        outcome.candidates,
        outcome.filled,
        outcome.failed,
        outcome.cancelled,
        report.total,
        outcome.elapsed_ms
    ));
    emit(
        app,
        progress(
            "done",
            &ctr,
            &if outcome.cancelled {
                format!("已停止（补上 {} 张，结果按已补上的口径给出）", outcome.filled)
            } else if outcome.filled > 0 {
                format!("判定完成：命中 {} 张 · 补测 {} 张", report.total, outcome.filled)
            } else {
                format!("判定完成：命中 {} 张", report.total)
            },
            Some(report),
        ),
    );
    Ok(outcome)
}

/// 补测中的一行进度文案（两条腿各自口径都写清楚，用户能判断卡在哪）
fn started_message(ctr: &Counters, hit: usize) -> String {
    let tone_done = ctr.tone_done.load(Ordering::Relaxed);
    let tone_total = ctr.tone_total.load(Ordering::Relaxed);
    let face_done = ctr.face_done.load(Ordering::Relaxed);
    let face_total = ctr.face_total.load(Ordering::Relaxed);
    let mut parts: Vec<String> = Vec::new();
    if tone_total > 0 {
        parts.push(format!("影调 {tone_done}/{tone_total}"));
    }
    if face_total > 0 {
        parts.push(format!("人脸 {face_done}/{face_total}"));
    }
    parts.push(format!("已补 {} 张", ctr.filled()));
    parts.push(format!("当前命中 {hit} 张"));
    format!("正在补测质量指标 · {}", parts.join(" · "))
}

/// 组装一条进度载荷（`hits_total` 从 message 之外单独传入：补测中只给数不给列表）
fn progress(stage: &str, ctr: &Counters, message: &str, report: Option<JunkReport>) -> RunProgress {
    let hits_total = report.as_ref().map(|r| r.total).unwrap_or(0);
    RunProgress {
        stage: stage.to_string(),
        done: ctr.done(),
        total: ctr.total(),
        filled: ctr.filled(),
        message: message.to_string(),
        hits_total,
        report,
        tone_done: ctr.tone_done.load(Ordering::Relaxed),
        tone_total: ctr.tone_total.load(Ordering::Relaxed),
        face_done: ctr.face_done.load(Ordering::Relaxed),
        face_total: ctr.face_total.load(Ordering::Relaxed),
    }
}

/// 补测中的轻量进度：**不带 report**，只带命中张数
fn progress_lite(
    stage: &str,
    ctr: &Counters,
    message: &str,
    hits_total: usize,
) -> RunProgress {
    let mut p = progress(stage, ctr, message, None);
    p.hits_total = hits_total;
    p
}

/// 发一条进度事件（前端不在也不影响主流程）
fn emit(app: &tauri::AppHandle, p: RunProgress) {
    let _ = app.emit(PROGRESS_EVENT, p);
}

/* ==========================================================================
 * 命令层（薄壳：单飞 + 取消位复位 + 日志）
 * ========================================================================== */

/// 废片判定（含按需补测）：一次点击 → 先出结果 → 缺的当场补 → 结果逐步变准。
///
/// async 是**功能要求**不是风格选择：非 async 命令在 Tauri 里跑在主线程，
/// 会连带把整个界面的事件循环卡住；这里还要等 HTTP 与多线程解码，必须异步。
#[tauri::command]
pub async fn junk_run(
    rules: JunkRules,
    app: tauri::AppHandle,
    session: tauri::State<'_, crate::SessionState>,
) -> Result<RunOutcome, String> {
    let t = crate::logger::log_call_start("junk_run", &format!("rules={rules:?}"));
    let user_id = crate::require_user(&session)?;
    if !rules.any() {
        crate::logger::log_call_end_with("junk_run", t, "ERR | 无规则");
        return Err("请至少勾选一条废片规则".to_string());
    }
    // 单飞：判定与补测共用同一把锁（`junk::try_acquire`），TOCTOU 安全
    let _guard = match junk::try_acquire() {
        Some(g) => g,
        None => {
            crate::logger::log_warn("[junk.run] 拒绝重复启动 | 已有一轮判定/补测在跑");
            crate::logger::log_call_end_with("junk_run", t, "ERR | 已在运行");
            return Err("已有一轮废片判定在跑，请等它完成或先停止".to_string());
        }
    };
    // 复位取消位：必须在抢到锁之后（被拒绝的请求不得动别人的取消位）
    cancel_flag().store(false, Ordering::SeqCst);

    let threads = crate::scan_perf::effective_threads(&app).max(1);
    let r = run(&app, user_id, rules, threads).await;
    match &r {
        Ok(o) => crate::logger::log_call_end_with(
            "junk_run",
            t,
            &format!(
                "OK | 候选 {} 补上 {} 失败 {} 停止 {} 命中 {} · {}ms",
                o.candidates, o.filled, o.failed, o.cancelled, o.report.total, o.elapsed_ms
            ),
        ),
        Err(e) => crate::logger::log_call_end_with("junk_run", t, &format!("ERR | {e}")),
    }
    r
}

/// 停止本轮判定（批边界 + AI 腿批间生效，已补上的指标保留）
#[tauri::command]
pub fn junk_run_cancel() -> Result<(), String> {
    cancel_flag().store(true, Ordering::SeqCst);
    crate::logger::log_info("[junk.run] 收到停止请求（当前批次完成后停止）");
    Ok(())
}

/// 是否有一轮在跑（前端切回面板时对齐状态用）
#[tauri::command]
pub fn junk_run_running() -> bool {
    junk::is_running()
}

/// 缺指标照片数（面板挂载时先给一个数，不必等判定）
///
/// 走 `COUNT(*)`（`count_missing_junk_metrics`），不把两万个路径读进内存。
#[tauri::command]
pub fn junk_missing_metrics_count(
    state: tauri::State<'_, crate::AppState>,
    session: tauri::State<'_, crate::SessionState>,
) -> Result<usize, String> {
    let user_id = crate::require_user(&session)?;
    let db = state.0.lock().map_err(|e| format!("{e:?}"))?;
    db.count_missing_junk_metrics(user_id)
        .map_err(|e| format!("统计缺指标照片失败: {e}"))
}
