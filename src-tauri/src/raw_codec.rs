//! 可选 RAW 解码包（可安装组件）—— 独立子进程，按需拉取
//!
//! ## 为什么是子进程，而不是静态链接 / DLL / rawpy
//!
//! 1. **崩溃半径**：LibRaw 是 C++ 解析器，历史上多次吃 CVE（截断文件、越界）。
//!    静态链接进主二进制意味着「一张损坏的 RAW 能带走整个窗口」——
//!    `thumbnail.rs` 那次 `STATUS_STACK_OVERFLOW` 的教训（BUG-2026-1023-009）
//!    已经证明这条路不能走第二遍。子进程崩了只是这一次解码失败。
//! 2. **发布粒度**：新机身每年一批，LibRaw 一年两三个小版本。子进程换 exe
//!    即可支持新机，**不用发整包**；静态链接就得跟着 app 版本走。
//! 3. **许可**：LibRaw 双许可（LGPL-2.1 / CDDL-1.0）。独立进程里怎么链都干净，
//!    不必在主包里论证「可重链接」。
//! 4. **构建**：主项目是 `cargo build`，装 MSVC/C++ 工具链只为了一个解码器
//!    属于本末倒置 —— 组件在自己的构建脚本里编（`tools/raw-dec/build.ps1`）。
//!
//! ## 体积账
//!
//! 常驻 0：不装包时 `media_kind` 照样把 RAW 当图片（走 `raw_probe` 抽内嵌预览），
//! 相册看得见、筛得到。装包后多一个 `app_data/vcr-models/rawcodec/` 目录（约 1.5MB），
//! 删掉即退回「只看预览」。
//!
//! ## 为什么不按厂商拆三个包
//!
//! LibRaw 是单体库，三个厂的解码器在同一份代码里；按厂商拆既不省体积，
//! 又把发布矩阵乘 3。拆包的轴是「看得见（内嵌预览，内置）」和「解得出（真像素，可选）」。

use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

/// 组件目录名（位于模型根目录下，与 `model_dl` 的落位路径一致）
pub const PACK_DIR: &str = "rawcodec";

/// 解码器可执行文件名（Windows 带 .exe；Linux/macOS 开发态不带）
#[cfg(windows)]
pub const EXE_NAME: &str = "raw-dec.exe";
#[cfg(not(windows))]
pub const EXE_NAME: &str = "raw-dec";

/// 单次解码超时。60MP 全解码在轻薄本约 3~8s，20s 足够；超时即强杀，
/// 否则一张坏文件能把解码队列钉死（队列只有 1 个并发位）。
const DECODE_TIMEOUT: Duration = Duration::from_secs(20);

/// 解码并发闸门：RAW 解码的内存峰值是 BMP 的 3~6 倍（45MP Bayer → 270MB 起），
/// 与缩略图的 `GEN_GATE` 分开计 —— 一张 RAW 顶几十张 JPEG，混在一起算会把闸门冲爆。
static DECODE_GATE: Mutex<()> = Mutex::new(());

/// 单次解码的内存上限（估算值，超了直接拒绝，宁可看不清也不要 OOM）
const MAX_PIXELS: u64 = 120_000_000;

/// 组件目录
pub fn pack_dir() -> PathBuf {
    crate::model_dl::models_dir().join(PACK_DIR)
}

/// 解码器路径
pub fn exe_path() -> PathBuf {
    pack_dir().join(EXE_NAME)
}

/// 组件是否就绪（exe 在 = 可用；Linux 开发态还要看 DLL 在不在，那由 exe 自己报错）
pub fn installed() -> bool {
    exe_path().is_file()
}

#[derive(serde::Serialize, Clone)]
#[serde(rename_all = "camelCase")]
pub struct RawCodecStatus {
    pub installed: bool,
    pub dir: String,
    pub exe: String,
    /// 由 exe 自报的 version（`raw-dec --version`，装了才问）
    pub version: Option<String>,
}

/// 组件状态（前端「已装/未装」与设置页展示用）
pub fn status() -> RawCodecStatus {
    let exe = exe_path();
    let installed = exe.is_file();
    let version = if installed { probe_version(&exe) } else { None };
    RawCodecStatus {
        installed,
        dir: pack_dir().to_string_lossy().into_owned(),
        exe: exe.to_string_lossy().into_owned(),
        version,
    }
}

fn probe_version(exe: &Path) -> Option<String> {
    let out = Command::new(exe)
        .arg("--version")
        .current_dir(pack_dir())
        .stdin(Stdio::null())
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let s = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if s.is_empty() { None } else { Some(s) }
}

/// 全解码一张 RAW（真像素，去马赛克后的 sRGB）
///
/// `max_edge`：长边上限，0 表示保持原尺寸。缩放放在 Rust 侧做
/// （`image::thumbnail` 有成熟的 Lanczos3），解码器只管出全尺寸像素。
pub fn decode_full(path: &Path, max_edge: u32) -> Result<image::DynamicImage, String> {
    if !installed() {
        return Err("RAW 解码包未安装".into());
    }
    // 尺寸/内存预检：拿不到尺寸就不拦（部分机型 IFD0 缺失），拿得到就守住上限
    if let Some((w, h)) = crate::raw_probe::dims(path) {
        let px = w as u64 * h as u64;
        if px > MAX_PIXELS {
            return Err(format!(
                "图像过大（{w}×{h}），解码需要的内存超过上限，已跳过"
            ));
        }
        if px > 0 {
            crate::logger::log_info(&format!(
                "rawcodec | 解码 {} ({w}×{h})",
                path.display()
            ));
        }
    }

    let _gate = DECODE_GATE.lock().unwrap_or_else(|e| e.into_inner());
    let tmp = std::env::temp_dir().join(format!(
        "aknot_raw_{}_{}.ppm",
        std::process::id(),
        nanos()
    ));

    let mut child = Command::new(exe_path())
        .arg("--in")
        .arg(path)
        .arg("--out")
        .arg(&tmp)
        .arg("--bps")
        .arg("8")
        .current_dir(pack_dir()) // libraw.dll 与 exe 同目录，工作目录必须钉死
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("启动 RAW 解码器失败: {e}"))?;

    let deadline = Instant::now() + DECODE_TIMEOUT;
    let exit = loop {
        match child.try_wait() {
            Ok(Some(st)) => break st,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    let _ = std::fs::remove_file(&tmp);
                    return Err(format!(
                        "RAW 解码超时（{}s），已终止",
                        DECODE_TIMEOUT.as_secs()
                    ));
                }
                std::thread::sleep(Duration::from_millis(40));
            }
            Err(e) => {
                let _ = std::fs::remove_file(&tmp);
                return Err(format!("等待 RAW 解码器失败: {e}"));
            }
        }
    };

    // 进程已退出，管道里最多几十字节，读不会阻塞
    let mut out = String::new();
    let mut err = String::new();
    if let Some(mut s) = child.stdout.take() {
        let _ = s.read_to_string(&mut out);
    }
    if let Some(mut s) = child.stderr.take() {
        let _ = s.read_to_string(&mut err);
    }

    if !exit.success() {
        let _ = std::fs::remove_file(&tmp);
        let msg = err.trim();
        let msg = if msg.is_empty() {
            format!("退出码 {:?}", exit.code())
        } else {
            msg.to_string()
        };
        return Err(format!("RAW 解码失败: {msg}"));
    }

    let bytes = std::fs::read(&tmp).map_err(|e| format!("读取解码结果失败: {e}"))?;
    let _ = std::fs::remove_file(&tmp);

    let img = parse_ppm(&bytes)?;
    let img = if max_edge > 0 && img.width().max(img.height()) > max_edge {
        image::DynamicImage::ImageRgb8(img.to_rgb8()).thumbnail(max_edge, max_edge)
    } else {
        image::DynamicImage::ImageRgb8(img.to_rgb8())
    };
    Ok(img)
}

fn nanos() -> u128 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0)
}

/// 解析 P6 PPM（`P6\n<w> <h>\n<maxval>\n<data>`）
///
/// 为什么用 PPM 而不是 PNG/TIFF：**两端都不用带编码器**。C++ 侧手写 8 字节头，
/// Rust 侧手写解析；不必给组件引入 zlib/libpng，也不必给主包开 `image/tiff` feature
/// （现在 `image` 的 features 里没有 tiff，硬开等于给主包加依赖）。
pub fn parse_ppm(b: &[u8]) -> Result<image::RgbImage, String> {
    if b.len() < 8 || &b[0..2] != b"P6" {
        return Err("解码器输出不是 P6 PPM".into());
    }
    let mut i = 2usize;
    let mut vals = [0u32; 3];
    let mut got = 0usize;
    // 头部允许任意空白/注释，读到 3 个数为止
    while got < 3 {
        while i < b.len() && (b[i] as char).is_whitespace() {
            i += 1;
        }
        if i < b.len() && b[i] == b'#' {
            while i < b.len() && b[i] != b'\n' {
                i += 1;
            }
            continue;
        }
        let start = i;
        while i < b.len() && b[i].is_ascii_digit() {
            i += 1;
        }
        if start == i {
            return Err("PPM 头部损坏".into());
        }
        let s = std::str::from_utf8(&b[start..i]).map_err(|_| "PPM 头部非 ASCII")?;
        vals[got] = s.parse::<u32>().map_err(|_| "PPM 头部数字非法")?;
        got += 1;
    }
    // 数字与像素数据之间恰好一个空白
    if i >= b.len() {
        return Err("PPM 缺少像素数据".into());
    }
    i += 1;
    let (w, h, maxval) = (vals[0], vals[1], vals[2]);
    if w == 0 || h == 0 {
        return Err("PPM 尺寸非法".into());
    }
    let need = if maxval > 255 {
        w as usize * h as usize * 6
    } else {
        w as usize * h as usize * 3
    };
    if b.len() < i + need {
        return Err(format!(
            "PPM 数据不完整：需要 {need} 字节，实际 {}",
            b.len() - i
        ));
    }
    let data = &b[i..i + need];
    let mut out = Vec::with_capacity(w as usize * h as usize * 3);
    if maxval > 255 {
        // 16bit PPM 是大端
        for c in data.chunks_exact(2) {
            let v = u16::from_be_bytes([c[0], c[1]]);
            out.push((v >> 8) as u8);
        }
    } else {
        if maxval != 255 {
            // 非满量程（少见）：按比例拉伸
            for &v in data {
                out.push(((v as u32 * 255) / maxval) as u8);
            }
        } else {
            out.extend_from_slice(data);
        }
    }
    image::RgbImage::from_raw(w, h, out).ok_or_else(|| "PPM 像素与尺寸不符".to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ppm8(w: u32, h: u32) -> Vec<u8> {
        let mut v = format!("P6\n{w} {h}\n255\n").into_bytes();
        v.extend(std::iter::repeat(128u8).take((w * h * 3) as usize));
        v
    }

    #[test]
    fn ppm_8bit_parsed() {
        let img = parse_ppm(&ppm8(4, 3)).expect("8bit PPM 应可解析");
        assert_eq!((img.width(), img.height()), (4, 3));
        assert_eq!(img.get_pixel(0, 0).0, [128, 128, 128]);
    }

    #[test]
    fn ppm_16bit_parsed_as_high_byte() {
        let mut v = b"P6\n2 2\n65535\n".to_vec();
        // 4 像素 × 3 通道 × 2 字节，全 0xFF00 → 255
        v.extend(std::iter::repeat(0xFFu8).take(2 * 2 * 6));
        let img = parse_ppm(&v).expect("16bit PPM 应可解析");
        assert_eq!(img.get_pixel(1, 1).0, [255, 255, 255]);
    }

    #[test]
    fn truncated_ppm_is_err() {
        let mut v = ppm8(4, 3);
        v.truncate(v.len() - 5);
        assert!(parse_ppm(&v).is_err());
    }

    #[test]
    fn non_ppm_is_err() {
        assert!(parse_ppm(b"\x89PNG\r\n\x1a\n....").is_err());
    }

    #[test]
    fn installed_follows_exe_presence() {
        // 只验证判定口径与路径拼接，不碰真实安装（CI/开发机都可能没有组件）
        assert!(exe_path().ends_with(EXE_NAME));
        assert_eq!(
            installed(),
            exe_path().is_file(),
            "installed() 必须只看 exe 是否存在"
        );
    }
}
