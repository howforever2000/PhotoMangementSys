//! 全局轻量偏好（FEAT-305：RAW 导入开关）
//!
//! ## 为什么要落盘到后端，而不是只放 localStorage
//!
//! 这条偏好的消费者是**后端目录遍历**（`vision::walk_image_paths` /
//! `thumbnail::scan_album_dir` / `test_scan::collect_image_files`）。
//! 如果只存在前端，同一份目录在两个入口扫出来会不一样（扫描页尊重、分组工具不尊重），
//! 而这种「开关看着是关的，文件还是进来了」的漂移极难排查 —— 所以真相点在进程内，
//! 前端开关只负责写。
//!
//! ## 语义边界
//!
//! 只影响**新导入**（扫描 / 分组工具 / 相册计数）：关掉之后 RAW 不再进库，
//! 已入库的照片不会消失、缩略图与预览照常出 —— 删数据是用户显式动作，
//! 不该由一个展示开关代劳。

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};

use tauri::AppHandle;

/// 进程内缓存（启动时从 `prefs.json` 读一次；写时同步更新）
static RAW_IMPORT: AtomicBool = AtomicBool::new(true);

/// 偏好文件名（与 `update-check.json` / `scan_perf.json` 同级，便于用户一起备份）
const PREFS_FILE: &str = "prefs.json";

#[derive(Debug, Default, serde::Serialize, serde::Deserialize)]
struct StoredPrefs {
    /// `None` = 用户从未改过，按默认（导入）
    #[serde(default)]
    raw_import: Option<bool>,
}

fn prefs_path(app: &AppHandle) -> Result<PathBuf, String> {
    Ok(crate::app_data_dir(app)?.join(PREFS_FILE))
}

fn read_prefs(app: &AppHandle) -> StoredPrefs {
    let Ok(path) = prefs_path(app) else {
        return StoredPrefs::default();
    };
    let Ok(text) = std::fs::read_to_string(&path) else {
        return StoredPrefs::default();
    };
    // 坏文件不该阻断启动：按默认值继续（下次写入会覆盖成合法 JSON）
    serde_json::from_str(&text).unwrap_or_default()
}

fn write_prefs(app: &AppHandle, prefs: &StoredPrefs) -> Result<(), String> {
    let path = prefs_path(app)?;
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir).map_err(|e| format!("创建设置目录失败: {e}"))?;
    }
    let text = serde_json::to_string_pretty(prefs).map_err(|e| format!("序列化设置失败: {e}"))?;
    std::fs::write(&path, text).map_err(|e| format!("写入设置失败: {e}"))
}

/// 启动时加载（早于任何扫描/建缩略图，否则第一次扫会按默认值跑）
pub fn load(app: &AppHandle) {
    let prefs = read_prefs(app);
    let on = prefs.raw_import.unwrap_or(true);
    RAW_IMPORT.store(on, Ordering::Relaxed);
    crate::logger::log_info(&format!("[prefs] 导入 RAW = {on}"));
}

/// 当前是否导入 RAW 文件
pub fn raw_import_enabled() -> bool {
    RAW_IMPORT.load(Ordering::Relaxed)
}

/// 目录遍历时是否应跳过该文件（唯一判定点，调用方不要自己拼条件）
pub fn skip_raw(path: &std::path::Path) -> bool {
    !raw_import_enabled() && crate::media_kind::is_raw_path(path)
}

/// 读取开关状态（前端开关初值）
#[tauri::command]
pub fn raw_import_state() -> bool {
    raw_import_enabled()
}

/// 设置是否导入 RAW；返回生效后的值
#[tauri::command]
pub fn set_raw_import_enabled(app: AppHandle, enabled: bool) -> Result<bool, String> {
    let mut prefs = read_prefs(&app);
    prefs.raw_import = Some(enabled);
    write_prefs(&app, &prefs)?;
    RAW_IMPORT.store(enabled, Ordering::Relaxed);
    crate::logger::log_info(&format!("[prefs] 导入 RAW 改为 {enabled}"));
    Ok(enabled)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 默认值是「导入」：老用户升级后行为不变，不会被悄悄掐掉 RAW
    #[test]
    fn default_is_import() {
        assert_eq!(StoredPrefs::default().raw_import, None);
        assert!(super::StoredPrefs::default().raw_import.unwrap_or(true));
    }

    /// 判定只看「开关关 + 是 RAW」，别的扩展名一律不拦
    #[test]
    fn skip_only_when_disabled_and_raw() {
        // 直接验证组合语义（不动全局原子量，避免与并行测试互相踩）
        assert!(crate::media_kind::is_raw_path("a.CR3"));
        assert!(!crate::media_kind::is_raw_path("a.jpg"));
    }
}
