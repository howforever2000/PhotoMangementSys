//! 视觉内容识别模块（VCR 客户端，测试功能，独立组件）
//!
//! 职责：启动 Python 微服务（FastAPI + ONNX Runtime，见 `python/server.py`），
//! 将相册目录内图片分批提交 `POST /classify_batch`，把 ImageNet 细类
//! 映射为相册大类（动物/食物/植物/建筑/运动/风景/文档/其他），
//! 并通过 Tauri 事件通道实时上报进度。
//!
//! 解耦原则：
//! - 不依赖 `db` / `thumbnail` / `tone` 模块（图片扩展名列表本地定义）
//! - 微服务为独立 Python 进程，本模块只是 HTTP 客户端 + 生命周期管理
//! - `lib.rs` 仅保留薄命令壳 `classify_album` / `open_image`
//! - 服务不可用 / 模型缺失 → 返回明确错误，不影响其他功能

use std::collections::VecDeque;
use std::io::Read;
use std::path::Path;
use std::path::PathBuf;
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, LazyLock, Mutex};
use std::time::Instant;
use std::time::{Duration, SystemTime};

use serde::{Deserialize, Serialize};
use tauri::{Emitter, Manager};

/// 识别服务基址（本进程内 ensure 成功启动/收养后设置；跨重启经 vcr-instance.json 收养）
static VCR_BASE: Mutex<Option<String>> = Mutex::new(None);

fn current_base() -> Option<String> {
    VCR_BASE.lock().ok().and_then(|g| g.clone())
}
fn set_base(base: String) {
    if let Ok(mut g) = VCR_BASE.lock() {
        *g = Some(base);
    }
}
fn clear_base() {
    if let Ok(mut g) = VCR_BASE.lock() {
        *g = None;
    }
}
/// 兼容既有调用：ensure 成功后必然已设置；未设置返回空串（调用方会先 ensure）
pub(crate) fn vcr_base() -> String {
    current_base().unwrap_or_default()
}

/// 只读查询本系统 VCR 服务 PID（FEAT-178 资源面板）：不拉起、不杀死服务。
/// 优先内存态，其次落盘实例并验明正身（PID 可能被系统回收复用）。
pub(crate) fn current_vcr_pid(app: &tauri::AppHandle) -> Option<u32> {
    if let Some((pid, _port, _fails)) = load_instance(app) {
        if pid_alive(pid) && pid_is_our_service(pid) {
            return Some(pid);
        }
    }
    None
}

/// 冷门段选端口（避开 Windows 临时端口 49152~65535——该段被系统出站连接
/// 随机使用，是此前 bind 10048 的直接原因）；绑定测试通过才返回
fn pick_cold_port() -> u16 {
    for p in 18765..=18865 {
        if let Ok(l) = std::net::TcpListener::bind(("127.0.0.1", p)) {
            drop(l);
            return p;
        }
    }
    0
}

/// 实例落盘文件（跨应用重启收养存活服务 / 清理僵尸）：
/// `{"pid":..,"port":..,"wait_fails":..}`
fn instance_file(app: &tauri::AppHandle) -> Result<PathBuf, String> {
    Ok(app
        .path()
        .app_data_dir()
        .map_err(|e| format!("获取应用数据目录失败: {e}"))?
        .join("vcr-instance.json"))
}

/// 实例记录解析（纯函数，便于单测）：旧记录没有 `wait_fails` → 按 0 处理
fn parse_instance_json(txt: &str) -> Option<(u32, u16, u32)> {
    let v: serde_json::Value = serde_json::from_str(txt).ok()?;
    let pid = v.get("pid")?.as_u64()? as u32;
    let port = v.get("port")?.as_u64()? as u16;
    let fails = v.get("wait_fails").and_then(|x| x.as_u64()).unwrap_or(0) as u32;
    Some((pid, port, fails))
}

/// 写实例记录。
/// `wait_fails`：该实例被「收养等待」判超时的累计次数，用于把「加载慢」与「僵死」分开
/// （见 BUG-2026-0928-001 与 `ADOPT_WAIT_MAX` 的说明）
fn save_instance(app: &tauri::AppHandle, pid: u32, port: u16, wait_fails: u32) {
    if let Ok(f) = instance_file(app) {
        let _ = std::fs::write(
            f,
            format!("{{\"pid\":{pid},\"port\":{port},\"wait_fails\":{wait_fails}}}"),
        );
    }
}
fn load_instance(app: &tauri::AppHandle) -> Option<(u32, u16, u32)> {
    let f = instance_file(app).ok()?;
    let txt = std::fs::read_to_string(f).ok()?;
    parse_instance_json(&txt)
}
fn clear_instance(app: &tauri::AppHandle) {
    if let Ok(f) = instance_file(app) {
        let _ = std::fs::remove_file(f);
    }
}

/// 进程存活检测（Windows tasklist / Unix /proc）
fn pid_alive(pid: u32) -> bool {
    #[cfg(target_os = "windows")]
    {
        // 必须走 proc_cmd：发布版是 GUI 子系统，裸 Command 会弹出控制台窗口
        crate::proc_cmd::command("tasklist")
            .args(["/FI", &format!("PID eq {pid}"), "/NH"])
            .output()
            .map(|o| String::from_utf8_lossy(&o.stdout).contains(&pid.to_string()))
            .unwrap_or(false)
    }
    #[cfg(not(target_os = "windows"))]
    {
        Path::new(&format!("/proc/{pid}")).exists()
    }
}

/// 从 `tasklist /FI "PID eq N" /NH` 的输出里解析映像名（纯函数，便于单测）
///
/// 数据行形如：
/// `QQ.exe                       20240 Console                   13    154,320 K`
/// 无匹配时 Windows 打印 `信息: 没有运行的任务匹配指定标准。`（英文系统为 `INFO: …`），
/// 这类提示行不是数据行，必须排除——否则会把「进程不存在」误读成映像名。
///
/// 仅 Windows 使用（`pid_image_name` 的 `cfg(windows)` 支路 + 同文件单测）。
/// 非 Windows 编译时若不加此门控，会因无调用点而报 `never used` —— 那只是
/// 平台差异，函数本身是活的，故用 cfg 而不是 allow(dead_code) 掩盖。
#[cfg(any(target_os = "windows", test))]
fn parse_tasklist_image(out: &str) -> Option<String> {
    for line in out.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with("信息:") || line.starts_with("INFO:") {
            continue;
        }
        let name = line.split_whitespace().next().unwrap_or("");
        if name.to_ascii_lowercase().ends_with(".exe") {
            return Some(name.to_string());
        }
    }
    None
}

/// 查询 PID 的映像名（Windows tasklist / Unix /proc 的 comm）
pub(crate) fn pid_image_name(pid: u32) -> Option<String> {
    #[cfg(target_os = "windows")]
    {
        let out = crate::proc_cmd::command("tasklist")
            .args(["/FI", &format!("PID eq {pid}"), "/NH"])
            .output()
            .ok()?;
        parse_tasklist_image(&String::from_utf8_lossy(&out.stdout))
    }
    #[cfg(not(target_os = "windows"))]
    {
        std::fs::read_to_string(format!("/proc/{pid}/comm"))
            .ok()
            .map(|s| s.trim().to_string())
    }
}

/// PID 的命令行是否含指定片段（FEAT-153 抽出复用：vcr / ai_studio 判属共用）。
/// 仅开发版 python.exe 判属需要；打包版映像名唯一，不走这里。
pub(crate) fn pid_cmdline_has(pid: u32, needle: &str) -> bool {
    #[cfg(target_os = "windows")]
    {
        let script = format!(
            "$c = (Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}' | Select-Object -ExpandProperty CommandLine); if ($c -like '*{needle}*') {{ 'YES' }} else {{ 'NO' }}"
        );
        crate::proc_cmd::command("powershell")
            .args(["-NoProfile", "-Command", &script])
            .output()
            .map(|o| String::from_utf8_lossy(&o.stdout).contains("YES"))
            .unwrap_or(false)
    }
    #[cfg(not(target_os = "windows"))]
    {
        std::fs::read_to_string(format!("/proc/{pid}/cmdline"))
            .map(|c| c.contains(needle))
            .unwrap_or(false)
    }
}

/// 该 PID 是否真的属于本项目识别服务进程
///
/// **为什么必须单独判**：`pid_alive` 只回答「这个 PID 存不存在」，而 PID 会被系统
/// 回收复用。实例文件里记的 pid 一旦被别的程序占用（实测 20240 → QQ.exe），
/// `pid_alive` 恒为 true，B 段就会判定「进程启动中 → 收养等待（不杀）」，对一个
/// 根本没人监听的端口白等 90s；超时后「实例保留」→ 下一轮又收养同一个假 PID →
/// 服务永远起不来（BUG-2026-0928-001）。所以「存活」之外还要验明正身。
///
/// 判据：打包版映像名是 `vcr-server.exe`（唯一）；开发版是 `python.exe`，
/// 需再校验命令行含 `server.py`（与 `kill_our_orphans` 同一口径）。
fn pid_is_our_service(pid: u32) -> bool {
    #[cfg(target_os = "windows")]
    {
        match pid_image_name(pid) {
            Some(img) if img.eq_ignore_ascii_case("vcr-server.exe") => true,
            Some(img) if img.eq_ignore_ascii_case("python.exe") => {
                // 开发版：映像名不唯一，必须看命令行，避免把用户的其他 python 当成服务
                pid_cmdline_has(pid, "server.py")
            }
            _ => false,
        }
    }
    #[cfg(not(target_os = "windows"))]
    {
        std::fs::read_to_string(format!("/proc/{pid}/cmdline"))
            .map(|c| c.contains("server.py") || c.contains("vcr-server"))
            .unwrap_or(false)
    }
}

/// 结束本项目识别服务进程（PID 明确属于我们，安全）
fn kill_pid(pid: u32) {
    eprintln!("[VCR][ensure] 结束本项目识别服务进程 PID={pid}");
    #[cfg(target_os = "windows")]
    {
        // /T 连子进程一起结束（PyInstaller 运行期若派生子进程不留孤儿）
        let _ = crate::proc_cmd::command("taskkill")
            .args(["/F", "/T", "/PID", &pid.to_string()])
            .output();
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = std::process::Command::new("kill")
            .args(["-9", &pid.to_string()])
            .output();
    }
}

/// 清理本项目遗留的识别服务孤儿（多次启动遗留的 vcr_server.exe /
/// 命令行含 server.py 的 python 实例；不触碰其他 python 程序）
fn kill_our_orphans() {
    eprintln!("[VCR][ensure] 清理本项目遗留识别服务进程…");
    #[cfg(target_os = "windows")]
    {
        let _ = crate::proc_cmd::command("taskkill")
            .args(["/F", "/IM", "vcr-server.exe"])
            .output();
        let script = "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -like '*server.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }";
        let _ = crate::proc_cmd::command("powershell")
            .args(["-NoProfile", "-Command", script])
            .output();
    }
    #[cfg(not(target_os = "windows"))]
    {
        let _ = std::process::Command::new("sh")
            .args(["-c", "pkill -f 'vcr-server' 2>/dev/null; pkill -f 'server.py' 2>/dev/null; true"])
            .output();
    }
}

/// 优雅停机：向 127.0.0.1:port POST /shutdown（裸 TCP 写 HTTP，不引依赖）。
/// vcr 与 ai_studio 两服务均有该端点（python/server.py:141、ai_studio/server.py:34）。
pub(crate) fn graceful_shutdown(port: u16) {
    use std::io::{Read, Write};
    let Ok(mut s) = std::net::TcpStream::connect(("127.0.0.1", port)) else {
        return;
    };
    let _ = s.set_read_timeout(Some(Duration::from_millis(500)));
    let _ = s.set_write_timeout(Some(Duration::from_millis(500)));
    let _ = s.write_all(
        b"POST /shutdown HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
    );
    let mut buf = [0u8; 128];
    let _ = s.read(&mut buf);
}

/// 应用退出时的识别服务清理（FEAT-153，由 lib.rs 的 RunEvent::Exit 调用）。
///
/// 此前应用没有任何退出钩子，点叉后 vcr-server / python server.py 残留后台。
/// 次序：优雅 /shutdown（留它收尾）→ 短暂等待自退 → 验明正身后 taskkill /T /F
/// （PID 复用防护）→ 孤儿口径兜底清场（仅 vcr-server.exe / 命令行含 server.py
/// 的 python，不触碰用户自己的其他 Python 程序）。
pub fn shutdown_on_exit(app: &tauri::AppHandle) {
    if let Some((pid, port, _)) = load_instance(app) {
        graceful_shutdown(port);
        // 给服务最多 1s 自行退出（/shutdown 是优雅路径）
        for _ in 0..10 {
            if !pid_alive(pid) {
                break;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        if pid_alive(pid) && pid_is_our_service(pid) {
            kill_pid(pid);
        }
        clear_instance(app);
    }
    // 兜底：覆盖「实例文件丢失 / 收养的外部遗留实例」
    kill_our_orphans();
}

/// 资源面板「运行态停止」识别服务（FEAT-179）：在退出钩子基础上补清内存态 base。
/// 复用 shutdown_on_exit 的「优雅关 → 验身强杀 → 清实例」流程，再清 VCR_BASE，
/// 保证下次 ensure 不复用已死 base，可干净重新拉起。
pub fn stop_for_monitor(app: &tauri::AppHandle) {
    shutdown_on_exit(app);
    clear_base();
}

/// 资源面板「运行态启动」识别服务（FEAT-179）：自建 client 走标准 ensure 流程。
pub async fn start_for_monitor(app: &tauri::AppHandle) -> Result<(), String> {
    let client = http_client().await?;
    ensure_service_ready(&client, app, true).await
}
/// 服务就绪等待上限（FEAT-051 后需加载 l/m 全通道模型，DML 首次初始化较慢）
const READY_TIMEOUT: Duration = Duration::from_secs(90);

/// 同一实例允许「收养等待超时」的次数上限（BUG-2026-0928-001）
///
/// 「进程存活但端口不通」有两种截然不同的成因，不能一视同仁：
/// - **加载中**：Python 先起进程、加载完模型才 listen，属于正常态 → 必须留着等；
/// - **僵死**：进程卡在 import / 模型加载死锁，永远等不到 → 必须杀掉重来。
///
/// 两者在单次探测上无法区分，只能靠「累计等待时长」推断。取 3 次 × 90s ≈ 4.5 分钟
/// 作为分界：远超本机大模型冷加载耗时（实测数十秒量级），不会误杀正在加载的进程，
/// 又能给「实例保留」这条路径一个有穷的出口——否则一个僵死实例会被无限期收养，
/// ensure 永远走不到 C 段冷启动。
const ADOPT_WAIT_MAX: u32 = 3;
/// FEAT-051：要求的服务 API 版本（GPU 开关 + 模型切换能力）；
/// 探测到运行中服务版本过旧时自动 POST /shutdown 重启到新版本
/// FEAT-051：API 版本。宿主检测到运行中服务版本过旧时自动重启到新版。
/// v3（FEAT-053）：/benchmark 端点 + /gpu /models /health 新增会话实测字段。
/// v4（FEAT-SEM）：语义搜索 —— /embed_text /embed_batch /health.clip_ready。
/// v5（语义分类）：分类模型/场景/专家通道下线；语义模型档位切换；新增 /embed_text_batch。
/// v6：CPU 线程数可调（/threads）+ 测速可临时指定线程数（/benchmark）。
///     （FEAT-138 已删掉 /benchmark_sweep —— 那个 6 分钟的扫档测的是 CLIP 单跑曲线，
///     却让人拿它去定**全局**线程数；实测这个旋钮对并发扫描无稳定影响）
/// v7（BUG-2026-1001-016）：/face/warmup 人脸通道预检（模型缺失要吵起来，不能静默降级）+ /persons/emb_model /persons/rebuild。
/// v8：人脸模型档位可切换（/face/tiers、/face/tier，选择持久化在 current_face.json）。
///     —— 每次新增端点都必须抬这个版本号：否则宿主不会重启旧服务进程，前端只会看到
///     “清单加载失败/端点不存在”，排查起来白费半小时（本次实测踩到）。
/// v9：人脸质量闸门（几何/尺寸/清晰度 + 边缘质量只准并入不准新建）。
///     —— **行为变更也要抬**：模型与端点都没变，但不重启服务就还是旧行为。
/// v14：FEAT-237 废片质量指标随 /classify_batch 回传（person_partial /
///     eyes_closed_ratio / face_blur_avg）+ 可选闭眼小模型。
const VCR_API_VERSION: u64 = 14;
/// FEAT-051：ensure 单飞锁 —— 并发命令共享一次「探测/重启/启动」流程，
/// 邓免多进程同时拚 8765 端口（winerror 10048）
static ENSURE_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

/// 过期组件登记（OldVersion 收敛保护）：冷启动拉起的服务探测后仍是旧版本，
/// 说明组件文件本身过期（重拉的永远是同一份 exe，重启进程无济于事）。
/// 记录「组件路径 + mtime」，后续 ensure 直接报错，杜绝「杀→拉→杀」资源风暴
/// （曾致十几个 vcr-server.exe 连环生灭 + 设置面板卡死）；组件被重新打包
/// （mtime 变化）后自动解除登记。
static STALE_COMPONENT: Mutex<Option<(PathBuf, SystemTime)>> = Mutex::new(None);

fn stale_component_record() -> Option<(PathBuf, SystemTime)> {
    STALE_COMPONENT.lock().ok().and_then(|g| g.clone())
}
fn set_stale_component(path: PathBuf) {
    let mtime = std::fs::metadata(&path).and_then(|m| m.modified()).ok();
    if let (Some(m), Ok(mut g)) = (mtime, STALE_COMPONENT.lock()) {
        *g = Some((path, m));
    }
}
fn clear_stale_component() {
    if let Ok(mut g) = STALE_COMPONENT.lock() {
        *g = None;
    }
}
/// 当前 spawn 目标身份（与 spawn_server 的选择一致：打包 exe 优先，否则 python/server.py）
fn spawn_target_path(app: &tauri::AppHandle) -> PathBuf {
    app.path()
        .resource_dir()
        .ok()
        .map(|r| r.join("vcr").join("vcr-server.exe"))
        .filter(|p| p.is_file())
        .unwrap_or_else(|| project_python_dir().join("server.py"))
}
fn stale_component_err(path: &Path) -> String {
    format!(
        "识别服务组件版本过旧（{}），重启进程无法自愈。请重新打包：\
         powershell -ExecutionPolicy Bypass -File python/build_vcr_exe.ps1，\
         并将 python/dist/vcr-server.exe 同步到 src-tauri/target 对应目录后重启应用；\
         开发环境可直接删除 target/debug/vcr/ 与 target/release/vcr/ 下的 \
         vcr-server.exe，改用 python/server.py 运行当前代码",
        path.display()
    )
}

/// 健康探测结果
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum HealthProbe {
    /// 新版本服务已就绪
    Ready,
    /// 服务存活但是旧版本（缺 GPU/模型端点）→ 需重启
    OldVersion,
    /// 服务可连接但尚未就绪（正在加载模型）→ 等待，不打断
    Loading,
    /// 端口不可达（无进程 / 连接拒绝）→ 可安全拉起新进程
    NotReachable,
}

impl HealthProbe {
    fn label(self) -> &'static str {
        match self {
            HealthProbe::Ready => "Ready",
            HealthProbe::OldVersion => "OldVersion",
            HealthProbe::Loading => "Loading",
            HealthProbe::NotReachable => "NotReachable",
        }
    }
}

/// 性能设置链路统一日志前缀（便于 `grep '\[PERF\]'` 只看性能面板相关）
pub fn perf_log(msg: &str) {
    crate::logger::log_info(&format!("[PERF] {msg}"));
}

/// 把 /health 响应压成一行诊断摘要（日志用）：
/// `ok=true api=6 det=true face=false ocr=true clip=false err={...}`。
/// 面板「一直转圈」时这一行直接给出「为何 ok=false」——即宿主等待的真实原因。
fn health_digest(v: &serde_json::Value) -> String {
    let b = |k: &str| v.get(k).and_then(|x| x.as_bool()).unwrap_or(false);
    let mut s = format!(
        "ok={} api={} det={} face={} ocr={} clip={}",
        b("ok"),
        v.get("api_version").and_then(|x| x.as_u64()).unwrap_or(0),
        b("det_ready"),
        b("face_ready"),
        b("ocr_ready"),
        b("clip_ready"),
    );
    if let Some(errs) = v.get("load_errors").and_then(|x| x.as_object()) {
        if !errs.is_empty() {
            let list: Vec<String> = errs
                .iter()
                .map(|(k, e)| format!("{k}={}", e.as_str().unwrap_or("?")))
                .collect();
            s.push_str(&format!(" load_errors=[{}]", list.join("; ")));
        }
    }
    s
}

/// 探测 /health，同时返回诊断摘要（摘要为空串 = 端口不可达/无法解析，无信息可记）
async fn probe_base(client: &reqwest::Client, base: &str) -> (HealthProbe, String) {
    let resp = match client
        .get(format!("{base}/health"))
        .timeout(Duration::from_secs(2))
        .send()
        .await
    {
        Ok(r) => r,
        Err(_) => return (HealthProbe::NotReachable, String::new()), // 连接拒绝/超时 → 端口可拉起
    };
    let v = match resp.json::<serde_json::Value>().await {
        Ok(v) => v,
        Err(_) => return (HealthProbe::Loading, String::new()), // 可连接但解析失败 → 视为加载中
    };
    let digest = health_digest(&v);
    let ok = v.get("ok").and_then(|x| x.as_bool()) == Some(true);
    if ok {
        let ver = v.get("api_version").and_then(|x| x.as_u64()).unwrap_or(1);
        if ver >= VCR_API_VERSION {
            (HealthProbe::Ready, digest)
        } else {
            (HealthProbe::OldVersion, digest)
        }
    } else {
        // ok=false = 服务可达但模型未就绪（正在加载）→ 等待，不打断
        (HealthProbe::Loading, digest)
    }
}

/// Top3 单项
#[derive(Debug, Clone, Serialize)]
pub struct VisionTopItem {
    /// 相册大类
    pub category: String,
    /// 最具体的 ImageNet 细类名
    pub label: String,
    /// 大类置信度（0~1）
    pub confidence: f64,
}

/// 单张图片的识别结果
#[derive(Debug, Clone, Serialize)]
pub struct VisionResult {
    /// 文件名（不含路径）
    pub file_name: String,
    /// 完整路径（前端 tooltip / 打开图片用）
    pub path: String,
    /// 相册大类
    pub category: String,
    /// 子类（动物→狗/猫/鸟等）
    pub sub_category: String,
    /// 最具体的 ImageNet 细类名（如 "golden retriever"）
    pub label: String,
    /// 大类置信度（0~1）
    pub confidence: f64,
    /// Top3 候选（大类 + 细类 + 置信度）
    pub top3: Vec<VisionTopItem>,
    /// 同人标号（如 ["P001","P003"]）
    pub person_ids: Vec<String>,
    /// 检测到的人数
    pub person_count: usize,
    /// FEAT-237：人物框贴画面边缘（半截人物）。Python 侧按最大 det 框判定
    pub person_partial: bool,
    /// FEAT-237：闭眼脸占比（0~1）；< 0 = 未测（无人脸 / 闭眼模型缺失）
    pub eyes_closed_ratio: f64,
    /// FEAT-237：检出人脸的平均清晰度（对齐 112 Laplacian 方差）；< 0 = 未测
    pub face_blur_avg: f64,
    /// 推理耗时（毫秒）
    pub elapsed_ms: f64,
    /// 单张失败原因（如无法读取图片）
    pub error: Option<String>,
}

/// 批量识别进度事件载荷（前端进度条）
#[derive(Debug, Clone, Serialize)]
pub struct ClassifyProgress {
    /// 已处理图片数
    pub current: usize,
    /// 图片总数
    pub total: usize,
    /// 成功数
    pub done: usize,
    /// 失败数
    pub failed: usize,
}

/// 识别相册目录内所有图片的内容（递归子目录，跳过隐藏文件/目录）
///
/// 流程：收集图片路径 → 确保微服务就绪 → 按 `batch_size` 分批 /classify_batch →
/// 每批 emit `classify-progress` 事件 → 汇总返回。
pub async fn classify_album(
    dir: &str,
    batch_size: usize,
    app: &tauri::AppHandle,
    cancel: Option<Arc<AtomicBool>>,
    user_id: i64,
) -> Result<Vec<VisionResult>, String> {
    let photos = collect_images(dir)?;
    classify_paths(&photos, batch_size, app, cancel, user_id).await
}

/// 对显式路径列表批量识别（FEAT-SEM：供增量扫描跳过已入库照片后传入）
///
/// `user_id`：本轮扫描的账号。Python 侧用它把人脸落库限制在该账号的人物库里
/// （BUG-2026-1212-001 人物账号隔离）——漏传 = 往别人的脸库里写脸。
pub async fn classify_paths(
    paths: &[String],
    batch_size: usize,
    app: &tauri::AppHandle,
    cancel: Option<Arc<AtomicBool>>,
    user_id: i64,
) -> Result<Vec<VisionResult>, String> {
    let client = build_client()?;
    prepare_for_batches(&client, app, true, user_id).await?;;
    classify_paths_prepared(&client, paths, batch_size, app, cancel, user_id).await
}

/// 建 HTTP 客户端（与 `classify_paths` 同参数，给「预检一次 + 跑多批」的调用方用）
pub(crate) fn build_client() -> Result<reqwest::Client, String> {
    reqwest::Client::builder()
        .timeout(Duration::from_secs(30))
        .build()
        .map_err(|e| format!("创建 HTTP 客户端失败: {e}"))
}

/// 整轮预检：服务就绪 + 人脸通道就绪（含人物库模型口径）
///
/// 为什么要把 ensure 从「每批一次」提到「整轮一次」：`ensure_service_ready` 内含
/// `/health` 探测，`ensure_face_channel_ready` 至少要一次 `/face/warmup` 往返，
/// 冷加载时日志实测 1.1~1.3s。若调用方按几十张一批循环（废片补测就是这样），
/// 这个开销会被乘上几百倍 —— 真正跑模型的轮次里，预检必须只做一次。
pub(crate) async fn prepare_for_batches(
    client: &reqwest::Client,
    app: &tauri::AppHandle,
    wait_models: bool,
    user_id: i64,
) -> Result<(), String> {
    ensure_service_ready(client, app, wait_models).await?;
    ensure_face_channel_ready(client, user_id).await
}

/// 已预检过的批量识别：**不再做 ensure**，其余行为与 `classify_paths` 完全一致
/// （同样的 8 张一批、同样的 `classify-progress` 事件、同样的批间取消检查）
/// FEAT-237d：废片人脸腿的瘦身接口返回（只含质量指标）。
#[derive(Debug, Clone, Deserialize, Default)]
pub struct JunkFaceMetric {
    pub path: String,
    /// 闭眼脸占比；< 0 = 未测（无人脸 / 闭眼模型缺失）
    #[serde(default)]
    pub eyes_closed_ratio: f64,
    /// 人脸平均清晰度（对齐 112 Laplacian）；< 0 = 未测
    #[serde(default)]
    pub face_blur_avg: f64,
    /// 主体人物框贴边（半截人物）；None = 本轮没算（不缺这个指标）
    #[serde(default)]
    pub person_partial: Option<bool>,
    /// 检出的脸数（0 = 没人脸可判）
    #[serde(default)]
    pub faces: usize,
    /// 单张总耗时（毫秒，Python 侧回传；慢张日志用）
    #[serde(default)]
    pub elapsed_ms: f64,
}

/// 废片人脸腿：调 `/junk_face_metrics`（不跑 ArcFace / 人物库 / OCR / 仲裁）
///
/// 与 `classify_paths_prepared` 的差别只有两处：端点和返回字段。
/// 错误处理守同一条纪律（BUG-2026-1204-002）：先看状态码再解析，非 2xx 把
/// 服务端响应体片段抖出来。
pub(crate) async fn junk_face_metrics(
    client: &reqwest::Client,
    paths: &[String],
    batch_size: usize,
    need_partial: bool,
    need_eyes: bool,
    need_blur: bool,
    cancel: Option<Arc<AtomicBool>>,
) -> Result<Vec<JunkFaceMetric>, String> {
    if paths.is_empty() {
        return Ok(Vec::new());
    }
    let batch = batch_size.max(1);
    let mut out: Vec<JunkFaceMetric> = Vec::with_capacity(paths.len());
    for chunk in paths.chunks(batch) {
        if cancel
            .as_ref()
            .map(|c| c.load(Ordering::SeqCst))
            .unwrap_or(false)
        {
            break;
        }
        let raw = client
            .post(format!("{}/junk_face_metrics", vcr_base()))
            .json(&serde_json::json!({
                "paths": chunk,
                "need_partial": need_partial,
                "need_eyes": need_eyes,
                "need_blur": need_blur,
            }))
            .send()
            .await
            .map_err(|e| format!("调用识别服务失败: {e}"))?;
        let status = raw.status();
        let body = raw
            .text()
            .await
            .map_err(|e| format!("读取识别服务响应失败: {e}"))?;
        if !status.is_success() {
            let snip: String = body.chars().take(300).collect();
            return Err(format!(
                "人脸指标服务返回 HTTP {}（{} 张那批）：{}",
                status.as_u16(),
                chunk.len(),
                snip.trim()
            ));
        }
        let resp: serde_json::Value = serde_json::from_str(&body).map_err(|e| {
            format!(
                "解析人脸指标失败: {e}（响应前 200 字：{}）",
                body.chars().take(200).collect::<String>()
            )
        })?;
        if let Some(items) = resp.get("results").and_then(|v| v.as_array()) {
            for item in items {
                out.push(serde_json::from_value(item.clone()).unwrap_or_default());
            }
        }
    }
    Ok(out)
}

pub(crate) async fn classify_paths_prepared(
    client: &reqwest::Client,
    paths: &[String],
    batch_size: usize,
    app: &tauri::AppHandle,
    cancel: Option<Arc<AtomicBool>>,
    user_id: i64,
) -> Result<Vec<VisionResult>, String> {
    let photos = paths.to_vec();
    if photos.is_empty() {
        return Ok(Vec::new());
    }

    let batch = batch_size.max(1);
    let mut results: Vec<VisionResult> = Vec::with_capacity(photos.len());
    let mut done = 0usize;
    let mut failed = 0usize;
    // 批次级耗时记账（纯记账：失败只影响日志，不影响识别结果）
    let mut bt = crate::scan_timing::BatchTiming::new("classify");

    for chunk in photos.chunks(batch) {
        // 收到停止请求 → 提前结束，保留已识别部分
        if cancel
            .as_ref()
            .map(|c| c.load(Ordering::SeqCst))
            .unwrap_or(false)
        {
            break;
        }
        let t_chunk = std::time::Instant::now();
        let raw = client
            .post(format!("{}/classify_batch", vcr_base()))
            .json(&serde_json::json!({ "paths": chunk, "user_id": user_id }))
            .send()
            .await
            .map_err(|e| format!("调用识别服务失败: {e}"))?;
        // BUG-2026-1204-002：非 2xx 必须把**状态码 + 响应体片段**抖出来。
        // 旧写法直接 `.json()`，服务端一个 500（纯文本 "Internal Server Error"）
        // 只会变成「解析识别结果失败: error decoding response body」——
        // 看起来像网络故障，实际是 Python 侧抛异常，把排查方向带偏了一整天。
        let status = raw.status();
        let body = raw
            .text()
            .await
            .map_err(|e| format!("读取识别服务响应失败: {e}"))?;
        if !status.is_success() {
            let snip: String = body.chars().take(300).collect();
            return Err(format!(
                "识别服务返回 HTTP {}（{} 张那批）：{}",
                status.as_u16(),
                chunk.len(),
                snip.trim()
            ));
        }
        let resp: serde_json::Value = serde_json::from_str(&body)
            .map_err(|e| format!("解析识别结果失败: {e}（响应前 200 字：{}）", body.chars().take(200).collect::<String>()))?;
        let idx = bt.push(chunk.len(), t_chunk.elapsed().as_secs_f64() * 1000.0);
        // 批数过多时只打首末 + 采样批（细腻度与刷屏的折中，见 should_log 注释）
        if bt.should_log(idx) {
            crate::logger::log_info(&crate::scan_timing::render_batch_line(
                bt.label(), idx, photos.len().div_ceil(batch), chunk.len(),
                bt.spans_last_ms().unwrap_or(0.0),
            ));
        }

        if let Some(items) = resp.get("results").and_then(|v| v.as_array()) {
            for item in items {
                results.push(parse_item(item));
                if item.get("error").is_some() {
                    failed += 1;
                } else {
                    done += 1;
                }
            }
        }

        // 上报进度
        let _ = app.emit(
            "classify-progress",
            ClassifyProgress {
                current: results.len().min(photos.len()),
                total: photos.len(),
                done,
                failed,
            },
        );
    }

    // 批次汇总：一行看清「批间是否抖动」（批最快/最慢差距大 ⇒ 服务端或 IO 不稳）
    crate::logger::log_info(&crate::scan_timing::render_batch_summary(
        bt.label(), &bt.summarize(),
    ));

    Ok(results)
}

/// 收集目录内全部图片路径（与 photo_scan/tone 一致的遍历规则）
pub fn collect_images(dir: &str) -> Result<Vec<String>, String> {
    Ok(walk_image_paths(dir)?
        .into_iter()
        .map(|p| p.to_string_lossy().into_owned())
        .collect())
}

/// 唯一的目录遍历入口（T10）：一次 `walkdir` 产出全部图片路径，供各分支复用。
///
/// 背景：`scan_album_combined` 里 AI 识别（本模块）、影调（`tone.rs`）、EXIF
/// （`photo_scan.rs`）以及语义向量分支各自独立遍历同一目录 —— 同一棵目录树被走了
/// 4 遍。在机械盘 / 网络盘上，每次遍历都是一串随机 IO，重复遍历是纯粹的浪费。
///
/// 遍历规则必须与历史各分支保持一致（否则某分支会「看不到」某些图）：
/// - 递归子目录；
/// - 跳过隐藏文件与隐藏目录（`filter_entry` 只看文件名首字符）；
/// - 只收 `IMAGE_EXTS` 白名单扩展名（大小写不敏感）；
/// - 结果**已排序**（历史各分支都会 sort，提前排好可省多次排序）。
///
/// 调用方拿到 `Vec<PathBuf>` 后各自 `filter` 出关心的子集即可；只要不修改遍历规则，
/// 返回值与各自单独调用 `collect_images` / `tone.rs` / `photo_scan.rs` 完全等价。
pub fn walk_image_paths(dir: &str) -> Result<Vec<std::path::PathBuf>, String> {
    let root = Path::new(dir);
    if !root.is_dir() {
        return Err(format!("路径不存在或不是文件夹: {dir}"));
    }
    let mut photos: Vec<std::path::PathBuf> = Vec::new();
    for entry in walkdir::WalkDir::new(root)
        .follow_links(false)
        .into_iter()
        .filter_entry(|e| !e.file_name().to_string_lossy().starts_with('.'))
    {
        let Ok(e) = entry else { continue };
        if !crate::thumbnail::entry_is_file(&e) {
            continue;
        }
        let path = e.into_path();
        // FEAT-305：用户关掉「导入 RAW」时，遍历层直接不产出 RAW —— 这里是所有
        // 相册扫描（EXIF / 影调 / 内容 / AI）的共同入口，拦在这里才不会出现
        // 「扫描页不导入、分组工具却导入了」的口径漂移。
        if crate::app_prefs::skip_raw(&path) {
            continue;
        }
        // 只要「能按单帧解码」的图片（静态图 + 动图）：视频丢给 EXIF / 影调 / AI
        // 三条腿只会解码失败并静默跳过落库，见 media_kind 模块文档。
        if crate::media_kind::is_decodable_image(&path) {
            photos.push(path);
        }
    }
    photos.sort();
    Ok(photos)
}

/// FEAT-D：单张图片识别（不依赖相册目录扫描）
///
/// 为「ensure_photo_scanned」专用：
/// - 走 /classify_batch 但只传 1 个 path（仍受服务是否就绪控制）
/// - 复用 parse_item 避免重复代码
/// - 失败 / 服务不可用时返回 error 项（不是抛错），让上层仍能落库
pub async fn classify_single(
    path: &str,
    app: &tauri::AppHandle,
    user_id: i64,
) -> Result<VisionResult, String> {
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(30))
        .build()
        .map_err(|e| format!("创建 HTTP 客户端失败: {e}"))?;
    ensure_service_ready(&client, app, true).await?;
    ensure_face_channel_ready(&client, user_id).await?;
    let resp: serde_json::Value = client
        .post(format!("{}/classify_batch", vcr_base()))
        .json(&serde_json::json!({ "paths": [path], "user_id": user_id }))
        .send()
        .await
        .map_err(|e| format!("调用识别服务失败: {e}"))?
        .json()
        .await
        .map_err(|e| format!("解析识别结果失败: {e}（该图重试仍失败时请查服务端日志）"))?;
    if let Some(items) = resp.get("results").and_then(|v| v.as_array()) {
        if let Some(item) = items.first() {
            return Ok(parse_item(item));
        }
    }
    // 服务返回结构异常：返回 error 项而不是抛错
    Ok(VisionResult {
        file_name: Path::new(path)
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default(),
        path: path.to_string(),
        category: String::new(),
        sub_category: String::new(),
        label: String::new(),
        confidence: 0.0,
        top3: Vec::new(),
        person_ids: Vec::new(),
        person_count: 0,
        person_partial: false,
        eyes_closed_ratio: -1.0,
        face_blur_avg: -1.0,
        elapsed_ms: 0.0,
        error: Some("服务未返回结果".into()),
    })
}

/// 人脸通道预检（扫描前）：模型文件就位 + 能真正加载 + 向量库模型口径一致。
///
/// 为什么必须“吵”：人脸通道的异常是**静默降级**语义（face_hits=[]），模型缺失时
/// 扫描会一路“成功”但一张脸都不登记——用户现场看到的就是「扫完 0 位人物」（BUG-2026-1001-016）。
/// 本函数把两类静默失败提前变成显式报错：
///   ① 模型文件缺失/加载失败 → POST /face/warmup 主动触发惰性加载，必要时轮询等待
///   ② 登记向量与新模型不可比 → GET /persons/emb_model（换模型必须重建人物库）
///
/// `user_id`：本次扫描的账号。模型口径按账号判定（每个账号可能处在不同向量
/// 空间：一个重建过、一个没重建），因此预检必须带账号。
pub(crate) async fn ensure_face_channel_ready(
    client: &reqwest::Client,
    user_id: i64,
) -> Result<(), String> {
    // ① 触发人脸通道加载并轮询到就绪（r50 冷加载数秒，给 60s 上限）
    let t0 = std::time::Instant::now();
    let deadline = t0 + Duration::from_secs(60);
    loop {
        let v: serde_json::Value = client
            .post(format!("{}/face/warmup", vcr_base()))
            .send()
            .await
            .map_err(|e| format!("人脸通道预检失败: {e}"))?
            .json()
            .await
            .map_err(|e| format!("人脸通道预检解析失败: {e}"))?;
        if v.get("ready").and_then(|x| x.as_bool()).unwrap_or(false) {
            crate::logger::log_info(&format!(
                "[face] 通道预检通过：active={} 耗时 {}ms",
                v.get("active").and_then(|x| x.as_str()).unwrap_or("?"),
                t0.elapsed().as_millis()
            ));
            break;
        }
        let missing: Vec<String> = v
            .get("missing")
            .and_then(|x| x.as_array())
            .map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
            .unwrap_or_default();
        let dir = v.get("model_dir").and_then(|x| x.as_str()).unwrap_or("?");
        let reason = if !missing.is_empty() {
            format!("缺少模型文件 {}（模型目录 {}）", missing.join("、"), dir)
        } else {
            v.get("load_errors")
                .map(|e| e.to_string())
                .unwrap_or_else(|| "原因未知".into())
        };
        if std::time::Instant::now() > deadline {
            let msg = format!("人脸识别通道不可用：{reason}。请确认模型文件已就位后重试。");
            crate::logger::log_info(&format!("[face] 扫描被拦截：{msg}"));
            return Err(msg);
        }
        crate::logger::log_info(&format!("[face] 人脸通道等待中… {} | {reason}", t0.elapsed().as_millis()));
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    // ② 向量库模型口径一致（旧质心与新嵌入不可比，混聚 = 静默错挂）
    let info: serde_json::Value = client
        .get(format!("{}/persons/emb_model", vcr_base()))
        .query(&[("user_id", user_id)])
        .send()
        .await
        .map_err(|e| format!("人物库模型预检失败: {e}"))?
        .json()
        .await
        .map_err(|e| format!("人物库模型预检解析失败: {e}"))?;
    let registered = info.get("registered").and_then(|v| v.as_str()).unwrap_or("");
    let active = info.get("active").and_then(|v| v.as_str()).unwrap_or("");
    let persons = info.get("persons").and_then(|v| v.as_i64()).unwrap_or(0);
    if persons > 0 && !registered.is_empty() && registered != active {
        let msg = format!(
            "人脸识别模型已更换（{registered} → {active}），旧人物库的向量与新模型不可比。\
             请在「智慧相册 → 人物」页点「重建人物库」，再重新扫描各相册。"
        );
        crate::logger::log_info(&format!("[face] 扫描被拦截：{msg}"));
        return Err(msg);
    }
    crate::logger::log_info(&format!(
        "[face] 模型预检通过：registered={} active={} persons={persons}",
        if registered.is_empty() { "<空>" } else { registered },
        active
    ));
    Ok(())
}


/// 确保视觉识别微服务已就绪；未运行则启动并轮询 /health
///
/// 启动优先级：
///   1. 打包版：`resource_dir/vcr/vcr-server.exe`（PyInstaller 单文件，随 MSI 内置）
///   2. 开发版：`python/server.py`（需 `pip install -r python/requirements.txt` 并在 PATH 中）
///
/// 打包版通过环境变量把「模型目录」指向随安装包内置的资源目录（只读）、
/// 把「数据目录」指向 app_data_dir（可写，避免写入 Program Files）。
pub(crate) async fn ensure_service_ready(
    client: &reqwest::Client,
    app: &tauri::AppHandle,
    wait_models: bool,
) -> Result<(), String> {
    // 单飞：并发命令共享一次「探测/收养/重启/启动」，避免多进程抽数据库与端口
    perf_log(&format!("ensure 请求 | wait_models={wait_models}"));
    let t_enter = Instant::now();
    let _guard = ENSURE_LOCK.lock().await;
    perf_log(&format!(
        "ensure 获得单飞锁 | 排队等待 {}ms",
        t_enter.elapsed().as_millis()
    ));
    let t0 = Instant::now();

    // 0. 过期组件收敛保护：上次冷启动已确认组件文件过期 → 直接报错，
    //    不再「杀→拉→杀」空转（组件重新打包后 mtime 变化自动解除）
    if let Some((path, mtime)) = stale_component_record() {
        let cur = std::fs::metadata(&path).and_then(|m| m.modified()).ok();
        if cur == Some(mtime) {
            perf_log(&format!(
                "ensure 拒绝：组件过期登记未解除 path={}",
                path.display()
            ));
            return Err(stale_component_err(&path));
        }
        clear_stale_component();
    }

    let inst = load_instance(app);

    // A. 本进程已启动/收养过的实例
    if let Some(base) = current_base() {
        let (probe, digest) = probe_base(client, &base).await;
        perf_log(&format!(
            "ensure A段 进程内base={base} → {} | {digest}",
            probe.label()
        ));
        match probe {
            HealthProbe::Ready => {
                perf_log(&format!("ensure 完成（A段直接命中）| 耗时 {}ms", t0.elapsed().as_millis()));
                return Ok(());
            }
            HealthProbe::Loading => {
                wait_service(client, &base, wait_models).await?;
                perf_log(&format!(
                    "ensure 完成（A段等待就绪）| base={base} wait_models={wait_models} 耗时 {}ms",
                    t0.elapsed().as_millis()
                ));
                return Ok(());
            }
            // OldVersion / NotReachable → 统一落到 B 段按实例记录处理
            //（旧版本重启 / 收养等待或清场），杀进程逻辑只保留一处，避免分叉
            _ => {
                perf_log("ensure A段 缓存 base 不可用 → 清除缓存，转 B 段实例记录判定");
                clear_base();
            }
        }
    }

    // B. 实例记录（本进程或上次运行遗留）
    if let Some((pid, port, wait_fails)) = inst {
        let base = format!("http://127.0.0.1:{port}");
        let (probe, digest) = probe_base(client, &base).await;
        perf_log(&format!(
            "ensure B段 实例 pid={pid} port={port} → {} | {digest}",
            probe.label()
        ));
        match probe {
            HealthProbe::Ready => {
                set_base(base);
                perf_log(&format!("ensure 完成（B段收养就绪实例）| 耗时 {}ms", t0.elapsed().as_millis()));
                return Ok(());
            }
            HealthProbe::Loading => {
                wait_service(client, &base, wait_models).await?;
                set_base(base);
                perf_log(&format!(
                    "ensure 完成（B段等待就绪）| wait_models={wait_models} 耗时 {}ms",
                    t0.elapsed().as_millis()
                ));
                return Ok(());
            }
            HealthProbe::OldVersion => {
                // 旧版本服务：请其自退并兜底强杀，再冷启动到新版本
                perf_log(&format!("ensure B段 实例为旧版本 → 请求自退并强杀 pid={pid}"));
                let _ = client
                    .post(format!("{base}/shutdown"))
                    .timeout(Duration::from_secs(2))
                    .send()
                    .await;
                tokio::time::sleep(Duration::from_millis(800)).await;
                if pid_alive(pid) {
                    kill_pid(pid);
                }
                clear_instance(app);
            }
            HealthProbe::NotReachable => {
                // 端口不可达 ≠ 可杀：Python 服务先起进程、加载完模型才监听端口，
                // 「进程存活但端口未监听」是正常的启动中状态 → 保留并等待就绪
                //（与 C 段超时策略一致）。旧版在此直接 kill 存活进程，C 段保留的
                // 加载进程被下一轮 ensure 误杀重启 → 「杀→重拉→再杀」死循环
                //（PID 连环变化 + ConnectionResetError 10054 刷屏）。
                //
                // BUG-2026-0928-001：上述推理隐含「存活的 PID 就是我们的服务进程」
                // 这个前提，而 PID 会被系统回收复用。实例里记的 pid 若已被别的程序
                // 占用（实测 20240 → QQ.exe），pid_alive 恒为 true，于是既不杀也不
                // 冷启动，对一个无人监听的端口白等 90s，超时后「实例保留」→ 下一轮
                // 又收养同一个假 PID → 服务永远起不来。故先验明正身再决定收养与否。
                let alive = pid_alive(pid);
                let ours = alive && pid_is_our_service(pid);
                perf_log(&format!(
                    "ensure B段 端口不可达 pid={pid} 进程存活={alive} 属于本服务={ours} → {}",
                    if !alive {
                        "清场后冷启动"
                    } else if ours {
                        "收养等待（不杀）"
                    } else {
                        "PID 已被复用，清场后冷启动"
                    }
                ));
                if alive && !ours {
                    // 该 PID 上的进程与我们无关（多半是系统把它回收给了别的程序）：
                    // 保留记录只会让以后每一轮都白等，直接清掉走冷启动。
                    // 注意绝不 kill 这个 pid —— 它现在属于别人的进程。
                    let img = pid_image_name(pid).unwrap_or_else(|| "<未知进程>".into());
                    perf_log(&format!(
                        "ensure B段 实例记录失效：pid={pid} 现为 {img}（非本项目识别服务），仅清除记录不杀进程"
                    ));
                    clear_instance(app);
                } else if alive {
                    match wait_service(client, &base, wait_models).await {
                        Ok(()) => {
                            set_base(base);
                            // 已就绪，重置累计失败计数
                            save_instance(app, pid, port, 0);
                            perf_log(&format!(
                                "ensure 完成（B段收养启动中进程）| 耗时 {}ms",
                                t0.elapsed().as_millis()
                            ));
                            return Ok(());
                        }
                        // 进程仍在启动/加载：保留实例，下次 ensure 继续收养等待；
                        // 但累计到 ADOPT_WAIT_MAX 次就判僵死，杀掉重来（避免无限期白等）
                        Err(err) => {
                            let fails = wait_fails + 1;
                            if fails >= ADOPT_WAIT_MAX {
                                perf_log(&format!(
                                    "ensure B段 累计 {fails} 次收养等待超时（≥{ADOPT_WAIT_MAX}）→ 判定僵死，强杀 pid={pid} 转冷启动 | {err}"
                                ));
                                kill_pid(pid);
                                clear_instance(app);
                            } else {
                                save_instance(app, pid, port, fails);
                                perf_log(&format!(
                                    "ensure 失败（B段收养等待超时 {fails}/{ADOPT_WAIT_MAX}，实例保留）| {err}"
                                ));
                                return Err(err);
                            }
                        }
                    }
                } else {
                    // 进程确已死亡（崩溃 / bind 失败残留）→ 清场后走 C 冷启动
                    clear_instance(app);
                }
            }
        }
    } else {
        // 无 PID 记录（历史遗留）：按进程名清本项目孤儿
        perf_log("ensure B段 无实例记录 → 清理本项目遗留识别服务孤儿");
        kill_our_orphans();
    }

    // C. 冷启动：冷门段端口；加载慢时「不杀进程」，落实例供下次收养继续等
    let mut last_err: Option<String> = None;
    for attempt in 1..=3 {
        let port = pick_cold_port();
        if port == 0 {
            perf_log(&format!("ensure C段 第{attempt}轮：无可用冷门端口"));
            continue;
        }
        let base = format!("http://127.0.0.1:{port}");
        let pid = spawn_server(app, port)?;
        perf_log(&format!("ensure C段 第{attempt}轮 冷启动 port={port} pid={pid}"));
        // 等 800ms：bind 失败的 uvicorn 会立刻退出
        tokio::time::sleep(Duration::from_millis(800)).await;
        if !pid_alive(pid) {
            // 带上子进程输出尾部：Store 占位符会打印 "Python was not found…"，
            // 没有这一行就只能靠手动复现（本次排查的真实教训）
            let tail = child_output_tail();
            let err = if tail.is_empty() {
                "进程启动后立即退出（端口被占或运行时异常，且子进程无输出）".to_string()
            } else {
                format!("进程启动后立即退出（端口被占或运行时异常）。子进程输出：\n{tail}")
            };
            last_err = Some(err.clone());
            perf_log(&format!("ensure C段 第{attempt}轮 pid={pid} 启动后立即退出 | {err}"));
            continue;
        }
        match wait_service(client, &base, wait_models).await {
            Ok(()) => {
                set_base(base.clone());
                save_instance(app, pid, port, 0);
                perf_log(&format!(
                    "ensure 完成（C段冷启动成功）| base={base} pid={pid} wait_models={wait_models} 耗时 {}ms",
                    t0.elapsed().as_millis()
                ));
                return Ok(());
            }
            Err(timeout_err) => {
                if !pid_alive(pid) {
                    last_err = Some(timeout_err);
                    continue;
                }
                let (probe, digest) = probe_base(client, &base).await;
                // 区分「加载中超时」（进程保留供收养继续等）与「拉起的组件仍是
                // 旧版本」：后者重启一万次也不会变新，登记组件并终止，否则形成
                // 「杀→拉→杀」死循环（十几个 vcr-server.exe 连环生灭的资源灾难）
                if probe == HealthProbe::OldVersion {
                    kill_pid(pid);
                    clear_instance(app);
                    set_stale_component(spawn_target_path(app));
                    perf_log(&format!(
                        "ensure 失败：拉起的组件仍是旧版本（登记为过期）| {digest} | {}",
                        spawn_target_path(app).display()
                    ));
                    return Err(stale_component_err(&spawn_target_path(app)));
                }
                // 进程仍存活 = 正在加载模型 → 保留进程，落实例供收养，提示稍候。
                // wait_fails 记 1：本轮冷启动已经完整等过一次超时，下一轮收养若再
                // 超时即累加，到 ADOPT_WAIT_MAX 判僵死（BUG-2026-0928-001）
                set_base(base.clone());
                save_instance(app, pid, port, 1);
                perf_log(&format!(
                    "ensure 未就绪但进程存活（加载中，实例保留供收养）| base={base} pid={pid} 耗时 {}ms | {timeout_err} | {digest}",
                    t0.elapsed().as_millis()
                ));
                return Err(timeout_err);
            }
        }
    }
    let err = last_err.unwrap_or_else(|| "识别服务启动失败".into());
    perf_log(&format!(
        "ensure 失败（冷启动重试耗尽）| 耗时 {}ms | {err}",
        t0.elapsed().as_millis()
    ));
    Err(err)
}

/// 语义通道宽松就绪超时：仅需服务进程可响应（CLIP 由 /embed_text 触发懒加载）
const ALIVE_TIMEOUT: Duration = Duration::from_secs(25);

/// FEAT-SEM：语义服务最近一次不可用时刻（退避窗口）
///
/// 重启后首次语义搜索需拉起服务 + 触发 CLIP 懒加载（数秒），这是预期开销；
/// 但「模型未下载 / 服务起不来」这类确定性失败若每次都重试，会让每次搜索都白等
/// 数秒并反复拉起进程，故失败后进入退避窗口（TTL 内直接降级纯关键词）。
static SEMANTIC_DOWN_AT: Mutex<Option<Instant>> = Mutex::new(None);

/// 退避窗口时长。
///
/// 原为 180s，是把「瞬时抖动」与「确定性失败」混为一谈的代价：重启后 CLIP 首次
/// 加载期间的**一次** 503，会让之后整整 3 分钟内**所有**搜索静默降级成纯关键词，
/// 用户看到的现象就是「向量明明在库里，却一条都搜不出来」（BUG-2026-0920-008）。
/// 而真正需要长窗口保护的确定性失败（模型缺失 / 端口不通 / 组件过期）已由
/// `clip_model_present()` 与实例登记廉价拦截，不必靠长退避兜。故压到 20s：
/// 既避开瞬时抖动期的连续硬等，又保证服务恢复后最多 20s 内自动回归。
const SEMANTIC_DOWN_TTL: Duration = Duration::from_secs(20);

/// 可重试错误的标记前缀：`embed_*` 判定为「服务未就绪 / 模型加载中」时返回。
///
/// 调用方据此区分「本次跳过」与「进入退避」——只有确定性失败才进退避，
/// 自愈型失败（503 加载中）绝不能把整条语义链路锁死数十秒。
const RETRYABLE_PREFIX: &str = "[retryable]";

/// 错误是否属于「可重试」（服务加载中 / 未就绪这类会自愈的失败）
pub fn is_retryable_err(e: &str) -> bool {
    e.starts_with(RETRYABLE_PREFIX)
}

/// 是否应因该错误进入退避窗口（可重试错误只跳过本次，不退避）
pub fn should_enter_backoff(e: &str) -> bool {
    !is_retryable_err(e)
}

/// 记一次语义调用失败：可重试型（服务加载中/未就绪）只跳过本次，确定性失败才进退避
///
/// 收敛到单一入口，避免三个调用点（图像语义 / 描述语义 / 以图搜图）各自为政——
/// 「任何失败都 mark_semantic_down」正是 BUG-2026-0920-008 的成因。
pub fn note_semantic_failure(e: &str) {
    if should_enter_backoff(e) {
        mark_semantic_down();
    }
}

/// 退避窗口剩余时长（未在退避返回 None）
pub fn semantic_backoff_remaining() -> Option<Duration> {
    SEMANTIC_DOWN_AT
        .lock()
        .ok()
        .and_then(|g| *g)
        .and_then(|t| SEMANTIC_DOWN_TTL.checked_sub(t.elapsed()))
}

/// 语义服务是否处于退避窗口
pub fn semantic_backoff_active() -> bool {
    semantic_backoff_remaining().is_some()
}

/// 标记语义不可用（进入退避窗口）
pub fn mark_semantic_down() {
    if let Ok(mut g) = SEMANTIC_DOWN_AT.lock() {
        *g = Some(Instant::now());
    }
}

/// 清除退避（一次成功调用后立即恢复可用）
pub fn clear_semantic_down() {
    if let Ok(mut g) = SEMANTIC_DOWN_AT.lock() {
        *g = None;
    }
}

/// 语义链路可用性快照（前端据此给出**分档**提示，而不是笼统的一句「模型未下载」）
///
/// 背景（BUG-2026-0920-006/007）：前端此前只拿到 `warmup_semantic_service -> bool`，
/// 任何失败都渲染成同一句「CLIP 模型未下载」；而真实原因可能是退避中、服务没起来、
/// 或索引与当前模型档位不匹配。用户照提示去「下载模型」，当然解决不了问题。
#[derive(Debug, Clone, Serialize)]
pub struct SemanticStatus {
    /// 是否可用
    pub ready: bool,
    /// 机器可读原因码：ready / model_missing / backoff / service_unreachable
    pub code: String,
    /// 面向用户的说明（说清「发生了什么 + 怎么办」）
    pub message: String,
    /// 退避剩余毫秒（0 = 未在退避）
    pub backoff_remaining_ms: u64,
}

// ---------------------------------------------------------------------------
// embedding 端点错误分类（BUG-2026-0920-008）
//
// 原实现直接 `.json()` 解析响应体：FastAPI 的 503 `{"detail": "..."}` 是一个**合法
// JSON**，于是被成功解析，随后落到 `resp.get("results") == None`，真实原因被
// 「embedding 响应缺少 results」整句覆盖——app.log 里再也看不出到底是「没就绪」
// 还是「模型缺失」。此处改为**先判 HTTP 状态**，把 detail 原样带出并落日志。
// ---------------------------------------------------------------------------

/// 从 FastAPI 错误体里取 `detail`（取不到退回原始文本；压平换行并截断防刷屏）
fn extract_detail(body: &str) -> String {
    let txt = serde_json::from_str::<serde_json::Value>(body)
        .ok()
        .and_then(|v| {
            v.get("detail")
                .and_then(|d| d.as_str())
                .map(|s| s.to_string())
        })
        .unwrap_or_else(|| body.trim().to_string());
    let flat = txt.replace(['\r', '\n'], " ");
    if flat.chars().count() > 300 {
        flat.chars().take(300).collect::<String>() + "…"
    } else {
        flat
    }
}

/// 模型文件缺失的可执行报错：缺什么 / 去哪儿补。
///
/// 与「加载中」彻底分开：前者重试一万次也不会自愈，必须引导用户去下载；
/// 后者才是「稍候再试」。文案里保留 `/health` 的 load_errors 原文（含文件名
/// 与目录），排错时与日志可逐字对账。
fn model_missing_err(digest: &str) -> String {
    format!(
        "识别服务缺少模型文件（人物/扫描不可用）：{digest}。\
         请在「性能设置 → 模型管理」下载缺失的模型（人物检测为必需项），完成后重试"
    )
}

/// 错误详情是否明确指出**模型文件缺失**
///
/// 与「加载中」的关键区别：文件不在磁盘上，重试一万次也不会自愈（BUG-2026-1026-001：
/// 旧实现把 503 一律当「未就绪」，模型缺失时后台反复 1s/2s/4s 重试并刷日志）。
fn is_model_missing_detail(detail: &str) -> bool {
    let d = detail.to_lowercase();
    const MARKERS: [&str; 12] = [
        "整图缺失",
        "模型缺失",
        "文件缺失",
        "未下载",
        "未找到模型",
        "no such file",
        "not found",
        "missing model",
        "model file missing",
        "model file not found",
        "does not exist",
        "cannot find",
    ];
    MARKERS.iter().any(|m| d.contains(m))
}

/// 该失败是否属于「服务未就绪 / 模型加载中」这类可自愈的失败
///
/// 判据：503（服务暂不可用）本身即视为可重试；其余状态码需错误体里有明确的加载
/// 语义（中英文）才按可重试处理——避免把「模型缺失」这类确定性错误也当成抖动，
/// 否则会陷入「每次搜索都白等 7 秒」的反向坑。
fn is_not_ready(status: reqwest::StatusCode, detail: &str) -> bool {
    // 模型文件缺失是确定性失败：先于「未就绪/加载中」判定，否则 503 会把它吞掉
    if is_model_missing_detail(detail) {
        return false;
    }
    let d = detail.to_lowercase();
    let loading = d.contains("未就绪")
        || d.contains("加载中")
        || d.contains("正在加载")
        || d.contains("初始化")
        || d.contains("not ready")
        || d.contains("loading")
        || d.contains("initializ");
    loading || status == reqwest::StatusCode::SERVICE_UNAVAILABLE
}

/// 把「非 2xx 响应」翻译成明确错误（可重试型带 `RETRYABLE_PREFIX` 前缀）
fn http_failure_err(status: reqwest::StatusCode, detail: &str) -> String {
    if is_not_ready(status, detail) {
        format!("{RETRYABLE_PREFIX} 语义服务未就绪（HTTP {status}）：{detail}")
    } else {
        format!("语义服务调用失败（HTTP {status}）：{detail}")
    }
}

/// 种子补缺的统计（一次启动最多一行日志，数值直接说明"补了什么、没补什么"）
#[derive(Default, Debug)]
struct SeedStats {
    linked: usize,
    copied: usize,
    kept: usize,
    failed: usize,
}

/// 运行期会被应用改写的文本/配置类文件后缀：这些文件不硬链接，一律复制
///
/// 硬链接共享同一个文件对象的安全描述符与只读属性：从只读安装目录
/// （MSI 装到 Program Files）链进用户目录的配置，应用改写时仍会被拒
/// （BUG-2026-1122-001 的伴随坑）。这类文件体积只有 KB 级，复制代价可忽略，
/// 且复制后「用户设置」与「安装包里的旧默认值」彻底解耦。
const COPY_ONLY_EXT: &[&str] = &["json", "txt", "yaml", "yml", "md"];

fn is_copy_only(name: &std::ffi::OsStr) -> bool {
    Path::new(name)
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| COPY_ONLY_EXT.iter().any(|x| e.eq_ignore_ascii_case(x)))
        .unwrap_or(false)
}

/// 复制到临时名再改名，避免断电/被杀在目标处留下半截文件
///
/// 为什么必须原子：种子只在「目标缺失」时执行，而 `to.exists()` 为真就永远跳过——
/// 半截文件会被当成已就位永久跳过，模型通道静默损坏（比报错更难查）。
/// 失败时清掉临时文件；同目录 rename 在 Windows 上是原子替换。
fn copy_atomic(from: &Path, to: &Path) -> std::io::Result<()> {
    let mut tmp = to.as_os_str().to_os_string();
    tmp.push(".seedtmp");
    let tmp = PathBuf::from(tmp);
    let r = std::fs::copy(from, &tmp).and_then(|_| std::fs::rename(&tmp, to));
    if r.is_err() {
        let _ = std::fs::remove_file(&tmp);
    }
    r
}

/// 递归把 src 中「目标缺失」的文件补进 dst（大文件/模型二进制硬链接优先，
/// 跨卷/失败退回复制）
///
/// 链接策略：大文件/模型二进制硬链接零拷贝；json/txt/yaml/yml/md 这类运行期
/// 会被应用改写的配置一律复制——硬链接共享同一个文件对象的安全描述符与只读
/// 属性（ACL 跟文件走，不跟路径走），从只读安装目录链进用户目录后改写仍会被拒。
///
/// 复制走「临时名 + 原子改名」（见 `copy_atomic`），不会在目标处留下半截文件：
/// 半截文件一旦被下一次启动当成「已就位」，模型通道就会静默损坏。
///
/// 语义关键：**只补缺失，绝不覆盖**——安装包里可能是旧档，用户目录里可能是
/// 用户新下载的档位，覆盖等于静默降级。单个文件失败只计数不中断（模型还能
/// 在应用内重新下载，启动不能被它拖死）。
fn merge_missing_tree(src: &Path, dst: &Path, stats: &mut SeedStats) {
    let entries = match std::fs::read_dir(src) {
        Ok(e) => e,
        Err(_) => {
            stats.failed += 1;
            return;
        }
    };
    for entry in entries {
        let entry = match entry {
            Ok(e) => e,
            Err(_) => {
                stats.failed += 1;
                continue;
            }
        };
        let from = entry.path();
        let to = dst.join(entry.file_name());
        let file_type = match entry.file_type() {
            Ok(t) => t,
            Err(_) => {
                stats.failed += 1;
                continue;
            }
        };
        if file_type.is_dir() {
            if std::fs::create_dir_all(&to).is_err() {
                stats.failed += 1;
                continue;
            }
            merge_missing_tree(&from, &to, stats);
            continue;
        }
        if to.exists() {
            stats.kept += 1;
            continue;
        }
        if let Some(parent) = to.parent() {
            if std::fs::create_dir_all(parent).is_err() {
                stats.failed += 1;
                continue;
            }
        }
        // 运行期会被改写的配置类文件直接复制，不尝试硬链接（见 COPY_ONLY_EXT）
        if is_copy_only(entry.file_name().as_os_str()) {
            if copy_atomic(&from, &to).is_ok() {
                stats.copied += 1;
            } else {
                stats.failed += 1;
            }
            continue;
        }
        if std::fs::hard_link(&from, &to).is_ok() {
            stats.linked += 1;
        } else if copy_atomic(&from, &to).is_ok() {
            stats.copied += 1;
        } else {
            stats.failed += 1;
        }
    }
}

/// 把安装包内置（或旧安装目录残留）的模型补进用户模型目录
///
/// - 幂等：已存在的文件只计入 kept，不重复拷贝；
/// - 补入方式：大文件/模型二进制硬链接零拷贝；例外是 json/txt/yaml/yml/md 这类
///   运行期会被改写的配置，一律复制而不是硬链接（硬链接会共享 ACL 与只读属性，
///   从只读安装目录链进用户目录后应用改写会被拒）；
/// - 有落地动作或失败时写一行日志（走 crate::logger::log_info + eprintln，
///   与仓库其它启动日志同渠道），没有动作时保持安静；
/// - src 不存在 / src == dst 直接返回。
fn seed_missing_models(src: &Path, dst: &Path) -> SeedStats {
    let mut stats = SeedStats::default();
    if !src.is_dir() || src == dst {
        return stats;
    }
    merge_missing_tree(src, dst, &mut stats);
    if stats.linked + stats.copied + stats.failed > 0 {
        let line = format!(
            "[vcr] 内置模型补入用户模型目录: 硬链接 {} / 复制 {} / 已存在 {} / 失败 {}（来源 {}）",
            stats.linked,
            stats.copied,
            stats.kept,
            stats.failed,
            src.display()
        );
        eprintln!("{line}");
        crate::logger::log_info(&line);
    }
    stats
}

/// 解析「模型目录」（全应用唯一口径）
///
/// 0. 环境变量 `VCR_MODEL_DIR`（已设置则直接采用，便于调试 / 自定义部署）
/// 1. **debug 构建（开发态）→ 源码目录 `python/models`**：开发时唯一的模型真源。
///    曾经的坑（BUG-2026-1001-016）：debug 构建里 `resource_dir()` 就是 `target/debug`，
///    而那里恰好残留着一份早期拷贝的 `vcr/models` →「资源目录优先」用的是那份**陈旧副本**：
///    往 python/models 放新模型，服务却按旧目录找，人脸通道报「模型文件缺失」并静默降级
///    （扫完 0 位人物）。debug 构建不发布、不存在“内置资源”，锁定源码目录最不容易错。
/// 2. **release（以及 debug 找不到源码目录时）→ `app_data_dir/vcr-models`**：
///    即 `%APPDATA%\<identifier>\vcr-models`，取不到 app_data_dir 时回落相对路径
///    `vcr-models`（不回编译期源码路径，见下方 BUG-2026-1013-001）。
///    落点确定后，若 `resource_dir/vcr/models` 存在，把内置模型**按缺失**硬链接 /
///    复制进来（`seed_missing_models`），然后返回用户目录。
///
/// 为什么 release 绝不把模型目录放在安装目录（BUG-2026-1122-001）：
/// NSIS 升级默认「先卸载旧版再安装」，旧 uninstall.exe 会 Delete 掉上一版登记过的
/// `vcr\models\*`；而 NSIS 按用户安装到 `%LOCALAPPDATA%` 时安装目录是可写的，旧逻辑
/// 「内置目录可写就直接用它」于是把模型全落在**安装目录** → 每次升级模型都要重下。
/// 现在口径固定：模型目录永远在应用数据目录（卸载/升级不碰它），随安装包分发的模型
/// 只作**种子**，启动时按缺失硬链接/复制进用户目录，已有文件不覆盖不删除（用户可能
/// 已经下载了更新的档位，覆盖等于静默降级）。
pub fn resolve_model_dir(app: &tauri::AppHandle) -> PathBuf {
    if let Ok(v) = std::env::var("VCR_MODEL_DIR") {
        if !v.is_empty() {
            return PathBuf::from(v);
        }
    }
    if cfg!(debug_assertions) {
        let dev_dir = project_python_dir().join("models");
        if dev_dir.is_dir() {
            // 与打包版同口径的中文/空格路径归一化（\?\ 前缀），便于日志对照
            return std::fs::canonicalize(&dev_dir).unwrap_or(dev_dir);
        }
    }
    // release（以及 debug 找不到源码目录时）：固定落应用数据目录。
    //
    // 【此处曾回落 project_python_dir()，即编译期源码路径】—— `env!("CARGO_MANIFEST_DIR")`
    // 在编译期展开为构建机绝对路径并写进二进制，装到别人机器上时「开发者视角 →
    // 数据与路径」会直接显示 `D:\YUAN HAO\Documents\PersonalIdeaProject\...`，
    // 暴露作者本机用户名与目录（BUG-2026-1013-001）。安装包未内置模型时尤其高频命中。
    //
    // 现在一律落到 app_data：既是真实可用的位置，也不含任何构建机信息。
    let user_dir = app
        .path()
        .app_data_dir()
        .map(|d| d.join("vcr-models"))
        .unwrap_or_else(|_| PathBuf::from("vcr-models"));
    // 内置（或旧安装目录残留的）模型只当种子：只补缺失，不覆盖不删除。
    // 读不到 resource_dir（或包里没有 vcr/models）时静默跳过，用户目录照常可用。
    if let Ok(res) = app.path().resource_dir() {
        let bundled = res.join("vcr").join("models");
        if bundled.is_dir() {
            seed_missing_models(&bundled, &user_dir);
        }
    }
    user_dir
}

/// CLIP 模型文件是否已下载（未下载则不预热服务，避免无谓进程与等待）
///
/// 目录口径与 `model_dl::models_dir` 一致：VCR_MODEL_DIR 优先（由 lib.rs::setup
/// 按 vision::resolve_model_dir 写入进程环境变量），缺省回落源码目录 python/models。
pub fn clip_model_present() -> bool {
    let dir = std::env::var("VCR_MODEL_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|_| project_python_dir().join("models"));
    // 两档任一就绪即可（FEAT-114 修：旧实现只认 fp16 档，用户只下 fp32 时会被
    // 误判成「未下载」而拒绝预热）。tokenizer 必须在模型根目录（BUG-2026-0920-002）。
    let ready = |root: &str, onnx: &str| {
        dir.join(root).join("onnx").join(onnx).is_file()
            && dir.join(root).join("tokenizer.json").is_file()
    };
    ready("chinese-clip", "model_fp16.onnx") || ready("chinese-clip-fp32", "model.onnx")
}

/// FEAT-SEM：语义服务预热 —— 拉起服务并触发 CLIP 懒加载（搜索页进入时后台调用）
///
/// 与 `clip_ready()` 的区别：后者只探测「已运行且 CLIP 已加载」（不启动、不触发），
/// 重启后必然为 false 导致搜索静默降级；本函数走宽松就绪 + 真实编码一次，
/// 让用户真正输入搜索词时 CLIP 已就绪（首次搜索也快）。
pub async fn warmup_clip(app: &tauri::AppHandle) -> Result<(), String> {
    if !clip_model_present() {
        return Err("CLIP 模型未下载".into());
    }
    let _ = embed_text_query("预热", app).await?;
    Ok(())
}

/// 轮询「服务进程可响应」（不等模型就绪）：语义链路/配置端点专用
///
/// 日志：每 5s 打一行进度（含 /health 摘要），超时给出最后一次摘要——
/// 面板/语义链路卡住时能直接看出「卡在哪一步、ok 为何为 false」。
async fn poll_alive(client: &reqwest::Client, base: &str, timeout: Duration) -> Result<(), String> {
    let t0 = Instant::now();
    let deadline = t0 + timeout;
    let mut last_digest = String::new();
    let mut last_log = t0;
    perf_log(&format!(
        "poll_alive 开始 | base={base} 超时 {}s（只等进程可达，不等模型）",
        timeout.as_secs()
    ));
    loop {
        let (probe, digest) = probe_base(client, base).await;
        if !digest.is_empty() {
            last_digest = digest;
        }
        match probe {
            // Ready = 主链路模型也已就绪；Loading = 服务可达但模型仍在加载，
            // 两者对语义链路都算可用（/embed_text 会自行触发 CLIP 加载）
            HealthProbe::Ready | HealthProbe::Loading => {
                perf_log(&format!(
                    "poll_alive 就绪 | {} | 耗时 {}ms | {last_digest}",
                    probe.label(),
                    t0.elapsed().as_millis()
                ));
                return Ok(());
            }
            HealthProbe::OldVersion => {
                perf_log(&format!("poll_alive 失败：服务为旧版本 | {last_digest}"));
                return Err("识别服务为旧版本（缺语义端点），请结束该进程后重试".into());
            }
            HealthProbe::NotReachable => {}
        }
        if Instant::now() > deadline {
            perf_log(&format!(
                "poll_alive 超时 | 耗时 {}ms | {last_digest}",
                t0.elapsed().as_millis()
            ));
            return Err("识别服务启动超时（端口未响应）".into());
        }
        if last_log.elapsed() >= Duration::from_secs(5) {
            last_log = Instant::now();
            perf_log(&format!(
                "poll_alive 等待中… {}ms | {last_digest}",
                t0.elapsed().as_millis()
            ));
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
}

/// 按用途等待服务：识别链路需模型就绪（classify 依赖 cls），语义链路只需进程可达
async fn wait_service(
    client: &reqwest::Client,
    base: &str,
    wait_models: bool,
) -> Result<(), String> {
    if wait_models {
        poll_ready(client, base, READY_TIMEOUT).await
    } else {
        poll_alive(client, base, ALIVE_TIMEOUT).await
    }
}

/// 轮询就绪；Loading 继续等，OldVersion 报版本错误，超时报错
///
/// 日志：每 5s 打一行进度（含 /health 摘要）。性能设置面板「检测中…一直转圈」
/// 的现场就在这里——超时行会写明 det/face/ocr/clip 就绪位与 load_errors。
async fn poll_ready(
    client: &reqwest::Client,
    base: &str,
    timeout: Duration,
) -> Result<(), String> {
    let t0 = Instant::now();
    let deadline = t0 + timeout;
    let mut last_digest = String::new();
    let mut last_log = t0;
    perf_log(&format!(
        "poll_ready 开始 | base={base} 超时 {}s（等主链路模型就绪）",
        timeout.as_secs()
    ));
    loop {
        let (probe, digest) = probe_base(client, base).await;
        if !digest.is_empty() {
            last_digest = digest;
        }
        match probe {
            HealthProbe::Ready => {
                perf_log(&format!(
                    "poll_ready 就绪 | 耗时 {}ms | {last_digest}",
                    t0.elapsed().as_millis()
                ));
                return Ok(());
            }
            HealthProbe::OldVersion => {
                perf_log(&format!("poll_ready 失败：服务为旧版本 | {last_digest}"));
                return Err("识别服务为旧版本（缺 GPU/模型切换端点），请结束该进程后重试".into());
            }
            // 模型文件缺失是**确定性失败**：等满 90s 再报「正在加载模型」既费时又误导
            //（BUG-2026-1028-011 现场：0.4.x 轻量包不含 yolov8n-det.onnx，每轮扫描都
            // 先白等 90s，拿到一句「请稍候重试」，然后一模一样再来一次）。
            // /health 的 load_errors 已把「缺哪个文件、在哪个目录找的」写全，直接透传。
            HealthProbe::Loading if is_model_missing_detail(&last_digest) => {
                perf_log(&format!("poll_ready 失败：模型文件缺失 | {last_digest}"));
                return Err(model_missing_err(&last_digest));
            }
            _ => {}
        }
        if Instant::now() > deadline {
            // 进程仍在加载模型：不杀（下次 ensure 会收养继续等），提示稍候
            perf_log(&format!(
                "poll_ready 超时 | 耗时 {}ms | {last_digest}",
                t0.elapsed().as_millis()
            ));
            return Err("识别服务正在加载模型（大模型首次加载较慢），请稍候重试".into());
        }
        if last_log.elapsed() >= Duration::from_secs(5) {
            last_log = Instant::now();
            perf_log(&format!(
                "poll_ready 等待中… {}ms | {last_digest}",
                t0.elapsed().as_millis()
            ));
        }
        tokio::time::sleep(Duration::from_millis(300)).await;
    }
}

/* ─────────────── 开发模式：解释器解析 + 子进程输出捕获 ─────────────── */

/// 开发模式识别服务子进程的最近输出（stdout+stderr 合并，保留末 N 行）。
///
/// 为什么需要：spawn 时子进程输出默认丢弃，服务「启动后立即退出」时只剩一句
/// 「端口被占或运行时异常」，看不到真正原因。实测踩过：PATH 上第一个 `python`
/// 是 Microsoft Store「应用执行别名」占位符，spawn 成功但立刻退出并打印
/// `Python was not found…`，日志里却只有「立即退出」，排查全靠手动复现。
/// 现在子进程输出同时写日志并留一份尾部快照，出错时直接带回错误信息。
static CHILD_OUTPUT: LazyLock<Mutex<VecDeque<String>>> =
    LazyLock::new(|| Mutex::new(VecDeque::new()));
const CHILD_OUTPUT_KEEP: usize = 40;

fn clear_child_output() {
    if let Ok(mut g) = CHILD_OUTPUT.lock() {
        g.clear();
    }
}

fn push_child_output(line: &str) {
    if let Ok(mut g) = CHILD_OUTPUT.lock() {
        g.push_back(line.to_string());
        while g.len() > CHILD_OUTPUT_KEEP {
            g.pop_front();
        }
    }
}

/// 最近一次冷启动的输出尾部（无输出返回空串）
fn child_output_tail() -> String {
    CHILD_OUTPUT
        .lock()
        .map(|g| g.iter().cloned().collect::<Vec<_>>().join("\n"))
        .unwrap_or_default()
}

/// 把子进程 stdout/stderr 逐行写进日志与环形缓冲
fn attach_child_output(stdout: Option<std::process::ChildStdout>, stderr: Option<std::process::ChildStderr>) {
    let streams = [
        stdout.map(|s| Box::new(s) as Box<dyn Read + Send>),
        stderr.map(|s| Box::new(s) as Box<dyn Read + Send>),
    ];
    for stream in streams.into_iter().flatten() {
        std::thread::spawn(move || {
            use std::io::{BufRead, BufReader};
            let mut stream = stream;
            let reader = BufReader::new(&mut stream);
            for line in reader.lines() {
                let Ok(line) = line else { break };
                let line = line.trim_end();
                if line.is_empty() {
                    continue;
                }
                push_child_output(line);
                crate::logger::log_info(&format!("[VCR:py] {line}"));
            }
        });
    }
}

/// 探针：一次性确认候选**既是真解释器、又带 AI 创作/工坊所需依赖**（fastapi/uvicorn）。
/// - Microsoft Store 占位符 → 非零退出（"Python was not found…"）
/// - 系统 python / anaconda / C:\Python312 → `ModuleNotFoundError: fastapi`
/// - 项目 venv → 打印 sys.executable 且 0 退出
const INTERP_PROBE: &str = "import sys, fastapi, uvicorn; print(sys.executable)";

/// VCR（识别服务）专用探针：除 fastapi/uvicorn 外，还要求能导入识别链路真正用到的
/// 运行依赖（onnxruntime / opencv / tokenizers / onnx / numpy / PIL / pydantic）。
/// 关键：不能用 INTERP_PROBE 判 VCR——否则会选中「有 fastapi 却没有 onnxruntime」的
/// 解释器（Anaconda 3.14.6，见 BUG-2026-1112-002），server.py 在绑定端口前即
/// `import onnxruntime` 崩溃，导致 poll_alive 空转超时的死循环。
/// 注意：AI 创作不走本探针，故不要把它并入 INTERP_PROBE。
const VCR_INTERP_PROBE: &str =
    "import sys, fastapi, uvicorn, pydantic, numpy, onnxruntime, cv2, tokenizers, onnx, PIL, requests; print(sys.executable)";

const INTERP_PROBE_TIMEOUT: Duration = Duration::from_secs(20);

/// 解释器解析结果缓存：成功永久有效；失败保留 30s。
/// 失败缓存的意义：服务起不来时性能面板会反复探测，不缓存就会每次都把
/// 候选解释器挨个探一遍（实测每次数秒），面板看起来像卡死。30s 后允许重试，
/// 用户修好环境不必重启应用。
static INTERP_CACHE: LazyLock<Mutex<Option<(Instant, Result<PathBuf, String>)>>> =
    LazyLock::new(|| Mutex::new(None));

/// VCR 专用缓存（与 AI 创作分离，避免两种口径的成功/失败互相污染）。
static VCR_INTERP_CACHE: LazyLock<Mutex<Option<(Instant, Result<PathBuf, String>)>>> =
    LazyLock::new(|| Mutex::new(None));

const INTERP_FAIL_TTL: Duration = Duration::from_secs(30);

/// 开发模式候选解释器（按优先级）：项目自带 venv → 常见安装位置的绝对路径 →
/// PATH 上的 python / python3。
///
/// 为什么不直接信任 PATH：Windows「应用执行别名」会把 PATH 上的 python.exe 指向
/// Microsoft Store 占位符（能执行、运行即退出），此时即便本机装了可用的 Anaconda /
/// Python，裸 `python` 也只会探到占位符。这里显式补几个绝对路径兜底
/// （BUG-2026-0918-007 的同类环境坑，本次见 BUG-2026-1111-001）。
fn python_candidates() -> Vec<PathBuf> {
    let py = project_python_dir();
    let mut v = Vec::new();
    #[cfg(target_os = "windows")]
    {
        v.push(py.join(".venv-vcr").join("Scripts").join("python.exe"));
        v.push(py.join(".venv").join("Scripts").join("python.exe"));
        // 绝对路径兜底：顺序在项目 venv 之后、PATH 之前；仅收录真实存在的文件。
        for key in ["USERPROFILE", "LOCALAPPDATA", "ProgramData"] {
            if let Ok(base) = std::env::var(key) {
                let base = PathBuf::from(base);
                for c in [
                    base.join("anaconda3").join("python.exe"),
                    base.join("miniconda3").join("python.exe"),
                    base.join("Programs").join("Python").join("Python312").join("python.exe"),
                    base.join("Programs").join("Python").join("Python311").join("python.exe"),
                    base.join("Programs").join("Python").join("Python310").join("python.exe"),
                ] {
                    if c.is_file() && !v.iter().any(|x| x == &c) {
                        v.push(c);
                    }
                }
            }
        }
        for c in [
            PathBuf::from("C:\\Python312\\python.exe"),
            PathBuf::from("C:\\Python311\\python.exe"),
            PathBuf::from("C:\\Python310\\python.exe"),
        ] {
            if c.is_file() && !v.iter().any(|x| x == &c) {
                v.push(c);
            }
        }
    }
    #[cfg(not(target_os = "windows"))]
    {
        v.push(py.join(".venv-vcr").join("bin").join("python3"));
        v.push(py.join(".venv").join("bin").join("python3"));
    }
    v.push(PathBuf::from("python"));
    v.push(PathBuf::from("python3"));
    v
}

/// 跑一次探针；成功返回子进程 stdout（内含 sys.executable）
fn probe_interpreter(cand: &Path, probe_src: &str) -> Result<String, String> {
    if cand.is_absolute() && !cand.is_file() {
        return Err("文件不存在".into());
    }
    let mut cmd = crate::proc_cmd::command(cand);
    cmd.arg("-c")
        .arg(probe_src)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    let mut child = cmd.spawn().map_err(|e| format!("无法执行: {e}"))?;
    let buf = Arc::new(Mutex::new(String::new()));
    let mut readers = Vec::new();
    let streams = [
        child.stdout.take().map(|s| Box::new(s) as Box<dyn Read + Send>),
        child.stderr.take().map(|s| Box::new(s) as Box<dyn Read + Send>),
    ];
    for stream in streams.into_iter().flatten() {
        let buf = buf.clone();
        readers.push(std::thread::spawn(move || {
            let mut stream = stream;
            let mut s = String::new();
            let _ = stream.read_to_string(&mut s);
            if let Ok(mut g) = buf.lock() {
                g.push_str(&s);
            }
        }));
    }
    let deadline = Instant::now() + INTERP_PROBE_TIMEOUT;
    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break Some(st),
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    break None;
                }
                std::thread::sleep(Duration::from_millis(40));
            }
            Err(e) => return Err(format!("等待探针进程失败: {e}")),
        }
    };
    for r in readers {
        let _ = r.join();
    }
    let text = buf.lock().map(|g| g.trim().to_string()).unwrap_or_default();
    match status {
        Some(st) if st.success() => Ok(text),
        Some(st) => Err(if text.is_empty() {
            format!("探针非零退出（code={:?}，无输出）", st.code())
        } else {
            first_nonempty_line(&text)
        }),
        None => Err(format!("探针超时（{}s）", INTERP_PROBE_TIMEOUT.as_secs())),
    }
}

fn first_nonempty_line(s: &str) -> String {
    s.lines()
        .map(str::trim)
        .find(|l| !l.is_empty())
        .unwrap_or("")
        .to_string()
}

/// 通用解释器解析：按 python_candidates 顺序逐个跑 `probe_src` 探针，返回首个通过者。
/// 结果写入 `cache`（成功永久、失败 30s），失败时拼出「试过哪些候选、各自为什么不行」。
fn resolve_interpreter_with(
    probe_src: &'static str,
    cache: &'static LazyLock<Mutex<Option<(Instant, Result<PathBuf, String>)>>>,
    missing_hint: &str,
) -> Result<PathBuf, String> {
    if let Ok(g) = cache.lock() {
        if let Some((at, res)) = g.as_ref() {
            if res.is_ok() || at.elapsed() < INTERP_FAIL_TTL {
                return res.clone();
            }
        }
    }
    let mut reasons: Vec<String> = Vec::new();
    let mut chosen: Option<PathBuf> = None;
    for cand in python_candidates() {
        match probe_interpreter(&cand, probe_src) {
            Ok(exe) => {
                perf_log(&format!(
                    "解释器解析成功 | 候选={} | sys.executable={exe}",
                    cand.display()
                ));
                chosen = Some(cand);
                break;
            }
            Err(e) => reasons.push(format!("{}：{e}", cand.display())),
        }
    }
    let result = match chosen {
        Some(p) => Ok(p),
        None => Err(format!("{missing_hint}\n已尝试：\n  - {}", reasons.join("\n  - "))),
    };
    if let Ok(mut g) = cache.lock() {
        *g = Some((Instant::now(), result.clone()));
    }
    result
}

/// 解析 AI 创作/工坊用解释器（只需 fastapi/uvicorn，不含 onnxruntime）。
/// **不能直接用 PATH 上的 `python`**：Windows「应用执行别名」会把它指向
/// Microsoft Store 占位符（spawn 成功、运行即退出）。失败时返回完整诊断。
/// （studio.rs 的工坊微服务同机同坑，复用本函数：BUG-2026-0918-007）
pub(crate) fn resolve_python_interpreter() -> Result<PathBuf, String> {
    resolve_interpreter_with(
        INTERP_PROBE,
        &INTERP_CACHE,
        "找不到可用的 Python 解释器（AI 创作/工坊依赖 fastapi/uvicorn）。\n\
         提示：开发模式请使用项目自带虚拟环境 python\\.venv-vcr（由 setup-env.ps1 / \
         build_vcr_exe.ps1 创建）。若系统 `python` 指向 Microsoft Store 占位符，\
         请在「设置 → 应用 → 高级应用设置 → 应用执行别名」里关闭 python.exe / python3.exe。",
    )
}

/// 解析 VCR 识别服务用解释器：必须同时能导入 onnxruntime/opencv/tokenizers/onnx 等
/// 识别依赖，避免选中「有 fastapi 却缺 onnxruntime」的解释器导致启动即崩、空转超时。
fn resolve_vcr_interpreter() -> Result<PathBuf, String> {
    resolve_interpreter_with(
        VCR_INTERP_PROBE,
        &VCR_INTERP_CACHE,
        "找不到可用的 VCR Python 解释器（识别服务需要 fastapi/uvicorn 以及 onnxruntime、\
         opencv-python、tokenizers、onnx、numpy、Pillow、pydantic 等运行依赖）。\n\
         提示：请创建项目虚拟环境 python\\.venv-vcr 并执行 `pip install -r python/requirements.txt` 后重试\
         （失败结果会缓存 30s，安装完依赖后稍等再试）。",
    )
}

/// 启动识别微服务（打包版优先内置 exe；开发版 python server.py）。
/// 返回进程 PID（供实例落盘/清场）。
fn spawn_server(app: &tauri::AppHandle, port: u16) -> Result<u32, String> {
    // 解析资源/数据目录（打包版定位依赖这两个路径）
    let resource_dir = app
        .path()
        .resource_dir()
        .map_err(|e| format!("获取资源目录失败: {e}"))?;
    // 数据目录（人物库 persons.db）：优先取 lib.rs::setup 已解析的 VCR_DATA_DIR，
    // 使安装版与开发版统一到 app_data_dir/vcr-data（persons.rs 读写同一口径）；
    // 仅当环境变量缺失（异常启动路径）时才现算。
    let data_dir = match std::env::var("VCR_DATA_DIR") {
        Ok(v) if !v.is_empty() => PathBuf::from(v),
        _ => app
            .path()
            .app_data_dir()
            .map_err(|e| format!("获取应用数据目录失败: {e}"))?
            .join("vcr-data"),
    };
    let bundled_dir = resource_dir.join("vcr");
    let bundled_exe = bundled_dir.join("vcr-server.exe");

    let mut cmd: std::process::Command;
    let mut workdir = bundled_dir.clone(); // 打包版默认工作目录

    if bundled_exe.is_file() {
        // 打包版：直接启动内置单文件 exe（无窗口口径见 proc_cmd）
        cmd = crate::proc_cmd::command(&bundled_exe);
        // 模型目录由 lib.rs::setup 统一解析（内置目录只读时指向 app_data 下的可写副本）；
        // 人物库目录同样统一（VCR_DATA_DIR，见 setup）——二者均写盘在 app_data
        let model_dir = std::env::var("VCR_MODEL_DIR")
            .map(PathBuf::from)
            .unwrap_or_else(|_| bundled_dir.join("models"));
        cmd.env("VCR_MODEL_DIR", &model_dir);
        cmd.env("VCR_DATA_DIR", &data_dir);
    } else {
        // 开发版：python server.py
        // 同 studio.rs：缺内置组件时不得把编译期源码路径（构建机用户名）报给用户
        // （BUG-2026-1013-001）。
        let server_script = project_python_dir().join("server.py");
        if !server_script.is_file() {
            return Err(crate::devpath::dev_component_missing_err(
                "识别服务脚本",
                "vcr/vcr-server.exe",
            ));
        }
        let py_dir = project_python_dir();
        workdir = py_dir.clone();
        // 不能用裸 `python`（PATH 上常被 Store 占位符/无依赖解释器占据）
        let interp = resolve_vcr_interpreter()?;
        cmd = crate::proc_cmd::command(&interp);
        cmd.arg(&server_script);
    }

    // 动态端口：本次分配的端口经环境变量传给服务
    cmd.env("VCR_PORT", port.to_string());
    // 捕获子进程输出：否则「启动后立即退出」查无实据（见 CHILD_OUTPUT 注释）
    clear_child_output();
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = cmd
        .current_dir(&workdir)
        .spawn()
        .map_err(|e| format!(
            "启动识别服务失败（打包版请确认安装目录 vcr/vcr-server.exe 存在；开发版请 pip install -r python/requirements.txt）: {e}"
        ))?;
    attach_child_output(child.stdout.take(), child.stderr.take());
    Ok(child.id())
}

/// （人物列表/重命名/合并/头像已迁移到 `persons` 模块直读 persons.db；此处仅保留删除代理）

/// GPU 加速可行性状态（R3，来自微服务 /gpu）
#[derive(Debug, Clone, Serialize)]
pub struct VcrGpuStatus {
    /// 服务是否在运行
    pub running: bool,
    /// 当前是否实际走 GPU 推理
    pub use_gpu: bool,
    /// 当前选中的提供方（如 DmlExecutionProvider / CPUExecutionProvider）
    pub provider: String,
    /// 检测到的 GPU 提供方列表
    pub gpu: Vec<String>,
    /// 全部可用提供方
    pub available: Vec<String>,
    /// 批次安全上限
    pub batch_max: usize,
    /// FEAT-051：是否被用户强制 CPU（前端开关初始状态）
    #[serde(default)]
    pub forced_cpu: bool,
    /// FEAT-053：各通道会话实测 provider（sess.get_providers()，未加载通道不出现）。
    /// use_gpu/provider 是「请求值」，这里是「实测值」—— 两者对照才算真验证。
    #[serde(default)]
    pub sessions: std::collections::HashMap<String, Vec<String>>,
}

/// 性能设置端点专用 ensure：只等「服务进程可达」，**不等检测模型就绪**。
///
/// 为什么必须分开（BUG-2026-0921-003）：
///   `/gpu` `/models` `/threads` 是配置级端点，服务进程一监听端口就能回答；
///   而 `/health.ok` 依赖检测通道加载成功。此前这里传 wait_models=true，一旦
///   det 加载失败/极慢，面板三个请求会串在 ENSURE_LOCK 上各等 90s，UI 表现就是
///   「一直转圈、不能选模型和线程」。
async fn ensure_perf_ready(client: &reqwest::Client, app: &tauri::AppHandle) -> Result<(), String> {
    ensure_service_ready(client, app, false).await
}

/// GPU 状态一行摘要（日志用）
pub fn gpu_brief(s: &VcrGpuStatus) -> String {
    let sessions: Vec<String> = s
        .sessions
        .iter()
        .map(|(k, v)| format!("{k}:[{}]", v.join("+")))
        .collect();
    format!(
        "running={} use_gpu={} provider={} gpu=[{}] available=[{}] forced_cpu={} sessions={{{}}}",
        s.running,
        s.use_gpu,
        s.provider,
        s.gpu.join(","),
        s.available.join(","),
        s.forced_cpu,
        sessions.join(" ")
    )
}

/// 语义模型清单一行摘要（日志用）
pub fn models_brief(v: &serde_json::Value) -> String {
    let current = v.get("current").and_then(|x| x.as_str()).unwrap_or("?");
    let ready = v.get("clip_ready").and_then(|x| x.as_bool()).unwrap_or(false);
    let names: Vec<String> = v
        .get("models")
        .and_then(|x| x.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|m| {
                    let n = m.get("name")?.as_str()?;
                    let dl = m.get("downloaded").and_then(|x| x.as_bool()).unwrap_or(false);
                    let act = m.get("active").and_then(|x| x.as_bool()).unwrap_or(false);
                    Some(format!(
                        "{n}{}{}",
                        if dl { "·已下载" } else { "·未下载" },
                        if act { "·当前" } else { "" }
                    ))
                })
                .collect()
        })
        .unwrap_or_default();
    format!(
        "current={current} clip_ready={ready} models=[{}]",
        names.join(", ")
    )
}

/// 线程数一行摘要（日志用）
pub fn threads_brief(v: &serde_json::Value) -> String {
    let n = |k: &str| v.get(k).and_then(|x| x.as_i64()).map(|x| x.to_string()).unwrap_or_else(|| "?".into());
    let opts = v
        .get("options")
        .and_then(|x| x.as_array())
        .map(|a| a.len())
        .unwrap_or(0);
    let applied = v
        .get("applied")
        .and_then(|x| x.as_i64())
        .map(|x| format!(" applied={x}"))
        .unwrap_or_default();
    format!(
        "threads={} default={} physical={} logical={} options={opts}档{applied}",
        n("threads"),
        n("default"),
        n("physical_guess"),
        n("logical")
    )
}

/// 测速结果一行摘要（日志用）
pub fn bench_brief(v: &serde_json::Value) -> String {
    let f = |k: &str| {
        v.get(k)
            .and_then(|x| x.as_f64())
            .map(|x| format!("{x}"))
            .or_else(|| v.get(k).and_then(|x| x.as_i64()).map(|x| x.to_string()))
            .unwrap_or_else(|| "?".into())
    };
    let provs = v
        .get("providers")
        .and_then(|x| x.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|x| x.as_str())
                .collect::<Vec<_>>()
                .join("+")
        })
        .unwrap_or_default();
    format!(
        "channel={} threads={} avg={}ms min={}ms runs={} providers=[{provs}]",
        v.get("channel").and_then(|x| x.as_str()).unwrap_or("?"),
        f("threads"),
        f("avg_ms"),
        f("min_ms"),
        f("runs")
    )
}


/// 查询 GPU 加速可行性：确保服务进程可达后请求 /gpu（不等检测模型就绪）
pub async fn vcr_gpu_status(app: &tauri::AppHandle) -> Result<VcrGpuStatus, String> {
    let client = http_client().await?;
    ensure_perf_ready(&client, app).await?;
    let base = vcr_base();
    let resp: serde_json::Value = client
        .get(format!("{base}/gpu"))
        .send()
        .await
        .map_err(|e| format!("调用识别服务失败: {e}"))?
        .json()
        .await
        .map_err(|e| format!("解析结果失败: {e}"))?;
    let s = gpu_status_from_value(&resp, true);
    perf_log(&format!("get_gpu_status | base={base} | {}", gpu_brief(&s)));
    Ok(s)
}

/// /gpu 响应 → VcrGpuStatus 映射（探测与切换共用）
fn gpu_status_from_value(resp: &serde_json::Value, running: bool) -> VcrGpuStatus {
    let gpu = resp
        .get("gpu")
        .and_then(|v| v.as_array())
        .map(|a| a.iter().filter_map(|x| x.as_str().map(|s| s.to_string())).collect())
        .unwrap_or_default();
    let available = resp
        .get("available")
        .and_then(|v| v.as_array())
        .map(|a| a.iter().filter_map(|x| x.as_str().map(|s| s.to_string())).collect())
        .unwrap_or_default();
    VcrGpuStatus {
        running,
        use_gpu: resp.get("use_gpu").and_then(|v| v.as_bool()).unwrap_or(false),
        provider: resp.get("provider").and_then(|v| v.as_str()).unwrap_or("cpu").to_string(),
        gpu,
        available,
        batch_max: resp.get("batch_max").and_then(|v| v.as_u64()).unwrap_or(8) as usize,
        forced_cpu: resp.get("forced_cpu").and_then(|v| v.as_bool()).unwrap_or(false),
        sessions: resp
            .get("sessions")
            .and_then(|v| v.as_object())
            .map(|m| {
                m.iter()
                    .map(|(k, v)| {
                        let list = v
                            .as_array()
                            .map(|a| {
                                a.iter()
                                    .filter_map(|x| x.as_str().map(|s| s.to_string()))
                                    .collect()
                            })
                            .unwrap_or_default();
                        (k.clone(), list)
                    })
                    .collect()
            })
            .unwrap_or_default(),
    }
}

/// FEAT-051：GPU 加速开关（开 = GPU 优先 / 关 = 强制 CPU），返回切换后状态
pub async fn vcr_set_gpu(app: &tauri::AppHandle, enabled: bool) -> Result<VcrGpuStatus, String> {
    let t0 = Instant::now();
    perf_log(&format!("set_gpu 请求 | enabled={enabled}"));
    let client = http_client().await?;
    ensure_perf_ready(&client, app).await?;
    let base = vcr_base();
    let resp = client
        .post(format!("{base}/gpu"))
        .json(&serde_json::json!({ "enabled": enabled }))
        .send()
        .await
        .map_err(|e| format!("调用识别服务失败: {e}"))?;
    let status = resp.status();
    let v: serde_json::Value = resp
        .json()
        .await
        .map_err(|e| format!("解析结果失败: {e}"))?;
    if !status.is_success() {
        // 旧版本服务只有 GET /gpu → POST 会 405：提示重启
        let detail = v.get("detail").and_then(|x| x.as_str()).unwrap_or("切换失败");
        perf_log(&format!("set_gpu 失败 | HTTP {} | {detail}", status.as_u16()));
        return Err(format!(
            "{detail}（若为 Method Not Allowed，说明识别服务是旧版本，请重启应用自动升级）"
        ));
    }
    let s = gpu_status_from_value(&v, true);
    perf_log(&format!(
        "set_gpu 完成 | 耗时 {}ms | {}",
        t0.elapsed().as_millis(),
        gpu_brief(&s)
    ));
    Ok(s)
}

/// 人脸模型档位候选清单（高精度/轻量：是否已下载 / 当前生效 / 会话实测事实）
///
/// 自愈：性能设置链路走 ensure_perf_ready（只探“进程可达”，不校版本）——
/// 应用升级后服务还是旧进程时，本端点会 404。遇到这种情况就调一次
/// ensure_service_ready（带版本校验，会 POST /shutdown 重启服务）再重试一次，
/// 而不是把“请重启应用”抛给用户（实测：这一来一回白花半小时排查，见 BUG-2026-1001-017）。
pub async fn vcr_face_tier_info(app: &tauri::AppHandle) -> Result<serde_json::Value, String> {
    let client = http_client().await?;
    ensure_perf_ready(&client, app).await?;
    let base = vcr_base();
    let get = |base: String| {
        let client = client.clone();
        async move {
            let resp = client
                .get(format!("{base}/face/tiers"))
                .send()
                .await
                .map_err(|e| format!("调用识别服务失败: {e}"))?;
            let status = resp.status();
            let v: serde_json::Value = resp
                .json()
                .await
                .map_err(|e| format!("解析结果失败: {e}"))?;
            Ok::<(reqwest::StatusCode, serde_json::Value), String>((status, v))
        }
    };
    let (mut status, mut v) = get(base.clone()).await?;
    if status == reqwest::StatusCode::NOT_FOUND {
        perf_log("face_tiers 命中 404（服务版本过旧）→ 触发服务重启后重试");
        ensure_service_ready(&client, app, true).await?;
        let (s2, v2) = get(vcr_base()).await?;
        status = s2;
        v = v2;
    }
    if !status.is_success() {
        perf_log(&format!("face_tiers 失败 | HTTP {}", status.as_u16()));
        return Err(format!(
            "识别服务不包含人脸档位端点（HTTP {}）；已尝试重启服务仍失败，请重启应用",
            status.as_u16()
        ));
    }
    perf_log(&format!(
        "face_tiers | current={} | {}",
        v.get("current").and_then(|x| x.as_str()).unwrap_or("?"),
        models_brief(&v)
    ));
    Ok(v)
}

/// 切换人脸模型档位（未下载 / 未知档位 → 提取服务端 detail 报错）
///
/// 注意：换档 = 换人脸向量空间，切换后扫描会被 meta.emb_model 守卫拦下，
/// 需要用户先去「人物」页执行「重建人物库」——前端二次确认里已写明。
pub async fn vcr_set_face_tier(
    app: &tauri::AppHandle,
    tier: &str,
) -> Result<serde_json::Value, String> {
    let t0 = Instant::now();
    perf_log(&format!("face_tier 切换请求 | tier={tier}"));
    let client = http_client().await?;
    ensure_perf_ready(&client, app).await?;
    let post = |base: String, tier: String| {
        let client = client.clone();
        async move {
            let resp = client
                .post(format!("{base}/face/tier"))
                .json(&serde_json::json!({ "name": tier }))
                .send()
                .await
                .map_err(|e| format!("调用识别服务失败: {e}"))?;
            let status = resp.status();
            let v: serde_json::Value = resp
                .json()
                .await
                .map_err(|e| format!("解析结果失败: {e}"))?;
            Ok::<(reqwest::StatusCode, serde_json::Value), String>((status, v))
        }
    };
    let (mut status, mut v) = post(vcr_base(), tier.to_string()).await?;
    if status == reqwest::StatusCode::NOT_FOUND {
        perf_log("face_tier 命中 404（服务版本过旧）→ 触发服务重启后重试");
        ensure_service_ready(&client, app, true).await?;
        let (s2, v2) = post(vcr_base(), tier.to_string()).await?;
        status = s2;
        v = v2;
    }
    if !status.is_success() {
        let detail = v
            .get("detail")
            .and_then(|x| x.as_str())
            .unwrap_or("切换失败");
        perf_log(&format!("face_tier 失败 | HTTP {} | {detail}", status.as_u16()));
        return Err(detail.to_string());
    }
    perf_log(&format!(
        "face_tier 完成（后台加载中）| 耗时 {}ms | current={}",
        t0.elapsed().as_millis(),
        v.get("current").and_then(|x| x.as_str()).unwrap_or(tier)
    ));
    Ok(v)
}

/// FEAT-136：加速分配现状（每通道被分到哪个设备 + 实际生效设备 + 组件状态）。
///
/// 与 `/accel` 一一对应。只读：服务端不触发编译（与 /health 同口径）。
pub async fn vcr_accel(app: &tauri::AppHandle) -> Result<serde_json::Value, String> {
    let client = http_client().await?;
    ensure_perf_ready(&client, app).await?;
    let base = vcr_base();
    let resp = client
        .get(format!("{base}/accel"))
        .send()
        .await
        .map_err(|e| format!("调用识别服务失败: {e}"))?;
    let status = resp.status();
    let v: serde_json::Value = resp
        .json()
        .await
        .map_err(|e| format!("解析结果失败: {e}"))?;
    if !status.is_success() {
        let detail = v.get("detail").and_then(|x| x.as_str()).unwrap_or("获取失败");
        return Err(detail.to_string());
    }
    Ok(v)
}

/// BUG-2026-1204-003 / FEAT-237c：钉住 DirectML 用的显卡（None = 自动按显存挑独显）。
///
/// 为什么要有这个命令：自动规则只能保证「优先独显」，双卡机器上用户可能想指定另一块。
/// 建会话时才能定 device_id，所以服务端会清会话重建（同 /accel，立即返回）。
///
/// 错误处理守 vision::classify_paths 的同一条纪律（BUG-2026-1204-002）：
/// 先取 status + 响应体，非 2xx 把服务端 detail 原文抛出去，不裸 `.json()`。
pub async fn vcr_set_dml_device(
    app: &tauri::AppHandle,
    device_id: Option<i64>,
) -> Result<serde_json::Value, String> {
    let client = http_client().await?;
    ensure_perf_ready(&client, app).await?;
    let base = vcr_base();
    let body = serde_json::json!({ "device_id": device_id });
    let resp = client
        .post(format!("{base}/accel/dml_device"))
        .json(&body)
        .send()
        .await
        .map_err(|e| format!("调用识别服务失败: {e}"))?;
    let status = resp.status();
    let text = resp
        .text()
        .await
        .map_err(|e| format!("读取响应失败: {e}"))?;
    if !status.is_success() {
        let snip: String = text.chars().take(300).collect();
        return Err(format!(
            "切换显卡失败（HTTP {}）：{snip}",
            status.as_u16()
        ));
    }
    serde_json::from_str(&text).map_err(|e| {
        let snip: String = text.chars().take(200).collect();
        format!("解析结果失败: {e}；响应：{snip}")
    })
}

/// FEAT-136：写入加速分配（enabled=true 且不就给 channels 时用服务端推荐分配）。
///
/// 旧服务没有 /accel（回 404）→ 拉起新版后重试一次，与 FEAT-133 的 /clip_runtime 同策略。
pub async fn vcr_set_accel(
    app: &tauri::AppHandle,
    enabled: bool,
    channels: Option<serde_json::Value>,
) -> Result<serde_json::Value, String> {
    let t0 = Instant::now();
    perf_log(&format!("accel 切换请求 | enabled={enabled}"));
    let client = http_client().await?;
    ensure_perf_ready(&client, app).await?;
    let post = |base: String| {
        let client = client.clone();
        let body = serde_json::json!({ "enabled": enabled, "channels": channels });
        async move {
            let resp = client
                .post(format!("{base}/accel"))
                .json(&body)
                .send()
                .await
                .map_err(|e| format!("调用识别服务失败: {e}"))?;
            let status = resp.status();
            let v: serde_json::Value = resp
                .json()
                .await
                .map_err(|e| format!("解析结果失败: {e}"))?;
            Ok::<(reqwest::StatusCode, serde_json::Value), String>((status, v))
        }
    };
    let (mut status, mut v) = post(vcr_base()).await?;
    if status == reqwest::StatusCode::NOT_FOUND {
        perf_log("accel 命中 404（服务版本过旧）→ 触发服务重启后重试");
        ensure_service_ready(&client, app, true).await?;
        let (s2, v2) = post(vcr_base()).await?;
        status = s2;
        v = v2;
    }
    if !status.is_success() {
        let detail = v.get("detail").and_then(|x| x.as_str()).unwrap_or("切换失败");
        perf_log(&format!("accel 失败 | HTTP {} | {detail}", status.as_u16()));
        return Err(detail.to_string());
    }
    // 注意：这里是**请求已接受**，四条通道在后台重建（NPU 编译可达秒级）。
    // UI 必须读 effective 才知道“真的生效没”，不能把这个返回值当结果。
    perf_log(&format!(
        "accel 完成（后台重建中）| 耗时 {}ms",
        t0.elapsed().as_millis()
    ));
    Ok(v)
}

/// FEAT-051：语义模型档位候选清单（含是否已下载 / 当前生效 / 会话实测事实）
pub async fn vcr_list_models(app: &tauri::AppHandle) -> Result<serde_json::Value, String> {
    let client = http_client().await?;
    ensure_perf_ready(&client, app).await?;
    let base = vcr_base();
    let resp = client
        .get(format!("{base}/models"))
        .send()
        .await
        .map_err(|e| format!("调用识别服务失败: {e}"))?;
    let status = resp.status();
    let v: serde_json::Value = resp
        .json()
        .await
        .map_err(|e| format!("解析结果失败: {e}"))?;
    if !status.is_success() {
        perf_log(&format!("list_models 失败 | HTTP {}", status.as_u16()));
        return Err(format!(
            "识别服务不含模型清单端点（服务版本过旧，请重启应用）: HTTP {}",
            status.as_u16()
        ));
    }
    perf_log(&format!("list_models | base={base} | {}", models_brief(&v)));
    Ok(v)
}

/// FEAT-051：切换语义模型档位（文件未下载 / 未知档位 → 提取服务端 detail 报错）
pub async fn vcr_set_model(app: &tauri::AppHandle, model: &str) -> Result<serde_json::Value, String> {
    let t0 = Instant::now();
    perf_log(&format!("set_model 请求 | model={model}"));
    let client = http_client().await?;
    ensure_perf_ready(&client, app).await?;
    let base = vcr_base();
    let resp = client
        .post(format!("{base}/model"))
        .json(&serde_json::json!({ "name": model }))
        .send()
        .await
        .map_err(|e| format!("调用识别服务失败: {e}"))?;
    let status = resp.status();
    let v: serde_json::Value = resp
        .json()
        .await
        .map_err(|e| format!("解析结果失败: {e}"))?;
    if !status.is_success() {
        let detail = v
            .get("detail")
            .and_then(|x| x.as_str())
            .unwrap_or("切换失败");
        perf_log(&format!("set_model 失败 | HTTP {} | {detail}", status.as_u16()));
        return Err(detail.to_string());
    }
    perf_log(&format!(
        "set_model 完成（后台加载中）| 耗时 {}ms | {}",
        t0.elapsed().as_millis(),
        models_brief(&v)
    ));
    Ok(v)
}

/// v6：CPU 线程数现状（/threads）—— 当前/默认/物理核推测/可选档，供「性能设置」展示
pub async fn vcr_threads_status(app: &tauri::AppHandle) -> Result<serde_json::Value, String> {
    let client = http_client().await?;
    ensure_perf_ready(&client, app).await?;
    let base = vcr_base();
    let resp = client
        .get(format!("{base}/threads"))
        .send()
        .await
        .map_err(|e| format!("调用识别服务失败: {e}"))?;
    let status = resp.status();
    let v: serde_json::Value = resp.json().await.map_err(|e| format!("解析结果失败: {e}"))?;
    if !status.is_success() {
        perf_log(&format!("get_threads 失败 | HTTP {}", status.as_u16()));
        return Err(format!("识别服务不支持线程设置（版本过旧，请重启应用）: HTTP {}", status.as_u16()));
    }
    perf_log(&format!("get_threads | base={base} | {}", threads_brief(&v)));
    Ok(v)
}

/// v6：设置 CPU 线程数（越界由服务端夹紧）；切换后会后台重建会话
pub async fn vcr_set_threads(app: &tauri::AppHandle, threads: i64) -> Result<serde_json::Value, String> {
    let t0 = Instant::now();
    perf_log(&format!("set_threads 请求 | threads={threads}"));
    let client = http_client().await?;
    ensure_perf_ready(&client, app).await?;
    let base = vcr_base();
    let resp = client
        .post(format!("{base}/threads"))
        .json(&serde_json::json!({ "threads": threads }))
        .send()
        .await
        .map_err(|e| format!("调用识别服务失败: {e}"))?;
    let status = resp.status();
    let v: serde_json::Value = resp.json().await.map_err(|e| format!("解析结果失败: {e}"))?;
    if !status.is_success() {
        let detail = v.get("detail").and_then(|x| x.as_str()).unwrap_or("设置失败");
        perf_log(&format!("set_threads 失败 | HTTP {} | {detail}", status.as_u16()));
        return Err(detail.to_string());
    }
    perf_log(&format!(
        "set_threads 完成（后台重建会话）| 耗时 {}ms | {}",
        t0.elapsed().as_millis(),
        threads_brief(&v)
    ));
    Ok(v)
}

/// FEAT-053：固定张量测速（CPU/GPU 真实加速比一键对比）。
/// 可能触发模型加载与数十次推理（秒级耗时），用每请求独立长超时（共享客户端 15s 不够）。
pub async fn vcr_benchmark(
    app: &tauri::AppHandle,
    runs: u32,
    warmup: u32,
    channel: &str,
) -> Result<serde_json::Value, String> {
    let t0 = Instant::now();
    perf_log(&format!(
        "benchmark 请求 | channel={channel} runs={runs} warmup={warmup}"
    ));
    let client = http_client().await?;
    ensure_perf_ready(&client, app).await?;
    let base = vcr_base();
    let resp = client
        .post(format!("{base}/benchmark"))
        .timeout(Duration::from_secs(60))
        .json(&serde_json::json!({ "runs": runs, "warmup": warmup, "channel": channel }))
        .send()
        .await
        .map_err(|e| format!("调用识别服务失败: {e}"))?;
    let status = resp.status();
    let v: serde_json::Value = resp
        .json()
        .await
        .map_err(|e| format!("解析结果失败: {e}"))?;
    if !status.is_success() {
        let detail = v
            .get("detail")
            .and_then(|x| x.as_str())
            .unwrap_or("测速失败");
        perf_log(&format!("benchmark 失败 | HTTP {} | {detail}", status.as_u16()));
        return Err(detail.to_string());
    }
    perf_log(&format!(
        "benchmark 完成 | 耗时 {}ms | {}",
        t0.elapsed().as_millis(),
        bench_brief(&v)
    ));
    Ok(v)
}

async fn http_client() -> Result<reqwest::Client, String> {
    reqwest::Client::builder()
        .timeout(Duration::from_secs(15))
        .build()
        .map_err(|e| format!("创建 HTTP 客户端失败: {e}"))
}

/// Python 微服务目录（项目根/python）
fn project_python_dir() -> std::path::PathBuf {
    // 收口到 devpath：release 下返回空路径，绝不把构建机绝对路径带进二进制
    // （BUG-2026-1013-001，详见 devpath.rs 模块文档）。
    crate::devpath::dev_project_dir().join("python")
}

/// 将微服务返回的单条结果解析为 VisionResult（兼容成功/失败两种形态）
fn parse_item(item: &serde_json::Value) -> VisionResult {
    let path = item
        .get("path")
        .and_then(|v| v.as_str())
        .unwrap_or_default()
        .to_string();
    let file_name = match item.get("file_name").and_then(|v| v.as_str()) {
        Some(n) => n.to_string(),
        None => Path::new(&path)
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default(),
    };

    if let Some(err) = item.get("error").and_then(|v| v.as_str()) {
        return VisionResult {
            file_name,
            path,
            category: String::new(),
            sub_category: String::new(),
            label: String::new(),
            confidence: 0.0,
            top3: Vec::new(),
            person_ids: Vec::new(),
            person_count: 0,
            person_partial: false,
            eyes_closed_ratio: -1.0,
            face_blur_avg: -1.0,
            elapsed_ms: 0.0,
            error: Some(err.to_string()),
        };
    }

    let top3 = item
        .get("top3")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .map(|t| VisionTopItem {
                    category: t
                        .get("category")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string(),
                    label: t
                        .get("label")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string(),
                    confidence: t.get("confidence").and_then(|v| v.as_f64()).unwrap_or(0.0),
                })
                .collect()
        })
        .unwrap_or_default();

    VisionResult {
        file_name,
        path,
        category: item
            .get("category")
            .and_then(|v| v.as_str())
            .unwrap_or("other")
            .to_string(),
        sub_category: item
            .get("sub_category")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        label: item
            .get("top3")
            .and_then(|v| v.as_array())
            .and_then(|a| a.first())
            .and_then(|t| t.get("label"))
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
        confidence: item.get("confidence").and_then(|v| v.as_f64()).unwrap_or(0.0),
        top3,
        person_ids: item
            .get("person_ids")
            .and_then(|v| v.as_array())
            .map(|a| {
                a.iter()
                    .filter_map(|x| x.as_str().map(|s| s.to_string()))
                    .collect()
            })
            .unwrap_or_default(),
        person_count: item
            .get("person_count")
            .and_then(|v| v.as_u64())
            .unwrap_or(0) as usize,
        person_partial: item
            .get("person_partial")
            .and_then(|v| v.as_bool())
            .unwrap_or(false),
        eyes_closed_ratio: item
            .get("eyes_closed_ratio")
            .and_then(|v| v.as_f64())
            .unwrap_or(-1.0),
        face_blur_avg: item
            .get("face_blur_avg")
            .and_then(|v| v.as_f64())
            .unwrap_or(-1.0),
        elapsed_ms: item.get("elapsed_ms").and_then(|v| v.as_f64()).unwrap_or(0.0),
        error: None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_collect_images_skips_hidden() {
        let dir = format!("{}/../test_fixture_photos", env!("CARGO_MANIFEST_DIR"));
        if !Path::new(&dir).is_dir() {
            eprintln!("跳过：无测试图片目录 {dir}");
            return;
        }
        let photos = collect_images(&dir).expect("collect 应成功");
        // 6 张 fixture（.hidden 目录被跳过）
        assert_eq!(photos.len(), 6, "got: {photos:?}");
        assert!(photos.iter().all(|p| !p.contains(".hidden")));
    }

    #[test]
    fn test_project_python_dir() {
        let dir = project_python_dir();
        assert!(dir.ends_with("python"), "got: {}", dir.display());
        assert!(dir.join("server.py").exists(), "server.py 应存在");
    }

    /// BUG-2026-0918-002：候选解释器必须首选项目自带 venv。
    /// 直接用 PATH 上的 `python` 会踩 Microsoft Store 应用执行别名占位符。
    #[test]
    fn test_python_candidates_prefers_project_venv() {
        let c = python_candidates();
        let first = c[0].to_string_lossy().to_lowercase();
        assert!(
            first.contains(".venv-vcr"),
            "首个候选应为项目 venv，实际 {}",
            c[0].display()
        );
        assert!(c.iter().any(|p| p.to_string_lossy() == "python"));
    }

    /// 不存在的路径不能蒙混过关（否则会拿个不存在的 exe 去 spawn）
    #[test]
    fn test_probe_interpreter_rejects_missing_path() {
        let missing = project_python_dir()
            .join(".venv-vcr")
            .join("Scripts")
            .join("__definitely_not_here__.exe");
        assert!(probe_interpreter(&missing, INTERP_PROBE).is_err());
    }

    /// venv 存在时，解析结果必须就是它（本机验证；无 venv 的机器跳过）
    #[test]
    fn test_resolve_prefers_venv_when_present() {
        let venv = python_candidates()[0].clone();
        if !venv.is_file() {
            eprintln!("跳过：本机未创建 {}", venv.display());
            return;
        }
        let got = resolve_python_interpreter().expect("venv 存在时应能解析出解释器");
        assert_eq!(got, venv, "应优先选择项目自带 venv");
    }

    /// BUG-2026-0928-001：PID 复用防护的两个纯函数判据。
    /// 本机实测现场：vcr-instance.json 记着 pid=20240，而该 PID 当时已被 QQ.exe 占用，
    /// `pid_alive` 恒 true → 收养等待 90s → 超时保留 → 服务永远起不来。
    #[test]
    fn test_parse_tasklist_image_recognizes_foreign_process() {
        // tasklist /NH 的真实数据行（多空格分隔，首列为映像名）
        let line = "QQ.exe                       20240 Console                   13    154,320 K";
        assert_eq!(parse_tasklist_image(line).as_deref(), Some("QQ.exe"));
        let line2 = "vcr-server.exe                12345 Console                    1     90,120 K";
        assert_eq!(parse_tasklist_image(line2).as_deref(), Some("vcr-server.exe"));
        let line3 = "python.exe                     8888 Console                    1    210,000 K";
        assert_eq!(parse_tasklist_image(line3).as_deref(), Some("python.exe"));
    }

    /// 「无匹配任务」的提示行不是数据行，绝不能当成映像名——
    /// 否则「进程不存在」会被误判成「进程存在且是别的东西」。
    #[test]
    fn test_parse_tasklist_image_rejects_no_match_and_empty() {
        assert_eq!(parse_tasklist_image("信息: 没有运行的任务匹配指定标准。"), None);
        assert_eq!(parse_tasklist_image("INFO: No tasks are running which match the specified criteria."), None);
        assert_eq!(parse_tasklist_image(""), None);
        assert_eq!(parse_tasklist_image("   \n  \n"), None);
    }

    // ------------------------------------------------------------------
    // 内置模型「只补缺失」的种子逻辑（BUG-2026-1122-001）
    // ------------------------------------------------------------------

    /// 造一个本次进程专用、不会与其他测试撞车的临时目录（不含新依赖）
    fn unique_tmp_dir(tag: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let dir = std::env::temp_dir().join(format!(
            "pms-vision-{tag}-{}-{nanos}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("临时目录应可创建");
        dir
    }

    /// 第一次把内置模型全部补进来；第二次必须一个都不再动（幂等）
    #[test]
    fn seed_missing_models_fills_only_missing_and_is_idempotent() {
        let root = unique_tmp_dir("seed-idempotent");
        let src = root.join("src");
        let dst = root.join("dst");
        std::fs::create_dir_all(src.join("chinese-clip").join("onnx")).unwrap();
        std::fs::write(src.join("top.txt"), b"top-level").unwrap();
        std::fs::write(
            src.join("chinese-clip").join("onnx").join("model_fp16.onnx"),
            b"nested-bytes",
        )
        .unwrap();

        let first = seed_missing_models(&src, &dst);
        assert_eq!(
            first.linked + first.copied,
            2,
            "首轮应补入 2 个缺失文件: {first:?}"
        );
        assert_eq!(first.failed, 0, "首轮不应有失败: {first:?}");

        let second = seed_missing_models(&src, &dst);
        assert_eq!(second.linked, 0, "第二轮不得再硬链接: {second:?}");
        assert_eq!(second.copied, 0, "第二轮不得再复制: {second:?}");
        assert!(second.kept >= 2, "已存在文件应计入 kept: {second:?}");

        // 内容与源一致（硬链接与复制都应该一致）
        assert_eq!(
            std::fs::read(dst.join("top.txt")).unwrap(),
            b"top-level".to_vec()
        );
        assert_eq!(
            std::fs::read(
                dst.join("chinese-clip")
                    .join("onnx")
                    .join("model_fp16.onnx")
            )
            .unwrap(),
            b"nested-bytes".to_vec()
        );

        let _ = std::fs::remove_dir_all(&root);
    }

    /// 用户目录里已有的同名文件是用户版本，绝不能被安装包里的旧档覆盖
    #[test]
    fn seed_missing_models_keeps_user_file_with_same_name() {
        let root = unique_tmp_dir("seed-keep-user");
        let src = root.join("src");
        let dst = root.join("dst");
        std::fs::create_dir_all(&src).unwrap();
        std::fs::create_dir_all(&dst).unwrap();
        std::fs::write(src.join("current_clip.json"), b"bundled-old").unwrap();
        std::fs::write(src.join("fresh.onnx"), b"bundled-new").unwrap();
        std::fs::write(dst.join("current_clip.json"), b"user-version").unwrap();

        let stats = seed_missing_models(&src, &dst);
        assert_eq!(
            stats.kept, 1,
            "同名已存在文件应计入 kept: {stats:?}"
        );
        assert_eq!(
            stats.linked + stats.copied,
            1,
            "只应补入那个缺失文件: {stats:?}"
        );
        assert_eq!(
            std::fs::read(dst.join("current_clip.json")).unwrap(),
            b"user-version".to_vec(),
            "用户版本被覆盖等于静默降级"
        );

        let _ = std::fs::remove_dir_all(&root);
    }

    /// 用户删掉某个档位后，下次启动会被种子里重新补回（自愈）
    #[test]
    fn seed_missing_models_relinks_deleted_file() {
        let root = unique_tmp_dir("seed-relink");
        let src = root.join("src");
        let dst = root.join("dst");
        std::fs::create_dir_all(src.join("sub")).unwrap();
        std::fs::write(src.join("sub").join("a.onnx"), b"a-bytes").unwrap();
        std::fs::write(src.join("b.onnx"), b"b-bytes").unwrap();

        let first = seed_missing_models(&src, &dst);
        assert_eq!(first.linked + first.copied, 2, "首轮应补入 2 个: {first:?}");

        std::fs::remove_file(dst.join("b.onnx")).unwrap();
        let second = seed_missing_models(&src, &dst);
        assert_eq!(
            second.linked + second.copied,
            1,
            "被删的文件应重新补回: {second:?}"
        );
        assert!(dst.join("b.onnx").is_file(), "被删文件未重新出现");
        assert!(
            dst.join("sub").join("a.onnx").is_file(),
            "未被删除的文件不得因再次 seed 而丢失"
        );

        let _ = std::fs::remove_dir_all(&root);
    }

    /// 运行期会被改写的配置类文件必须**复制**而不是硬链接：硬链接共享同一个文件
    /// 对象的安全描述符与只读属性，从只读安装目录（MSI 装到 Program Files）链进
    /// 用户目录后，应用改写配置仍会被拒（BUG-2026-1122-001 的伴随坑）。
    #[test]
    fn seed_missing_models_copies_mutable_configs_instead_of_linking() {
        let root = unique_tmp_dir("seed-copy-config");
        let src = root.join("src");
        let dst = root.join("dst");
        std::fs::create_dir_all(&src).unwrap();
        std::fs::write(src.join("current_clip.json"), b"bundled-old").unwrap();
        std::fs::write(src.join("w600k_r50.onnx"), b"model-bytes").unwrap();

        let stats = seed_missing_models(&src, &dst);
        assert_eq!(
            stats.linked + stats.copied,
            2,
            "两个缺失文件都应补入: {stats:?}"
        );

        // 目标是独立副本：改写目标不得回流到源文件（硬链接会同时改到 src）
        std::fs::write(dst.join("current_clip.json"), b"user-changed").unwrap();
        assert_eq!(
            std::fs::read(src.join("current_clip.json")).unwrap(),
            b"bundled-old".to_vec(),
            "配置类文件必须是复制而非硬链接，否则改写会回流到安装目录源文件"
        );
        assert_eq!(
            std::fs::read(dst.join("w600k_r50.onnx")).unwrap(),
            b"model-bytes".to_vec(),
            "模型二进制内容应与源一致"
        );

        let _ = std::fs::remove_dir_all(&root);
    }

    /// 目标所在目录里不得残留 `.seedtmp` 临时文件
    fn assert_no_seedtmp(dir: &Path) {
        let leftovers: Vec<String> = std::fs::read_dir(dir)
            .expect("应能读取目录")
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .filter(|n| n.ends_with(".seedtmp"))
            .collect();
        assert!(leftovers.is_empty(), "残留临时文件: {leftovers:?}");
    }

    /// 种子复制必须做到「目标处要么是完整文件、要么根本不存在」：
    /// 先复制到 `dst.seedtmp` 再原子改名，成功后不留临时文件；
    /// 覆盖已存在的目标同样成功（Windows 上 rename 是原子替换）。
    #[test]
    fn copy_atomic_moves_content_and_leaves_no_temp() {
        let root = unique_tmp_dir("copy-atomic");
        let src = root.join("src.bin");
        let dst = root.join("dst.bin");
        std::fs::write(&src, b"first-payload").unwrap();

        copy_atomic(&src, &dst).expect("首次复制应成功");
        assert_eq!(
            std::fs::read(&dst).unwrap(),
            std::fs::read(&src).unwrap(),
            "目标内容必须与源一致"
        );
        assert_no_seedtmp(&root);

        // 覆盖场景：目标已存在时 rename 必须能原子替换，而不是失败
        std::fs::write(&src, b"second-payload").unwrap();
        copy_atomic(&src, &dst).expect("覆盖已存在目标也应成功");
        assert_eq!(
            std::fs::read(&dst).unwrap(),
            std::fs::read(&src).unwrap(),
            "已存在的目标必须被新内容整体替换"
        );
        assert_no_seedtmp(&root);

        let _ = std::fs::remove_dir_all(&root);
    }

    /// 实例记录解析：新格式带 wait_fails；旧格式（升级前写入的）必须按 0 兼容
    #[test]
    fn test_parse_instance_json_backward_compatible() {
        assert_eq!(parse_instance_json(r#"{"pid":20240,"port":18765,"wait_fails":2}"#), Some((20240, 18765, 2)));
        assert_eq!(parse_instance_json(r#"{"pid":20240,"port":18765}"#), Some((20240, 18765, 0)));
        assert_eq!(parse_instance_json("not json"), None);
        assert_eq!(parse_instance_json(r#"{"port":18765}"#), None);
    }
}

/// FEAT-SEM 语义退避的回归测试（BUG-2026-0920-008）
#[cfg(test)]
mod semantic_backoff_tests {
    use super::*;

    /// 回归用例互斥锁：`SEMANTIC_DOWN_AT` 是**进程级全局**，下面两个用例都会改它。
    /// 并行跑时 `not_ready_must_not_enter_backoff` 刚 clear 的标记会被
    /// `fatal_error_enters_backoff` 重新 mark，表现为随机 FAILED（与实现无关的测试竞态）。
    /// 只给「写全局」的用例加锁，不动被测逻辑。
    static BACKOFF_TEST_LOCK: Mutex<()> = Mutex::new(());

    /// 回归：CLIP **强制未就绪**（503「加载中」）必须判为可重试，不得进入退避窗口
    ///
    /// 旧实现「任何失败都 mark_semantic_down」，于是重启后 CLIP 首次加载期的一次 503
    /// 就把整条语义链路锁死 180s——表现正是「向量明明在库里，却一条都搜不出来」。
    #[test]
    fn not_ready_must_not_enter_backoff() {
        let _guard = BACKOFF_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let zh = http_failure_err(reqwest::StatusCode::SERVICE_UNAVAILABLE, "CLIP 模型加载中");
        assert!(is_retryable_err(&zh), "503 加载中必须判为可重试: {zh}");
        assert!(!should_enter_backoff(&zh), "可重试错误不得进退避: {zh}");

        // 非 503 但带明确加载语义（英文）同样要认
        let en = http_failure_err(reqwest::StatusCode::INTERNAL_SERVER_ERROR, "model loading");
        assert!(is_retryable_err(&en), "英文 loading 也必须认: {en}");

        // 端到端：强制未就绪后，语义链路必须仍可用
        clear_semantic_down();
        note_semantic_failure(&zh);
        assert!(
            !semantic_backoff_active(),
            "可重试失败之后不得处于退避中（CLIP 强制未就绪不得进长时间退避）"
        );
        assert!(semantic_backoff_remaining().is_none());
    }

    /// 确定性失败仍须进退避，否则每次搜索都要白等连接超时
    #[test]
    fn fatal_error_enters_backoff() {
        let _guard = BACKOFF_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let missing = http_failure_err(reqwest::StatusCode::NOT_FOUND, "模型缺失");
        assert!(!is_retryable_err(&missing), "{missing}");
        assert!(should_enter_backoff(&missing));

        // 端口不通（连接层失败）不带可重试前缀 → 进退避
        let conn = "调用 embedding 服务失败: error sending request for url";
        assert!(should_enter_backoff(conn));
        clear_semantic_down();
        note_semantic_failure(&missing);
        assert!(semantic_backoff_active(), "确定性失败必须进退避");
        assert!(semantic_backoff_remaining().is_some());
        clear_semantic_down();
    }

    /// 回归 BUG-2026-1026-001：503「整图缺失」不是加载中，绝不能按 1s/2s/4s 反复重试
    ///
    /// 模型文件不在磁盘上时重试不会自愈；必须立即返回确定性错误，让前端弹「下载模型」。
    #[test]
    fn missing_model_503_is_not_retryable() {
        let detail = "CLIP 未就绪: 整图缺失: C:/vcr/models/chinese-clip/onnx/model_fp16.onnx";
        assert!(is_model_missing_detail(detail));
        let err = http_failure_err(reqwest::StatusCode::SERVICE_UNAVAILABLE, detail);
        assert!(!is_retryable_err(&err), "模型缺失不得标为可重试: {err}");
        assert!(should_enter_backoff(&err));
        assert!(!is_not_ready(reqwest::StatusCode::SERVICE_UNAVAILABLE, detail));

        // 真正的「加载中」仍必须可重试（不能一刀切把 503 全判死）
        assert!(is_not_ready(reqwest::StatusCode::SERVICE_UNAVAILABLE, "CLIP 模型加载中"));
        assert!(!is_model_missing_detail("CLIP 模型加载中"));
    }

    /// 退避窗口必须足够短：服务恢复后自动回归，而不是让用户干等数分钟
    #[test]
    fn backoff_ttl_is_short() {
        assert!(
            SEMANTIC_DOWN_TTL <= Duration::from_secs(30),
            "退避窗口过长 = 「一次抖动丢掉几分钟的语义检索」: {SEMANTIC_DOWN_TTL:?}"
        );
    }

    /// detail 提取：FastAPI 错误体取 detail / 非 JSON 退回原文 / 压平换行 / 超长截断
    #[test]
    fn extract_detail_handles_bodies() {
        assert_eq!(extract_detail(r#"{"detail":"模型缺失"}"#), "模型缺失");
        assert_eq!(extract_detail("plain text"), "plain text");
        // JSON 转义换行 → 解码后是真换行 → 压平成空格
        assert_eq!(extract_detail("{\"detail\":\"a\\nb\"}"), "a b");
        let long = "x".repeat(400);
        assert!(
            extract_detail(&long).chars().count() <= 301,
            "超长 detail 必须被截断"
        );
    }
}

// ---------------------------------------------------------------------------
// 语义搜索（FEAT-SEM）：Chinese-CLIP embedding 客户端
// 解耦原则与分类通道一致：本模块只是 HTTP 客户端，模型生命周期由微服务管理；
// CLIP 为可选通道——服务未就绪时调用方（content.rs）静默降级，不报错。
// ---------------------------------------------------------------------------

/// 单张 embedding 结果（错误内联，与 VisionResult 同风格）
#[derive(Debug, Clone, Serialize)]
pub struct EmbedResult {
    /// 图片（缩略图编码输入对应）源图路径
    pub path: String,
    /// 512 维已归一化向量；解码失败为 None
    pub embedding: Option<Vec<f32>>,
    /// 单张失败原因
    pub error: Option<String>,
}

/// 批量 embedding 进度事件载荷（前端进度条，与 ClassifyProgress 同构）
#[derive(Debug, Clone, Serialize)]
pub struct EmbedProgress {
    pub current: usize,
    pub total: usize,
    pub done: usize,
    pub failed: usize,
}

/// 向 VCR 提交 JSON 并解析响应：**先判 HTTP 状态**，未就绪按 1s/2s/4s 退让重试
///
/// - 2xx → 返回解析后的 JSON
/// - 503「未就绪 / 加载中」→ 退让重试（最多 3 次）；最终错误带 `RETRYABLE_PREFIX`，
///   调用方据此**不进入退避**，只是本次搜索降级为纯关键词
/// - 其他非 2xx → 立即返回确定性错误（模型缺失 / 组件过期等），调用方进退避
/// - 连接层失败（端口不通 / 进程已退）→ 立即返回，不做无谓等待
///
/// 无论走哪条路径，真实原因都会写进 app.log——此前只落在 stderr，用户与排查者
/// 都看不到（BUG-2026-0920-008 的直接成因）。
async fn post_json_with_retry(
    client: &reqwest::Client,
    url: &str,
    body: &serde_json::Value,
    what: &str,
) -> Result<serde_json::Value, String> {
    // 退让间隔：第 1/2/3 次失败后分别等 1s / 2s / 4s（合计最多 7s）
    const DELAYS_MS: [u64; 3] = [1000, 2000, 4000];
    let mut last_err = String::new();
    for (attempt, delay_ms) in DELAYS_MS.iter().enumerate() {
        match client.post(url).json(body).send().await {
            Ok(resp) => {
                let status = resp.status();
                if status.is_success() {
                    return resp
                        .json::<serde_json::Value>()
                        .await
                        .map_err(|e| format!("解析 {what} 结果失败: {e}"));
                }
                let raw = resp.text().await.unwrap_or_default();
                let detail = extract_detail(&raw);
                crate::logger::log_warn(&format!("[embed] {what} HTTP {status} | {detail}"));
                let err = http_failure_err(status, &detail);
                // 确定性失败：不值得再等，直接把真实原因交给调用方
                if !is_retryable_err(&err) {
                    return Err(err);
                }
                last_err = err;
                crate::logger::log_info(&format!(
                    "[embed] {what} 第 {} 次未就绪，{}ms 后重试",
                    attempt + 1,
                    delay_ms
                ));
            }
            Err(e) => {
                let msg = format!("调用 embedding 服务失败: {e}");
                crate::logger::log_warn(&format!("[embed] {what} {msg}"));
                return Err(msg);
            }
        }
        tokio::time::sleep(Duration::from_millis(*delay_ms)).await;
    }
    Err(last_err)
}

/// 批量编码：图片路径 → 512 维归一化向量（Chinese-CLIP fp16，双塔 vision 侧）
///
/// 输入应为**缩略图**路径（256px 编码与原图向量质量差异可忽略，解码快 50~200ms/张），
/// 由调用方（content.rs `do_semantic` 分支）负责从 `photo_thumb_cache` 取映射并补齐缺失。
pub async fn embed_images_batch(
    paths: &[String],
    batch_size: usize,
    app: &tauri::AppHandle,
    cancel: Option<Arc<AtomicBool>>,
) -> Result<Vec<EmbedResult>, String> {
    if paths.is_empty() {
        return Ok(Vec::new());
    }
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(120))
        .build()
        .map_err(|e| format!("创建 HTTP 客户端失败: {e}"))?;
    ensure_service_ready(&client, app, false).await?;

    let batch = batch_size.max(1);
    let mut results: Vec<EmbedResult> = Vec::with_capacity(paths.len());
    let mut done = 0usize;
    let mut failed = 0usize;
    let mut bt = crate::scan_timing::BatchTiming::new("embed");

    for chunk in paths.chunks(batch) {
        // 收到停止请求 → 提前结束，保留已完成部分
        if cancel
            .as_ref()
            .map(|c| c.load(Ordering::SeqCst))
            .unwrap_or(false)
        {
            break;
        }
        let t_chunk = std::time::Instant::now();
        let resp = post_json_with_retry(
            &client,
            &format!("{}/embed_batch", vcr_base()),
            &serde_json::json!({ "paths": chunk }),
            "embed_batch",
        )
        .await?;
        let idx = bt.push(chunk.len(), t_chunk.elapsed().as_secs_f64() * 1000.0);
        if bt.should_log(idx) {
            crate::logger::log_info(&crate::scan_timing::render_batch_line(
                bt.label(), idx, paths.len().div_ceil(batch), chunk.len(),
                bt.spans_last_ms().unwrap_or(0.0),
            ));
        }

        let Some(items) = resp.get("results").and_then(|v| v.as_array()) else {
            // 2xx 却没有 results：响应结构不对（服务版本不匹配等）。显式报错而不是
            // 静默返回空列表——否则「索引在库里却搜不到」的根因会被悄悄吞掉。
            return Err("embedding 响应缺少 results（服务版本过旧？）".to_string());
        };
        for item in items {
            let path = item
                .get("path")
                .and_then(|x| x.as_str())
                .unwrap_or_default()
                .to_string();
            let embedding = item
                .get("embedding")
                .and_then(|x| x.as_array())
                .map(|a| a.iter().filter_map(|f| f.as_f64()).map(|f| f as f32).collect::<Vec<f32>>());
            let error = item
                .get("error")
                .and_then(|x| x.as_str())
                .map(|s| s.to_string());
            if embedding.is_some() {
                done += 1;
            } else {
                failed += 1;
            }
            results.push(EmbedResult { path, embedding, error });
        }

        let _ = app.emit(
            "embed-progress",
            EmbedProgress {
                current: results.len().min(paths.len()),
                total: paths.len(),
                done,
                failed,
            },
        );
    }

    crate::logger::log_info(&crate::scan_timing::render_batch_summary(
        bt.label(), &bt.summarize(),
    ));

    Ok(results)
}

/// 查询文本 → 512 维归一化向量（Chinese-CLIP 双塔 text 侧，单次 ~7ms@DML）
pub async fn embed_text_query(text: &str, app: &tauri::AppHandle) -> Result<Vec<f32>, String> {
    let mut out = embed_text_batch(&[text.to_string()], app).await?;
    match out.pop() {
        Some((_, v)) if !v.is_empty() => Ok(v),
        _ => Err("embedding 响应为空".into()),
    }
}

/// 批量文本 → 向量（v5 语义分类：用户分类关键词 + 中性基线提示词一次编码）
///
/// 返回顺序与请求一致；服务端单次封顶 64 条，此处自动分片（避免超长请求）。
pub async fn embed_text_batch(
    texts: &[String],
    app: &tauri::AppHandle,
) -> Result<Vec<(String, Vec<f32>)>, String> {
    if texts.is_empty() {
        return Ok(Vec::new());
    }
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(120))
        .build()
        .map_err(|e| format!("创建 HTTP 客户端失败: {e}"))?;
    ensure_service_ready(&client, app, false).await?;
    let mut out: Vec<(String, Vec<f32>)> = Vec::with_capacity(texts.len());
    for chunk in texts.chunks(64) {
        let resp = post_json_with_retry(
            &client,
            &format!("{}/embed_text_batch", vcr_base()),
            &serde_json::json!({ "texts": chunk }),
            "embed_text_batch",
        )
        .await?;
        let items = resp
            .get("results")
            .and_then(|x| x.as_array())
            .ok_or_else(|| "embedding 响应缺少 results（服务版本过旧？）".to_string())?;
        for item in items {
            let text = item
                .get("text")
                .and_then(|x| x.as_str())
                .unwrap_or_default()
                .to_string();
            let vec: Vec<f32> = item
                .get("embedding")
                .and_then(|x| x.as_array())
                .map(|a| a.iter().filter_map(|f| f.as_f64()).map(|f| f as f32).collect())
                .unwrap_or_default();
            if !vec.is_empty() {
                out.push((text, vec));
            }
        }
    }
    if out.is_empty() {
        return Err("embedding 响应为空".into());
    }
    Ok(out)
}

/// 当前生效的语义模型标识（/health.model_id；服务不可达返回 Err，调用方据此提示）
pub async fn clip_model_id(app: &tauri::AppHandle) -> Result<String, String> {
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(30))
        .build()
        .map_err(|e| format!("创建 HTTP 客户端失败: {e}"))?;
    ensure_service_ready(&client, app, false).await?;
    let resp: serde_json::Value = client
        .get(format!("{}/health", vcr_base()))
        .send()
        .await
        .map_err(|e| format!("调用识别服务失败: {e}"))?
        .json()
        .await
        .map_err(|e| format!("解析 health 失败: {e}"))?;
    resp.get("model_id")
        .and_then(|x| x.as_str())
        .map(|s| s.to_string())
        .ok_or_else(|| "识别服务未返回语义模型标识（服务版本过旧？）".to_string())
}

/// 探测 CLIP 子系统是否就绪（/health.clip_ready；服务不可达返回 false，不报错）。
/// 供诊断/脚本使用：主链路（扫描/搜索/分类）直接调 /embed_* 并依赖返回码降级。
#[allow(dead_code)]
pub async fn clip_ready(app: &tauri::AppHandle) -> bool {
    let client = match reqwest::Client::builder()
        .timeout(Duration::from_secs(3))
        .build()
    {
        Ok(c) => c,
        Err(_) => return false,
    };
    // 已有实例直接探测；无实例不拉起（避免搜索时冷启动数十秒服务）
    if let Some(base) = current_base() {
        return probe_clip(client, base).await;
    }
    if let Some((_, port, _)) = load_instance(app) {
        return probe_clip(client, format!("http://127.0.0.1:{port}")).await;
    }
    false
}

#[allow(dead_code)]
async fn probe_clip(client: reqwest::Client, base: String) -> bool {
    let ok_json = match client
        .get(format!("{base}/health"))
        .timeout(Duration::from_secs(2))
        .send()
        .await
    {
        Ok(r) => r.json::<serde_json::Value>().await.ok(),
        Err(_) => None,
    };
    ok_json
        .and_then(|v| v.get("clip_ready").and_then(|x| x.as_bool()))
        .unwrap_or(false)
}
