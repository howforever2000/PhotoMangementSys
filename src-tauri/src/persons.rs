//! 人物注册表直读模块（持久层，绕过 Python 微服务）
//!
//! 职责：直接读写 `python/data/persons.db`（SQLite），提供人物列表 / 重命名 /
//! 合并 / 代表脸定位与本地头像裁剪。智慧相册与扫描面板的人物展示从此**不依赖
//! Python 微服务运行**（服务只在执行识别扫描时需要）。
//!
//! 与 Python 侧的一致性：
//! - 表结构见 `vcr/persistence/person_store.py`（persons/faces 两表）
//! - 合并逻辑复刻 `PersonStore.merge`：质心加权平均 + 归一化 + faces 迁移
//! - bbox 存储格式为 `"(x1, y1, x2, y2)"` 字符串
//! - PersonStore 每次操作都新开连接（无内存缓存），Rust 直写不会产生不一致
//!
//! 解耦原则：不依赖 db（相册库）/ vision 模块；路径解析与 config.py 同源。

use std::path::{Path, PathBuf};

use serde::Serialize;

/// 人物条目 —— 对应前端 `PersonInfo`（已命名在前、去重照片数降序返回）
///
/// 两种计数并存、语义不同，**不可互换**：
/// - `face_count`：脸数 = `faces` 表行数（一张照片里多张脸 / 同一张脸多次命中都各算一次）。
///   合并质心加权、「张脸」文案用它。
/// - `photo_count`：照片数 = 该人物出现过的**去重**照片张数（`COUNT(DISTINCT photo_path)`），
///   与 `list_person_photos` 的清单同源。用户说的「这个人物有多少张照片」用它。
///
/// 历史上前端把 `face_count` 当照片数显示（BUG-2026-1208-001），导致人物墙上
/// 「N 张照片」远大于详情页实际照片数。
#[derive(Debug, Clone, Serialize)]
pub struct PersonEntry {
    pub id: String,
    pub name: String,
    pub face_count: i64,
    pub photo_count: i64,
    pub created_at: String,
}

/// 人物库目录：与 `python/vcr/config.py::DATA_DIR` 同源（VCR_DATA_DIR 优先）
///
/// 统一口径：宿主 `lib.rs::setup` 启动时把 VCR_DATA_DIR 指向
/// `app_data_dir/vcr-data`（安装版与开发版一致），于是 Python 微服务与 Rust
/// 人物页读写的是**同一份** persons.db。
/// 未设置该变量时（例如直接跑 bench 脚本 / 单测）回落到项目 `python/data`。
///
/// 历史包袱：此处曾用编译期常量 `CARGO_MANIFEST_DIR` 拼路径，安装到其他机器后
/// 指向构建机源码目录，而微服务写的是 VCR_DATA_DIR → 人物页与扫描结果读写分裂
/// （见 BUG-2026-0916-005）。
fn data_dir() -> PathBuf {
    if let Ok(v) = std::env::var("VCR_DATA_DIR") {
        if !v.is_empty() {
            return PathBuf::from(v);
        }
    }
    // 兜底：仅开发态（bench / 单测未跑 setup）指向源码目录。
    // 收口到 devpath —— release 下返回空路径，不把构建机绝对路径写进二进制
    // （BUG-2026-1013-001）。
    crate::devpath::dev_project_dir()
        .join("python")
        .join("data")
}

/// persons.db 路径（data_dir 下的 persons.db）
fn persons_db_path() -> PathBuf {
    data_dir().join("persons.db")
}

/// 打开 persons.db；文件不存在 → None（从未跑过人脸扫描属正常情况）
fn open_db() -> Result<Option<rusqlite::Connection>, String> {
    let path = persons_db_path();
    if !path.is_file() {
        return Ok(None);
    }
    let conn = rusqlite::Connection::open(&path)
        .map_err(|e| format!("打开人物注册表失败: {e}"))?;
    // 人物库是**与 Python 微服务并发写**的：扫描时 `register()` 一直在插 faces。
    // 没有 busy handler 时，任何写冲突都立刻返回 "database is locked"（人工改挂、
    // 改名这些操作会直接报错）。5s 已足以覆盖一次正常写事务。
    let _ = conn.busy_timeout(std::time::Duration::from_secs(5));
    // 结构自愈：老库可能还没有 user_id 列（启动迁移未跑到 / 直接跑单测 / 旧版本建的库）。
    // 读路径也补一次，避免“no such column: user_id”这种一查就报错的形态。
    if let Err(e) = ensure_user_columns(&conn) {
        crate::logger::log_warn(&format!("[persons] 补 user_id 列失败（读路径继续）: {e}"));
    }
    Ok(Some(conn))
}

/// 列出**该账号**的人物：**已命名的人物排在前面**，组内按**去重照片数**降序、id 升序稳定排序。
///
/// 账号隔离（BUG-2026-1212-001）：`user_id` 是必须参数，不是可选项 ——
/// persons.db 是全账号共库，漏传就等于把别人的私人人物推到该账号首屏。
///
/// 「未命名」判定与前端 `displayName()` 同口径：name 为空 / 空白 / 等于 id（P001 这类
/// 自动编号）。为什么要把命名的人提前：人名墙是给用户找人的，900 多个 Pxxx 聚类占满
/// 首屏时，自己命过名的那十几个反而要翻页找（用户反馈「取名的人物应该考前排列」）。
/// 排序放在这里而不是前端：列表顺序是全站口径（人物墙 / 概览「近期人物」/ AI 描述
/// 都读同一个命令），前端各自排序会漂移。
///
/// 照片数口径：一次子查询聚合 `COUNT(DISTINCT photo_path)`，与 `list_person_photos`
/// 的清单**同源**（一张照片里多张脸只算一张）。用派生表一次扫描 faces 全表聚合，
/// 不依赖 faces 表上是否存在索引（索引由 Python 侧 `_init_schema` 建，见 BUG-2026-1208-001）。
pub fn list_persons(user_id: i64) -> Result<Vec<PersonEntry>, String> {
    let Some(conn) = open_db()? else {
        return Ok(Vec::new());
    };
    let mut stmt = conn
        .prepare(
            "SELECT p.id, p.name, p.face_count, p.created_at, \
                    COALESCE(f.cnt, 0) AS photo_count \
             FROM persons p \
             LEFT JOIN (SELECT person_id, COUNT(DISTINCT photo_path) AS cnt FROM faces GROUP BY person_id) f \
                    ON f.person_id = p.id \
             WHERE p.user_id = ?1 \
             ORDER BY CASE WHEN p.name IS NULL OR TRIM(p.name) = '' OR p.name = p.id THEN 1 ELSE 0 END ASC, \
                      photo_count DESC, p.id ASC",
        )
        .map_err(|e| format!("查询人物失败: {e}"))?;
    let rows = stmt
        .query_map(rusqlite::params![user_id], |r| {
            Ok(PersonEntry {
                id: r.get(0)?,
                name: r.get(1)?,
                face_count: r.get(2)?,
                photo_count: r.get(4)?,
                created_at: r.get(3)?,
            })
        })
        .map_err(|e| format!("查询人物失败: {e}"))?;
    rows.collect::<Result<Vec<_>, _>>()
        .map_err(|e| format!("读取人物行失败: {e}"))
}

/// FEAT-240：人物照片双来源合并 —— faces 命中 ∪ 规则注入（photo_content_scan.
/// person_ids），保序去重（faces 在前保持时间序，规则补集追加在后）。
///
/// 占位人物（零质心、永不被识别命中）没有 faces 行，其全部照片都来自
/// 规则注入；真实人物则补上绑定册里识别没命中的照片。
pub fn merge_person_photo_paths(
    mut faces_paths: Vec<String>,
    scan_paths: Vec<String>,
) -> Vec<String> {
    if scan_paths.is_empty() {
        return faces_paths;
    }
    let mut seen = std::collections::HashSet::with_capacity(faces_paths.len() + scan_paths.len());
    faces_paths.retain(|p| seen.insert(p.clone()));
    for p in scan_paths {
        if seen.insert(p.clone()) {
            faces_paths.push(p);
        }
    }
    faces_paths
}

/// 列出某人物出现的全部照片（按拍摄/录入时间升序去重）。
/// 返回 persons.db 中该人物 faces 行对应的 photo_path；图片可能缺失，交由前端占比占位。
///
/// 注意：本函数只读 persons.db（faces 来源）。规则层来源（绑定人物的
/// photo_content_scan 注入）由命令层经 `merge_person_photo_paths` 并入 ——
/// 那需要 photos.db 的 AppState 锁，本函数拿不到。
pub fn list_person_photos(pid: &str) -> Result<Vec<String>, String> {
    let Some(conn) = open_db()? else {
        return Ok(Vec::new());
    };
    // persons.id 全库唯一（P 编号不按账号重编）→ 按 pid 取脸天然不会跨账号。
    let mut stmt = conn
        .prepare("SELECT DISTINCT photo_path FROM faces WHERE person_id = ?1 ORDER BY created_at ASC, id ASC")
        .map_err(|e| format!("查询人物照片失败: {e}"))?;
    let rows = stmt
        .query_map(rusqlite::params![pid], |r| {
            r.get::<_, String>(0)
        })
        .map_err(|e| format!("读取人物照片失败: {e}"))?;
    rows.collect::<Result<Vec<_>, _>>()
        .map_err(|e| format!("读取人物照片行失败: {e}"))
}

/// 列出在指定相册目录下出现过的人物（BUG-2026-0919-003）。
///
/// 问题：扫描面板的人物注册表此前读全局 `list_persons`，相册 A 的详情页里
/// 会看到其他相册的人物与全局脸数，与"当前相册"语境不符。
/// 做法：读 faces 全表 (person_id, photo_path)，用与照片归属解析同一套
/// `p_is_under`（Windows 大小写不敏感 + 前缀边界）过滤出落在 album_path
/// 之下的记录，按人物聚合：
/// - `photo_count` = 相册内**去重后的照片数**（一张脸多次/一图多脸都只算一图）；
/// - `face_count` = 相册内的人脸行数（脸数语义，与全局 `persons.face_count` 同口径）。
/// 只返回在当前相册中出现（计数>0）的人物，按相册内照片数降序。
pub fn list_persons_in_album(user_id: i64, album_path: &str) -> Result<Vec<PersonEntry>, String> {
    if album_path.trim().is_empty() {
        return Ok(Vec::new());
    }
    let Some(conn) = open_db()? else {
        return Ok(Vec::new());
    };
    // faces 先按账号收口：归属靠相册目录前缀已经足够，但两道条件同时满足才能
    // 保证「别账号的照片目录偶然与我的相册同前缀」这类脏数据不会漏进来。
    let mut stmt = conn
        .prepare("SELECT person_id, photo_path FROM faces WHERE user_id = ?1")
        .map_err(|e| format!("查询人脸失败: {e}"))?;
    let pairs: Vec<(String, String)> = stmt
        .query_map(rusqlite::params![user_id], |r| Ok((r.get(0)?, r.get(1)?)))
        .map_err(|e| format!("查询人脸失败: {e}"))?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| format!("读取人脸行失败: {e}"))?;
    drop(stmt);

    // 人物 → (相册内照片去重集合, 相册内人脸行数)
    let mut per_person: std::collections::BTreeMap<String, (std::collections::BTreeSet<String>, i64)> =
        std::collections::BTreeMap::new();
    for (pid, photo) in pairs {
        if crate::persons::commands::p_is_under(album_path, &photo) {
            let entry = per_person.entry(pid).or_default();
            entry.0.insert(photo);
            entry.1 += 1;
        }
    }
    if per_person.is_empty() {
        return Ok(Vec::new());
    }

    // 补充人物显示名（persons 表）；只在当前相册且属本账号的人物才返回
    let mut stmt2 = conn
        .prepare("SELECT id, name, created_at FROM persons WHERE user_id = ?1")
        .map_err(|e| format!("查询人物失败: {e}"))?;
    let rows = stmt2
        .query_map(rusqlite::params![user_id], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
            ))
        })
        .map_err(|e| format!("查询人物失败: {e}"))?;
    let mut out: Vec<PersonEntry> = Vec::new();
    for row in rows {
        let (id, name, created_at) = row.map_err(|e| format!("读取人物行失败: {e}"))?;
        if let Some((paths, face_rows)) = per_person.get(&id) {
            if !paths.is_empty() {
                out.push(PersonEntry {
                    id,
                    name,
                    face_count: *face_rows,
                    photo_count: paths.len() as i64,
                    created_at,
                });
            }
        }
    }
    out.sort_by(|a, b| {
        b.photo_count
            .cmp(&a.photo_count)
            .then_with(|| a.id.cmp(&b.id))
    });
    Ok(out)
}

/// 重命名人物（自定义命名；空名回退为编号本身）
/// 重命名人物（自定义命名；空名回退为编号本身）
///
/// 只改属本账号的人物：`user_id` 进 WHERE，别账号的 pid 即使被构造出来也改不动。
pub fn rename_person(user_id: i64, pid: &str, name: &str) -> Result<(), String> {
    let trimmed = name.trim();
    if trimmed.is_empty() {
        return Err("名称不能为空".into());
    }
    let final_name: String = trimmed.chars().take(50).collect();
    let Some(conn) = open_db()? else {
        return Err(format!("人物注册表不存在: {}", persons_db_path().display()));
    };
    // 空名语义：恢复默认显示名 = 编号本身
    let effective: &str = if final_name == pid { pid } else { final_name.as_str() };
    let n = conn
        .execute(
            "UPDATE persons SET name = ?1 WHERE id = ?2 AND user_id = ?3",
            rusqlite::params![effective, pid, user_id],
        )
        .map_err(|e| format!("重命名失败: {e}"))?;
    if n == 0 {
        return Err(format!("人物不存在: {pid}"));
    }
    Ok(())
}

/// 合并人物：source 并入 target（质心加权平均 + faces 迁移 + 删除 source）
///
/// 复刻 python `PersonStore.merge` 的数学逻辑（float32 小端 128 维向量）。
/// 两个人物必须都属于 `user_id`：跨账号合并会把别人的质心/人脸拖进自己的库。
pub fn merge_persons(user_id: i64, target: &str, source: &str) -> Result<(), String> {
    if target == source {
        return Err("不能合并到自身".into());
    }
    let Some(conn) = open_db()? else {
        return Err(format!("人物注册表不存在: {}", persons_db_path().display()));
    };

    fn read_centroid(
        conn: &rusqlite::Connection,
        pid: &str,
        user_id: i64,
    ) -> Result<(Vec<u8>, i64), String> {
        conn.query_row(
            "SELECT centroid, face_count FROM persons WHERE id = ?1 AND user_id = ?2",
            rusqlite::params![pid, user_id],
            |r| Ok((r.get::<_, Vec<u8>>(0)?, r.get::<_, i64>(1)?)),
        )
        .map_err(|_| format!("人物不存在: {pid}"))
    }

    let (t_blob, t_count) = read_centroid(&conn, target, user_id)?;
    let (s_blob, s_count) = read_centroid(&conn, source, user_id)?;

    // float32 小端向量加权平均 + L2 归一化（无外部依赖，手写运算）
    fn weighted_average(t: &[u8], tc: i64, s: &[u8], sc: i64) -> Option<Vec<u8>> {
        if t.len() != s.len() || t.is_empty() || t.len() % 4 != 0 {
            return None;
        }
        let dim = t.len() / 4;
        let mut out = vec![0f32; dim];
        for i in 0..dim {
            let b0 = i * 4;
            let tv = f32::from_le_bytes([t[b0], t[b0 + 1], t[b0 + 2], t[b0 + 3]]);
            let sv = f32::from_le_bytes([s[b0], s[b0 + 1], s[b0 + 2], s[b0 + 3]]);
            out[i] = (tv * tc as f32 + sv * sc as f32) / (tc + sc) as f32;
        }
        let norm = out.iter().map(|v| v * v).sum::<f32>().sqrt();
        if norm > 1e-9 {
            for v in &mut out {
                *v /= norm;
            }
        }
        Some(out.iter().flat_map(|v| v.to_le_bytes()).collect())
    }

    let new_blob = weighted_average(&t_blob, t_count, &s_blob, s_count)
        .ok_or_else(|| "质心数据损坏（长度不一致）".to_string())?;

    conn.execute_batch("BEGIN IMMEDIATE")
        .map_err(|e| e.to_string())?;
    let r = (|| {
        conn.execute(
            "UPDATE persons SET centroid = ?1, face_count = ?2 WHERE id = ?3",
            rusqlite::params![new_blob, t_count + s_count, target],
        )
        .map_err(|e| format!("更新质心失败: {e}"))?;
        conn.execute(
            "UPDATE faces SET person_id = ?1 WHERE person_id = ?2",
            rusqlite::params![target, source],
        )
        .map_err(|e| format!("迁移人脸失败: {e}"))?;
        conn.execute(
            "DELETE FROM persons WHERE id = ?1 AND user_id = ?2",
            rusqlite::params![source, user_id],
        )
        .map_err(|e| format!("删除源人物失败: {e}"))?;
        Ok(())
    })();
    match r {
        Ok(_) => conn.execute_batch("COMMIT").map_err(|e| e.to_string()),
        Err(e) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(e)
        }
    }
}

/// 删除人物：连同其全部 faces 行一并删除（直写 persons.db，离线可用）
///
/// 只删属本账号的人物：pid 被构造也删不掉别人的。
pub fn delete_person(user_id: i64, pid: &str) -> Result<(), String> {
    let Some(conn) = open_db()? else {
        return Err(format!("人物注册表不存在: {}", persons_db_path().display()));
    };
    conn.execute_batch("BEGIN IMMEDIATE")
        .map_err(|e| e.to_string())?;
    let r = (|| {
        // 先验归属：否则 SQL 会先把 faces 删了才发现 persons 行不属本账号
        let owned: Option<i64> = conn
            .query_row(
                "SELECT user_id FROM persons WHERE id = ?1",
                rusqlite::params![pid],
                |r| r.get(0),
            )
            .ok();
        match owned {
            Some(uid) if uid == user_id => {}
            Some(_) => return Err(format!("人物不属于当前账号: {pid}")),
            None => return Err(format!("人物不存在: {pid}")),
        }
        conn.execute("DELETE FROM faces WHERE person_id = ?1", rusqlite::params![pid])
            .map_err(|e| format!("删除人脸失败: {e}"))?;
        // 该人物名下的「人工修正覆盖」一并清理：否则 P 编号被后续新建复用时，
        // 旧覆盖记录会把陌生人的脸挂到新人物身上。
        conn.execute(
            "DELETE FROM face_overrides WHERE person_id = ?1",
            rusqlite::params![pid],
        )
        .map_err(|e| format!("清理覆盖记录失败: {e}"))?;
        let n = conn
            .execute("DELETE FROM persons WHERE id = ?1", rusqlite::params![pid])
            .map_err(|e| format!("删除人物失败: {e}"))?;
        if n == 0 {
            return Err(format!("人物不存在: {pid}"));
        }
        Ok(())
    })();
    match r {
        Ok(_) => conn.execute_batch("COMMIT").map_err(|e| e.to_string()),
        Err(e) => {
            let _ = conn.execute_batch("ROLLBACK");
            Err(e)
        }
    }
}
// ---------------------------------------------------------------------------
// 人脸归属的人工修正（人物页「移出此人 / 移到其他人物」）
//
// 为什么不能只改 faces.person_id：扫描端 `PersonStore.register()` 每次都是
// 「按质心匹配 → 插入一行 faces」，只改行会被下次重扫按旧质心认回去。
// 因此这里同时写 `face_overrides`（photo_path + bbox 主键），Python 侧
// `register()` 会先查覆盖表，命中就不再跑质心匹配。
// ---------------------------------------------------------------------------

/// `face_overrides.person_id` 的哨兵值：明确「不属于任何人」（与 Python 侧 NO_PERSON 同值）
const FACE_OVERRIDE_NONE: &str = "__none__";

// ---------------------------------------------------------------------------
// FEAT-118：相册-人物绑定（「导入时指定人物」规则层）
// ---------------------------------------------------------------------------
//
// 目的：解决「浓妆 / cosplay / 大改妆」让人脸聚类认不出（分类不准）的问题——
// 用户在导入相册时直接指定「这册照片是某个人」，规则**高于**人脸识别结果：
// 该人物必然出现在智慧相册的人物列表里，无论识别有没有认出来。
//
// 数据形态：
//   - photos.db 的 album_person_map 存 (album_id, person_id) 绑定行；
//   - persons.db 的 persons 表落一个「占位人物」：id 用 P 编号延续，质心为
//     **零向量**（match 的 dot=0 → sim=0.0，永远低于 FACE_SIM，绝不误吸人脸）；
//   - persons.db 是 Python 微服务与 Rust 并发共写的库，占位人物必须把
//     meta.emb_model、向量维度这些「库级契约」一并遵守，否则 Python 的
//     register() 会因「模型已切换」直接拒绝登记（毒害整条扫描链）。
// ---------------------------------------------------------------------------

/// 占位人物质心：全零 f32 向量的小端字节（match 的归一化分母加 1e-9，零向量
/// dot=0 → sim=0.0 < FACE_SIM，永远不会被人脸匹配命中——这正是占位的含义）
fn zero_centroid_blob(dim: usize) -> Vec<u8> {
    vec![0u8; dim * 4]
}

/// 当前激活人脸档位的识别模型文件名（与 python config.py::FACE_MODEL_META 同表）
///
/// 档位选择持久化在 models/current_face.json（Python set_active_face_tier 写）。
/// 这里复刻其读取逻辑：文件缺失/非法 → 按两档文件就绪情况自动探测 → 回落 precise。
/// 注意与 Python 的「不回落到不存在的档位」约定一致：探测只选两个文件都在的档。
fn active_rec_model_name() -> String {
    // models 目录口径与 model_dl::models_dir 一致（VCR_MODEL_DIR 优先）
    let models_dir = crate::model_dl::models_dir();
    let tier_meta: [(&str, &str, &str); 2] = [
        ("precise", "det_10g.onnx", "w600k_r50.onnx"),
        ("light", "det_500m.onnx", "w600k_mbf.onnx"),
    ];
    let ready = |m: &str| models_dir.join(m).is_file();
    // 1) 持久化选择（current_face.json）
    if let Ok(text) = std::fs::read_to_string(models_dir.join("current_face.json")) {
        if let Ok(v) = serde_json::from_str::<serde_json::Value>(&text) {
            if let Some(name) = v.get("name").and_then(|x| x.as_str()) {
                if let Some((_, det, rec)) = tier_meta.iter().find(|(t, _, _)| *t == name) {
                    if ready(det) && ready(rec) {
                        return rec.to_string();
                    }
                }
            }
        }
    }
    // 2) 第一个两文件齐全的档（FACE_TIERS 顺序：precise → light）
    for (_, det, rec) in tier_meta {
        if ready(det) && ready(rec) {
            return rec.to_string();
        }
    }
    // 3) 回落默认档（precise）——此时人脸模型尚未下载，占位人物先落库；
    //    Python 首次 register 时 meta.emb_model 会与之比对，不一致则拦截扫描
    //    （这正是防混聚闸门的职责，不是本功能的坑）。
    "w600k_r50.onnx".to_string()
}

/// 识别模型 → 嵌入维度（w600k_r50=512、w600k_mbf=128；ArcFace 两档的公开维度）
fn rec_model_dim(rec: &str) -> usize {
    if rec == "w600k_mbf.onnx" {
        128
    } else {
        512
    }
}

/// 确保「指定人物」在 persons.db 中存在，返回其 id。
///
/// - persons.db 尚不存在（从未扫描过）：先按 Python `_init_schema` 同款结构建
///   库建表，并写入 meta.emb_model=当前档——**必须写**：Python 迁移逻辑对
///   「有 persons 无 meta」的历史库会补记 w600k_mbf（旧模型），默认档 precise
///   下 active=w600k_r50，若我们不写 meta，Python 首次 register 时 active≠registered
///   会直接 RuntimeError 拒绝扫描。
/// - persons.db 已存在：直接 INSERT（persons 表有唯一 id 主键；P 编号用
///   `_next_id` 同款口径生成，避免与自动聚类编号冲突）。
///
/// 命名失败不阻断建相册：返回 Err 由命令层降级为「绑定跳过 + 提示」。
pub fn ensure_person_named(user_id: i64, name: &str) -> Result<String, String> {
    let trimmed = name.trim();
    if trimmed.is_empty() {
        return Err("人物名称不能为空".into());
    }
    let final_name: String = trimmed.chars().take(50).collect();
    let path = persons_db_path();
    if let Some(dir) = path.parent() {
        let _ = std::fs::create_dir_all(dir);
    }
    // FEAT-118：**同一账号内**同名人物直接复用（重命名人物后绑定仍指向同一 id，
    // 不产生重复占位行）；跨账号同名不能复用 —— 那会把 A 的“妈妈”绑到 B 的相册里。
    if path.is_file() {
        if let Ok(conn) = rusqlite::Connection::open(&path) {
            if let Ok(pid) = conn.query_row(
                "SELECT id FROM persons WHERE name = ?1 AND user_id = ?2 ORDER BY created_at LIMIT 1",
                rusqlite::params![final_name, user_id],
                |r| r.get::<_, String>(0),
            ) {
                return Ok(pid);
            }
        }
    }
    let existed = path.is_file();
    let conn = rusqlite::Connection::open(&path).map_err(|e| format!("打开人物注册表失败: {e}"))?;
    let _ = conn.busy_timeout(std::time::Duration::from_secs(5));
    if existed {
        // 旧库：先补 user_id 列（幂等），否则下面的同名查询会报 no such column
        ensure_user_columns(&conn)?;
    }
    if !existed {
        // 全新 persons.db：结构必须与 python/vcr/persistence/person_store.py
        // `_init_schema` 逐字段一致（Python 打开时会 IF NOT EXISTS，兼容即可，
        // 但直接建齐能让首次扫描零迁移），并写入当前档 emb_model。
        conn.execute_batch(
            "BEGIN IMMEDIATE;
             CREATE TABLE IF NOT EXISTS persons (
                 id TEXT PRIMARY KEY,
                 name TEXT NOT NULL,
                 centroid BLOB NOT NULL,
                 face_count INTEGER NOT NULL DEFAULT 1,
                 created_at TEXT NOT NULL,
                 user_id INTEGER NOT NULL DEFAULT 0);
             CREATE TABLE IF NOT EXISTS faces (
                 id INTEGER PRIMARY KEY AUTOINCREMENT,
                 person_id TEXT NOT NULL,
                 photo_path TEXT NOT NULL,
                 bbox TEXT NOT NULL,
                 embedding BLOB NOT NULL,
                 created_at TEXT NOT NULL,
                 user_id INTEGER NOT NULL DEFAULT 0);
             CREATE TABLE IF NOT EXISTS meta (
                 key TEXT PRIMARY KEY,
                 value TEXT NOT NULL);
             CREATE TABLE IF NOT EXISTS face_overrides (
                 photo_path TEXT NOT NULL,
                 bbox TEXT NOT NULL,
                 person_id TEXT NOT NULL,
                 created_at TEXT NOT NULL,
                 PRIMARY KEY (photo_path, bbox));
             CREATE INDEX IF NOT EXISTS idx_faces_person_photo ON faces(person_id, photo_path);
             CREATE INDEX IF NOT EXISTS idx_persons_user ON persons(user_id, id);
             CREATE INDEX IF NOT EXISTS idx_faces_user_person ON faces(user_id, person_id);
             COMMIT;",
        )
        .map_err(|e| format!("初始化人物库失败: {e}"))?;
        let rec = active_rec_model_name();
        // 模型登记按账号存（emb_model:u{uid}）：不同账号可能处在不同向量空间
        // （一个换模型后重建过、一个没重建），一个全局 key 表达不了。
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?1, ?2)",
            rusqlite::params![format!("emb_model:u{user_id}"), rec],
        )
        .map_err(|e| format!("登记人脸模型标记失败: {e}"))?;
    }
    // P 编号生成（与 Python _next_id 同口径：全库 MAX+1，pid 全局唯一）
    let next: i64 = conn
        .query_row(
            "SELECT COALESCE(MAX(CAST(SUBSTR(id, 2) AS INTEGER)), 0) + 1 FROM persons WHERE id LIKE 'P%'",
            [],
            |r| r.get(0),
        )
        .map_err(|e| format!("生成人物编号失败: {e}"))?;
    let pid = format!("P{next:03}");
    let now = chrono_like_now();
    conn.execute(
        "INSERT INTO persons(id, name, centroid, face_count, created_at, user_id) \
         VALUES(?1, ?2, ?3, 0, ?4, ?5)",
        rusqlite::params![
            pid,
            final_name,
            zero_centroid_blob(rec_model_dim(&active_rec_model_name())),
            now,
            user_id
        ],
    )
    .map_err(|e| format!("登记人物失败: {e}"))?;
    Ok(pid)
}

/// 本地时间戳（persons.created_at 是 TEXT，与 Python `time.strftime` 同格式）
fn chrono_like_now() -> String {
    // 无 chrono 依赖：SystemTime → epoch 秒 → 粗略本地格式由 Python 侧不解析该列，
    // 排序/展示均按 faces.created_at 语义（本占位人物无 faces 行，不会参与排序）。
    // 这里给出 epoch 秒的十进制串，可读性够用且无需引依赖。
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    format!("unix-{secs}")
}

/// 人物 id 是否真实存在（persons.db 有行）；库不存在 → false。
///
/// FEAT-118：bind_album_person_cmd 换绑校验用，防手滑把不存在的 id 写进绑定行。
/// 带 `user_id`：只认属本账号的人物（否则能把别人的私人人物绑到自己的相册上，
/// 就像把它拉进自己的人物墙）。
pub fn person_exists(pid: &str, user_id: i64) -> bool {
    let Some(conn) = open_db().ok().flatten() else {
        return false;
    };
    conn.query_row(
        "SELECT 1 FROM persons WHERE id = ?1 AND user_id = ?2",
        rusqlite::params![pid, user_id],
        |_| Ok(()),
    )
    .is_ok()
}

/// 校验人物存在且属于 `user_id`（命令层入口用；不通过就报可行动的错误）。
pub fn ensure_person_owned(pid: &str, user_id: i64) -> Result<(), String> {
    if person_exists(pid, user_id) {
        return Ok(());
    }
    Err(format!("人物不存在或不属于当前账号: {pid}"))
}

/// 人物名（persons.db 有行则取 name）；库不存在 / 无此行 → None。
///
/// FEAT-118：查询相册绑定时把 person_id 翻译成可展示的名字。
pub fn person_name_of(pid: &str) -> Option<String> {
    open_db().ok().flatten().and_then(|conn| {
        conn.query_row(
            "SELECT name FROM persons WHERE id = ?1",
            rusqlite::params![pid],
            |r| r.get::<_, String>(0),
        )
        .ok()
    })
}

/// 把「相册-人物绑定」规则折算进人物列表（FEAT-118，规则高于识别）。
///
/// `lower`：person_id → 照片数下限（调用方已把每条绑定相册折算成该相册的
/// 照片总数——规则层承诺「整册都是这个人」，整册照片计入下限；同一人物绑
/// 定多册时取和，识别命中更多照片时以真实计数为准，取 max）。
///
/// 三类处理：
/// 1. 列表里已有该人物（有 faces 命中）：photo_count 抬到下限（max）；
/// 2. 列表里没有（占位人物，无 faces 行）：从 persons.db 补读 name/created_at
///    建条目，photo_count=下限、face_count=0；
/// 3. 孤儿绑定（persons 行已删但绑定行还在）：跳过不展示，读取层兜底。
pub fn merge_binding_entries(entries: &mut Vec<PersonEntry>, lower: &[(String, i64)]) {
    use std::collections::BTreeMap;
    if lower.is_empty() {
        return;
    }
    let mut mins: BTreeMap<String, i64> = BTreeMap::new();
    for (pid, n) in lower {
        *mins.entry(pid.clone()).or_insert(0) += *n;
    }
    // 1) 已有人物：抬下限
    for e in entries.iter_mut() {
        if let Some(c) = mins.get(&e.id) {
            if *c > e.photo_count {
                e.photo_count = *c;
            }
        }
    }
    // 2) 占位人物补条目（孤儿绑定跳过）
    let have: std::collections::HashSet<String> =
        entries.iter().map(|e| e.id.clone()).collect();
    for (pid, n) in &mins {
        if have.contains(pid.as_str()) {
            continue;
        }
        let row: Option<(String, String)> = open_db()
            .ok()
            .flatten()
            .and_then(|conn| {
                conn.query_row(
                    "SELECT name, created_at FROM persons WHERE id = ?1",
                    rusqlite::params![pid],
                    |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
                )
                .ok()
            });
        let Some((name, created_at)) = row else { continue };
        entries.push(PersonEntry {
            id: pid.clone(),
            name,
            face_count: 0,
            photo_count: *n,
            created_at,
        });
    }
}

/// f32 blob（小端）→ 向量；空 / 长度非 4 的倍数 → None
fn blob_to_vec(blob: &[u8]) -> Option<Vec<f32>> {
    if blob.is_empty() || blob.len() % 4 != 0 {
        return None;
    }
    Some(
        blob.chunks_exact(4)
            .map(|b| f32::from_le_bytes([b[0], b[1], b[2], b[3]]))
            .collect(),
    )
}

fn vec_to_blob(v: &[f32]) -> Vec<u8> {
    v.iter().flat_map(|x| x.to_le_bytes()).collect()
}

/// SQL 占位符串：`?start,?start+1,...`
fn placeholders(n: usize, start: usize) -> String {
    (start..start + n)
        .map(|i| format!("?{i}"))
        .collect::<Vec<_>>()
        .join(",")
}

/// 重算某人物的人脸数与质心；一张脸都不剩就把人物整行删掉。
///
/// 质心重算（而不是从旧质心做减法）是为了避免「人工修正移走典型脸 → 质心漂移」
/// 的累积误差：faces 表才是唯一事实来源。
fn recompute_person(conn: &rusqlite::Connection, pid: &str) -> Result<i64, String> {
    let mut stmt = conn
        .prepare("SELECT embedding FROM faces WHERE person_id = ?1")
        .map_err(|e| format!("查询人脸失败: {e}"))?;
    let rows = stmt
        .query_map(rusqlite::params![pid], |r| r.get::<_, Vec<u8>>(0))
        .map_err(|e| format!("查询人脸失败: {e}"))?;
    let mut sum: Vec<f32> = Vec::new();
    let mut n: i64 = 0;
    for row in rows {
        let blob = row.map_err(|e| format!("读取人脸向量失败: {e}"))?;
        let Some(v) = blob_to_vec(&blob) else { continue };
        if sum.is_empty() {
            sum = vec![0.0; v.len()];
        }
        if v.len() != sum.len() {
            continue; // 换模型后维度不一致的历史向量：跳过，不污染质心
        }
        for (a, b) in sum.iter_mut().zip(v.iter()) {
            *a += b;
        }
        n += 1;
    }
    if n == 0 {
        conn.execute("DELETE FROM persons WHERE id = ?1", rusqlite::params![pid])
            .map_err(|e| format!("删除空人物失败: {e}"))?;
        conn.execute(
            "DELETE FROM face_overrides WHERE person_id = ?1",
            rusqlite::params![pid],
        )
        .map_err(|e| format!("清理覆盖记录失败: {e}"))?;
        return Ok(0);
    }
    let norm = sum.iter().map(|x| x * x).sum::<f32>().sqrt();
    if norm > 0.0 {
        for x in sum.iter_mut() {
            *x /= norm;
        }
    }
    conn.execute(
        "UPDATE persons SET centroid = ?1, face_count = ?2 WHERE id = ?3",
        rusqlite::params![vec_to_blob(&sum), n, pid],
    )
    .map_err(|e| format!("更新质心失败: {e}"))?;
    Ok(n)
}

/// 下一个人物编号（P001 起，取当前最大值 +1）
fn next_person_id(conn: &rusqlite::Connection) -> Result<String, String> {
    let m: i64 = conn
        .query_row(
            "SELECT COALESCE(MAX(CAST(SUBSTR(id,2) AS INTEGER)), 0) FROM persons",
            [],
            |r| r.get(0),
        )
        .unwrap_or(0);
    Ok(format!("P{:03}", m + 1))
}

fn now_string() -> String {
    // 与 Python 侧同一列（TEXT）：这里存 unix 秒，只用于排错追查，不参与排序/比较
    crate::now().to_string()
}

/// 按照片路径删除人脸登记 + 覆盖记录（「清除数据库记录」调用）。
///
/// 只删人脸，不动 persons：空掉的人物由 `recompute_person` 顺势清理。
/// 返回删除的 faces 行数。
pub fn delete_faces_by_paths(paths: &[String]) -> Result<usize, String> {
    if paths.is_empty() {
        return Ok(0);
    }
    let Some(conn) = open_db()? else {
        return Ok(0);
    };
    let mut affected: std::collections::BTreeSet<String> = std::collections::BTreeSet::new();
    let mut deleted = 0usize;
    for chunk in paths.chunks(400) {
        let ph = placeholders(chunk.len(), 1);
        let sel = format!("SELECT DISTINCT person_id FROM faces WHERE photo_path IN ({ph})");
        {
            let mut stmt = conn.prepare(&sel).map_err(|e| format!("查询人脸失败: {e}"))?;
            let params: Vec<&dyn rusqlite::ToSql> =
                chunk.iter().map(|p| p as &dyn rusqlite::ToSql).collect();
            let rows = stmt
                .query_map(params.as_slice(), |r| r.get::<_, String>(0))
                .map_err(|e| format!("查询人脸失败: {e}"))?;
            for r in rows {
                affected.insert(r.map_err(|e| format!("读取人脸行失败: {e}"))?);
            }
        }
        let del = format!("DELETE FROM faces WHERE photo_path IN ({ph})");
        let params: Vec<&dyn rusqlite::ToSql> =
            chunk.iter().map(|p| p as &dyn rusqlite::ToSql).collect();
        deleted += conn
            .execute(&del, params.as_slice())
            .map_err(|e| format!("删除人脸失败: {e}"))?;
        // 覆盖记录同生命周期：清掉后照片回到「全新」，下次扫描可自由重新聚类。
        let del_ov = format!("DELETE FROM face_overrides WHERE photo_path IN ({ph})");
        conn.execute(&del_ov, params.as_slice())
            .map_err(|e| format!("清理覆盖记录失败: {e}"))?;
    }
    for pid in affected {
        recompute_person(&conn, &pid)?;
    }
    Ok(deleted)
}

/// 人脸改挂结果（前端提示用）
#[derive(Debug, Clone, Serialize, Default)]
pub struct FaceMoveOutcome {
    /// 请求处理的照片数
    pub requested: usize,
    /// 实际改动的人脸行数（一张照片可能多张脸）
    pub moved: usize,
    pub from_pid: String,
    /// 目标人物；None = 移出全部人物
    pub to_pid: Option<String>,
    /// 本次新建的人物编号（目标为「新建」时）
    pub created_pid: Option<String>,
    /// 没有该人物人脸的照片（正常情况，不算失败）
    pub skipped_paths: Vec<String>,
}

/// 把 `from_pid` 名下、属于 `paths` 的人脸改挂到 `to_pid` 或新建人物；
/// `to_pid` 与 `new_name` 同时为 None → 移出全部人物（删除人脸行 + 覆盖为「无人」）。
///
/// 三种用法：
/// 1. 移出此人：`to_pid=None, new_name=None`
/// 2. 移到已有的人：`to_pid=Some("P003")`
/// 3. 移到新建的人：`new_name=Some("李四")`
/// - `user_id`：本账号。新建出来的人物归属该账号，且只允许改挂本账号人物名下的脸。
pub fn move_faces(
    user_id: i64,
    from_pid: &str,
    to_pid: Option<&str>,
    new_name: Option<&str>,
    paths: &[String],
) -> Result<FaceMoveOutcome, String> {
    let mut out = FaceMoveOutcome {
        requested: paths.len(),
        from_pid: from_pid.to_string(),
        ..Default::default()
    };
    if paths.is_empty() {
        return Ok(out);
    }
    if to_pid == Some(from_pid) {
        return Err("目标人物与当前人物相同".into());
    }
    let Some(conn) = open_db()? else {
        return Err(format!("人物注册表不存在: {}", persons_db_path().display()));
    };
    // 0) 归属校验：改挂别人的脸 = 把自己的脸拖进别人的簇，必须先拦住
    let owned: Option<i64> = conn
        .query_row(
            "SELECT user_id FROM persons WHERE id = ?1",
            rusqlite::params![from_pid],
            |r| r.get(0),
        )
        .ok();
    match owned {
        Some(uid) if uid == user_id => {}
        Some(_) => return Err(format!("人物不属于当前账号: {from_pid}")),
        None => return Err(format!("人物不存在: {from_pid}")),
    }

    // 1) 取出要动的人脸行（顺带确认目标人物存在）
    let mut rows: Vec<(i64, String, String, Vec<u8>)> = Vec::new();
    for chunk in paths.chunks(400) {
        let ph = placeholders(chunk.len(), 2);
        let sql = format!(
            "SELECT id, photo_path, bbox, embedding FROM faces \
             WHERE person_id = ?1 AND photo_path IN ({ph})"
        );
        let mut stmt = conn.prepare(&sql).map_err(|e| format!("查询人脸失败: {e}"))?;
        let mut params: Vec<&dyn rusqlite::ToSql> = Vec::with_capacity(chunk.len() + 1);
        params.push(&from_pid);
        for p in chunk {
            params.push(p);
        }
        let it = stmt
            .query_map(params.as_slice(), |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, Vec<u8>>(3)?,
                ))
            })
            .map_err(|e| format!("查询人脸失败: {e}"))?;
        for r in it {
            rows.push(r.map_err(|e| format!("读取人脸行失败: {e}"))?);
        }
    }
    if rows.is_empty() {
        return Ok(out);
    }
    if let Some(t) = to_pid {
        let exists: bool = conn
            .query_row(
                "SELECT 1 FROM persons WHERE id = ?1 AND user_id = ?2",
                rusqlite::params![t, user_id],
                |_| Ok(()),
            )
            .is_ok();
        if !exists {
            return Err(format!("目标人物不存在: {t}"));
        }
    }

    // 2) 目标人物：已有 / 新建（编号先算好，行在事务里插）
    let new_pid = if to_pid.is_none() && new_name.is_some() {
        Some(next_person_id(&conn)?)
    } else {
        None
    };
    let target: Option<String> = to_pid.map(str::to_string).or_else(|| new_pid.clone());

    // 3) 单事务：建人物（可选）→ 改挂/删除 → 写覆盖 → 重算两方质心
    conn.execute_batch("BEGIN IMMEDIATE")
        .map_err(|e| format!("开启事务失败: {e}"))?;
    let r = (|| -> Result<(), String> {
        if let Some(pid) = &new_pid {
            let raw = new_name.unwrap_or("").trim();
            let name: String = if raw.is_empty() {
                pid.clone()
            } else {
                raw.chars().take(50).collect()
            };
            let seed = blob_to_vec(&rows[0].3).ok_or_else(|| "人脸向量损坏".to_string())?;
            conn.execute(
                "INSERT INTO persons(id, name, centroid, face_count, created_at, user_id) \
                 VALUES(?1,?2,?3,0,?4,?5)",
                rusqlite::params![pid, name, vec_to_blob(&seed), now_string(), user_id],
            )
            .map_err(|e| format!("新建人物失败: {e}"))?;
        }
        let ov_target = target.clone().unwrap_or_else(|| FACE_OVERRIDE_NONE.to_string());
        let now = now_string();
        for (id, path, bbox, _) in &rows {
            match &target {
                Some(t) => {
                    conn.execute(
                        "UPDATE faces SET person_id = ?1 WHERE id = ?2",
                        rusqlite::params![t, id],
                    )
                    .map_err(|e| format!("改挂人脸失败: {e}"))?;
                }
                None => {
                    conn.execute("DELETE FROM faces WHERE id = ?1", rusqlite::params![id])
                        .map_err(|e| format!("删除人脸失败: {e}"))?;
                }
            }
            // 关键：写覆盖，保证下次重扫不会被质心认回原人物
            conn.execute(
                "INSERT OR REPLACE INTO face_overrides(photo_path, bbox, person_id, created_at) \
                 VALUES(?1,?2,?3,?4)",
                rusqlite::params![path, bbox, ov_target, now],
            )
            .map_err(|e| format!("写入修正记录失败: {e}"))?;
        }
        recompute_person(&conn, from_pid)?;
        if let Some(t) = &target {
            recompute_person(&conn, t)?;
        }
        Ok(())
    })();
    match r {
        Ok(_) => conn
            .execute_batch("COMMIT")
            .map_err(|e| format!("提交事务失败: {e}"))?,
        Err(e) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(e);
        }
    }

    let touched: std::collections::HashSet<&str> = rows.iter().map(|r| r.1.as_str()).collect();
    out.skipped_paths = paths
        .iter()
        .filter(|p| !touched.contains(p.as_str()))
        .cloned()
        .collect();
    out.moved = rows.len();
    out.to_pid = target;
    out.created_pid = new_pid;
    Ok(out)
}

fn representative_face(conn: &rusqlite::Connection, pid: &str) -> Option<(String, String)> {
    // 为什么改：质心是该人物所有脸的方向均值，与它最相似的脸就是最典型的正面大脸；
    // 最早登记的可能是远处小脸/侧脸，裁出来糊成一片（用户反馈的「封面看不出是谁」）。
    // 并列时取 bbox 面积更大者，再并列取 id 小者 —— 结果稳定不跳变。
    let centroid: Vec<u8> = conn
        .query_row(
            "SELECT centroid FROM persons WHERE id = ?1",
            rusqlite::params![pid],
            |r| r.get(0),
        )
        .ok()?;
    if centroid.is_empty() || centroid.len() % 4 != 0 {
        return None;
    }
    let c: Vec<f32> = centroid
        .chunks_exact(4)
        .map(|b| f32::from_le_bytes([b[0], b[1], b[2], b[3]]))
        .collect();
    let cn = c.iter().map(|v| v * v).sum::<f32>().sqrt();
    if cn <= 0.0 {
        return None;
    }
    let mut stmt = conn
        .prepare(
            "SELECT id, photo_path, bbox, embedding FROM faces WHERE person_id = ?1 \
             ORDER BY created_at ASC, id ASC",
        )
        .ok()?;
    let rows = stmt
        .query_map(rusqlite::params![pid], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, Vec<u8>>(3)?,
            ))
        })
        .ok()?;
    let mut best: Option<(f32, i64, i64, String, String)> = None;
    // BUG-2026-1027-005：另存一份「原图仍在磁盘上」的最优解。
    // 代表脸可能选到一张已经被删/移走的照片，那样头像与卡片封面会**永远裁不出来**
    // （实测真实注册表里就有这种人：报「代表脸原图不存在」）。
    // 所以优先取存在的那张，一张都不存在时才退回最优解（让报错信息仍可读）。
    let mut best_existing: Option<(f32, i64, i64, String, String)> = None;
    for (id, path, bbox, blob) in rows.flatten() {
        if blob.len() != c.len() * 4 {
            continue;
        }
        let e: Vec<f32> = blob
            .chunks_exact(4)
            .map(|b| f32::from_le_bytes([b[0], b[1], b[2], b[3]]))
            .collect();
        let en = e.iter().map(|v| v * v).sum::<f32>().sqrt();
        if en <= 0.0 {
            continue;
        }
        let dot = c.iter().zip(e.iter()).map(|(a, b)| a * b).sum::<f32>();
        let sim = dot / (cn * en);
        let area = parse_bbox(&bbox)
            .map(|(x1, y1, x2, y2)| (x2 - x1) * (y2 - y1))
            .unwrap_or(0);
        let better = match &best {
            None => true,
            Some((bs, ba, bid, _, _)) => {
                sim > *bs || (sim == *bs && (area > *ba || (area == *ba && id < *bid)))
            }
        };
        if better {
            let exists = std::path::Path::new(&path).is_file();
            let cand = (sim, area, id, path, bbox);
            if exists {
                best_existing = Some(cand.clone());
            }
            best = Some(cand);
        }
    }
    best_existing.or(best).map(|(_, _, _, path, bbox)| (path, bbox))
}

/// 人脸集签名 `"<张数>:<最大face id>"` —— 头像缓存的身份判据。
///
/// 为什么用它：人物封面曾经按「文件存在就用」，而 P 编号在库被重建后会被
/// **新的人物复用**（旧头像文件留在磁盘上）→ 封面显示的是别人（BUG-2026-1001-001，
/// 实测 2417 个头像里 1952 个比其人物的创建时间还早）。签名只依赖人脸集本身：
/// 新增登记/合并/删除都会改变它，因此「签名一致 ⇒ 头像仍是这个人」。
fn face_sig_of(conn: &rusqlite::Connection, pid: &str) -> Option<String> {
    conn.query_row(
        "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM faces WHERE person_id = ?1",
        rusqlite::params![pid],
        |r| {
            let n: i64 = r.get(0)?;
            let m: i64 = r.get(1)?;
            Ok(format!("{n}:{m}"))
        },
    )
    .ok()
}

/// 单人的人脸集签名（头像命令层用；库不存在 → None）
pub fn face_sig(pid: &str) -> Result<Option<String>, String> {
    let Some(conn) = open_db()? else {
        return Ok(None);
    };
    Ok(face_sig_of(&conn, pid))
}

/// 全量人脸集签名（批量头像校验用：一次 GROUP BY 拿全部，避免 N 次查询）
pub fn face_sigs() -> Result<std::collections::HashMap<String, String>, String> {
    let mut out = std::collections::HashMap::new();
    let Some(conn) = open_db()? else {
        return Ok(out);
    };
    let mut stmt = conn
        .prepare("SELECT person_id, COUNT(*), COALESCE(MAX(id), 0) FROM faces GROUP BY person_id")
        .map_err(|e| format!("查询人脸集签名失败: {e}"))?;
    let rows = stmt
        .query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, i64>(1)?,
                r.get::<_, i64>(2)?,
            ))
        })
        .map_err(|e| format!("查询人脸集签名失败: {e}"))?;
    for row in rows.flatten() {
        out.insert(row.0, format!("{}:{}", row.1, row.2));
    }
    Ok(out)
}

/// 人物列表（id + 人脸集签名）：批量头像校验用，避免为每个 pid 单独查库
pub fn persons_with_sig() -> Result<Vec<(String, Option<String>)>, String> {
    let sigs = face_sigs()?;
    let Some(conn) = open_db()? else {
        return Ok(Vec::new());
    };
    let mut stmt = conn
        .prepare("SELECT id FROM persons ORDER BY face_count DESC, id ASC")
        .map_err(|e| format!("查询人物失败: {e}"))?;
    let ids: Vec<String> = stmt
        .query_map([], |r| r.get::<_, String>(0))
        .map_err(|e| format!("查询人物失败: {e}"))?
        .flatten()
        .collect();
    Ok(ids
        .into_iter()
        .map(|id| {
            let s = sigs.get(&id).cloned();
            (id, s)
        })
        .collect())
}

/// 重建结果：(备份路径, 人物数, 人脸数, 被清掉的 pid 列表)。
#[derive(Debug, Clone, Default)]
pub struct ResetReport {
    pub backup: String,
    pub persons: i64,
    pub faces: i64,
    /// 本次删掉的人物 id（调用方用它精准清头像/封面缓存，不去扫别账号的）
    pub pids: Vec<String>,
}

/// 清空**该账号**的人物（备份后）并返回报告。
///
/// 换模型/修复错乱后的**显式动作**（宿主二次确认后调用）：不做任何自动清库。
/// 账号隔离（BUG-2026-1212-001）：只删 `user_id` 匹配的行 —— 以前这里是无 WHERE
/// 的全表 DELETE，test 账号点一下能把 hao 的 948 个私人人物全清掉。
/// 备份仍整库做（回滚靠它，而不是只备份自己那部分）。
pub fn reset_registry(user_id: i64) -> Result<ResetReport, String> {
    let path = persons_db_path();
    if !path.is_file() {
        return Err(format!("人物注册表不存在: {}", path.display()));
    }
    let stamp = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let backup = path.with_file_name(format!("persons.db.bak-{stamp}"));
    std::fs::copy(&path, &backup).map_err(|e| format!("备份人物库失败: {e}"))?;
    let conn = rusqlite::Connection::open(&path).map_err(|e| format!("打开人物注册表失败: {e}"))?;
    ensure_user_columns(&conn)?;
    let mut out = ResetReport {
        backup: backup.to_string_lossy().into_owned(),
        ..Default::default()
    };
    conn.execute_batch("BEGIN IMMEDIATE")
        .map_err(|e| e.to_string())?;
    let r = (|| -> Result<(), String> {
        // 先收集 pid（清完后就没得查了）
        {
            let mut stmt = conn
                .prepare("SELECT id FROM persons WHERE user_id = ?1")
                .map_err(|e| e.to_string())?;
            let rows = stmt
                .query_map(rusqlite::params![user_id], |r| r.get::<_, String>(0))
                .map_err(|e| e.to_string())?;
            for r in rows {
                out.pids.push(r.map_err(|e| e.to_string())?);
            }
        }
        out.persons = out.pids.len() as i64;
        out.faces = conn
            .query_row(
                "SELECT COUNT(*) FROM faces WHERE user_id = ?1",
                rusqlite::params![user_id],
                |r| r.get(0),
            )
            .map_err(|e| e.to_string())?;
        // 人工修正覆盖也清：重建后 P 编号会重新分配，留着旧覆盖只会在
        // 「P001 换成了别人」之后把脸挂到错误的人身上。只清本账号照片上的。
        let _ = conn.execute(
            "DELETE FROM face_overrides WHERE photo_path IN \
             (SELECT photo_path FROM faces WHERE user_id = ?1)",
            rusqlite::params![user_id],
        );
        conn.execute(
            "DELETE FROM faces WHERE user_id = ?1",
            rusqlite::params![user_id],
        )
        .map_err(|e| e.to_string())?;
        conn.execute(
            "DELETE FROM persons WHERE user_id = ?1",
            rusqlite::params![user_id],
        )
        .map_err(|e| e.to_string())?;
        // 只删本账号的模型登记：下次 register 会写入当前激活模型（该账号的
        // 「全新安装」语义）；其他账号的登记与向量空间不受影响。
        let _ = conn.execute(
            "DELETE FROM meta WHERE key = ?1",
            rusqlite::params![format!("emb_model:u{user_id}")],
        );
        Ok(())
    })();
    match r {
        Ok(_) => conn.execute_batch("COMMIT").map_err(|e| e.to_string())?,
        Err(e) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(e);
        }
    }
    Ok(out)
}

// ===========================================================================
// 存量数据一次性迁移：人物/人脸按账号归属（BUG-2026-1212-001）
// ===========================================================================
//
// 为什么需要：persons.db 原本没有账号维度（persons/faces 两张表全账号共用），
// 任何人登录都能看到全部 948 个人物。加 user_id 列只是结构变更，存量行得靠
// **照片路径 → 相册目录 → 相册归属账号**推导出来。
//
// 关键决策：
// - 幂等：做完在 meta 里打 `user_scope_v1`，以后启动直接跳；
// - 人物取「所属人脸最多的那个账号」（实践里 100% 只有单一账号）；
//   真出现跨账号共用的 P 编号 → 拆分：给人少的那个账号新建一个 P 编号，
//   质心用那组脸重新算，并把拆分明细返回给调用方去重写 photos.db 的
//   person_ids（否则那几张照片的徽标/筛选会指向另一个账号的人物）；
// - 路径对不上任何相册（相册被删/换机）→ 跟它所属人物的账号走；
//   整张脸都无主（旧库重建过）→ 归给最早的账号；
// - 模型登记按账号存（emb_model:u{uid}）：把旧的全局值复制给每个有人的账号，
//   否则它们会被预检当成「模型已切换」而阻断扫描。

/// meta 里记录「按账号归属已迁移」的标记键
pub const USER_SCOPE_META_KEY: &str = "user_scope_v1";

/// 跨账号共用同一个 P 编号时的拆分记录（调用方拿去同步 photos.db）
#[derive(Debug, Clone, Default)]
pub struct ScopeSplit {
    /// 原人编号（保留给主体账号）
    pub old_pid: String,
    /// 给人少的账号新建的编号
    pub new_pid: String,
    /// 新编号归属的账号
    pub user_id: i64,
    /// 迁移到新编号下的照片路径
    pub paths: Vec<String>,
}

/// 迁移结果（启动只打一行日志用）
#[derive(Debug, Clone, Default)]
pub struct ScopeMigrationReport {
    pub already: bool,
    pub persons: usize,
    pub faces: usize,
    /// 路径对不上任何相册、跟随人物归属账号的脸数
    pub orphan_faces: usize,
    /// 无主数据兜底账号（取最早的账号）
    pub fallback_user: i64,
    pub splits: Vec<ScopeSplit>,
}

/// 补 user_id 列与索引（幂等；Python/旧 Rust 建的库都适用）
fn ensure_user_columns(conn: &rusqlite::Connection) -> Result<(), String> {
    for table in ["persons", "faces"] {
        let mut has = false;
        {
            let mut stmt = conn
                .prepare(&format!("PRAGMA table_info({table})"))
                .map_err(|e| format!("读取 {table} 表结构失败: {e}"))?;
            let cols = stmt
                .query_map([], |r| r.get::<_, String>(1))
                .map_err(|e| format!("读取 {table} 表结构失败: {e}"))?;
            for c in cols {
                if c.map_err(|e| format!("读取 {table} 列名失败: {e}"))? == "user_id" {
                    has = true;
                }
            }
        }
        if !has {
            conn.execute(
                &format!("ALTER TABLE {table} ADD COLUMN user_id INTEGER NOT NULL DEFAULT 0"),
                [],
            )
            .map_err(|e| format!("给 {table} 补 user_id 列失败: {e}"))?;
        }
    }
    let _ = conn.execute_batch(
        "CREATE INDEX IF NOT EXISTS idx_persons_user ON persons(user_id, id);\
         CREATE INDEX IF NOT EXISTS idx_faces_user_person ON faces(user_id, person_id);",
    );
    Ok(())
}

/// 照片路径 → 归属账号（取最长前缀命中的相册；对不上任何相册 → None）
fn owner_of_path(albums: &[(i64, String)], path: &str) -> Option<i64> {
    let mut best: Option<(usize, i64)> = None;
    for (uid, dir) in albums {
        if crate::persons::commands::p_is_under(dir, path) {
            let len = dir.len();
            if best.map(|(l, _)| len > l).unwrap_or(true) {
                best = Some((len, *uid));
            }
        }
    }
    best.map(|(_, uid)| uid)
}

/// 一组人脸的归一化质心（拆分子库用）；维度取第一张脸，异常返回 None
fn centroid_of_face_ids(conn: &rusqlite::Connection, ids: &[i64]) -> Option<Vec<u8>> {
    let mut acc: Vec<f32> = Vec::new();
    let mut n = 0f32;
    for chunk in ids.chunks(400) {
        let ph = placeholders(chunk.len(), 1);
        let sql = format!("SELECT embedding FROM faces WHERE id IN ({ph})");
        let mut stmt = conn.prepare(&sql).ok()?;
        let params: Vec<&dyn rusqlite::ToSql> =
            chunk.iter().map(|i| i as &dyn rusqlite::ToSql).collect();
        let rows = stmt
            .query_map(params.as_slice(), |r| r.get::<_, Vec<u8>>(0))
            .ok()?;
        for blob in rows.flatten() {
            let vals: Vec<f32> = blob
                .chunks_exact(4)
                .map(|b| f32::from_le_bytes([b[0], b[1], b[2], b[3]]))
                .collect();
            if acc.is_empty() {
                acc = vec![0.0; vals.len()];
            }
            if vals.len() != acc.len() {
                continue;
            }
            for (a, v) in acc.iter_mut().zip(vals.iter()) {
                *a += *v;
            }
            n += 1.0;
        }
    }
    if acc.is_empty() || n <= 0.0 {
        return None;
    }
    for a in acc.iter_mut() {
        *a /= n;
    }
    let norm = acc.iter().map(|v| v * v).sum::<f32>().sqrt();
    if norm > 1e-9 {
        for a in acc.iter_mut() {
            *a /= norm;
        }
    }
    Some(acc.iter().flat_map(|v| v.to_le_bytes()).collect())
}

/// 一次性迁移：把存量 persons/faces 按账号归属。
///
/// `albums`：全库相册 `(user_id, path)`（调用方从 photos.db 读，persons 模块
/// 不反向依赖 db 模块）。库不存在/无人物 → 返回 already=true 的空报告。
/// 无相册但有存量人物 → 不迁移也不打标记（下次有相册再试）。
pub fn migrate_user_scope(albums: &[(i64, String)]) -> Result<ScopeMigrationReport, String> {
    migrate_user_scope_at(&persons_db_path(), albums)
}

/// `migrate_user_scope` 的可测形态：显式给库路径（单测用临时库，不碰真实数据）。
pub fn migrate_user_scope_at(
    path: &Path,
    albums: &[(i64, String)],
) -> Result<ScopeMigrationReport, String> {
    if !path.is_file() {
        return Ok(ScopeMigrationReport {
            already: true,
            ..Default::default()
        });
    }
    let conn = rusqlite::Connection::open(path)
        .map_err(|e| format!("打开人物注册表失败: {e}"))?;
    let _ = conn.busy_timeout(std::time::Duration::from_secs(5));
    ensure_user_columns(&conn)?;
    let done = conn
        .query_row(
            "SELECT value FROM meta WHERE key = ?1",
            rusqlite::params![USER_SCOPE_META_KEY],
            |r| r.get::<_, String>(0),
        )
        .map(|v| v == "1")
        .unwrap_or(false);
    if done {
        return Ok(ScopeMigrationReport {
            already: true,
            ..Default::default()
        });
    }
    let fallback_user = albums.iter().map(|(u, _)| *u).min().unwrap_or(0);
    let pending: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM faces WHERE user_id = 0",
            [],
            |r| r.get(0),
        )
        .unwrap_or(0);
    if albums.is_empty() && pending > 0 {
        // 还没建任何相册却已有历史人物：现在没法判归属，留着下次启动再试
        crate::logger::log_warn(
            "[persons] 存量人物库待按账号迁移，但当前没有任何相册，本次跳过",
        );
        return Ok(ScopeMigrationReport {
            already: false,
            fallback_user,
            ..Default::default()
        });
    }

    // 1) 读出待迁移的人脸（path → 账号推导）
    struct PendingFace {
        id: i64,
        person_id: String,
        path: String,
    }
    let mut faces: Vec<PendingFace> = Vec::new();
    {
        let mut stmt = conn
            .prepare("SELECT id, person_id, photo_path FROM faces WHERE user_id = 0")
            .map_err(|e| format!("查询待迁移人脸失败: {e}"))?;
        let rows = stmt
            .query_map([], |r| {
                Ok(PendingFace {
                    id: r.get(0)?,
                    person_id: r.get(1)?,
                    path: r.get(2)?,
                })
            })
            .map_err(|e| format!("查询待迁移人脸失败: {e}"))?;
        for r in rows {
            faces.push(r.map_err(|e| format!("读取人脸行失败: {e}"))?);
        }
    }

    // 2) person → (账号 → 该账号下的脸 id / 路径)
    let mut per_person: std::collections::BTreeMap<
        String,
        std::collections::BTreeMap<i64, (Vec<i64>, Vec<String>)>,
    > = std::collections::BTreeMap::new();
    let mut orphan_faces = 0usize;
    for f in &faces {
        match owner_of_path(albums, &f.path) {
            Some(uid) => {
                let e = per_person.entry(f.person_id.clone()).or_default();
                let slot = e.entry(uid).or_default();
                slot.0.push(f.id);
                slot.1.push(f.path.clone());
            }
            None => orphan_faces += 1,
        }
    }

    let mut report = ScopeMigrationReport {
        already: false,
        fallback_user,
        orphan_faces,
        ..Default::default()
    };
    let legacy_model: Option<String> = conn
        .query_row("SELECT value FROM meta WHERE key = 'emb_model'", [], |r| {
            r.get::<_, String>(0)
        })
        .ok();

    conn.execute_batch("BEGIN IMMEDIATE")
        .map_err(|e| format!("开启事务失败: {e}"))?;
    let r = (|| -> Result<(), String> {
        // 3) 逐人物定归属（多账号共用 → 拆分）
        for (pid, by_user) in &per_person {
            let mut owners: Vec<(i64, usize)> = by_user
                .iter()
                .map(|(uid, (ids, _))| (*uid, ids.len()))
                .collect();
            owners.sort_by(|a, b| b.1.cmp(&a.1).then(a.0.cmp(&b.0)));
            let Some((main_uid, _)) = owners.first().copied() else {
                continue;
            };
            for (uid, _) in owners.iter().skip(1) {
                let (ids, paths) = &by_user[uid];
                let new_pid = next_person_id(&conn)?;
                let name: String = conn
                    .query_row(
                        "SELECT name FROM persons WHERE id = ?1",
                        rusqlite::params![pid],
                        |r| r.get(0),
                    )
                    .unwrap_or_else(|_| new_pid.clone());
                let centroid = centroid_of_face_ids(&conn, ids)
                    .unwrap_or_else(|| zero_centroid_blob(rec_model_dim(&active_rec_model_name())));
                conn.execute(
                    "INSERT INTO persons(id, name, centroid, face_count, created_at, user_id) \
                     VALUES(?1, ?2, ?3, ?4, ?5, ?6)",
                    rusqlite::params![
                        new_pid,
                        name,
                        centroid,
                        ids.len() as i64,
                        chrono_like_now(),
                        uid
                    ],
                )
                .map_err(|e| format!("拆分新建人物失败: {e}"))?;
                for chunk in ids.chunks(400) {
                    let ph = placeholders(chunk.len(), 3);
                    let sql = format!(
                        "UPDATE faces SET person_id = ?1, user_id = ?2 WHERE id IN ({ph})"
                    );
                    let mut params: Vec<&dyn rusqlite::ToSql> =
                        Vec::with_capacity(chunk.len() + 2);
                    params.push(&new_pid);
                    params.push(uid);
                    for id in chunk {
                        params.push(id);
                    }
                    conn.execute(&sql, params.as_slice())
                        .map_err(|e| format!("拆分迁移人脸失败: {e}"))?;
                }
                report.splits.push(ScopeSplit {
                    old_pid: pid.clone(),
                    new_pid,
                    user_id: *uid,
                    paths: paths.clone(),
                });
            }
            // 主体账号：整组的脸全部归它（含路径无主的那部分，跟随人物走）
            conn.execute(
                "UPDATE faces SET user_id = ?1 WHERE person_id = ?2 AND user_id = 0",
                rusqlite::params![main_uid, pid],
            )
            .map_err(|e| format!("归属人脸失败: {e}"))?;
            // 人脸数按实际行数校正（历史 face_count 会因人工改挂漂移）
            let cnt: i64 = conn
                .query_row(
                    "SELECT COUNT(*) FROM faces WHERE person_id = ?1",
                    rusqlite::params![pid],
                    |r| r.get(0),
                )
                .unwrap_or(0);
            conn.execute(
                "UPDATE persons SET user_id = ?1, face_count = ?2 WHERE id = ?3",
                rusqlite::params![main_uid, cnt, pid],
            )
            .map_err(|e| format!("归属人物失败: {e}"))?;
        }
        // 4) 没有脸的人物（FEAT-118 占位人物）：归兜底账号（历史库里全是
        //    hao 建的，取最早账号即对；以后新建的会自己带 user_id）
        conn.execute(
            "UPDATE persons SET user_id = ?1 WHERE user_id = 0",
            rusqlite::params![fallback_user],
        )
        .map_err(|e| format!("归属占位人物失败: {e}"))?;
        // 5) 模型登记按账号复制：每个有人的账号都拿到旧的全局档位，否则
        //    「registered=None + active=r50」会被预检当成模型切换而拦扫描
        if let Some(model) = &legacy_model {
            let mut stmt = conn
                .prepare("SELECT DISTINCT user_id FROM persons")
                .map_err(|e| e.to_string())?;
            let uids: Vec<i64> = stmt
                .query_map([], |r| r.get::<_, i64>(0))
                .map_err(|e| e.to_string())?
                .flatten()
                .collect();
            for uid in uids {
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES(?1, ?2)",
                    rusqlite::params![format!("emb_model:u{uid}"), model],
                )
                .map_err(|e| format!("登记账号模型失败: {e}"))?;
            }
        }
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?1, '1')",
            rusqlite::params![USER_SCOPE_META_KEY],
        )
        .map_err(|e| format!("写迁移标记失败: {e}"))?;
        Ok(())
    })();
    match r {
        Ok(_) => conn.execute_batch("COMMIT").map_err(|e| e.to_string())?,
        Err(e) => {
            let _ = conn.execute_batch("ROLLBACK");
            return Err(e);
        }
    }

    report.persons = conn
        .query_row("SELECT COUNT(*) FROM persons WHERE user_id != 0", [], |r| {
            r.get::<_, i64>(0)
        })
        .unwrap_or(0) as usize;
    report.faces = conn
        .query_row("SELECT COUNT(*) FROM faces WHERE user_id != 0", [], |r| {
            r.get::<_, i64>(0)
        })
        .unwrap_or(0) as usize;
    Ok(report)
}

/// 从 "(x1, y1, x2, y2)" 提取整数坐标
fn parse_bbox(raw: &str) -> Option<(i64, i64, i64, i64)> {    let nums: Vec<i64> = raw
        .split(|c: char| !(c.is_ascii_digit() || c == '-'))
        .filter(|s| !s.is_empty())
        .filter_map(|s| s.parse().ok())
        .collect();
    if nums.len() < 4 {
        return None;
    }
    let (x1, y1, x2, y2) = (nums[0], nums[1], nums[2], nums[3]);
    if x2 <= x1 || y2 <= y1 {
        return None;
    }
    Some((x1, y1, x2, y2))
}

/// 本地裁剪人物头像并写入 cache_path（96×96 JPEG）
///
/// JPEG 走分级降采样（1/1、1/2、1/4 取「裁剪框仍 ≥160px」的最小分辨率档，
/// 大图从秒级降到几十毫秒）；其他格式全尺寸解码后裁剪。
/// 任一步失败返回 Err，由调用方回退占位样式。
pub fn crop_avatar_local(pid: &str, cache_path: &Path) -> Result<(), String> {
    let Some(conn) = open_db()? else {
        return Err("人物注册表不存在".into());
    };
    let (photo_path, bbox_raw) =
        representative_face(&conn, pid).ok_or_else(|| format!("人物无登记人脸: {pid}"))?;
    if !Path::new(&photo_path).is_file() {
        return Err(format!("代表脸原图不存在: {photo_path}"));
    }
    let (x1, y1, x2, y2) = parse_bbox(&bbox_raw).ok_or_else(|| format!("bbox 格式异常: {bbox_raw}"))?;

    // 外扩 12% 并夹紧到图内
    let bw = x2 - x1;
    let bh = y2 - y1;
    let dx = (bw as f64 * 0.12) as i64;
    let dy = (bh as f64 * 0.12) as i64;

    // BUG-2026-1027-004：不能按扩展名判 JPEG —— 库里 95 条人脸原图是 PNG 却叫 .jpg，
    // 交给 jpeg_decoder 会报「无法读取图片头信息」，那批人物永远没有头像。
    let is_jpeg = crate::avatar::is_jpeg_file(Path::new(&photo_path));

    // BUG-2026-1014-002：bbox 来自 Python 检测侧，那边已按 EXIF 转正，故 bbox
    // 处于**显示坐标系**。此处若不解码后同样转正，就会「拿转正后的坐标去裁躺倒的
    // 像素」，裁出背景或半张脸。故这里先读 Orientation，JPEG 降采样按**转正后**
    // 的目标尺寸请求（省内存），解码后再转正，最后裁剪。
    let orientation = crate::exif_orient::read_orientation(Path::new(&photo_path));

    let dynamic_img = if is_jpeg {
        // 分级降采样：从 1/8 起找「裁剪框缩放后仍 ≥160px」的最大降采样档（最快），
        // 都不够清晰则退回全分辨率（1/1）
        let mut chosen = 1u32;
        for &d in &[8u32, 4, 2] {
            if (bw.min(bh)) as f64 / d as f64 >= 160.0 {
                chosen = d;
                break;
            }
        }
        // 先读头拿原尺寸
        let probe = std::fs::File::open(&photo_path).map_err(|e| format!("打开原图失败: {e}"))?;
        let mut head = jpeg_decoder::Decoder::new(std::io::BufReader::new(probe));
        let _ = head.read_info();
        let info = head.info().ok_or("无法读取图片头信息")?;
        let (w0, h0) = (info.width as u32, info.height as u32);
        // bbox 在显示坐标系 → 降采样目标尺寸也按转正后的宽高来请求，
        // 否则 6/8 方向会向解码器要错的长宽比（拿到的是错轴的缩放图）。
        let (ori_w, ori_h) = crate::exif_orient::oriented_dims(w0, h0, orientation);
        let tw = ((ori_w + chosen - 1) / chosen).clamp(1, u16::MAX as u32) as u16;
        let th = ((ori_h + chosen - 1) / chosen).clamp(1, u16::MAX as u32) as u16;
        let file2 = std::fs::File::open(&photo_path).map_err(|e| format!("打开原图失败: {e}"))?;
        let mut dec2 = jpeg_decoder::Decoder::new(std::io::BufReader::new(file2));
        let _ = dec2.scale(tw, th);
        let pixels = dec2.decode().map_err(|e| format!("JPEG 解码失败: {e:?}"))?;
        let info2 = dec2.info().ok_or("无法读取解码信息")?;
        let aw = (info2.width as u32).max(1);
        let ah = (info2.height as u32).max(1);
        // 解码 → 按 EXIF 转正（在小图上转，省 CPU/内存）
        let decoded = crate::exif_orient::apply_orientation(
            image::DynamicImage::ImageRgb8(
                image::RgbImage::from_raw(aw, ah, pixels).ok_or("像素数据长度不符")?,
            ),
            orientation,
        );
        // 转正后的实际尺寸，用于把 bbox（显示坐标系）映射到解码图
        let (fw, fh) = (decoded.width().max(1), decoded.height().max(1));
        let sw = fw as f64 / ori_w.max(1) as f64;
        let sh = fh as f64 / ori_h.max(1) as f64;
        let cx = (((x1 - dx).max(0)) as f64 * sw) as u32;
        let cy = (((y1 - dy).max(0)) as f64 * sh) as u32;
        let cw = ((bw + 2 * dx) as f64 * sw).min((fw - cx.min(fw)) as f64).max(1.0) as u32;
        let ch = ((bh + 2 * dy) as f64 * sh).min((fh - cy.min(fh)) as f64).max(1.0) as u32;
        decoded.crop_imm(cx.min(fw), cy.min(fh), cw, ch)
    } else {
        // 按**内容**解码（image::open 按扩展名猜格式，PNG 内容叫 .jpg 时会报 Illegal start bytes）
        let img = crate::imgio::open_any(std::path::Path::new(&photo_path))?;
        let img = crate::exif_orient::apply_orientation(img, orientation);
        let cx1 = (x1 - dx).max(0) as u32;
        let cy1 = (y1 - dy).max(0) as u32;
        img.crop_imm(
            cx1,
            cy1,
            (bw + 2 * dx).min(img.width().saturating_sub(cx1) as i64).max(1) as u32,
            (bh + 2 * dy).min(img.height().saturating_sub(cy1) as i64).max(1) as u32,
        )
    };

    let avatar = dynamic_img.resize_exact(96, 96, image::imageops::FilterType::Triangle);
    if let Some(parent) = cache_path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("创建头像目录失败: {e}"))?;
    }
    avatar
        .save_with_format(cache_path, image::ImageFormat::Jpeg)
        .map_err(|e| format!("写头像缓存失败: {e}"))
}

/// FEAT-124：人物卡封面 —— 4:5 竖版，以人脸框为中心、四周外扩 35%
///
/// 与 [`crop_avatar_local`]（96×96 圆头像）的分工：那个给合并弹窗/小圆片用，
/// 这个给人物卡当「照片封面」—— 用户要的是「显示照片或照片的裁切」，不是头像。
///
/// 与头像共用同一条解码纪律（BUG-2026-1027-004）：JPEG 走 `jpeg_decoder` 降采样快路径，
/// 其余格式一律走 `imgio::open_any` 按**魔数**解码（不信扩展名）。
/// 封面输出尺寸与裁切参数（模块级：自动裁切与「用户指定照片」裁切共用一套口径）
const OUT_W: u32 = 480;
const OUT_H: u32 = 600;
/// 封面宽高比（4:5）
const COVER_RATIO: f64 = 4.0 / 5.0;
/// 人脸边长之外的留白比例（0.35 → 裁切框约为脸的 1.7 倍）
const COVER_EXPAND: f64 = 0.35;

/// 解码成「显示坐标系」的图（已按 EXIF 转正），并返回 显示坐标 → 解码坐标 的缩放比
///
/// 两条解码纪律合在这里，供「自动封面」与「用户指定照片封面」共用：
/// - JPEG 走 `jpeg_decoder` 分级降采样（短边降到 >= `min_short_side` 即可，不必全解码，
///   大图从秒级降到几十毫秒）；
/// - 其余格式（含「PNG 内容叫 .jpg」那批，BUG-2026-1027-004）按**魔数**解码，不信扩展名。
fn decode_display(
    photo_path: &str,
    min_short_side: u32,
) -> Result<(image::DynamicImage, f64, f64), String> {
    let orientation = crate::exif_orient::read_orientation(Path::new(photo_path));
    if !crate::avatar::is_jpeg_file(Path::new(photo_path)) {
        // 非 JPEG：按魔数解码后转正，坐标与显示坐标系 1:1
        let raw = crate::imgio::open_any(Path::new(photo_path))?;
        let img = crate::exif_orient::apply_orientation(raw, orientation);
        return Ok((img, 1.0, 1.0));
    }
    use std::io::BufReader;
    let probe = std::fs::File::open(photo_path).map_err(|e| format!("打开原图失败: {e}"))?;
    let mut head = jpeg_decoder::Decoder::new(BufReader::new(probe));
    let _ = head.read_info();
    let info = head.info().ok_or("无法读取图片头信息")?;
    let (w0, h0) = (info.width as u32, info.height as u32);
    let (ow, oh) = crate::exif_orient::oriented_dims(w0, h0, orientation);
    // 降采样档：转正后短边降到 >= 目标长边就够用，不必全解码
    let mut chosen = 1u32;
    for &d in &[8u32, 4, 2] {
        if (ow.min(oh)) as f64 / d as f64 >= min_short_side as f64 {
            chosen = d;
            break;
        }
    }
    let tw = ((ow + chosen - 1) / chosen).clamp(1, u16::MAX as u32) as u16;
    let th = ((oh + chosen - 1) / chosen).clamp(1, u16::MAX as u32) as u16;
    let file2 = std::fs::File::open(photo_path).map_err(|e| format!("打开原图失败: {e}"))?;
    let mut dec = jpeg_decoder::Decoder::new(BufReader::new(file2));
    let _ = dec.scale(tw, th);
    let pixels = dec.decode().map_err(|e| format!("JPEG 解码失败: {e:?}"))?;
    let info2 = dec.info().ok_or("无法读取解码信息")?;
    let (aw, ah) = ((info2.width as u32).max(1), (info2.height as u32).max(1));
    let img = crate::exif_orient::apply_orientation(
        image::DynamicImage::ImageRgb8(
            image::RgbImage::from_raw(aw, ah, pixels).ok_or("像素数据长度不符")?,
        ),
        orientation,
    );
    let (fw, fh) = (img.width().max(1), img.height().max(1));
    Ok((
        img,
        fw as f64 / ow.max(1) as f64,
        fh as f64 / oh.max(1) as f64,
    ))
}

/// 按矩形裁 4:5 封面并落盘（唯一写盘出口：自动裁切与自选裁切都走这里）
fn save_cover(
    decoded: &image::DynamicImage,
    rect: (u32, u32, u32, u32),
    cache_path: &Path,
) -> Result<(), String> {
    let (cx, cy, cw, ch) = rect;
    let cover = decoded
        .crop_imm(cx, cy, cw, ch)
        .resize_exact(OUT_W, OUT_H, image::imageops::FilterType::Triangle);
    if let Some(parent) = cache_path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("创建封面目录失败: {e}"))?;
    }
    cover
        .save_with_format(cache_path, image::ImageFormat::Jpeg)
        .map_err(|e| format!("写封面缓存失败: {e}"))
}

/// 中部最大 4:5 矩形（无脸可依据时的兜底：既不裁到怪角度，也不裁出空白）
fn cover_rect_center(w: u32, h: u32, ratio: f64) -> (u32, u32, u32, u32) {
    let (wf, hf) = (w as f64, h as f64);
    let mut cw = wf;
    let mut ch = cw / ratio.max(0.01);
    if ch > hf {
        ch = hf;
        cw = ch * ratio.max(0.01);
    }
    (
        ((wf - cw) / 2.0).round().max(0.0) as u32,
        ((hf - ch) / 2.0).round().max(0.0) as u32,
        cw.round().max(1.0) as u32,
        ch.round().max(1.0) as u32,
    )
}

/// 某人物在**指定照片**里的人脸框（bbox 文本）；该照片没登记这个人的人脸则 None
fn face_bbox_for_photo(conn: &rusqlite::Connection, pid: &str, photo_path: &str) -> Option<String> {
    conn.query_row(
        "SELECT bbox FROM faces WHERE person_id = ?1 AND photo_path = ?2 ORDER BY id ASC LIMIT 1",
        rusqlite::params![pid, photo_path],
        |r| r.get(0),
    )
    .ok()
}

pub fn crop_face_cover_local(pid: &str, cache_path: &Path) -> Result<(), String> {
    let Some(conn) = open_db()? else {
        return Err("人物注册表不存在".into());
    };
    let (photo_path, bbox_raw) =
        representative_face(&conn, pid).ok_or_else(|| format!("人物无登记人脸: {pid}"))?;
    if !Path::new(&photo_path).is_file() {
        return Err(format!("代表脸原图不存在: {photo_path}"));
    }
    let (x1, y1, x2, y2) =
        parse_bbox(&bbox_raw).ok_or_else(|| format!("bbox 格式异常: {bbox_raw}"))?;

    let (decoded, sx, sy) = decode_display(&photo_path, OUT_H)?;
    let (fw, fh) = (decoded.width().max(1), decoded.height().max(1));
    let rect = cover_rect(
        fw,
        fh,
        (x1 as f64 * sx, y1 as f64 * sy, x2 as f64 * sx, y2 as f64 * sy),
        COVER_RATIO,
        COVER_EXPAND,
    );
    save_cover(&decoded, rect, cache_path)
}

/// 用户指定的照片 → 4:5 人物卡封面（BUG-2026-1028-013）
///
/// 为什么需要它：人物卡画的是 cover（FEAT-124），只改 96×96 头像时卡片毫无变化，
/// 用户看到的就是「设置了新头像但没效果」。所以同一个动作必须也把封面换成这张照片。
/// 裁切依据：该照片里这个人的脸框（有则贴脸裁）；没有就退化为整图中部 4:5。
pub fn crop_photo_cover_local(
    pid: &str,
    photo_path: &str,
    cache_path: &Path,
) -> Result<(), String> {
    if !Path::new(photo_path).is_file() {
        return Err(format!("所选照片不存在: {photo_path}"));
    }
    let bbox = open_db()
        .ok()
        .flatten()
        .and_then(|conn| face_bbox_for_photo(&conn, pid, photo_path))
        .and_then(|raw| parse_bbox(&raw));

    let (decoded, sx, sy) = decode_display(photo_path, OUT_H)?;
    let (fw, fh) = (decoded.width().max(1), decoded.height().max(1));
    let rect = match bbox {
        Some((x1, y1, x2, y2)) => cover_rect(
            fw,
            fh,
            (x1 as f64 * sx, y1 as f64 * sy, x2 as f64 * sx, y2 as f64 * sy),
            COVER_RATIO,
            COVER_EXPAND,
        ),
        None => cover_rect_center(fw, fh, COVER_RATIO),
    };
    save_cover(&decoded, rect, cache_path)
}

/// 以人脸框为中心算一个固定宽高比的裁切矩形（夹紧到图内，永不越界）
///
/// 垂直方向略上移 6%：人像封面的视觉重心在眼睛附近，居中会让头顶贴边。
fn cover_rect(
    w: u32,
    h: u32,
    bbox: (f64, f64, f64, f64),
    ratio: f64,
    expand: f64,
) -> (u32, u32, u32, u32) {
    let (x1, y1, x2, y2) = bbox;
    let face = ((x2 - x1).abs()).max((y2 - y1).abs()).max(1.0);
    let mut cw = face * (1.0 + 2.0 * expand);
    let mut ch = cw / ratio.max(0.01);
    // 先按比例缩到图内（保持宽高比）
    if cw > w as f64 {
        let s = w as f64 / cw;
        cw *= s;
        ch *= s;
    }
    if ch > h as f64 {
        let s = h as f64 / ch;
        cw *= s;
        ch *= s;
    }
    let fx = (x1 + x2) / 2.0;
    let fy = (y1 + y2) / 2.0 - ch * 0.06;
    let cx = (fx - cw / 2.0).clamp(0.0, (w as f64 - cw).max(0.0));
    let cy = (fy - ch / 2.0).clamp(0.0, (h as f64 - ch).max(0.0));
    (
        cx.round() as u32,
        cy.round() as u32,
        cw.round().max(1.0) as u32,
        ch.round().max(1.0) as u32,
    )
}

/// FEAT-047：人物自选头像 —— 用户指定一张照片作为头像封面
///
/// 中心方裁 96×96 JPEG（与自动裁剪同尺寸）写入 cache_path；覆盖后
/// `get_person_avatar` 的 is_file() 缓存判断自然命中自选结果，
/// 优先于 crop_avatar_local 的代表脸自动裁剪。
/// photo_path 的归属由调用方保证（人物照片弹窗内来源），这里只负责落盘。
pub fn set_avatar_from_photo(photo_path: &Path, cache_path: &Path) -> Result<(), String> {
    crate::avatar::crop_square(photo_path, cache_path, 96)
}


pub mod commands {
use tauri::Manager;

// =====================================================================
// 以下命令自 lib.rs 迁入（lib.rs 瘦身）：人物页命令层
// =====================================================================


/// 人物照片条目 —— 对应前端 `PersonPhotoItem`：
///  - path: 原图绝对路径
///  - thumb: 已算好的网格缩略图缓存路径（生成失败/未识别相册时为 None）
///  - album_id: 照片归属相册（解析失败为 None）
#[derive(Debug, Clone, serde::Serialize)]
pub struct PersonPhotoItem {
    pub path: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub thumb: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub album_id: Option<i64>,
}


/// FEAT-124：取一张人物卡封面（4:5 照片裁切）
///
/// 命中且签名一致 → 直接返回；否则现场裁切。与 `get_person_avatar` 同构，
/// 只是尺寸/用途不同（480×600 给卡片当照片，不是 96×96 头像）。
#[tauri::command]
pub async fn get_person_cover(
    pid: String,
    force_refresh: Option<bool>,
    app: tauri::AppHandle,
    session: tauri::State<'_, crate::SessionState>,
) -> Result<String, String> {
    // 账号隔离：pid 只能取本账号名下的人物封面
    let user_id = crate::require_user(&session)?;
    if !crate::persons::person_exists(&pid, user_id) {
        return Err(format!("人物不存在: {pid}"));
    }
    let dir = crate::avatar::commands::avatars_dir(&app)?;
    let (path, _sig) = crate::avatar::cover_paths(&dir, &pid);
    if !force_refresh.unwrap_or(false)
        && crate::avatar::cover_cache_valid(&dir, &pid, crate::persons::face_sig(&pid)?.as_deref())
    {
        return Ok(path.to_string_lossy().into_owned());
    }
    let _t = log_call!("get_person_cover", &format!("pid={pid}"));
    let dir2 = dir.clone();
    let pid2 = pid.clone();
    let out = path.clone();
    let r = tauri::async_runtime::spawn_blocking(move || {
        crate::persons::crop_face_cover_local(&pid2, &out)?;
        crate::avatar::write_cover_sig(&dir2, &pid2);
        Ok::<String, String>(out.to_string_lossy().into_owned())
    })
    .await
    .map_err(|e| format!("封面任务线程失败: {e}"))?;
    match &r {
        Ok(_) => crate::logger::log_call_end_with("get_person_cover", _t, "OK | cropped"),
        Err(e) => crate::logger::log_call_end_with("get_person_cover", _t, &format!("ERR | {e}")),
    }
    r
}

/// FEAT-124：批量取人物卡封面（只查本地缓存）
///
/// 与 `get_person_avatars_bulk` 同一套纪律：
/// - 命中（签名一致）→ 返回路径；
/// - 未命中 → 返回 null，并**排队后台裁切**，完成后 emit `person-cover-refreshed`，
///   前端渐进替换 —— 933 人现场裁一轮要 40~75 s，不能阻塞列表首屏。
#[tauri::command]
pub async fn get_person_covers_bulk(
    pids: Vec<String>,
    app: tauri::AppHandle,
    session: tauri::State<'_, crate::SessionState>,
) -> Result<Vec<Option<String>>, String> {
    let _t = log_call!("get_person_covers_bulk", &format!("count={}", pids.len()));
    // 账号隔离：批量取封面时只认真实属本账号的 pid（名单本来来自 list_persons，
    // 这里判一次是为了不让构造出来的 pid 把别账号的封面读出去）
    let user_id = crate::require_user(&session)?;
    let owned: std::collections::HashSet<String> = crate::persons::list_persons(user_id)?
        .into_iter()
        .map(|p| p.id)
        .collect();
    let dir = crate::avatar::commands::avatars_dir(&app)?;
    let dir2 = dir.clone();
    let list = pids.clone();
    let (out, stale) = tauri::async_runtime::spawn_blocking(move || {
        let sigs: std::collections::HashMap<String, Option<String>> =
            crate::persons::persons_with_sig().unwrap_or_default().into_iter().collect();
        let mut out: Vec<Option<String>> = Vec::with_capacity(list.len());
        let mut stale: Vec<String> = Vec::new();
        for pid in &list {
            // 不属本账号的 pid：保持**长度对齐**返 null（前端按位置索引取封面）
            if !owned.contains(pid) {
                out.push(None);
                continue;
            }
            let (jpg, _sig) = crate::avatar::cover_paths(&dir2, pid);
            let cur = sigs.get(pid).and_then(|s| s.as_deref());
            if crate::avatar::cover_cache_valid(&dir2, pid, cur) {
                out.push(Some(jpg.to_string_lossy().into_owned()));
            } else {
                out.push(None);
                if sigs.contains_key(pid) {
                    stale.push(pid.clone());
                }
            }
        }
        (out, stale)
    })
    .await
    .map_err(|e| format!("批量封面任务线程失败: {e}"))?;

    let hit = out.iter().filter(|x| x.is_some()).count();
    crate::logger::log_call_end_with(
        "get_person_covers_bulk",
        _t,
        &format!("OK | hit={hit} miss={} stale={}", out.len() - hit, stale.len()),
    );

    if !stale.is_empty() {
        let dir3 = dir.clone();
        let app3 = app.clone();
        tauri::async_runtime::spawn_blocking(move || {
            let t0 = std::time::Instant::now();
            let mut fixed = 0usize;
            for pid in &stale {
                let (jpg, _sig) = crate::avatar::cover_paths(&dir3, pid);
                if crate::persons::crop_face_cover_local(pid, &jpg).is_ok() {
                    crate::avatar::write_cover_sig(&dir3, pid);
                    fixed += 1;
                    let _ = tauri::Emitter::emit(
                        &app3,
                        "person-cover-refreshed",
                        crate::avatar::CoverRefreshed {
                            pid: pid.clone(),
                            path: jpg.to_string_lossy().into_owned(),
                        },
                    );
                }
            }
            crate::logger::log_info(&format!(
                "[avatar] 后台裁切封面完成：{fixed}/{} 张，{}ms",
                stale.len(),
                t0.elapsed().as_millis()
            ));
        });
    }
    Ok(out)
}

/// 读取某人物出现的照片：直接查询已算好的缩略图缓存地址；
/// 未缓存的照片现场补齐（BUG-2026-0916-001，原文档“不重新运算缩略图”已过时）。
///
/// FEAT-200 分页：`limit` + `offset` 切片发生在**缩略图构建之前** ——
/// 大人物（千张级）首屏只构建当前页的缩略图，滚动再补，与分类页同款节奏。
/// 排序来自 list_person_photos 的 `ORDER BY created_at, id`，稳定 → OFFSET 不重不漏。
///
/// 必须 async + spawn_blocking（BUG-2026-0910-003）：大人物全缺图时现场生成
/// 缩略图实测 1.7s（884 张），同步命令跑在主线程会冻结全部窗口——所有界面卡死、
/// 日志副窗口连关闭都无响应。
/// in-flight 合并表（PERF-2026-1221-001）：key = user_id|pid|offset|limit，
/// value = 结果广播 sender。同参数并发请求只执行一次，跟随者直接收结果。
/// （前端防重入只挡得住同一组件的重复触发；多入口/多窗口同时拉同一人物
/// 仍会产生两个请求，后端这一层兜底——上次 46s/34s 两条 SLOW 就是这种叠加。）
static PERSON_PHOTOS_INFLIGHT: std::sync::LazyLock<
    std::sync::Mutex<
        std::collections::HashMap<
            String,
            tokio::sync::broadcast::Sender<Result<Vec<PersonPhotoItem>, String>>,
        >,
    >,
> = std::sync::LazyLock::new(|| std::sync::Mutex::new(std::collections::HashMap::new()));

/// `get_person_photos` 的实际执行体（in-flight 领导者跑这里）
async fn build_person_photos_inner(
    pid: String,
    limit: Option<usize>,
    offset: Option<usize>,
    app: &tauri::AppHandle,
    state: &tauri::State<'_, crate::AppState>,
    session: &tauri::State<'_, crate::SessionState>,
) -> Result<Vec<PersonPhotoItem>, String> {
    let _t = log_call!(
        "get_person_photos",
        &format!("pid={pid} limit={:?} offset={:?}", limit, offset)
    );
    let user_id = crate::require_user(session)?;
    // 账号隔离：先验 pid 属本账号，再取照片
    crate::persons::ensure_person_owned(&pid, user_id)?;
    let mut paths = crate::persons::list_person_photos(&pid)?;
    // 短锁取归属数据（MutexGuard 不得跨 spawn_blocking 边界，同 get_photo_thumbs 模式）
    let albums: Vec<(i64, String)> = {
        let db = state.0.lock().map_err(|e| e.to_string())?;
        // FEAT-240：并入规则层来源（绑定人物在 photo_content_scan 里被注入的
        // 照片）。占位人物无 faces 行，全靠这里出图；真实人物则补绑定册里
        // 识别没命中的照片。账号隔离：规则层查询也必须按 user_id 过滤，否则
        // 同一个人物编号下会把别账号的照片抖出去（旧实现只按 person_ids LIKE）。
        match db.list_photo_paths_by_person(user_id, &pid) {
            Ok(extra) => {
                paths = crate::persons::merge_person_photo_paths(paths, extra);
            }
            Err(e) => {
                crate::logger::log_error(
                    "get_person_photos",
                    &format!("规则层照片来源查询失败 pid={pid}: {e:?}"),
                );
            }
        }
        db.get_albums(user_id)
            .map_err(|e| e.to_string())?
            .into_iter()
            .map(|a| (a.id, a.path))
            .collect()
    };
    // 分页切片：放在 spawn_blocking 之前，缺图补齐的重活只落在当前页
    // （切片在规则层合并之后：占位人物的首页就是绑定册照片）
    let offset = offset.unwrap_or(0).min(paths.len());
    let limit = limit.unwrap_or(300).clamp(1, 5000);
    paths = paths.drain(offset..).take(limit).collect::<Vec<_>>();
    let thumbs_dir = crate::thumbs_dir(&app).ok();

    // PERF-2026-1221-001：先查 photo_thumb_cache 表（0 IO 命中层）——
    // 扫描预热 / 其他页面生成过的缩略图直接从表里拿路径，文件不再逐个 stat。
    // 表命中项（thumb_path 仍存活）直接填充，剩余项才交给文件系统/生成层。
    let table_hits: std::collections::HashMap<String, String> = {
        let db = state.0.lock().map_err(|e| e.to_string())?;
        let hashes: Vec<String> = paths
            .iter()
            .filter_map(|p| {
                let pp = std::path::Path::new(p);
                let md = std::fs::metadata(pp).ok()?;
                let mtime_ns = md
                    .modified()
                    .ok()
                    .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                    .map(|d| d.as_nanos())
                    .unwrap_or(0);
                Some(crate::thumbnail::thumb_photo_hash(pp, md.len(), mtime_ns))
            })
            .collect();
        db.lookup_thumb_caches(&hashes)
            .map(|hits| {
                hits.into_iter()
                    .filter(|h| {
                        !h.thumb_path.is_empty()
                            && std::path::Path::new(&h.thumb_path).is_file()
                    })
                    .map(|h| (h.photo_hash, h.thumb_path))
                    .collect()
            })
            .unwrap_or_default()
    };

    // 重活（解码原图→缩放→编码→落盘）放阻塞线程执行
    let (out, generated, unresolved, gen_failed, unresolved_samples, fs_hits, new_recs) =
        tauri::async_runtime::spawn_blocking(move || {
            build_person_photo_items(paths, albums, thumbs_dir, user_id, &table_hits)
        })
        .await
        .map_err(|e| format!("人物照片任务线程失败: {e}"))?;

    // 生成/文件系统命中的新映射写回 photo_thumb_cache 表（短锁批量 upsert，
    // 让时间线/智能搜索等入口下次 0 IO 命中；失败只记日志不影响本次返回）
    if !new_recs.is_empty() {
        let db = state.0.lock().map_err(|e| e.to_string())?;
        if let Err(e) = db.upsert_thumb_caches(&new_recs) {
            crate::logger::log_error(
                "get_person_photos",
                &format!("缩略图缓存写回失败: {e:?}"),
            );
        }
    }
    let unresolved_hint = if unresolved_samples.is_empty() {
        String::new()
    } else {
        format!(" | 无归属样例: {:?}", unresolved_samples)
    };
    crate::logger::log_call_end_with(
        "get_person_photos",
        _t,
        &format!(
            "OK | n={} thumb_hit={} generated={generated} unresolved={unresolved} gen_failed={gen_failed}{unresolved_hint}",
            out.len(),
            fs_hits,
        ),
    );
    Ok(out)
}

/// 人物照片列表：智慧相册人物详情页分页拉取（带 in-flight 合并）
///
/// PERF-2026-1221-001：同参数（user_id|pid|offset|limit）并发请求只执行一次，
/// 其余请求挂起等待并共享结果——上次事故里同一批 300 张缩略图被两条并发
/// 请求各生成一遍（46s + 34s 同秒返回），前端防重入只挡住单组件内重复，
/// 多入口（focusPid 自动打开 + 点击 + 多窗口）仍可能叠加，后端兜底。
#[tauri::command]
pub async fn get_person_photos(
    pid: String,
    limit: Option<usize>,
    offset: Option<usize>,
    app: tauri::AppHandle,
    state: tauri::State<'_, crate::AppState>,
    session: tauri::State<'_, crate::SessionState>,
) -> Result<Vec<PersonPhotoItem>, String> {
    // key 只用 limit/offset 的归一值，与 inner 内切片口径一致
    let norm_limit = limit.unwrap_or(300).clamp(1, 5000);
    let norm_offset = offset.unwrap_or(0);
    let user_id = crate::require_user(&session)?;
    let key = format!("{}|{}|{}|{}", user_id, pid, norm_offset, norm_limit);

    // ① 已有同参数任务在跑 → 订阅它的广播，不重复执行
    // （锁内只取 Receiver，守卫在 await 前结束 —— MutexGuard 非 Send，
    //   不能跨 .recv().await，否则 future 不满足 Tauri 命令的 Send 约束）
    let follower_rx = {
        let map = PERSON_PHOTOS_INFLIGHT.lock().unwrap_or_else(|e| e.into_inner());
        map.get(&key).map(|tx| tx.subscribe())
    };
    if let Some(mut rx) = follower_rx {
        crate::logger::log_info(&format!(
            "[get_person_photos] in-flight 合并命中 key={key}，跟随现有执行"
        ));
        return match rx.recv().await {
            Ok(res) => res,
            Err(tokio::sync::broadcast::error::RecvError::Lagged(_)) => {
                Err("in-flight 结果通道滞后，请重试".into())
            }
            Err(_) => Err("in-flight 任务已结束，请重试".into()),
        };
    }

    // ② 首个请求：注册广播通道后自己当领导者执行
    let (tx, _rx) = tokio::sync::broadcast::channel(4);
    let double_check_rx = {
        let mut map = PERSON_PHOTOS_INFLIGHT.lock().unwrap_or_else(|e| e.into_inner());
        // 双检：注册间隙可能有并发请求刚注册同一 key → 直接跟随它
        if let Some(existing) = map.get(&key) {
            Some(existing.subscribe())
        } else {
            map.insert(key.clone(), tx.clone());
            None
        }
    };
    if let Some(mut rx) = double_check_rx {
        return match rx.recv().await {
            Ok(res) => res,
            Err(_) => Err("in-flight 任务已结束，请重试".into()),
        };
    }

    // ③ 执行（无论成败都广播并摘除表项，防止永久残留堵死后续请求）
    let res = build_person_photos_inner(pid, Some(norm_limit), Some(norm_offset), &app, &state, &session).await;
    {
        let mut map = PERSON_PHOTOS_INFLIGHT.lock().unwrap_or_else(|e| e.into_inner());
        map.remove(&key);
    }
    let _ = tx.send(res.clone());
    res
}


/// `get_person_photos` 的重活部分（纯文件系统 + CPU），由 spawn_blocking 调用。
///
/// PERF-2026-1221-001 重构（原实现串行逐张 ensure_grid_thumb，300 张冷缓存
/// 实测 20~46s —— 日志见 app.log 2026-12-21 16:26/16:29）：
/// 1. 串行阶段只做轻活：解析归属相册 + 算缓存文件名（thumb/grid/album_<id>_photo_<指纹>.jpg）
///    + stat 检查磁盘缓存 → 命中直接用（用户设计：生成一次永久复用，下次读文件夹）；
/// 2. 未命中项按相册分组交给 `ensure_grid_thumbs_with_lookup`（内部走进程级
///    thumb_pool 4 路并行 + JPEG DCT 快速解码），结果按 (相册, 原路径) 映射回填；
/// 3. 顺序保持与输入一致（分页 OFFSET 依赖稳定排序，不重不漏）。
///
/// `table_hits`：命令层已查过的 photo_thumb_cache 表命中（hash → thumb_path），
/// 文件系统阶段跳过这些项（它们的结果已由命令层直接填充）。
///
/// 返回 (items, generated, unresolved, gen_failed, 无归属样例, 文件系统命中数, 新记录)
pub fn build_person_photo_items(
    paths: Vec<String>,
    albums: Vec<(i64, String)>,
    thumbs_dir: Option<std::path::PathBuf>,
    user_id: i64,
    table_hits: &std::collections::HashMap<String, String>,
) -> (
    Vec<PersonPhotoItem>,
    usize,
    usize,
    usize,
    Vec<String>,
    usize,
    Vec<crate::db::ThumbCacheRecord>,
) {
    let mut items: Vec<Option<PersonPhotoItem>> = Vec::with_capacity(paths.len());
    let mut unresolved = 0usize;
    let mut gen_failed = 0usize;
    let mut unresolved_samples: Vec<String> = Vec::new();
    // 待生成项：(输入下标, 原路径, thumb_album, 归属相册 Option)。
    // resolved 单独携带：失败占位条目的 album_id 语义必须与旧实现一致（None=无归属）。
    let mut to_generate: Vec<(usize, String, i64, Option<i64>)> = Vec::new();
    // 文件系统缓存命中数（用户语义：读文件夹就能拿到的）
    let mut fs_hits = 0usize;

    // ---- 阶段 1（串行，纯 stat/指纹）：解析归属 + 查磁盘缓存 ----
    for (idx, path) in paths.iter().enumerate() {
        // 解析归属相册 → 计算缩略图缓存名 → 若存在直接复用
        let resolved: Option<i64> = albums
            .iter()
            .filter(|(_, ap)| crate::persons::commands::p_is_under(ap, path))
            .max_by_key(|(_, ap)| ap.len())
            .map(|(id, _)| *id);
        if resolved.is_none() {
            unresolved += 1;
            if unresolved_samples.len() < 3 {
                unresolved_samples.push(path.clone());
            }
        }
        // BUG-2026-0916-001 修复：归属解析失败（相册记录被删 / 路径变更 / 大小写差异）
        // 不代表原图不可用 —— 以 album_id=0 的「无归属缓存命名空间」照常生成/复用
        // 缩略图，避免这类照片永久占位。album_id 字段保持 None（前端 Lightbox 对
        // 无归属照片走系统打开器兑底）。
        let thumb_album = resolved.unwrap_or(0);
        let cached = thumbs_dir.as_ref().and_then(|thumbs| {
            let pp = std::path::Path::new(path);
            // 表命中优先（0 IO 层）：hash 由 len+mtime_ns+path 构成，meta 这里顺手算
            let (len, mtime_ns) = std::fs::metadata(pp)
                .map(|md| {
                    let mtime_ns = md
                        .modified()
                        .ok()
                        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                        .map(|d| d.as_nanos())
                        .unwrap_or(0);
                    (md.len(), mtime_ns)
                })
                .unwrap_or((0, 0));
            let hash = crate::thumbnail::thumb_photo_hash(pp, len, mtime_ns);
            if let Some(tp) = table_hits.get(&hash) {
                fs_hits += 1;
                return Some(tp.clone());
            }
            // 磁盘缓存名：thumb/grid/album_<id>_photo_<指纹>.jpg（与 ensure_grid_thumb
            // 内部命名逐字一致；封面那套 webp 分目录命名不可混用）
            let fp = crate::thumbnail::thumbnail_fingerprint(pp);
            let tp = thumbs.join("grid").join(format!("album_{thumb_album}_photo_{fp}.jpg"));
            if tp.is_file() {
                fs_hits += 1;
                Some(tp.to_string_lossy().to_string())
            } else {
                None
            }
        });
        match cached {
            Some(thumb) => {
                items.push(Some(PersonPhotoItem {
                    path: path.clone(),
                    thumb: Some(thumb),
                    album_id: resolved,
                }));
            }
            // 未命中：先落 None 占位（保持下标与输入对齐，阶段 2 按下标回填）
            None => {
                items.push(None);
                to_generate.push((idx, path.clone(), thumb_album, resolved));
            }
        }
    }

    // ---- 阶段 2（并行生成）：未命中项按相册分组，交 thumb_pool 并行补齐 ----
    // gen_failed / generated 在这里结算；按 (相册, 路径) 记录产物以便回填。
    let mut generated = 0usize;
    let mut gen_results: std::collections::HashMap<(i64, String), String> =
        std::collections::HashMap::new();
    let mut new_recs: Vec<crate::db::ThumbCacheRecord> = Vec::new();
    if !to_generate.is_empty() {
        if let Some(thumbs) = thumbs_dir.as_ref() {
            // 按相册分组：ensure_grid_thumbs_with_lookup 按 album_id 收口（影响缓存命名）
            let mut by_album: std::collections::BTreeMap<i64, Vec<String>> =
                std::collections::BTreeMap::new();
            for (_, path, album, _) in &to_generate {
                by_album.entry(*album).or_default().push(path.clone());
            }
            for (album, sources) in &by_album {
                let produced = crate::thumbnail::ensure_grid_thumbs_with_lookup(
                    *album,
                    sources,
                    thumbs,
                    &|_hashes| std::collections::HashMap::new(), // 表命中已在命令层做过
                    |_generated| {},             // 写回由命令层统一做（需要 user_id）
                );
                for (src, thumb) in produced {
                    gen_results.insert((*album, src), thumb);
                }
            }
        }
        // 回填 + 统计 + 写表记录（单张失败保持占位条目，不影响其余与顺序）
        for (idx, path, album, resolved) in &to_generate {
            let thumb = gen_results.get(&(*album, path.clone()));
            match thumb {
                Some(tp) => {
                    generated += 1;
                    let (len, mtime_ns) = std::fs::metadata(std::path::Path::new(path))
                        .map(|md| {
                            let mtime_ns = md
                                .modified()
                                .ok()
                                .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                                .map(|d| d.as_nanos())
                                .unwrap_or(0);
                            (md.len(), mtime_ns)
                        })
                        .unwrap_or((0, 0));
                    let hash = crate::thumbnail::thumb_photo_hash(
                        std::path::Path::new(path),
                        len,
                        mtime_ns,
                    );
                    new_recs.push(crate::db::ThumbCacheRecord {
                        photo_hash: hash,
                        source_path: path.clone(),
                        thumb_path: tp.clone(),
                        album_id: Some(*album),
                        user_id,
                        size_bytes: len,
                        mtime_ns,
                    });
                    // 占位槽必然存在（阶段 1 已落 None）：直接整槽覆写。
                    // （不能用 Some(Some(item)) 模式匹配——槽里存的是 None，
                    //  匹配不上会静默丢条目，2026-12-21 测试红灯的根因）
                    if let Some(slot) = items.get_mut(*idx) {
                        *slot = Some(PersonPhotoItem {
                            path: path.clone(),
                            thumb: Some(tp.clone()),
                            album_id: *resolved,
                        });
                    }
                }
                None => {
                    // 生成失败：落 thumb=None 占位条目（与旧实现一致：照片仍在
                    // 列表中，前端有 🖼 占位样式），顺序不受影响
                    gen_failed += 1;
                    crate::logger::log_error(
                        "get_person_photos",
                        &format!("缩略图补齐失败: {path}"),
                    );
                    if let Some(slot) = items.get_mut(*idx) {
                        *slot = Some(PersonPhotoItem {
                            path: path.clone(),
                            thumb: None,
                            album_id: *resolved,
                        });
                    }
                }
            }
        }
    }

    // ---- 组装（按输入顺序；占位槽已在阶段 1/2 各自落位）----
    let out: Vec<PersonPhotoItem> = items.into_iter().flatten().collect();
    (out, generated, unresolved, gen_failed, unresolved_samples, fs_hits, new_recs)
}


/// 判断照片路径是否位于相册目录之下（目录是祖先，且照片不是目录本身）。
///
/// Windows 归一化比较：分隔符 `/`→`\\` 统一 + 大小写不敏感（NTFS 不区分大小写）
/// + 前缀边界校验（避免 `D:\\a` 误匹配 `D:\\ab\\c.jpg`）。历史实现用
/// `strip_prefix` 严格区分大小写/分隔符，相册路径与 faces 记录不一致时会把
/// 存在的原图误判为「无归属」（BUG-2026-0916-001）。
pub fn p_is_under(dir: &str, photo: &str) -> bool {
    fn norm(p: &str) -> String {
        p.replace('/', "\\").to_lowercase()
    }
    let d = norm(dir);
    let d = d.trim_end_matches('\\');
    let ph = norm(photo);
    if d.is_empty() || ph.len() <= d.len() {
        return false;
    }
    if !ph.starts_with(d) {
        return false;
    }
    // 前缀边界：目录后必须是分隔符，且照片还有非空文件部分
    ph.len() > d.len() + 1 && ph[d.len()..].starts_with('\\')
}


/// 人物注册表：列出**本账号**的已标号人物（直读 persons.db，已命名/照片数降序）
///
/// 账号隔离（BUG-2026-1212-001）：必须从 session 取 user_id 并把两边（persons.db 的
/// 人物列表、photos.db 的绑定行）都按账号过滤，否则 test 账号会看到 hao 的 948 人。
///
/// FEAT-118：把相册-人物绑定行合并进列表（规则高于识别）——占位人物
/// face_count=0 也会出现，photo_count 至少等于「经绑定规则出现的相册数」。
#[tauri::command]
pub fn list_persons(
    state: tauri::State<crate::AppState>,
    session: tauri::State<'_, crate::SessionState>,
) -> Result<Vec<crate::persons::PersonEntry>, String> {
    let _t = log_call!("list_persons", "db-direct");
    let user_id = crate::require_user(&session)?;
    let mut list = crate::persons::list_persons(user_id)?;
    // 绑定规则注入：bindings 来自 photos.db，(album_id, person_id) 二元组。
    // 只取**本账号相册**的绑定（list_album_person_bindings_for_user）。
    if let Ok(db) = state.0.lock() {
        if let Ok(bindings) = db.list_album_person_bindings_for_user(user_id) {
            if !bindings.is_empty() {
                let mut lower: Vec<(String, i64)> = Vec::new();
                for (aid, pid) in &bindings {
                    if let Ok(n) = db.album_photo_count(*aid) {
                        lower.push((pid.clone(), n));
                    }
                }
                crate::persons::merge_binding_entries(&mut list, &lower);
            }
        }
    }
    crate::logger::log_call_end_with(
        "list_persons",
        _t,
        &format!("OK | user={user_id} n={}", list.len()),
    );
    Ok(list)
}


/// 人物注册表：列出在本账号某个相册目录下出现过的人物（BUG-2026-0919-003）。
///
/// 相册详情页的扫描面板用本命令替代全局 list_persons：人物卡片计数为
/// 「该人物在当前相册中出现的照片数」，其他相册/账号的人物不再混入。
#[tauri::command]
pub fn list_persons_in_album(
    album_path: String,
    session: tauri::State<'_, crate::SessionState>,
) -> Result<Vec<crate::persons::PersonEntry>, String> {
    let _t = log_call!("list_persons_in_album", &format!("album={album_path}"));
    let user_id = crate::require_user(&session)?;
    let r = crate::persons::list_persons_in_album(user_id, &album_path);
    match &r {
        Ok(list) => crate::logger::log_call_end_with("list_persons_in_album", _t, &format!("OK | n={}", list.len())),
        Err(e) => crate::logger::log_call_end_with("list_persons_in_album", _t, &format!("ERR | {e}")),
    }
    r
}


/// 人物注册表：列出某人物出现的全部照片路径（供前端展示缩略图）
///
/// FEAT-240：faces 来源 ∪ 规则来源（绑定人物在 photo_content_scan 里被注入
/// 的照片），与 get_person_photos 同口径 —— 占位人物无 faces 行，全靠规则层出图。
///
/// 账号隔离：先验 pid 属本账号（pid 全局唯一，验一次即可堵住构造的跨账号请求），
/// 规则层查询也按 user_id 过滤。
#[tauri::command]
pub fn list_person_photos(
    pid: String,
    state: tauri::State<'_, crate::AppState>,
    session: tauri::State<'_, crate::SessionState>,
) -> Result<Vec<String>, String> {
    let _t = log_call!("list_person_photos", &format!("pid={pid}"));
    let user_id = crate::require_user(&session)?;
    crate::persons::ensure_person_owned(&pid, user_id)?;
    let mut paths = crate::persons::list_person_photos(&pid)?;
    if let Ok(db) = state.0.lock() {
        match db.list_photo_paths_by_person(user_id, &pid) {
            Ok(extra) => {
                paths = crate::persons::merge_person_photo_paths(paths, extra);
            }
            Err(e) => {
                crate::logger::log_error(
                    "list_person_photos",
                    &format!("规则层照片来源查询失败 pid={pid}: {e:?}"),
                );
            }
        }
    }
    let r = Ok(paths);
    match &r {
        Ok(list) => crate::logger::log_call_end_with("list_person_photos", _t, &format!("OK | n={}", list.len())),
        Err(e) => crate::logger::log_call_end_with("list_person_photos", _t, &format!("ERR | {e}")),
    }
    r
}


/// FEAT-067 步骤 4：人物改名/合并后，**后台**增量重算受影响的描述向量
///
/// 不做在命令主线程里：改名本身是毫秒级写库，重算要走文本塔（首次含模型懒加载），
/// 卡住 UI 不可接受。重建按 `source_hash` 判定增量，只有真名变化的那批照片会被重算。
pub fn spawn_desc_rebuild(app: &tauri::AppHandle, user_id: i64, reason: String) {
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let state = app.state::<crate::AppState>();
        match crate::textdesc::rebuild_text_index(&app, &state, user_id).await {
            Ok(rep) => crate::logger::log_info(&format!(
                "[textdesc] {} 触发重建：built={} unchanged={} empty={} {}ms",
                reason, rep.built, rep.unchanged, rep.empty, rep.ms
            )),
            Err(e) => crate::logger::log_info(&format!("[textdesc] {reason} 触发重建跳过（{e}）")),
        }
    });
}


/// 人物注册表：重命名人物（直写 persons.db）
///
/// FEAT-067：改名会改变「描述里的真名」→ 改完后台增量重算该人物名下照片的描述向量
#[tauri::command]
pub fn rename_person(
    pid: String,
    name: String,
    app: tauri::AppHandle,
    session: tauri::State<crate::SessionState>,
) -> Result<(), String> {
    let _t = log_call!("rename_person", &format!("pid={pid}"));
    let user_id = crate::require_user(&session)?;
    let r = crate::persons::rename_person(user_id, &pid, &name);
    if r.is_ok() {
        spawn_desc_rebuild(&app, user_id, format!("rename {pid}"));
    }
    match &r {
        Ok(_) => crate::logger::log_call_end_with("rename_person", _t, "OK"),
        Err(e) => crate::logger::log_call_end_with("rename_person", _t, &format!("ERR | {e}")),
    }
    r
}


/// 人物注册表：合并人物（source 并入 target；直写 persons.db，质心加权平均与 Python 逻辑一致）
///
/// FEAT-067：合并同样改变人物真名归属 → 后台增量重算
#[tauri::command]
pub fn merge_persons(
    target: String,
    source: String,
    app: tauri::AppHandle,
    state: tauri::State<crate::AppState>,
    session: tauri::State<crate::SessionState>,
) -> Result<(), String> {
    let _t = log_call!("merge_persons", &format!("target={target} source={source}"));
    let user_id = crate::require_user(&session)?;
    let r = crate::persons::merge_persons(user_id, &target, &source);
    if r.is_ok() {
        // source 已被删除：它的头像缓存（含签名/自选标记）一并清掉，
        // 否则 P 编号被后续新建复用时会拿旧头像冒充（BUG-2026-1001-001 同类）。
        if let Ok(dir) = crate::avatar::commands::avatars_dir(&app) {
            crate::avatar::remove_avatar_cache(&dir, &source);
        }
        // FEAT-118：绑定行换指 —— source 的相册绑定改挂到 target 后再补齐
        // person_ids（先换指、后回填，回填内部自带 remove(source)+add(target)）
        if let Ok(db) = state.0.lock() {
            let moved_albums: Vec<i64> = match db.list_album_person_bindings_for_user(user_id) {
                Ok(pairs) => pairs
                    .into_iter()
                    .filter(|(_, pid)| pid == &source)
                    .map(|(aid, _)| aid)
                    .collect(),
                Err(_) => Vec::new(),
            };
            for aid in moved_albums {
                let _ = db.bind_album_person(aid, &target);
                let _ = db.backfill_person_ids_for_album(aid, &target, Some(&source));
            }
        }
        // target 人脸集已变 → 签名失配，下次读取自动重裁（前端还会 force 一次）
        spawn_desc_rebuild(&app, user_id, format!("merge {source}->{target}"));
    }
    match &r {
        Ok(_) => crate::logger::log_call_end_with("merge_persons", _t, "OK"),
        Err(e) => crate::logger::log_call_end_with("merge_persons", _t, &format!("ERR | {e}")),
    }
    r
}


/// 人物注册表：删除人物（直写 persons.db，离线可用；同步清理头像缓存）
#[tauri::command]
pub fn delete_person(
    pid: String,
    app: tauri::AppHandle,
    state: tauri::State<crate::AppState>,
    session: tauri::State<crate::SessionState>,
) -> Result<(), String> {
    let _t = log_call!("delete_person", &format!("pid={pid}"));
    let user_id = crate::require_user(&session)?;
    let r = crate::persons::delete_person(user_id, &pid);
    if r.is_ok() {
        // 头像缓存文件已无意义，一并清理（含 .sig / .custom 伴随文件）
        if let Ok(dir) = crate::avatar::commands::avatars_dir(&app) {
            crate::avatar::remove_avatar_cache(&dir, &pid);
        }
        // FEAT-118：连带解绑相册（album_person_map 无外键，跨库一致性由应用层维护）
        if let Ok(db) = state.0.lock() {
            if let Err(e) = db.unbind_person_everywhere(&pid) {
                crate::logger::log_call_end_with("delete_person", _t, &format!("WARN unbind | {e}"));
            }
            // 内容库里残留的 person_ids 引用同样要清掉，否则规则层查询会继续把
            // 已删人物名下的照片抖出来（P 编号复用后更会串人）。
            if let Err(e) = db.remove_person_id_everywhere(&pid) {
                crate::logger::log_warn(&format!(
                    "[persons] 删除人物 {pid} 清理内容库 person_ids 失败: {e}"
                ));
            }
        }
        // 人物真名消失 → 后台增量重算描述向量（与改名 / 合并同一口径）
        spawn_desc_rebuild(&app, user_id, format!("delete {pid}"));
        crate::logger::log_call_end_with("delete_person", _t, "OK");
    } else if let Err(e) = &r {
        crate::logger::log_call_end_with("delete_person", _t, &format!("ERR | {e}"));
    }
    r
}


/// 人物注册表：人工修正人脸归属（移出此人 / 移到已有的人 / 移到新建的人）
///
/// 三种调用方式：
/// - `to_pid = null, new_name = null`：移出全部人物（这张脸不再属于任何人）
/// - `to_pid = "P003"`：移到已有的人物
/// - `new_name = "李四"`：新建一个人物并移入
///
/// 同时写 `face_overrides`，保证**重新扫描不会把修正覆盖回去**；
/// 并同步 `photo_content_scan.person_ids`（网格徽标 / 人物筛选 / 描述文本读它）。
#[tauri::command]
pub fn move_person_faces(
    from_pid: String,
    to_pid: Option<String>,
    new_name: Option<String>,
    paths: Vec<String>,
    app: tauri::AppHandle,
    state: tauri::State<crate::AppState>,
    session: tauri::State<crate::SessionState>,
) -> Result<crate::persons::FaceMoveOutcome, String> {
    let _t = log_call!(
        "move_person_faces",
        &format!("from={from_pid} to={to_pid:?} new={new_name:?} paths={}", paths.len())
    );
    let user_id = crate::require_user(&session)?;
    let r = crate::persons::move_faces(
        user_id,
        &from_pid,
        to_pid.as_deref(),
        new_name.as_deref(),
        &paths,
    );
    match &r {
        Ok(outcome) => {
            if outcome.moved > 0 {
                // 1. 内容表 person_ids 同步（失败不回滚人脸：下次扫描会补齐）
                if let Ok(db) = state.0.lock() {
                    let _ = db.sync_person_ids_for_paths(
                        &paths,
                        Some(&from_pid),
                        outcome.to_pid.as_deref(),
                    );
                }
                // 2. 头像缓存：两边的人脸集都变了，签名失配，下次读取自动重裁
                if let Ok(dir) = crate::avatar::commands::avatars_dir(&app) {
                    crate::avatar::remove_avatar_cache(&dir, &from_pid);
                    if let Some(t) = &outcome.to_pid {
                        crate::avatar::remove_avatar_cache(&dir, t);
                    }
                }
                // 3. 描述文本里的真名变了 → 后台增量重建（与改名同一套机制）
                spawn_desc_rebuild(
                    &app,
                    user_id,
                    format!("move faces {from_pid} -> {:?}", outcome.to_pid),
                );
            }
            crate::logger::log_call_end_with(
                "move_person_faces",
                _t,
                &format!("OK | moved={} created={:?}", outcome.moved, outcome.created_pid),
            );
        }
        Err(e) => crate::logger::log_call_end_with("move_person_faces", _t, &format!("ERR | {e}")),
    }
    r
}


/// 人物注册表：重建人物库（备份 + 清空 + 清头像缓存）——换识别模型后的显式动作
///
/// 为什么必须存在：ArcFace 换模型 = 换嵌入空间，旧质心与新向量不可比（余弦会
/// 退化成随机值），继续扫只会把同一个人拆成一堆新 P 编号。Python 侧 register()
/// 会直接报错、宿主扫描前也会预检拦截；本命令是用户确认后的“正路”：备份库 →
/// 清空**本账号**的 persons/faces → 清该账号头像缓存 → 提示重新全量扫描重建人物。
///
/// 账号隔离（BUG-2026-1212-001）：以前这里无 WHERE 全库清空 —— test 点一下就能
/// 把 hao 的 948 个人物 + 21457 张脸全部删掉，并把所有人的 person_ids 拔空。
/// 现在只动本账号的行；其他账号的库与模型登记毫发无损。
///
/// 备份文件与库同目录（persons.db.bak-<unix 秒>），失败不删原库。
#[tauri::command]
pub async fn rebuild_person_registry(
    app: tauri::AppHandle,
    state: tauri::State<'_, crate::AppState>,
    session: tauri::State<'_, crate::SessionState>,
) -> Result<serde_json::Value, String> {
    let _t = log_call!("rebuild_person_registry", "");
    let user_id = crate::require_user(&session)?;
    // 重活（备份 94MB 库 + 按账号清表）放阻塞线程，不占异步 worker
    let r = tauri::async_runtime::spawn_blocking(move || crate::persons::reset_registry(user_id))
        .await
        .map_err(|e| format!("重建人物库任务线程失败: {e}"))?;
    let report = match r {
        Ok(v) => v,
        Err(e) => {
            crate::logger::log_call_end_with("rebuild_person_registry", _t, &format!("ERR | {e}"));
            return Err(e);
        }
    };
    let (backup, persons, faces) = (report.backup.clone(), report.persons, report.faces);
    // 内容表：先把「人脸字段非空」的照片登记进待重做队列，再清空那两个字段。
    // 只清字段而不入队 = 以后增量扫描会把它们当“已入库无变化”全部跳过，
    // 人脸永远不会回来（BUG-2026-1001-015，用户现场：“重建后增量扫描依然跳过所有”）。
    // 账号隔离：入队/清零都只能针对本账号的行。
    let (queued, content_rows) = {
        let db = state.0.lock().map_err(|e| e.to_string())?;
        let queued = db
            .face_rebuild_mark_from_content(user_id)
            .map_err(|e| format!("登记待重做人脸失败: {e}"))?;
        let rows = db
            .conn()
            .execute(
                "UPDATE photo_content_scan SET person_ids = NULL, person_count = 0 \
                 WHERE user_id = ?1 AND person_ids IS NOT NULL AND person_ids != ''",
                rusqlite::params![user_id],
            )
            .unwrap_or(0);
        (queued, rows)
    };
    // 头像缓存：只删本账号刚被清掉的那些 pid 的缓存（P 编号不会跨账号撞），
    // 不动其他账号的 948 张封面（它们本来也依旧有效）。
    let cleared = match crate::avatar::commands::avatars_dir(&app) {
        Ok(dir) => report
            .pids
            .iter()
            .map(|pid| crate::avatar::remove_avatar_cache(&dir, pid))
            .sum::<u32>(),
        Err(_) => 0,
    };
    crate::logger::log_call_end_with(
        "rebuild_person_registry",
        _t,
        &format!(
            "OK | user={user_id} 清空 persons={persons} faces={faces} 头像={cleared} 内容行人脸字段={content_rows} 待重做入队={queued} | 备份 {backup}"
        ),
    );
    Ok(serde_json::json!({
        "backup": backup,
        "persons": persons,
        "faces": faces,
        "avatars_cleared": cleared,
        "content_rows_cleared": content_rows,
        "face_rebuild_queued": queued,
    }))
}

}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::persons::commands::build_person_photo_items;

    /// 人脸集签名格式："张数:最大id"——头像缓存身份判据的事实来源
    #[test]
    fn test_face_sig_format_from_sql() {
        let conn = rusqlite::Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE faces (id INTEGER PRIMARY KEY AUTOINCREMENT, person_id TEXT);\
             INSERT INTO faces(person_id) VALUES('P001'),('P001'),('P002');",
        )
        .unwrap();
        assert_eq!(face_sig_of(&conn, "P001").as_deref(), Some("2:2"));
        assert_eq!(face_sig_of(&conn, "P002").as_deref(), Some("1:3"));
        // 无脸人物：COUNT=0 也应给出稳定签名（与“查不到人物”区分）
        assert_eq!(face_sig_of(&conn, "P999").as_deref(), Some("0:0"));
        // 新增一张脸 → 签名必变（缓存失效判据成立）
        conn.execute("INSERT INTO faces(person_id) VALUES('P001')", [])
            .unwrap();
        assert_eq!(face_sig_of(&conn, "P001").as_deref(), Some("3:4"));
    }

    /// 代表脸 = 与质心最相似的一张（而非最早登记）
    #[test]
    fn test_representative_face_picks_closest_to_centroid() {
        fn blob(v: [f32; 4]) -> Vec<u8> {
            v.iter().flat_map(|f| f.to_le_bytes()).collect()
        }
        let conn = rusqlite::Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE persons (id TEXT PRIMARY KEY, centroid BLOB, face_count INTEGER);\
             CREATE TABLE faces (id INTEGER PRIMARY KEY AUTOINCREMENT, person_id TEXT, \
                photo_path TEXT, bbox TEXT, embedding BLOB, created_at TEXT);",
        )
        .unwrap();
        // 质心 = (1,0,0,0)；三张脸按登记顺序：完全同向 / 偏 30° / 偏 45°，
        // 且面积递增（后两张更大）—— 期望选中“完全同向”的第一张（相似度优先于面积）。
        conn.execute(
            "INSERT INTO persons VALUES('P001', ?1, 3)",
            rusqlite::params![blob([1.0, 0.0, 0.0, 0.0])],
        )
        .unwrap();
        let rows = [
            ("a.jpg", "(0, 0, 40, 40)", [1.0f32, 0.0, 0.0, 0.0], "2026-01-01 00:00:00"),
            ("b.jpg", "(0, 0, 400, 400)", [0.87, 0.5, 0.0, 0.0], "2026-01-02 00:00:00"),
            ("c.jpg", "(0, 0, 900, 900)", [0.7, 0.7, 0.0, 0.0], "2026-01-03 00:00:00"),
        ];
        for (p, bb, e, t) in rows {
            conn.execute(
                "INSERT INTO faces(person_id, photo_path, bbox, embedding, created_at) \
                 VALUES('P001', ?1, ?2, ?3, ?4)",
                rusqlite::params![p, bb, blob(e), t],
            )
            .unwrap();
        }
        let (path, _bbox) = representative_face(&conn, "P001").unwrap();
        assert_eq!(path, "a.jpg", "应选与质心最相似的一张");
    }

    #[test]
    fn test_parse_bbox_formats() {
        assert_eq!(parse_bbox("(1736, 38, 2187, 680)"), Some((1736, 38, 2187, 680)));
        assert_eq!(parse_bbox("[10,20,30,40]"), Some((10, 20, 30, 40)));
        assert_eq!(parse_bbox("no numbers"), None);
        assert_eq!(parse_bbox("(5, 5, 5, 9)"), None); // 零宽非法
    }

    #[test]
    fn test_list_persons_named_first_then_photo_count() {
        // 不 mock 文件系统：函数对缺失 db 必须返回空列表而非报错
        // （persons_db_path 固定指向项目 data 目录；若本机已有 db 则验证真实读取）
        let r = list_persons(1);
        match r {
            Ok(list) => {
                // 排序口径：已命名（name 非空且不等于 id）排在前面；
                // 同一组内按 photo_count（去重照片数）降序（id 升序兜底）。
                let is_named = |p: &PersonEntry| {
                    let n = p.name.trim();
                    !n.is_empty() && n != p.id
                };
                let mut seen_unnamed = false;
                let mut prev_named: Option<bool> = None;
                let mut prev_count: i64 = i64::MAX;
                for p in &list {
                    let named = is_named(p);
                    if named {
                        assert!(!seen_unnamed, "已命名人物应排在未命名（Pxxx）之前");
                    } else {
                        seen_unnamed = true;
                    }
                    if prev_named == Some(named) {
                        assert!(prev_count >= p.photo_count, "组内应按 photo_count 降序");
                    }
                    prev_count = p.photo_count;
                    prev_named = Some(named);
                }
                // 照片数口径：必须与 list_person_photos 的去重清单一致（BUG-2026-1208-001）
                for p in &list {
                    let photos = list_person_photos(&p.id).unwrap_or_default();
                    assert_eq!(
                        p.photo_count,
                        photos.len() as i64,
                        "人物 {} 的 photo_count 应等于去重照片清单长度",
                        p.id
                    );
                }
            }
            Err(e) => panic!("缺失/存在库都不应报错: {e}"),
        }
    }

    #[test]
    fn test_crop_avatar_local_real_data() {
        // 用真实注册表第一人验证裁剪链路（输出到临时目录，不污染头像缓存）
        let list = match list_persons(1) {
            Ok(l) => l,
            Err(e) => panic!("列表不应报错: {e}"),
        };
        if list.is_empty() {
            eprintln!("跳过：无人物数据");
            return;
        }
        let pid = &list[0].id;
        let tmp = std::env::temp_dir().join(format!("avatar_test_{pid}.jpg"));
        let _ = std::fs::remove_file(&tmp);
        crop_avatar_local(pid, &tmp).unwrap_or_else(|e| panic!("裁剪失败: {e}"));
        assert!(tmp.is_file());
        let meta = std::fs::metadata(&tmp).expect("应有产物");
        assert!(meta.len() > 100, "JPEG 过小，疑似空图");
        // 能被 image 解码且尺寸为 96×96
        let img = image::open(&tmp).expect("产物应为合法图片");
        assert_eq!((img.width(), img.height()), (96, 96));
        let _ = std::fs::remove_file(&tmp);
    }

    /// FEAT-124：人物卡封面（4:5）在**真实注册表**上的裁剪链路。
    ///
    /// 除了尺寸，还验「以人脸为中心」这个语义：裁切框必须包住人脸框的中心点
    /// （`cover_rect` 的夹紧逻辑曾经很容易把框推偏）。
    #[test]
    fn test_crop_face_cover_local_real_data() {
        let list = match list_persons(1) {
            Ok(l) => l,
            Err(e) => panic!("列表不应报错: {e}"),
        };
        if list.is_empty() {
            eprintln!("跳过：无人物数据");
            return;
        }
        let mut ok = 0usize;
        let mut samples = 0usize;
        for p in list.iter().take(5) {
            let tmp = std::env::temp_dir().join(format!("cover_test_{}.jpg", p.id));
            let _ = std::fs::remove_file(&tmp);
            match crop_face_cover_local(&p.id, &tmp) {
                Ok(()) => {
                    ok += 1;
                    samples += 1;
                    let img = image::open(&tmp).expect("产物应为合法图片");
                    assert_eq!(
                        (img.width(), img.height()),
                        (480, 600),
                        "封面应为 480×600（4:5）"
                    );
                    assert!(
                        std::fs::metadata(&tmp).map(|m| m.len()).unwrap_or(0) > 1000,
                        "封面文件过小，疑似空图"
                    );
                    let _ = std::fs::remove_file(&tmp);
                }
                // 无登记人脸 / 原图已不在磁盘上的人物跳过（注册表里确实存在这种条目）
                Err(e) if e.contains("人物无登记人脸") || e.contains("代表脸原图不存在") => {}
                Err(e) => panic!("封面裁剪失败: {e}"),
            }
        }
        assert!(samples > 0, "前 5 个人物里一张封面都没裁出来");
        eprintln!("封面裁剪：{ok}/{samples} 成功");
    }

    /// `cover_rect` 纯几何：人脸靠边时不能越界，宽高比恒为 4:5
    #[test]
    fn test_cover_rect_geometry() {
        let ratio = 4.0 / 5.0;
        // 中心人脸
        let (x, y, w, h) = cover_rect(4000, 3000, (1800.0, 1300.0, 2200.0, 1700.0), ratio, 0.35);
        assert!((w as f64 / h as f64 - ratio).abs() < 0.01, "宽高比应为 4:5");
        assert!(x as u32 + w <= 4000 && y as u32 + h <= 3000, "不得越界");
        // 脸部贴左上角：夹紧后仍在图内
        let (x2, y2, w2, h2) = cover_rect(800, 600, (0.0, 0.0, 40.0, 40.0), ratio, 0.35);
        assert!(x2 + w2 <= 800 && y2 + h2 <= 600, "贴边也不得越界");
        assert!(x2 == 0 && y2 == 0, "贴左上角应从原点起裁");
    }

    /// BUG-2026-1028-013：用户指定照片 → 4:5 封面（真实注册表）
    ///
    /// 这是「设置头像没效果」的正解链路：人物卡画的是封面，所以同一个动作必须
    /// 也能从**指定照片**裁出 480×600 封面（而不是只能从代表脸裁）。
    #[test]
    fn test_crop_photo_cover_local_real_data() {
        let list = match list_persons(1) {
            Ok(l) => l,
            Err(e) => panic!("列表不应报错: {e}"),
        };
        if list.is_empty() {
            eprintln!("跳过：无人物数据");
            return;
        }
        let Some(conn) = open_db().expect("打开注册表不应报错") else {
            eprintln!("跳过：注册表不存在");
            return;
        };
        let mut samples = 0usize;
        for p in list.iter().take(5) {
            let Some((photo, _bbox)) = representative_face(&conn, &p.id) else {
                continue;
            };
            if !Path::new(&photo).is_file() {
                continue;
            }
            let tmp = std::env::temp_dir().join(format!("photo_cover_test_{}.jpg", p.id));
            let _ = std::fs::remove_file(&tmp);
            crop_photo_cover_local(&p.id, &photo, &tmp)
                .unwrap_or_else(|e| panic!("指定照片裁封面失败: {e}"));
            let img = image::open(&tmp).expect("产物应为合法图片");
            assert_eq!((img.width(), img.height()), (480, 600), "封面应为 480×600（4:5）");
            assert!(
                std::fs::metadata(&tmp).map(|m| m.len()).unwrap_or(0) > 1000,
                "封面文件过小，疑似空图"
            );
            let _ = std::fs::remove_file(&tmp);
            samples += 1;
        }
        assert!(samples > 0, "前 5 个人物里一张指定照片封面都没裁出来");
        eprintln!("指定照片裁封面：{samples} 张成功");
    }

    /// 无脸可依据时的兜底矩形：居中、保 4:5、不越界，
    /// 横图（宽>高）与竖图（高>宽）都要正确
    #[test]
    fn test_cover_rect_center() {        let ratio = 4.0 / 5.0;
        for (w, h) in [(4000u32, 3000u32), (3000, 4000), (100, 1000), (1920, 1080)] {
            let (x, y, cw, ch) = cover_rect_center(w, h, ratio);
            assert!(x + cw <= w && y + ch <= h, "{w}x{h} 不得越界：{x}+{cw} / {y}+{ch}");
            assert!(cw >= 1 && ch >= 1, "{w}x{h} 尺寸不得为 0");
            let got = cw as f64 / ch as f64;
            assert!((got - ratio).abs() < 0.02, "{w}x{h} 宽高比异常：{got}");
        }
    }

    // ---------------------------------------------------------------
    // 账号归属迁移（BUG-2026-1212-001）—— 全部用临时库，不碰真实数据
    // ---------------------------------------------------------------

    /// 旧库建表 + 塞人物/人脸（无 user_id 列，复现迁移前的真实形态）
    fn seed_legacy_db(path: &Path, faces: &[(&str, &str, [f32; 4])]) {
        let conn = rusqlite::Connection::open(path).unwrap();
        conn.execute_batch(
            "CREATE TABLE persons (id TEXT PRIMARY KEY, name TEXT NOT NULL,\n                  centroid BLOB NOT NULL, face_count INTEGER NOT NULL DEFAULT 1,\n                  created_at TEXT NOT NULL);\n             CREATE TABLE faces (id INTEGER PRIMARY KEY AUTOINCREMENT, person_id TEXT NOT NULL,\n                  photo_path TEXT NOT NULL, bbox TEXT NOT NULL, embedding BLOB NOT NULL,\n                  created_at TEXT NOT NULL);\n             CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);\n             CREATE TABLE face_overrides (photo_path TEXT NOT NULL, bbox TEXT NOT NULL,\n                  person_id TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (photo_path, bbox));\n             INSERT INTO meta(key, value) VALUES('emb_model', 'w600k_r50.onnx');",
        )
        .unwrap();
        let blob: Vec<u8> = [1.0f32, 0.0, 0.0, 0.0]
            .iter()
            .flat_map(|v| v.to_le_bytes())
            .collect();
        for (pid, name) in [("P001", "P001"), ("P002", "妈妈")] {
            conn.execute(
                "INSERT INTO persons(id, name, centroid, face_count, created_at) VALUES(?1,?2,?3,1,'t')",
                rusqlite::params![pid, name, blob],
            )
            .unwrap();
        }
        for (pid, photo, emb) in faces {
            let b: Vec<u8> = emb.iter().flat_map(|v| v.to_le_bytes()).collect();
            conn.execute(
                "INSERT INTO faces(person_id, photo_path, bbox, embedding, created_at) VALUES(?1,?2,'(0, 0, 1, 1)',?3,'t')",
                rusqlite::params![pid, photo, b],
            )
            .unwrap();
        }
    }

    fn albums_fixture() -> Vec<(i64, String)> {
        vec![
            (1, "D:\\hao\\2024".to_string()),
            (2, "D:\\test\\01".to_string()),
        ]
    }

    /// 路径→账号：取最长前缀命中的相册，且只认目录边界
    #[test]
    fn test_owner_of_path_longest_prefix() {
        let albums = vec![
            (1, "D:\\hao".to_string()),
            (2, "D:\\hao\\test".to_string()),
            (3, "D:\\hao2".to_string()),
        ];
        assert_eq!(owner_of_path(&albums, "D:\\hao\\a.jpg"), Some(1));
        assert_eq!(owner_of_path(&albums, "D:\\hao\\test\\b.jpg"), Some(2));
        // 前缀但非目录边界：D:\hao2 不能吞掉 D:\hao2x\...
        assert_eq!(owner_of_path(&albums, "D:\\hao2x\\c.jpg"), None);
        // 大小写不敏感（Windows）
        assert_eq!(owner_of_path(&albums, "d:\\HAO\\d.jpg"), Some(1));
        assert_eq!(owner_of_path(&albums, "E:\\other\\e.jpg"), None);
    }

    /// 迁移：各账号的照片各自归入对应账号，并带上模型登记 + 幂等标记
    #[test]
    fn test_migrate_user_scope_assigns_by_album() {
        let dir = std::env::temp_dir().join(format!("pms_mig_{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        let db = dir.join("persons_ok.db");
        let _ = std::fs::remove_file(&db);
        seed_legacy_db(
            &db,
            &[
                ("P001", "D:\\hao\\2024\\a.jpg", [1.0, 0.0, 0.0, 0.0]),
                ("P001", "D:\\hao\\2024\\b.jpg", [1.0, 0.0, 0.0, 0.0]),
                ("P002", "D:\\test\\01\\c.jpg", [0.0, 1.0, 0.0, 0.0]),
            ],
        );
        let rep = migrate_user_scope_at(&db, &albums_fixture()).unwrap();
        assert!(!rep.already);
        assert_eq!(rep.persons, 2, "两个人分别归到两个账号");
        assert_eq!(rep.faces, 3);
        assert!(rep.splits.is_empty(), "没有跨账号共用的人，不应拆分");
        assert_eq!(rep.fallback_user, 1);

        let conn = rusqlite::Connection::open(&db).unwrap();
        let uid = |pid: &str| -> i64 {
            conn.query_row(
                "SELECT user_id FROM persons WHERE id = ?1",
                rusqlite::params![pid],
                |r| r.get(0),
            )
            .unwrap()
        };
        assert_eq!(uid("P001"), 1);
        assert_eq!(uid("P002"), 2);
        let faces_u2: i64 = conn
            .query_row("SELECT COUNT(*) FROM faces WHERE user_id = 2", [], |r| r.get(0))
            .unwrap();
        assert_eq!(faces_u2, 1);
        // 两个账号各自拿到旧的全局模型登记，避免预检误判“模型已切换”
        for u in [1, 2] {
            let v: String = conn
                .query_row(
                    "SELECT value FROM meta WHERE key = ?1",
                    rusqlite::params![format!("emb_model:u{u}")],
                    |r| r.get(0),
                )
                .unwrap();
            assert_eq!(v, "w600k_r50.onnx");
        }
        // 幂等：第二次迁移直接返回 already
        let rep2 = migrate_user_scope_at(&db, &albums_fixture()).unwrap();
        assert!(rep2.already);
        let _ = std::fs::remove_file(&db);
    }

    /// 迁移：同一 P 编号被两个账号共用 → 拆出一个新编号（优先给人多的账号原编号）
    #[test]
    fn test_migrate_user_scope_splits_shared_person() {
        let dir = std::env::temp_dir().join(format!("pms_mig_split_{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        let db = dir.join("persons_split.db");
        let _ = std::fs::remove_file(&db);
        seed_legacy_db(
            &db,
            &[
                ("P001", "D:\\hao\\2024\\a.jpg", [1.0, 0.0, 0.0, 0.0]),
                ("P001", "D:\\hao\\2024\\b.jpg", [1.0, 0.0, 0.0, 0.0]),
                ("P001", "D:\\test\\01\\c.jpg", [0.0, 1.0, 0.0, 0.0]),
            ],
        );
        let rep = migrate_user_scope_at(&db, &albums_fixture()).unwrap();
        assert_eq!(rep.splits.len(), 1, "跨账号共用的 P001 应被拆开");
        let s = &rep.splits[0];
        assert_eq!(s.old_pid, "P001");
        assert_eq!(s.user_id, 2);
        assert_eq!(s.paths, vec!["D:\\test\\01\\c.jpg".to_string()]);

        let conn = rusqlite::Connection::open(&db).unwrap();
        let old_uid: i64 = conn
            .query_row("SELECT user_id FROM persons WHERE id='P001'", [], |r| r.get(0))
            .unwrap();
        assert_eq!(old_uid, 1, "人多的账号保留原编号");
        let new_uid: i64 = conn
            .query_row(
                "SELECT user_id FROM persons WHERE id = ?1",
                rusqlite::params![s.new_pid],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(new_uid, 2);
        // 拆出来的新人物质心 = 它自己那组脸的均值（不能沿用原质心，否则又会吸回别人的脸）
        let blob: Vec<u8> = conn
            .query_row(
                "SELECT centroid FROM persons WHERE id = ?1",
                rusqlite::params![s.new_pid],
                |r| r.get(0),
            )
            .unwrap();
        let vals: Vec<f32> = blob
            .chunks_exact(4)
            .map(|b| f32::from_le_bytes([b[0], b[1], b[2], b[3]]))
            .collect();
        assert!((vals[1] - 1.0).abs() < 1e-5, "质心应指向 test 那组脸: {vals:?}");
        let _ = std::fs::remove_file(&db);
    }

    /// PERF-2026-1221-001 回归：缩略图「生成一次永久复用」语义 ——
    /// 第一次调用生成，第二次调用必须全部命中磁盘缓存（generated == 0、
    /// fs_hits == N），且缩略图文件 mtime 不变（未被重写）。
    #[test]
    fn test_build_person_photo_items_second_call_hits_disk_cache() {
        use image::{Rgb, RgbImage};
        let dir = std::env::temp_dir().join(format!("pm_person_items_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(dir.join("grid")).unwrap();
        let album_dir = dir.join("album_src");
        std::fs::create_dir_all(&album_dir).unwrap();
        // 造 3 张足够大的 JPEG（缩小走的 thumbnail 路径可执行）
        let mut paths = Vec::new();
        for i in 0..3 {
            let p = album_dir.join(format!("p{i}.jpg"));
            let mut img = RgbImage::new(320, 240);
            for px in img.pixels_mut() {
                *px = Rgb([i as u8 * 40, 100, 200]);
            }
            img.save(&p).unwrap();
            paths.push(p.to_string_lossy().into_owned());
        }
        let albums = vec![(7i64, album_dir.to_string_lossy().into_owned())];
        let empty_hits = std::collections::HashMap::new();

        let (items1, gen1, unresolved1, failed1, _samples, fs1, recs1) =
            build_person_photo_items(paths.clone(), albums.clone(), Some(dir.clone()), 1, &empty_hits);
        assert_eq!(items1.len(), 3, "输出条数与输入一致");
        assert_eq!(unresolved1, 0, "照片在相册目录下，归属应全部解析");
        assert_eq!(failed1, 0);
        assert_eq!(gen1, 3, "冷缓存应生成 3 张");
        assert_eq!(fs1, 0);
        assert!(items1.iter().all(|i| i.thumb.is_some()));
        assert_eq!(recs1.len(), 3, "生成的记录应可写回缓存表");
        // 顺序保持：第 i 项对应第 i 张输入
        assert_eq!(items1[0].path, paths[0]);
        assert_eq!(items1[2].path, paths[2]);

        // 记录生成时间，用于断言二次调用没有重写文件
        let thumb_path = std::path::PathBuf::from(items1[0].thumb.as_ref().unwrap());
        let mtime_before = std::fs::metadata(&thumb_path).unwrap().modified().unwrap();

        let (items2, gen2, _u2, failed2, _s2, fs2, recs2) =
            build_person_photo_items(paths.clone(), albums.clone(), Some(dir.clone()), 1, &empty_hits);
        assert_eq!(items2.len(), 3);
        assert_eq!(gen2, 0, "二次调用不得再生成（用户语义：读文件夹即可）");
        assert_eq!(failed2, 0);
        assert_eq!(fs2, 3, "二次调用应全部命中磁盘缓存");
        assert!(recs2.is_empty(), "命中项无需写回");
        let mtime_after = std::fs::metadata(&thumb_path).unwrap().modified().unwrap();
        assert_eq!(mtime_before, mtime_after, "缓存文件不得被重写");

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// 顺序稳定性：混合「已缓存 / 需生成」时输出仍与输入顺序一致（分页 OFFSET 依赖）
    #[test]
    fn test_build_person_photo_items_order_stable_with_mixed_cache() {
        use image::{Rgb, RgbImage};
        let dir = std::env::temp_dir().join(format!("pm_person_order_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(dir.join("grid")).unwrap();
        let album_dir = dir.join("album_src");
        std::fs::create_dir_all(&album_dir).unwrap();
        let mut paths = Vec::new();
        for i in 0..5 {
            let p = album_dir.join(format!("q{i}.jpg"));
            let mut img = RgbImage::new(320, 240);
            for px in img.pixels_mut() {
                *px = Rgb([i as u8 * 30, 90, 180]);
            }
            img.save(&p).unwrap();
            paths.push(p.to_string_lossy().into_owned());
        }
        let albums = vec![(9i64, album_dir.to_string_lossy().into_owned())];
        let empty_hits = std::collections::HashMap::new();
        // 第一次：只生成前 2 张
        let (items1, _, _, _, _, _, _) =
            build_person_photo_items(paths[..2].to_vec(), albums.clone(), Some(dir.clone()), 1, &empty_hits);
        assert_eq!(items1.len(), 2);
        // 第二次：5 张全量 —— 前 2 张走磁盘缓存，后 3 张现场生成，顺序必须不乱
        let (items2, gen2, _, _, _, fs2, _) =
            build_person_photo_items(paths.clone(), albums.clone(), Some(dir.clone()), 1, &empty_hits);
        assert_eq!(gen2, 3, "只有后 3 张需要生成");
        assert_eq!(fs2, 2, "前 2 张命中磁盘缓存");
        for (i, item) in items2.iter().enumerate() {
            assert_eq!(item.path, paths[i], "顺序必须与输入一致（分页依赖）");
        }
        let _ = std::fs::remove_dir_all(&dir);
    }
}
