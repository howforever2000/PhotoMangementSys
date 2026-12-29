//! RAW 容器「读箱子」—— 只抽相机内嵌的 JPEG 预览，**不做 Bayer 解码**
//!
//! ## 为什么先做这一层（而不是直接上 LibRaw）
//!
//! 御三家（SONY / Canon / Nikon）的 RAW 里，相机出厂就塞了一张**做好的 JPEG 预览**，
//! 位置固定、解析只要几十微秒：
//!
//! - `.arw` / `.nef` / `.cr2`：TIFF 容器，预览在 SubIFD 或 IFD1 的
//!   `JPEGInterchangeFormat`（0x0201 / 0x0202）；
//! - `.cr3`：ISO-BMFF（就是 MP4 容器），预览是某条 track 里的一个 JPEG 样本。
//!
//! 于是「让 RAW 在相册里看得见」不需要任何解码库：抽出来喂给现成的 JPEG 链路即可。
//! 真像素（去马赛克）才需要可选的 `rawcodec` 包，那是 `raw_codec` 的事。
//!
//! ## 规矩：不信扩展名，但这里**必须**先看扩展名
//!
//! `imgio` 全项目的规矩是「按魔数判格式」（BUG-2026-1027-004：`.jpg` 里装 PNG）。
//! 本模块是唯一例外：TIFF 魔数（`II*\0` / `MM\0*`）同时被 `.tif` 用，光看魔数
//! 无法区分「普通 TIFF」与「TIFF 容器里的 RAW」。所以入口按扩展名分流，
//! 分流之后**只看容器结构**，不再信扩展名猜内容。
//!
//! ## 三级兜底
//!
//! 1. 结构解析（首选，几十微秒，只 seek 不读全文件）；
//! 2. JPEG 扫描（结构解析失败时，顺序扫 SOI/EOI，取最大的那张）；
//! 3. 都没有 → 返回 Err，由上层显示占位图 + 「需要解码包」，不让扫描失败。
//!
//! 这套兜底是给「机型变体」留的活路：同一个 `.cr3`，不同机型的分块细节有出入，
//! 结构解析失手时不能让用户的照片直接消失。

use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::path::Path;

// 扩展名/路径判定不在这里重复实现：真相点是 `media_kind::RAW_EXTS`。
// 分类与解码必须同一份名单，否则「相册收进来了、解码不认识」这类问题
// 只会在某些机型上复现（同类教训见 `media_kind.rs` 头注释的三处副本）。

/// 抽出来的预览
pub struct Preview {
    /// 完整的 JPEG 字节（SOI..EOI）
    pub bytes: Vec<u8>,
    /// 预览自身宽高（不是 RAW 传感器宽高）
    pub w: u32,
    pub h: u32,
    /// 命中路径：`tiff-subifd` / `tiff-ifd1` / `cr3-track` / `jpeg-scan`
    pub source: &'static str,
}

// ===========================================================================
// 容器读取（只 seek，不整文件读入）
// ===========================================================================

struct Src {
    f: File,
    len: u64,
}

impl Src {
    fn open(path: &Path) -> Result<Self, String> {
        let f = File::open(path).map_err(|e| format!("打开 RAW 失败: {e}"))?;
        let len = f
            .metadata()
            .map_err(|e| format!("读取 RAW 大小失败: {e}"))?
            .len();
        Ok(Self { f, len })
    }

    fn read_at(&mut self, off: u64, n: usize) -> Option<Vec<u8>> {
        if off >= self.len || n == 0 {
            return None;
        }
        let n = n.min((self.len - off) as usize);
        self.f.seek(SeekFrom::Start(off)).ok()?;
        let mut v = vec![0u8; n];
        let mut got = 0usize;
        while got < n {
            match self.f.read(&mut v[got..]) {
                Ok(0) => break,
                Ok(k) => got += k,
                Err(_) => return None,
            }
        }
        v.truncate(got);
        Some(v)
    }

    fn u16_at(&mut self, off: u64, be: bool) -> Option<u16> {
        let b = self.read_at(off, 2)?;
        if b.len() < 2 {
            return None;
        }
        Some(if be {
            u16::from_be_bytes([b[0], b[1]])
        } else {
            u16::from_le_bytes([b[0], b[1]])
        })
    }

}

// ===========================================================================
// 入口
// ===========================================================================

/// 抽出内嵌预览（结构解析 → JPEG 扫描 → 失败）
pub fn extract(path: &Path) -> Result<Preview, String> {
    let mut src = Src::open(path)?;
    let head = src
        .read_at(0, 16)
        .ok_or_else(|| "RAW 文件为空或读取失败".to_string())?;

    // TIFF 容器（ARW / NEF / CR2 / DNG / RAF 的 TIFF 变体 …）
    if is_tiff_magic(&head) {
        if let Some(p) = tiff_preview(&mut src) {
            return Ok(p);
        }
    }
    // ISO-BMFF（CR3）
    if is_isobmff(&head) {
        if let Some(p) = cr3_preview(&mut src) {
            return Ok(p);
        }
    }
    // 兜底：顺序扫 JPEG
    if src.len <= 300 * 1024 * 1024 {
        if let Some(p) = scan_jpeg(&mut src) {
            return Ok(p);
        }
    }
    Err("未找到内嵌预览（该机型可能只存了小图或非 JPEG 预览）".into())
}

/// RAW 的传感器宽高（优先 IFD0，拿不到退预览尺寸）
pub fn dims(path: &Path) -> Option<(u32, u32)> {
    let mut src = Src::open(path).ok()?;
    let head = src.read_at(0, 16)?;
    if is_tiff_magic(&head) {
        if let Some(d) = tiff_sensor_dims(&mut src) {
            return Some(d);
        }
    }
    extract(path).ok().map(|p| (p.w, p.h))
}

/// 预览里的 EXIF 朝向（CR3 的唯一来源：它的 EXIF 不在文件头，在预览 JPEG 里）
pub fn orientation(path: &Path) -> Option<u16> {
    let p = extract(path).ok()?;
    jpeg_exif_orientation(&p.bytes)
}

// ===========================================================================
// TIFF：IFD 遍历
// ===========================================================================

fn is_tiff_magic(b: &[u8]) -> bool {
    b.len() >= 8 && (&b[0..4] == b"II*\0" || &b[0..4] == b"MM\0*")
}

const MAX_IFDS: usize = 12;

/// 预览最小可接受体积。真实机型的大预览是几百 KB～几 MB，缩略图 8~20KB；
/// 不设「够大才算」的硬门槛（那会把只有小图的机型直接判死），只设一个下限，
/// 让「有总比没有强」成立，最终仍按体积择优。
const MIN_PREVIEW: usize = 2048;

/// 读一个 IFD 的表项：(tag, type, count, value_or_offset)
fn read_ifd(src: &mut Src, off: u64, be: bool) -> Option<(Vec<(u16, u16, u32, u32)>, u64)> {
    let n = src.u16_at(off, be)? as usize;
    if n == 0 || n > 512 {
        return None;
    }
    let raw = src.read_at(off + 2, n * 12 + 4)?;
    let mut out = Vec::with_capacity(n);
    for i in 0..n {
        let p = i * 12;
        if p + 12 > raw.len() {
            break;
        }
        let be_u16 = |s: usize| {
            if be {
                u16::from_be_bytes([raw[s], raw[s + 1]])
            } else {
                u16::from_le_bytes([raw[s], raw[s + 1]])
            }
        };
        let be_u32 = |s: usize| {
            if be {
                u32::from_be_bytes([raw[s], raw[s + 1], raw[s + 2], raw[s + 3]])
            } else {
                u32::from_le_bytes([raw[s], raw[s + 1], raw[s + 2], raw[s + 3]])
            }
        };
        out.push((be_u16(p), be_u16(p + 2), be_u32(p + 4), be_u32(p + 8)));
    }
    let next = if raw.len() >= n * 12 + 4 {
        let p = n * 12;
        if be {
            u32::from_be_bytes([raw[p], raw[p + 1], raw[p + 2], raw[p + 3]])
        } else {
            u32::from_le_bytes([raw[p], raw[p + 1], raw[p + 2], raw[p + 3]])
        }
    } else {
        0
    };
    Some((out, next as u64))
}

/// 取某个表项的全部 u32 值（LONG / SHORT / IFD 三种类型；内联值在 4 字节字段里）
fn entry_values(src: &mut Src, e: &(u16, u16, u32, u32), be: bool) -> Vec<u32> {
    let (_tag, typ, count, val) = *e;
    let count = count.min(64) as usize;
    match typ {
        // SHORT
        3 => {
            if count <= 2 {
                let b = if be {
                    val.to_be_bytes()
                } else {
                    val.to_le_bytes()
                };
                let mut v = Vec::with_capacity(count);
                for i in 0..count {
                    let s = i * 2;
                    if s + 2 > 4 {
                        break;
                    }
                    v.push(if be {
                        u16::from_be_bytes([b[s], b[s + 1]]) as u32
                    } else {
                        u16::from_le_bytes([b[s], b[s + 1]]) as u32
                    });
                }
                v
            } else {
                let raw = match src.read_at(val as u64, count * 2) {
                    Some(r) => r,
                    None => return Vec::new(),
                };
                let mut v = Vec::with_capacity(count);
                for i in 0..count {
                    let s = i * 2;
                    if s + 2 > raw.len() {
                        break;
                    }
                    v.push(if be {
                        u16::from_be_bytes([raw[s], raw[s + 1]]) as u32
                    } else {
                        u16::from_le_bytes([raw[s], raw[s + 1]]) as u32
                    });
                }
                v
            }
        }
        // LONG / IFD / SUBIFD 都是 4 字节
        4 | 13 | 18 => {
            if count <= 1 {
                vec![val]
            } else {
                let raw = match src.read_at(val as u64, count * 4) {
                    Some(r) => r,
                    None => return Vec::new(),
                };
                let mut v = Vec::with_capacity(count);
                for i in 0..count {
                    let s = i * 4;
                    if s + 4 > raw.len() {
                        break;
                    }
                    v.push(if be {
                        u32::from_be_bytes([raw[s], raw[s + 1], raw[s + 2], raw[s + 3]])
                    } else {
                        u32::from_le_bytes([raw[s], raw[s + 1], raw[s + 2], raw[s + 3]])
                    });
                }
                v
            }
        }
        _ => Vec::new(),
    }
}

fn entry_ofd(ifd: &[(u16, u16, u32, u32)], tag: u16) -> Option<(u16, u16, u32, u32)> {
    ifd.iter().find(|e| e.0 == tag).copied()
}

/// TIFF 里找一个够大的 JPEG 预览
fn tiff_preview(src: &mut Src) -> Option<Preview> {
    let head = src.read_at(0, 8)?;
    let be = &head[0..2] == b"MM";
    let be_u32 = |b: &[u8]| {
        if be {
            u32::from_be_bytes([b[0], b[1], b[2], b[3]])
        } else {
            u32::from_le_bytes([b[0], b[1], b[2], b[3]])
        }
    };
    let first = be_u32(&head[4..8]) as u64;
    if first < 8 {
        return None;
    }

    // 待查 IFD 队列：IFD0 → SubIFD → IFD1 链
    let mut queue: Vec<(u64, &'static str)> = vec![(first, "tiff-ifd1")];
    let mut seen: Vec<u64> = Vec::new();
    let mut best: Option<Preview> = None;

    while let Some((off, src_tag)) = queue.pop() {
        if seen.len() >= MAX_IFDS || seen.contains(&off) {
            continue;
        }
        seen.push(off);
        let Some((ifd, next)) = read_ifd(src, off, be) else {
            continue;
        };

        // 本 IFD 自带的 JPEG
        if let (Some(o), Some(l)) = (
            entry_ofd(&ifd, 0x0201),
            entry_ofd(&ifd, 0x0202),
        ) {
            let start = o.3 as u64;
            let len = l.3 as u64;
            if len as usize > MIN_PREVIEW && start + 4 < src.len {
                if let Some(bytes) = src.read_at(start, len as usize) {
                    if bytes.len() >= 4 && bytes[0] == 0xFF && bytes[1] == 0xD8 {
                        let (w, h) = jpeg_size(&bytes).unwrap_or((0, 0));
                        let cand = Preview {
                            bytes,
                            w,
                            h,
                            source: src_tag,
                        };
                        if best.as_ref().map(|b| b.bytes.len() < cand.bytes.len()).unwrap_or(true) {
                            best = Some(cand);
                        }
                    }
                }
            }
        }

        // SubIFD（SONY / Nikon 的大预览基本都在这一层）
        if let Some(e) = entry_ofd(&ifd, 0x014A) {
            for v in entry_values(src, &e, be) {
                if v > 8 {
                    queue.push((v as u64, "tiff-subifd"));
                }
            }
        }
        // IFD1 链
        if next > 8 {
            queue.push((next, "tiff-ifd1"));
        }
    }
    best
}

/// 传感器宽高：沿 IFD0 → SubIFD → IFD1 走一遍，取**面积最大**的那对
///
/// 为什么不只读 IFD0：实测 SONY ILCE-7RM2 的 IFD0 没有 `ImageWidth/Length`
/// （尺寸在 SubIFD 的 RAW 图里）。只看 IFD0 会退化成「预览尺寸」——
/// 结果是内存闸门按 1600×1080 估、显示规格也报错，且只在这类机型上错。
fn tiff_sensor_dims(src: &mut Src) -> Option<(u32, u32)> {
    let head = src.read_at(0, 8)?;
    let be = &head[0..2] == b"MM";
    let first = if be {
        u32::from_be_bytes([head[4], head[5], head[6], head[7]])
    } else {
        u32::from_le_bytes([head[4], head[5], head[6], head[7]])
    } as u64;
    if first < 8 {
        return None;
    }
    let mut queue: Vec<u64> = vec![first];
    let mut seen: Vec<u64> = Vec::new();
    let mut best: (u32, u32) = (0, 0);

    while let Some(off) = queue.pop() {
        if seen.len() >= MAX_IFDS || seen.contains(&off) {
            continue;
        }
        seen.push(off);
        let Some((ifd, next)) = read_ifd(src, off, be) else {
            continue;
        };
        let w = entry_ofd(&ifd, 0x0100).and_then(|e| entry_values(src, &e, be).first().copied());
        let h = entry_ofd(&ifd, 0x0101).and_then(|e| entry_values(src, &e, be).first().copied());
        if let (Some(w), Some(h)) = (w, h) {
            if (w as u64 * h as u64) > (best.0 as u64 * best.1 as u64) {
                best = (w, h);
            }
        }
        if let Some(e) = entry_ofd(&ifd, 0x014A) {
            for v in entry_values(src, &e, be) {
                if v > 8 {
                    queue.push(v as u64);
                }
            }
        }
        if next > 8 {
            queue.push(next);
        }
    }
    (best.0 > 0 && best.1 > 0).then_some(best)
}

// ===========================================================================
// CR3：ISO-BMFF 里找 track 的 JPEG 样本
// ===========================================================================

fn is_isobmff(b: &[u8]) -> bool {
    b.len() >= 12 && (&b[4..8] == b"ftyp")
}

/// box 头：(size, type, payload_offset)；size==1 时 64 位长度在 payload 前 8 字节
fn read_box(src: &mut Src, off: u64, end: u64) -> Option<(u64, [u8; 4], u64)> {
    if off + 8 > end {
        return None;
    }
    let h = src.read_at(off, 16)?;
    let size = u32::from_be_bytes([h[0], h[1], h[2], h[3]]) as u64;
    let typ = [h[4], h[5], h[6], h[7]];
    if size == 1 {
        if h.len() < 16 {
            return None;
        }
        let big = u64::from_be_bytes([h[8], h[9], h[10], h[11], h[12], h[13], h[14], h[15]]);
        return Some((big, typ, off + 16));
    }
    if size == 0 {
        // 延续到文件尾
        return Some((end - off, typ, off + 8));
    }
    if size < 8 {
        return None;
    }
    Some((size, typ, off + 8))
}

/// 在 [off, end) 里找第一个指定 type 的 box
fn find_child(src: &mut Src, off: u64, end: u64, want: &[u8; 4]) -> Option<(u64, u64)> {
    let mut p = off;
    let mut guard = 0;
    while p + 8 <= end && guard < 512 {
        guard += 1;
        let (size, typ, payload) = read_box(src, p, end)?;
        if size == 0 || p + size > end + 8 {
            // 结构坏了就别硬走
            if p + size > end {
                return None;
            }
        }
        if &typ == want {
            return Some((payload, p + size));
        }
        p = p + size;
    }
    None
}

fn cr3_preview(src: &mut Src) -> Option<Preview> {
    let file_end = src.len;
    let (_, moov_start, moov_end) = {
        let mut p = 0u64;
        let mut guard = 0;
        let mut found = None;
        while guard < 64 && p + 8 <= file_end {
            guard += 1;
            let (size, typ, payload) = read_box(src, p, file_end)?;
            if &typ == b"moov" {
                found = Some((size, payload, p + size));
                break;
            }
            if size == 0 {
                break;
            }
            p = p + size;
        }
        found?
    };

    let mut best: Option<Preview> = None;
    // 遍历 moov 下的所有 trak
    let mut p = moov_start;
    let mut guard = 0;
    while p + 8 <= moov_end && guard < 128 {
        guard += 1;
        let (size, typ, payload) = read_box(src, p, moov_end)?;
        if &typ == b"trak" {
            if let Some(cand) = track_jpeg(src, payload, p + size) {
                if best.as_ref().map(|b| b.bytes.len() < cand.bytes.len()).unwrap_or(true) {
                    best = Some(cand);
                }
            }
        }
        if size == 0 {
            break;
        }
        p = p + size;
    }
    best
}

/// 单条 track：从 stbl 拿 stsd/stsz/stco/stsc，按样本表算出第一张 JPEG 的偏移
fn track_jpeg(src: &mut Src, trak_start: u64, trak_end: u64) -> Option<Preview> {
    let (mdia, mdia_end) = find_child(src, trak_start, trak_end, b"mdia")?;
    let (minf, minf_end) = find_child(src, mdia, mdia_end, b"minf")?;
    let (stbl, stbl_end) = find_child(src, minf, minf_end, b"stbl")?;

    // stsd：确认样本是 JPEG（'jpeg'），顺带拿宽高
    let (stsd, stsd_end) = find_child(src, stbl, stbl_end, b"stsd")?;
    let hdr = src.read_at(stsd, 8)?;
    let count = u32::from_be_bytes([hdr[4], hdr[5], hdr[6], hdr[7]]) as usize;
    if count == 0 {
        return None;
    }
    let ent = src.read_at(stsd + 8, 8)?;
    if &ent[4..8] != b"jpeg" {
        return None;
    }
    let (mut ew, mut eh) = (0u32, 0u32);
    if let Some(d) = src.read_at(stsd + 8 + 32, 4) {
        if d.len() == 4 {
            ew = u16::from_be_bytes([d[0], d[1]]) as u32;
            eh = u16::from_be_bytes([d[2], d[3]]) as u32;
        }
    }
    let _ = stsd_end;

    // stsz / stco（或 co64）/ stsc
    let (stsz, stsz_end) = find_child(src, stbl, stbl_end, b"stsz")?;
    let sz = src.read_at(stsz, 12)?;
    let sample_size = u32::from_be_bytes([sz[4], sz[5], sz[6], sz[7]]) as u64;
    let sample_count = u32::from_be_bytes([sz[8], sz[9], sz[10], sz[11]]) as usize;
    let sizes: Vec<u64> = if sample_size != 0 {
        vec![sample_size; sample_count.min(8)]
    } else {
        let table = src.read_at(stsz + 12, sample_count.min(8) * 4)?;
        table
            .chunks_exact(4)
            .map(|c| u32::from_be_bytes([c[0], c[1], c[2], c[3]]) as u64)
            .collect()
    };
    let _ = stsz_end;

    let (chunks, chunk_count) = if let Some((stco, _)) = find_child(src, stbl, stbl_end, b"stco") {
        let h = src.read_at(stco, 8)?;
        let n = u32::from_be_bytes([h[4], h[5], h[6], h[7]]) as usize;
        let t = src.read_at(stco + 8, n.min(4) * 4)?;
        let v: Vec<u64> = t
            .chunks_exact(4)
            .map(|c| u32::from_be_bytes([c[0], c[1], c[2], c[3]]) as u64)
            .collect();
        (v, n)
    } else if let Some((co64, _)) = find_child(src, stbl, stbl_end, b"co64") {
        let h = src.read_at(co64, 8)?;
        let n = u32::from_be_bytes([h[4], h[5], h[6], h[7]]) as usize;
        let t = src.read_at(co64 + 8, n.min(4) * 8)?;
        let v: Vec<u64> = t
            .chunks_exact(8)
            .map(|c| u64::from_be_bytes([c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7]]))
            .collect();
        (v, n)
    } else {
        return None;
    };
    let _ = chunk_count;

    // stsc：首个 chunk 里有多少样本（Canon 一般 1 样本/块）
    let mut per_chunk = 1u64;
    if let Some((stsc, _)) = find_child(src, stbl, stbl_end, b"stsc") {
        if let Some(h) = src.read_at(stsc, 8) {
            let n = u32::from_be_bytes([h[4], h[5], h[6], h[7]]) as usize;
            if n > 0 {
                if let Some(e) = src.read_at(stsc + 8, 12) {
                    if e.len() == 12 {
                        let first_chunk = u32::from_be_bytes([e[0], e[1], e[2], e[3]]);
                        let spc = u32::from_be_bytes([e[4], e[5], e[6], e[7]]);
                        if first_chunk <= 1 && spc > 0 {
                            per_chunk = spc as u64;
                        }
                    }
                }
            }
        }
    }

    // 第一个样本的偏移：首块偏移（多样本块时依次累加尺寸）
    let mut off = *chunks.first()?;
    let mut taken = 0u64;
    let mut idx = 0usize;
    while taken < per_chunk && idx < sizes.len() {
        let data = src.read_at(off, sizes[idx] as usize)?;
        if data.len() >= 4 && data[0] == 0xFF && data[1] == 0xD8 {
            let (w, h) = jpeg_size(&data).unwrap_or((ew, eh));
            return Some(Preview {
                bytes: data,
                w: if w > 0 { w } else { ew },
                h: if h > 0 { h } else { eh },
                source: "cr3-track",
            });
        }
        off += sizes[idx];
        taken += 1;
        idx += 1;
    }
    None
}

// ===========================================================================
// 兜底：顺序扫 JPEG
// ===========================================================================

fn scan_jpeg(src: &mut Src) -> Option<Preview> {
    let all = src.read_at(0, src.len as usize)?;
    let mut best: Option<(usize, usize)> = None;
    let mut i = 0usize;
    while i + 2 < all.len() {
        if all[i] == 0xFF && all[i + 1] == 0xD8 && i + 3 < all.len() && all[i + 2] == 0xFF {
            // 从 SOI 往后找第一个 EOI
            let mut j = i + 2;
            while j + 1 < all.len() {
                if all[j] == 0xFF && all[j + 1] == 0xD9 {
                    break;
                }
                j += 1;
            }
            if j + 1 < all.len() {
                let end = j + 2;
                let len = end - i;
                if len > MIN_PREVIEW && best.map(|(s, e)| e - s < len).unwrap_or(true) {
                    best = Some((i, end));
                }
                i = end;
                continue;
            }
        }
        i += 1;
    }
    let (s, e) = best?;
    let bytes = all[s..e].to_vec();
    let (w, h) = jpeg_size(&bytes).unwrap_or((0, 0));
    Some(Preview {
        bytes,
        w,
        h,
        source: "jpeg-scan",
    })
}

// ===========================================================================
// JPEG 工具（尺寸 / EXIF 朝向）
// ===========================================================================

/// 从 SOF 段读高宽（与 `imgio::jpeg_dimensions` 同口径，这里独立一份是为了让本模块
/// 不依赖 imgio —— 本模块要能在没有 `image` crate 的环境里单独跑测试）
pub fn jpeg_size(b: &[u8]) -> Option<(u32, u32)> {
    if b.len() < 4 || b[0] != 0xFF || b[1] != 0xD8 {
        return None;
    }
    let mut i = 2usize;
    while i + 9 < b.len() {
        if b[i] != 0xFF {
            i += 1;
            continue;
        }
        let marker = b[i + 1];
        if marker == 0xD8 || marker == 0x01 || (0xD0..=0xD7).contains(&marker) {
            i += 2;
            continue;
        }
        let seg = u16::from_be_bytes([b[i + 2], b[i + 3]]) as usize;
        let is_sof = (0xC0..=0xCF).contains(&marker) && marker != 0xC4 && marker != 0xC8 && marker != 0xCC;
        if is_sof {
            if i + 9 > b.len() {
                return None;
            }
            let h = u16::from_be_bytes([b[i + 5], b[i + 6]]) as u32;
            let w = u16::from_be_bytes([b[i + 7], b[i + 8]]) as u32;
            if w > 0 && h > 0 {
                return Some((w, h));
            }
            return None;
        }
        if seg < 2 {
            return None;
        }
        i += 2 + seg;
    }
    None
}

/// 预览 JPEG 里 APP1 的 Orientation（0x0112）。CR3 的 EXIF 只在预览里，
/// 文件头没有 TIFF IFD 可读 —— 这就是 `exif_orient::read_orientation` 的 CR3 兜底。
pub fn jpeg_exif_orientation(b: &[u8]) -> Option<u16> {
    if b.len() < 4 || b[0] != 0xFF || b[1] != 0xD8 {
        return None;
    }
    let mut i = 2usize;
    while i + 4 < b.len() {
        if b[i] != 0xFF {
            return None;
        }
        let marker = b[i + 1];
        if marker == 0xD8 || marker == 0x01 || (0xD0..=0xD7).contains(&marker) {
            i += 2;
            continue;
        }
        let seg = u16::from_be_bytes([b[i + 2], b[i + 3]]) as usize;
        if b.len() < i + 2 + seg || seg < 2 {
            return None;
        }
        if marker == 0xE1 && i + 10 < b.len() && &b[i + 4..i + 10] == b"Exif\0\0" {
            let tiff = &b[i + 10..i + 2 + seg];
            return tiff_orientation(tiff);
        }
        if marker == 0xDA {
            return None; // 到 SOS 就没有 APP 段了
        }
        i += 2 + seg;
    }
    None
}

fn tiff_orientation(t: &[u8]) -> Option<u16> {
    if t.len() < 8 {
        return None;
    }
    let be = &t[0..2] == b"MM";
    let first = if be {
        u32::from_be_bytes([t[4], t[5], t[6], t[7]])
    } else {
        u32::from_le_bytes([t[4], t[5], t[6], t[7]])
    } as usize;
    if first + 2 > t.len() {
        return None;
    }
    let n = if be {
        u16::from_be_bytes([t[first], t[first + 1]])
    } else {
        u16::from_le_bytes([t[first], t[first + 1]])
    } as usize;
    for i in 0..n.min(64) {
        let p = first + 2 + i * 12;
        if p + 12 > t.len() {
            return None;
        }
        let tag = if be {
            u16::from_be_bytes([t[p], t[p + 1]])
        } else {
            u16::from_le_bytes([t[p], t[p + 1]])
        };
        if tag == 0x0112 {
            let v = if be {
                u16::from_be_bytes([t[p + 8], t[p + 9]])
            } else {
                u16::from_le_bytes([t[p + 8], t[p + 9]])
            };
            return if (1..=8).contains(&v) { Some(v) } else { None };
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 最小 JPEG 头（SOI + APP0 + SOF0），够 `jpeg_size` 判读
    fn jpeg_head(w: u16, h: u16) -> Vec<u8> {
        let mut v = vec![0xFF, 0xD8];
        v.extend_from_slice(&[0xFF, 0xE0, 0x00, 0x10]);
        v.extend_from_slice(b"JFIF\0\x01\x01\0\0\x01\0\x01\0\0");
        v.extend_from_slice(&[0xFF, 0xC0, 0x00, 0x11, 0x08]);
        v.extend_from_slice(&h.to_be_bytes());
        v.extend_from_slice(&w.to_be_bytes());
        v.extend_from_slice(&[0x03, 0x01, 0x22, 0x00, 0x02, 0x11, 0x01, 0x03, 0x11, 0x01]);
        v
    }

    /// 造一张「够大」的假预览：头 + 填充 + EOI（扫描器要求 >32KB 才认）
    fn fake_preview(w: u16, h: u16, pad: usize) -> Vec<u8> {
        let mut v = jpeg_head(w, h);
        v.extend(std::iter::repeat(0x00).take(pad));
        v.extend_from_slice(&[0xFF, 0xD9]);
        v
    }

    /// TIFF 写一个 IFD 条目（小端）
    fn entry(out: &mut Vec<u8>, tag: u16, typ: u16, count: u32, val: u32) {
        out.extend_from_slice(&tag.to_le_bytes());
        out.extend_from_slice(&typ.to_le_bytes());
        out.extend_from_slice(&count.to_le_bytes());
        out.extend_from_slice(&val.to_le_bytes());
    }

    /// 造一个 ARW 风格 TIFF：IFD0（带传感器宽高 + SubIFD 指针）→ SubIFD（大预览）
    fn synth_arw(prev: &[u8], sensor: (u32, u32)) -> Vec<u8> {
        // 布局：8 字节头 + IFD0(@8) + SubIFD(@128) + 预览数据(@256)
        let mut out: Vec<u8> = Vec::new();
        out.extend_from_slice(b"II*\0");
        out.extend_from_slice(&8u32.to_le_bytes());
        // ---- IFD0 @8：4 条（宽、高、SubIFDs、结束指针）
        out.extend_from_slice(&4u16.to_le_bytes());
        entry(&mut out, 0x0100, 3, 1, sensor.0); // SHORT 内联
        entry(&mut out, 0x0101, 3, 1, sensor.1);
        entry(&mut out, 0x014A, 4, 1, 128); // SubIFD 偏移
        entry(&mut out, 0x0131, 2, 4, 0); // 混一条 ASCII，验证类型过滤
        out.extend_from_slice(&0u32.to_le_bytes()); // 无 IFD1
        while out.len() < 128 {
            out.push(0);
        }
        // ---- SubIFD @128：3 条（预览偏移、预览长度、朝向）
        out.extend_from_slice(&3u16.to_le_bytes());
        entry(&mut out, 0x0201, 4, 1, 256);
        entry(&mut out, 0x0202, 4, 1, prev.len() as u32);
        entry(&mut out, 0x0112, 3, 1, 6);
        out.extend_from_slice(&0u32.to_le_bytes());
        while out.len() < 256 {
            out.push(0);
        }
        out.extend_from_slice(prev);
        out
    }

    fn tmp(name: &str, bytes: &[u8]) -> std::path::PathBuf {
        let mut p = std::env::temp_dir();
        p.push(format!("raw_probe_test_{}_{name}", std::process::id()));
        std::fs::write(&p, bytes).expect("写临时文件");
        p
    }

    #[test]
    fn raw_exts_classified() {
        use crate::media_kind::is_raw_path;
        assert!(is_raw_path("a.ARW"));
        assert!(is_raw_path("b/c.nef"));
        assert!(is_raw_path("x.CR3"));
        assert!(!is_raw_path("a.jpg"));
        assert!(!is_raw_path("noext"));
    }

    #[test]
    fn arw_subifd_preview_extracted() {
        let prev = fake_preview(6000, 4000, 40_000);
        let file = synth_arw(&prev, (7008, 4672));
        let p = tmp("arw", &file);
        let got = extract(&p).expect("应能抽出预览");
        assert_eq!(got.source, "tiff-subifd");
        assert_eq!((got.w, got.h), (6000, 4000));
        assert_eq!(got.bytes.len(), prev.len());
        assert_eq!(&got.bytes[..2], &[0xFF, 0xD8]);
        assert_eq!(dims(&p), Some((7008, 4672)), "传感器宽高应来自 IFD0");
        let _ = std::fs::remove_file(&p);
    }

    #[test]
    fn jpeg_scan_fallback() {
        // 只有一堆垃圾 + 中间一张 JPEG：结构解析必然失败，扫描兜底要命中
        let prev = fake_preview(1620, 1080, 40_000);
        let mut file = vec![0u8; 1000];
        file.extend_from_slice(&prev);
        file.extend(std::iter::repeat(7u8).take(500));
        let p = tmp("scan", &file);
        let got = extract(&p).expect("兜底扫描应命中");
        assert_eq!(got.source, "jpeg-scan");
        assert_eq!((got.w, got.h), (1620, 1080));
        let _ = std::fs::remove_file(&p);
    }

    #[test]
    fn empty_or_garbage_is_err_not_panic() {
        let p = tmp("garbage", &[0u8; 64]);
        assert!(extract(&p).is_err());
        let _ = std::fs::remove_file(&p);
    }

    #[test]
    fn orientation_from_tiff_and_jpeg() {
        let prev = fake_preview(800, 600, 100);
        assert_eq!(jpeg_exif_orientation(&prev), None, "无 EXIF 时返回 None");

        // 造 APP1(Exif) + TIFF，IFD0 里 Orientation=6（小端）
        let mut app1 = Vec::new();
        let mut tiff = Vec::new();
        tiff.extend_from_slice(b"II*\0");
        tiff.extend_from_slice(&8u32.to_le_bytes());
        tiff.extend_from_slice(&1u16.to_le_bytes());
        tiff.extend_from_slice(&0x0112u16.to_le_bytes());
        tiff.extend_from_slice(&3u16.to_le_bytes());
        tiff.extend_from_slice(&1u32.to_le_bytes());
        tiff.extend_from_slice(&6u32.to_le_bytes());
        tiff.extend_from_slice(&0u32.to_le_bytes());
        app1.extend_from_slice(b"Exif\0\0");
        app1.extend_from_slice(&tiff);
        let mut jpg = vec![0xFF, 0xD8, 0xFF, 0xE1];
        let seg_len = (app1.len() + 2) as u16;
        jpg.extend_from_slice(&seg_len.to_be_bytes());
        jpg.extend_from_slice(&app1);
        assert_eq!(jpeg_exif_orientation(&jpg), Some(6));
    }
    // ---------------------------------------------------------------
    // 大小端 / CR3 容器：这两条是真实机型里最容易失手的形态
    // ---------------------------------------------------------------

    /// 大端 TIFF（`MM\0*`）：尼康/佳能机型里都有，不能只测小端
    fn synth_arw_be(prev: &[u8], sensor: (u32, u32)) -> Vec<u8> {
        fn ent_be(out: &mut Vec<u8>, tag: u16, typ: u16, count: u32, val: u32) {
            out.extend_from_slice(&tag.to_be_bytes());
            out.extend_from_slice(&typ.to_be_bytes());
            out.extend_from_slice(&count.to_be_bytes());
            out.extend_from_slice(&val.to_be_bytes());
        }
        /// SHORT 类型在 4 字节字段里只占**前两个字节**（TIFF 规范），
        /// 直接写 u32 会把值推到后两字节 —— 这是造 fixture 时最容易踩反的一步
        fn ent_be_short(out: &mut Vec<u8>, tag: u16, v: u16) {
            out.extend_from_slice(&tag.to_be_bytes());
            out.extend_from_slice(&3u16.to_be_bytes());
            out.extend_from_slice(&1u32.to_be_bytes());
            out.extend_from_slice(&v.to_be_bytes());
            out.extend_from_slice(&[0, 0]);
        }
        let mut out: Vec<u8> = Vec::new();
        out.extend_from_slice(b"MM\0*");
        out.extend_from_slice(&8u32.to_be_bytes());
        out.extend_from_slice(&3u16.to_be_bytes());
        ent_be_short(&mut out, 0x0100, sensor.0 as u16);
        ent_be_short(&mut out, 0x0101, sensor.1 as u16);
        ent_be(&mut out, 0x014A, 4, 1, 128);
        out.extend_from_slice(&0u32.to_be_bytes());
        while out.len() < 128 {
            out.push(0);
        }
        out.extend_from_slice(&2u16.to_be_bytes());
        ent_be(&mut out, 0x0201, 4, 1, 256);
        ent_be(&mut out, 0x0202, 4, 1, prev.len() as u32);
        out.extend_from_slice(&0u32.to_be_bytes());
        while out.len() < 256 {
            out.push(0);
        }
        out.extend_from_slice(prev);
        out
    }

    #[test]
    fn big_endian_tiff_preview_extracted() {
        let prev = fake_preview(4240, 2832, 40_000);
        let file = synth_arw_be(&prev, (6048, 4024));
        let p = tmp("arw_be", &file);
        let got = extract(&p).expect("大端 TIFF 也要能抽预览");
        assert_eq!(got.source, "tiff-subifd");
        assert_eq!((got.w, got.h), (4240, 2832));
        assert_eq!(dims(&p), Some((6048, 4024)));
        let _ = std::fs::remove_file(&p);
    }

    fn bx(typ: &[u8; 4], payload: &[u8]) -> Vec<u8> {
        let mut v = Vec::new();
        v.extend_from_slice(&((payload.len() + 8) as u32).to_be_bytes());
        v.extend_from_slice(typ);
        v.extend_from_slice(payload);
        v
    }

    /// 造一个 CR3 风格的 ISO-BMFF：ftyp + moov/trak/mdia/minf/stbl，
    /// stbl 里一条 JPEG 样本（stsd 'jpeg' / stsz / stco / stsc）
    fn synth_cr3(sample: &[u8], w: u16, h: u16) -> Vec<u8> {
        let build = |sample_off: u32| -> Vec<u8> {
            // stsd：version/flags + 条目数 1 + VisualSampleEntry(jpeg)
            let mut stsd_p = vec![0u8; 4];
            stsd_p.extend_from_slice(&1u32.to_be_bytes());
            let mut ent = Vec::new();
            ent.extend_from_slice(&(8u32 + 78).to_be_bytes()); // entry size
            ent.extend_from_slice(b"jpeg");
            ent.extend_from_slice(&[0u8; 6]); // reserved
            ent.extend_from_slice(&1u16.to_be_bytes()); // data_reference_index
            ent.extend_from_slice(&[0u8; 16]); // pre_defined / reserved
            ent.extend_from_slice(&w.to_be_bytes());
            ent.extend_from_slice(&h.to_be_bytes());
            ent.extend_from_slice(&[0u8; 50]); // 其余字段（不解，只占位）
            stsd_p.extend_from_slice(&ent);
            let stsd = bx(b"stsd", &stsd_p);

            let mut stsz_p = vec![0u8; 4];
            stsz_p.extend_from_slice(&(sample.len() as u32).to_be_bytes()); // sample_size
            stsz_p.extend_from_slice(&1u32.to_be_bytes()); // sample_count
            let stsz = bx(b"stsz", &stsz_p);

            let mut stco_p = vec![0u8; 4];
            stco_p.extend_from_slice(&1u32.to_be_bytes());
            stco_p.extend_from_slice(&sample_off.to_be_bytes());
            let stco = bx(b"stco", &stco_p);

            let mut stsc_p = vec![0u8; 4];
            stsc_p.extend_from_slice(&1u32.to_be_bytes());
            stsc_p.extend_from_slice(&1u32.to_be_bytes()); // first_chunk
            stsc_p.extend_from_slice(&1u32.to_be_bytes()); // samples_per_chunk
            stsc_p.extend_from_slice(&1u32.to_be_bytes()); // sample_desc_index
            let stsc = bx(b"stsc", &stsc_p);

            let mut stbl_p = Vec::new();
            stbl_p.extend_from_slice(&stsd);
            stbl_p.extend_from_slice(&stsz);
            stbl_p.extend_from_slice(&stco);
            stbl_p.extend_from_slice(&stsc);
            let stbl = bx(b"stbl", &stbl_p);
            let minf = bx(b"minf", &stbl);
            let mdia = bx(b"mdia", &minf);
            let trak = bx(b"trak", &mdia);
            let moov = bx(b"moov", &trak);
            let ftyp = bx(b"ftyp", b"crx \0\0\0\0crx ");

            let mut out = Vec::new();
            out.extend_from_slice(&ftyp);
            out.extend_from_slice(&moov);
            out
        };
        // stco 里的偏移依赖文件头总长：先算长度，再回填
        let head_len = build(0).len() as u32;
        let mut out = build(head_len);
        out.extend_from_slice(sample);
        out
    }

    #[test]
    fn cr3_track_preview_extracted() {
        let prev = fake_preview(6000, 4000, 40_000);
        let file = synth_cr3(&prev, 6000, 4000);
        let p = tmp("cr3", &file);
        let got = extract(&p).expect("CR3 的 track 样本应能抽出来");
        assert_eq!(got.source, "cr3-track", "必须是结构解析，不是兜底扫描");
        assert_eq!((got.w, got.h), (6000, 4000));
        assert_eq!(got.bytes.len(), prev.len());
        let _ = std::fs::remove_file(&p);
    }

}
