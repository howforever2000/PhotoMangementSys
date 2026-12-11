//! 资源管理器右键「用栖影查看原图」→ 独立原图小窗（FEAT-250）
//!
//! ## 要解决的事
//!
//! 用户在自己的电脑上右键一张照片，希望**只弹出一个小窗口看图**，而不是把整个
//! 主程序（数据库、相册列表、识别服务）都拉起来。因此这里管三件事：
//!
//! 1. **启动角色判定**：`--viewer <path>` 走「轻量看图进程」，不碰数据库；
//! 2. **单实例与请求转发**：同一角色只允许一个进程，重复启动把请求转给已在跑的
//!    那个进程（命名互斥量 + 命名管道，零新增依赖）；
//! 3. **小组件窗口**：label 固定 `photo-widget`，前端 `main.ts` 按 label 分流到
//!    `PhotoWidgetApp.vue`，与主窗口完全隔离（能力见 capabilities/photo-widget.json）。
//!
//! ## 角色三分支
//!
//! ```text
//! 普通启动             → 抢 MAIN 锁；抢到 = 主程序，否则 = 把「叫到前台」转过去再退出
//! --viewer 且主程序在跑 → 把「开小窗」转给主程序（小窗开在主程序进程里，不新起进程）
//! --viewer 且主程序没跑 → 先试独立看图进程的管道，转不到才抢 VIEWER 锁自建窗口
//! ```
//!
//! 关键点：**看图进程不占 MAIN 锁**。否则小窗开着时用户双击主程序图标会「点了没反应」。
//!
//! 管道按角色分开（`view.main` / `view.viewer`）：主程序和看图进程可以同时存在，
//! 共用一个管道名会让一次右键随机落到其中一方（谁先 Accept 谁收到）。
//!
//! ## 建窗时机（踩过的坑）
//!
//! 小组件窗口**不自己 `build()`**，而是改写 `tauri.conf.json` 里那扇窗口的形态
//! （`prepare_viewer_window`），交给 Tauri 的启动建窗循环创建。自己 build 的三条路
//! 实测都不出窗口，详见该函数注释。
//!
//! ## 为什么必须赶在 `tauri::run()` 之前退出
//!
//! `RunEvent::Exit` 会调 `vision::shutdown_on_exit`，其中的 `kill_our_orphans()` 会
//! `taskkill /F /IM vcr-server.exe` 并杀掉命令行含 `server.py` 的 python —— 那是
//! **全机口径**的清理。若「第二个实例」也把 app 建起来再退出，它会在退出时把**主实例
//! 正在用的识别服务**一起杀掉。所以转发进程在 `tauri::Builder` 之前就 `exit(0)`。
//! 独立看图进程虽会正常跑事件循环，但退出时同样跳过这段清理（`lib.rs` 的 `is_viewer`）。

use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::Duration;

use tauri::{AppHandle, Emitter, Manager};

/// 小组件窗口 label（前端 `main.ts` 按它分流；能力见 capabilities/photo-widget.json）
pub const WIDGET_LABEL: &str = "photo-widget";

/// 已开的小窗换图时用的事件名（与前端 `PhotoWidgetApp.vue` 的常量必须一致）
const WIDGET_EVENT: &str = "photo-widget-open";

/// 主程序角色锁 / 管道
const ROLE_MAIN: &str = "Local\\LumaPerch.main.v1";
/// 「把主窗口叫到前台」—— 只有主程序听
const PIPE_FOCUS: &str = "\\\\.\\pipe\\LumaPerch.focus.v1";
/// 原图查看角色锁
const ROLE_VIEWER: &str = "Local\\LumaPerch.viewer.v1";
/// 「打开/换这张图」—— 主程序与独立看图进程**各用一条**（见下方注释）
const PIPE_VIEW_MAIN: &str = "\\\\.\\pipe\\LumaPerch.view.main.v1";
const PIPE_VIEW_VIEWER: &str = "\\\\.\\pipe\\LumaPerch.view.viewer.v1";

/// 本进程启动后扮演的角色
pub enum Launch {
    /// 主程序：正常启动
    Main,
    /// 独立原图查看进程：只建小组件窗口，不碰数据库
    Viewer(PathBuf),
    /// 请求已转给别的实例：调用方应立即 `exit(0)`
    Forwarded,
}

/// 待打开的照片（前端 `photo_widget_take_path` 取一次即清）
static PENDING: Mutex<Option<String>> = Mutex::new(None);
/// 本进程的 AppHandle（`setup` 里挂上；此前收到的请求先排队）
static APP: OnceLock<AppHandle> = OnceLock::new();
/// 启动早期排队区（监听线程已就绪、AppHandle 还没挂上的那几毫秒）
static QUEUE: Mutex<Vec<Incoming>> = Mutex::new(Vec::new());

/// 一条跨进程请求
enum Incoming {
    /// 把主窗口叫到前台
    Focus,
    /// 用小组件打开这张照片
    View(String),
}

// =====================================================================
// 启动角色判定
// =====================================================================

/// 从命令行取 `--viewer <path>`
///
/// 用 `args_os` 而不是 `args`：路径可能不是合法 UTF-8，`args()` 遇到这种参数会 panic。
pub fn parse_viewer_arg() -> Option<PathBuf> {
    let mut it = std::env::args_os().skip(1);
    while let Some(arg) = it.next() {
        if arg.to_str() == Some("--viewer") {
            let path = it.next()?;
            return if path.is_empty() {
                None
            } else {
                Some(PathBuf::from(path))
            };
        }
    }
    None
}

/// 判定本进程的角色（顺带抢锁 / 转发）
///
/// 抢锁失败**不等于**出错：那说明同一角色已有实例在跑，把请求转过去就行。
pub fn acquire_launch() -> Launch {
    let Some(path) = parse_viewer_arg() else {
        return if imp::claim(ROLE_MAIN) {
            Launch::Main
        } else {
            // 主程序已在跑：只把窗口叫到前台
            imp::forward(PIPE_FOCUS, b"FOCUS");
            Launch::Forwarded
        };
    };

    let payload = view_payload(&path);
    /* 顺序刻意如此，每一步都为了「少等」：

       1. 主程序在跑 → 让它开小窗。它是主入口，一定听得到，也省掉再起一个进程。
       2. **先抢锁**再考虑转发。抢锁是本地原子操作（零等待）；反过来「先转发、
          转不通再抢锁」会让最常见的「什么都没在跑」白白等一轮管道超时（实测 250ms）
          —— 右键看图最吃的就是这第一下。
       3. 锁被占 → 说明已有看图进程，转给它。
       4. 有锁却不响应（残留锁 / 进程卡死）→ 宁可多开一个窗口，也不能让右键点了没反应。 */
    if imp::exists(ROLE_MAIN) && imp::forward(PIPE_VIEW_MAIN, &payload) {
        return Launch::Forwarded;
    }
    if imp::claim(ROLE_VIEWER) {
        return Launch::Viewer(path);
    }
    if imp::forward(PIPE_VIEW_VIEWER, &payload) {
        return Launch::Forwarded;
    }
    Launch::Viewer(path)
}

/// `VIEW` 前缀（4 字节）+ UTF-8 路径
///
/// 前缀是为了让接收端能区分「换图」和以后可能加的其它消息；解析时必须**切掉**它
/// —— 忘了切就会把 `VIEWD:\...` 当成路径传给前端，表现为窗口打开但显示不了图。
const VIEW_PREFIX: &[u8] = b"VIEW";

fn view_payload(path: &Path) -> Vec<u8> {
    let mut payload = Vec::with_capacity(VIEW_PREFIX.len() + 260);
    payload.extend_from_slice(VIEW_PREFIX);
    payload.extend_from_slice(path.to_string_lossy().as_bytes());
    payload
}

/// 解析「换图」消息：切掉 `VIEW` 前缀，剩下的就是路径
///
/// 前缀对不上就整条丢弃 —— 宁可什么都不做，也不要把一段乱码当路径去开窗口。
fn parse_view_payload(bytes: &[u8]) -> Option<String> {
    let rest = bytes.strip_prefix(VIEW_PREFIX)?;
    let p = String::from_utf8_lossy(rest).trim().to_string();
    if p.is_empty() {
        None
    } else {
        Some(p)
    }
}

// =====================================================================
// 监听与派发
// =====================================================================

/// 挂上 AppHandle 并把启动期排队的请求补投一遍
///
/// 必须在建窗之前调用：`setup` 里紧跟角色分支的第一句就是它。
pub fn attach_app(app: AppHandle) {
    let _ = APP.set(app.clone());
    let queued: Vec<Incoming> = QUEUE
        .lock()
        .map(|mut q| q.drain(..).collect())
        .unwrap_or_default();
    for msg in queued {
        dispatch(&app, msg);
    }
}

/// 主程序：同时听「叫前台」与「开小窗」两条管道
pub fn start_main_servers() {
    spawn_server(PIPE_FOCUS, Kind::Focus);
    spawn_server(PIPE_VIEW_MAIN, Kind::View);
}

/// 独立看图进程：只听「换一张图」
pub fn start_viewer_server() {
    spawn_server(PIPE_VIEW_VIEWER, Kind::View);
}

#[derive(Clone, Copy)]
enum Kind {
    Focus,
    View,
}

fn spawn_server(pipe: &'static str, kind: Kind) {
    std::thread::spawn(move || loop {
        match imp::read_pipe(pipe) {
            Some(bytes) => {
                let msg = match kind {
                    Kind::Focus => Some(Incoming::Focus),
                    Kind::View => parse_view_payload(&bytes).map(Incoming::View),
                };
                if let Some(m) = msg {
                    deliver(m);
                }
            }
            // 建管道失败（极少见）：歇一下再建，不要把线程打死
            None => std::thread::sleep(Duration::from_millis(150)),
        }
    });
}

fn deliver(msg: Incoming) {
    match APP.get() {
        Some(app) => dispatch(app, msg),
        None => {
            if let Ok(mut q) = QUEUE.lock() {
                q.push(msg);
            }
        }
    }
}

/// 派发一条请求。**运行在监听线程上**（不是主线程）—— 建窗安全，
/// 与 BUG-2026-0910-005 的「主线程同步建窗卡死事件循环」无关。
fn dispatch(app: &AppHandle, msg: Incoming) {
    match msg {
        Incoming::Focus => focus_main(app),
        Incoming::View(path) => open_or_focus_photo_widget(app, path),
    }
}

fn focus_main(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
    }
}

// =====================================================================
// 小组件窗口
// =====================================================================

/// 打开（或复用）原图查看小组件
///
/// 已存在时：先把新路径记成待打开（前端挂载时取），再发事件让已挂载的界面换图，
/// 最后把窗口叫到前台。
pub fn open_or_focus_photo_widget(app: &AppHandle, path: String) {
    set_pending(Some(&path));
    if let Some(win) = app.get_webview_window(WIDGET_LABEL) {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
        /* 已挂载的界面靠这条事件换图。窗口刚建好、WebView 还在加载时事件会被丢掉，
           所以**不能**在这里清 PENDING —— 那条路径得留给前端挂载时 take 兜底。 */
        let _ = app.emit_to(WIDGET_LABEL, WIDGET_EVENT, &path);
        return;
    }
    if let Err(e) = build_photo_widget(app) {
        crate::logger::log_error("image_viewer", &format!("打开原图小组件失败: {e}"));
    }
}

/// 建小组件窗口（原生标题栏 + 深色底，避免首帧白闪）
///
/// ⚠ 只允许在**事件循环线程**上调用（`setup` 或监听线程派发）：跨线程在 setup
/// 期间调用会直接返回 `Err(Runtime(FailedToReceiveMessage))`，见 `run_viewer_mode`。
fn build_photo_widget(app: &AppHandle) -> Result<(), String> {
    let url = if tauri::is_dev() {
        tauri::WebviewUrl::External("http://localhost:1420/".parse().expect("valid dev url"))
    } else {
        tauri::WebviewUrl::App("index.html".into())
    };
    let t0 = std::time::Instant::now();
    tauri::WebviewWindowBuilder::new(app, WIDGET_LABEL, url)
        .title("栖影 · 查看原图")
        .inner_size(980.0, 720.0)
        .min_inner_size(420.0, 320.0)
        .resizable(true)
        .center()
        .background_color(tauri::window::Color(12, 14, 20, 255))
        .build()
        .map_err(|e| format!("创建小组件窗口失败: {e}"))?;
    crate::logger::log_info(&format!(
        "已打开原图查看小组件窗口（耗时 {}ms）",
        t0.elapsed().as_millis()
    ));
    Ok(())
}

/// 独立看图进程的启动流程：只做「日志 + 记下要看的图」
///
/// 与主程序启动相比**刻意跳过**：数据目录可写性探测、旧目录迁移与路径修复、模型目录
/// 解析、VCR_DATA_DIR、密钥初始化、数据库打开、会话恢复、缩略图迁移、更新自检。
/// 这些都是主程序的事，看图进程一个都不需要（也因此冷启动远快于主程序）。
///
/// **不在这里建窗**：小窗由 `lib.rs` 改写 `tauri.conf.json` 里的 `windows[0]`（label、
/// 标题、尺寸换成小组件的形态）后，交给 Tauri 自己的启动建窗循环创建
/// （tauri-2.11.5 src/app.rs L2524-2526）。这是官方给 `create: false` 场景的推荐做法，
/// 也是唯一实测能真正出窗口的路径 —— 踩坑记录见 `prepare_viewer_window`。
pub fn run_viewer_mode(app: &tauri::App, path: PathBuf) -> Result<(), String> {
    let handle = app.handle().clone();
    let data_dir = crate::resolve_data_dir(&handle);
    crate::logger::init(&data_dir, 4320);
    crate::logger::install_panic_hook();
    crate::logger::log_info(&format!(
        "==== VIEWER START pid={} photo={} ====",
        std::process::id(),
        path.display()
    ));
    // 菜单注册（幂等、失败只记日志）：装过一次之后，即便用户挪了 exe，
    // 下次从小窗启动也能把菜单自动指回新路径 —— 自愈。
    crate::context_menu::ensure_context_menu();
    Ok(())
}

/// 把配置里的主窗口改写成「原图查看小组件」的形态
///
/// ## 为什么不自己 `WebviewWindowBuilder::build()`
///
/// 实测三条路都不通（release 版，`build()` 返回 Ok 但窗口始终不出现，
/// 进程活着 25MB、`EnumWindows` 只看到一个 14x14 的 `Tao Thread Event Target`）：
///
/// 1. `setup` 里主线程直接 build —— 窗口没出现，且随后 `is_visible()` 立刻返回
///    `Err(Runtime(FailedToReceiveMessage))`（在 setup 里向主线程发消息等回复 = 自己等自己）；
/// 2. `std::thread::spawn` 里 build —— 直接 `Err(FailedToReceiveMessage)`，0ms 返回；
/// 3. build 后 `std::mem::forget(win)` 防 Drop 销毁 —— 仍然没有窗口。
///
/// 而主程序自己的主窗口（由 Tauri 的启动循环 `from_config` 创建）一切正常。
/// 结论：**别绕开框架的建窗时机**，把配置改成想要的形状让它建，最省事也最稳。
pub fn prepare_viewer_window(config: &mut tauri::Config) {
    let Some(w) = config.app.windows.first_mut() else {
        return;
    };
    w.label = WIDGET_LABEL.to_string();
    w.title = "栖影 · 查看原图".to_string();
    w.width = 980.0;
    w.height = 720.0;
    w.min_width = Some(420.0);
    w.min_height = Some(320.0);
    w.resizable = true;
    w.center = true;
    // 原生层先铺深色：窗口出现到首帧之间不露白
    w.background_color = Some(tauri::utils::config::Color(12, 14, 20, 255));
}

// =====================================================================
// 待打开路径
// =====================================================================

fn set_pending(path: Option<&str>) {
    if let Ok(mut g) = PENDING.lock() {
        *g = path.map(|p| p.to_string());
    }
}

/// 记下「这个进程要显示哪张照片」
///
/// 由 `lib.rs` 在建窗之前调用 —— 窗口是 Tauri 启动循环建的（早于 `setup`），
/// WebView 一加载完就可能来取，晚一步就是空窗口。见 `lib.rs` 里调用点的注释。
pub fn set_pending_path(path: &std::path::Path) {
    set_pending(Some(&path.to_string_lossy()));
}

/// 前端取「待打开的照片」：取一次即清（take-and-reset）
///
/// 之所以要「取」而不是推：窗口刚建好时 WebView 还没加载完，推过去的事件会丢；
/// 让前端在挂载时主动取一次，无论窗口何时就绪都拿得到。
#[tauri::command]
pub fn photo_widget_take_path() -> Option<String> {
    let p = PENDING.lock().ok().and_then(|mut g| g.take());
    // 这条日志是「冷启动到底多快」的唯一定量口径：从进程起来到前端真正拿到图。
    crate::logger::log_info(&format!(
        "小组件前端就绪 pid={} photo={}",
        std::process::id(),
        p.as_deref().unwrap_or("<none>")
    ));
    p
}

// =====================================================================
// 平台实现（Windows）
// =====================================================================

#[cfg(windows)]
mod imp {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::time::Duration;

    use windows::core::PCWSTR;
    use windows::Win32::Foundation::{
        CloseHandle, GetLastError, SetLastError, ERROR_ALREADY_EXISTS, GENERIC_WRITE, WIN32_ERROR,
    };
    use windows::Win32::Storage::FileSystem::{
        CreateFileW, ReadFile, WriteFile, FILE_ATTRIBUTE_NORMAL, FILE_SHARE_READ, FILE_SHARE_WRITE,
        OPEN_EXISTING, PIPE_ACCESS_INBOUND,
    };
    use windows::Win32::System::Pipes::{
        ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, WaitNamedPipeW, PIPE_READMODE_BYTE,
        PIPE_TYPE_BYTE, PIPE_UNLIMITED_INSTANCES, PIPE_WAIT,
    };
    use windows::Win32::System::Threading::CreateMutexW;

    /// 转发重试次数 × 间隔（≈2s）：对端可能正在启动，管道还没建出来
    const FORWARD_RETRIES: usize = 25;
    const FORWARD_INTERVAL: Duration = Duration::from_millis(80);
    /// 单条消息上限（只可能是路径；超过即视为异常）
    const MAX_MESSAGE: usize = 32 * 1024;

    fn wide(s: &str) -> Vec<u16> {
        OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
    }

    /// 抢命名互斥量；`true` 表示本进程成为该角色的唯一实例
    ///
    /// 句柄**故意不关闭**：它随进程退出由内核释放，而关掉就等于放弃锁。
    /// （`windows` crate 的 `Free` 只对 `Owned<T>` 生效，裸 `HANDLE` 不会自动 CloseHandle。）
    pub(super) fn claim(name: &str) -> bool {
        let w = wide(name);
        // SAFETY: 纯 FFI；入参是本次调用内有效的宽字符缓冲区
        unsafe {
            SetLastError(WIN32_ERROR(0));
            match CreateMutexW(None, true, PCWSTR::from_raw(w.as_ptr())) {
                Ok(h) => {
                    if GetLastError() == ERROR_ALREADY_EXISTS {
                        let _ = CloseHandle(h);
                        false
                    } else {
                        true
                    }
                }
                // 建锁失败（权限/资源）时按「唯一实例」继续：宁可多开一个窗口，
                // 也不能让右键菜单彻底点不动。
                Err(_) => true,
            }
        }
    }

    /// 只探测某个互斥量是否存在，**不占锁**（创建后立刻关闭，副作用为零）
    pub(super) fn exists(name: &str) -> bool {
        let w = wide(name);
        // SAFETY: 纯 FFI；binitialowner=false，关闭句柄即销毁本次创建的对象
        unsafe {
            SetLastError(WIN32_ERROR(0));
            match CreateMutexW(None, false, PCWSTR::from_raw(w.as_ptr())) {
                Ok(h) => {
                    let existed = GetLastError() == ERROR_ALREADY_EXISTS;
                    let _ = CloseHandle(h);
                    existed
                }
                Err(_) => false,
            }
        }
    }

    /// 把一条消息写给持有该管道的实例；失败由调用方重试
    fn write_once(pipe: &str, payload: &[u8]) -> bool {
        let w = wide(pipe);
        let name = PCWSTR::from_raw(w.as_ptr());
        // SAFETY: 纯 FFI；句柄在本函数内关闭，缓冲区生命周期覆盖调用
        unsafe {
            // 管道还没建出来时这里会失败，忽略——真正的判据是下面的 CreateFileW
            let _ = WaitNamedPipeW(name, 200);
            let h = match CreateFileW(
                name,
                GENERIC_WRITE.0,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL,
                None,
            ) {
                Ok(h) => h,
                Err(_) => return false,
            };
            let mut written = 0u32;
            let ok = WriteFile(h, Some(payload), Some(&mut written), None).is_ok();
            let _ = CloseHandle(h);
            ok
        }
    }

    /// 带重试地转发（对端可能正在启动）；返回是否送达
    pub(super) fn forward(pipe: &str, payload: &[u8]) -> bool {
        for _ in 0..FORWARD_RETRIES {
            if write_once(pipe, payload) {
                return true;
            }
            std::thread::sleep(FORWARD_INTERVAL);
        }
        crate::logger::log_warn(&format!("转发请求到 {pipe} 失败（对端未就绪）"));
        false
    }

    /// 建一个管道实例、等一次连接、读到 EOF；返回消息体
    ///
    /// `None` 表示建管道失败（调用方歇一下再建）。
    pub(super) fn read_pipe(pipe: &str) -> Option<Vec<u8>> {
        let w = wide(pipe);
        let name = PCWSTR::from_raw(w.as_ptr());
        // SAFETY: 纯 FFI；句柄在函数末尾关闭，缓冲区生命周期覆盖调用
        unsafe {
            let h = CreateNamedPipeW(
                name,
                PIPE_ACCESS_INBOUND,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
                PIPE_UNLIMITED_INSTANCES,
                8 * 1024,
                8 * 1024,
                0,
                None,
            );
            if h.is_invalid() {
                return None;
            }
            // 客户端可能已经连上了（ERROR_PIPE_CONNECTED），这里的错误一律忽略：
            // 连上与否都能继续 ReadFile。
            let _ = ConnectNamedPipe(h, None);
            let mut buf: Vec<u8> = Vec::new();
            let mut chunk = [0u8; 4096];
            loop {
                let mut read = 0u32;
                match ReadFile(h, Some(&mut chunk), Some(&mut read), None) {
                    Ok(()) => {
                        // 0 字节 = 对端关闭写端 = 消息结束
                        if read == 0 {
                            break;
                        }
                        buf.extend_from_slice(&chunk[..read as usize]);
                        if buf.len() >= MAX_MESSAGE {
                            break;
                        }
                    }
                    Err(_) => break,
                }
            }
            let _ = DisconnectNamedPipe(h);
            let _ = CloseHandle(h);
            Some(buf)
        }
    }
}

// =====================================================================
// 非 Windows 兜底（本项目的右键菜单是 Windows 专属能力）
// =====================================================================

#[cfg(not(windows))]
mod imp {
    /// 没有命名互斥量就当作「本进程是唯一实例」：多开一个窗口也比点不动强
    pub(super) fn claim(_name: &str) -> bool {
        true
    }

    /// 没有互斥量可探测
    pub(super) fn exists(_name: &str) -> bool {
        false
    }

    /// 没有管道可写：转发一律「未送达」，调用方会退回自己开窗
    pub(super) fn forward(_pipe: &str, _payload: &[u8]) -> bool {
        false
    }

    /// 永远「建管道失败」，监听线程以 150ms 间隔空转，不占 CPU
    pub(super) fn read_pipe(_pipe: &str) -> Option<Vec<u8>> {
        None
    }
}
