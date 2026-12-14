//! 相册数据持久化层
//!
//! 对应 SpringBoot 中的：
//! - `Album` 结构体  →  `@Entity` 实体类
//! - `CreateAlbumInput` / `UpdateAlbumInput`  →  `@RequestBody DTO`
//! - `Database` 结构体  →  `Repository` + `DataSource`
//! - `init_schema`  →  `schema.sql` 建表脚本
//! - `DbError`  →  自定义业务异常（配合全局异常处理）

pub mod category;
pub mod content;
pub mod embedding;
pub mod health;
pub mod overview;
pub mod thumb_cache;
pub use category::{CategoryIndexStats, CategoryOverviewRow, CategoryPhotoRow};
pub use content::{
    AlbumContentRow, CategoryGroupRow, ContentFilters, ContentSearchHit, FieldGroups,
    JunkMetricState, JunkMetricsPatch,
    LocationGroupRow, PhotoContentRecord, PhotoLocationBatchOutcome, PhotoLocationUpdate, SmartHit, TimelineCard, TimelineIndex,
    TimelineMonthIndex, SEM_LANE_DESC, SEM_LANE_IMG,
};
pub use embedding::EmbeddingVersion;
pub use health::{AlbumFacts, SAMPLE_PER_ALBUM};
pub use overview::{OverviewCard, OverviewStats};
pub use thumb_cache::ThumbCacheRecord;
pub use thumb_cache::ThumbCacheRow;

use crate::photos::RecentlyExcludedItem;

use rusqlite::{params, Connection};
use serde::{Deserialize, Serialize};
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};
use thiserror::Error;

// =====================================================================
// 实体类（对应 SpringBoot @Entity）
// =====================================================================

/// 相册实体 —— 对应 albums 表的一行记录
///
/// 字段严格遵循《主框架需求分析》§3.1 定义：
/// id / name / path / description / cover_path / created_at / updated_at
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Album {
    pub id: i64,
    pub name: String,
    /// 绑定的本地文件夹绝对路径（UNIQUE）
    pub path: String,
    /// 相册简介，可空
    pub description: Option<String>,
    /// 封面图片绝对路径，可空
    pub cover_path: Option<String>,
    /// 创建时间戳（Unix 秒）
    pub created_at: i64,
    /// 最后更新时间戳（Unix 秒）
    pub updated_at: i64,
    /// 相册内照片数量（从文件系统统计，非数据库字段）
    ///
    /// FEAT-194 起语义收紧为**静态图片数**（不含动图、不含视频），
    /// 动图与视频分列在 `animated_count` / `video_count`。
    #[serde(default)]
    pub photo_count: i64,
    /// 动图数（gif / webp），从文件系统统计
    #[serde(default)]
    pub animated_count: i64,
    /// 视频数（mp4 / mov / m4v ...），从文件系统统计
    #[serde(default)]
    pub video_count: i64,
    /// 相册拍摄时间（封面照片的 EXIF 拍摄时间，格式 YYYY-MM-DD）
    #[serde(default)]
    pub shoot_time: Option<String>,
    /// 相册文件夹总大小（字节，从文件系统统计，非数据库字段）
    #[serde(default)]
    pub size_bytes: u64,
    /// FEAT-036：该相册已扫描入库的照片数（photo_content_scan 中的行数）。
    /// 非数据库行字段，命令层从 photo_content_scan 表聚合填充。
    /// 用于「是否已入库」标记 + 智慧相册 Hero 的已入库相册数统计。
    #[serde(default)]
    pub scanned_photo_count: i64,
    /// 相册地点标签（手动设置，数据库字段）
    pub location: Option<String>,
    /// 相册标签（最多 5 个，来自 album_tags 表）
    #[serde(default)]
    pub tags: Vec<String>,
    /// 所属分组 ID（手动排序，非数据库字段，命令层填充）
    #[serde(default)]
    pub folder_id: Option<i64>,
    /// 所属分组完整路径（如 "旅行/欧洲/巴黎"）
    #[serde(default)]
    pub folder_path: String,
    /// FEAT-095：相册类型（数据库字段 `albums.kind`）
    ///
    /// - `"normal"`：普通相册，绑定真实本地文件夹（默认值，历史行均为此值）
    /// - `"archived"`：归档相册（虚拟，`path` 为 `__virtual__://archive`，不落盘目录）
    /// - `"hidden"`：隐藏相册（虚拟，`path` 为 `__virtual__://hidden`）
    ///
    /// 虚拟相册的 `path` 是约定哨兵值而非真实目录：读照片走 `photo_marks` 表，
    /// 不做 walkdir（见 `album::list_album_photos` 按 kind 分流）。
    #[serde(default = "default_album_kind")]
    pub kind: String,
    /// 合并来源相册列表（FEAT-A）：
    /// 该相册历史上由哪些相册合并而来，用于封面下显示"由 X 个相册合并而成"。
    /// 不在数据库行里，命令层从 `album_merged_sources` 表填充。
    #[serde(default)]
    pub merged_sources: Vec<MergedSource>,
}

// =====================================================================
// FEAT-095：相册类型与虚拟相册（归档 / 隐藏）
// =====================================================================

/// 普通相册（绑定真实文件夹）
pub const ALBUM_KIND_NORMAL: &str = "normal";
/// 归档相册（虚拟，收集被归档的照片）
pub const ALBUM_KIND_ARCHIVED: &str = "archived";
/// 隐藏相册（虚拟，需密码解锁后才在相册管理中可见）
pub const ALBUM_KIND_HIDDEN: &str = "hidden";

/// 归档相册的哨兵路径（约定值，非真实目录）
pub const VIRTUAL_PATH_ARCHIVE: &str = "__virtual__://archive";
/// 隐藏相册的哨兵路径（约定值，非真实目录）
pub const VIRTUAL_PATH_HIDDEN: &str = "__virtual__://hidden";

/// 照片标记状态：归档
pub const MARK_ARCHIVED: &str = "archived";
/// 照片标记状态：隐藏
pub const MARK_HIDDEN: &str = "hidden";

/// FEAT-095：普通相册类型（`albums.kind` 默认值 / 历史行回退值）
pub fn default_album_kind() -> String {
    ALBUM_KIND_NORMAL.to_string()
}

/// 判断 kind 是否为虚拟相册（归档 / 隐藏）
pub fn is_virtual_album_kind(kind: &str) -> bool {
    kind == ALBUM_KIND_ARCHIVED || kind == ALBUM_KIND_HIDDEN
}

/// 归档 / 隐藏批量设置结果
#[derive(Debug, Clone, Serialize)]
pub struct PhotoMarkOutcome {
    /// 请求数量
    pub requested: usize,
    /// 成功标记数量
    pub marked: usize,
    /// 取消标记数量（取消归档 / 取消隐藏）
    pub unmarked: usize,
    /// 失败路径
    pub failed_paths: Vec<String>,
}

/// 单张照片的标记状态查询结果
#[derive(Debug, Clone, Serialize)]
pub struct PhotoMarkState {
    pub path: String,
    /// `None` = 未归档未隐藏；`Some("archived")` / `Some("hidden")`
    pub state: Option<String>,
}

/// 单个合并来源条目（FEAT-A）
///
/// 记录被合并掉的那个相册的 id / name / path，用于相册卡片上展示
/// 「由以下相册合并而来：xxx / yyy / ...」，每条路径可点击跳转。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MergedSource {
    pub id: i64,
    pub name: String,
    pub path: String,
}

/// 相册搜索结果：相册 + 所属分组路径
#[derive(Debug, Clone, Serialize)]
pub struct AlbumSearchResult {
    pub album: Album,
    /// 所属分组 ID（无则为 None）
    pub folder_id: Option<i64>,
    /// 分组路径（如 "旅行/欧洲/巴黎"），顶级相册为空字符串
    pub folder_path: String,
}

/// 创建相册的输入参数
///
/// id 与时间戳由后端生成，前端无需（也不应）传入
#[derive(Debug, Deserialize)]
pub struct CreateAlbumInput {
    /// 必填，1-100 字符（长度校验在命令层完成）
    pub name: String,
    /// 必填，文件夹 absolute path
    pub path: String,
    /// 选填，最多 500 字符
    pub description: Option<String>,
    /// FEAT-118：选填，创建时绑定的「相册人物」显示名。    ///
    /// 该名字会在 persons.db 里登记一个「占位人物」（零质心，永远不会被
    /// 人脸识别 match 命中——零向量 dot=0 恒为 0.0 < FACE_SIM），扫描完成
    /// 后扫描层会把绑定人物追加到相册内容行的 person_ids 里（规则高于
    /// 人脸识别结果），人物墙与相册人物列表都会显示该人物。
    #[serde(default)]
    pub bind_person_name: Option<String>,
}

/// 更新相册的输入参数
///
/// 所有业务字段可选，"提供则更新，不提供则保留原值"
#[derive(Debug, Deserialize)]
pub struct UpdateAlbumInput {
    pub id: i64,
    pub name: Option<String>,
    pub description: Option<String>,
    pub cover_path: Option<String>,
    /// 地点标签（可空，空字符串表示清除）
    pub location: Option<String>,
}

/// 相册文件系统统计缓存（对应 album_stats 表）
///
/// 将 photo_count / size_bytes / shoot_time / 封面源图路径持久化缓存，
/// 避免每次列表/详情加载都全目录遍历。
#[derive(Debug, Clone)]
pub struct AlbumStats {
    pub photo_count: i64,
    /// 动图数（gif / webp）。与 photo_count 分开，见 `thumbnail::AlbumScan` 注释
    pub animated_count: i64,
    /// 视频数（mp4 / mov / m4v ...）
    pub video_count: i64,
    pub size_bytes: u64,
    pub shoot_time: Option<String>,
    /// 封面源图绝对路径（无封面时用于生成/复用缩略图）
    pub cover_source: Option<String>,
    /// 上次扫描时的目录递归文件总数（变更探测信号）
    ///
    /// 每次加载时轻量统计当前文件数与此值比对：不一致说明目录内容变了，
    /// 才需要全量重扫该相册（替代 TTL 定时失效，消除滞后窗口与全量重扫峰值）
    pub file_count: i64,
}

// =====================================================================
// 错误类型（对应 SpringBoot 自定义异常 + 全局异常处理）
// =====================================================================

/// 数据层错误
///
/// 命令层通过 `.map_err(|e| e.to_string())` 将其转为字符串返回前端，
/// 对应需求 §7.2 的后端错误返回策略
#[derive(Debug, Error)]
pub enum DbError {
    #[error("路径不存在或不是文件夹: {0}")]
    PathNotExist(String),

    #[error("该文件夹已被相册『{0}』使用")]
    PathAlreadyUsed(String),

    #[error("相册不存在: ID {0}")]
    NotFound(i64),

    /// FEAT-095：归档 / 隐藏相册为系统内置虚拟相册，禁止删除 / 重命名
    #[error("归档/隐藏相册为系统内置相册，不可删除: ID {0}")]
    ProtectedAlbum(i64),

    #[error("数据库错误: {0}")]
    Sqlite(#[from] rusqlite::Error),

    #[error("{0}")]
    Other(String),
}

// =====================================================================
// 数据库（对应 SpringBoot Repository + DataSource）
// =====================================================================

/// SQLite 数据库封装
///
/// 持有一个 `rusqlite::Connection`，提供相册的 CRUD 操作。
/// 通过 `Mutex<Database>` 注册为 Tauri 全局状态后，可被多个命令共享。
pub struct Database {
    conn: Connection,
}

impl Database {
    /// 暴露底层连接，供 folder 等模块复用
    pub fn conn(&self) -> &Connection {
        &self.conn
    }

    /// 打开（或创建）数据库文件并初始化表结构
    ///
    /// `db_path` 通常为 `app_data_dir/photos.db`
    pub fn open(db_path: &Path) -> Result<Self, DbError> {
        // 确保父目录存在
        if let Some(parent) = db_path.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|e| DbError::Other(format!("无法创建数据库目录: {e}")))?;
        }
        let conn = Connection::open(db_path)?;
        // P0 SQLite 并发优化四件套：
        // 1. WAL 模式：写操作不阻塞读，读操作不阻塞写，并发性能 10~50×
        // 2. synchronous=NORMAL：WAL 模式下安全且写入更快（默认 FULL，每写一条都 fsync）
        // 3. busy_timeout=5000ms：遇到 SQLITE_BUSY 时等待 5 秒而非直接失败
        // 4. cache_size=-64000：64MB 页缓存（约 -64000 × 4KB = 256MB，负数=KB 单位）
        conn.execute_batch(
            "PRAGMA journal_mode = WAL;
             PRAGMA synchronous = NORMAL;
             PRAGMA busy_timeout = 5000;
             PRAGMA cache_size = -64000;
             PRAGMA foreign_keys = ON;",
        )?;
        let db = Self { conn };
        db.init_schema()?;
        Ok(db)
    }

    /// FEAT-153：老库 users 表去掉 phone 列（整表重建；无外键引用 users，重建安全）。
    /// 事务内完成 重命名→建新表→拷贝→删旧表：任一步失败整体回滚，不丢用户数据。
    fn migrate_drop_users_phone(conn: &Connection) -> Result<(), DbError> {
        // 老库无 avatar_path 列（auth::migrate_legacy_user_fields 才补），按实际列拼 SELECT
        let has_avatar: bool = conn
            .query_row(
                "SELECT COUNT(*) > 0 FROM pragma_table_info('users') WHERE name = 'avatar_path'",
                [],
                |r| r.get(0),
            )
            .unwrap_or(false);
        let has_phone: bool = conn
            .query_row(
                "SELECT COUNT(*) > 0 FROM pragma_table_info('users') WHERE name = 'phone'",
                [],
                |r| r.get(0),
            )
            .unwrap_or(false);
        if !has_phone {
            return Ok(()); // 新库（建表即无 phone）无需迁移
        }
        let avatar_sel = if has_avatar { ", avatar_path" } else { "" };
        conn.execute_batch(&format!(
            "BEGIN;
             ALTER TABLE users RENAME TO users_drop_phone;
             CREATE TABLE users (
                 id            INTEGER PRIMARY KEY AUTOINCREMENT,
                 username      TEXT    NOT NULL UNIQUE,
                 email         TEXT    NOT NULL UNIQUE,
                 password_hash TEXT    NOT NULL,
                 created_at    INTEGER NOT NULL,
                 avatar_path   TEXT
             );
             INSERT INTO users (id, username, email, password_hash, created_at{avatar_sel})
                 SELECT id, username, email, password_hash, created_at{avatar_sel}
                 FROM users_drop_phone;
             DROP TABLE users_drop_phone;
             COMMIT;"
        ))
        .map_err(DbError::Sqlite)
    }

    /// 建表 —— 对应 schema.sql
    ///
    /// 使用 `IF NOT EXISTS`，应用每次启动安全调用
    fn init_schema(&self) -> Result<(), DbError> {        // 用户表（多用户登录：账户名/邮箱唯一，密码只存 Argon2id 哈希）。
        // FEAT-153：去除手机号 —— 新库不再建 phone 列；老库由下方迁移重建掉列。
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT    NOT NULL UNIQUE,
                email         TEXT    NOT NULL UNIQUE,
                password_hash TEXT    NOT NULL,
                created_at    INTEGER NOT NULL,
                avatar_path   TEXT
            );",
        )?;
        Self::migrate_drop_users_phone(&self.conn)?;
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS albums (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT    NOT NULL,
                path        TEXT    NOT NULL UNIQUE,
                description TEXT,
                cover_path  TEXT,
                created_at  INTEGER NOT NULL,
                updated_at  INTEGER NOT NULL,
                location    TEXT,
                folder_id   INTEGER,
                sort_order  INTEGER DEFAULT 0,
                kind        TEXT    NOT NULL DEFAULT 'normal'
            );",
        )?;
        // 手动排序分组表（最多三级父子关系）
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS folders (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT    NOT NULL,
                parent_id   INTEGER,
                level       INTEGER NOT NULL DEFAULT 1,
                sort_order  INTEGER DEFAULT 0,
                description TEXT,
                created_at  INTEGER NOT NULL,
                updated_at  INTEGER NOT NULL
            );",
        )?;
        // 文件夹标签表（每个文件夹最多 5 个标签）
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS folder_tags (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                folder_id INTEGER NOT NULL,
                tag       TEXT    NOT NULL,
                UNIQUE(folder_id, tag)
            );",
        )?;
        // 相册标签表（每个最小相册最多 5 个标签）
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS album_tags (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                album_id INTEGER NOT NULL,
                tag      TEXT    NOT NULL,
                UNIQUE(album_id, tag)
            );",
        )?;
        // 分组-子相册关联表（folders 记录其包含的子相册列表，保证分组归属可靠持久化）
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS folder_albums (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                folder_id INTEGER NOT NULL,
                album_id  INTEGER NOT NULL,
                sort_order INTEGER DEFAULT 0,
                UNIQUE(folder_id, album_id)
            );",
        )?;
        // 相册统计缓存表（photo_count/size_bytes/shoot_time/封面源图路径）
        // 文件系统统计结果缓存，避免每次列表加载都全目录遍历（详见 fill_album_stats）
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS album_stats (
                album_id       INTEGER PRIMARY KEY,
                photo_count    INTEGER NOT NULL DEFAULT 0,
                animated_count INTEGER NOT NULL DEFAULT 0,
                video_count    INTEGER NOT NULL DEFAULT 0,
                size_bytes     INTEGER NOT NULL DEFAULT 0,
                shoot_time     TEXT,
                cover_source   TEXT,
                scanned_at     INTEGER NOT NULL,
                file_count     INTEGER NOT NULL DEFAULT -1
            );",
        )?;
        // 相册照片排除表（「记录删除」：从相册浏览中移除但保留本地文件）
        // 多用户隔离：user_id 校验；主键 (album_id, path) 防重复排除
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS album_photo_excluded (
                album_id    INTEGER NOT NULL,
                path        TEXT    NOT NULL,
                user_id     INTEGER NOT NULL,
                excluded_at INTEGER NOT NULL,
                PRIMARY KEY(album_id, path)
            );",
        )?;
        // 照片打分（星标）：按 (user_id, path) 唯一，独立于扫描记录，任何照片都可打分
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS photo_ratings (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER NOT NULL,
                path       TEXT    NOT NULL,
                rating     INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL,
                UNIQUE(user_id, path)
            );",
        )?;
        // 合并来源记录（FEAT-A）：
        //   记录「目标相册 id」被合并时合并掉的源相册（id / name / path）。
        //   用于相册卡片下显示"由 X 个相册合并而来"，每条路径可点击跳转。
        //   注意：源相册本身已被 delete_album 删除，但这里保留其历史信息以便展示。
        //   多用户隔离：user_id 跟随目标相册的归属。
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS album_merged_sources (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                album_id   INTEGER NOT NULL,
                source_id  INTEGER NOT NULL,
                source_name TEXT   NOT NULL,
                source_path TEXT   NOT NULL,
                user_id    INTEGER NOT NULL,
                merged_at  INTEGER NOT NULL,
                UNIQUE(album_id, source_id)
            );",
        )?;
        let _ = self.conn.execute_batch("CREATE INDEX IF NOT EXISTS idx_merged_sources_album ON album_merged_sources(album_id);");
        let _ = self.conn.execute_batch("CREATE INDEX IF NOT EXISTS idx_photo_ratings_user ON photo_ratings(user_id);");
        let _ = self.conn.execute_batch("CREATE INDEX IF NOT EXISTS idx_photo_ratings_path ON photo_ratings(path);");
        // 迁移：为旧库 album_stats 补充 file_count 列（变更探测信号，旧行默认 -1 即强制首次重扫）
        let _ = self.conn.execute_batch("ALTER TABLE album_stats ADD COLUMN file_count INTEGER NOT NULL DEFAULT -1;");
        // FEAT-194：媒体类型分栏统计（动图 / 视频）。旧库缺列时 ALTER 报错被忽略，
        // 历史行自动取默认 0；下次 fill_album_stats 全量重扫即补齐真实值。
        let _ = self.conn.execute_batch("ALTER TABLE album_stats ADD COLUMN animated_count INTEGER NOT NULL DEFAULT 0;");
        let _ = self.conn.execute_batch("ALTER TABLE album_stats ADD COLUMN video_count INTEGER NOT NULL DEFAULT 0;");
        // 迁移：为旧库补充 albums 新列（若已存在则忽略）
        let _ = self.conn.execute_batch("ALTER TABLE albums ADD COLUMN location TEXT;");
        let _ = self.conn.execute_batch("ALTER TABLE albums ADD COLUMN folder_id INTEGER;");
        let _ = self.conn.execute_batch("ALTER TABLE albums ADD COLUMN sort_order INTEGER DEFAULT 0;");
        // FEAT-095：为旧库补充 albums.kind（归档 / 隐藏相册类型）；历史行回退为 normal
        let _ = self
            .conn
            .execute_batch("ALTER TABLE albums ADD COLUMN kind TEXT NOT NULL DEFAULT 'normal';");
        let _ = self.conn.execute_batch(
            "UPDATE albums SET kind = 'normal' WHERE kind IS NULL OR kind = '';",
        );
        // FEAT-118：相册 ↔ 人物绑定表（「导入时指定人物」规则层）
        //   - album_id 为主键：一个相册最多绑一个人物（换绑 = 覆盖，解绑 = 删行）
        //   - person_id 指向 persons.db 的 persons.id；persons.db 是独立 SQLite
        //     库，跨库无外键，一致性由应用层维护（删除人物时连带解绑）
        //   - created_at 为 unix 秒，与 photo_marks 同风格
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS album_person_map (
                album_id   INTEGER PRIMARY KEY,
                person_id  TEXT    NOT NULL,
                created_at INTEGER NOT NULL
            );",
        )?;
        let _ = self
            .conn
            .execute_batch("CREATE INDEX IF NOT EXISTS idx_album_person_map_pid ON album_person_map(person_id);");

        // FEAT-095：照片标记表（归档 / 隐藏）
        //   - 只打标记，不移动文件：照片仍在原相册目录，EXIF / 评分 / 人物关联全部保留
        //   - state ∈ ('archived', 'hidden')，主键 (user_id, path) 保证幂等去重
        //   - 多用户隔离：所有读写均按 user_id 过滤
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS photo_marks (
                user_id    INTEGER NOT NULL,
                path       TEXT    NOT NULL,
                state      TEXT    NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY(user_id, path)
            );",
        )?;
        let _ = self
            .conn
            .execute_batch("CREATE INDEX IF NOT EXISTS idx_photo_marks_state ON photo_marks(user_id, state);");
        // 迁移：folder_albums 数据回填（12ccfb2 改进）
        // 自 folder_albums 成为分组归属唯一事实源后，读取不再依赖 albums.folder_id。
        // 但历史数据库可能存在「仅在 albums.folder_id 记录归属、folder_albums 无关联行」
        // 的相册（早期版本 create_album / 部分写入路径只更新 albums 表），若不同步回填，
        // 这些相册会在升级后静默丢失分组显示。
        // 只补充「albums.folder_id 有值且 folder_albums 尚无该相册任何关联」的相册，
        // 不触碰已有关联（含历史孤儿行），最保守地保证旧数据不丢失。
        self.conn.execute_batch(
            "INSERT INTO folder_albums (folder_id, album_id, sort_order)\n\
             SELECT a.folder_id, a.id, COALESCE(a.sort_order, 0)\n\
             FROM albums a\n\
             WHERE a.folder_id IS NOT NULL\n\
               AND NOT EXISTS (SELECT 1 FROM folder_albums fa WHERE fa.album_id = a.id);",
        )?;
        // 迁移：多用户隔离 —— 为旧库 albums / folders 补充 user_id 列（若已存在则忽略）
        let _ = self.conn.execute_batch("ALTER TABLE albums ADD COLUMN user_id INTEGER;");
        let _ = self.conn.execute_batch("ALTER TABLE folders ADD COLUMN user_id INTEGER;");
        // 旧数据归属：存在无主（user_id IS NULL）相册/分组时，自动创建内置管理员账户接管，
        // 保证多用户功能上线后旧数据仍可访问（凭据见 auth::DEFAULT_ADMIN_*，仅迁移时创建）。
        let orphan_count: i64 = self
            .conn
            .query_row(
                "SELECT (SELECT COUNT(*) FROM albums WHERE user_id IS NULL)\n\
                 + (SELECT COUNT(*) FROM folders WHERE user_id IS NULL)",
                [],
                |r| r.get(0),
            )
            .unwrap_or(0);
        if orphan_count > 0 {
            let admin_exists: bool = self
                .conn
                .query_row(
                    "SELECT COUNT(*) > 0 FROM users WHERE username = ?1",
                    params![crate::auth::DEFAULT_ADMIN_USERNAME],
                    |r| r.get(0),
                )
                .unwrap_or(false);
            if !admin_exists {
                let hash = crate::auth::hash_password(crate::auth::DEFAULT_ADMIN_PASSWORD)
                    .map_err(|e| DbError::Other(e))?;
                // 落库前加密（邮箱/密码哈希不以原字段存在）
                let email_enc = crate::crypto::encrypt(crate::auth::DEFAULT_ADMIN_EMAIL)
                    .map_err(|e| DbError::Other(e))?;
                let hash_enc = crate::crypto::encrypt(&hash).map_err(|e| DbError::Other(e))?;
                let now = Self::now_secs();
                self.conn.execute(
                    "INSERT INTO users (username, email, password_hash, created_at)
                     VALUES (?1, ?2, ?3, ?4)",
                    params![
                        crate::auth::DEFAULT_ADMIN_USERNAME,
                        email_enc,
                        hash_enc,
                        now
                    ],
                )?;
            }
            let admin_id: i64 = self
                .conn
                .query_row(
                    "SELECT id FROM users WHERE username = ?1",
                    params![crate::auth::DEFAULT_ADMIN_USERNAME],
                    |r| r.get(0),
                )
                .map_err(|e| DbError::Sqlite(e))?;
            self.conn.execute(
                "UPDATE albums SET user_id = ?1 WHERE user_id IS NULL",
                params![admin_id],
            )?;
            self.conn.execute(
                "UPDATE folders SET user_id = ?1 WHERE user_id IS NULL",
                params![admin_id],
            )?;
        }
        // 内容扫描表（FEAT-022：AI 内容扫描入库 + 照片智能搜索）
        self.init_content_schema()?;
        // 缩略图反向索引表（FEAT-044）：path/photo_hash → thumb_path
        self.init_thumb_cache_schema()?;
        // 语义向量表（FEAT-SEM：语义搜索）
        self.init_embedding_schema()?;
        // 语义分类表（v5：用户自定义分类 + 命中物化 + 关键词向量缓存）
        self.init_category_schema()?;
        // FEAT-123：全局概览快照（变动即重算，否则零成本）
        self.init_overview_schema()?;
        // FEAT-067：描述向量表（文本塔；与图像塔 photo_embeddings 分开存）
        self.init_text_embedding_schema()?;
        // FEAT-137：语义档位从两档收拢为一档（fp32 权重），向量空间标签统一。
        // 两件表都重打：不迁就会让「模型档位换了」变成「语义索引没了」（搜不到也建不了）。
        // 数值依据：两档同批 cos 最小 0.99999887（同一套权重，导出精度不同）。
        match self.restamp_embedding_models(
            embedding::CLIP_OLD_MODEL_IDS,
            embedding::CLIP_MODEL_ID,
        ) {
            Ok(n) if n > 0 => {
                crate::logger::log_info(&format!(
                    "语义向量标签迁移：{n} 行 → {}",
                    embedding::CLIP_MODEL_ID
                ));
            }
            Ok(_) => {}
            Err(e) => {
                // 迁移失败不能阻断启动：极端情况下只是语义搜索暂时搜不到旧向量
                crate::logger::log_warn(&format!("语义向量标签迁移失败（不阻断启动）: {e}"));
            }
        }
        // FEAT-067：应用级配置项（KV；如「描述是否嵌入人物真名」，默认开）
        self.init_settings_schema()?;
        // 迁移：将历史以明文存储的用户邮箱/密码哈希重加密（无历史明文则为空操作）
        let _ = crate::auth::migrate_legacy_user_fields(self.conn());
        Ok(())
    }

    /// FEAT-067：应用级 KV 配置（开关类设置的落点，避免为每个开关单建一列/一表）
    pub fn init_settings_schema(&self) -> Result<(), DbError> {
        self.conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS app_settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );",
        )?;
        Ok(())
    }

    /// 读取配置项（未设置 → None，由调用方决定默认值）
    pub fn get_setting(&self, key: &str) -> Result<Option<String>, DbError> {
        let r = self
            .conn
            .query_row("SELECT value FROM app_settings WHERE key = ?1", params![key], |r| {
                r.get::<_, String>(0)
            });
        match r {
            Ok(v) => Ok(Some(v)),
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            Err(e) => Err(DbError::Sqlite(e)),
        }
    }

    /// 写入配置项（upsert）
    pub fn set_setting(&self, key: &str, value: &str) -> Result<(), DbError> {
        self.conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (?1, ?2)
             ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            params![key, value],
        )?;
        Ok(())
    }

    /// 当前 Unix 时间戳（秒）
    fn now_secs() -> i64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs() as i64)
            .unwrap_or(0)
    }

    /// 从一行记录构造 Album
    ///
    /// 列顺序: id, name, path, description, cover_path, created_at, updated_at, location, kind
    fn row_to_album(row: &rusqlite::Row) -> rusqlite::Result<Album> {
        // FEAT-095：kind 允许为 NULL（旧库 / 手工插入行），统一回退为 normal
        let kind: Option<String> = row.get(8)?;
        Ok(Album {
            id: row.get(0)?,
            name: row.get(1)?,
            path: row.get(2)?,
            description: row.get(3)?,
            cover_path: row.get(4)?,
            created_at: row.get(5)?,
            updated_at: row.get(6)?,
            location: row.get(7)?,
            kind: kind.filter(|k| !k.is_empty()).unwrap_or_else(default_album_kind),
            photo_count: 0,
            animated_count: 0,
            video_count: 0,
            shoot_time: None,
            size_bytes: 0,
            scanned_photo_count: 0,
            tags: Vec::new(),
            folder_id: None,
            folder_path: String::new(),
            merged_sources: Vec::new(),
        })
    }

    /// 相册读取统一列清单（`get_albums` / `get_album` / `find_album_by_path` 共用，
    /// 与 `row_to_album` 的列顺序严格对应）
    const ALBUM_COLS: &'static str =
        "id, name, path, description, cover_path, created_at, updated_at, location, kind";

    // ---------------- CRUD ----------------

    /// 创建相册
    ///
    /// 1. 校验路径是否存在（需求 §2.2 路径合法性校验）
    /// 2. 插入记录（归属当前登录用户 user_id），捕获 UNIQUE 冲突并返回占用该路径的
    ///    相册名（需求 §7.2）
    pub fn create_album(&self, input: CreateAlbumInput, user_id: i64) -> Result<Album, DbError> {
        if !Path::new(&input.path).is_dir() {
            return Err(DbError::PathNotExist(input.path));
        }
        let now = Self::now_secs();
        let result = self.conn.execute(
            "INSERT INTO albums (name, path, description, cover_path, created_at, updated_at, user_id)
             VALUES (?1, ?2, ?3, NULL, ?4, ?5, ?6)",
            params![input.name, input.path, input.description, now, now, user_id],
        );
        match result {
            Ok(_) => {
                let id = self.conn.last_insert_rowid();
                self.get_album(id, user_id)
            }
            Err(rusqlite::Error::SqliteFailure(err, _))
                if err.code == rusqlite::ErrorCode::ConstraintViolation =>
            {
                // UNIQUE 冲突：查出占用该路径的相册名，返回友好提示
                let conflict_name: String = self
                    .conn
                    .query_row(
                        "SELECT name FROM albums WHERE path = ?1",
                        params![input.path],
                        |row| row.get(0),
                    )
                    .unwrap_or_else(|_| "未知".to_string());
                Err(DbError::PathAlreadyUsed(conflict_name))
            }
            Err(e) => Err(DbError::Sqlite(e)),
        }
    }

    /// 根据路径查找相册（不限用户）
    ///
    /// 用于批量导入时检查某路径是否已被任一用户的相册占用。
    /// 出现于多用户场景下：旧数据被 admin 接管后，新用户再导入同路径会撞全局 UNIQUE。
    /// 查得表示 path 已被其他用户占用，需提示为「已存在」友好跳过场景。
    pub fn find_any_album_by_path(&self, path: &str) -> Result<Option<Album>, DbError> {
        let result = self.conn.query_row(
            &format!(
                "SELECT {} FROM albums WHERE path = ?1 LIMIT 1",
                Self::ALBUM_COLS
            ),
            params![path],
            Self::row_to_album,
        );
        match result {
            Ok(album) => Ok(Some(album)),
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            Err(e) => Err(DbError::Sqlite(e)),
        }
    }

    /// 根据路径查找相册（不存在返回 None）
    ///
    /// 用于批量导入时检查某个文件夹是否已作为相册存在，避免重复创建。
    /// 限定在当前登录用户的相册空间内查询。
    pub fn find_album_by_path(&self, path: &str, user_id: i64) -> Result<Option<Album>, DbError> {
        let result = self.conn.query_row(
            &format!(
                "SELECT {} FROM albums WHERE path = ?1 AND user_id = ?2",
                Self::ALBUM_COLS
            ),
            params![path, user_id],
            Self::row_to_album,
        );
        match result {
            Ok(album) => Ok(Some(album)),
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            Err(e) => Err(DbError::Sqlite(e)),
        }
    }

    /// 全库相册路径 → 归属账号（**不**按账号过滤）。
    ///
    /// 唯一用途：启动时把存量 persons/faces 按「照片路径 → 相册 → 账号」回填
    /// user_id（BUG-2026-1212-001）。业务查询一律走 get_albums(user_id)，
    /// 不要拿这个函数去返回用户可见的相册。
    pub fn list_album_paths_all_users(&self) -> Result<Vec<(i64, String)>, DbError> {
        let mut stmt = self
            .conn
            .prepare("SELECT user_id, path FROM albums WHERE user_id IS NOT NULL")?;
        let rows = stmt
            .query_map([], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)))?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows)
    }

    /// 获取当前用户的全部相册，按 updated_at 降序（需求 §4.2 get_albums）
    ///
    /// 多用户隔离：仅返回归属 `user_id` 的相册。
    pub fn get_albums(&self, user_id: i64) -> Result<Vec<Album>, DbError> {        let mut stmt = self.conn.prepare(&format!(
            "SELECT {} FROM albums WHERE user_id = ?1 ORDER BY updated_at DESC",
            Self::ALBUM_COLS
        ))?;
        let rows = stmt.query_map(params![user_id], Self::row_to_album)?;
        let mut albums: Vec<Album> = rows.collect::<Result<Vec<_>, _>>().map_err(DbError::Sqlite)?;
        self.load_album_tags(&mut albums)?;
        self.fill_album_folder(&mut albums, user_id)?;
        self.load_merged_sources(&mut albums)?;
        Ok(albums)
    }

    /// 填充相册的分组信息（folder_id + folder_path）
    ///
    /// **唯一事实源是 `folder_albums` 关联表**，`albums.folder_id` 仅是事务内同步的
    /// 冗余缓存列，读取不依赖它。一次查询批量填充，避免 N+1 与四层兜底。
    ///
    /// 多用户隔离：分组归属只读取当前用户的分组（albums 本身已按用户过滤）。
    fn fill_album_folder(&self, albums: &mut [Album], user_id: i64) -> Result<(), DbError> {
        // 构建当前用户的分组路径映射
        let folder_path_map = self.build_folder_paths_for_user(user_id)?;
        // 从 folder_albums 一次读取当前用户所有相册的分组归属
        let mut stmt = self.conn.prepare(
            "SELECT fa.album_id, fa.folder_id
             FROM folder_albums fa
             JOIN folders f ON f.id = fa.folder_id
             WHERE f.user_id = ?1",
        )?;
        let rows = stmt.query_map(params![user_id], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?)))?;
        let mut folder_map: std::collections::HashMap<i64, i64> = std::collections::HashMap::new();
        for row in rows {
            let (aid, fid) = row?;
            folder_map.insert(aid, fid);
        }
        for album in albums.iter_mut() {
            match folder_map.get(&album.id) {
                Some(&fid) => {
                    album.folder_id = Some(fid);
                    album.folder_path = folder_path_map.get(&fid).cloned().unwrap_or_default();
                }
                None => {
                    album.folder_id = None;
                    album.folder_path = String::new();
                }
            }
        }
        Ok(())
    }

    /// 为一批相册加载标签
    fn load_album_tags(&self, albums: &mut [Album]) -> Result<(), DbError> {
        let mut stmt = self.conn.prepare(
            "SELECT album_id, tag FROM album_tags ORDER BY id",
        )?;
        let rows = stmt.query_map([], |r| {
            Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?))
        })?;
        let mut tag_map: std::collections::HashMap<i64, Vec<String>> =
            std::collections::HashMap::new();
        for row in rows {
            let (aid, tag) = row?;
            tag_map.entry(aid).or_default().push(tag);
        }
        for album in albums.iter_mut() {
            if let Some(t) = tag_map.get(&album.id) {
                album.tags = t.clone();
            }
        }
        Ok(())
    }

    /// 填充相册的合并来源列表（FEAT-A）
    ///
    /// 从 `album_merged_sources` 表加载每个相册的合并历史，
    /// 用于卡片上显示「由 X 个相册合并而来」，每条路径可点击跳转。
    /// 一次 SELECT 批量填充，避免 N+1。
    fn load_merged_sources(&self, albums: &mut [Album]) -> Result<(), DbError> {
        if albums.is_empty() {
            return Ok(());
        }
        let ids: Vec<i64> = albums.iter().map(|a| a.id).collect();
        // 构造占位符 ?,?,?...
        let placeholders = std::iter::repeat("?")
            .take(ids.len())
            .collect::<Vec<_>>()
            .join(",");
        let sql = format!(
            "SELECT album_id, source_id, source_name, source_path
             FROM album_merged_sources
             WHERE album_id IN ({})
             ORDER BY merged_at ASC",
            placeholders
        );
        let mut stmt = self.conn.prepare(&sql)?;
        let params_vec: Vec<&dyn rusqlite::ToSql> =
            ids.iter().map(|i| i as &dyn rusqlite::ToSql).collect();
        let rows = stmt.query_map(params_vec.as_slice(), |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, i64>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
            ))
        })?;
        let mut map: std::collections::HashMap<i64, Vec<MergedSource>> =
            std::collections::HashMap::new();
        for row in rows {
            let (aid, sid, name, path) = row?;
            map.entry(aid).or_default().push(MergedSource { id: sid, name, path });
        }
        for album in albums.iter_mut() {
            if let Some(s) = map.get(&album.id) {
                album.merged_sources = s.clone();
            }
        }
        Ok(())
    }

    /// 按关键词搜索相册
    ///
    /// 搜索范围覆盖（需求：不只搜最小相册，也搜相册集/父相册）：
    /// - 相册名称
    /// - 相册标签（album_tags）
    /// - 相册所属分组（及其祖先分组）的名称
    /// - 相册所属分组（及其祖先分组）的标签（folder_tags）
    ///
    /// 多用户隔离：全部查询限定在当前登录用户的相册空间内。
    /// 返回匹配相册及其所属分组路径。
    pub fn search_albums(&self, keyword: &str, user_id: i64) -> Result<Vec<AlbumSearchResult>, DbError> {
        let kw = format!("%{}%", keyword.trim());

        // 收集所有能匹配关键词的相册 id 集合（去重）
        let mut matched_ids: Vec<i64> = Vec::new();
        // 1. 相册名匹配
        {
            let mut stmt = self
                .conn
                .prepare("SELECT id FROM albums WHERE name LIKE ?1 AND user_id = ?2")?;
            let rows = stmt.query_map(params![kw, user_id], |r| r.get::<_, i64>(0))?;
            for row in rows {
                matched_ids.push(row?);
            }
        }
        // 2. 相册标签匹配
        {
            let mut stmt = self.conn.prepare(
                "SELECT at.album_id
                 FROM album_tags at
                 JOIN albums a ON a.id = at.album_id
                 WHERE at.tag LIKE ?1 AND a.user_id = ?2",
            )?;
            let rows = stmt.query_map(params![kw, user_id], |r| r.get::<_, i64>(0))?;
            for row in rows {
                matched_ids.push(row?);
            }
        }
        // 3. 分组名/分组标签匹配 → 命中分组的相册
        //    分组归属以 folder_albums 关联表为唯一事实源
        {
            let mut stmt = self.conn.prepare(
                "SELECT fa.album_id
                 FROM folder_albums fa
                 JOIN folders f ON f.id = fa.folder_id
                 WHERE f.user_id = ?2
                   AND (f.name LIKE ?1
                    OR EXISTS (
                        SELECT 1 FROM folder_tags ft WHERE ft.folder_id = f.id AND ft.tag LIKE ?1
                    ))",
            )?;
            let rows = stmt.query_map(params![kw, user_id], |r| r.get::<_, i64>(0))?;
            for row in rows {
                matched_ids.push(row?);
            }
        }
        // 4. 祖先分组名/标签匹配（相册分组的祖先链）
        {
            // 获取当前用户的所有分组归属，逐一检查祖先链
            let mut stmt = self.conn.prepare(
                "SELECT fa.album_id, fa.folder_id
                 FROM folder_albums fa
                 JOIN folders f ON f.id = fa.folder_id
                 WHERE f.user_id = ?1",
            )?;
            let rows = stmt.query_map(params![user_id], |r| {
                Ok((r.get::<_, i64>(0)?, r.get::<_, Option<i64>>(1)?))
            })?;
            // 构建当前用户的分组名/标签查找
            let mut folder_name_stmt =
                self.conn.prepare("SELECT id, name FROM folders WHERE user_id = ?1")?;
            let folder_name_map: std::collections::HashMap<i64, String> = folder_name_stmt
                .query_map(params![user_id], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)))?
                .collect::<Result<_, _>>()?;
            let mut folder_parent_stmt =
                self.conn.prepare("SELECT id, parent_id FROM folders WHERE user_id = ?1")?;
            let folder_parent_map: std::collections::HashMap<i64, Option<i64>> =
                folder_parent_stmt
                    .query_map(params![user_id], |r| {
                        Ok((r.get::<_, i64>(0)?, r.get::<_, Option<i64>>(1)?))
                    })?
                    .collect::<Result<_, _>>()?;
            let folder_tag_map: std::collections::HashMap<i64, Vec<String>> = {
                let mut map: std::collections::HashMap<i64, Vec<String>> =
                    std::collections::HashMap::new();
                let mut stmt2 = self.conn.prepare(
                    "SELECT ft.folder_id, ft.tag
                     FROM folder_tags ft
                     JOIN folders f ON f.id = ft.folder_id
                     WHERE f.user_id = ?1",
                )?;
                let tag_rows = stmt2.query_map(params![user_id], |r| {
                    Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?))
                })?;
                for tr in tag_rows {
                    let (fid, tag) = tr?;
                    map.entry(fid).or_default().push(tag);
                }
                map
            };

            let kw_lower = keyword.trim().to_lowercase();
            // 检查某分组或其祖先是否匹配
            let mut folder_matches = std::collections::HashSet::new();
            for (fid, _) in &folder_name_map {
                // 遍历祖先链
                let mut cur = Some(*fid);
                while let Some(cid) = cur {
                    if let Some(name) = folder_name_map.get(&cid) {
                        if name.to_lowercase().contains(&kw_lower) {
                            folder_matches.insert(*fid);
                            break;
                        }
                    }
                    if let Some(tags) = folder_tag_map.get(&cid) {
                        if tags.iter().any(|t| t.to_lowercase().contains(&kw_lower)) {
                            folder_matches.insert(*fid);
                            break;
                        }
                    }
                    cur = folder_parent_map.get(&cid).copied().flatten();
                }
            }

            for row in rows {
                let (album_id, folder_id) = row?;
                if let Some(fid) = folder_id {
                    if folder_matches.contains(&fid) {
                        matched_ids.push(album_id);
                    }
                }
            }
        }

        // 去重并查询完整相册
        matched_ids.sort_unstable();
        matched_ids.dedup();
        let mut results = Vec::new();
        if !matched_ids.is_empty() {
            // 构建当前用户的文件夹路径映射
            let folder_path_map = self.build_folder_paths_for_user(user_id)?;
            for id in matched_ids {
                if let Ok(album) = self.get_album(id, user_id) {
                    // 获取 folder_id（唯一事实源：folder_albums，限定当前用户）
                    let folder_id: Option<i64> = self
                        .conn
                        .query_row(
                            "SELECT fa.folder_id
                             FROM folder_albums fa
                             JOIN folders f ON f.id = fa.folder_id
                             WHERE fa.album_id = ?1 AND f.user_id = ?2
                             LIMIT 1",
                            params![id, user_id],
                            |r| r.get(0),
                        )
                        .unwrap_or(None);
                    let folder_path = folder_id
                        .as_ref()
                        .and_then(|fid| folder_path_map.get(fid).cloned())
                        .unwrap_or_default();
                    results.push(AlbumSearchResult {
                        album,
                        folder_id,
                        folder_path,
                    });
                }
            }
        }

        Ok(results)
    }

    /// 构建当前用户分组的完整路径映射（folder_id → "父/子/孙"）
    ///
    /// 多用户隔离：仅读取归属 `user_id` 的分组。
    fn build_folder_paths_for_user(
        &self,
        user_id: i64,
    ) -> Result<std::collections::HashMap<i64, String>, DbError> {
        // 读取当前用户所有分组
        let mut stmt = self
            .conn
            .prepare("SELECT id, name, parent_id FROM folders WHERE user_id = ?1")?;
        let rows = stmt.query_map(params![user_id], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, Option<i64>>(2)?,
            ))
        })?;
        let folders: Vec<(i64, String, Option<i64>)> =
            rows.collect::<Result<Vec<_>, _>>().map_err(DbError::Sqlite)?;

        // 递归构建路径
        fn build(
            id: i64,
            name: &str,
            parent: Option<i64>,
            folders: &[(i64, String, Option<i64>)],
            memo: &mut std::collections::HashMap<i64, String>,
        ) -> String {
            if let Some(p) = memo.get(&id) {
                return p.clone();
            }
            let parent_path = match parent {
                Some(pid) => folders
                    .iter()
                    .find(|(fid, _, _)| *fid == pid)
                    .map(|(_, pname, pparent)| build(pid, pname, *pparent, folders, memo))
                    .unwrap_or_default(),
                None => String::new(),
            };
            let path = if parent_path.is_empty() {
                name.to_string()
            } else {
                format!("{parent_path}/{name}")
            };
            memo.insert(id, path.clone());
            path
        }

        let mut memo = std::collections::HashMap::new();
        for (id, name, parent) in &folders {
            build(*id, name, *parent, &folders, &mut memo);
        }
        Ok(memo)
    }

    /// 根据 ID 获取单个相册（需求 §4.2 get_album）
    ///
    /// 多用户隔离：仅能获取归属 `user_id` 的相册，他人相册等同不存在。
    pub fn get_album(&self, id: i64, user_id: i64) -> Result<Album, DbError> {
        let mut album = self
            .conn
            .query_row(
                &format!(
                    "SELECT {} FROM albums WHERE id = ?1 AND user_id = ?2",
                    Self::ALBUM_COLS
                ),
                params![id, user_id],
                Self::row_to_album,
            )
            .map_err(|e| match e {
                rusqlite::Error::QueryReturnedNoRows => DbError::NotFound(id),
                other => DbError::Sqlite(other),
            })?;
        let mut arr = [album.clone()];
        self.load_album_tags(&mut arr)?;
        self.fill_album_folder(&mut arr, user_id)?;
        self.load_merged_sources(&mut arr)?;
        album = arr[0].clone();
        Ok(album)
    }

    /// 更新相册信息（需求 §4.2 update_album）
    ///
    /// 使用 COALESCE 实现"提供则更新，不提供则保留原值"，
    /// 并自动刷新 updated_at。返回受影响行数为 0 时表示 ID 不存在。
    /// 多用户隔离：WHERE 限定归属 `user_id`，他人相册更新等同不存在。
    pub fn update_album(&self, input: UpdateAlbumInput, user_id: i64) -> Result<(), DbError> {
        let now = Self::now_secs();
        // location 支持三种情况：None=保留原值，Some("")=清除，Some("x")=设置
        // 占位符随 location_sql 动态决定，参数列表同步构建，避免参数个数不匹配
        let mut p: Vec<rusqlite::types::Value> = Vec::new();
        p.push(input.id.into());
        p.push(input.name.into());
        p.push(input.description.into());
        p.push(input.cover_path.into());
        p.push(now.into());
        // location 占用 ?6 时 user_id 为 ?7，否则 user_id 为 ?6
        let (location_sql, user_id_ph): (&str, &str) = match &input.location {
            None => ("location", "?6"),                      // 保留原值
            Some(s) if s.trim().is_empty() => ("NULL", "?6"), // 清除
            Some(s) => {
                p.push(rusqlite::types::Value::Text(s.trim().to_string()));
                ("?6", "?7")                                 // 设置新值
            }
        };
        p.push(user_id.into());
        let affected = self.conn.execute(
            &format!(
                "UPDATE albums
                 SET name        = COALESCE(?2, name),
                     description = COALESCE(?3, description),
                     cover_path  = COALESCE(?4, cover_path),
                     location    = {location_sql},
                     updated_at  = ?5
                 WHERE id = ?1 AND user_id = {user_id_ph}"
            ),
            rusqlite::params_from_iter(p),
        )?;
        if affected == 0 {
            return Err(DbError::NotFound(input.id));
        }
        Ok(())
    }

    /// 更新相册地点（自动识别用）：仅写 location，**不动 updated_at**
    ///
    /// 自动地点检测不应打乱列表排序（updated_at 降序），
    /// 手动编辑地点仍走 update_album（会刷新 updated_at）。
    /// 多用户隔离：WHERE 限定归属 `user_id`。
    pub fn update_album_location(&self, id: i64, user_id: i64, location: &str) -> Result<(), DbError> {
        let affected = self.conn.execute(
            "UPDATE albums SET location = ?2 WHERE id = ?1 AND user_id = ?3",
            params![id, location.trim(), user_id],
        )?;
        if affected == 0 {
            return Err(DbError::NotFound(id));
        }
        Ok(())
    }

    /// 删除相册（需求 §4.2 delete_album）
    ///
    /// 仅删除数据库记录，不触碰本地文件（需求 §2.3 核心原则）。
    /// 事务内级联清理关联表（folder_albums / album_tags / album_stats），
    /// 避免孤儿数据残留导致手动树归属判断出错。
    /// 多用户隔离：仅能删除归属 `user_id` 的相册，他人相册等同不存在。
    /// 批量排除相册照片（「记录删除」：网格不再显示，本地文件保留）
    ///
    /// 返回新排除的数量（已排除过的忽略，不算错误）。
    /// 多用户隔离：仅能操作归属当前用户的相册。
    pub fn exclude_album_photos(
        &self,
        album_id: i64,
        user_id: i64,
        paths: &[String],
    ) -> Result<usize, DbError> {
        let tx = self.conn.unchecked_transaction()?;
        // 先校验相册归属（0 行 → NotFound）
        let owned: i64 = tx
            .query_row(
                "SELECT COUNT(*) FROM albums WHERE id = ?1 AND user_id = ?2",
                params![album_id, user_id],
                |r| r.get(0),
            )
            .map_err(DbError::Sqlite)?;
        if owned == 0 {
            return Err(DbError::NotFound(album_id));
        }
        let mut n = 0usize;
        for p in paths {
            let affected = tx.execute(
                "INSERT OR IGNORE INTO album_photo_excluded(album_id, path, user_id, excluded_at)
                 VALUES (?1, ?2, ?3, ?4)",
                params![album_id, p, user_id, Self::now_secs()],
            )?;
            n += affected;
        }
        tx.commit()?;
        Ok(n)
    }

    /// 列出某相册已被排除的照片路径（过滤 list_album_photos 用）
    pub fn list_excluded_photos(&self, album_id: i64) -> Result<Vec<String>, DbError> {
        let mut stmt = self
            .conn
            .prepare("SELECT path FROM album_photo_excluded WHERE album_id = ?1")
            .map_err(DbError::Sqlite)?;
        let rows = stmt
            .query_map(params![album_id], |r| r.get::<_, String>(0))
            .map_err(DbError::Sqlite)?;
        rows.collect::<Result<Vec<_>, _>>().map_err(DbError::Sqlite)
    }

    /// 恢复已「记录删除」的照片（从 album_photo_excluded 中移除），撤销时调用
    pub fn restore_excluded_photos(
        &self,
        album_id: i64,
        user_id: i64,
        paths: &[String],
    ) -> Result<usize, DbError> {
        // 归属校验：确保相册属于当前用户
        let owned = self
            .conn
            .query_row(
                "SELECT COUNT(*) FROM albums WHERE id = ?1 AND user_id = ?2",
                params![album_id, user_id],
                |r| r.get::<_, i64>(0),
            )
            .map_err(DbError::Sqlite)?;
        if owned == 0 {
            return Err(DbError::NotFound(album_id));
        }
        let mut n = 0usize;
        for p in paths {
            n += self
                .conn
                .execute(
                    "DELETE FROM album_photo_excluded WHERE album_id = ?1 AND path = ?2",
                    params![album_id, p],
                )
                .map_err(DbError::Sqlite)?;
        }
        Ok(n)
    }

    /// 获取最近删除记录（album_photo_excluded），用于「最近删除」列表展示
    pub fn list_recently_excluded(
        &self,
        user_id: i64,
        limit: usize,
    ) -> Result<Vec<RecentlyExcludedItem>, DbError> {
        let mut stmt = self
            .conn
            .prepare(
                "SELECT e.album_id, e.path, e.excluded_at, a.name as album_name
                 FROM album_photo_excluded e
                 JOIN albums a ON a.id = e.album_id AND a.user_id = e.user_id
                 WHERE e.user_id = ?1
                 ORDER BY e.excluded_at DESC
                 LIMIT ?2",
            )
            .map_err(DbError::Sqlite)?;
        let rows = stmt
            .query_map(params![user_id, limit as i64], |r| {
                Ok(RecentlyExcludedItem {
                    album_id: r.get(0)?,
                    path: r.get(1)?,
                    excluded_at: r.get(2)?,
                    album_name: r.get(3)?,
                })
            })
            .map_err(DbError::Sqlite)?;
        rows.collect::<Result<Vec<_>, _>>().map_err(DbError::Sqlite)
    }

    /// 清除所有已排除记录（用户清空最近删除时调用）
    pub fn clear_all_excluded(&self, user_id: i64) -> Result<usize, DbError> {
        let affected = self
            .conn
            .execute(
                "DELETE FROM album_photo_excluded WHERE user_id = ?1",
                params![user_id],
            )
            .map_err(DbError::Sqlite)?;
        Ok(affected)
    }

    // ---------------- FEAT-095：归档 / 隐藏标记 ----------------
    /// 按照片路径解析其归属相册 ID（FEAT-096：EXIF 补全时定 album_id）
    ///
    /// 优先级：
    /// 1. `photo_content_scan` 已有行的 `album_id`（**必须优先沿用** ——
    ///    `upsert_one` 里 `album_id=excluded.album_id` 是无条件覆盖的，
    ///    传 NULL 会把已有的相册归属抹掉，之后相册详情页就查不到这张照片了）；
    /// 2. 无记录时按相册目录前缀匹配，取**最具体**（最长）的那个，
    ///    与 `count_scanned_by_prefix` 的前缀规范保持一致（补上分隔符避免 `/alb1` 命中 `/alb11`）。
    ///
    /// 虚拟相册（`__virtual__://*`）直接跳过：哨兵 path 不是真实目录，前缀匹配无意义。
    pub fn resolve_album_id_for_path(
        &self,
        user_id: i64,
        path: &str,
    ) -> Result<Option<i64>, DbError> {
        let existing: Option<Option<i64>> = self
            .conn
            .query_row(
                "SELECT album_id FROM photo_content_scan
                 WHERE user_id = ?1 AND path = ?2 LIMIT 1",
                params![user_id, path],
                |r| r.get(0),
            )
            .ok();
        if let Some(id) = existing {
            return Ok(id);
        }
        let mut stmt = self
            .conn
            .prepare(
                "SELECT id, path FROM albums
                 WHERE user_id = ?1 AND kind = 'normal' AND path IS NOT NULL",
            )
            .map_err(DbError::Sqlite)?;
        let rows = stmt
            .query_map(params![user_id], |r| {
                Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?))
            })
            .map_err(DbError::Sqlite)?;
        let mut best: Option<(i64, usize)> = None;
        for row in rows {
            let (id, album_path) = row.map_err(DbError::Sqlite)?;
            if album_path.starts_with("__virtual__://") || album_path.is_empty() {
                continue;
            }
            let trimmed = album_path.trim_end_matches(['\\', '/']);
            let sep = if album_path.contains('/') { '/' } else { '\\' };
            let prefix_len = trimmed.len() + sep.len_utf8();
            if !path.starts_with(&format!("{trimmed}{sep}")) {
                continue;
            }
            // 取最长前缀 = 最具体的相册（嵌套相册时外层不该抢走内层的照片）
            if best.map(|(_, len)| prefix_len > len).unwrap_or(true) {
                best = Some((id, prefix_len));
            }
        }
        Ok(best.map(|(id, _)| id))
    }

    /// 惰性创建当前用户的两个虚拟相册（归档 / 隐藏）
    ///
    /// 用 `INSERT OR IGNORE` + 哨兵 path 的 UNIQUE 约束保证幂等：
    /// 首次调用插入，之后每次调用都是 0 行的 no-op。
    /// 只建记录不建目录 —— 虚拟相册的 path 是约定哨兵值。
    pub fn ensure_virtual_albums(&self, user_id: i64) -> Result<(), DbError> {
        let now = Self::now_secs();
        for (path, name, kind, desc) in [
            (
                VIRTUAL_PATH_ARCHIVE,
                "归档",
                ALBUM_KIND_ARCHIVED,
                "已归档的照片（不移动文件，仅在本相册集中查看）",
            ),
            (
                VIRTUAL_PATH_HIDDEN,
                "隐藏",
                ALBUM_KIND_HIDDEN,
                "隐藏的照片（需在个人信息中输入密码解锁后可见）",
            ),
        ] {
            self.conn.execute(
                "INSERT OR IGNORE INTO albums
                    (name, path, description, cover_path, created_at, updated_at, user_id, kind)
                 VALUES (?1, ?2, ?3, NULL, ?4, ?4, ?5, ?6)",
                params![name, path, desc, now, user_id, kind],
            )
            .map_err(DbError::Sqlite)?;
        }
        Ok(())
    }

    /// 批量设置 / 取消照片标记（归档 / 隐藏）
    ///
    /// `marked = true` 写入或覆盖 state；`false` 删除该行（取消归档 / 取消隐藏）。
    /// 单事务保证一批操作要么全成功要么全回滚（原子性）。
    /// 状态互斥：同一张照片同时只能处于一个状态，写入 archived 会覆盖 hidden。
    pub fn set_photo_marks(
        &self,
        user_id: i64,
        state: &str,
        paths: &[String],
        marked: bool,
    ) -> Result<PhotoMarkOutcome, DbError> {
        let requested = paths.len();
        let mut outcome = PhotoMarkOutcome {
            requested,
            marked: 0,
            unmarked: 0,
            failed_paths: Vec::new(),
        };
        if paths.is_empty() {
            return Ok(outcome);
        }
        let tx = self.conn.unchecked_transaction()?;
        let now = Self::now_secs();
        for p in paths {
            let r = if marked {
                tx.execute(
                    "INSERT INTO photo_marks(user_id, path, state, updated_at)
                     VALUES (?1, ?2, ?3, ?4)
                     ON CONFLICT(user_id, path) DO UPDATE SET
                        state = excluded.state, updated_at = excluded.updated_at",
                    params![user_id, p, state, now],
                )
                .map(|_| 1usize)
            } else {
                tx.execute(
                    "DELETE FROM photo_marks WHERE user_id = ?1 AND path = ?2 AND state = ?3",
                    params![user_id, p, state],
                )
                .map(|_| 0usize)
            };
            match r {
                Ok(n) => {
                    if marked {
                        outcome.marked += n;
                    } else {
                        outcome.unmarked += n;
                    }
                }
                Err(e) => {
                    crate::logger::log_error(
                        "photo_marks",
                        &format!("set_photo_marks failed for path: {e:?}"),
                    );
                    outcome.failed_paths.push(p.clone());
                }
            }
        }
        tx.commit()?;
        Ok(outcome)
    }

    /// 列出**任意状态**下被标记的照片路径集合（`list_album_photos` 过滤用）
    ///
    /// 一次查询拿到 archived + hidden 全部路径，避免在列表命令里查两遍。
    pub fn list_all_marked_paths(
        &self,
        user_id: i64,
    ) -> Result<std::collections::HashSet<String>, DbError> {
        let mut stmt = self
            .conn
            .prepare("SELECT path FROM photo_marks WHERE user_id = ?1")
            .map_err(DbError::Sqlite)?;
        let rows = stmt
            .query_map(params![user_id], |r| r.get::<_, String>(0))
            .map_err(DbError::Sqlite)?;
        let mut set = std::collections::HashSet::new();
        for row in rows {
            set.insert(row.map_err(DbError::Sqlite)?);
        }
        Ok(set)
    }

    /// 列出某状态下的照片路径（归档 / 隐藏相册的数据源）
    ///
    /// 按 `updated_at` 降序（最近归档/隐藏的排前面），单次查询无 N+1。
    pub fn list_photo_marks(&self, user_id: i64, state: &str) -> Result<Vec<String>, DbError> {
        let mut stmt = self
            .conn
            .prepare(
                "SELECT path FROM photo_marks WHERE user_id = ?1 AND state = ?2
                 ORDER BY updated_at DESC, path ASC",
            )
            .map_err(DbError::Sqlite)?;
        let rows = stmt
            .query_map(params![user_id, state], |r| r.get::<_, String>(0))
            .map_err(DbError::Sqlite)?;
        rows.collect::<Result<Vec<_>, _>>().map_err(DbError::Sqlite)
    }

    /// 批量查询照片标记状态（相册网格右键菜单显示「取消归档 / 取消隐藏」用）
    pub fn get_photo_mark_states(
        &self,
        user_id: i64,
        paths: &[String],
    ) -> Result<Vec<PhotoMarkState>, DbError> {
        if paths.is_empty() {
            return Ok(Vec::new());
        }
        // 分批 IN 查询（SQLite 变量上限 999），避免超长列表直接报错
        let mut states: std::collections::HashMap<String, String> =
            std::collections::HashMap::new();
        for chunk in paths.chunks(500) {
            let placeholders = std::iter::repeat("?").take(chunk.len()).collect::<Vec<_>>();
            let sql = format!(
                "SELECT path, state FROM photo_marks WHERE user_id = ? AND path IN ({})",
                placeholders.join(",")
            );
            let mut params_vec: Vec<Box<dyn rusqlite::ToSql>> =
                Vec::with_capacity(chunk.len() + 1);
            params_vec.push(Box::new(user_id));
            for p in chunk {
                params_vec.push(Box::new(p.clone()));
            }
            let refs: Vec<&dyn rusqlite::ToSql> = params_vec.iter().map(|b| b.as_ref()).collect();
            let mut stmt = self.conn.prepare(&sql).map_err(DbError::Sqlite)?;
            let rows = stmt
                .query_map(refs.as_slice(), |r| {
                    Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
                })
                .map_err(DbError::Sqlite)?;
            for row in rows {
                let (p, s) = row.map_err(DbError::Sqlite)?;
                states.insert(p, s);
            }
        }
        Ok(paths
            .iter()
            .map(|p| PhotoMarkState {
                state: states.get(p).cloned(),
                path: p.clone(),
            })
            .collect())
    }

    /// 统计某状态下的照片数量（虚拟相册的 photo_count 直接来自这里）
    pub fn count_photo_marks(&self, user_id: i64, state: &str) -> Result<i64, DbError> {
        self.conn
            .query_row(
                "SELECT COUNT(*) FROM photo_marks WHERE user_id = ?1 AND state = ?2",
                params![user_id, state],
                |r| r.get(0),
            )
            .map_err(DbError::Sqlite)
    }

    /// 统计某状态下**磁盘文件仍存在**的照片数量
    ///
    /// 虚拟相册的 photo_count 用这个而不是 `count_photo_marks`：
    /// 手动删过文件后标记行还在，但不该继续计入张数。
    pub fn count_photo_marks_alive(&self, user_id: i64, state: &str) -> Result<i64, DbError> {
        let all = self.list_photo_marks(user_id, state)?;
        Ok(all
            .iter()
            .filter(|p| Path::new(p).is_file())
            .count() as i64)
    }

    /// 取某状态下第一张仍存在的照片路径（虚拟相册封面来源）
    pub fn first_photo_mark_alive(&self, user_id: i64, state: &str) -> Result<Option<String>, DbError> {
        Ok(self
            .list_photo_marks(user_id, state)?
            .into_iter()
            .find(|p| Path::new(p).is_file()))
    }

    pub fn delete_album(&self, id: i64, user_id: i64) -> Result<(), DbError> {
        let tx = self.conn.unchecked_transaction()?;
        // FEAT-095：归档 / 隐藏相册是系统内置虚拟相册，不允许删除
        let kind: Option<String> = tx
            .query_row(
                "SELECT kind FROM albums WHERE id = ?1 AND user_id = ?2",
                params![id, user_id],
                |r| r.get(0),
            )
            .ok();
        if let Some(k) = kind.as_deref() {
            if is_virtual_album_kind(k) {
                return Err(DbError::ProtectedAlbum(id));
            }
        }
        let affected =
            tx.execute("DELETE FROM albums WHERE id = ?1 AND user_id = ?2", params![id, user_id])?;
        if affected == 0 {
            return Err(DbError::NotFound(id));
        }
        self.delete_album_refs(&tx, id)?;
        tx.commit()?;
        Ok(())
    }

    /// 批量删除相册（勾选删除）
    ///
    /// 在一个事务中删除多个相册记录，保证原子性（全部成功或全部失败）。
    /// 仅删除数据库记录，**不删除本地照片文件**。
    /// 返回实际删除的数量（不存在的 ID 会被忽略，不算错误）。
    /// 多用户隔离：仅能删除归属 `user_id` 的相册。
    pub fn delete_albums(&self, ids: &[i64], user_id: i64) -> Result<usize, DbError> {
        let tx = self.conn.unchecked_transaction()?;
        let mut deleted = 0usize;
        for id in ids {
            let affected =
                tx.execute("DELETE FROM albums WHERE id = ?1 AND user_id = ?2", params![id, user_id])?;
            if affected > 0 {
                deleted += 1;
                self.delete_album_refs(&tx, *id)?;
            }
        }
        tx.commit()?;
        Ok(deleted)
    }

    /// 级联清理某个相册在所有关联表中的记录（须在事务内调用）
    fn delete_album_refs(&self, tx: &rusqlite::Transaction, album_id: i64) -> Result<(), DbError> {
        tx.execute("DELETE FROM folder_albums WHERE album_id = ?1", params![album_id])?;
        tx.execute("DELETE FROM album_tags WHERE album_id = ?1", params![album_id])?;
        tx.execute("DELETE FROM album_stats WHERE album_id = ?1", params![album_id])?;
        tx.execute("DELETE FROM photo_content_scan WHERE album_id = ?1", params![album_id])?;
        tx.execute("DELETE FROM album_photo_excluded WHERE album_id = ?1", params![album_id])?;
        // 合并来源：清理「作为目标相册」的来源记录 + 「作为源被合并」的来源记录
        tx.execute("DELETE FROM album_merged_sources WHERE album_id = ?1 OR source_id = ?1", params![album_id])?;
        // FEAT-044：清理缩略图反向索引表（实际缩略图文件由调用方负责，本函数只清表）
        tx.execute("DELETE FROM photo_thumb_cache WHERE album_id = ?1", params![album_id])?;
        // FEAT-SEM：语义向量与内容扫描同生命周期，随相册删除级联清理
        crate::db::embedding::delete_embeddings_by_album_in_tx(tx, album_id)?;
        // v5：语义分类命中同生命周期级联清理
        crate::db::Database::delete_category_hits_in_tx(tx, album_id)?;
        // FEAT-118：相册-人物绑定随相册删除级联清理（persons.db 侧占位人物不动：
        // 人物墙上是否显示由读取层的绑定计数决定，见 persons.rs 绑定合并逻辑）
        tx.execute("DELETE FROM album_person_map WHERE album_id = ?1", params![album_id])?;
        Ok(())
    }

    /// 读取相册文件系统统计缓存（photo_count/size_bytes/shoot_time/封面源图）
    pub fn get_album_stats(&self, album_id: i64) -> Result<Option<AlbumStats>, DbError> {
        let result = self.conn.query_row(
            "SELECT photo_count, animated_count, video_count, size_bytes, shoot_time, cover_source, file_count
             FROM album_stats WHERE album_id = ?1",
            params![album_id],
            |r| {
                Ok(AlbumStats {
                    photo_count: r.get::<_, i64>(0)?,
                    animated_count: r.get::<_, i64>(1)?,
                    video_count: r.get::<_, i64>(2)?,
                    size_bytes: r.get::<_, u64>(3)?,
                    shoot_time: r.get(4)?,
                    cover_source: r.get(5)?,
                    file_count: r.get(6)?,
                })
            },
        );
        match result {
            Ok(s) => Ok(Some(s)),
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            Err(e) => Err(DbError::Sqlite(e)),
        }
    }

    /// 写入/更新相册文件系统统计缓存
    ///
    /// `file_count` 为扫描时的目录递归文件总数，作为下次加载的变更探测信号。
    pub fn upsert_album_stats(
        &self,
        album_id: i64,
        photo_count: i64,
        animated_count: i64,
        video_count: i64,
        size_bytes: u64,
        shoot_time: Option<String>,
        cover_source: Option<String>,
        file_count: i64,
    ) -> Result<(), DbError> {
        self.conn.execute(
            "INSERT OR REPLACE INTO album_stats
             (album_id, photo_count, animated_count, video_count, size_bytes,
              shoot_time, cover_source, scanned_at, file_count)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
            params![
                album_id,
                photo_count,
                animated_count,
                video_count,
                size_bytes,
                shoot_time,
                cover_source,
                Self::now_secs(),
                file_count
            ],
        )?;
        Ok(())
    }

    /// 删除某个相册的统计缓存（封面源缺失降级重扫时调用）
    pub fn delete_album_stats(&self, album_id: i64) -> Result<(), DbError> {
        self.conn
            .execute("DELETE FROM album_stats WHERE album_id = ?1", params![album_id])?;
        Ok(())
    }

    /// 设置一批照片的打分（rating 0-5，0 清除）。按 (user_id, path) upsert，任意照片可打分。
    pub fn set_photo_rating(&self, user_id: i64, paths: &[String], rating: i64) -> Result<(), DbError> {
        let now = Self::now_secs();
        for p in paths {
            self.conn.execute(
                "INSERT INTO photo_ratings (user_id, path, rating, updated_at)
                 VALUES (?1, ?2, ?3, ?4)
                 ON CONFLICT(user_id, path) DO UPDATE SET
                   rating = excluded.rating, updated_at = excluded.updated_at",
                params![user_id, p, rating, now],
            )?;
        }
        Ok(())
    }

    /// 查询一批照片的打分，返回 [(path, rating)]（未打分的不出现在结果中）。
    pub fn get_photo_ratings(&self, user_id: i64, paths: &[String]) -> Result<Vec<(String, i64)>, DbError> {
        if paths.is_empty() {
            return Ok(Vec::new());
        }
        let placeholders = (1..=paths.len())
            .map(|i| format!("?{i}"))
            .collect::<Vec<_>>()
            .join(",");
        let sql = format!(
            "SELECT path, rating FROM photo_ratings WHERE user_id = ?1 AND path IN ({placeholders})"
        );
        let mut stmt = self.conn.prepare(&sql)?;
        let mut params_vec: Vec<&dyn rusqlite::ToSql> = vec![&user_id];
        for p in paths {
            params_vec.push(p);
        }
        let rows = stmt.query_map(rusqlite::params_from_iter(params_vec), |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
        })?;
        rows.collect::<Result<Vec<_>, _>>().map_err(DbError::Sqlite)
    }

    /// 移动照片后同步打分表的路径归属（照片合并/移动时调用）。
    pub fn move_photo_rating_path(&self, user_id: i64, old_path: &str, new_path: &str) -> Result<(), DbError> {
        self.conn.execute(
            "UPDATE photo_ratings SET path = ?1, updated_at = ?2 WHERE user_id = ?3 AND path = ?4",
            params![new_path, Self::now_secs(), user_id, old_path],
        )?;
        Ok(())
    }

    /// 移动照片后同步内容扫描表的路径与相册归属（用户 + 旧路径定位）。
    pub fn move_photo_content_path(&self, user_id: i64, old_path: &str, new_path: &str, album_id: i64) -> Result<(), DbError> {
        let parent = std::path::Path::new(new_path)
            .parent()
            .and_then(|p| p.to_str())
            .unwrap_or("");
        self.conn.execute(
            "UPDATE photo_content_scan SET path = ?1, parent_dir = ?2, album_id = ?3
             WHERE user_id = ?4 AND path = ?5",
            params![new_path, parent, album_id, user_id, old_path],
        )?;
        // FEAT-SEM：语义向量同步跟随移动（path/album_id 冗余列与扫描表同构维护）
        self.move_photo_embedding_path(user_id, old_path, new_path, album_id)?;
        // v5：语义分类命中同步跟随移动（path 冗余列）
        self.move_category_hit_path(user_id, old_path, new_path)?;
        Ok(())
    }

    /// 更新相册封面路径（仅改 cover_path，不动 updated_at，避免统计刷新影响列表排序）
    ///
    /// 自动封面在扫描/换封面时持久化到 albums.cover_path，加载时直接读取，
    /// 不依赖缩略图生成链（修复：cover_source 为 NULL 时命中路径封面丢失）。
    pub fn update_album_cover(&self, id: i64, cover_path: Option<String>) -> Result<(), DbError> {
        self.conn.execute(
            "UPDATE albums SET cover_path = ?1 WHERE id = ?2",
            params![cover_path, id],
        )?;
        Ok(())
    }

    /// 更新相册名称与绑定路径（rename_album 命令专用，文件夹已重命名成功后调用）
    ///
    /// 多用户隔离：WHERE 限定归属 `user_id`。
    pub fn update_album_name_path(
        &self,
        id: i64,
        user_id: i64,
        name: &str,
        path: &str,
    ) -> Result<(), DbError> {
        let now = Self::now_secs();
        let affected = self.conn.execute(
            "UPDATE albums SET name = ?1, path = ?2, updated_at = ?3 WHERE id = ?4 AND user_id = ?5",
            params![name, path, now, id, user_id],
        )?;
        if affected == 0 {
            return Err(DbError::NotFound(id));
        }
        Ok(())
    }

    /// 设置相册标签（覆盖式，最多 5 个）
    ///
    /// 相册不存在返回 NotFound。标签数量超过 5 返回错误。
    /// 多用户隔离：仅能操作归属 `user_id` 的相册。
    pub fn update_album_tags(
        &self,
        album_id: i64,
        user_id: i64,
        tags: Vec<String>,
    ) -> Result<(), DbError> {
        // 检查相册存在（归属当前用户）
        let exists: bool = self
            .conn
            .query_row(
                "SELECT COUNT(*) > 0 FROM albums WHERE id = ?1 AND user_id = ?2",
                params![album_id, user_id],
                |r| r.get(0),
            )?;
        if !exists {
            return Err(DbError::NotFound(album_id));
        }

        let clean: Vec<String> = tags
            .into_iter()
            .map(|t| t.trim().to_string())
            .filter(|t| !t.is_empty())
            .collect();
        if clean.len() > 5 {
            return Err(DbError::Other("最多只能添加 5 个标签".into()));
        }

        let tx = self.conn.unchecked_transaction()?;
        tx.execute("DELETE FROM album_tags WHERE album_id = ?1", params![album_id])?;
        for tag in clean {
            tx.execute(
                "INSERT INTO album_tags (album_id, tag) VALUES (?1, ?2)",
                params![album_id, tag],
            )?;
        }
        tx.commit()?;
        Ok(())
    }

    /// 读取相册标签列表（批量整理：加/删标签前需先取现有）
    pub fn get_album_tag_list(&self, album_id: i64, user_id: i64) -> Result<Vec<String>, DbError> {
        let exists: bool = self
            .conn
            .query_row(
                "SELECT COUNT(*) > 0 FROM albums WHERE id = ?1 AND user_id = ?2",
                params![album_id, user_id],
                |r| r.get(0),
            )?;
        if !exists {
            return Err(DbError::NotFound(album_id));
        }
        let mut stmt = self
            .conn
            .prepare("SELECT tag FROM album_tags WHERE album_id = ?1 ORDER BY id")?;
        let rows = stmt.query_map(params![album_id], |r| r.get::<_, String>(0))?;
        let mut out = Vec::new();
        for row in rows {
            out.push(row?);
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// FEAT-096：`resolve_album_id_for_path` 的三条关键约束
    ///
    /// 这条函数被 EXIF 后台补全用来决定 `photo_content_scan.album_id` 写什么值，
    /// 而 `upsert_one` 对该列是**无条件覆盖**的 —— 解析错一次，
    /// 照片就从相册详情页里"消失"了（查不到 album_id）。所以必须覆盖：
    /// 1. 已有行优先沿用（哪怕是 NULL 也要原样保留，不能被前缀匹配覆盖）；
    /// 2. 无记录时取**最长**前缀（嵌套相册里内层该赢）；
    /// 3. 前缀匹配带分隔符（`/alb1` 不能命中 `/alb11`）且跳过虚拟相册。
    #[test]
    fn resolve_album_id_for_path_preserves_and_picks_specific() {
        let conn = Connection::open_in_memory().unwrap();
        let db = Database { conn };
        db.init_schema().unwrap();

        let now = 1000i64;
        // 两个相册：/alb1 与其嵌套的 /alb1/sub；另建一个哨兵虚拟相册
        for (name, path, kind) in [
            ("外层", "/alb1", ALBUM_KIND_NORMAL),
            ("内层", "/alb1/sub", ALBUM_KIND_NORMAL),
            ("归档", VIRTUAL_PATH_ARCHIVE, ALBUM_KIND_ARCHIVED),
        ] {
            db.conn
                .execute(
                    "INSERT INTO albums (name, path, created_at, updated_at, user_id, kind)
                     VALUES (?1, ?2, ?3, ?3, 1, ?4)",
                    params![name, path, now, kind],
                )
                .unwrap();
        }

        // 1. 无记录 → 取最长前缀：/alb1/sub/x.jpg 归内层相册
        let inner: i64 = db
            .conn
            .query_row("SELECT id FROM albums WHERE name='内层'", [], |r| r.get(0))
            .unwrap();
        let outer: i64 = db
            .conn
            .query_row("SELECT id FROM albums WHERE name='外层'", [], |r| r.get(0))
            .unwrap();
        assert_eq!(db.resolve_album_id_for_path(1, "/alb1/sub/x.jpg").unwrap(), Some(inner));
        assert_eq!(db.resolve_album_id_for_path(1, "/alb1/y.jpg").unwrap(), Some(outer));

        // 2. 分隔符规范：/alb11/... 不得命中 /alb1（无分隔符前缀误匹配）
        assert_eq!(db.resolve_album_id_for_path(1, "/alb11/z.jpg").unwrap(), None);

        // 3. 已有行优先沿用：把 /alb1/y.jpg 显式归到内层后再查，应返回内层而非外层
        db.conn
            .execute(
                "INSERT INTO photo_content_scan (photo_hash, path, parent_dir, album_id, user_id, scanned_at)
                 VALUES ('h1', '/alb1/y.jpg', '/alb1', ?1, 1, 1)",
                params![inner],
            )
            .unwrap();
        assert_eq!(db.resolve_album_id_for_path(1, "/alb1/y.jpg").unwrap(), Some(inner));

        // 4. 已有行是 NULL 时也原样保留（不擅自改归属）
        db.conn
            .execute(
                "INSERT INTO photo_content_scan (photo_hash, path, parent_dir, album_id, user_id, scanned_at)
                 VALUES ('h2', '/alb1/w.jpg', '/alb1', NULL, 1, 1)",
                [],
            )
            .unwrap();
        assert_eq!(db.resolve_album_id_for_path(1, "/alb1/w.jpg").unwrap(), None);

        // 5. 虚拟相册（哨兵 path）不参与前缀匹配
        assert_eq!(
            db.resolve_album_id_for_path(1, &format!("{VIRTUAL_PATH_ARCHIVE}/x.jpg")).unwrap(),
            None
        );

        // 6. 其他用户的数据不可见
        db.conn
            .execute(
                "INSERT INTO albums (name, path, created_at, updated_at, user_id, kind)
                 VALUES ('别人的', '/other', 1, 1, 2, 'normal')",
                [],
            )
            .unwrap();
        assert_eq!(db.resolve_album_id_for_path(1, "/other/x.jpg").unwrap(), None);
    }

    /// album_stats 变更探测：file_count 读写一致（新方案核心）
    #[test]
    fn album_stats_file_count_roundtrip() {
        let conn = Connection::open_in_memory().unwrap();
        let db = Database { conn };
        db.init_schema().unwrap();

        // 初始无记录
        assert!(db.get_album_stats(1).unwrap().is_none());

        // 写入含 file_count 与媒体类型分列计数（FEAT-194）
        db.upsert_album_stats(
            1,
            10,
            2,
            3,
            2048,
            Some("2026-01-01".into()),
            Some("/x/a.jpg".into()),
            42,
        )
        .unwrap();
        let s = db.get_album_stats(1).unwrap().unwrap();
        assert_eq!(s.photo_count, 10);
        assert_eq!(s.animated_count, 2, "动图数独立成列");
        assert_eq!(s.video_count, 3, "视频数独立成列");
        assert_eq!(s.size_bytes, 2048);
        assert_eq!(s.file_count, 42);
        assert_eq!(s.cover_source.as_deref(), Some("/x/a.jpg"));

        // 更新 file_count（目录变化后重扫写回）
        db.upsert_album_stats(
            1,
            12,
            0,
            1,
            4096,
            Some("2026-02-02".into()),
            Some("/x/b.jpg".into()),
            44,
        )
        .unwrap();
        let s = db.get_album_stats(1).unwrap().unwrap();
        assert_eq!(s.photo_count, 12);
        assert_eq!(s.animated_count, 0, "重扫后旧计数必须被覆盖而非累加");
        assert_eq!(s.video_count, 1);
        assert_eq!(s.file_count, 44, "file_count 应反映目录文件数变化");

        // 删除（降级重扫路径）
        db.delete_album_stats(1).unwrap();
        assert!(db.get_album_stats(1).unwrap().is_none());
    }

    /// 内存数据库单元测试，验证建表与完整 CRUD 流程
    ///
    /// 多用户隔离：全部操作归属 user_id=1（无 users 行也可，albums.user_id 无外键约束）。
    #[test]
    fn album_crud_roundtrip() {
        let conn = Connection::open_in_memory().unwrap();
        let db = Database { conn };
        db.init_schema().unwrap();

        // 创建一个临时目录作为相册路径
        let tmp = std::env::temp_dir().join("pm_test_album");
        std::fs::create_dir_all(&tmp).unwrap();

        // create
        let created = db
            .create_album(
                CreateAlbumInput {
                    name: "测试相册".into(),
                    path: tmp.to_string_lossy().into_owned(),
                    description: Some("desc".into()),
                    bind_person_name: None,
                },
                1,
            )
            .unwrap();
        assert_eq!(created.name, "测试相册");

        // 重复路径应报冲突
        let dup = db.create_album(
            CreateAlbumInput {
                name: "另一个".into(),
                path: tmp.to_string_lossy().into_owned(),
                description: None,
                bind_person_name: None,
            },
            1,
        );
        assert!(matches!(dup, Err(DbError::PathAlreadyUsed(_))));

        // get_albums（仅返回当前用户的相册）
        let list = db.get_albums(1).unwrap();
        assert_eq!(list.len(), 1);
        assert_eq!(db.get_albums(2).unwrap().len(), 0, "其他用户看不到该相册");

        // update
        db.update_album(
            UpdateAlbumInput {
                id: created.id,
                name: Some("改名".into()),
                description: None,
                cover_path: None,
                location: None,
            },
            1,
        )
        .unwrap();
        assert_eq!(db.get_album(created.id, 1).unwrap().name, "改名");
        // 其他用户更新/读取 → 等同不存在
        assert!(matches!(
            db.update_album(
                UpdateAlbumInput {
                    id: created.id,
                    name: Some("越权改名".into()),
                    description: None,
                    cover_path: None,
                    location: None,
                },
                2,
            ),
            Err(DbError::NotFound(_))
        ));
        assert!(matches!(
            db.get_album(created.id, 2),
            Err(DbError::NotFound(_))
        ));

        // delete（其他用户删除 → 等同不存在，数据不受影响）
        assert!(matches!(
            db.delete_album(created.id, 2),
            Err(DbError::NotFound(_))
        ));
        assert!(db.get_album(created.id, 1).is_ok());
        db.delete_album(created.id, 1).unwrap();
        assert!(matches!(
            db.get_album(created.id, 1),
            Err(DbError::NotFound(_))
        ));
    }

    /// 多用户相册空间隔离：两个用户各建相册互不可见
    #[test]
    fn album_user_isolation() {
        let conn = Connection::open_in_memory().unwrap();
        let db = Database { conn };
        db.init_schema().unwrap();

        let dir_a = std::env::temp_dir().join("pm_test_user_a");
        let dir_b = std::env::temp_dir().join("pm_test_user_b");
        std::fs::create_dir_all(&dir_a).unwrap();
        std::fs::create_dir_all(&dir_b).unwrap();

        let a = db
            .create_album(
                CreateAlbumInput {
                    name: "用户A的相册".into(),
                    path: dir_a.to_string_lossy().into_owned(),
                    description: None,
                    bind_person_name: None,
                },
                1,
            )
            .unwrap();
        let b = db
            .create_album(
                CreateAlbumInput {
                    name: "用户B的相册".into(),
                    path: dir_b.to_string_lossy().into_owned(),
                    description: None,
                    bind_person_name: None,
                },
                2,
            )
            .unwrap();

        assert_eq!(db.get_albums(1).unwrap().len(), 1);
        assert_eq!(db.get_albums(1).unwrap()[0].id, a.id);
        assert_eq!(db.get_albums(2).unwrap().len(), 1);
        assert_eq!(db.get_albums(2).unwrap()[0].id, b.id);

        // 搜索同样隔离
        assert_eq!(db.search_albums("相册", 1).unwrap().len(), 1);
        assert_eq!(db.search_albums("相册", 1).unwrap()[0].album.id, a.id);
        assert_eq!(db.search_albums("相册", 2).unwrap()[0].album.id, b.id);
    }

    /// FEAT-A：合并来源表 album_merged_sources 读写 / 多用户隔离 / 级联删除
    ///
    /// 验证：
    /// 1. 插入 → get_albums / get_album 能看到 merged_sources
    /// 2. 重复插入同 (album_id, source_id) 被 IGNORE 幂等
    /// 3. 删除源相册时级联清空（album_merged_sources 不会产生孤儿行）
    #[test]
    fn merged_sources_persist_and_cascade() {
        let conn = Connection::open_in_memory().unwrap();
        let db = Database { conn };
        db.init_schema().unwrap();

        let dir_target = std::env::temp_dir().join("pm_test_merge_target");
        let dir_src1 = std::env::temp_dir().join("pm_test_merge_src1");
        let dir_src2 = std::env::temp_dir().join("pm_test_merge_src2");
        std::fs::create_dir_all(&dir_target).unwrap();
        std::fs::create_dir_all(&dir_src1).unwrap();
        std::fs::create_dir_all(&dir_src2).unwrap();

        let target = db
            .create_album(
                CreateAlbumInput {
                    name: "目标".into(),
                    path: dir_target.to_string_lossy().into_owned(),
                    description: None,
                    bind_person_name: None,
                },
                1,
            )
            .unwrap();
        let src1 = db
            .create_album(
                CreateAlbumInput {
                    name: "源1".into(),
                    path: dir_src1.to_string_lossy().into_owned(),
                    description: None,
                    bind_person_name: None,
                },
                1,
            )
            .unwrap();
        let src2 = db
            .create_album(
                CreateAlbumInput {
                    name: "源2".into(),
                    path: dir_src2.to_string_lossy().into_owned(),
                    description: None,
                    bind_person_name: None,
                },
                1,
            )
            .unwrap();

        let now = Database::now_secs();
        // 直接写 source 记录（避开 UI、模拟 merge_albums 写入的路径）
        db.conn.execute(
            "INSERT INTO album_merged_sources (album_id, source_id, source_name, source_path, user_id, merged_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            rusqlite::params![target.id, src1.id, "源1", dir_src1.to_string_lossy(), 1, now],
        ).unwrap();
        db.conn.execute(
            "INSERT INTO album_merged_sources (album_id, source_id, source_name, source_path, user_id, merged_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            rusqlite::params![target.id, src2.id, "源2", dir_src2.to_string_lossy(), 1, now],
        ).unwrap();

        // 重复插入同 (album_id, source_id) 应被 UNIQUE IGNORE
        db.conn.execute(
            "INSERT OR IGNORE INTO album_merged_sources (album_id, source_id, source_name, source_path, user_id, merged_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            rusqlite::params![target.id, src1.id, "源1-重复", "/x/y", 1, now],
        ).unwrap();
        let count: i64 = db.conn.query_row(
            "SELECT COUNT(*) FROM album_merged_sources WHERE album_id = ?1",
            rusqlite::params![target.id],
            |r| r.get(0),
        ).unwrap();
        assert_eq!(count, 2, "UNIQUE 约束应阻止重复");

        // get_albums 应能读到 merged_sources
        let list = db.get_albums(1).unwrap();
        let target_filled = list.iter().find(|a| a.id == target.id).unwrap();
        assert_eq!(target_filled.merged_sources.len(), 2);
        let names: Vec<&str> = target_filled.merged_sources.iter().map(|s| s.name.as_str()).collect();
        assert!(names.contains(&"源1") && names.contains(&"源2"));

        // get_album 也应填充
        let one = db.get_album(target.id, 1).unwrap();
        assert_eq!(one.merged_sources.len(), 2);

        // 删除源1 → 级联清空 (album_id, source_id=src1) 与 (album_id=src1, *) 两种行
        db.delete_album(src1.id, 1).unwrap();
        let count_after: i64 = db.conn.query_row(
            "SELECT COUNT(*) FROM album_merged_sources WHERE album_id = ?1",
            rusqlite::params![target.id],
            |r| r.get(0),
        ).unwrap();
        assert_eq!(count_after, 1, "删除源1后应只剩 src2");
        let remaining = &db.get_album(target.id, 1).unwrap().merged_sources;
        assert_eq!(remaining.len(), 1);
        assert_eq!(remaining[0].id, src2.id);
    }

    /// FEAT-034-C：find_any_album_by_path 不限用户匹配，用于批量导入时判断
    /// 路径是否已被任一用户占用（配合全局 UNIQUE 避免误报“已被相册使用”）。
    #[test]
    fn find_any_album_by_path_cross_user() {
        let conn = Connection::open_in_memory().unwrap();
        let db = Database { conn };
        db.init_schema().unwrap();

        let dir = std::env::temp_dir().join("pm_find_any_path");
        std::fs::create_dir_all(&dir).unwrap();
        let p = dir.to_string_lossy().into_owned();

        // 用户 1 创建该路径相册
        db.create_album(
            CreateAlbumInput { name: "用户A相册".into(), path: p.clone(), description: None, bind_person_name: None },
            1,
        )
        .unwrap();

        // 同用户查询命中
        assert!(db.find_album_by_path(&p, 1).unwrap().is_some());
        // 不同用户 find_album_by_path 查不到（多用户隔离）
        assert!(db.find_album_by_path(&p, 2).unwrap().is_none());
        // 不限用户查询命中（FEAT-034-C 关键）
        let any = db.find_any_album_by_path(&p).unwrap().unwrap();
        assert_eq!(any.name, "用户A相册");

        // 未存在路径返回 None
        assert!(db.find_any_album_by_path("/no/such/path").unwrap().is_none());
    }

    /// FEAT-153：migrate_drop_users_phone 回归 ——
    /// 老库（含 phone 列）迁移后 phone 列消失、用户数据完整保留；
    /// 新库（无 phone 列）重复调用应为幂等 no-op。
    #[test]
    fn migrate_drop_users_phone_roundtrip() {
        let conn = Connection::open_in_memory().unwrap();
        // 手工造一个"老库"：带 phone 列的 users 表 + 两行数据（其一有头像）
        conn.execute_batch(
            "CREATE TABLE users (
                 id            INTEGER PRIMARY KEY AUTOINCREMENT,
                 username      TEXT    NOT NULL UNIQUE,
                 email         TEXT    NOT NULL UNIQUE,
                 phone         TEXT    UNIQUE,
                 password_hash TEXT    NOT NULL,
                 created_at    INTEGER NOT NULL
             );
             INSERT INTO users (username, email, phone, password_hash, created_at) VALUES
                 ('alice', 'a@x.com', '13800000000', 'hash-a', 100),
                 ('bob',   'b@x.com', NULL,          'hash-b', 200);",
        )
        .unwrap();

        Database::migrate_drop_users_phone(&conn).unwrap();

        // phone 列已消失
        let has_phone: bool = conn
            .query_row(
                "SELECT COUNT(*) > 0 FROM pragma_table_info('users') WHERE name = 'phone'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert!(!has_phone, "迁移后 users 表不应再有 phone 列");

        // 数据完整保留（无 phone 列所以查其余字段）
        let (n, alice_id): (i64, i64) = conn
            .query_row(
                "SELECT COUNT(*), MAX(id) FROM users WHERE username IN ('alice','bob')",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(n, 2, "两个用户都应完整保留");
        assert_eq!(alice_id, 2, "AUTOINCREMENT id 不应重排");

        // 幂等：对已迁移的新库再跑一次应为 no-op 不报错
        Database::migrate_drop_users_phone(&conn).unwrap();
    }

}
