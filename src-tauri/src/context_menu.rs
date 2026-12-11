//! 资源管理器右键菜单「用栖影查看原图」（FEAT-250）
//!
//! ## 写在哪
//!
//! `HKCU\Software\Classes\SystemFileAssociations\image\shell\<key>`
//!
//! 选 `SystemFileAssociations\image` 而不是逐个扩展名注册：
//!
//! - 它是 Windows 官方给「按文件类型族批量加菜单项」用的位置，一次注册覆盖
//!   jpg / png / webp / heic … 全部图片，不必枚举几十个 `ProgID\shell`；
//! - 只写 **HKCU**，不碰 HKLM —— 不需要管理员权限，卸载/换机不留系统级垃圾；
//! - 该位置对「任意路径下的图片文件」生效，用户右键自己电脑上任何照片都能看到。
//!
//! ## 为什么命令里带 `--viewer`
//!
//! 菜单命令是 `"<exe>" --viewer "%1"`。主程序靠这个参数走轻量看图分支（见
//! `image_viewer.rs` 模块头），因此点菜单**只开小窗**，不会拉起整个程序。
//!
//! ## 幂等
//!
//! 每次启动都跑一遍：先读现有值，**已经一致就不写**。这样既保证升级换路径后
//! 菜单自动指向新 exe（开发态是 `target\debug`，安装态是安装目录），又不会在
//! 每次启动都产生注册表写入。

/// 菜单显示文案（仅 Windows 实现使用）
#[cfg_attr(not(windows), allow(dead_code))]
const MENU_TEXT: &str = "用栖影查看原图";

/// 注册（或刷新）右键菜单。**永不致命**：失败只记日志。
///
/// 装不上菜单不影响程序本身，绝不能因为注册表被策略锁死就启动不了。
pub fn ensure_context_menu() {
    match install() {
        Ok(true) => crate::logger::log_info("已注册右键菜单「用栖影查看原图」"),
        Ok(false) => {} // 已是最新，静默
        Err(e) => crate::logger::log_warn(&format!("注册右键菜单失败（不影响使用）: {e}")),
    }
}

/// 移除右键菜单（供卸载脚本 / 排障使用；当前批次未接线）
///
/// 保留在这里是因为「注册了却删不掉」是最难收尾的一类遗留：
/// 卸载后菜单还在、点了报错，用户只能自己翻注册表。
#[allow(dead_code)]
pub fn remove_context_menu() -> Result<(), String> {
    imp::delete_tree()
}

#[cfg(windows)]
fn install() -> Result<bool, String> {
    let exe = std::env::current_exe().map_err(|e| format!("取当前程序路径失败: {e}"))?;
    imp::install_for(&exe)
}

#[cfg(not(windows))]
fn install() -> Result<bool, String> {
    Ok(false)
}

#[cfg(windows)]
mod imp {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::path::Path;

    use windows::core::PCWSTR;
    use windows::Win32::Foundation::ERROR_SUCCESS;
    use windows::Win32::System::Registry::{
        RegCloseKey, RegCreateKeyExW, RegDeleteTreeW, RegOpenKeyExW, RegQueryValueExW,
        RegSetValueExW, HKEY, HKEY_CURRENT_USER, KEY_QUERY_VALUE, KEY_WRITE,
        REG_OPTION_NON_VOLATILE, REG_SZ, REG_VALUE_TYPE,
    };

    /// 相对 `HKEY_CURRENT_USER\Software\Classes` 的菜单路径
    /* 路径必须以 `Software\Classes\` 开头 —— 少了它就会落到
       `HKCU\SystemFileAssociations`（写成功、查询也查得到，但资源管理器**根本不看**那里），
       表现为「日志说注册成功、右键却没有菜单」。实测踩过。 */
    const SUBKEY: &str =
        "Software\\Classes\\SystemFileAssociations\\image\\shell\\LumaPerchViewOriginal";

    fn wide(s: &str) -> Vec<u16> {
        OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
    }

    /// 字符串 → REG_SZ 数据（UTF-16LE + 结尾 NUL，按字节给注册表）
    fn reg_sz_bytes(s: &str) -> Vec<u8> {
        let mut w: Vec<u16> = OsStr::new(s).encode_wide().collect();
        w.push(0);
        w.iter().flat_map(|u| u.to_le_bytes()).collect()
    }

    /// 读一个 REG_SZ 值；键/值不存在或类型不对 → `None`
    unsafe fn read_value(sub: &str, name: &str) -> Option<String> {
        let sub_w = wide(sub);
        let mut key = HKEY::default();
        let rc = RegOpenKeyExW(
            HKEY_CURRENT_USER,
            PCWSTR::from_raw(sub_w.as_ptr()),
            None,
            KEY_QUERY_VALUE,
            &mut key,
        );
        if rc != ERROR_SUCCESS {
            return None;
        }
        let name_w = wide(name);
        let mut ty = REG_VALUE_TYPE::default();
        let mut size = 0u32;
        let rc = RegQueryValueExW(
            key,
            PCWSTR::from_raw(name_w.as_ptr()),
            None,
            Some(&mut ty),
            None,
            Some(&mut size),
        );
        if rc != ERROR_SUCCESS || size == 0 {
            let _ = RegCloseKey(key);
            return None;
        }
        let mut buf = vec![0u8; size as usize];
        let rc = RegQueryValueExW(
            key,
            PCWSTR::from_raw(name_w.as_ptr()),
            None,
            Some(&mut ty),
            Some(buf.as_mut_ptr()),
            Some(&mut size),
        );
        let _ = RegCloseKey(key);
        if rc != ERROR_SUCCESS || ty != REG_SZ {
            return None;
        }
        buf.truncate(size as usize);
        let mut words: Vec<u16> = buf
            .chunks_exact(2)
            .map(|c| u16::from_le_bytes([c[0], c[1]]))
            .collect();
        while words.last() == Some(&0) {
            words.pop();
        }
        Some(String::from_utf16_lossy(&words))
    }

    /// 写一个 REG_SZ 值
    unsafe fn write_value(key: HKEY, name: &str, value: &str) -> Result<(), String> {
        let name_w = wide(name);
        let data = reg_sz_bytes(value);
        let rc = RegSetValueExW(key, PCWSTR::from_raw(name_w.as_ptr()), None, REG_SZ, Some(&data));
        if rc == ERROR_SUCCESS {
            Ok(())
        } else {
            Err(format!("写 {name} 失败（错误码 {}）", rc.0))
        }
    }

    /// 建（或打开）一个 key，写入 REG_SZ 值，随即关闭
    unsafe fn write_under(sub: &str, values: &[(&str, &str)]) -> Result<(), String> {
        let sub_w = wide(sub);
        let mut key = HKEY::default();
        let rc = RegCreateKeyExW(
            HKEY_CURRENT_USER,
            PCWSTR::from_raw(sub_w.as_ptr()),
            None,
            PCWSTR::null(),
            REG_OPTION_NON_VOLATILE,
            KEY_WRITE,
            None,
            &mut key,
            None,
        );
        if rc != ERROR_SUCCESS {
            return Err(format!("创建键 {sub} 失败（错误码 {}）", rc.0));
        }
        let mut result = Ok(());
        for (name, value) in values {
            if let Err(e) = write_value(key, name, value) {
                result = Err(e);
                break;
            }
        }
        let _ = RegCloseKey(key);
        result
    }

    pub(super) fn install_for(exe: &Path) -> Result<bool, String> {
        // 菜单命令：带引号的可执行路径 + --viewer + %1（资源管理器替换为实际文件）
        let command = format!("\"{}\" --viewer \"%1\"", exe.display());
        let icon = exe.display().to_string();
        let cmd_sub = format!("{SUBKEY}\\command");

        // SAFETY: 纯 FFI；宽字符缓冲区在本次调用内有效
        unsafe {
            // 已是目标值就不写：升级换路径时才会真正落盘
            if read_value(&cmd_sub, "").as_deref() == Some(command.as_str())
                && read_value(SUBKEY, "Icon").as_deref() == Some(icon.as_str())
            {
                return Ok(false);
            }
            write_under(SUBKEY, &[("MUIVerb", super::MENU_TEXT), ("Icon", &icon)])?;
            write_under(&cmd_sub, &[("", &command)])?;
            Ok(true)
        }
    }

    pub(super) fn delete_tree() -> Result<(), String> {
        let sub_w = wide(SUBKEY);
        // SAFETY: 纯 FFI；只删本模块自己写的那棵子树
        unsafe {
            let rc = RegDeleteTreeW(HKEY_CURRENT_USER, PCWSTR::from_raw(sub_w.as_ptr()));
            if rc == ERROR_SUCCESS {
                Ok(())
            } else {
                Err(format!("删除菜单键失败（错误码 {}）", rc.0))
            }
        }
    }
}

#[cfg(not(windows))]
mod imp {
    pub(super) fn delete_tree() -> Result<(), String> {
        Ok(())
    }
}
