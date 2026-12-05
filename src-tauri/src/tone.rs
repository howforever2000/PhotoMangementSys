//! 相册照片影调分析模块（测试功能，独立组件）
//!
//! 职责：遍历相册目录内所有图片，**先下采样到 256px** 再统计灰度直方图，
//! 按平均亮度法给出影调类型（低调 / 中间调 / 高调）。
//!
//! 性能关键：直方图是统计分布，256px（约 6.5 万像素）已足够精确；
//! JPEG 走 jpeg-decoder 的 DCT 降采样（解码时只解所需 DCT 块，大图从
//! 秒级降到几十毫秒），其他格式解码后缩放到 256px，避免全尺寸解码卡顿。
//!
//! 解耦原则：
//! - 不依赖 `db` / `thumbnail` / `folder` 模块（图片扩展名列表本地定义）
//! - 不修改数据库 schema，扫描结果不落库
//! - `lib.rs` 仅保留薄命令壳 `scan_album_tones`

use std::path::Path;

use serde::Serialize;

/// 下采样目标边长（px）
const SAMPLE_SIZE: u32 = 256;

/// 影调类型（平均亮度法判断）
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "kebab-case")]
pub enum ToneType {
    /// 平均亮度 L̄ < 85
    LowKey,
    /// 85 ≤ L̄ ≤ 170
    MidKey,
    /// L̄ > 170
    HighKey,
}

impl ToneType {
    /// 落库/筛选统一用的字符串口径（kebab-case）。
    ///
    /// FEAT-237b：**不得用 `format!("{:?}")`** —— Debug 给的是 `LowKey`，
    /// 而影调筛选是 `tone_type = ?` 的等值查询、前端传 `low-key`，
    /// 两套值并存时筛选恒命中 0 行（已用幂等迁移把历史行改成 kebab-case）。
    pub fn key(self) -> &'static str {
        match self {
            ToneType::LowKey => "low-key",
            ToneType::MidKey => "mid-key",
            ToneType::HighKey => "high-key",
        }
    }
}

/// 单张照片的影调分析结果
#[derive(Debug, Clone, Serialize)]
pub struct PhotoTone {
    /// 文件名（不含路径）
    pub file_name: String,
    /// 完整路径（前端 tooltip 显示用）
    pub path: String,
    /// 灰度直方图，256 个 bin（索引 = 灰度值 0..255）
    pub histogram: Vec<u32>,
    /// 加权平均亮度 L̄（0..255）；解码失败/无像素时为 None
    pub avg_luma: Option<f64>,
    /// 影调类型；无法统计时为 None
    pub tone_type: Option<ToneType>,
    /// FEAT-237：全图清晰度（256px 灰度图的 Laplacian 方差）；解码失败为 None。
    /// 相对指标：绝对值随缩放变化，判定用固定阈值只在本口径内成立。
    pub sharpness: Option<f64>,
}

/// 扫描相册目录内所有图片的影调信息（递归子目录，跳过隐藏文件/目录）
///
/// - 目录不存在或不是文件夹 → 返回错误
/// - 单张图片解码失败不影响整体，该图片 histogram 为空、tone_type 为 None
pub fn scan_album_tones(dir: &str) -> Result<Vec<PhotoTone>, String> {
    let paths = crate::vision::walk_image_paths(dir)?;
    Ok(analyze_paths(&paths))
}

/// 对**已收集好的路径列表**做影调分析（避免重复遍历目录）。
///
/// 遍历规则由 `vision::walk_image_paths` 统一负责，本函数只做「逐张分析 + 排序」，
/// 与 `scan_album_tones` 的结果完全一致（后者现在也就是调它）。
pub fn analyze_paths(paths: &[std::path::PathBuf]) -> Vec<PhotoTone> {
    let mut tones: Vec<PhotoTone> = paths
        .iter()
        .map(|p| {
            let name = p
                .file_name()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_default();
            analyze_photo(p, &name)
        })
        .collect();
    tones.sort_by(|a, b| a.file_name.cmp(&b.file_name));
    tones
}

/// 多线程版影调分析（仿 `photo_scan::read_exif_paths_parallel`）。
///
/// 为什么值得并行：影调是**纯 CPU + 独立 IO** 的任务（下采样解码 → 直方图），
/// 单张之间零共享状态、零顺序依赖，天然易并行。
///
/// 与 `analyze_paths` 的**结果完全等价**：同样按 `file_name` 排序后返回
/// （多线程完成顺序被打乱，必须重排才能对齐单线程口径）。
///
/// 调度纪律（FEAT-237b）：用 `AtomicUsize` 做**动态取号**，不再静态切分片。
/// 静态分片的病是拖尾：一张 HEIC 大图的解码成本可能是普通 JPEG 的十倍，
/// 切到最后只剩一个线程在干活，其余七个早已空等 —— 补测两万张时这段尾巴不小。
/// 动态取号让先跑完的线程直接抓下一张，负载自然平衢。
///
/// `threads` 由调用方按需给出；传 0 或 1 时退化为单线程，
/// 避免小相册（几十张）为起线程付出调度开销。
pub fn analyze_paths_parallel(paths: &[std::path::PathBuf], threads: usize) -> Vec<PhotoTone> {
    let n = paths.len();
    if n == 0 {
        return Vec::new();
    }
    let threads = threads.max(1).min(n);
    if threads == 1 {
        return analyze_paths(paths);
    }

    let next = std::sync::atomic::AtomicUsize::new(0);
    let mut tones: Vec<PhotoTone> = std::thread::scope(|scope| {
        let handles: Vec<_> = (0..threads)
            .map(|_| {
                let next = &next;
                scope.spawn(move || {
                    let mut out: Vec<PhotoTone> = Vec::with_capacity(n.div_ceil(threads));
                    loop {
                        let i = next.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                        if i >= n {
                            break;
                        }
                        let p = &paths[i];
                        let name = p
                            .file_name()
                            .map(|s| s.to_string_lossy().into_owned())
                            .unwrap_or_default();
                        out.push(analyze_photo(p, &name));
                    }
                    out
                })
            })
            .collect();
        let mut all: Vec<PhotoTone> = Vec::with_capacity(n);
        for h in handles {
            match h.join() {
                Ok(mut v) => all.append(&mut v),
                // 单张分析内部已把「解码失败」收敛为 None 字段、不 panic，
                // 线程 join 失败只可能是 OOM 等极端情况：跳过而不是整册失败。
                Err(_) => {}
            }
        }
        all
    });
    tones.sort_by(|a, b| a.file_name.cmp(&b.file_name));
    tones
}

/// 缩略图口径的清晰度换算系数。
///
/// 废片影调腿现在直接读缓存缩略图（256px WebP，~59KB），不再解原图（~5-10MB）。
/// 亮度/影调与尺度无关（实测 50 张：平均亮度差中位 0.31，最大 0.68），
/// 但 Laplacian 方差与重采样/压缩有关：实测 50 张缩略图的方差是「原图采样
/// 解码→256px」的 **1.88 倍**（p10 1.59 / p90 2.05）。
///
/// 所以这里把缩略图口径**除回去**，库里的 sharpness 与历史数据同一尺度，
/// 判定阈值（<30 判失焦）不用改。实测边缘穿越：50 张里 1 张（阈值前 24.1 vs 30.7）。
pub const SHARP_THUMB_RATIO: f64 = 1.88;

/// 一个待分析源：`decode` 是真正拿来解码的文件（原图或缩略图），
/// `origin` 是落库要用的原图路径（缩略图文件名与原图无关，不能混）。
#[derive(Debug, Clone)]
pub struct ToneSrc {
    pub origin: String,
    pub decode: std::path::PathBuf,
    pub from_thumb: bool,
}

/// 分析单张源（缩略图 or 原图）
fn analyze_src(src: &ToneSrc) -> PhotoTone {
    let name = std::path::Path::new(&src.origin)
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_default();
    let div = if src.from_thumb { SHARP_THUMB_RATIO } else { 1.0 };
    match decode_sampled(&src.decode) {
        Some(rgb) => metrics_from(rgb, &src.origin, &name, div),
        None => empty_tone(&src.origin, &name),
    }
}

/// 批量分析（缩略优先）：与 `analyze_paths_parallel` 同一套动态取号调度。
pub fn analyze_srcs_parallel(srcs: &[ToneSrc], threads: usize) -> Vec<PhotoTone> {
    let n = srcs.len();
    if n == 0 {
        return Vec::new();
    }
    let threads = threads.max(1).min(n);
    if threads == 1 {
        return srcs.iter().map(analyze_src).collect();
    }
    let next = std::sync::atomic::AtomicUsize::new(0);
    let mut tones: Vec<PhotoTone> = std::thread::scope(|scope| {
        let handles: Vec<_> = (0..threads)
            .map(|_| {
                let next = &next;
                scope.spawn(move || {
                    let mut out: Vec<PhotoTone> = Vec::with_capacity(n.div_ceil(threads));
                    loop {
                        let i = next.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                        if i >= n {
                            break;
                        }
                        out.push(analyze_src(&srcs[i]));
                    }
                    out
                })
            })
            .collect();
        let mut all: Vec<PhotoTone> = Vec::with_capacity(n);
        for h in handles {
            if let Ok(mut v) = h.join() {
                all.append(&mut v);
            }
        }
        all
    });
    tones.sort_by(|a, b| a.path.cmp(&b.path));
    tones
}

/// 分析单张图片：下采样解码 → 灰度直方图 → 平均亮度 → 影调类型 → 清晰度
fn analyze_photo(path: &Path, name: &str) -> PhotoTone {
    let origin = path.to_string_lossy().into_owned();
    match decode_sampled(path) {
        Some(rgb) => metrics_from(rgb, &origin, name, 1.0),
        None => empty_tone(&origin, name),
    }
}

/// 返回一个「只有路径」的空结果（解码失败/文件不可读）
fn empty_tone(origin: &str, name: &str) -> PhotoTone {
    PhotoTone {
        file_name: name.to_string(),
        path: origin.to_string(),
        histogram: Vec::new(),
        avg_luma: None,
        tone_type: None,
        sharpness: None,
    }
}

/// 解码后的 RGB → 三项指标（直方图 / 平均亮度 / 影调 / 清晰度）
///
/// `sharp_div`：清晰度换算系数。解原图时是 1.0；用缓存缩略图时传
/// `SHARP_THUMB_RATIO`，把缩略图口径拉回原来的阈值尺度（见常量注释）。
fn metrics_from(rgb: image::RgbImage, origin: &str, name: &str, sharp_div: f64) -> PhotoTone {
    let mut tone = empty_tone(origin, name);

    // 统计灰度直方图（BT.601 加权亮度：0.299R + 0.587G + 0.114B，整数定点运算），
    // 同一趟顺带产出 256px 灰度图（清晰度复用，不再二次遍历）
    let mut hist = [0u64; 256];
    let mut gray = Vec::with_capacity((rgb.width() * rgb.height()) as usize);
    for p in rgb.pixels() {
        let luma = (299 * p[0] as u32 + 587 * p[1] as u32 + 114 * p[2] as u32) / 1000;
        hist[luma as usize] += 1;
        gray.push(luma as f64);
    }

    let total: u64 = hist.iter().sum();
    if total == 0 {
        return tone;
    }
    // 平均亮度法：L̄ = Σ(k·h(k)) / Σ(h(k))
    let weighted: u64 = hist
        .iter()
        .enumerate()
        .map(|(k, &c)| k as u64 * c)
        .sum();
    let avg_luma = weighted as f64 / total as f64;

    tone.histogram = hist.iter().map(|&c| c as u32).collect();
    tone.avg_luma = Some(avg_luma);
    tone.tone_type = Some(classify(avg_luma));
    tone.sharpness = Some(
        laplacian_variance(&gray, rgb.width() as usize, rgb.height() as usize)
            / sharp_div.max(1e-6),
    );
    tone
}

/// Laplacian 方差（清晰度）：256px 灰度图上的 4 邻域离散拉普拉斯响应的方差。
///
/// 为什么用方差而不是均值：失焦图整体低频、响应集中在 0 附近 → 方差极小；
/// 清晰图边缘密集、响应绝对值大 → 方差大。这是经典 CV 口径
/// （Pech-Pacheco 2000，与 Python 侧 cv2.Laplacian(...).var() 同语义）。
///
/// 值域与「废片」判定：256px 下实测清晰照片通常 > 100，失焦/运动模糊 < 30；
/// 阈值收敛判定在 Rust 宿主 junk 模块，本函数只负责算。
fn laplacian_variance(gray: &[f64], w: usize, h: usize) -> f64 {
    if w < 3 || h < 3 {
        return 0.0;
    }
    let mut sum = 0.0;
    let mut sum_sq = 0.0;
    let mut n = 0.0;
    for y in 1..h - 1 {
        let row = y * w;
        for x in 1..w - 1 {
            let i = row + x;
            // 4 邻域拉普拉斯：L = 4*c - up - down - left - right
            let l = 4.0 * gray[i]
                - gray[i - w]
                - gray[i + w]
                - gray[i - 1]
                - gray[i + 1];
            sum += l;
            sum_sq += l * l;
            n += 1.0;
        }
    }
    if n <= 0.0 {
        return 0.0;
    }
    let mean = sum / n;
    sum_sq / n - mean * mean
}

/// 平均亮度法判断影调类型：L̄ < 85 → 低调；L̄ > 170 → 高调；否则 → 中间调
fn classify(avg_luma: f64) -> ToneType {
    if avg_luma < 85.0 {
        ToneType::LowKey
    } else if avg_luma > 170.0 {
        ToneType::HighKey
    } else {
        ToneType::MidKey
    }
}

/// 解码并下采样到 SAMPLE_SIZE
///
/// - JPEG：jpeg-decoder 的 DCT 降采样，解码时只解所需 DCT 块（快 16~64 倍）
/// - 其他格式：image 解码后缩放到 SAMPLE_SIZE
fn decode_sampled(path: &Path) -> Option<image::RgbImage> {
    let name = path.file_name()?.to_string_lossy().to_lowercase();
    let is_jpeg = name.ends_with(".jpg") || name.ends_with(".jpeg");
    if is_jpeg {
        let file = std::fs::File::open(path).ok()?;
        let mut decoder = jpeg_decoder::Decoder::new(std::io::BufReader::new(file));
        let _ = decoder.scale(SAMPLE_SIZE as u16, SAMPLE_SIZE as u16);
        let pixels = decoder.decode().ok()?;
        let info = decoder.info()?;
        return image::RgbImage::from_raw(info.width as u32, info.height as u32, pixels);
    }
    // FEAT-142：HEIC/HEIF 走 imgio 分流（image crate 不支持 HEIF 容器）
    let img = crate::imgio::open_any(path).ok()?.thumbnail(SAMPLE_SIZE, SAMPLE_SIZE);
    Some(img.to_rgb8())
}

pub mod commands {

// =====================================================================
// 以下命令自 lib.rs 迁入（lib.rs 瘦身）：色调扫描命令层（薄包装）
// =====================================================================

/// 扫描相册目录内所有图片的影调分析（灰度直方图 + 影调类型，测试功能，不落库）
/// 影调提取逻辑全部在独立模块 `tone` 中，此处仅保留薄命令壳（功能解耦）。
#[tauri::command]
pub fn scan_album_tones(path: String) -> Result<Vec<crate::tone::PhotoTone>, String> {
    let _t = log_call!("scan_album_tones", &format!("path={path}"));
    let r = crate::tone::scan_album_tones(&path);
    match &r {
        Ok(list) => crate::logger::log_call_end_with(
            "scan_album_tones",
            _t,
            &format!("OK | photos={}", list.len()),
        ),
        Err(e) => crate::logger::log_call_end_with("scan_album_tones", _t, &format!("ERR | {e}")),
    }
    r
}

}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_classify_thresholds() {
        assert_eq!(classify(10.0), ToneType::LowKey);
        assert_eq!(classify(84.9), ToneType::LowKey);
        assert_eq!(classify(85.0), ToneType::MidKey); // 边界：85 归中间调
        assert_eq!(classify(100.0), ToneType::MidKey);
        assert_eq!(classify(170.0), ToneType::MidKey); // 边界：170 归中间调
        assert_eq!(classify(170.1), ToneType::HighKey);
        assert_eq!(classify(240.0), ToneType::HighKey);
    }

    /// FEAT-237：清晰度指标 —— 平坦图方差≈0，边缘密集图方差大
    #[test]
    fn test_laplacian_variance_orders_sharpness() {
        // 平坦图（全 128）：拉普拉斯响应全 0 → 方差 0
        let flat = vec![128.0; 64 * 64];
        assert_eq!(laplacian_variance(&flat, 64, 64), 0.0);
        // 棋盘图（每像素黑白交替）：4 邻域响应极大 → 方差远大于 0
        let mut chess = vec![0.0; 64 * 64];
        for y in 0..64 {
            for x in 0..64 {
                chess[y * 64 + x] = if (x + y) % 2 == 0 { 0.0 } else { 255.0 };
            }
        }
        let v = laplacian_variance(&chess, 64, 64);
        assert!(v > 10_000.0, "棋盘图方差应极大，实际 {v}");
    }

    /// FEAT-237d：缩略图口径的清晰度要除回原图尺度（阈值 30 才能在两种源上通用）
    #[test]
    fn test_thumb_sharpness_is_normalized_back() {
        // 自建一张有边缘的图（测试目录里的素材是纯色面），不依赖外部样本
        let tmp = std::env::temp_dir().join("pms_tone_thumb_src.png");
        let mut img = image::RgbImage::new(256, 256);
        for (x, y, p) in img.enumerate_pixels_mut() {
            let v = if ((x / 8) + (y / 8)) % 2 == 0 { 0 } else { 255 };
            *p = image::Rgb([v, v, v]);
        }
        img.save(&tmp).expect("写临时图应成功");

        // 同一个文件当「原图」与「缩略图」各算一次：除了换算系数，其它完全一样
        let src_orig = ToneSrc {
            origin: tmp.to_string_lossy().into_owned(),
            decode: tmp.clone(),
            from_thumb: false,
        };
        let src_thumb = ToneSrc {
            from_thumb: true,
            ..src_orig.clone()
        };
        let a = analyze_srcs_parallel(&[src_orig], 1).remove(0);
        let b = analyze_srcs_parallel(&[src_thumb], 1).remove(0);
        let (sa, sb) = (a.sharpness.unwrap(), b.sharpness.unwrap());
        assert!(sa > 0.0, "棋盘图方差应大于 0");
        assert!(
            (sa / sb - SHARP_THUMB_RATIO).abs() < 1e-6,
            "缩略图口径应被除回原尺度：{sa} / {sb} ≠ {SHARP_THUMB_RATIO}"
        );
        // 亮度是尺度无关的，两种源必须逐位一致
        assert_eq!(a.avg_luma, b.avg_luma);
        // 落库路径用原图路径，不是缩略图路径
        assert_eq!(b.path, tmp.to_string_lossy());
        let _ = std::fs::remove_file(&tmp);
    }

    #[test]
    fn test_scan_fixture_tone_dir() {
        // 测试图片目录：项目根 test_fixture_photos（不存在则跳过）
        let dir = format!("{}/../test_fixture_photos", env!("CARGO_MANIFEST_DIR"));
        if !std::path::Path::new(&dir).is_dir() {
            eprintln!("跳过：无测试图片目录 {dir}");
            return;
        }
        let tones = scan_album_tones(&dir).expect("扫描应成功");
        // 深色照片 RGB(120,140,160) → L̄≈136 → 中间调
        let camera = tones.iter().find(|t| t.file_name == "IMG_0001_camera.jpg").unwrap();
        assert_eq!(camera.histogram.len(), 256);
        assert!(camera.histogram.iter().sum::<u32>() > 0);
        assert_eq!(camera.tone_type, Some(ToneType::MidKey));

        // 近黑照片 → 低调
        let dark = tones.iter().find(|t| t.file_name == "IMG_0005_dark.jpg").unwrap();
        assert_eq!(dark.tone_type, Some(ToneType::LowKey));
        assert!(dark.avg_luma.unwrap() < 30.0);

        // 近白照片 → 高调
        let bright = tones.iter().find(|t| t.file_name == "IMG_0006_bright.jpg").unwrap();
        assert_eq!(bright.tone_type, Some(ToneType::HighKey));
        assert!(bright.avg_luma.unwrap() > 210.0);

        // PNG（无 EXIF 不影响影调统计）
        let png = tones.iter().find(|t| t.file_name == "IMG_0003_png.png").unwrap();
        assert!(png.histogram.iter().sum::<u32>() > 0);
        assert!(png.tone_type.is_some());

        // 子目录递归 + 隐藏目录跳过
        let wide = tones.iter().find(|t| t.file_name == "IMG_0004_wide.jpg").unwrap();
        assert!(wide.histogram.iter().sum::<u32>() > 0);
        assert!(!tones.iter().any(|t| t.file_name.contains("hidden")));
    }
}



