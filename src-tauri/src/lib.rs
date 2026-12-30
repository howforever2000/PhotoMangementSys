/// AOP 日志宏：在命令/函数入口记录调用开始，返回计时器
///
/// 用法（放在函数第一行）：
/// ```ignore
/// // crate 内宏，doctest（独立 crate）无法直接编译，标为 ignore 仅作展示
/// let _t = log_call!("create_album", "input=...");
/// ```
macro_rules! log_call {
    ($name:expr) => {
        crate::logger::log_call_start($name, "")
    };
    ($name:expr, $desc:expr) => {
        crate::logger::log_call_start($name, $desc)
    };
}

mod auth;
mod avatar;
mod category;
mod content;
mod crypto;
mod db;
// FEAT-143：重复照片检测与清理
mod dedupe;
// FEAT-237：疑似废片识别（按勾选规则筛入库指标，判定不解码图片）
mod junk;
// FEAT-237：废片指标补分析（对缺指标的老照片只补跑分析，不重扫全库）
mod junk_run;
mod devdata;
mod devpath;
mod devtools;
mod exif_orient;
mod folder;
mod geo_index;
// FEAT-142：HEIC/HEIF 解码（Windows 系统编解码器通道）
mod heic;
mod imgio;
/// RAW 容器「读箱子」：只抽相机内嵌的 JPEG 预览，不解 Bayer（常驻 0 体积）
mod raw_probe;
/// 可选 RAW 解码包：独立子进程按需拉起（约 2MB，创意工坊里安装）
mod raw_codec;
/// 全局轻量偏好（FEAT-305：是否导入 RAW 文件）
mod app_prefs;
mod logger;
mod media_kind;
mod model_dl;
// 模型下载的分段并行传输层（只管「切段 → 并发拉 → 按序拼」，不碰注册表/UI）
mod model_dl_seg;
// 应用内更新（检查 → 镜像优先下载安装包 → 拉起 NSIS 安装器）
mod update;
mod photo_info;
mod photo_scan;
mod persons;
mod photo_mark;
// FEAT-142：HEIC 大图预览缓存（WebView2 不支持 HEIC）
mod preview;
mod scan_perf;
mod scan_timing;
mod session;
mod test_scan;
mod test_scan_job;
mod textdesc;
mod vecindex;
mod video_frame;

#[cfg(test)]
mod tests_video_frame;
mod thumb_migrate;
mod thumbnail;
mod tone;
// 回收站批量删除（分块 + 多线程 + 进度；见模块头对 COM 公寓纪律的说明）
mod trash_delete;
// 入库读数与对账（页面「已入库」的唯一口径：按路径去重，不与磁盘对账）
mod scan_stats;
// 创意工坊（FEAT-152）：AI 创作（Rust 命令层 + Python 工作流服务）
mod ai_service;
mod ai_settings;
mod ai_studio;
mod vision;
mod photos;
mod album;
mod album_health;
mod vcr_settings;
// FEAT-178：资源使用情况面板（全量进程 PID/CPU/内存 + GPU 配置态）
mod sys_monitor;
// BUG-2026-1119-001：子进程统一无窗口口径（发布版弹控制台窗口的根因）
mod proc_cmd;
// FEAT-250：资源管理器右键「用栖影查看原图」→ 独立原图小窗（菜单注册 + 单实例转发）
mod context_menu;
mod image_viewer;

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use db::Database;
use tauri::Manager;

// 开发者视角命令（lib.rs 瘦身第一期：自本文件迁出至 devtools.rs，行为零改动；
// 原样 use 引回使 generate_handler 列表与前端 invoke 路径保持不变）
use devtools::{
    app_info, dev_data_paths, dev_db_rows, dev_db_sql, dev_db_tables, dev_reveal_path,
    open_dev_data_window, open_dev_log_window, tail_dev_log,
};
use album::{
    auto_detect_album_location,
    auto_detect_all_album_locations,
    batch_move_album_to_folder,
    batch_set_album_location,
    batch_set_album_tag,
    bind_album_person_cmd,
    bind_album_person_by_name_cmd,
    create_album,
    delete_album,
    delete_albums,
    get_album,
    get_album_person_cmd,
    get_albums,
    import_albums,
    list_album_photos,
    merge_albums,
    move_album,
    rename_album,
    reorder_album,
    search_albums,
    set_cover,
    update_album,
    update_album_tags,
};
use auth::commands::{
    get_current_user,
    login,
    logout,
    register,
    reset_password,
    update_profile,
    verify_current_password,
};
use avatar::commands::{
    clear_user_avatar,
    get_person_avatar,
    get_person_avatars_bulk,
    restore_person_avatar,
    set_person_avatar_from_photo,
    set_user_avatar,
};
use content::classify_album;
use folder::commands::{
    create_folder,
    delete_folder,
    get_manual_tree,
    reorder_folder,
    update_folder,
};
use model_dl::commands::{
    cancel_model_download,
    detect_npu_hardware,
    get_model_sources,
    list_model_downloads,
    model_dir,
    probe_model_sources,
    set_model_sources,
    start_model_download,
};
use persons::commands::{
    delete_person,
    get_person_cover,
    get_person_covers_bulk,
    get_person_photos,
    list_person_photos,
    list_persons,
    list_persons_in_album,
    merge_persons,
    move_person_faces,
    rebuild_person_registry,
    rename_person,
};
use photo_info::commands::{get_photo_info};
use photo_mark::{get_photo_mark_states, list_marked_photos, set_photo_marks};
use photo_scan::commands::{read_photo_exif_one, scan_album_photos, scan_album_photos_local_place, scan_album_photos_with_place};
use photos::{
    clear_recently_deleted,
    delete_photo_files,
    delete_photo_records,
    delete_photo_records_by_paths,
    delete_photos_to_trash,
    export_photos,
    purge_photo_data,
    get_photo_ratings,
    get_photo_thumbs,
    get_photo_thumbs_count,
    list_recently_deleted,
    move_photos_to_album,
    open_folder,
    prewarm_thumbs,
    restore_photo_records,
    reveal_photo_path,
    set_photo_rating,
};
use tone::commands::{scan_album_tones};
use vcr_settings::{
    benchmark_vcr,
    get_face_tier_info,
    get_vcr_accel,
    get_vcr_gpu_status,
    get_vcr_threads,
    list_vcr_models,
    set_face_tier,
    set_vcr_accel,
    set_vcr_dml_device,
    set_vcr_gpu,
    set_vcr_model,
    set_vcr_threads,
};
// FEAT-152：创意工坊 AI 创作命令
use ai_settings::{ai_get_settings, ai_set_settings};
use ai_studio::{
    ai_cancel_job, ai_depth_map, ai_job_status, ai_preview, ai_run_job, ai_test_provider,
    local_models_status,
};
// FEAT-178：资源使用情况面板命令（FEAT-179：+ service_control 启停）
use sys_monitor::{open_dev_resource_window, resource_usage_snapshot, service_control};


/// 可选 RAW 解码包的状态（前端「已装/未装 + 版本」展示用）
///
/// 只读查询，不触发安装：安装走既有的 `start_model_download`
/// （组件已登记在 `model_dl` 的下载表里，名为 `local-raw-codec`），
/// 这样多镜像、断点续传、进度事件、取消全部不用重写一遍。
#[tauri::command]
fn raw_codec_status() -> raw_codec::RawCodecStatus {
    raw_codec::status()
}

/// 缩略图缓存目录名（位于 app_data_dir 下）
pub(crate) const THUMBS_DIR: &str = "thumbs";

/// 全局应用状态：封装数据库连接
///
/// `rusqlite::Connection` 本身非 `Sync`，需用 `Mutex` 包裹后才能满足
/// `tauri::State` 的 `Send + Sync` 要求，供多个 `#[tauri::command]` 共享。
/// 对应 SpringBoot 中被 `@Autowired` 注入的单例 `DataSource` / `Service`。
pub struct AppState(pub Mutex<Database>);

/// 登录会话状态：当前登录用户 id（None 表示未登录）
///
/// 多用户登录的核心状态：注册/登录成功后写入，登出后清空。
/// 所有相册/分组命令通过 `require_user` 读取它，实现相册空间按用户隔离。
pub struct SessionState(pub Mutex<Option<i64>>);

/// 扫描任务取消标记（组合扫描/内容识别通用）
///
/// - 后端命令启动扫描时置 `false`，扫描循环每批/每步检查该标记
/// - 前端点击「停止」→ `cancel_scan` 置 `true` → 扫描在下个检查点提前结束
/// - `Arc<AtomicBool>` 保证跨异步任务 / 阻塞线程共享且线程安全
#[derive(Clone, Default)]
pub struct ScanState(pub Arc<AtomicBool>);

/// 请求停止当前扫描：置位取消标记，扫描循环在下一个检查点提前结束
#[tauri::command]
fn cancel_scan(scan: tauri::State<'_, ScanState>) -> Result<(), String> {
    scan.0.store(true, Ordering::SeqCst);
    logger::log_info("scan | 收到停止请求，已置取消标记");
    Ok(())
}

/// 取消标记是否已置位（true = 收到停止请求）
#[allow(dead_code)]
pub fn scan_cancelled(scan: &ScanState) -> bool {
    scan.0.load(Ordering::SeqCst)
}

/// 读取当前登录用户 id，未登录返回「请先登录」错误
pub(crate) fn require_user(session: &tauri::State<SessionState>) -> Result<i64, String> {
    let guard = session.0.lock().map_err(|e| e.to_string())?;
    guard.ok_or_else(|| "请先登录".to_string())
}


/// 获取缩略图缓存目录（app_data_dir/thumbs）
pub(crate) fn thumbs_dir(app: &tauri::AppHandle) -> Result<PathBuf, String> {
    let data_dir = app
        .path()
        .app_data_dir()
        .map_err(|e| format!("无法获取应用数据目录: {e}"))?;
    Ok(data_dir.join(THUMBS_DIR))
}

/// 应用数据目录（记住登录 token 文件所在）
pub(crate) fn app_data_dir(app: &tauri::AppHandle) -> Result<PathBuf, String> {
    app.path()
        .app_data_dir()
        .map_err(|e| format!("无法获取应用数据目录: {e}"))
}


/// 当前时间戳（reorder_folder 内部用）
pub(crate) fn now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}


/// 启动自检：数据目录必须**可创建、可写**。
///
/// 为什么值得单独一步（BUG-2026-1026-002）：
///   目录不可写时，SQLite 给出的报错是
///     `attempt to write a readonly database`（ReadOnly / 8）
///   或 `unable to open database file`（CannotOpen / 14）
///   —— 两条都完全看不出"是权限问题"。实测：同一个 exe 放在可写位置启动正常，
///   放在写不进去的位置（被沙箱/安全软件限制、或目录被占）就以这两种错误崩在
///   `Database::open`，日志里只有一句"数据库初始化失败"，排查方向完全靠猜。
///   提前探一次写，能把"权限/占用"和"库损坏"彻底分开。
///   “不可写”还有第二层来源：进程被降级到 Low 完整性级别时，ACL 给得再宽也写不了
///   Medium 目录（BUG-2026-1027-007）—— 区分方法见 `fatal_data_dir` 的排查项 ④。
fn ensure_dir_writable(dir: &Path) -> std::io::Result<()> {
    std::fs::create_dir_all(dir)?;
    let probe = dir.join(".write_probe");
    std::fs::write(&probe, b"ok")?;
    let _ = std::fs::remove_file(&probe);
    Ok(())
}

/// 数据目录解析：`PMS_DATA_DIR` 优先，否则用 Tauri 的 app_data_dir。
///
/// 为什么留这个开关：受限环境（沙箱 / 只读用户目录 / 便携部署 / 排障）下
/// app_data_dir 可能写不进去，而库本身是好的。给一个显式入口，
/// 就能在不改系统权限的前提下把数据挪到可写目录。默认行为完全不变。
///
/// FEAT-250：原图小窗也用这个函数 —— 它只需要一个能落日志的目录，
/// 不做可写性探测（探测失败会 `exit`，看图进程不该因为目录问题直接退出）。
pub(crate) fn resolve_data_dir(app: &tauri::AppHandle) -> PathBuf {
    if let Some(raw) = std::env::var_os("PMS_DATA_DIR") {
        let p = PathBuf::from(raw);
        if !p.as_os_str().is_empty() {
            return p;
        }
    }
    app.path()
        .app_data_dir()
        .expect("无法获取应用数据目录")
}

/// 数据目录不可写时的统一退出：先落盘日志，再打印到 stderr，最后退出。
/// 不 panic —— panic 的调用栈对用户没有任何信息量。
///
/// 排查项 ④ 的由来（BUG-2026-1027-007）：Windows 的「拒绝访问」有两层，
/// ACL 只是其中一层；另一层是**完整性级别**（强制完整性控制 no-write-up）。
/// 工作区目录一旦被打了 Low 完整性标签，其中的 exe 就以 Low IL 运行，
/// 而 %APPDATA% / %TEMP% 是 Medium IL → 任何写入都返回 os error 5，
/// 与 ACL、杀软、并发占用全都无关。此前这条被误记成「受限会话」（BUG-2026-1026-002）。
fn fatal_data_dir(dir: &Path, err: &std::io::Error) -> ! {
    let msg = format!(
        "数据目录不可写：{}\n原因：{err}\n\
         排查：① 该目录是否被安全软件/沙箱/权限限制；② 是否已有实例占用；\
         ③ 可用环境变量 PMS_DATA_DIR 指定一个可写目录后重试；\
         ④ 若 `icacls` 在该目录或本程序所在目录上显示 Low Mandatory Level\
         （进程被降级，Low IL 写不了 %APPDATA%/%TEMP% 这类 Medium 目录），\
         先执行 `icacls \"<该目录>\" /setintegritylevel (OI)(CI)M` 提升到 Medium 再重试。",
        dir.display()
    );
    logger::log_error("startup", &msg);
    eprintln!("[FATAL] {msg}");
    std::process::exit(1)
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    /* FEAT-250：先判角色，再决定要不要把整个应用建起来。
       「把请求转给已有实例」这条分支必须在这里就退出 —— 见 image_viewer.rs 模块头
       关于 kill_our_orphans 的说明：转发进程若走到 tauri::run()，退出时会把主实例
       正在用的识别服务一起杀掉。 */
    let viewer_path = match image_viewer::acquire_launch() {
        image_viewer::Launch::Main => None,
        image_viewer::Launch::Viewer(path) => Some(path),
        image_viewer::Launch::Forwarded => std::process::exit(0),
    };

    let mut context = tauri::generate_context!();
    let is_viewer = viewer_path.is_some();
    if let Some(path) = viewer_path.clone() {
        /* 看图进程不要主窗口：把配置里的那扇窗口改写成小组件的形态，
           Tauri 的启动建窗循环（tauri-2.11.5 src/app.rs L2524-2526）就会替我们建出来。
           主程序完全不受影响 —— 配置本身保持原样。

           待打开路径**必须在这里就记下**：那扇窗口是在 `setup` 之前建的
           （Tauri 先跑建窗循环、再调用户的 setup），WebView 一加载完就可能调
           `photo_widget_take_path`。放到 setup 里记，会跟前端抢时序 ——
           抢输了就是「窗口开了但一直转圈」。 */
        image_viewer::prepare_viewer_window(context.config_mut());
        image_viewer::set_pending_path(&path);
    }

    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_dialog::init())
        .setup(move |app| {
            // 跨进程请求的接收端：先挂 AppHandle（启动期排队的请求会被补投），
            // 再开监听管道。两者都必须早于任何建窗/长任务。
            image_viewer::attach_app(app.handle().clone());
            if let Some(path) = viewer_path.clone() {
                image_viewer::start_viewer_server();
                image_viewer::run_viewer_mode(app, path)?;
                return Ok(());
            }
            image_viewer::start_main_servers();

            // 数据库文件存放于 Tauri 的 app_data_dir
            // Windows: %APPDATA%/com.photomanagementsys.app/photos.db
            let data_dir = resolve_data_dir(app.handle());
            /* 启动自检（BUG-2026-1026-002）：写不进去就不要往下走。
               放在迁移与 logger 之前 —— 这两步自己也要写盘，先把"能不能写"问清楚，
               后面才不会被一个看不懂的 SQLite 报错误导（见 ensure_dir_writable 注释）。 */
            if let Err(e) = ensure_dir_writable(&data_dir) {
                fatal_data_dir(&data_dir, &e);
            }
            // 一次性迁移：标识符由 com.haoyuan.* 改为中性名后，老用户的
            // photos.db / thumbs / vcr-data / **app.key** 会留在旧目录，
            // 应用照常启动但相册为空、加密字段无法解密（BUG-2026-1014-001）。
            //
            // 必须早于 logger::init 与一切 app_data_dir 消费：否则日志写进新目录、
            // 数据还在旧目录，排障时两边对不上。
            //
            // 指定了 PMS_DATA_DIR 时跳过：那时 data_dir 是用户挑的目录，
            // 它旁边不存在"旧标识符目录"，迁移只会白跑一次文件枚举。
            let migrate_note = if std::env::var_os("PMS_DATA_DIR").is_some() {
                "已指定 PMS_DATA_DIR，跳过旧目录迁移".to_string()
            } else {
                devpath::migrate_legacy_data_dir(
                    data_dir.parent().unwrap_or(&data_dir),
                    &data_dir,
                )
            };
            // 迁移只搬文件，不搬库里的绝对路径：`albums.cover_path` /
            // `photo_thumb_cache.thumb_path` 仍然写着旧标识符目录，目录一改名就全部变成死链
            // （症状：**所有相册封面碎图**，而相册名/张数一切正常，BUG-2026-1021-005）。
            // 必须同样早于数据库被应用打开。
            let path_note = devpath::repair_legacy_data_paths(
                data_dir.parent().unwrap_or(&data_dir),
                &data_dir,
            );
            // 初始化日志组件（保留 3 天 = 4320 分钟）
            logger::init(&data_dir, 4320);
            // FEAT-305：偏好必须在任何扫描/建缩略图之前加载（否则首轮扫描按默认值跑）
            app_prefs::load(app.handle());
            logger::log_info(&format!("数据目录迁移: {migrate_note}"));
            logger::log_info(&format!("旧路径修复: {path_note}"));
            // panic 落盘：任何线程崩溃（含白屏类 WebView 异常之外的原生崩溃）都可在日志追溯
            logger::install_panic_hook();
            // FEAT-250：注册资源管理器右键菜单（幂等；失败只记日志，绝不阻断启动）
            context_menu::ensure_context_menu();
            logger::log_info(&format!(
                "==== APP START v{} pid={} data_dir={} ====",
                env!("CARGO_PKG_VERSION"),
                std::process::id(),
                data_dir.display()
            ));
            // 打包版：解析「模型目录」并写入进程环境变量（VCR_MODEL_DIR）
            //   - release 构建**固定**落应用数据目录 `app_data_dir/vcr-models`
            //     （%APPDATA%\<identifier>\vcr-models）；绝不落在安装目录——NSIS 升级
            //     默认「先卸载旧版再安装」，旧 uninstall.exe 会删掉上一版登记过的
            //     `vcr\models\*`，放安装目录等于每次升级都重下模型（BUG-2026-1122-001）；
            //   - 随安装包分发的模型（resource_dir/vcr/models）此后**只作种子**：启动时
            //     按缺失硬链接（跨卷/失败退回复制）补进用户目录，已有文件不覆盖不删除，
            //     见 vision::resolve_model_dir；
            //   - clip_model_present()（vision.rs）与 model_dl::models_dir() 均按
            //     VCR_MODEL_DIR 解析（此前硬编码 CARGO_MANIFEST_DIR，打包后指向构建机
            //     源码路径，导致安装版「模型已内置却显示未下载」）。
            {
                let h = app.handle().clone();
                let model_dir = vision::resolve_model_dir(&h);
                logger::log_info(&format!("模型目录: {}", model_dir.display()));
                std::env::set_var("VCR_MODEL_DIR", &model_dir);
            }
            // 数据目录统一（VCR_DATA_DIR）：人物库 persons.db 落 app_data_dir/vcr-data
            //   - 此前相册库在 %APPDATA%、人物库却由编译期常量指向项目目录 python/data，
            //     造成「安装版人物页读到开发库、微服务另写一份」的读写分裂
            //     （BUG-2026-0916-005）；
            //   - persons.rs（人物页直读）与 spawn_server（注入子进程）均按该变量解析；
            //   - 外部已显式设置则不覆盖（便于调试指向别处）。
            if std::env::var("VCR_DATA_DIR").is_err() {
                let vcr_data = data_dir.join("vcr-data");
                logger::log_info(&format!("人物数据目录: {}", vcr_data.display()));
                std::env::set_var("VCR_DATA_DIR", &vcr_data);
            }
            // 开发诊断：PMS_AUTO_OPEN_DEVLOG=1 时启动 4 秒后自动打开日志副窗口，
            // 免点击复现打开链路（测量窗口创建/首帧耗时），日常使用不设置即可
            if std::env::var("PMS_AUTO_OPEN_DEVLOG").as_deref() == Ok("1") {
                let h = app.handle().clone();
                std::thread::spawn(move || {
                    std::thread::sleep(std::time::Duration::from_secs(4));
                    let _ = open_dev_log_window(h);
                });
            }
            // 开发诊断：PMS_AUTO_OPEN_DEV_RESOURCES=1 时自动打开「资源使用情况」副窗口。
            // 存在理由同上面的 DEVLOG：该面板的闪烁类缺陷（BUG-2026-1119-001）只在
            // 发布版可复现（开发态父进程是控制台程序，子进程继承控制台不弹窗），
            // 没有这个开关就无法在发布版上免点击复现与回归验证。
            if std::env::var("PMS_AUTO_OPEN_DEV_RESOURCES").as_deref() == Ok("1") {
                let h = app.handle().clone();
                std::thread::spawn(move || {
                    std::thread::sleep(std::time::Duration::from_secs(3));
                    // open_dev_resource_window 是 async 命令：直接调用只得到未执行的
                    // future，必须在本线程的运行时上跑起来
                    let _ = tauri::async_runtime::block_on(open_dev_resource_window(h));
                });
            }
            // 初始化用户敏感字段加密密钥（必须早于数据库迁移，迁移需用密钥加密历史明文）
            crypto::init(&data_dir).expect("初始化应用加密密钥失败");
            let db_path = data_dir.join("photos.db");
            logger::log_info("数据库初始化中...");
            /* 不 panic：启动失败时用户看到的应当是一句能行动的话，而不是调用栈。
               （目录不可写的情况已被上面的 ensure_dir_writable 拦下，走到这里
                 还剩"库被占用 / 库损坏"两类。） */
            let database = match Database::open(&db_path) {
                Ok(db) => db,
                Err(e) => {
                    let msg = format!(
                        "数据库初始化失败：{e}\n库路径：{}\n\
                         排查：① 是否已有实例占用（任务管理器结束残留进程后重试）；\
                         ② 库文件是否损坏（同目录 *.bak-* 为历史备份，可替换后重试）",
                        db_path.display()
                    );
                    logger::log_error("startup", &msg);
                    eprintln!("[FATAL] {msg}");
                    std::process::exit(1);
                }
            };
            logger::log_info("数据库初始化完成");
            // BUG-2026-1212-001：persons.db 按账号归属的一次性迁移（幂等）。
            // 必须在任何人物命令/扫描之前：否则旧库的人物 user_id=0，既谁都看不到，
            // 又会被新扫描当成「全新库」重新聚类一遍（948 人变两套）。
            // 跨库口径：相册→账号的映射从 photos.db 读，persons 模块不反向依赖 db。
            {
                let albums = database.list_album_paths_all_users().unwrap_or_default();
                match persons::migrate_user_scope(&albums) {
                    Ok(rep) if !rep.already => {
                        logger::log_info(&format!(
                            "[persons] 已按账号归属：persons={} faces={} 无主脸={} 兜底账号={} 拆分数={}",
                            rep.persons,
                            rep.faces,
                            rep.orphan_faces,
                            rep.fallback_user,
                            rep.splits.len()
                        ));
                        // 跨账号共用的 P 编号被拆开 → 把 photos.db 里那一侧的
                        // person_ids 换成新编号，否则照片徒标/人物筛选会指向另一账号。
                        for s in &rep.splits {
                            let _ = database.sync_person_ids_for_paths(
                                &s.paths,
                                Some(&s.old_pid),
                                Some(&s.new_pid),
                            );
                            logger::log_info(&format!(
                                "[persons] 拆分跨账号人物 {} → {}（账号 {}，照片 {} 张）",
                                s.old_pid,
                                s.new_pid,
                                s.user_id,
                                s.paths.len()
                            ));
                        }
                    }
                    Ok(_) => {}
                    Err(e) => logger::log_error("persons", &format!("账号归属迁移失败（可重试）: {e}")),
                }
            }
            // 记住登录表（R2）：登录时写入 3 天 token，启动时恢复免密登录
            if let Err(e) = session::init_schema(database.conn()) {
                logger::log_error("session", &format!("记住登录表初始化失败: {e}"));
            }
            // 恢复上次登录（默认 3 天免密复用上次用户）；失败则清 token
            let token = session::read_token_file(&data_dir);
            let restored_user = token.as_ref().and_then(|token| {
                session::validate_remember_session(database.conn(), token)
                    .map_err(|e| {
                        logger::log_error("session", &format!("记住登录校验失败: {e}"));
                    })
                    .ok()
                    .flatten()
            });
            match restored_user {
                Some(uid) => {
                    logger::log_info(&format!("已恢复上次登录用户 id={uid}（记住登录 3 天）"));
                    app.manage(AppState(Mutex::new(database)));
                    app.manage(SessionState(Mutex::new(Some(uid))));
                    app.manage(ScanState::default());
                    // FEAT-064：扫描分组工具的异步任务状态（进程级，页面切换不丢）
                    app.manage(test_scan_job::ScanJobState::default());
                }
                None => {
                    // token 缺失/失效 → 清理磁盘文件，按未登录启动
                    // （本地有 token 但没恢复成功 = 会话过期/失效，属正常但值得留痕）
                    if token.is_some() {
                        logger::log_warn(
                            "记住登录未生效（token 过期或会话失效），本次按未登录启动，已清理本地 token",
                        );
                    }
                    session::clear_token_file(&data_dir);
                    app.manage(AppState(Mutex::new(database)));
                    app.manage(SessionState(Mutex::new(None)));
                    app.manage(ScanState::default());
                    // FEAT-064：扫描分组工具的异步任务状态（进程级，页面切换不丢）
                    app.manage(test_scan_job::ScanJobState::default());
                }
            }
            // BUG-2026-1023-009 收尾：缩略图缓存键空间解耦后的**一次性迁移**
            // （重订键复用旧文件 + 回收孤儿），必须早于用户开始浏览；
            // 放后台线程跑，不阻塞窗口首帧；幂等（settings 标记控制）。
            {
                let h = app.handle().clone();
                std::thread::spawn(move || {
                    let Ok(thumbs) = thumbs_dir(&h) else {
                        logger::log_warn("取缩略图目录失败，跳过迁移");
                        return;
                    };
                    let st = h.state::<AppState>();
                    let report = {
                        let db = match st.0.lock() {
                            Ok(db) => db,
                            Err(e) => {
                                logger::log_error(
                                    "thumb_migrate",
                                    &format!("数据库锁中毒，跳过迁移: {e}"),
                                );
                                return;
                            }
                        };
                        thumb_migrate::migrate_if_needed(&db, &thumbs)
                    };
                    if report.ran {
                        logger::log_info(&format!(
                            "[thumb] 缓存迁移已执行：复用 {} 行 / 回收 {:.1} MB",
                            report.migrated_rows,
                            report.freed_bytes as f64 / (1024.0 * 1024.0)
                        ));
                    }
                });
            }
            // 应用内更新自检（FEAT 见 feature-notes；BUG-2026-1122-001 的后续）：
            // 启动 8s 后再查，避开首帧与识别服务拉起；失败只记日志，不打扰用户。
            {
                let h = app.handle().clone();
                tauri::async_runtime::spawn(async move {
                    tokio::time::sleep(std::time::Duration::from_secs(8)).await;
                    match update::auto_check(h).await {
                        Ok(Some(info)) if info.has_update => logger::log_info(&format!(
                            "[update] 发现新版本 {}（当前 {}）",
                            info.latest, info.current
                        )),
                        Ok(_) => {}
                        Err(e) => logger::log_info(&format!("[update] 自动检查失败（忽略）: {e}")),
                    }
                });
            }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            // 认证（多用户注册/登录/登出/忘记密码）
            register,
            login,
            logout,
            get_current_user,
            reset_password,
            update_profile,
            set_user_avatar,
            clear_user_avatar,
            // 相册管理（按用户隔离）
            create_album,
            // FEAT-118：相册-人物绑定（「导入时指定人物」规则层）
            bind_album_person_cmd,
            bind_album_person_by_name_cmd,
            get_album_person_cmd,
            get_albums,
            get_person_avatars_bulk,
            app_info,
            dev_data_paths,
            dev_db_tables,
            dev_db_rows,
            dev_db_sql,
            dev_reveal_path,
            get_album,
            update_album,
            prewarm_thumbs,
            get_photo_thumbs_count,
            list_album_photos,
            get_photo_thumbs,
            auto_detect_album_location,
            auto_detect_all_album_locations,
            rename_album,
            update_album_tags,
            delete_album,
            delete_albums,
            open_folder,
            reveal_photo_path,
            set_cover,
            import_albums,
            create_folder,
            update_folder,
            delete_folder,
            get_manual_tree,
            batch_move_album_to_folder,
            batch_set_album_location,
            batch_set_album_tag,
            merge_albums,
            move_album,
            reorder_album,
            reorder_folder,
            search_albums,
            scan_album_photos,
            scan_album_photos_with_place,
            scan_album_photos_local_place,
            read_photo_exif_one,
            test_scan::commands::scan_test_photos,
            test_scan::commands::resolve_test_places,
            test_scan::commands::organize_test_photos,
            // FEAT-064：扫描分组工具异步任务（退出页面不中断 + 并行扫描）
            test_scan::commands::start_scan_job,
            test_scan::commands::start_resolve_job,
            test_scan::commands::start_organize_job,
            test_scan::commands::get_scan_job,
            test_scan::commands::get_scan_job_photos,
            test_scan::commands::cancel_scan_job,
            test_scan::commands::clear_scan_job,
            test_scan::commands::reset_scan_job,
            // FEAT-064：文件扫描并行度设置（CPU 拓扑 + 推荐线程数 + 实测校准）
            vcr_settings::get_scan_perf,
            vcr_settings::set_scan_perf,
            vcr_settings::calibrate_scan_threads,
            // P23：批次大小标定（同一批样本交错轮转实测各档 ms/张，写 batch_calibration.json）
            vcr_settings::calibrate_scan_batch,
            scan_album_tones,
            get_photo_info,
            delete_photo_records,
            delete_photos_to_trash,
            // 入库读数（去重口径）与重复行清理：页头「已入库」不再 Σ 每册前缀数
            scan_stats::scan_library_totals,
            scan_stats::prune_duplicate_scan_rows,
            delete_photo_records_by_paths,
            purge_photo_data,
            delete_photo_files,
            restore_photo_records,
            list_recently_deleted,
            clear_recently_deleted,
            set_photo_rating,
            get_photo_ratings,
            // FEAT-095：照片归档 / 隐藏标记（虚拟相册数据源）
            set_photo_marks,
            list_marked_photos,
            get_photo_mark_states,
            verify_current_password,
            move_photos_to_album,
            classify_album,
            list_persons,
            list_persons_in_album,
            list_person_photos,
            get_person_photos,
            get_person_avatar,
            get_person_cover,
            get_person_covers_bulk,
            set_person_avatar_from_photo,
            restore_person_avatar,
            rename_person,
            merge_persons,
            move_person_faces,
            delete_person,
            rebuild_person_registry,
            content::commands::scan_album_content,
            content::commands::scan_album_combined,
            content::commands::read_album_content,
            content::commands::search_photo_content,
            content::commands::ensure_photo_scanned,
            content::commands::get_photo_content_by_path,
            // FEAT-096：单张 EXIF 后台补全（纯本地 IO，不依赖 AI 服务）
            content::commands::backfill_photo_exif,
            content::commands::search_photo_content_with_filters,
            content::commands::list_timeline,
    content::commands::timeline_index,
    content::commands::timeline_month,
    content::commands::timeline_day,
    content::commands::timeline_recent,
    content::commands::timeline_year,
    content::commands::overview_stats,
            content::commands::list_content_categories,
            content::commands::list_photos_by_category,
            category::commands::list_categories,
            category::commands::save_category,
            category::commands::delete_category,
            category::commands::preview_category,
            category::commands::rebuild_categories,
            category::commands::list_category_photos,
            category::commands::list_category_keyword_counts,
            category::commands::remove_photos_from_category,
            category::commands::category_index_stats,
            content::commands::list_photo_locations,
            content::commands::list_photos_by_location,
            content::commands::set_photo_tags,
            content::commands::get_photo_tags,
            content::commands::set_photo_location,
            // FEAT-280：多选设置地点（只对无地点生效）+ 相册地点绑定到无地点照片
            content::commands::batch_set_photo_location,
            content::commands::sync_album_location_to_photos,
            content::commands::smart_search,
            content::commands::warmup_semantic_service,
            // FEAT-SEM：语义链路状态（分档原因，供搜索页给出准确提示与重试入口）
            content::commands::semantic_status,
            // FEAT-067：以图搜图 + 描述向量（人物编号不入向量，人物走 faces 精确过滤）
            textdesc::commands::smart_search_by_image,
            textdesc::commands::rebuild_desc_index,
            textdesc::commands::get_desc_person_name,
            textdesc::commands::set_desc_person_name,
            // FEAT-143：重复照片检测（全库：内容哈希 + CLIP 向量相似）
            dedupe::commands::dedupe_scan,
            dedupe::commands::dedupe_cancel,
            // FEAT-237b：疑似废片判定（一次点击：先判定 → 按需补测 → 增量结果 → 终判）
            junk_run::junk_run,
            junk_run::junk_run_cancel,
            junk_run::junk_run_running,
            junk_run::junk_missing_metrics_count,
            // FEAT-151：入库体检（只读诊断：入库率 / 缩略图 / 向量 / 失效文件 / 缓存体积）
            album_health::commands::album_health_report,
            // FEAT-142：HEIC 解码能力探针 + 大图预览
            dedupe::commands::heic_support,
            preview::commands::ensure_photo_preview,
            preview::commands::workbench_thumb,
            export_photos,
            get_vcr_gpu_status,
            start_model_download,
            list_model_downloads,
            cancel_model_download,
            probe_model_sources,
            get_model_sources,
            set_model_sources,
            detect_npu_hardware,
            model_dir,
            raw_codec_status,
            // FEAT-305：是否导入 RAW（后端目录遍历的开关真相点）
            app_prefs::raw_import_state,
            app_prefs::set_raw_import_enabled,
            // 应用内更新（检查 / 状态 / 下载 / 取消 / 安装 / 下载目录）
            update::check_update,
            update::update_state,
            update::start_update_download,
            update::cancel_update_download,
            update::install_update,
            update::update_download_dir,
            set_vcr_gpu,
            get_vcr_threads,
            set_vcr_threads,
            list_vcr_models,
            set_vcr_model,
            get_face_tier_info,
            set_face_tier,
            // FEAT-136：加速分配（通道 → 设备；GPU 与 NPU 各有加速对象）
            get_vcr_accel,
            set_vcr_accel,
            set_vcr_dml_device,
            benchmark_vcr,
            cancel_scan,
            // 开发者视角（实时日志副窗口）
            tail_dev_log,
            open_dev_log_window,
            open_dev_data_window,
            // FEAT-178/179：资源使用情况面板 + 服务启停
            resource_usage_snapshot,
            service_control,
            open_dev_resource_window,
            // 创意工坊（FEAT-152）：AI 创作（设置 + 作业）
            ai_get_settings,
            ai_set_settings,
            ai_test_provider,
            ai_run_job,
            ai_job_status,
            ai_cancel_job,
            ai_preview,
            ai_depth_map,
            local_models_status,
            // FEAT-250：原图查看小组件取「待打开的照片」（取一次即清）
            image_viewer::photo_widget_take_path,
        ])
        .build(context)
        .expect("error while building tauri application")
        .run(move |app, event| {
            // FEAT-153：点叉/正常退出时终止 Python 服务，不再残留后台占资源
            if let tauri::RunEvent::Exit = event {
                /* FEAT-250：看图进程**绝不能**跑这段清理。
                   `shutdown_on_exit` 会读 app_data_dir 里的实例文件，找到的可能是
                   **主程序正在用的**识别服务，然后 graceful /shutdown + taskkill ——
                   关掉一个小看图窗，主程序的 AI 功能就哑了。 */
                if is_viewer {
                    logger::log_info("==== VIEWER EXIT ====");
                    return;
                }
                vision::shutdown_on_exit(app);
                ai_service::shutdown();
            }
        });
    // 事件循环正常退出（异常退出走 panic 钩子落盘）
    logger::log_info("==== APP EXIT ====");
}

#[cfg(test)]
mod tests {
    use crate::persons::commands::p_is_under;

    /// BUG-2026-0916-001：归属解析归一化 —— 大小写 / 分隔符 / 前缀边界
    #[test]
    fn p_is_under_normalized() {
        // 基本包含
        assert!(p_is_under(r"D:\Pics\album", r"D:\Pics\album\a.jpg"));
        // 大小写不敏感（NTFS）
        assert!(p_is_under(r"D:\Pics\Album", r"d:\pics\album\a.jpg"));
        // 分隔符混用（正斜杠记录）
        assert!(p_is_under(r"D:\Pics\album", "D:/Pics/album/b/c.jpg"));
        // 相册路径带尾分隔符
        assert!(p_is_under(r"D:\Pics\album\", r"D:\Pics\album\a.jpg"));
        // 前缀边界：D:\Pics\alb 不应匹配 D:\Pics\album\a.jpg
        assert!(!p_is_under(r"D:\Pics\alb", r"D:\Pics\album\a.jpg"));
        // 照片即目录本身（无剩余文件部分）
        assert!(!p_is_under(r"D:\Pics\album", r"D:\Pics\album"));
        assert!(!p_is_under(r"D:\Pics\album", r"D:\Pics\album\"));
        // 目录之外 / 兄弟目录
        assert!(!p_is_under(r"D:\Pics\album", r"D:\Other\a.jpg"));
        assert!(!p_is_under(r"D:\Pics\album", r"D:\Pics\album2\a.jpg"));
    }
}
